"""B站。用yt-dlp采集，使用者自己安装yt-dlp。"""

from __future__ import annotations

from typing import Any

from ...models import Creator, Video

PLATFORM = "bilibili"


def normalize_video(info: dict[str, Any]) -> Video:
    """把yt-dlp输出的单条视频信息转成统一格式。"""
    return Video(
        platform=PLATFORM,
        video_id=str(info["id"]),
        url=info.get("webpage_url") or info.get("url") or "",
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
