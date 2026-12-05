"""可重建的逐字段搜索文本；用SQLite字面匹配，按视频返回命中位置附近的摘录。"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass

from .preprocess import extract_caption, normalize_text

# 连续或以空白隔开的一组标签也可能被同一个搜索词命中。
_XHS_TAG = r"#[^#\n]+?\[话题\]#"
_TAG_GROUPS = {
    "xiaohongshu": re.compile(rf"(?:{_XHS_TAG}\s*)+"),
    "douyin": re.compile(r"(?:#\w+\s*)+"),
}
# 小红书没有标题时取正文首行前80字，末尾的标签可能被截掉「[话题]#」。
_TITLE_TAG_GROUPS = {
    **_TAG_GROUPS,
    "xiaohongshu": re.compile(rf"(?:{_XHS_TAG}\s*)*#[^#\n]*\Z|(?:{_XHS_TAG}\s*)+"),
}


@dataclass
class SearchHit:
    field: str
    snippet: str
    tag_only: bool = False


@dataclass
class SearchResult:
    platform: str
    video_id: str
    title: str
    url: str
    hits: list[SearchHit]


def index_text(
    conn: sqlite3.Connection,
    platform: str,
    video_id: str,
    field: str,
    text: str,
    comment_id: str = "",
) -> None:
    """跟随调用方事务；替换为空也必须覆盖旧值。"""
    conn.execute(
        """INSERT OR REPLACE INTO search_text (platform, video_id, field, comment_id, text)
                    VALUES (?, ?, ?, ?, ?)""",
        (platform, video_id, field, comment_id, normalize_text(text)),
    )


def index_metadata(
    conn: sqlite3.Connection, platform: str, video_id: str, title: str, raw: object
) -> None:
    index_text(conn, platform, video_id, "title", title)
    index_text(conn, platform, video_id, "caption", extract_caption(platform, raw))


def rebuild(conn: sqlite3.Connection) -> int:
    """从原文重建，不改源表。独立调用会提交；在迁移等外层事务里不提前提交。"""
    conn.execute("SAVEPOINT rebuild_search")
    try:
        conn.execute("DELETE FROM search_text")
        n = 0
        for platform, vid, title, raw_json in conn.execute(
            "SELECT platform, video_id, title, raw_json FROM videos"
        ):
            try:
                raw = json.loads(raw_json)
            except (ValueError, TypeError, RecursionError):
                raw = None  # 老库里不能解码的原始数据保留，标题等字段照常参与检索
            index_metadata(conn, platform, vid, title, raw)
            n += 1
        for platform, vid, text in conn.execute("SELECT platform, video_id, text FROM transcripts"):
            index_text(conn, platform, vid, "transcript", text)
        for platform, vid, cid, text in conn.execute(
            "SELECT platform, video_id, comment_id, text FROM comments"
        ):
            index_text(conn, platform, vid, "comment", text, cid)
        conn.execute("RELEASE rebuild_search")
    except BaseException:
        conn.execute("ROLLBACK TO rebuild_search")
        conn.execute("RELEASE rebuild_search")
        raise
    return n


def _hit(platform: str, field: str, text: str, query: str) -> SearchHit:
    first = pos = text.index(query)
    width = len(query)
    tags = {"title": _TITLE_TAG_GROUPS, "caption": _TAG_GROUPS}.get(field, {}).get(platform)
    if tags is not None:
        for tag in tags.finditer(text):
            if pos < tag.start():
                break
            if pos + width <= tag.end():
                # 跳过完全落在标签内的命中，同时保留跨出标签边界的匹配。
                pos = text.find(query, tag.end() - width + 1)
                if pos == -1:
                    break
    tag_only = pos == -1
    if tag_only:
        pos = first
    start = max(0, pos - 32)
    end = pos + width + 32
    snippet = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    return SearchHit(field, snippet, tag_only)


def search(
    conn: sqlite3.Connection, query: str, *, platform: str | None = None, limit: int = 20
) -> list[SearchResult]:
    query = normalize_text(query)
    if not query.strip():
        raise ValueError("搜索词不能为空")
    if limit <= 0:
        raise ValueError("limit必须大于0")

    # 每个字段保留一个摘录；多条评论命中时按评论ID固定选择。
    platform_filter = "AND platform=:platform" if platform is not None else ""
    rows = conn.execute(
        f"""WITH matches AS (
            SELECT platform, video_id, field, MIN(comment_id) AS comment_id FROM search_text
            WHERE instr(text, :query)>0 {platform_filter} GROUP BY platform, video_id, field
        )
        SELECT v.platform, v.video_id, v.title, v.url, m.field, s.text
        FROM matches m JOIN videos v USING (platform, video_id)
        JOIN search_text s USING (platform, video_id, field, comment_id)
        ORDER BY v.platform, v.video_id, CASE m.field WHEN 'title' THEN 1 WHEN 'caption' THEN 2
             WHEN 'transcript' THEN 3 ELSE 4 END""",
        {"query": query, "platform": platform},
    )
    results: list[SearchResult] = []
    title_text: str | None = None
    for plat, vid, title, url, field, text in rows:
        if not results or (plat, vid) != (results[-1].platform, results[-1].video_id):
            results.append(SearchResult(plat, vid, title, url, []))
            title_text = None
        if field == "title":
            title_text = text
        elif field == "caption" and text == title_text:
            # 抖音等没有单独标题的平台，title和caption归一化后完全相同，跳过重复摘录
            continue
        results[-1].hits.append(_hit(plat, field, text, query))

    # 有任一标题、逐字稿或文案正文命中的视频排前。同类保留SQL的原有顺序。
    results.sort(
        key=lambda result: (
            not any(
                hit.field in ("title", "transcript", "caption") and not hit.tag_only
                for hit in result.hits
            )
        )
    )
    return results[:limit]
