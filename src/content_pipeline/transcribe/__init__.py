"""语音转文字。

上下游只认两件事：库里「有音频、还没有逐字稿的视频」和「交回来的逐字稿」。
具体由谁转通过配置选择，换实现不改别的环节。
"""

from __future__ import annotations

import re
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .. import db
from ..config import Transcribe as TranscribeConfig
from ..models import Transcript


class Transcriber(Protocol):
    name: str  # 写进库里，说明这份逐字稿是哪个模型转的

    def transcribe(self, audio_path: Path) -> str:
        """返回逐字稿：逐字、不润色、不漏句。"""
        ...


class BackendUnavailable(Exception):
    """配置里选的转写方式在这台机器上用不了（没装、配置不对、或系统不支持）。整批停下。"""


class Truncated(Exception):
    """模型没有把这段音频转完就停了。残缺的稿子不能当成完成。"""


class Suspicious(Exception):
    """转出来的稿子看起来不是逐字稿（比如中文视频却几乎没有汉字）。不当成完成。"""


_CJK = re.compile(r"[\u4e00-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")


def check_language(text: str, language: str) -> None:
    """配置说视频主要讲中文，转出来却几乎全是英文：多半是被翻译了，或者语言配错了。

    只能发现这一种明显的情况。语言配成英文时，模型把中文翻成英文是看不出来的，
    所以language一定要按视频实际讲的语言填。
    """
    if language.strip().lower() not in ("chinese", "zh", "中文"):
        return
    cjk, latin = len(_CJK.findall(text)), len(_LATIN.findall(text))
    if cjk + latin >= 40 and cjk < 0.05 * (cjk + latin):
        raise Suspicious(
            "配置的语言是中文，转出来却几乎没有汉字，可能被翻译成了英文。"
            "如果这条视频本来就是讲英文的，请把language改成English后再转。"
        )


def make(cfg: TranscribeConfig) -> Transcriber:
    if cfg.backend == "qwen-mlx":
        if not cfg.language.strip():
            raise BackendUnavailable(
                "配置里[transcribe]的language必须填（例如\"Chinese\"）。"
                "留空时模型会自己猜语言，实测会把夹着英文的中文句子整句翻译成英文。"
            )
        from .qwen_mlx import QwenMlx

        return QwenMlx(cfg.model, cfg.language, cfg.context)
    raise BackendUnavailable(f"不认识的转写方式：{cfg.backend}。目前支持：qwen-mlx")


class _Interrupt:
    """记下「用户按过Ctrl-C」。

    平时按Ctrl-C会直接打断程序，不需要这个记号。但程序正在等数据库的锁时，
    这次打断会被数据库那一层吃掉，变成一个普通的「库被占用」错误。有了这个记号，
    处理那个错误时就能认出其实是用户要停，而不是接着转下一条。
    """

    def __init__(self) -> None:
        self.requested = False

    def check(self) -> None:
        if self.requested:
            raise KeyboardInterrupt


@contextmanager
def _watch_interrupt() -> Iterator[_Interrupt]:
    state = _Interrupt()
    previous = None
    installed = False
    try:
        if threading.current_thread() is threading.main_thread():  # 只能在主线程里设置
            previous = signal.getsignal(signal.SIGINT)
            # 调用方特意设成「忽略」或「系统默认」的，不去改它的行为
            if callable(previous):

                def handler(signum, frame):
                    state.requested = True
                    previous(signum, frame)  # 照常处理（通常是抛出打断）

                signal.signal(signal.SIGINT, handler)
                installed = True
        yield state
    finally:
        if installed:
            signal.signal(signal.SIGINT, previous)


@dataclass
class Summary:
    done: int = 0
    failed: int = 0
    missing_audio: int = 0
    kept_existing: int = 0
    audio_seconds: float = 0.0
    work_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)


