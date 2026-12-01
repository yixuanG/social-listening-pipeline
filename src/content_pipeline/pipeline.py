"""把一个平台的采集动作按步骤串起来：信息→评论→音频。

每一步做完就记进度，开始前先查进度，所以中断后重新运行会从断点接着做。
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from . import db, media
from .config import Config
from .errors import ItemUnavailable, RiskControl
from .models import Comment, Creator, Transcript, Video
from .throttle import Throttle

MAX_CONSECUTIVE_FAILURES = 3


@dataclass
class Fetched:
    video: Video
    creator: Creator | None = None
    transcript: tuple[str, str] | None = None  # （逐字稿正文，来源说明）


class Collector(Protocol):
    """每个平台实现这几个动作。"""

    platform: str

    def refs_for_creator(self, creator: str) -> list[str]: ...
    def refs_for_topic(self, topic: str, limit: int) -> list[str]: ...
    def video_id_of(self, ref: str) -> str | None: ...
    def fetch(self, ref: str) -> Fetched: ...
    def comments(self, video: Video, top_n: int) -> list[Comment]: ...
    def audio(self, video: Video, work_dir: Path) -> Path: ...


@dataclass
class Summary:
    run_id: int = 0
    found: int = 0
    new_videos: int = 0
    already_had: int = 0
    with_subtitle: int = 0
    comments: int = 0
    audio: int = 0
    skipped: int = 0
    failed: int = 0
    stopped_reason: str = ""
    errors: list[str] = field(default_factory=list)


class TooManyFailures(Exception):
    pass


def _row_to_video(row: sqlite3.Row) -> Video:
    import json

    return Video(
        platform=row["platform"], video_id=row["video_id"], url=row["url"], title=row["title"],
        creator_id=row["creator_id"], published_at=row["published_at"],
        duration_seconds=row["duration_seconds"], likes=row["likes"],
        comments_count=row["comments_count"], favorites=row["favorites"], shares=row["shares"],
        views=row["views"], raw=json.loads(row["raw_json"]),
    )


def collect(
    conn: sqlite3.Connection,
    cfg: Config,
    collector: Collector,
    throttle: Throttle,
    creator: str = "",
    topic: str = "",
    videos: list[str] | None = None,
    limit: int = 50,
    log: Callable[[str], None] = print,
) -> Summary:
    platform = collector.platform
    s = Summary(run_id=db.start_run(conn, platform, creator=creator, topic=topic))
    streak = 0

    def attempt(video_id: str | None, stage: str, action: Callable[[], None]) -> bool:
        """做一步。返回是否成功。风控直接往上抛；连续失败太多也停。"""
        nonlocal streak
        try:
            throttle.wait()
            action()
        except RiskControl:
            raise
        except ItemUnavailable as e:
            s.skipped += 1
            if video_id:
                db.mark(conn, platform, video_id, stage, status="skipped", error=str(e))
            log(f"  跳过（{stage}）：{e}")
            streak = 0
            return False
        except Exception as e:  # noqa: BLE001 单条失败不该让整批中断
            s.failed += 1
            s.errors.append(f"{video_id or '?'} {stage}: {e}")
            if video_id:
                db.mark(conn, platform, video_id, stage, status="failed", error=str(e)[:500])
            log(f"  失败（{stage}）：{e}")
            streak += 1
            if streak >= MAX_CONSECUTIVE_FAILURES:
                raise TooManyFailures(f"连续{streak}次失败，先停下") from e
            return False
        streak = 0
        return True

    try:
        refs: list[str] = list(videos or [])
        if creator:
            refs += [r for r in collector.refs_for_creator(creator) if r not in refs]
        elif topic:
            refs += [r for r in collector.refs_for_topic(topic, limit) if r not in refs]
        s.found = len(refs)
        log(f"找到{s.found}条视频")

        for i, ref in enumerate(refs, 1):
            video_id = collector.video_id_of(ref) or db.alias(conn, platform, ref)
            log(f"[{i}/{len(refs)}] {video_id or ref}")

            # 第一步：信息和字幕
            if video_id and db.is_done(conn, platform, video_id, "metadata"):
                s.already_had += 1
                db.link_run(conn, s.run_id, platform, video_id)
            else:
                box: dict[str, Fetched] = {}

                def do_fetch(ref: str = ref, box: dict = box) -> None:
                    box["f"] = collector.fetch(ref)

                if not attempt(video_id, "metadata", do_fetch):
                    continue
                f = box["f"]
                video_id = f.video.video_id
                db.set_alias(conn, platform, ref, video_id)
                if db.is_done(conn, platform, video_id, "metadata"):
                    s.already_had += 1  # 搜索结果的链接第一次见，但这条视频以前采过
                else:
                    s.new_videos += 1
                if f.creator:
                    db.upsert_creator(conn, f.creator)
                db.upsert_video(conn, f.video, s.run_id)
                if f.transcript and not db.is_done(conn, platform, video_id, "transcript"):
                    text, source = f.transcript
                    db.save_transcript(
                        conn, Transcript(platform, video_id, text, "platform_subtitle", source)
                    )
                    db.mark(conn, platform, video_id, "audio", status="skipped", error="有字幕")
                    s.with_subtitle += 1

            row = db.get_video(conn, platform, video_id)
            if row is None:
                continue  # 上次在第一步就被标记跳过的视频
            video = _row_to_video(row)

            # 第二步：评论
            if not db.is_done(conn, platform, video_id, "comments"):

                def do_comments(video: Video = video) -> None:
                    n = db.replace_comments(
                        conn, collector.comments(video, cfg.limits.comments_top_n)
                    )
                    db.mark(conn, platform, video.video_id, "comments")
                    s.comments += n

                attempt(video_id, "comments", do_comments)

            # 第三步：音频。有字幕的视频这一步已标记跳过
            if not db.is_done(conn, platform, video_id, "audio"):

                def do_audio(video: Video = video) -> None:
                    cfg.audio_dir.mkdir(parents=True, exist_ok=True)
                    raw = collector.audio(video, cfg.audio_dir)
                    try:
                        dst = cfg.audio_dir / platform / f"{video.video_id}.mp3"
                        media.to_speech_audio(raw, dst, delete_source=not cfg.limits.keep_video)
                    finally:
                        if not cfg.limits.keep_video:
                            shutil.rmtree(raw.parent, ignore_errors=True)
                    db.set_audio_path(conn, platform, video.video_id, str(dst))
                    s.audio += 1

                attempt(video_id, "audio", do_audio)

    except RiskControl as e:
        s.stopped_reason = f"{e}。已停下，没有重试。过一段时间再运行，会从断点继续。"
    except TooManyFailures as e:
        s.stopped_reason = str(e)
    finally:
        db.finish_run(conn, s.run_id)
    return s
