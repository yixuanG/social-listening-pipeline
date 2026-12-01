"""调用外部命令行工具（yt-dlp、ffmpeg等）。本仓库不包含这些工具，由使用者自己安装。"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import ToolMissing

_DRAIN_SECONDS = 5  # 程序结束后，最多再等这么久把管道里剩下的输出读完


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


def _kill_group(proc: subprocess.Popen) -> None:
    """连同它启动的子进程一起终止。"""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run(
    args: list[str],
    timeout: float = 600,
    cwd: Path | None = None,
    abort_markers: Sequence[str] = (),
) -> Result:
    """运行一个外部程序并等它结束。

    abort_markers：程序的报错输出里一出现其中任何一个，就立刻终止它，不等它自己结束，
    也不等它输出换行。用来在外部工具「只打警告、继续往下请求」时及时停手。
    超时或被终止时，已经收到的输出照样返回。
    """
    require(args[0])
    out: list[bytes] = []
    err: list[bytes] = []
    hit: list[str] = []
    markers = [m.encode() for m in abort_markers]
    keep = max((len(m) for m in markers), default=1) - 1  # 特征可能被拆在两块数据之间

    proc: subprocess.Popen | None = None

    def read(fd: int, sink: list[bytes], watch: bool) -> None:
        tail = b""
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                return
            if not chunk:
                return
            sink.append(chunk)
            if watch and not hit:
                window = tail + chunk
                for m, text in zip(markers, abort_markers, strict=True):
                    if m in window:
                        hit.append(text)
                        _kill_group(proc)
                        break
                tail = window[-keep:] if keep else b""

    threads: list[threading.Thread] = []
    timed_out = False
    try:
        # 单独一个进程组：终止时能把它启动的子进程一并带走。
        # 启动放在try里面：刚启动就被打断，也会走到下面的清理。
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, start_new_session=True
        )
        threads = [
            threading.Thread(target=read, args=(proc.stdout.fileno(), out, False), daemon=True),
            threading.Thread(target=read, args=(proc.stderr.fileno(), err, bool(markers)),
                             daemon=True),
        ]
        for t in threads:
            t.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
    except BaseException:
        if proc is not None:
            _kill_group(proc)  # 被Ctrl-C打断时不留下还在请求的子进程
            proc.wait()
        raise
    # 主程序已结束或超时：把整个进程组清掉，管道才会关闭，读线程才能读到结尾
    _kill_group(proc)
    proc.wait()
    for t in threads:
        t.join(timeout=_DRAIN_SECONDS)
    for pipe in (proc.stdout, proc.stderr):
        try:
            pipe.close()
        except OSError:
            pass
    stderr = b"".join(err).decode("utf-8", errors="replace")
    if timed_out:
        stderr += f"\n超过{timeout:.0f}秒没有结束"
    if timed_out:
        code = 124
    elif hit:
        code = 1
    else:
        code = proc.returncode
    return Result(
        returncode=code,
        stdout=b"".join(out).decode("utf-8", errors="replace"),
        stderr=stderr,
        aborted_on=hit[0] if hit else "",
        timed_out=timed_out,
    )