def run(
    conn: sqlite3.Connection,
    transcriber: Transcriber,
    limit: int | None = None,
    log: Callable[[str], None] = print,
) -> Summary:
    """把库里有音频、还没有逐字稿的视频逐条转写。

    每转完一条立刻写库并记完成，所以中途被打断最多重做正在转的那一条。
    一条失败不影响后面的。
    """
    with _watch_interrupt() as interrupt:
        try:
            summary = _run(conn, transcriber, limit, log, interrupt)
            interrupt.check()  # 打断被别处接住没抛出来时，也不当成正常跑完
            return summary
        except BaseException:
            # 被打断时可能正写到一半：先撤掉，免得调用方之后的提交把半截内容存进去
            conn.rollback()
            raise


def _run(
    conn: sqlite3.Connection,
    transcriber: Transcriber,
    limit: int | None,
    log: Callable[[str], None],
    interrupt: _Interrupt,
) -> Summary:
    s = Summary()
    rows = db.pending_transcripts(conn, limit)
    log(f"待转写{len(rows)}条")
    if not rows:
        return s
    prepare = getattr(transcriber, "prepare", None)
    if prepare:
        prepare()  # 先确认能用（依赖装了、模型加载得了），不行就在动任何一条之前停下

    def fail(platform: str, video_id: str, error: str) -> bool | None:
        """给这条视频记失败。返回False表示它其实已经有逐字稿了，不该算失败；
        返回None表示库正被占用、没记上（下次运行会再试这一条）。

        转写期间别的程序（比如同时在跑的采集）可能已经写入了平台字幕：
        那份稿子是完整的，不能因为我们这边没转成就把它标成失败、下次又去转。
        """
        conn.rollback()
        try:
            return db.mark_transcript_failed(conn, platform, video_id, error)
        except sqlite3.OperationalError as e:
            conn.rollback()
            interrupt.check()  # 等锁时被Ctrl-C打断也会走到这里：那就停，不接着转
            log(f"  这条的进度没有记上（库正被占用或不可写）：{e}")
            return None

    for i, row in enumerate(rows, 1):
        interrupt.check()
        platform, video_id = row["platform"], row["video_id"]
        path = Path(row["audio_path"])
        log(f"[{i}/{len(rows)}] {platform} {video_id}")
        if not path.is_file():
            if fail(platform, video_id, f"音频文件不存在：{path}") is False:
                s.kept_existing += 1
            else:
                s.missing_audio += 1
                log("  音频文件不存在，跳过")
            continue
        start = time.monotonic()
        try:
            text = transcriber.transcribe(path).strip()
            if not text:
                raise ValueError("转写结果是空的")
            check_language(text, getattr(transcriber, "language", "") or "")
        except (KeyboardInterrupt, BackendUnavailable):
            raise  # 不是这条音频的问题，不给它记失败
        except Exception as e:  # noqa: BLE001 一条坏音频不该打断整批
            if fail(platform, video_id, str(e)) is False:
                s.kept_existing += 1
            else:
                s.failed += 1
                s.errors.append(f"{platform} {video_id}: {e}")
                log(f"  失败：{e}")
            continue
        used = time.monotonic() - start
        interrupt.check()  # 转完了但已经被要求停：不存，下次重转
        try:
            wrote = db.save_transcript(
                conn, Transcript(platform, video_id, text, "local", transcriber.name),
                only_if_absent=True,
            )
        except sqlite3.OperationalError as e:
            # 库被别的程序占着太久：这一条留到下次，不影响后面的
            conn.rollback()
            interrupt.check()
            s.failed += 1
            s.errors.append(f"{platform} {video_id}: 存库失败：{e}")
            log(f"  存库失败（库正被别的程序占用），下次再转：{e}")
            continue
        if not wrote:
            s.kept_existing += 1
            log("  转写期间这条视频已经有了别的逐字稿（比如刚取到的平台字幕），保留那一份")
            continue
        s.done += 1
        s.work_seconds += used
        s.audio_seconds += row["duration_seconds"] or 0
        log(f"  完成：{len(text)}字，用时{used:.0f}秒")
    return s
