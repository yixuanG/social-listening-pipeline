"""本机SQLite库：建表、写入（按平台视频编号去重）、进度记录。"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

from . import search
from .models import STAGES, Comment, Creator, Transcript, Video

# 2：新增ref_alias、ref_skips两张表（只加表，旧库打开时自动补上）
# 3：relevance表新增verdict、source、prompt_hash、raw_response、status、error、updated_at七列
#    （只加列，旧库打开时自动补上；旧记录的verdict为空，按is_relevant理解）
# 4：新增分字段的派生搜索文本，旧库在同一事务内回填
SCHEMA_VERSION = 4

# relevance表里后加的列。旧库没有这些列，打开时逐个补上。
RELEVANCE_ADDED_COLUMNS = {
    "verdict": "TEXT NOT NULL DEFAULT ''",        # relevant / partial / irrelevant
    "source": "TEXT NOT NULL DEFAULT ''",         # rule：规则直接下的结论；llm：大模型判的
    "prompt_hash": "TEXT NOT NULL DEFAULT ''",    # 判的时候用的主题说明、提示词版本等的指纹
    "raw_response": "TEXT NOT NULL DEFAULT ''",   # 大模型的原始回复（截短），排查用
    "status": "TEXT NOT NULL DEFAULT 'done'",     # done / failed
    "error": "TEXT NOT NULL DEFAULT ''",
    "updated_at": "INTEGER NOT NULL DEFAULT 0",   # 毫秒
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    platform    TEXT NOT NULL,
    creator     TEXT NOT NULL DEFAULT '',
    topic       TEXT NOT NULL DEFAULT '',
    started_at  INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE TABLE IF NOT EXISTS creators (
    platform   TEXT NOT NULL,
    creator_id TEXT NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    followers  INTEGER,
    url        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, creator_id)
);
CREATE TABLE IF NOT EXISTS videos (
    platform         TEXT NOT NULL,
    video_id         TEXT NOT NULL,
    url              TEXT NOT NULL,
    title            TEXT NOT NULL DEFAULT '',
    creator_id       TEXT NOT NULL DEFAULT '',
    published_at     INTEGER,
    duration_seconds REAL,
    likes            INTEGER,
    comments_count   INTEGER,
    favorites        INTEGER,
    shares           INTEGER,
    views            INTEGER,
    raw_json         TEXT NOT NULL DEFAULT '{}',
    audio_path       TEXT NOT NULL DEFAULT '',
    first_run_id     INTEGER,
    PRIMARY KEY (platform, video_id)
);
CREATE TABLE IF NOT EXISTS run_videos (
    run_id   INTEGER NOT NULL,
    platform TEXT NOT NULL,
    video_id TEXT NOT NULL,
    PRIMARY KEY (run_id, platform, video_id)
);
CREATE TABLE IF NOT EXISTS ref_alias (
    platform TEXT NOT NULL,
    ref      TEXT NOT NULL,           -- 列表或搜索结果里的链接
    video_id TEXT NOT NULL,           -- 它对应的视频编号
    PRIMARY KEY (platform, ref)
);
CREATE TABLE IF NOT EXISTS ref_skips (
    platform TEXT NOT NULL,
    ref      TEXT NOT NULL,           -- 看不出视频编号、且已确认不可用的链接
    reason   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, ref)
);
CREATE TABLE IF NOT EXISTS comments (
    platform     TEXT NOT NULL,
    video_id     TEXT NOT NULL,
    comment_id   TEXT NOT NULL,
    text         TEXT NOT NULL,
    likes        INTEGER,
    published_at INTEGER,
    author_name  TEXT NOT NULL DEFAULT '',
    parent_id    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, video_id, comment_id)
);
CREATE TABLE IF NOT EXISTS transcripts (
    platform   TEXT NOT NULL,
    video_id   TEXT NOT NULL,
    text       TEXT NOT NULL,
    source     TEXT NOT NULL,
    model      TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (platform, video_id)
);
CREATE TABLE IF NOT EXISTS relevance (
    platform    TEXT NOT NULL,
    video_id    TEXT NOT NULL,
    topic       TEXT NOT NULL,
    is_relevant INTEGER,               -- 1：相关或沾边；0：不相关；空：还没判出来
    reason      TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, video_id, topic)
);
CREATE TABLE IF NOT EXISTS search_text (
    platform   TEXT NOT NULL,
    video_id   TEXT NOT NULL,
    field      TEXT NOT NULL,
    comment_id TEXT NOT NULL DEFAULT '',
    text       TEXT NOT NULL,
    PRIMARY KEY (platform, video_id, field, comment_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS progress (
    platform   TEXT NOT NULL,
    video_id   TEXT NOT NULL,
    stage      TEXT NOT NULL,
    status     TEXT NOT NULL,          -- done / failed / skipped
    error      TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (platform, video_id, stage)
);
"""


