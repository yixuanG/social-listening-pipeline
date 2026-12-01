"""和B站打交道的最底层：调用yt-dlp、请求评论接口、把失败分成「风控」和「这条不可用」。"""

from __future__ import annotations

import http.cookiejar
import json
import shutil
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ... import runner
from ...errors import ItemUnavailable, RiskControl

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# yt-dlp的退出码对风控和单条失效都是1，只能看报错文本。先判风控。
RISK_MARKERS = (
    "HTTP Error 412",
    "blocked by server (412)",
    "blocked by server (401)",
    "Unable to download video info: 401",
    "rejected by server (352)",
    "Unable to download video info: 352",
    "exceeded the rate limit",
    "HTTP Error 429",
)
UNAVAILABLE_MARKERS = (
    "This video may be deleted or geo-restricted",
    "This is a supporter-only video",
    "for premium members only",
    "This video is restricted",
    "purchase the course",
    "No valid video URL found",
)
LOGIN_LOST_MARKER = "Subtitles are only available when logged in"

# 评论接口的返回码
RISK_CODES = {-352, -401, -412, -509, -799}
UNAVAILABLE_CODES = {-404, 12002, 12009, 12061}  # 视频不存在、评论区已关闭等


class CollectError(Exception):
    """没法归类的失败。记为failed，下次运行会重试。"""


class LoginRequired(Exception):
    """这个操作需要登录信息，但没有提供，或已经失效。"""


def classify_ytdlp_failure(stderr: str) -> Exception:
    for m in RISK_MARKERS:
        if m in stderr:
            return RiskControl(f"B站风控：{m}")
    for m in UNAVAILABLE_MARKERS:
        if m in stderr:
            return ItemUnavailable(m)
    tail = stderr.strip().splitlines()[-1] if stderr.strip() else "yt-dlp没有给出原因"
    return CollectError(tail[-300:])


class Client:
    def __init__(self, cookies_file: Path | None, sleep_requests: float = 3.0) -> None:
        self.cookies_file = cookies_file if cookies_file and cookies_file.exists() else None
        self.sleep_requests = sleep_requests

    @property
    def logged_in(self) -> bool:
        return self.cookies_file is not None

    def ytdlp(self, extra: list[str], timeout: float = 900) -> runner.Result:
        """运行一次yt-dlp。失败时抛出分类好的异常。

        yt-dlp退出时会回写cookie文件，所以每次给它一份临时副本。
        """
        args = [
            "yt-dlp", "--no-progress",
            "--retries", "0", "--fragment-retries", "0", "--extractor-retries", "0",
            "--sleep-requests", str(self.sleep_requests),
        ]
        with tempfile.TemporaryDirectory(prefix="cpipe-cookies-") as tmp:
            if self.cookies_file:
                copy = Path(tmp) / "cookies.txt"
                shutil.copyfile(self.cookies_file, copy)
                args += ["--cookies", str(copy)]
            result = runner.run(args + extra, timeout=timeout)
        if not result.ok:
            # 出错时yt-dlp仍可能往标准输出打印一份合法的JSON，不能当成功
            raise classify_ytdlp_failure(result.stderr)
        return result

    def ytdlp_json(self, extra: list[str]) -> tuple[dict[str, Any], str]:
        result = self.ytdlp(["-J", *extra])
        try:
            return json.loads(result.stdout), result.stderr
        except json.JSONDecodeError as e:
            raise CollectError(f"yt-dlp的输出不是JSON：{e}") from e

    def get_json(self, url: str, timeout: float = 20) -> dict[str, Any]:
        """请求B站的JSON接口。"""
        jar = http.cookiejar.MozillaCookieJar()
        if self.cookies_file:
            jar.load(str(self.cookies_file), ignore_discard=True, ignore_expires=True)
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"}
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 412, 429):
                raise RiskControl(f"B站风控：HTTP {e.code}") from e
            raise CollectError(f"HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise CollectError(f"网络错误：{e}") from e
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            # 被拦截时B站返回一个网页而不是JSON
            raise RiskControl("B站风控：接口返回的不是JSON") from e
        code = data.get("code")
        if code in RISK_CODES:
            raise RiskControl(f"B站风控：返回码{code} {data.get('message', '')}")
        if code in UNAVAILABLE_CODES:
            raise ItemUnavailable(f"返回码{code} {data.get('message', '')}")
        if code != 0:
            raise CollectError(f"返回码{code} {data.get('message', '')}")
        return data.get("data") or {}
