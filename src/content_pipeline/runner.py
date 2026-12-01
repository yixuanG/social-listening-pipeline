"""调用外部命令行工具（yt-dlp、ffmpeg等）。本仓库不包含这些工具，由使用者自己安装。"""

from __future__ import annotations

import shutil
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import ToolMissing


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str
    aborted_on: str = ""  # 因为输出里出现了哪个特征而被提前终止
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.aborted_on and not self.timed_out


def require(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        raise ToolMissing(f"没有找到{tool}，请先安装。")
    return path


def run(
    args: list[str],
    timeout: float = 600,
    cwd: Path | None = None,
    abort_markers: Sequence[str] = (),
) -> Result:
    """运行一个外部程序并等它结束。

    abort_markers：程序的报错输出里一出现其中任何一个，就立刻终止它，不等它自己结束。
    用来在外部工具「只打警告、继续往下请求」时及时停手。
    超时或被终止时，已经收到的输出照样返回。
    """
    require(args[0])
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", cwd=cwd
    )
    out: list[str] = []
    err: list[str] = []
    hit: list[str] = []

    def read_stdout() -> None:
        for line in proc.stdout:  # type: ignore[union-attr]
            out.append(line)

    def read_stderr() -> None:
        for line in proc.stderr:  # type: ignore[union-attr]
            err.append(line)
            if not hit:
                for m in abort_markers:
                    if m in line:
                        hit.append(m)
                        proc.kill()
                        break

    threads = [
        threading.Thread(target=read_stdout, daemon=True),
        threading.Thread(target=read_stderr, daemon=True),
    ]
    for t in threads:
        t.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait()
    except BaseException:
        proc.kill()  # 被Ctrl-C打断时不留下还在请求的子进程
        proc.wait()
        raise
    for t in threads:
        t.join(timeout=5)
    stderr = "".join(err)
    if timed_out:
        stderr += f"\n超过{timeout:.0f}秒没有结束"
    return Result(
        returncode=124 if timed_out else proc.returncode,
        stdout="".join(out),
        stderr=stderr,
        aborted_on=hit[0] if hit else "",
        timed_out=timed_out,
    )
