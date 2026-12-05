"""把一个文件下到本地。几个地址是同一个文件的不同下载节点，前一个不行换下一个。"""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import runner
from .throttle import Throttle

_UA_OS = (
    "Windows NT 10.0; Win64; x64"
    if sys.platform == "win32"
    else "Macintosh; Intel Mac OS X 10_15_7"
)
USER_AGENT = (
    f"Mozilla/5.0 ({_UA_OS}) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_SECONDS = 900


class DownloadError(Exception):
    pass


def fetch_file(urls: list[str], dest: Path, throttle: Throttle, referer: str) -> Path:
    last: Exception | None = None
    for n, url in enumerate(urls):
        if n:
            throttle.wait()
        try:
            _one(url, dest, referer)
            return dest
        except (urllib.error.URLError, OSError, DownloadError) as e:
            last = e
        finally:
            throttle.mark()
    raise DownloadError(f"文件下载失败：{last}")


def _one(url: str, dest: Path, referer: str) -> None:
    part = dest.with_name(dest.name + ".part")
    # 有的下载节点不带来源页就拒绝
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Referer": referer})
    runner.check_stop()
    deadline = time.monotonic() + MAX_SECONDS
    try:
        with urllib.request.urlopen(req, timeout=10) as resp, part.open("wb") as f:  # noqa: S310
            expected = int(resp.headers.get("Content-Length") or 0)
            got = 0
            while chunk := resp.read(256 * 1024):
                runner.check_stop()
                if time.monotonic() > deadline:
                    raise DownloadError(f"下载超过{MAX_SECONDS}秒")
                f.write(chunk)
                got += len(chunk)
        if got == 0 or (expected and got != expected):
            raise DownloadError(f"文件没下完整：应有{expected}字节，实际{got}字节")
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)
