"""把字幕文件转成纯文本逐字稿。"""

from __future__ import annotations

import re

_TIME_LINE = re.compile(r"^\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}")
_TAG = re.compile(r"<[^>]+>|\{\\[^}]*\}")


def srt_to_text(srt: str) -> str:
    """SRT或VTT转纯文本：去掉序号、时间轴和样式标记，相邻重复的行只留一条。"""
    lines: list[str] = []
    expect_text = False
    for raw in srt.replace("﻿", "").splitlines():
        line = raw.strip()
        if not line:
            expect_text = False
            continue
        if _TIME_LINE.match(line):
            expect_text = True
            continue
        if not expect_text:
            continue  # 序号行、WEBVTT头、NOTE等
        text = _TAG.sub("", line).strip()
        if text and (not lines or lines[-1] != text):
            lines.append(text)
    return "\n".join(lines)
