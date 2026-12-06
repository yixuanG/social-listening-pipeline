"""给WorkBuddy等支持MCP的AI助手用的只读接口：检索本地资料库，读视频信息、逐字稿和评论。

走标准输入输出，一行一条JSON-RPC消息，只用标准库。标准输出只写协议消息，其他提示写到标准错误。
每次调用都用只读方式重新打开库：采集同时在写也不冲突，新入库的内容下一次调用就能查到。
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import sqlite3
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config as config_mod
from . import db, search
from .models import PLATFORMS
from .preprocess import extract_caption, normalize_text, normalize_with_offsets, tidy_whitespace

SERVER_NAME = "social-listening-pipeline"
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PLATFORM_NAMES = {"bilibili": "B站", "douyin": "抖音", "xiaohongshu": "小红书", "channels": "视频号"}
FIELD_NAMES = {"title": "标题", "caption": "平台文案", "transcript": "逐字稿", "comment": "评论"}
TRANSCRIPT_SOURCES = {"platform_subtitle": "平台字幕", "local": "本机语音转写",
                      "external": "外部转写"}
VERDICTS = {"relevant": "相关", "partial": "沾边", "irrelevant": "不相关"}
# 旧版本存的结论没有三档，只有is_relevant；口径同export._verdict
_VERDICT_SQL = ("CASE WHEN verdict != '' THEN verdict WHEN is_relevant=1 THEN 'relevant' "
                "WHEN is_relevant=0 THEN 'irrelevant' ELSE '' END")
CHINA_TZ = timezone(timedelta(hours=8))  # 四个平台都是国内平台，日期按北京时间给

EVIDENCE = "正文证据"
LEAD = "仅线索"
UNVERIFIED = "视频里说的考试资讯、数据是博主的说法，没有经过核实。"

INSTRUCTIONS = f"""这是一个本地短视频资料库（B站、抖音、小红书、视频号），存着视频的基本信息、平台文案、口播逐字稿和热门评论。
用法：
1. 先用search_videos按关键词找视频。它只认字面、不懂同义词：搜不到或太少时，换更短、更具体的词再搜（比如「贵州省考」「进面」「申论」），也可以拆成几个词分别搜。
2. 结果里evidence为「{EVIDENCE}」的，说明标题、平台文案或逐字稿里出现了这个词；「{LEAD}」只在话题标签或评论里出现，不能据此说视频在讲这个主题。
3. 要引用原话时，用find_in_video取这条视频里所有命中处的上下文，或用get_video读整篇逐字稿和评论。
4. 回答时给出处：视频标题、平台、博主、发布日期和链接。{UNVERIFIED}
5. 想知道库里有什么，用library_overview；按平台、批次、博主浏览用list_videos。
6. 用户想自己翻看结果、看整篇逐字稿时，用open_workbench打开检索面板（可以带上搜索词）。
7. 做选题、同行盘点、想标题和开头时，先用topic_brief拿到一个话题的全貌（谁做过、哪些数据好、开头怎么说、观众在评论里问什么），再按需读具体视频。"""

_PLATFORM_PROP = {
    "type": "string",
    "enum": list(PLATFORMS),
    "description": "平台：bilibili=B站，douyin=抖音，xiaohongshu=小红书，channels=视频号",
}
_VIDEO_PROPS = {
    "platform": _PLATFORM_PROP,
    "video_id": {"type": "string", "description": "视频编号，取自search_videos或list_videos的结果"},
}
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}

# 检索面板（MCP Apps）：同一份网页也给浏览器用，见 ui_server.py 和 web/
UI_URI = "ui://social-listening/workbench"
UI_MIME = "text/html;profile=mcp-app"
# 新旧两种写法都给，兼容不同版本的宿主；workbuddy那一项让它开在侧边面板里
UI_TOOL_META = {
    "ui": {"resourceUri": UI_URI},
    "ui/resourceUri": UI_URI,
    "workbuddy": {"ui": {"launchSurface": "panel"}},
}
WORKBENCH_FIRST_PAGE = 20

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_videos",
        "title": "检索视频",
        "description": (
            "在本地视频资料库里按字面检索标题、平台文案、逐字稿和评论，按视频返回命中来源和原文摘录。"
            f"只认字面、不懂同义词，搜不到时换更短更具体的词。evidence为「{EVIDENCE}」的排在前面；"
            f"「{LEAD}」只在话题标签或评论里出现过这个词。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索词，按字面匹配，例如「申论」「贵州省考」"},
                "platform": _PLATFORM_PROP,
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10,
                          "description": "最多返回多少条视频"},
                "offset": {"type": "integer", "minimum": 0, "default": 0,
                           "description": "从第几条开始返回（0起），用上一次返回的next_offset接着取"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "find_in_video",
        "title": "在一条视频里找原话",
        "description": (
            "在一条视频的标题、平台文案、逐字稿和评论里找出某个词的每一处，给出前后文，"
            "并标出在逐字稿里的大致位置。适合摘引原话。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_VIDEO_PROPS,
                "query": {"type": "string", "description": "要找的词，按字面匹配"},
                "context_chars": {"type": "integer", "minimum": 10, "maximum": 300, "default": 80,
                                  "description": "每处命中前后各取多少字"},
                "max_hits": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "required": ["platform", "video_id", "query"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "get_video",
        "title": "读一条视频",
        "description": (
            "读取一条视频的基本信息、平台文案、逐字稿（可分段读）、热门评论和主题相关性结论。"
            "逐字稿较长时，用返回的next_offset作为transcript_offset接着读。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_VIDEO_PROPS,
                "transcript_offset": {"type": "integer", "minimum": 0, "default": 0,
                                      "description": "逐字稿从第几个字开始读"},
                "transcript_chars": {"type": "integer", "minimum": 0, "maximum": 30000,
                                     "default": 8000,
                                     "description": "这次最多读多少字逐字稿；填0不读逐字稿"},
                "comments_limit": {"type": "integer", "minimum": 0, "maximum": 100, "default": 20,
                                   "description": "按点赞数取前多少条评论；填0不读评论"},
            },
            "required": ["platform", "video_id"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "list_videos",
        "title": "浏览视频",
        "description": "按平台、采集批次、博主名浏览库里的视频，按发布时间从新到旧排列。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "platform": _PLATFORM_PROP,
                "run_id": {"type": "integer", "description": "采集批次编号，见library_overview"},
                "creator": {"type": "string", "description": "博主名，包含这几个字即可"},
                "has_transcript": {"type": "boolean", "description": "只看有或没有逐字稿的"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "open_workbench",
        "title": "打开检索面板",
        "description": (
            "打开可视化检索面板，让用户自己翻结果、看逐字稿、复制原话和出处。"
            "用户想自己看、想浏览更多结果、想核对某条视频的原话，或要求「打开面板/界面」时用；"
            "只需要回答问题时直接用search_videos。给了query会预先搜好；"
            "再给platform和video_id会直接打开那条视频的详情，命中处高亮。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "预先搜的词，可不填"},
                "platform": _PLATFORM_PROP,
                "video_id": {"type": "string",
                             "description": "直接打开这条视频的详情（要同时给platform）"},
            },
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
        "_meta": UI_TOOL_META,
    },
    {
        "name": "topic_brief",
        "title": "话题全貌（做选题用）",
        "description": (
            "一次拿到一个话题在库里的全貌，给选题、同行盘点、标题和开头参考用："
            "讲到这个词的视频按点赞排序（含博主、日期、时长、逐字稿开头一段）、做过这个话题的博主、"
            "按月份的发布数量、这些视频评论区里观众提的问题（按点赞排序）。"
            "视频和提问都标了属于考试的哪一块（行测各模块、申论各题型、面试、备考规划、选岗考情），"
            "并按块统计提问数。全部由程序统计，带出处。只认字面，换几个具体说法分别调用效果更好。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "话题词，按字面匹配，例如「进面」「申论」"},
                "platform": _PLATFORM_PROP,
                "top_videos": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10,
                               "description": "列出多少条点赞最高的视频"},
                "questions": {"type": "integer", "minimum": 0, "maximum": 50, "default": 15,
                              "description": "列出多少条观众提问"},
                "max_minutes": {"type": "integer", "minimum": 1, "maximum": 600,
                                "description": "只看不超过这么多分钟的视频（找短视频参考时用，比如5）；"
                                               "同时去掉整套课程的合集。时长不详的照常算"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "library_overview",
        "title": "资料库概况",
        "description": "看资料库里各平台有多少视频、多少有逐字稿和评论，以及最近的采集批次和主题。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": _READ_ONLY,
    },
]


class ToolError(Exception):
    """给调用方看的错误：作为工具结果返回，不当成协议错误。"""


class Library:
    def __init__(self, config_path: Path | None = None, db_path: Path | None = None) -> None:
        self.config_path = config_path
        self.db_path = db_path

    def open(self) -> sqlite3.Connection:
        path = self.db_path.expanduser() if self.db_path is not None else self._config().db_path
        if not path.exists():
            raise ToolError(f"资料库还没有建：{path}。先在命令行运行一次 cpipe init")
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > db.SCHEMA_VERSION:
                raise ToolError("资料库比这份程序新，请更新代码")
            if version < db.SCHEMA_VERSION:
                raise ToolError("资料库需要升级：在命令行运行一次 cpipe status，会自动升级")
        except BaseException:
            conn.close()
            raise
        return conn

    def _config(self) -> config_mod.Config:
        try:
            return config_mod.load(self.config_path)
        except (config_mod.ConfigError, tomllib.TOMLDecodeError, OSError) as e:
            raise ToolError(f"配置有问题：{e}") from e

    def name(self) -> str:
        """数据目录名；目录就叫data时用上一级的名字，好分清是哪个库。"""
        if self.db_path is not None:
            data_dir = self.db_path.expanduser().resolve().parent
            return data_dir.parent.name if data_dir.name == "data" else data_dir.name
        try:
            data_dir = self._config().data_dir
        except ToolError:
            return ""
        return data_dir.parent.name if data_dir.name == "data" else data_dir.name


def _date(ts: int | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, CHINA_TZ).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


def _short(text: str, limit: int = 80) -> str:
    """抖音等平台没有单独的标题，整段文案就是标题；列表里只放开头。"""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit] + "…"


def _str_arg(args: dict, key: str, required: bool = False) -> str | None:
    value = args.get(key)
    if value is None:
        if required:
            raise ToolError(f"缺少参数{key}")
        return None
    if not isinstance(value, str):
        raise ToolError(f"参数{key}要是文字")
    return value


_INT_CEILING = 10**9  # 再大的编号和位置都用不到；也避免超出SQLite整数范围


def _int_arg(args: dict, key: str, default: int, low: int, high: int = _INT_CEILING) -> int:
    value = args.get(key)
    if value is None:  # 有的客户端把没填的可选参数传成null
        value = default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"参数{key}要是整数")
    if not low <= value <= high:
        raise ToolError(f"参数{key}要在{low}到{high}之间")
    return value


def _platform_arg(args: dict, required: bool = False) -> str | None:
    platform = _str_arg(args, "platform", required)
    if platform is not None and platform not in PLATFORMS:
        raise ToolError(f"不认识的平台：{platform}。可选：{'、'.join(PLATFORMS)}")
    return platform


def _video_basics(conn: sqlite3.Connection, keys: list[tuple[str, str]]) -> dict[tuple, dict]:
    """批量取博主名、发布日期、有没有逐字稿。"""
    out: dict[tuple, dict] = {}
    for platform, video_id in keys:
        row = conn.execute(
            """SELECT COALESCE(c.name, '') AS creator, v.published_at,
                      t.video_id IS NOT NULL AS has_transcript
               FROM videos v
               LEFT JOIN creators c ON c.platform=v.platform AND c.creator_id=v.creator_id
               LEFT JOIN transcripts t ON t.platform=v.platform AND t.video_id=v.video_id
               WHERE v.platform=? AND v.video_id=?""",
            (platform, video_id),
        ).fetchone()
        if row is not None:
            out[(platform, video_id)] = {
                "creator": row["creator"],
                "published": _date(row["published_at"]),
                "has_transcript": bool(row["has_transcript"]),
            }
    return out


def _is_evidence(result: search.SearchResult) -> bool:
    return any(h.field in ("title", "caption", "transcript") and not h.tag_only
               for h in result.hits)


def tool_search_videos(conn: sqlite3.Connection, args: dict) -> dict:
    query = _str_arg(args, "query", required=True)
    platform = _platform_arg(args)
    limit = _int_arg(args, "limit", 10, 1, 50)
    offset = _int_arg(args, "offset", 0, 0)
    if not normalize_text(query).strip():
        raise ToolError("搜索词不能为空")
    # 先取全部命中再截断，好告诉调用方一共有多少条、各占多少
    everything = search.search(conn, query, platform=platform, limit=1_000_000)
    shown = everything[offset:offset + limit]
    basics = _video_basics(conn, [(r.platform, r.video_id) for r in shown])
    results = []
    for r in shown:
        extra = basics.get((r.platform, r.video_id), {})
        results.append({
            "platform": r.platform,
            "platform_name": PLATFORM_NAMES.get(r.platform, r.platform),
            "video_id": r.video_id,
            "title": _short(r.title),
            "url": r.url,
            "creator": extra.get("creator", ""),
            "published": extra.get("published"),
            "has_transcript": extra.get("has_transcript", False),
            "evidence": EVIDENCE if _is_evidence(r) else LEAD,
            "hits": [
                {
                    "source": FIELD_NAMES.get(h.field, h.field) + ("（仅话题标签）" if h.tag_only else ""),
                    "snippet": h.snippet,
                }
                for h in r.hits
            ],
        })
    evidence = sum(1 for r in everything if _is_evidence(r))
    by_platform: dict[str, int] = {}
    for r in everything:
        name = PLATFORM_NAMES.get(r.platform, r.platform)
        by_platform[name] = by_platform.get(name, 0) + 1
    note = "按字面匹配，不懂同义词。"
    if not everything:
        note += "没有命中：换更短、更具体的词，或拆成几个词分别搜。"
    elif evidence == 0:
        note += "命中的都只在话题标签或评论里，不能说明视频在讲这个主题；可以换个更具体的说法再搜。"
    return {
        "query": query,
        "matched_videos": len(everything),
        "evidence_videos": evidence,
        "lead_only_videos": len(everything) - evidence,
        "by_platform": by_platform,
        "returned": len(results),
        "offset": offset,
        "next_offset": offset + len(results) if offset + len(results) < len(everything) else None,
        "note": note,
        "results": results,
    }


def _get_video_row(conn: sqlite3.Connection, args: dict) -> sqlite3.Row:
    platform = _platform_arg(args, required=True)
    video_id = _str_arg(args, "video_id", required=True)
    row = conn.execute(
        """SELECT v.*, COALESCE(c.name, '') AS creator_name, c.followers AS creator_followers,
                  COALESCE(c.url, '') AS creator_url
           FROM videos v
           LEFT JOIN creators c ON c.platform=v.platform AND c.creator_id=v.creator_id
           WHERE v.platform=? AND v.video_id=?""",
        (platform, video_id),
    ).fetchone()
    if row is None:
        raise ToolError(f"库里没有这条视频：{platform}/{video_id}")
    return row


def _caption(row: sqlite3.Row) -> str:
    try:
        raw = json.loads(row["raw_json"])
    except (ValueError, TypeError, RecursionError):
        return ""
    return extract_caption(row["platform"], raw)


def tool_get_video(conn: sqlite3.Connection, args: dict) -> dict:
    row = _get_video_row(conn, args)
    offset = _int_arg(args, "transcript_offset", 0, 0)
    chars = _int_arg(args, "transcript_chars", 8000, 0, 30000)
    comments_limit = _int_arg(args, "comments_limit", 20, 0, 100)
    platform, video_id = row["platform"], row["video_id"]
    out: dict[str, Any] = {
        "platform": platform,
        "platform_name": PLATFORM_NAMES.get(platform, platform),
        "video_id": video_id,
        "title": row["title"],
        "url": row["url"],
        "creator": {"name": row["creator_name"], "followers": row["creator_followers"],
                    "url": row["creator_url"]},
        "published": _date(row["published_at"]),
        "duration_seconds": row["duration_seconds"],
        "likes": row["likes"],
        "comments_count": row["comments_count"],
        "favorites": row["favorites"],
        "shares": row["shares"],
        "views": row["views"],
        "caption": _caption(row),
        "note": "数字为空表示平台没给或没取到，不是0。" + UNVERIFIED,
    }
    t = conn.execute(
        "SELECT text, source, model FROM transcripts WHERE platform=? AND video_id=?",
        (platform, video_id),
    ).fetchone()
    if t is None:
        out["transcript"] = None
    else:
        text = t["text"]
        end = min(len(text), offset + chars)
        out["transcript"] = {
            "source": TRANSCRIPT_SOURCES.get(t["source"], t["source"]),
            "total_chars": len(text),
            "offset": offset,
            "text": text[offset:end] if chars else "",
            "next_offset": end if chars and end < len(text) else None,
        }
    if comments_limit:
        rows = conn.execute(
            """SELECT author_name, text, likes, published_at, parent_id FROM comments
               WHERE platform=? AND video_id=?
               ORDER BY likes IS NULL, likes DESC, comment_id LIMIT ?""",
            (platform, video_id, comments_limit),
        ).fetchall()
        out["comments"] = [
            {"author": c["author_name"], "text": c["text"], "likes": c["likes"],
             "published": _date(c["published_at"]), "is_reply": bool(c["parent_id"])}
            for c in rows
        ]
    out["relevance"] = [
        {"topic": r["topic"], "verdict": VERDICTS.get(r["verdict"], "还没判出来"),
         "reason": r["reason"], "judged_by": "规则" if r["source"] == "rule" else r["model"]}
        for r in conn.execute(
            f"""SELECT topic, {_VERDICT_SQL} AS verdict, reason, source, model FROM relevance
               WHERE platform=? AND video_id=? AND status='done' ORDER BY topic""",
            (platform, video_id),
        )
    ]
    return out


def _occurrences(raw: str, query: str, context: int, limit: int) -> tuple[int, list[dict]]:
    """在统一写法后的文字里数出所有命中；摘录取回原文（保留大小写、全半角），方便原样引用。

    已经完整落在上一段摘录里的命中不再单独摘一段。
    """
    text = normalize_text(raw)
    mapping: list = []  # 第一次真要摘录时才算原文位置：大多数评论根本没命中

    def excerpt(start: int, end: int) -> tuple[str, bool]:
        if not mapping:
            mapping.append(normalize_with_offsets(raw))
        mapped = mapping[0]
        if mapped is None:  # 极少数映射不上的文字：退回统一写法后的摘录，标成不是原文
            piece, verbatim = text[start:end], False
        else:
            _, starts, ends = mapped
            piece, verbatim = tidy_whitespace(raw[starts[start]:ends[end - 1]]), True
        return ("…" if start else "") + piece + ("…" if end < len(text) else ""), verbatim

    total, hits, pos, shown_until = 0, [], text.find(query), -1
    while pos != -1:
        total += 1
        if len(hits) < limit and pos + len(query) > shown_until:
            shown_until = pos + len(query) + context
            start, end = max(0, pos - context), min(len(text), pos + len(query) + context)
            piece, verbatim = excerpt(start, end)
            hits.append({
                "position": pos,
                "percent": round(pos * 100 / max(1, len(text))),
                "excerpt": piece,
                # False：这段是统一了大小写、全半角和标点之后的文字，不能当原话引用
                "verbatim": verbatim,
            })
        pos = text.find(query, pos + len(query))
    return total, hits


def tool_find_in_video(conn: sqlite3.Connection, args: dict) -> dict:
    row = _get_video_row(conn, args)
    raw_query = _str_arg(args, "query", required=True)
    query = normalize_text(raw_query)
    if not query.strip():
        raise ToolError("要找的词不能为空")
    context = _int_arg(args, "context_chars", 80, 10, 300)
    budget = _int_arg(args, "max_hits", 20, 1, 100)
    platform, video_id = row["platform"], row["video_id"]
    found: list[dict] = []
    totals: dict[str, int] = {}

    def scan(field: str, text: str, extra: dict | None = None) -> None:
        nonlocal budget
        # 摘录名额用完后仍然计数，counts给的是全部命中数
        total, hits = _occurrences(text, query, context, max(budget, 0))
        if not total:
            return
        totals[FIELD_NAMES[field]] = totals.get(FIELD_NAMES[field], 0) + total
        for h in hits:
            item = {"source": FIELD_NAMES[field], "excerpt": h["excerpt"], "verbatim": h["verbatim"]}
            if field == "transcript":
                item["at_percent"] = h["percent"]
            item.update(extra or {})
            found.append(item)
        budget -= len(hits)

    title = row["title"]
    caption = _caption(row)
    scan("title", title)
    if normalize_text(caption) != normalize_text(title):
        scan("caption", caption)
    t = conn.execute(
        "SELECT text FROM transcripts WHERE platform=? AND video_id=?", (platform, video_id)
    ).fetchone()
    if t is not None:
        scan("transcript", t["text"])
    for c in conn.execute(
        """SELECT author_name, text, likes FROM comments WHERE platform=? AND video_id=?
           ORDER BY likes IS NULL, likes DESC, comment_id""",
        (platform, video_id),
    ):
        scan("comment", c["text"], {"author": c["author_name"], "likes": c["likes"]})
    return {
        "platform": platform,
        "platform_name": PLATFORM_NAMES.get(platform, platform),
        "video_id": video_id,
        "title": _short(row["title"]),
        "url": row["url"],
        "creator": row["creator_name"],
        "published": _date(row["published_at"]),
        "query": raw_query,
        "has_transcript": t is not None,
        "counts": totals,
        "hits": found,
        "note": ("verbatim为true的摘录是原文（只把换行和多余空白排成一行），可以原样引用；"
                 "为false的统一过大小写、全半角和标点，引用前用get_video读原文。at_percent是在逐字稿里大约百分之几的位置。"
                 + ("" if t is not None else "这条视频没有逐字稿，只查了标题、文案和评论。")),
    }


def tool_list_videos(conn: sqlite3.Connection, args: dict) -> dict:
    platform = _platform_arg(args)
    creator = _str_arg(args, "creator")
    has_transcript = args.get("has_transcript")
    if has_transcript is not None and not isinstance(has_transcript, bool):
        raise ToolError("参数has_transcript要是true或false")
    limit = _int_arg(args, "limit", 20, 1, 100)
    offset = _int_arg(args, "offset", 0, 0)
    where, params = [], []
    if platform:
        where.append("v.platform=?")
        params.append(platform)
    if args.get("run_id") is not None:
        run_id = _int_arg(args, "run_id", 0, 0)
        where.append("EXISTS (SELECT 1 FROM run_videos r WHERE r.run_id=? "
                     "AND r.platform=v.platform AND r.video_id=v.video_id)")
        params.append(run_id)
    if creator:
        where.append("instr(COALESCE(c.name, ''), ?)>0")
        params.append(creator)
    if has_transcript is not None:
        where.append("t.video_id IS NOT NULL" if has_transcript else "t.video_id IS NULL")
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    base = f"""FROM videos v
               LEFT JOIN creators c ON c.platform=v.platform AND c.creator_id=v.creator_id
               LEFT JOIN transcripts t ON t.platform=v.platform AND t.video_id=v.video_id
               {clause}"""
    total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
    rows = conn.execute(
        f"""SELECT v.platform, v.video_id, v.title, v.url, v.published_at, v.likes,
                   COALESCE(c.name, '') AS creator, t.video_id IS NOT NULL AS has_transcript
            {base}
            ORDER BY v.published_at IS NULL, v.published_at DESC, v.platform, v.video_id
            LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()
    return {
        "total": total,
        "offset": offset,
        "next_offset": offset + len(rows) if rows and offset + len(rows) < total else None,
        "videos": [
            {"platform": r["platform"], "platform_name": PLATFORM_NAMES.get(r["platform"], r["platform"]),
             "video_id": r["video_id"], "title": _short(r["title"]), "url": r["url"],
             "creator": r["creator"], "published": _date(r["published_at"]),
             "likes": r["likes"], "has_transcript": bool(r["has_transcript"])}
            for r in rows
        ],
    }


