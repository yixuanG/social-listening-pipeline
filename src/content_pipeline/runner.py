"""调用外部命令行工具（yt-dlp、ffmpeg等）。本仓库不包含这些工具，由使用者自己安装。"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import ToolMissing


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def require(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        raise ToolMissing(f"没有找到{tool}，请先安装。")
    return path


def run(args: list[str], timeout: float = 600, cwd: Path | None = None) -> Result:
    require(args[0])
    try:
        p = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, cwd=cwd, errors="replace"
        )
    except subprocess.TimeoutExpired as e:
        out = e.stdout if isinstance(e.stdout, str) else ""
        return Result(124, out, f"超过{timeout:.0f}秒没有结束")
    return Result(p.returncode, p.stdout, p.stderr)