class SchemaMismatch(Exception):
    pass


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")  # 别的程序正在写时最多等30秒，而不是马上报错
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init(conn: sqlite3.Connection) -> None:
    """建库，或把旧库升到当前结构。

    整个过程在一个写事务里：两个程序同时启动时后到的那个排队等，中途出错则原样退回。
    调用时连接上不能有没提交的改动（这里不替调用方提交或撤销）。
    """
    if conn.in_transaction:
        raise RuntimeError("db.init要在没有未提交改动的连接上调用")
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise SchemaMismatch(
                f"库的结构版本是{current}，比代码认识的{SCHEMA_VERSION}新。请更新代码。"
            )
        # 建表语句是「不存在才建」，缺的列逐个补上，所以旧库在这里自动升级
        # 不用executescript：它会先自行提交，就不在这个事务里了
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        info = {row[1]: row for row in conn.execute("PRAGMA table_info(relevance)")}
        for column, definition in RELEVANCE_ADDED_COLUMNS.items():
            if column not in info:
                conn.execute(f"ALTER TABLE relevance ADD COLUMN {column} {definition}")
        if info["is_relevant"][3]:  # 旧库里这一列不许为空，而「没判出来」需要留空
            _rebuild_relevance(conn)
        if current < 4:
            search.rebuild(conn)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _rebuild_relevance(conn: sqlite3.Connection) -> None:
    """SQLite不能直接去掉一列的「不许为空」，只能建一张新表把数据搬过去。在init的事务里执行。"""
    create = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS relevance"):]
    create = create[: create.index(");") + 1].replace(
        "CREATE TABLE IF NOT EXISTS relevance", "CREATE TABLE relevance_new"
    )
    columns = ["platform", "video_id", "topic", "is_relevant", "reason", "model",
               *RELEVANCE_ADDED_COLUMNS]
    names = ", ".join(columns)
    conn.execute(create)
    for column, definition in RELEVANCE_ADDED_COLUMNS.items():
        conn.execute(f"ALTER TABLE relevance_new ADD COLUMN {column} {definition}")
    conn.execute(f"INSERT INTO relevance_new ({names}) SELECT {names} FROM relevance")
    conn.execute("DROP TABLE relevance")
    conn.execute("ALTER TABLE relevance_new RENAME TO relevance")


def start_run(conn: sqlite3.Connection, platform: str, creator: str = "", topic: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO runs (platform, creator, topic, started_at) VALUES (?,?,?,?)",
        (platform, creator, topic, int(time.time())),
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int) -> None:
    conn.execute("UPDATE runs SET finished_at=? WHERE run_id=?", (int(time.time()), run_id))
    conn.commit()


@contextmanager
def atomic(conn: sqlite3.Connection):
    """把几次写入并成一次提交：要么都写进去，要么都没写。中途被杀掉不会留下半截状态。

    块里调用的写入函数要传commit=False。
    """
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def upsert_creator(conn: sqlite3.Connection, c: Creator, commit: bool = True) -> None:
    conn.execute(
        """INSERT INTO creators (platform, creator_id, name, followers, url)
           VALUES (?,?,?,?,?)
           ON CONFLICT(platform, creator_id) DO UPDATE SET
             name=excluded.name, followers=excluded.followers, url=excluded.url""",
        (c.platform, c.creator_id, c.name, c.followers, c.url),
    )
    if commit:
        conn.commit()