def tool_library_overview(conn: sqlite3.Connection, args: dict, library: str = "") -> dict:
    platforms = []
    for r in conn.execute(
        """SELECT v.platform, COUNT(*) AS videos, COUNT(t.video_id) AS with_transcript
           FROM videos v LEFT JOIN transcripts t
             ON t.platform=v.platform AND t.video_id=v.video_id
           GROUP BY v.platform ORDER BY v.platform"""
    ):
        comments = conn.execute(
            "SELECT COUNT(*) FROM comments WHERE platform=?", (r["platform"],)
        ).fetchone()[0]
        platforms.append({
            "platform": r["platform"], "platform_name": PLATFORM_NAMES.get(r["platform"], r["platform"]),
            "videos": r["videos"], "with_transcript": r["with_transcript"], "comments": comments,
        })
    runs = [
        {"run_id": r["run_id"], "platform_name": PLATFORM_NAMES.get(r["platform"], r["platform"]),
         "creator": r["creator"], "topic": r["topic"],
         "started": _date(r["started_at"]), "finished": r["finished_at"] is not None,
         "videos": r["videos"]}
        for r in conn.execute(
            """SELECT r.*, (SELECT COUNT(*) FROM run_videos x WHERE x.run_id=r.run_id) AS videos
               FROM runs r ORDER BY r.run_id DESC LIMIT 10"""
        )
    ]
    topics = [
        {"topic": r["topic"], "relevant": r["relevant"], "partial": r["partial"],
         "irrelevant": r["irrelevant"]}
        for r in conn.execute(
            f"""SELECT topic, SUM(v='relevant') AS relevant, SUM(v='partial') AS partial,
                       SUM(v='irrelevant') AS irrelevant
                FROM (SELECT topic, {_VERDICT_SQL} AS v FROM relevance WHERE status='done')
                GROUP BY topic ORDER BY topic"""
        )
    ]
    return {
        "library": library,
        "total_videos": sum(p["videos"] for p in platforms),
        "platforms": platforms,
        "recent_runs": runs,
        "relevance_by_topic": topics,
    }


