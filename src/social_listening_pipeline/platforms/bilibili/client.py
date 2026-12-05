"""和B站打交道的最底层：调用yt-dlp、请求评论接口、把失败分成「风控」和「这条不可用」。"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ... import runner
from ...errors import ItemUnavailable, LoginRequired, RiskControl
from ...throttle import Throttle

# 所有请求（包括交给yt-dlp的）都用同一个浏览器标识，和导出登录信息的那个浏览器对得上。
# 同一份登录信息几分钟内换好几种浏览器、好几个版本，容易被风控打高分。
_UA_OS = (
    "Windows NT 10.0; Win64; x64"
    if sys.platform == "win32"
    else "Macintosh; Intel Mac OS X 10_15_7"
)
USER_AGENT = (
    f"Mozilla/5.0 ({_UA_OS}) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)
HOME = "https://www.bilibili.com"

# 网页版接口的签名（WBI）。做法见bilibili-API-collect的docs/misc/sign/wbi.md，
# yt-dlp的BilibiliBaseIE._sign_wbi也是同一套。密钥从nav接口取，每天会换，缓存一小时。
MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
)
WBI_KEY_TTL = 3600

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
MAX_RESPONSE_SECONDS = 60
LOGIN_LOST_MARKER = "Subtitles are only available when logged in"

# 评论接口的返回码
RISK_CODES = {-352, -401, -412, -509, -799}
LOGIN_CODES = {-101}  # 账号未登录：有登录信息时出现，说明它失效了
UNAVAILABLE_CODES = {-404, 12002, 12009, 12061}  # 视频不存在、评论区已关闭等


class CollectError(Exception):
    """没法归类的失败。记为failed，下次运行会重试。"""


__all__ = ["Client", "CollectError", "LoginRequired", "classify_ytdlp_failure"]


def find_risk(stderr: str) -> str | None:
    for m in RISK_MARKERS:
        if m in stderr:
            return m
    return None


def classify_ytdlp_failure(stderr: str) -> Exception:
    risk = find_risk(stderr)
    if risk:
        return RiskControl(f"B站风控：{risk}")
    for m in UNAVAILABLE_MARKERS:
        if m in stderr:
            return ItemUnavailable(m)
    tail = stderr.strip().splitlines()[-1] if stderr.strip() else "yt-dlp没有给出原因"
    return CollectError(tail[-300:])


def mixin_key(img_key: str, sub_key: str) -> str:
    raw = img_key + sub_key
    return "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]


def wbi_query(params: dict[str, Any], key: str, wts: int) -> str:
    """给参数加上wts和w_rid签名，返回可以直接拼到网址后面的查询串。

    签名算的和真正发出去的是同一个字符串：参数按名字排序，值里去掉!'()*，
    用%20而不是+编码空格（和网页里的encodeURIComponent一致）。
    """
    signed = {k: "".join(c for c in str(v) if c not in "!'()*") for k, v in params.items()}
    signed["wts"] = str(wts)
    query = urllib.parse.urlencode(sorted(signed.items()), quote_via=urllib.parse.quote)
    w_rid = hashlib.md5((query + key).encode("utf-8")).hexdigest()
    return f"{query}&w_rid={w_rid}"


def _key_from_url(url: str) -> str:
    return url.rsplit("/", 1)[-1].split(".", 1)[0]


class _Abandoned(Exception):
    """这次请求已经被放手了（超时或收到停止请求），不要再往下做。"""


class _WaitBeforeRedirect(urllib.request.HTTPRedirectHandler):
    """跳转也是一次请求，跟随之前同样要等。"""

    def __init__(self, throttle: Throttle) -> None:
        self.throttle = throttle
        self.abandoned = False

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.abandoned:
            # 主线程已经不等这次请求了：不再跟随跳转，也不去动请求间隔的记录
            raise _Abandoned
        self.throttle.mark()
        self.throttle.wait()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client:
    def __init__(self, cookies_file: Path | None, throttle: Throttle, tmp_root: Path) -> None:
        self.cookies_file = cookies_file if cookies_file and cookies_file.exists() else None
        self.throttle = throttle
        self.tmp_root = tmp_root
        self._jar: http.cookiejar.MozillaCookieJar | None = None
        self._wbi: tuple[str, float] | None = None  # (拼好的密钥, 取到的时刻)
        tmp_root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            tmp_root.chmod(0o700)
        # 上次如果被强行杀掉，可能留下cookie副本，启动时清掉
        for leftover in tmp_root.glob("cpipe-cookies-*"):
            shutil.rmtree(leftover, ignore_errors=True)

    @property
    def logged_in(self) -> bool:
        return self.cookies_file is not None

    def ytdlp(self, extra: list[str], timeout: float = 900) -> runner.Result:
        """运行一次yt-dlp。失败时抛出分类好的异常。

        - 一次运行内部会发好几个请求，它们之间的间隔由--sleep-requests控制。
          yt-dlp只支持固定值，所以每次运行在设定范围里随机取一个。
          这个间隔管不到yt-dlp内部的自动跳转；下载文件前的等待由调用方另传--sleep-interval。
        - --ignore-config：不读使用者自己的yt-dlp配置，免得那里的代理、cookie设置混进来。
        - yt-dlp退出时会回写cookie文件，所以每次给它一份临时副本。
        """
        args = [
            "yt-dlp", "--ignore-config", "--no-progress",
            "--retries", "0", "--fragment-retries", "0", "--extractor-retries", "0",
            "--sleep-requests", f"{self.throttle.pick():.1f}",
            "--user-agent", USER_AGENT,  # 不让yt-dlp每次随机换一个Windows版浏览器标识
        ]
        with tempfile.TemporaryDirectory(prefix="cpipe-cookies-", dir=self.tmp_root) as tmp:
            if self.cookies_file:
                copy = Path(tmp) / "cookies.txt"
                shutil.copyfile(self.cookies_file, copy)
                if os.name != "nt":
                    copy.chmod(0o600)
                args += ["--cookies", str(copy)]
            # 报错输出里一出现风控特征就立刻终止yt-dlp，不等它继续往下请求
            result = runner.run(args + extra, timeout=timeout, abort_markers=RISK_MARKERS)
        self.throttle.mark()
        # 有些请求失败yt-dlp只打警告、退出码仍是0，所以成功时也要查风控特征
        risk = find_risk(result.stderr)
        if risk:
            raise RiskControl(f"B站风控：{risk}")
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

    def _fetch(self, opener, req, timeout: float) -> str:
        """发一次请求，取回完整的响应正文。

        真正的收发放在另一个线程里做，这里每隔一小会儿看一眼：收到停止请求就立刻放手，
        超过总时限也放手。直接在这里读的话，一次读取可能等很久（服务器慢慢滴数据时
        甚至没有上限），期间既不能响应Ctrl-C，也兑现不了总时限。
        """
        box: dict[str, Any] = {}

        def work() -> None:
            try:
                with opener.open(req, timeout=timeout) as resp:
                    box["body"] = resp.read()  # 正文比声明的长度短时这里会报错
            except BaseException as e:  # noqa: BLE001 带回主线程再分类
                box["error"] = e

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        deadline = time.monotonic() + MAX_RESPONSE_SECONDS
        # 放手时不去关那个连接：另一个线程正在读，关它会一直等到那次读取结束。
        # 那个线程是后台线程，读完或超时后自己结束，不妨碍程序退出。
        # 服务器一直慢慢滴数据时它会一直活着；不过超时算一次失败，连续3次失败整批就停，
        # 所以这样的线程最多攒3个。放手之后它不会再跟随跳转、不会再动请求间隔。
        while worker.is_alive():
            runner.check_stop()
            if time.monotonic() > deadline:
                raise CollectError(f"响应超过{MAX_RESPONSE_SECONDS}秒还没收完")
            worker.join(0.1)
        err = box.get("error")
        if isinstance(err, urllib.error.HTTPError):
            if err.code in (401, 403, 412, 429):
                raise RiskControl(f"B站风控：HTTP {err.code}") from err
            raise CollectError(f"HTTP {err.code}") from err
        if isinstance(err, KeyboardInterrupt):
            raise err
        if err is not None:
            raise CollectError(f"网络错误：{err}") from err
        return box["body"].decode("utf-8", errors="replace")

    def _cookie_jar(self) -> http.cookiejar.MozillaCookieJar:
        """登录信息只读一次，之后同一次运行里都用这一份。

        服务器中途下发的cookie会留在这里，后面的请求接着带上，和浏览器一样；
        但不写回cookies.txt。
        """
        if self._jar is None:
            self._jar = http.cookiejar.MozillaCookieJar()
            if self.cookies_file:
                self._jar.load(str(self.cookies_file), ignore_discard=True, ignore_expires=True)
        return self._jar

    def wbi_key(self) -> str:
        if self._wbi and time.monotonic() - self._wbi[1] < WBI_KEY_TTL:
            return self._wbi[0]
        img = self.get_json("https://api.bilibili.com/x/web-interface/nav").get("wbi_img") or {}
        img_key = _key_from_url(img.get("img_url") or "")
        sub_key = _key_from_url(img.get("sub_url") or "")
        if len(img_key + sub_key) < 64:
            raise CollectError("nav接口没有给出签名密钥（wbi_img）")
        self._wbi = (mixin_key(img_key, sub_key), time.monotonic())
        return self._wbi[0]

    def forget_wbi_key(self) -> None:
        self._wbi = None

    def get_wbi_json(self, url: str, params: dict[str, Any], **kw: Any) -> dict[str, Any]:
        """请求需要签名的网页版接口。取密钥本身也是一次请求，之后照常隔开再发。"""
        before = self._wbi
        key = self.wbi_key()
        if self._wbi is not before:  # 刚去nav取过密钥（第一次，或缓存过期后重取）
            self.throttle.wait()
        return self.get_json(f"{url}?{wbi_query(params, key, int(time.time()))}", **kw)

    def get_json(
        self, url: str, timeout: float = 20, referer: str = f"{HOME}/", origin: str = HOME,
    ) -> dict[str, Any]:
        """请求B站的JSON接口。请求头照着浏览器里页面发的接口请求来。"""
        redirects = _WaitBeforeRedirect(self.throttle)
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar()), redirects
        )
        req = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Referer": referer,
            "Origin": origin,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        })
        try:
            try:
                body = self._fetch(opener, req, timeout)
            except BaseException:
                redirects.abandoned = True
                raise
            data = json.loads(body)
        except json.JSONDecodeError as e:
            # 被拦截时B站返回一个网页而不是JSON。也可能是维护页或内容不完整，
            # 分不清，保守起见同样整批停下。
            raise RiskControl("接口返回的不是JSON（可能是验证页、维护页或内容不完整）") from e
        finally:
            self.throttle.mark()
        code = data.get("code")
        if code in RISK_CODES:
            raise RiskControl(f"B站风控：返回码{code} {data.get('message', '')}")
        if code in LOGIN_CODES:
            if self.logged_in:
                raise LoginRequired(
                    "B站提示未登录。登录信息可能已失效，请重新导出cookies/bilibili.txt"
                )
            # 本来就没登录：只是这一项取不到，别的步骤和别的视频照常
            raise ItemUnavailable("这一项需要登录才能取")
        if code in UNAVAILABLE_CODES:
            raise ItemUnavailable(f"返回码{code} {data.get('message', '')}")
        if code != 0:
            raise CollectError(f"返回码{code} {data.get('message', '')}")
        payload = data.get("data") or {}
        if isinstance(payload, dict) and payload.get("v_voucher"):
            # 返回码是0，但给的是一张「要人机验证」的凭证而不是数据
            raise RiskControl("B站风控：要求人机验证（v_voucher）")
        return payload