def upsert_video(
    conn: sqlite3.Connection, v: Video, run_id: int | None = None, commit: bool = True
) -> bool:
    """写入一条视频。返回True表示这条视频以前没采过。"""
    existed = (
        conn.execute(
            "SELECT 1 FROM videos WHERE platform=? AND video_id=?", (v.platform, v.video_id)
        ).fetchone()
        is not None
    )
    conn.execute(
        """INSERT INTO videos (platform, video_id, url, title, creator_id, published_at,
             duration_seconds, likes, comments_count, favorites, shares, views, raw_json,
             first_run_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(platform, video_id) DO UPDATE SET
             url=excluded.url, title=excluded.title, creator_id=excluded.creator_id,
             published_at=excluded.published_at, duration_seconds=excluded.duration_seconds,
             likes=excluded.likes, comments_count=excluded.comments_count,
             favorites=excluded.favorites, shares=excluded.shares, views=excluded.views,
             raw_json=excluded.raw_json""",
        (
            v.platform, v.video_id, v.url, v.title, v.creator_id, v.published_at,
            v.duration_seconds, v.likes, v.comments_count, v.favorites, v.shares, v.views,
            json.dumps(v.raw, ensure_ascii=False), run_id,
        ),
    )
    search.index_metadata(conn, v.platform, v.video_id, v.title, v.raw)
    if run_id is not None:
        conn.execute(
            "INSERT OR IGNORE INTO run_videos (run_id, platform, video_id) VALUES (?,?,?)",
            (run_id, v.platform, v.video_id),
        )
    mark(conn, v.platform, v.video_id, "metadata", commit=False)
    if commit:
        conn.commit()
    return not existed


def link_run(
    conn: sqlite3.Connection, run_id: int, platform: str, video_id: str, commit: bool = True
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO run_videos (run_id, platform, video_id) VALUES (?,?,?)",
        (run_id, platform, video_id),
    )
    if commit:
        conn.commit()


def get_video(conn: sqlite3.Connection, platform: str, video_id: str | None) -> sqlite3.Row | None:
    if not video_id:
        return None
    return conn.execute(
        "SELECT * FROM videos WHERE platform=? AND video_id=?", (platform, video_id)
    ).fetchone()


def alias(conn: sqlite3.Connection, platform: str, ref: str) -> str | None:
    """有些链接本身看不出视频编号（比如B站搜索结果）。采过一次后记下对应关系，下次不用再请求。"""
    row = conn.execute(
        "SELECT video_id FROM ref_alias WHERE platform=? AND ref=?", (platform, ref)
    ).fetchone()
    return row["video_id"] if row else None


def set_alias(
    conn: sqlite3.Connection, platform: str, ref: str, video_id: str, commit: bool = True
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO ref_alias (platform, ref, video_id) VALUES (?,?,?)",
        (platform, ref, video_id),
    )
    if commit:
        conn.commit()


def skip_ref(conn: sqlite3.Connection, platform: str, ref: str, reason: str) -> None:
    """记下一个看不出视频编号、且已确认不可用的链接，以后不再请求。"""
    conn.execute(
        "INSERT OR REPLACE INTO ref_skips (platform, ref, reason) VALUES (?,?,?)",
        (platform, ref, reason),
    )
    conn.commit()


def ref_skipped(conn: sqlite3.Connection, platform: str, ref: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM ref_skips WHERE platform=? AND ref=?", (platform, ref)
    ).fetchone()
    return row is not None


def replace_comments(
    conn: sqlite3.Connection,
    platform: str,
    video_id: str,
    comments: Iterable[Comment],
    commit: bool = True,
    keep_old: bool = False,
) -> int:
    """用这一批评论替换这条视频原有的评论，并把评论这一步记为完成。

    keep_old=True时只添加和更新，不删原有的。
    """
    if not keep_old:
        conn.execute("DELETE FROM comments WHERE platform=? AND video_id=?", (platform, video_id))
        conn.execute("DELETE FROM search_text WHERE platform=? AND video_id=? AND field='comment'",
                     (platform, video_id))
    n = 0
    for c in comments:
        conn.execute(
            """INSERT OR REPLACE INTO comments (platform, video_id, comment_id, text, likes,
                 published_at, author_name, parent_id) VALUES (?,?,?,?,?,?,?,?)""",
            (platform, video_id, c.comment_id, c.text, c.likes, c.published_at,
             c.author_name, c.parent_id),
        )
        search.index_text(conn, platform, video_id, "comment", c.text, c.comment_id)
        n += 1
    mark(conn, platform, video_id, "comments", commit=False)
    if commit:
        conn.commit()
    return n


