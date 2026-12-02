"""小红书：把页面里的数据转成统一格式。这里不碰浏览器、不发请求。

同一份数据有两种写法：页面内嵌的那份用驼峰（noteId、likedCount），
接口返回的那份用下划线（note_id、liked_count）。下面取值时两种都认。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from ...models import Comment, Creator, Video

PLATFORM = "xiaohongshu"
HOME = "https://www.xiaohongshu.com"

_ID = r"[0-9a-f]{24}"
_NOTE_IN_URL = re.compile(rf"/(?:explore|discovery/item|user/profile/{_ID})/({_ID})(?![0-9a-f])")
_USER_IN_URL = re.compile(rf"/user/profile/({_ID})(?![0-9a-f])")
_BARE = re.compile(_ID)


def get(d: Any, *names: str) -> Any:
    """按几个可能的名字取值，返回第一个有的。"""
    if isinstance(d, dict):
        for name in names:
            if d.get(name) not in (None, ""):
                return d[name]
    return None


def video_id_from(ref: str) -> str | None:
    """从链接或纯编号里看出笔记编号。分享短链看不出，返回None。"""
    ref = ref.strip()
    if _BARE.fullmatch(ref):
        return ref
    m = _NOTE_IN_URL.search(urlparse(ref).path)
    return m.group(1) if m else None


def user_id_from(ref: str) -> str | None:
    ref = ref.strip()
    if _BARE.fullmatch(ref):
        return ref
    m = _USER_IN_URL.search(urlparse(ref).path)
    return m.group(1) if m else None


def token_from(ref: str) -> tuple[str, str]:
    """链接里带的访问凭证（xsec_token）和来源。没带返回空串。"""
    q = parse_qs(urlparse(ref).query)
    return (q.get("xsec_token") or [""])[0], (q.get("xsec_source") or [""])[0]


def video_url(video_id: str) -> str:
    """存进库里的规范地址。不带访问凭证：凭证会过期，另存在原始数据里。"""
    return f"{HOME}/explore/{video_id}"


def parse_count(value: Any) -> int | None:
    """「2,607」「1.2万」「10万+」「1千+」→整数。带加号的是平台给的约数，取它的下限。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().replace(",", "").rstrip("+").lower()
    if not text:
        return None
    scale = 1
    for unit, times in (("万", 10000), ("w", 10000), ("千", 1000), ("k", 1000)):
        if text.endswith(unit):
            text, scale = text[: -len(unit)], times
            break
    try:
        return int(float(text) * scale)
    except ValueError:
        return None


def _seconds(ms: Any) -> int | None:
    return int(ms) // 1000 if isinstance(ms, (int, float)) and ms > 0 else None


def is_video(note: dict[str, Any]) -> bool:
    return get(note, "type") == "video"


def pick_stream(note: dict[str, Any]) -> dict[str, Any] | None:
    """挑体积最小的一路视频用来抽音频。返回{"urls", "size", "duration_ms"}。

    各路视频按内部档位名分组，档位名会变（曾经是h264/h265，后来是EF4…EF7），所以不认名字，
    把所有组里的都看一遍。小红书没有单独的音轨。
    """
    stream = ((note.get("video") or {}).get("media") or {}).get("stream") or {}
    best = None
    for items in stream.values() if isinstance(stream, dict) else []:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            urls = [get(item, "masterUrl", "master_url"),
                    *(get(item, "backupUrls", "backup_urls") or [])]
            urls = [u.replace("http://", "https://", 1) for u in urls
                    if isinstance(u, str) and u.startswith("http")]
            if not urls:
                continue
            size = item.get("size") or 0
            key = (size <= 0, size)
            if best is None or key < best[0]:
                best = (key, {"urls": urls, "size": size or None,
                              "duration_ms": item.get("duration") or None})
    return best[1] if best else None


def links_expire_at(urls: list[str]) -> int | None:
    """下载地址里带的失效时间（t=十六进制秒数）。没带就是不过期，返回None。"""
    for url in urls:
        t = (parse_qs(urlparse(url).query).get("t") or [""])[0]
        try:
            return int(t, 16)
        except ValueError:
            continue
    return None


