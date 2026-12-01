"""把一个平台的采集动作按步骤串起来：信息→评论→音频。

每一步的结果和「这一步做完了」的记号在同一次提交里写入，所以不管在哪一刻被中断，
重新运行都会从断点接着做：做完的不重做，没做完的不会被当成做完。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from . import db, media, runner
from .config import Config
from .errors import ItemUnavailable, LoginRequired, RiskControl, ToolMissing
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
    refresh: bool = False,
    log: Callable[[str], None] = print,
) -> Summary:
    """refresh=True：信息、字幕、评论重新取一遍（比如上次没登录，这次登录了）。音频不重下。"""
    platform = collector.platform
    s = Summary(run_id=db.start_run(conn, platform, creator=creator, topic=topic))
    streak = 0

    def attempt(ref: str, video_id: str | None, stage: str, action: Callable[[], None]) -> bool:
        """做一步。返回是否成功。风控和登录失效直接往上抛；连续失败太多也停。"""
        nonlocal streak
        try:
            runner.check_stop()
            throttle.wait()
            action()
            runner.check_stop()  # 这一步如果是被停止请求打断的，不算它做完
        except (RiskControl, LoginRequired, ToolMissing):
            raise  # 不是这条视频的问题，不给它记任何状态
        except ItemUnavailable as e:
            conn.rollback()  # 这一步写到一半的内容先丢掉，免得下面记状态时一起提交
            runner.check_stop()
            s.skipped += 1
            if video_id:
                db.mark(conn, platform, video_id, stage, status="skipped", error=str(e))
            else:
                db.skip_ref(conn, platform, ref, str(e))
            log(f"  跳过（{stage}）：{e}")
            streak = 0
            return False
        except Exception as e:  # noqa: BLE001 单条失败不该让整批中断
            conn.rollback()  # 同上
            # 已经收到停止请求：这次出错多半就是被打断造成的，不给视频记失败
            runner.check_stop()
            s.failed += 1
            s.errors.append(f"{video_id or ref} {stage}: {e}")
            if video_id:
                db.mark(conn, platform, video_id, stage, status="failed", error=str(e)[:500])
            log(f"  失败（{stage}）：{e}")
            streak += 1
            if streak >= MAX_CONSECUTIVE_FAILURES:
                raise TooManyFailures(f"连续{streak}次失败，先停下") from e
            return False
        finally:
            throttle.mark()  # 间隔从这一步结束时算起
        streak = 0
        return True

    try:
        refs: list[str] = list(videos or [])
        if creator or topic:
            throttle.wait()
            found = (
                collector.refs_for_creator(creator)
                if creator
                else collector.refs_for_topic(topic, limit)
            )
            throttle.mark()
            refs += [r for r in found if r not in refs]
        s.found = len(refs)
        log(f"找到{s.found}条视频")

        for i, ref in enumerate(refs, 1):
            video_id = collector.video_id_of(ref) or db.alias(conn, platform, ref)
            log(f"[{i}/{len(refs)}] {video_id or ref}")
            if not video_id and not refresh and db.ref_skipped(conn, platform, ref):
                continue  # 以前确认过不可用

            # 第一步：信息和字幕
            have = bool(video_id) and db.is_done(conn, platform, video_id, "metadata")
            if have and not refresh:
                s.already_had += 1
                db.link_run(conn, s.run_id, platform, video_id)
            else:
                box: dict[str, Fetched] = {}

                def do_fetch(ref: str = ref, box: dict = box) -> None:
                    box["f"] = collector.fetch(ref)

                if not attempt(ref, video_id, "metadata", do_fetch):
                    continue
                f = box["f"]
                runner.check_stop()  # 取回来了但已被要求停止：不写库，下次重取
                video_id = f.video.video_id
                is_new = db.get_video(conn, platform, video_id) is None
                # 信息、字幕、「有字幕所以不用下音频」这几样一起写入
                with db.atomic(conn):
                    db.set_alias(conn, platform, ref, video_id, commit=False)
                    if f.creator:
                        db.upsert_creator(conn, f.creator, commit=False)
                    db.upsert_video(conn, f.video, s.run_id, commit=False)
                    # 已经有转写或人工校对的逐字稿时，不让平台字幕把它盖掉
                    keep_existing = db.transcript_source(conn, platform, video_id) not in (
                        None, "platform_subtitle",
                    )
                    if f.transcript and not keep_existing:
                        text, source = f.transcript
                        db.save_transcript(
                            conn,
                            Transcript(platform, video_id, text, "platform_subtitle", source),
                            commit=False,
                        )
                    # 已经有逐字稿（不管哪来的）就不用下音频了
                    if (f.transcript or keep_existing) and not db.is_done(
                        conn, platform, video_id, "audio"
                    ):
                        db.mark(conn, platform, video_id, "audio", status="skipped",
                                error="已有逐字稿", commit=False)
                if is_new:
                    s.new_videos += 1
                else:
                    s.already_had += 1
                if f.transcript:
                    s.with_subtitle += 1

            row = db.get_video(conn, platform, video_id)
            if row is None:
                continue  # 第一步就被标记跳过的视频
            video = _row_to_video(row)

            # 第二步：评论
            if refresh or not db.is_done(conn, platform, video_id, "comments"):

                def do_comments(video: Video = video) -> None:
                    got = collector.comments(video, cfg.limits.comments_top_n)
                    runner.check_stop()  # 写库之前再看一眼，被打断的这一步不记完成
                    had = db.comment_count(conn, platform, video.video_id)
                    # 重取到的比已有的少（比如上次登录了、这次没登录）：只添不删，
                    # 既不丢已有的，也不漏新出现的。否则整批替换。
                    s.comments += db.replace_comments(
                        conn, platform, video.video_id, got, keep_old=len(got) < had
                    )

                attempt(ref, video_id, "comments", do_comments)

            # 第三步：音频。已经有逐字稿（平台字幕、转写或人工稿）就不用下
            if not db.is_done(conn, platform, video_id, "audio") and (
                db.transcript_source(conn, platform, video_id) is not None
            ):
                db.mark(conn, platform, video_id, "audio", status="skipped", error="已有逐字稿")
            if not db.is_done(conn, platform, video_id, "audio"):

                def do_audio(video: Video = video) -> None:
                    dst = cfg.audio_dir / platform / f"{video.video_id}.mp3"
                    # 上次可能在「文件已转好、还没登记」时被中断：文件在就不重下
                    if not (dst.exists() and dst.stat().st_size > 0):
                        work = cfg.tmp_dir
                        work.mkdir(parents=True, exist_ok=True)
                        raw = collector.audio(video, work)
                        try:
                            src = raw
                            if cfg.limits.keep_video:
                                # 先把原始文件放到固定位置再转码：后面哪一步失败，原件都还在
                                keep = cfg.audio_dir / platform / "original"
                                keep.mkdir(parents=True, exist_ok=True)
                                src = keep / f"{video.video_id}{raw.suffix}"
                                shutil.move(raw, src)
                            media.to_speech_audio(src, dst, delete_source=False)
                        finally:
                            shutil.rmtree(raw.parent, ignore_errors=True)
                    runner.check_stop()
                    db.set_audio_path(conn, platform, video.video_id, str(dst))
                    s.audio += 1

                attempt(ref, video_id, "audio", do_audio)

    except RiskControl as e:
        s.stopped_reason = f"{e}。已停下，没有重试。过一段时间再运行，会从断点继续。"
    except (LoginRequired, ToolMissing) as e:
        s.stopped_reason = str(e)
    except TooManyFailures as e:
        s.stopped_reason = str(e)
    finally:
        # 被Ctrl-C打断时可能有写到一半的内容，先丢掉，免得下面这次提交把半截状态存进去
        conn.rollback()
        db.finish_run(conn, s.run_id)
    return s
