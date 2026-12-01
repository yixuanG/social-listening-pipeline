"""导出：一张汇总表格，外加每条视频一份Markdown。"""

from __future__ import annotations

import csv
import re
import sqlite3
from datetime import UTC, datetime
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
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M") if ts else ""


def _safe_name(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("_")[:60]


def _rows(conn: sqlite3.Connection, platform: str | None, run_id: int | None) -> list[sqlite3.Row]:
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
    if platform:
        where.append("v.platform=?")
        args.append(platform)
    if where:
        sql += " WHERE " + " AND ".join(where)
    return conn.execute(sql + " ORDER BY v.platform, v.published_at DESC", args).fetchall()


def export(
    conn: sqlite3.Connection,
    out_dir: Path,
    platform: str | None = None,
    run_id: int | None = None,
) -> tuple[Path, int]:
    """返回（表格文件路径，导出的视频数）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    md_dir = out_dir / "videos"
    md_dir.mkdir(exist_ok=True)
    rows = _rows(conn, platform, run_id)

    csv_path = out_dir / "videos.csv"
    # utf-8-sig：Excel直接打开不乱码
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([label for _, label in COLUMNS])
        for r in rows:
            d = dict(r)
            d["published"] = _fmt_time(r["published_at"])
            d["has_transcript"] = "是" if r["transcript"] else "否"
            w.writerow(["" if d.get(k) is None else d.get(k) for k, _ in COLUMNS])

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

    return csv_path, len(rows)
