"""语音转文字。

上下游只认两件事：库里「还没有逐字稿的视频」和「交回来的逐字稿」。
具体由谁转（本机模型，或外部工具）通过配置选择，换实现不改别的环节。
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol


class Transcriber(Protocol):
    name: str

    def transcribe(self, audio_path: Path) -> str:
        """返回逐字稿：逐字、不润色、不漏句。"""
        ...