# 评论里像在提问的：问号，或者常见的提问说法
_QUESTION = re.compile(
    r"[?？]|怎么|如何|吗|能不能|可不可以|有没有|求问|请问|哪个|哪些|多少|是不是|要不要|该不该|咋"
)
_OPENING_CHARS = 120

# 按关键词把视频和提问归到考试的哪一块。教学类在前，选岗考情放最后
EXAM_AREAS: list[tuple[str, re.Pattern[str]]] = [(name, re.compile(words)) for name, words in [
    ("行测·言语理解", r"言语|片段阅读|逻辑填空|选词填空|语句排序|成语|主旨题"),
    ("行测·数量关系", r"数量关系|数学运算|工程问题|行程问题|排列组合|概率题|概率问题|数字推理|数资"),
    ("行测·判断推理", r"判断推理|图形推理|图推|定义判断|类比推理|逻辑判断|逻辑题|翻译推理"),
    ("行测·资料分析", r"资料分析|资料题|增长率|增长量|比重|速算|数资"),
    ("行测·常识和政治理论", r"常识|政治理论|时政"),
    ("行测（总体）", r"行测"),
    ("申论·归纳概括", r"归纳概括|概括题|总括词|要点概括"),
    ("申论·综合分析", r"综合分析"),
    ("申论·提出对策", r"提出对策|对策题|写对策"),
    ("申论·公文写作", r"贯彻执行|公文|应用文|情况汇报|倡议书|讲话稿"),
    ("申论·大作文", r"大作文|文章写作|议论文"),
    ("申论（总体）", r"申论"),
    ("面试", r"面试|结构化|无领导|半结构"),
    ("备考规划", r"备考|规划|零基础|小白|刷题|题量|备考计划|学习计划|复习|提速|正确率"),
    ("选岗和考情", r"选岗|岗位|进面|分数线|报名人数|招录|竞争比|多少分|几分(?!钟)|报班|课程"),
]]
# 整套课程的合集：B站多P视频只给第一集的时长，按时长筛不掉，看标题认
# 只认明确是整套课程的说法；「易错成语合集」「3分钟一口气讲完」这类短视频照常算
_COMPILATION = re.compile(r"全\s*\d+\s*[集节讲期]|\d+\s*集全|全集|系统课|课程合集|全套课")
_AREA_OPENING_CHARS = 300  # 长逐字稿什么都会提到：只看标题和开头一段来归类


