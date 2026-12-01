"""抖音：把平台返回的原始数据转成统一格式。这里不发请求。"""

from __future__ import annotations

import re
from typing import Any

from ...models import Comment, Creator, Video

PLATFORM = "douyin"

_ID_IN_URL = re.compile(r"(?:/(?:video|note|slides)/|[?&]modal_id=)(\d{15,20})")
_BARE_ID = re.compile(r"\d{15,20}")
_SEC_UID = re.compile(r"MS4wLjAB[0-9A-Za-z_-]{20,}")


def video_id_from(ref: str) -> str | None:
    """从链接或纯数字编号里看出作品编号。分享短链看不出，返回None。"""
    ref = ref.strip()
    if _BARE_ID.fullmatch(ref):
        return ref
    m = _ID_IN_URL.search(ref)
    return m.group(1) if m else None


def sec_uid_from(ref: str) -> str | None:
    """从主页链接或纯编号里看出博主编号（MS4wLjAB开头的那一串）。"""
    m = _SEC_UID.search(ref)
    return m.group(0) if m else None


def video_url(video_id: str) -> str:
    return f"https://www.douyin.com/video/{video_id}"


def unavailable_reason(aweme: dict[str, Any]) -> str | None:
    """这条作品采不了时返回原因；能采返回None。"""
    status = aweme.get("status") or {}
    if status.get("is_delete"):
        return "作品已删除"
    if status.get("is_prohibited"):
        return "作品已被屏蔽"
    if status.get("private_status"):
        return "作品不公开（仅自己或好友可见）"
    if aweme.get("images") or aweme.get("aweme_type") == 68:
        return "图文作品，没有口播视频"
    if aweme.get("aweme_type") == 101 or not pick_stream(aweme):
        return "不是点播视频（直播条目，或没有可用的播放地址）"
    return None


def _http_urls(values: Any) -> list[str]:
    return [u for u in values or [] if isinstance(u, str) and u.startswith("http")]


def pick_stream(aweme: dict[str, Any]) -> dict[str, Any] | None:
    """挑一路用来抽音频的视频流：体积最小的，同样大小时优先H.264。

    抖音没有单独的人声音频，背景音乐那一路不含口播，只能下视频再抽音轨。
    返回{"urls": [...], "size": 字节数或None}。
    """
    video = aweme.get("video") or {}
    candidates = []
    for rate in video.get("bit_rate") or []:
        addr = rate.get("play_addr") or {}
        urls = _http_urls(addr.get("url_list"))
        if urls and (rate.get("format") or "mp4") == "mp4":
            size = addr.get("data_size") or 0
            candidates.append((size <= 0, size, bool(rate.get("is_h265")), urls))
    if candidates:
        _, size, _, urls = min(candidates, key=lambda c: c[:3])
        return {"urls": urls, "size": size or None}
    urls = _http_urls((video.get("play_addr") or {}).get("url_list"))
    return {"urls": urls, "size": None} if urls else None


def links_expire_at(aweme: dict[str, Any]) -> int | None:
    """播放地址的失效时间（秒级时间戳）。实测约3小时。"""
    value = (aweme.get("video") or {}).get("cdn_url_expired")
    return int(value) if isinstance(value, (int, float)) and value > 0 else None


def tags_of(aweme: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in aweme.get("text_extra") or []:
        name = (item or {}).get("hashtag_name")
        if name and name not in out:
            out.append(str(name))
    return out


def _count(stats: dict[str, Any], key: str) -> int | None:
    value = stats.get(key)
    return int(value) if isinstance(value, (int, float)) else None


def normalize_video(aweme: dict[str, Any]) -> Video:
    stats = aweme.get("statistics") or {}
    author = aweme.get("author") or {}
    ms = (aweme.get("video") or {}).get("duration") or aweme.get("duration") or 0
    plays = _count(stats, "play_count")
    video_id = str(aweme.get("aweme_id") or "")
    return Video(
        platform=PLATFORM,
        video_id=video_id,
        url=video_url(video_id),
        title=(aweme.get("desc") or "").strip(),  # 抖音没有单独的标题，整段文案都在这里
        creator_id=str(author.get("sec_uid") or ""),
        published_at=aweme.get("create_time") or None,
        duration_seconds=ms / 1000 if ms else None,  # 原值是毫秒
        likes=_count(stats, "digg_count"),
        comments_count=_count(stats, "comment_count"),
        favorites=_count(stats, "collect_count"),
        shares=_count(stats, "share_count"),
        views=plays if plays else None,  # 网页接口的播放数固定返回0，不是真的0次播放
        raw=aweme,
    )


def normalize_creator(aweme: dict[str, Any]) -> Creator | None:
    author = aweme.get("author") or {}
    sec_uid = author.get("sec_uid")
    if not sec_uid:
        return None
    followers = author.get("follower_count")
    return Creator(
        platform=PLATFORM,
        creator_id=str(sec_uid),
        name=str(author.get("nickname") or ""),
        followers=int(followers) if isinstance(followers, (int, float)) else None,
        url=f"https://www.douyin.com/user/{sec_uid}",
    )


def normalize_comments(video_id: str, items: list[dict[str, Any]]) -> list[Comment]:
    """只留一级评论，去重，保持平台给的顺序（按热度）。"""
    out: list[Comment] = []
    seen: set[str] = set()
    for c in items:
        cid = str((c or {}).get("cid") or "")
        if not cid or cid in seen or c.get("reply_id") not in (None, "", "0", 0):
            continue
        seen.add(cid)
        likes = c.get("digg_count")
        out.append(Comment(
            platform=PLATFORM,
            video_id=video_id,
            comment_id=cid,
            text=str(c.get("text") or ""),
            likes=int(likes) if isinstance(likes, (int, float)) else None,
            published_at=c.get("create_time") or None,
            author_name=str((c.get("user") or {}).get("nickname") or ""),
        ))
    return out


def _list_at(value: Any, *keys: str) -> list:
    """顺着几层键取一个列表；中间哪一层不是预期的形状就当没有。"""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, list) else []


def awemes_in_search(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """搜索结果里的卡片有好几种形状，把里面的作品都取出来。"""
    out: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        found = []
        if isinstance(item.get("aweme_info"), dict):
            found.append(item["aweme_info"])
        elif item.get("aweme_id"):
            found.append(item)
        found += _list_at(item, "aweme_mix_info", "mix_items")
        found += _list_at(item, "card_info", "attached_info", "aweme_list")
        out += [a for a in found if isinstance(a, dict) and a.get("aweme_id")]
    return out
