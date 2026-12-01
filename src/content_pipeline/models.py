"""四个平台共用的统一数据格式。

每个平台的采集块只负责把平台返回的原始数据转成这里的结构。
改动这个文件会影响所有平台和已有的库，合并请求里要单独写明，并附旧数据怎么迁移。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PLATFORMS = ("bilibili", "douyin", "xiaohongshu", "channels")

# 一条视频依次经过的步骤，「进度」表按这个记录
# 相关性不在这里：它是按「视频+主题」记的，一条视频可以对应多个主题，状态记在relevance表里
STAGES = ("metadata", "comments", "audio", "transcript")


@dataclass
class Creator:
    platform: str
    creator_id: str
    name: str = ""
    followers: int | None = None
    url: str = ""


@dataclass
class Video:
    platform: str
    video_id: str
    url: str
    title: str = ""
    creator_id: str = ""
    published_at: int | None = None  # 秒级时间戳，UTC
    duration_seconds: float | None = None
    likes: int | None = None
    comments_count: int | None = None
    favorites: int | None = None
    shares: int | None = None
    views: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)  # 平台返回的原样内容

    def __post_init__(self) -> None:
        if self.platform not in PLATFORMS:
            raise ValueError(f"未知平台：{self.platform}")
        if not self.video_id:
            raise ValueError("video_id不能为空")


@dataclass
class Comment:
    platform: str
    video_id: str
    comment_id: str
    text: str
    likes: int | None = None
    published_at: int | None = None
    author_name: str = ""
    parent_id: str = ""  # 二级回复指向上一级评论，一级评论为空


@dataclass
class Transcript:
    platform: str
    video_id: str
    text: str
    source: str  # platform_subtitle / local / external
    model: str = ""