def exam_areas(text: str) -> list[str]:
    """一段文字涉及考试的哪几块。具体模块命中了，就不再标同一科的「总体」。"""
    hits = [name for name, pattern in EXAM_AREAS if pattern.search(text)]
    for subject in ("行测", "申论"):
        if any(h.startswith(subject + "·") for h in hits):
            hits = [h for h in hits if h != f"{subject}（总体）"]
    return hits


def _opening(text: str | None) -> str | None:
    """逐字稿开头一段（口播的前十几秒），空白压成一个空格。"""
    if not text:
        return None
    line = " ".join(text.split())
    return line[:_OPENING_CHARS] + ("…" if len(line) > _OPENING_CHARS else "")


_BATCH = 500  # 一次IN查询带多少个视频编号（SQLite变量数上限以内）
_UNKNOWN_CREATOR = "（未知博主）"


def _batched(conn: sqlite3.Connection, sql: str, keys: list[tuple[str, str]]):
    """按平台分批跑「... WHERE platform=? AND video_id IN (...)」，避免一条视频一次查询。"""
    by_platform: dict[str, list[str]] = {}
    for plat, vid in keys:
        by_platform.setdefault(plat, []).append(vid)
    for plat, ids in by_platform.items():
        for i in range(0, len(ids), _BATCH):
            chunk = ids[i:i + _BATCH]
            marks = ",".join("?" * len(chunk))
            yield from conn.execute(sql.format(ids=marks), [plat, *chunk])