def save_transcript(
    conn: sqlite3.Connection, t: Transcript, commit: bool = True, only_if_absent: bool = False
) -> bool:
    """保存逐字稿并把转写这一步记为完成。返回是否真的写入了。

    only_if_absent=True：这条视频已经有逐字稿时不动它。检查和写入是同一条语句，
    所以别的程序（比如同时在跑的采集）刚写进去的稿子不会被盖掉。
    """
    verb = "INSERT OR IGNORE" if only_if_absent else "INSERT OR REPLACE"
    cur = conn.execute(
        f"""{verb} INTO transcripts (platform, video_id, text, source, model, created_at)
            VALUES (?,?,?,?,?,?)""",
        (t.platform, t.video_id, t.text, t.source, t.model, int(time.time())),
    )
    wrote = cur.rowcount > 0
    if wrote:
        search.index_text(conn, t.platform, t.video_id, "transcript", t.text)
    mark(conn, t.platform, t.video_id, "transcript", commit=False)
    if commit:
        conn.commit()
    return wrote


def transcript_source(conn: sqlite3.Connection, platform: str, video_id: str) -> str | None:
    row = conn.execute(
        "SELECT source FROM transcripts WHERE platform=? AND video_id=?", (platform, video_id)
    ).fetchone()
    return row["source"] if row else None


def comment_count(conn: sqlite3.Connection, platform: str, video_id: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM comments WHERE platform=? AND video_id=?", (platform, video_id)
    ).fetchone()[0]


def set_audio_path(conn: sqlite3.Connection, platform: str, video_id: str, path: str) -> None:
    conn.execute(
        "UPDATE videos SET audio_path=? WHERE platform=? AND video_id=?", (path, platform, video_id)
    )
    mark(conn, platform, video_id, "audio", commit=False)
    conn.commit()


def mark_transcript_failed(
    conn: sqlite3.Connection, platform: str, video_id: str, error: str
) -> bool:
    """给转写这一步记失败，但只在这条视频还没有逐字稿时才记。返回是否真的记了。

    「有没有逐字稿」的判断和写入是同一条语句：别的程序恰好在这一刻写入了平台字幕，
    也不会出现「稿子是完整的、状态却是失败」的记录。
    """
    cur = conn.execute(
        """INSERT OR REPLACE INTO progress (platform, video_id, stage, status, error, updated_at)
           SELECT ?, ?, 'transcript', 'failed', ?, ?
           WHERE NOT EXISTS (SELECT 1 FROM transcripts WHERE platform=? AND video_id=?)""",
        (platform, video_id, error[:500], _now_ms(), platform, video_id),
    )
    recorded = cur.rowcount > 0
    if not recorded:
        mark(conn, platform, video_id, "transcript", commit=False)
    conn.commit()
    return recorded


def _now_ms() -> int:
    """进度的更新时间，毫秒。只用来排先后（最久没试的先试），秒级在快速连续运行时分不出先后。"""
    return time.time_ns() // 1_000_000


def mark(
    conn: sqlite3.Connection,
    platform: str,
    video_id: str,
    stage: str,
    status: str = "done",
    error: str = "",
    commit: bool = True,
) -> None:
    if stage not in STAGES:
        raise ValueError(f"未知步骤：{stage}")
    conn.execute(
        """INSERT OR REPLACE INTO progress (platform, video_id, stage, status, error, updated_at)
           VALUES (?,?,?,?,?,?)""",
        (platform, video_id, stage, status, error, _now_ms()),
    )
    if commit:
        conn.commit()


def is_done(conn: sqlite3.Connection, platform: str, video_id: str, stage: str) -> bool:
    """断点续采的依据：做过的步骤跳过。skipped也算做过。"""
    row = conn.execute(
        "SELECT status FROM progress WHERE platform=? AND video_id=? AND stage=?",
        (platform, video_id, stage),
    ).fetchone()
    return row is not None and row["status"] in ("done", "skipped")


def pending(conn: sqlite3.Connection, stage: str, platform: str | None = None) -> list[sqlite3.Row]:
    """列出还没完成某个步骤的视频。"""
    sql = """SELECT v.* FROM videos v
             LEFT JOIN progress p ON p.platform=v.platform AND p.video_id=v.video_id
                  AND p.stage=? AND p.status IN ('done','skipped')
             WHERE p.video_id IS NULL"""
    args: list[str] = [stage]
    if platform:
        sql += " AND v.platform=?"
        args.append(platform)
    return conn.execute(sql + " ORDER BY v.platform, v.video_id", args).fetchall()


