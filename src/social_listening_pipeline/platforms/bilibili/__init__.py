"""B站。

视频信息、字幕、音频通过yt-dlp取（使用者自己安装yt-dlp）；
热门评论直接请求B站的公开评论接口，因为yt-dlp取不到点赞数，也不能限制条数。

已知限制：
- 收藏数、分享数yt-dlp不提供，留空。
- 多P视频按一条入库，字幕和音频只取第1P。
- 博主全部投稿、关键词搜索、字幕都需要登录信息（数据目录下cookies/bilibili.txt）。
"""

from __future__ import annotations

import re
from typing import Any

from ...models import Comment, Creator, Video

PLATFORM = "bilibili"

_BV = re.compile(r"BV[0-9A-Za-z]{10}")
_PART_SUFFIX = re.compile(r"_p\d+$")


def bv_from(text: str) -> str | None:
    m = _BV.search(text or "")
    return m.group(0) if m else None


def aid_from(info: dict[str, Any]) -> str | None:
    """评论接口要用的数字编号。yt-dlp把它放在_old_archive_ids里，形如「bilibili 8903802_part1」。"""
    for item in info.get("_old_archive_ids") or []:
        m = re.fullmatch(r"bilibili (\d+)(?:_part\d+)?", item)
        if m:
            return m.group(1)
    return None


def normalize_video(info: dict[str, Any]) -> Video:
    """把yt-dlp输出的单条视频信息转成统一格式。"""
    video_id = _PART_SUFFIX.sub("", str(info["id"]))  # 多P视频的编号带_p1，去掉
    return Video(
        platform=PLATFORM,
        video_id=video_id,
        url=f"https://www.bilibili.com/video/{video_id}",
        title=info.get("title") or "",
        creator_id=str(info.get("uploader_id") or ""),
        published_at=info.get("timestamp"),
        duration_seconds=info.get("duration"),
        likes=info.get("like_count"),
        comments_count=info.get("comment_count"),
        views=info.get("view_count"),
        raw=info,
    )


def normalize_creator(info: dict[str, Any]) -> Creator | None:
    creator_id = info.get("uploader_id")
    if not creator_id:
        return None
    return Creator(
        platform=PLATFORM,
        creator_id=str(creator_id),
        name=info.get("uploader") or "",
        url=f"https://space.bilibili.com/{creator_id}",
    )


def normalize_comments(video_id: str, replies: list[dict[str, Any]]) -> list[Comment]:
    """把评论接口返回的replies转成统一格式。只收一级评论。"""
    out: list[Comment] = []
    for r in replies or []:
        if r.get("root"):
            continue
        out.append(
            Comment(
                platform=PLATFORM,
                video_id=video_id,
                comment_id=str(r["rpid"]),
                text=(r.get("content") or {}).get("message") or "",
                likes=r.get("like"),
                published_at=r.get("ctime"),
                author_name=(r.get("member") or {}).get("uname") or "",
            )
        )
    return out


def subtitle_text(info: dict[str, Any]) -> tuple[str, str] | None:
    """从yt-dlp输出里取字幕正文（SRT）。返回（语言代码，SRT正文）；没有字幕返回None。

    中文优先。同一优先级里先选人工字幕，再选 AI 字幕。弹幕不参与选择。
    """
    def priority(lang: str) -> tuple[bool, bool, str]:
        tag = lang.lower()
        language = tag.removeprefix("ai-").split("-", 1)[0]
        return language != "zh", tag.startswith("ai-"), tag

    subs = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "danmaku"}
    for lang in sorted(subs, key=priority):
        for item in subs[lang] or []:
            if item.get("data"):
                return lang, item["data"]
    return None
