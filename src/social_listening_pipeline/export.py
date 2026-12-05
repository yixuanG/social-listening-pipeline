"""导出：一张汇总表格，外加每条视频一份Markdown。"""

from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

COLUMNS = [
    ("platform", "平台"),
    ("video_id", "视频编号"),
    ("title", "标题"),
    ("creator_name", "博主"),
    ("published", "发布时间"),
    ("duration_seconds", "时长（秒）"),
    ("views", "播放"),
    ("likes", "点赞"),
    ("comments_count", "评论数"),
    ("favorites", "收藏"),
    ("shares", "转发"),
    ("has_transcript", "有逐字稿"),
    ("url", "链接"),
]


def _fmt_time(ts: int | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""  # 本机时区


_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _safe_name(text: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("._")[:60].rstrip(".")
    if name.upper() in _WIN_RESERVED:
        name = f"_{name}"
    return name


def _rows(
    conn: sqlite3.Connection, platform: str | None, run_id: int | None, topic: str | None = None
) -> list[sqlite3.Row]:
    sql = """SELECT v.*, COALESCE(c.name, '') AS creator_name, t.text AS transcript,
                    t.source AS transcript_source
             FROM videos v
             LEFT JOIN creators c ON c.platform=v.platform AND c.creator_id=v.creator_id
             LEFT JOIN transcripts t ON t.platform=v.platform AND t.video_id=v.video_id"""
    where, args = [], []
    if run_id is not None:
        sql += " JOIN run_videos rv ON rv.platform=v.platform AND rv.video_id=v.video_id"
        where.append("rv.run_id=?")
        args.append(run_id)
    elif topic:
        # 只按主题导出：限定在按这个主题采的任务里的视频，以及已经按这个主题判过的视频
        where.append(
            """(EXISTS (SELECT 1 FROM run_videos rv JOIN runs r ON r.run_id=rv.run_id
                        WHERE rv.platform=v.platform AND rv.video_id=v.video_id AND r.topic=?)
                OR EXISTS (SELECT 1 FROM relevance x
                           WHERE x.platform=v.platform AND x.video_id=v.video_id AND x.topic=?))"""
        )
        args += [topic, topic]
    if platform:
        where.append("v.platform=?")
        args.append(platform)
    if where:
        sql += " WHERE " + " AND ".join(where)
    return conn.execute(sql + " ORDER BY v.platform, v.published_at DESC", args).fetchall()


LOCK_FILE = ".export-lock.db"
MANIFEST = ".exported.json"  # 上次导出生成的Markdown文件名清单
VERDICT_LABELS = {"relevant": "相关", "partial": "沾边", "irrelevant": "不相关"}
TOPIC_COLUMNS = ["相关性", "判定理由", "判定来源"]


@dataclass
class ExportResult:
    csv_path: Path
    count: int
    dropped: int = 0  # 按主题导出时被滤掉的条数（不相关的；只要相关时还包括沾边的）
    unjudged: int = 0

    def __iter__(self):  # 兼容「路径, 条数 = export(...)」的写法
        yield self.csv_path
        yield self.count


def safe_name(text: str) -> str:
    return _safe_name(text) or "未命名"


def _verdict(row: sqlite3.Row | None) -> str:
    """这条视频对这个主题的结论。旧版本存的记录没有三档，按是否相关理解。"""
    if row is None or row["status"] != "done":
        return ""
    if row["verdict"]:
        return row["verdict"]
    return "relevant" if row["is_relevant"] else "irrelevant"


def export(
    conn: sqlite3.Connection,
    out_dir: Path,
    platform: str | None = None,
    run_id: int | None = None,
    topic: str | None = None,
    keep: str = "default",
) -> ExportResult:
    """导出表格和每条视频的Markdown。

    给了topic时按主题导出，多出相关性三列；没同时给run_id时，只导出按这个主题采的任务里的
    视频和已经按这个主题判过的视频。keep决定留哪些：
    default：滤掉判为不相关的；relevant：只留判为相关的；all：全留。
    还没判过相关性的视频照常导出（不会被悄悄丢掉），并计入unjudged。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    md_dir = out_dir / "videos"
    md_dir.mkdir(exist_ok=True)
    # 同一个目录同一时间只让一个导出在写：两个一起写会互相删对方刚生成的文件
    # 排队用一个小的SQLite文件做锁：它的文件锁在各个系统上都能用，进程死了锁自动放开
    lock = sqlite3.connect(out_dir / LOCK_FILE, timeout=3600, isolation_level=None)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        return _export_locked(conn, out_dir, md_dir, platform, run_id, topic, keep)
    finally:
        lock.close()


def _previous_files(manifest: Path) -> set[str]:
    """上次导出时程序自己生成了哪些文件。清单有一点不对劲就当它不存在：宁可不清，不可误删。"""
    try:
        names = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    ok = isinstance(names, list) and all(
        isinstance(n, str) and n.endswith(".md") and Path(n).name == n and "\\" not in n
        for n in names
    )
    return set(names) if ok else set()


def _export_locked(conn, out_dir, md_dir, platform, run_id, topic, keep) -> ExportResult:
    manifest = out_dir / MANIFEST
    previous = _previous_files(manifest)  # 只清这份清单里的，手放进去的文件不碰

    rows = []
    dropped = unjudged = 0
    judged: dict[tuple[str, str], sqlite3.Row | None] = {}
    for r in _rows(conn, platform, run_id, topic):
        if topic:
            rel = conn.execute(
                "SELECT * FROM relevance WHERE platform=? AND video_id=? AND topic=?",
                (r["platform"], r["video_id"], topic),
            ).fetchone()
            verdict = _verdict(rel)
            if not verdict:
                unjudged += 1
            elif (keep == "default" and verdict == "irrelevant") or (
                keep == "relevant" and verdict != "relevant"
            ):
                dropped += 1
                continue
            judged[(r["platform"], r["video_id"])] = rel
        rows.append(r)

    def topic_cells(r: sqlite3.Row) -> list[str]:
        rel = judged.get((r["platform"], r["video_id"]))
        verdict = _verdict(rel)
        if not verdict:
            return ["未判", "", ""]
        return [VERDICT_LABELS.get(verdict, verdict), rel["reason"], rel["model"]]

    csv_path = out_dir / "videos.csv"
    # utf-8-sig：Excel直接打开不乱码
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([label for _, label in COLUMNS] + (TOPIC_COLUMNS if topic else []))
        for r in rows:
            d = dict(r)
            d["published"] = _fmt_time(r["published_at"])
            d["has_transcript"] = "是" if r["transcript"] else "否"
            cells = ["" if d.get(k) is None else d.get(k) for k, _ in COLUMNS]
            w.writerow(cells + (topic_cells(r) if topic else []))

    written: set[str] = set()
    for r in rows:
        comments = conn.execute(
            """SELECT author_name, text, likes FROM comments
               WHERE platform=? AND video_id=? ORDER BY likes DESC""",
            (r["platform"], r["video_id"]),
        ).fetchall()
        lines = [
            f"# {r['title'] or r['video_id']}",
            "",
            f"- 平台：{r['platform']}",
            f"- 博主：{r['creator_name']}",
            f"- 发布时间：{_fmt_time(r['published_at'])}",
            f"- 链接：{r['url']}",
            f"- 点赞：{r['likes'] if r['likes'] is not None else ''}",
        ]
        if topic:
            label, reason, _ = topic_cells(r)
            lines.append(f"- 主题「{topic}」：{label}" + (f"，{reason}" if reason else ""))
        lines += [
            "",
            "## 逐字稿",
            "",
            r["transcript"] or "（还没有）",
            "",
            f"## 评论（{len(comments)}条）",
            "",
        ]
        lines += [f"- {c['author_name']}（{c['likes'] or 0}赞）：{c['text']}" for c in comments]
        name = f"{r['platform']}_{r['video_id']}_{_safe_name(r['title'])}.md"
        (md_dir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.add(name)

    # 新的都写好了，再清掉上次有、这次没有的（比如这次被滤掉的视频），最后更新清单
    for name in previous - written:
        (md_dir / name).unlink(missing_ok=True)
    # 临时文件用系统给的不重名的名字，不会盖掉目录里已有的文件
    fd, tmp = tempfile.mkstemp(prefix=".exported-", suffix=".tmp", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(sorted(written), f, ensure_ascii=False)
        os.replace(tmp, manifest)
    finally:
        Path(tmp).unlink(missing_ok=True)

    return ExportResult(csv_path, len(rows), dropped, unjudged)