def _question_key(text: str) -> str:
    """去重用：统一写法，去掉句末标点（「能进面吗？」和「能进面吗」算同一条）。"""
    return normalize_text(text).rstrip("?？!！。，,.~～ ")


def tool_topic_brief(conn: sqlite3.Connection, args: dict) -> dict:
    query = _str_arg(args, "query", required=True)
    platform = _platform_arg(args)
    top_n = _int_arg(args, "top_videos", 10, 1, 30)
    question_n = _int_arg(args, "questions", 15, 0, 50)
    max_minutes = args.get("max_minutes")
    if max_minutes is not None:
        max_minutes = _int_arg(args, "max_minutes", 0, 1, 600)
    if not normalize_text(query).strip():
        raise ToolError("话题词不能为空")
    matched = search.search(conn, query, platform=platform, limit=1_000_000)
    evidence = [r for r in matched if _is_evidence(r)]
    sources = {(r.platform, r.video_id): [FIELD_NAMES.get(h.field, h.field) for h in r.hits
                                          if not h.tag_only] for r in evidence}

    # 先只取排序和聚合要用的列；逐字稿只给排在前面的几条取开头
    rows: dict[tuple[str, str], sqlite3.Row] = {}
    for row in _batched(conn, """
            SELECT v.platform, v.video_id, v.title, v.url, v.published_at, v.duration_seconds,
                   v.likes, v.comments_count, v.favorites, v.shares,
                   COALESCE(c.name, '') AS creator, COALESCE(v.creator_id, '') AS creator_id
            FROM videos v
            LEFT JOIN creators c ON c.platform=v.platform AND c.creator_id=v.creator_id
            WHERE v.platform=? AND v.video_id IN ({ids})""", list(sources)):
        if max_minutes is not None and (
            _COMPILATION.search(row["title"])
            or (row["duration_seconds"] is not None and row["duration_seconds"] > max_minutes * 60)
        ):
            continue
        rows[(row["platform"], row["video_id"])] = row

    ranked = sorted(rows.values(), key=lambda v: (v["likes"] is None, -(v["likes"] or 0),
                                                 v["platform"], v["video_id"]))[:top_n]
    openings = {
        (t["platform"], t["video_id"]): t["head"]
        for t in _batched(conn, f"""
            SELECT platform, video_id, substr(text, 1, {_AREA_OPENING_CHARS * 2}) AS head
            FROM transcripts WHERE platform=? AND video_id IN ({{ids}})""",
            [(v["platform"], v["video_id"]) for v in ranked])
    }
    top = []
    for v in ranked:
        head = openings.get((v["platform"], v["video_id"]))
        top.append({
            "platform_name": PLATFORM_NAMES.get(v["platform"], v["platform"]),
            "platform": v["platform"],
            "video_id": v["video_id"],
            "title": _short(v["title"]),
            "url": v["url"],
            "creator": v["creator"],
            "published": _date(v["published_at"]),
            "duration_seconds": v["duration_seconds"],
            "likes": v["likes"],
            "comments_count": v["comments_count"],
            "favorites": v["favorites"],
            "shares": v["shares"],
            "matched_in": sources.get((v["platform"], v["video_id"]), []),
            "areas": exam_areas(v["title"] + " " + (head or "")[:_AREA_OPENING_CHARS]),
            "compilation": bool(_COMPILATION.search(v["title"])),
            "opening": _opening(head),
        })

    creators: dict[tuple[str, str], dict] = {}
    unknown_creator_videos = 0
    for v in rows.values():
        if not v["creator"]:
            unknown_creator_videos += 1  # 不知道是谁发的：不进博主排行，单独计数
            continue
        # 按账号算，不按昵称：不同账号可能同名
        key = (v["platform"], v["creator_id"] or v["creator"])
        c = creators.get(key)
        if c is None:
            c = creators[key] = {
                "platform_name": PLATFORM_NAMES.get(v["platform"], v["platform"]),
                "creator": v["creator"], "videos": 0, "best_likes": v["likes"],
                "best_title": _short(v["title"]), "best_url": v["url"],
            }
        elif v["likes"] is not None and (c["best_likes"] is None or v["likes"] > c["best_likes"]):
            c["best_likes"], c["best_title"], c["best_url"] = v["likes"], _short(v["title"]), v["url"]
        c["videos"] += 1
    creator_list = sorted(creators.values(), key=lambda c: (
        -c["videos"], c["best_likes"] is None, -(c["best_likes"] or 0), c["creator"]))[:15]

    timeline: dict[str, int] = {}
    for v in rows.values():
        month = (_date(v["published_at"]) or "")[:7] or "日期不详"
        timeline[month] = timeline.get(month, 0) + 1

    # 观众提问：同一平台里同一个问题出现多次时留点赞最高的那条，全部扫完再排序。
    # 不跨平台合并：各平台的点赞不能比，合并会把另一个平台的出处丢掉
    best: dict[str, tuple] = {}
    if rows:
        for c in _batched(conn, """
                SELECT platform, video_id, text, likes FROM comments
                WHERE platform=? AND video_id IN ({ids}) AND length(text) >= 6""", list(rows)):
            text = " ".join(c["text"].split())
            if not 6 <= len(text) <= 200 or not _QUESTION.search(text):
                continue
            key = (c["platform"], _question_key(text))
            rank = (c["likes"] is None, -(c["likes"] or 0))
            if key not in best or rank < best[key][0]:
                best[key] = (rank, c["likes"], text, rows[(c["platform"], c["video_id"])])
    candidates = sorted(best.values(), key=lambda b: (b[0], b[2]))
    questions = [{
        "question": text, "likes": likes, "areas": exam_areas(text),
        "under_video": _short(v["title"], 40), "url": v["url"],
        "platform_name": PLATFORM_NAMES.get(v["platform"], v["platform"]),
        "platform": v["platform"], "video_id": v["video_id"],
        "creator": v["creator"], "published": _date(v["published_at"]),
    } for _rank, likes, text, v in candidates[:question_n]]
    # 所有提问（不止列出来的这几条）按考试的哪一块计数，教学类在前
    area_counts: dict[str, int] = {}
    for _rank, _likes, text, _v in candidates:
        for area in exam_areas(text) or ["其他"]:
            area_counts[area] = area_counts.get(area, 0) + 1
    order = [name for name, _ in EXAM_AREAS] + ["其他"]

    by_platform: dict[str, int] = {}
    for v in rows.values():
        name = PLATFORM_NAMES.get(v["platform"], v["platform"])
        by_platform[name] = by_platform.get(name, 0) + 1
    note = ("视频只算标题、文案或逐字稿里讲到这个词的；只在话题标签或评论里出现的不算。"
            "点赞数只在同一平台内可比，平台没给的留空；跨平台时按平台分开看，或者传platform。"
            "观众提问是按问号和「怎么」「有没有」等说法挑出来的，不是全部评论。"
            "areas是按关键词归的类，可能有漏有错。opening为空表示这条没有逐字稿。" + UNVERIFIED)
    if not rows and evidence:
        note = (f"有{len(evidence)}条视频在正文里讲到这个词，但都超过{max_minutes}分钟或是整套课程合集，"
                "被max_minutes筛掉了：去掉max_minutes再看。" + note)
    elif not rows:
        note = "没有视频在正文里讲到这个词：换更短、更具体的说法再试。" + note
    return {
        "query": query,
        "evidence_videos": len(rows),
        "filtered_out_videos": len(evidence) - len(rows),
        "lead_only_videos": len(matched) - len(evidence),
        "by_platform": by_platform,
        "top_videos": top,
        "creators": creator_list,
        "unknown_creator_videos": unknown_creator_videos,
        "by_month": dict(sorted(timeline.items())),
        "audience_questions": questions,
        "questions_total": len(candidates),
        "questions_by_area": {a: area_counts[a] for a in order if a in area_counts},
        "note": note,
    }