def tags_of(note: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for tag in get(note, "tagList", "tag_list") or []:
        name = (tag or {}).get("name")
        if name and name not in out:
            out.append(str(name))
    return out


def normalize_video(note: dict[str, Any]) -> Video:
    info = get(note, "interactInfo", "interact_info") or {}
    user = note.get("user") or {}
    video_id = str(get(note, "noteId", "note_id") or "")
    desc = str(note.get("desc") or "")
    first_line = desc.strip().split("\n", 1)[0][:80]
    stream = pick_stream(note)
    capa = ((note.get("video") or {}).get("capa") or {}).get("duration")
    if stream and stream["duration_ms"]:
        duration = stream["duration_ms"] / 1000
    else:
        duration = float(capa) if capa else None
    return Video(
        platform=PLATFORM,
        video_id=video_id,
        url=video_url(video_id),
        title=str(note.get("title") or "").strip() or first_line,  # 很多视频笔记只有正文
        creator_id=str(get(user, "userId", "user_id") or ""),
        published_at=_seconds(note.get("time")),  # 原值是毫秒
        duration_seconds=duration,
        likes=parse_count(get(info, "likedCount", "liked_count")),
        comments_count=parse_count(get(info, "commentCount", "comment_count")),
        favorites=parse_count(get(info, "collectedCount", "collected_count")),
        shares=parse_count(get(info, "shareCount", "share_count")),
        views=None,  # 网页上不给播放数
        raw=note,
    )


def normalize_creator(note: dict[str, Any], page: dict[str, Any] | None = None) -> Creator | None:
    """page：博主主页上的资料（有粉丝数）。只有笔记时粉丝数留空。"""
    user = note.get("user") or {}
    user_id = get(user, "userId", "user_id")
    if not user_id:
        return None
    followers = None
    for item in (page or {}).get("interactions") or []:
        if (item or {}).get("type") == "fans":
            followers = parse_count(item.get("count"))
    return Creator(
        platform=PLATFORM,
        creator_id=str(user_id),
        name=str(get(user, "nickname", "nickName", "nick_name") or ""),
        followers=followers,
        url=f"{HOME}/user/profile/{user_id}",
    )


def normalize_comments(video_id: str, items: list[dict[str, Any]]) -> list[Comment]:
    """一级评论，去重，保持平台给的顺序（平台按综合热度排，不是严格按点赞数）。"""
    out: list[Comment] = []
    seen: set[str] = set()
    for c in items or []:
        cid = str((c or {}).get("id") or "")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        out.append(Comment(
            platform=PLATFORM,
            video_id=video_id,
            comment_id=cid,
            text=str(c.get("content") or ""),
            likes=parse_count(get(c, "likeCount", "like_count")),
            published_at=_seconds(get(c, "createTime", "create_time")),
            author_name=str(get(get(c, "userInfo", "user_info") or {}, "nickname") or ""),
        ))
    return out


def card_refs(cards: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """列表或搜索结果里的卡片 → [(笔记编号, 访问凭证)]，只留视频笔记。

    卡片也有两种形状：页面里的{id, xsecToken, noteCard:{type}}，
    接口里的{note_id或id, xsec_token, type或note_card:{type}}。
    同一条笔记出现几次只算一次，位置按头一次的；头一次没带访问凭证的，用后面带了的补上
    （页面里的那份常常不带，接口里的才带；没有凭证后面打不开详情页）。
    """
    out: dict[str, str] = {}  # 笔记编号（一律按文字比）→ 访问凭证
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        if get(card, "modelType", "model_type") not in (None, "note"):
            continue  # 搜索结果里夹着的推荐词、直播卡片
        inner = get(card, "noteCard", "note_card") or {}
        note_id = get(card, "noteId", "note_id", "id") or get(inner, "noteId", "note_id")
        kind = get(inner, "type") or get(card, "type")  # 里层的笔记类型说了算
        token = get(card, "xsecToken", "xsec_token") or get(inner, "xsecToken", "xsec_token")
        note_id = str(note_id or "")
        if kind == "video" and _BARE.fullmatch(note_id):
            out[note_id] = out.get(note_id) or str(token or "")
    return list(out.items())
