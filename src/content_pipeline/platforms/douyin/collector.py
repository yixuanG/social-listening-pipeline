"""抖音的采集动作。由pipeline.py按步骤调用。"""

from __future__ import annotations

import math
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from ...errors import ItemUnavailable, LoginRequired
from ...models import Comment, Video
from ...pipeline import Fetched
from . import (
    PLATFORM,
    awemes_in_search,
    links_expire_at,
    normalize_comments,
    normalize_creator,
    normalize_video,
    pick_stream,
    sec_uid_from,
    unavailable_reason,
    video_id_from,
    video_url,
)
from .client import Client, CollectError

COMMENTS_PAGE_SIZE = 20
SEARCH_PAGE_SIZE = 10
# 拉博主全部作品时，TikTokDownloader一次请求会自己翻完所有页（每页之间它自己停几秒），
# 作品多的博主要等很久
LIST_TIMEOUT = 1800
LOGIN_ENDED_EARLY = "未登录，数据获取已提前结束"
EXPIRY_MARGIN = 120


class DouyinCollector:
    platform = PLATFORM

    def __init__(self, client: Client) -> None:
        self.client = client
        self.throttle = client.throttle
        # 列表和搜索返回的每条作品已经带全了信息，留着，取单条时就不用再请求一次
        self._seen: dict[str, dict[str, Any]] = {}

    # ---- 找出要采哪些视频 ----

    def refs_for_creator(self, creator: str) -> list[str]:
        """博主的全部作品。creator可以是主页链接、MS4wLjAB开头的编号，或分享短链。"""
        self._need_login("拉博主的全部作品")
        sec_uid = sec_uid_from(creator)
        if not sec_uid and creator.startswith("http"):
            sec_uid = sec_uid_from(self.client.expand(creator))
            self.throttle.wait()
        if not sec_uid:
            raise ValueError(f"看不出博主编号：{creator}")
        data, log = self.client.call(
            "/douyin/account", {"sec_user_id": sec_uid, "tab": "post"}, "account", LIST_TIMEOUT
        )
        if LOGIN_ENDED_EARLY in log:
            # 它把翻到一半的结果当成功返回了：不能拿半份列表当全部
            raise LoginRequired(
                "抖音登录信息已失效（作品列表只取到一部分），请重新导出cookies/douyin.txt"
            )
        return self._remember(data if isinstance(data, list) else [])

    def refs_for_topic(self, topic: str, limit: int) -> list[str]:
        """按关键词搜视频，综合排序，取前limit条。"""
        self._need_login("按关键词搜索")
        pages = max(1, math.ceil(limit / SEARCH_PAGE_SIZE))
        data, _ = self.client.call(
            "/douyin/search/video",
            {"keyword": topic, "pages": pages, "count": SEARCH_PAGE_SIZE},
            "search", 60 + 40 * pages,
        )
        return self._remember(awemes_in_search(data if isinstance(data, list) else []))[:limit]

    def _remember(self, awemes: list[dict[str, Any]]) -> list[str]:
        urls: list[str] = []
        for aweme in awemes:
            video_id = str((aweme or {}).get("aweme_id") or "")
            if not video_id:
                continue
            self._seen[video_id] = aweme
            if video_url(video_id) not in urls:
                urls.append(video_url(video_id))
        return urls

    def video_id_of(self, ref: str) -> str | None:
        """不发请求就能从链接里看出作品编号时返回它。分享短链看不出，返回None。"""
        return video_id_from(ref)

    # ---- 每条视频的三个动作 ----

    def fetch(self, ref: str) -> Fetched:
        video_id = video_id_from(ref)
        if not video_id:
            video_id = video_id_from(self.client.expand(ref))
            if not video_id:
                raise ItemUnavailable("这个链接不是一条作品")
            self.throttle.wait()
        aweme = self._seen.pop(video_id, None) or self._detail(video_id)
        reason = unavailable_reason(aweme)
        if reason:
            raise ItemUnavailable(reason)
        return Fetched(video=normalize_video(aweme), creator=normalize_creator(aweme))

    def _detail(self, video_id: str) -> dict[str, Any]:
        data, _ = self.client.call("/douyin/detail", {"detail_id": video_id}, "detail")
        if not isinstance(data, dict) or str(data.get("aweme_id") or "") != video_id:
            raise CollectError("取回的不是这条作品的数据")
        return data

    def comments(self, video: Video, top_n: int) -> list[Comment]:
        """热度最高的前top_n条一级评论。抖音的评论接口本来就按热度排。"""
        pages = max(1, math.ceil(top_n / COMMENTS_PAGE_SIZE))
        try:
            data, _ = self.client.call(
                "/douyin/comment",
                {"detail_id": video.video_id, "pages": pages, "count": COMMENTS_PAGE_SIZE,
                 "reply": False},
                "comment", 60 + 40 * pages,
            )
        except CollectError:
            if video.comments_count == 0:
                return []  # 读不到日志时分不清「没评论」和「没取到」；作品本身就是0评论时不算失败
            raise
        return normalize_comments(video.video_id, data if isinstance(data, list) else [])[:top_n]

    def audio(self, video: Video, work_dir: Path) -> Path:
        """下载体积最小的一路视频，返回文件。抽音轨、删原片由调用方做。"""
        aweme = video.raw
        expires = links_expire_at(aweme)
        stream = pick_stream(aweme)
        if not stream or (expires is not None and expires < time.time() + EXPIRY_MARGIN):
            # 播放地址约3小时失效：过期了就重新取一次
            aweme = self._detail(video.video_id)
            self.throttle.wait()
            stream = pick_stream(aweme)
            if not stream:
                raise ItemUnavailable("没有可用的播放地址")
        work_dir.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="dl-", dir=work_dir))
        try:
            return self.client.download(stream["urls"], tmp / f"{video.video_id}.mp4")
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)  # 失败时不留下临时目录
            raise

    def _need_login(self, what: str) -> None:
        if not self.client.logged_in:
            raise LoginRequired(
                f"抖音{what}需要登录信息。请把小号的登录信息放到数据目录的cookies/douyin.txt"
                "（怎么导出见docs/抖音.md）。"
            )