def tool_open_workbench(conn: sqlite3.Connection, args: dict) -> dict:
    query = _str_arg(args, "query") or ""
    platform = _platform_arg(args)
    video_id = _str_arg(args, "video_id")
    focus = None
    if video_id:
        if not platform:
            raise ToolError("给了video_id就要同时给platform")
        row = _get_video_row(conn, {"platform": platform, "video_id": video_id})
        focus = {"platform": platform, "video_id": video_id, "title": _short(row["title"])}
        platform = None  # 打开某条视频时，结果列表不限平台
    search_result = None
    if normalize_text(query).strip():
        search_args = {"query": query, "limit": WORKBENCH_FIRST_PAGE}
        if platform:
            search_args["platform"] = platform
        search_result = tool_search_videos(conn, search_args)
    return {"query": query, "platform": platform, "search": search_result, "focus": focus}


def _ui_command(config_path: Path | None) -> str:
    effective = (config_path or config_mod.config_path()).expanduser().resolve()
    default = config_mod.DEFAULT_CONFIG_PATH.expanduser().resolve()
    if effective == default:
        return "cpipe ui"
    return f"cpipe ui --config {shlex.quote(str(effective))}"


def _workbench_summary(value: dict, config_path: Path | None = None) -> str:
    """给助手看的简短文字：首屏结果已经在面板里，不必把整份结果塞进对话。"""
    found = value.get("search")
    head = "已打开检索面板。"
    if value.get("focus"):
        head += f"打开的是《{value['focus']['title']}》的详情。"
    if found:
        head += (f"「{found['query']}」命中{found['matched_videos']}条视频，"
                 f"其中{found['evidence_videos']}条是正文证据。")
    cmd = _ui_command(config_path)
    return head + f"如果看不到面板，可以在命令行运行 {cmd}，用浏览器打开同一个界面。"


