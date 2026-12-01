"""音频处理：统一转成语音识别用的格式。"""

from __future__ import annotations

from pathlib import Path

from . import runner


class MediaError(Exception):
    pass


def to_speech_audio(src: Path, dst: Path, delete_source: bool = True) -> Path:
    """转成16k单声道32k码率的MP3。1分钟约240KB。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.stem + ".part" + dst.suffix)
    r = runner.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1",
         "-ar", "16000", "-b:a", "32k", str(tmp)]
    )
    if not r.ok or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise MediaError(f"转音频失败：{src.name}：{r.stderr.strip()[-300:]}")
    tmp.replace(dst)  # 写完才改名，中断不会留下半个文件
    if delete_source and src != dst:
        src.unlink(missing_ok=True)
    return dst