def pending_transcripts(conn: sqlite3.Connection, limit: int | None = None) -> list[sqlite3.Row]:
    """已经有音频、还没有逐字稿的视频。音频还没下的不算。

    没试过的排在前面；失败过的排在后面，其中最久没试的先试。这样带数量上限运行时，
    一条总是失败的音频不会一直占着位置让后面的轮不到。
    只取转写要用的几列，不把每条视频的原始数据都读进内存。
    """
    if limit is not None and limit <= 0:
        raise ValueError("limit必须大于0")
    sql = """SELECT v.platform, v.video_id, v.audio_path, v.duration_seconds
             FROM videos v
             LEFT JOIN progress p ON p.platform=v.platform AND p.video_id=v.video_id
                  AND p.stage='transcript'
             WHERE v.audio_path != '' AND (p.status IS NULL OR p.status='failed')
             ORDER BY (p.status IS NOT NULL), COALESCE(p.updated_at, 0), v.platform, v.video_id"""
    if limit:
        return conn.execute(sql + " LIMIT ?", (limit,)).fetchall()
    return conn.execute(sql).fetchall()


# ---- 主题相关性：按「视频+主题」记 ----


def relevance_candidates(
    conn: sqlite3.Connection,
    topic: str | None = None,
    run_id: int | None = None,
    platform: str | None = None,
) -> list[sqlite3.Row]:
    """要判相关性的「视频+主题」。

    - 指定了任务：这次任务的视频，主题用传入的，没传就用任务自己的主题。
    - 只指定主题：所有按这个主题采的任务的视频。
    - 都没指定：所有带主题的任务的视频，各用各的主题。
    同一条视频出现在多个主题下时，每个主题各算一条。
    """
    sql = """SELECT DISTINCT v.platform, v.video_id, COALESCE(NULLIF(?, ''), r.topic) AS topic
             FROM run_videos rv
             JOIN runs r ON r.run_id = rv.run_id
             JOIN videos v ON v.platform = rv.platform AND v.video_id = rv.video_id
             WHERE COALESCE(NULLIF(?, ''), r.topic) != ''"""
    args: list = [topic or "", topic or ""]
    if run_id is not None:
        sql += " AND r.run_id = ?"
        args.append(run_id)
    elif topic:
        sql += " AND r.topic = ?"
        args.append(topic)
    if platform:
        sql += " AND v.platform = ?"
        args.append(platform)
    return conn.execute(sql + " ORDER BY v.platform, v.video_id, topic", args).fetchall()


def get_relevance(
    conn: sqlite3.Connection, platform: str, video_id: str, topic: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM relevance WHERE platform=? AND video_id=? AND topic=?",
        (platform, video_id, topic),
    ).fetchone()


def save_relevance(
    conn: sqlite3.Connection, platform: str, video_id: str, topic: str, verdict: str,
    reason: str, model: str, source: str, prompt_hash: str, raw_response: str = "",
) -> None:
    """记下一条结论。相关和沾边都算is_relevant=1，导出时可以再细分。"""
    conn.execute(
        """INSERT OR REPLACE INTO relevance (platform, video_id, topic, is_relevant, reason,
             model, verdict, source, prompt_hash, raw_response, status, error, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,'done','',?)""",
        (platform, video_id, topic, 0 if verdict == "irrelevant" else 1, reason, model,
         verdict, source, prompt_hash, raw_response[:500], _now_ms()),
    )
    conn.commit()


def mark_relevance_failed(
    conn: sqlite3.Connection, platform: str, video_id: str, topic: str, error: str
) -> None:
    """记下这一条没判出来。已经有结论的不动（比如重判时出错，保留原来的结论）。"""
    conn.execute(
        """INSERT INTO relevance (platform, video_id, topic, is_relevant, status, error, updated_at)
           VALUES (?,?,?,NULL,'failed',?,?)
           ON CONFLICT(platform, video_id, topic) DO UPDATE SET
             error=excluded.error, updated_at=excluded.updated_at,
             status=CASE WHEN relevance.status='done' THEN 'done' ELSE 'failed' END""",
        (platform, video_id, topic, error[:500], _now_ms()),
    )
    conn.commit()


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = ("runs", "creators", "videos", "comments", "transcripts", "relevance")
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