_ALLOWED_ARGS = {t["name"]: set(t["inputSchema"]["properties"]) for t in TOOLS}

HANDLERS = {
    "topic_brief": tool_topic_brief,
    "search_videos": tool_search_videos,
    "get_video": tool_get_video,
    "find_in_video": tool_find_in_video,
    "list_videos": tool_list_videos,
    "open_workbench": tool_open_workbench,
}


def _tool_result(value: Any = None, error: str | None = None) -> dict:
    if error is not None:
        return {"isError": True, "content": [{"type": "text", "text": error}]}
    return {
        "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
        "structuredContent": value,
    }


class Server:
    def __init__(self, config_path: Path | None = None, db_path: Path | None = None) -> None:
        self.library = Library(config_path, db_path=db_path)

    def call_tool(self, name: str, args: dict) -> dict:
        if name != "library_overview" and name not in HANDLERS:
            raise LookupError(name)
        allowed = _ALLOWED_ARGS[name]
        unknown = sorted(set(args) - allowed)
        if unknown:
            # 静默忽略会让助手以为筛选或翻页生效了
            return _tool_result(error=(
                f"{name}不支持参数：{'、'.join(unknown)}。"
                f"可用参数：{'、'.join(sorted(allowed)) or '无'}"
            ))
        try:
            with contextlib.closing(self.library.open()) as conn:
                if name == "library_overview":
                    value = tool_library_overview(conn, args, self.library.name())
                else:
                    value = HANDLERS[name](conn, args)
        except ToolError as e:
            return _tool_result(error=str(e))
        except sqlite3.Error as e:
            return _tool_result(error=f"读库出错：{e}")
        result = _tool_result(value)
        if name == "open_workbench":
            result["content"] = [
                {"type": "text", "text": _workbench_summary(value, self.library.config_path)}
            ]
            result["_meta"] = UI_TOOL_META
        return result

    def handle(self, method: str, params: dict) -> dict:
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[1],
                "capabilities": {"tools": {"listChanged": False},
                                 "resources": {"subscribe": False, "listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "短视频资料库", "version": _version()},
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments")
            if args is None:
                args = {}
            if not isinstance(name, str) or not isinstance(args, dict):
                raise _RpcError(-32602, "tools/call要有工具名name和参数对象arguments")
            try:
                return self.call_tool(name, args)
            except LookupError:
                raise _RpcError(-32602, f"没有这个工具：{name}") from None
        # 没声明这些能力，但有的客户端照样会问；回空列表比报错稳妥
        if method == "resources/list":
            return {"resources": [{"uri": UI_URI, "name": "检索面板", "mimeType": UI_MIME,
                                   "description": "短视频资料库的可视化检索界面"}]}
        if method == "resources/read":
            if params.get("uri") != UI_URI:
                raise _RpcError(-32602, f"没有这个资源：{params.get('uri')}")
            return {"contents": [{
                "uri": UI_URI,
                "mimeType": UI_MIME,
                "text": _workbench_html(),
                "_meta": {"ui": {"prefersBorder": False, "permissions": {"clipboardWrite": {}}}},
            }]}
        if method in ("resources/templates/list", "prompts/list"):
            key = {"resources/templates/list": "resourceTemplates", "prompts/list": "prompts"}[method]
            return {key: []}
        raise _RpcError(-32601, f"不支持的方法：{method}")

    def respond(self, line: str) -> dict | None:
        """处理一行消息；通知（没有id）不回。"""
        try:
            message = json.loads(line)
        except ValueError:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "不是合法的JSON"}}
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            if isinstance(message, dict) and "method" not in message and (
                "result" in message or "error" in message
            ):
                return None  # 对方发来的响应；本服务不向对方发请求，忽略
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "无效请求"}}
        if "id" not in message:
            return None
        ident = message["id"]
        params = message.get("params")
        if params is None:
            params = {}
        try:
            if not isinstance(params, dict):
                raise _RpcError(-32602, "params要是对象")
            result = self.handle(message["method"], params)
        except _RpcError as e:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": e.code, "message": e.message}}
        except Exception as e:  # noqa: BLE001 —— 任何意外都回错误，不让服务退出
            print(f"处理{message.get('method')}时出错：{e!r}", file=sys.stderr)
            return {"jsonrpc": "2.0", "id": ident,
                    "error": {"code": -32603, "message": f"服务内部出错：{str(e)[:300]}"}}
        return {"jsonrpc": "2.0", "id": ident, "result": result}


