"""调用外部命令行工具（yt-dlp、ffmpeg等）。本仓库不包含这些工具，由使用者自己安装。"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import ToolMissing

_IS_WINDOWS = sys.platform == "win32"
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


# ---- 停止请求 ----
# 采集被Ctrl-C或kill时，信号处理函数不直接抛异常（异常可能落在「子进程刚起来、
# 还没登记」的那一刻，清理就会漏掉它），而是调用request_stop()：
# 记下「该停了」，并终止所有登记在册的外部程序。之后程序在安全的位置
# （刚登记完一个外部程序、等它结束之后、每次等待间隔时）检查这个记号并退出。

# 这个记号只是一个普通的真假值，不用threading.Event：信号处理函数可能正好打断
# 一段持有Event内部锁的代码，再去碰同一把锁就会把自己卡死。
_stop = False
_live: set[subprocess.Popen] = set()
_live_lock = threading.Lock()
_POLL_SECONDS = 0.2


def request_stop() -> None:
    """可以在信号处理函数里调用，也可以重复调用。不加锁、不等待。"""
    global _stop
    _stop = True
    for proc in list(_live):
        _kill_group(proc)


def stop_requested() -> bool:
    return _stop


def check_stop() -> None:
    if _stop:
        raise KeyboardInterrupt


def reset_stop() -> None:
    global _stop
    _stop = False


def sleep(seconds: float) -> None:
    """可以被停止请求打断的等待：每隔一小会儿看一眼停止记号。"""
    deadline = time.monotonic() + seconds
    while True:
        check_stop()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_POLL_SECONDS, remaining))


if _IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

    class _JobBasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JobExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobBasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _jobs: dict[subprocess.Popen, int] = {}

    def _attach_group(proc: subprocess.Popen) -> None:
        """Windows：把子进程挂进Job Object，它派生的孙进程会自动归入同一组，便于整树终止。"""
        handle = getattr(proc, "_handle", None)
        if not handle:
            return
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return
        info = _JobExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok or not _kernel32.AssignProcessToJobObject(job, int(handle)):
            _kernel32.CloseHandle(job)
            return
        _jobs[proc] = int(job)

    def _kill_group(proc: subprocess.Popen) -> None:
        """连同它启动的子进程一起终止。可在信号处理函数或读线程里重复调用。"""
        job = _jobs.get(proc)
        if job:
            _kernel32.TerminateJobObject(job, 1)
        try:
            proc.kill()
        except OSError:
            pass

    def _release_group(proc: subprocess.Popen) -> None:
        job = _jobs.pop(proc, None)
        if job:
            _kernel32.CloseHandle(job)

else:

    def _attach_group(proc: subprocess.Popen) -> None:
        pass

    def _kill_group(proc: subprocess.Popen) -> None:
        """连同它启动的子进程一起终止。"""
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _release_group(proc: subprocess.Popen) -> None:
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
    exe = require(args[0])
    cmd = [exe, *args[1:]] if _IS_WINDOWS else args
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
        check_stop()
        # 单独一个进程组：终止时能把它启动的子进程一并带走
        popen_kwargs = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if _IS_WINDOWS
            else {"start_new_session": True}
        )
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, **popen_kwargs
        )
        _attach_group(proc)
        with _live_lock:
            _live.add(proc)
        if _stop:  # 停止请求正好在启动和登记之间到达：现在补上
            _kill_group(proc)
        threads = [
            threading.Thread(target=read, args=(proc.stdout.fileno(), out, False), daemon=True),
            threading.Thread(target=read, args=(proc.stderr.fileno(), err, bool(markers)),
                             daemon=True),
        ]
        for t in threads:
            t.start()
        try:
            if _IS_WINDOWS:
                # Windows上WaitForSingleObject不会被SIGBREAK唤醒，分段等待以便及时执行信号处理函数
                deadline = time.monotonic() + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    try:
                        proc.wait(timeout=min(_POLL_SECONDS, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        if _stop:
                            _kill_group(proc)
                            break
            else:
                proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
    except BaseException:
        if proc is not None:
            _kill_group(proc)  # 被打断时不留下还在请求的子进程
            proc.wait()
            with _live_lock:
                _live.discard(proc)
            for t in threads:
                t.join(timeout=_DRAIN_SECONDS)
            _release_group(proc)
            for pipe in (proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass
        raise
    # 主程序已结束或超时：把整个进程组清掉，管道才会关闭，读线程才能读到结尾
    _kill_group(proc)
    proc.wait()
    with _live_lock:
        _live.discard(proc)
    for t in threads:
        t.join(timeout=_DRAIN_SECONDS)
    _release_group(proc)
    for pipe in (proc.stdout, proc.stderr):
        try:
            pipe.close()
        except OSError:
            pass
    check_stop()  # 是被停止请求终止的：不把它当成这个程序自己的失败
    stdout = b"".join(out).decode("utf-8", errors="replace")
    stderr = b"".join(err).decode("utf-8", errors="replace")
    if _IS_WINDOWS:
        stdout = stdout.replace("\r\n", "\n")
        stderr = stderr.replace("\r\n", "\n")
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
        stdout=stdout,
        stderr=stderr,
        aborted_on=hit[0] if hit else "",
        timed_out=timed_out,
    )
