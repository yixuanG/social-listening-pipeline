"""语音转文字。

上下游只认两件事：库里「有音频、还没有逐字稿的视频」和「交回来的逐字稿」。
具体由谁转通过配置选择，换实现不改别的环节。
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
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
    """配置里选的转写方式在这台机器上用不了（没装、或系统不支持）。"""


def make(cfg: TranscribeConfig) -> Transcriber:
    if cfg.backend == "qwen-mlx":
        from .qwen_mlx import QwenMlx

        return QwenMlx(cfg.model, cfg.language, cfg.context)
    raise BackendUnavailable(f"不认识的转写方式：{cfg.backend}。目前支持：qwen-mlx")


@dataclass
class Summary:
    done: int = 0
    failed: int = 0
    missing_audio: int = 0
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
    s = Summary()
    rows = db.pending_transcripts(conn, limit)
    log(f"待转写{len(rows)}条")
    for i, row in enumerate(rows, 1):
        platform, video_id = row["platform"], row["video_id"]
        path = Path(row["audio_path"])
        log(f"[{i}/{len(rows)}] {platform} {video_id}")
        if not path.is_file():
            s.missing_audio += 1
            db.mark(conn, platform, video_id, "transcript", status="failed",
                    error=f"音频文件不存在：{path}")
            log("  音频文件不存在，跳过")
            continue
        start = time.monotonic()
        try:
            text = transcriber.transcribe(path).strip()
            if not text:
                raise ValueError("转写结果是空的")
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001 一条坏音频不该打断整批
            conn.rollback()
            s.failed += 1
            s.errors.append(f"{platform} {video_id}: {e}")
            db.mark(conn, platform, video_id, "transcript", status="failed", error=str(e)[:500])
            log(f"  失败：{e}")
            continue
        used = time.monotonic() - start
        db.save_transcript(conn, Transcript(platform, video_id, text, "local", transcriber.name))
        s.done += 1
        s.work_seconds += used
        s.audio_seconds += row["duration_seconds"] or 0
        log(f"  完成：{len(text)}字，用时{used:.0f}秒")
    return s