def _workbench_html() -> str:
    local_ui = Path(__file__).resolve().parent / "ui" / "index.html"
    if local_ui.is_file():
        try:
            return local_ui.read_text(encoding="utf-8")
        except OSError as e:
            raise _RpcError(-32603, "界面文件ui/index.html读取失败") from e
    try:
        from importlib import resources

        return resources.files(__package__).joinpath("ui/index.html").read_text(encoding="utf-8")
    except (FileNotFoundError, OSError) as e:
        raise _RpcError(-32603, "界面文件ui/index.html还没构建，见README") from e


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _version() -> str:
    try:
        from importlib.metadata import version

        return version(SERVER_NAME)
    except Exception:  # noqa: BLE001
        return "0.0.0"


def serve(
    config_path: Path | None = None,
    stdin=None,
    stdout=None,
    db_path: Path | None = None,
) -> int:
    """按字节读写、统一用UTF-8，读到输入结束为止。

    标准输出只写协议消息：处理期间任何print都改写到标准错误。
    """
    stdin = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout.buffer
    server = Server(config_path, db_path=db_path)
    with contextlib.redirect_stdout(sys.stderr):
        for raw in stdin:
            line = raw.decode("utf-8", errors="replace")
            if not line.strip():
                continue
            reply = server.respond(line)
            if reply is None:
                continue
            out.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            out.flush()
    return 0


def workbuddy_config(config_path: Path) -> dict:
    """生成填进WorkBuddy（或其他MCP客户端）mcp.json的一段配置。"""
    return {
        "mcpServers": {
            "social-listening": {
                "command": sys.executable,
                "args": ["-m", "social_listening_pipeline.cli", "mcp", "--config",
                         str(config_path.expanduser().resolve())],
            }
        }
    }
