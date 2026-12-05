"""和抖音打交道的最底层。

抖音的接口要算签名，这里不自己算，而是请求使用者在本机另外启动的TikTokDownloader
（它的「Web API模式」，默认 http://127.0.0.1:5555 ）。我们只发HTTP请求、读它的日志，
不引入、不拷贝它的代码（它是GPL-3.0，和本仓库的MIT不混）。安装和启动方法见docs/抖音.md。

它的接口有个麻烦：不管抖音那边出了什么事，一律回「HTTP 200、data为空」。
出事的原因只写在它的运行日志里，所以失败时要去读日志里这次请求新增的那几行来分类。
"""

from __future__ import annotations

import base64
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ... import runner
from ...errors import ItemUnavailable, LoginRequired, RiskControl, ToolMissing
from ...throttle import Throttle

_UA_OS = (
    "Windows NT 10.0; Win64; x64"
    if sys.platform == "win32"
    else "Macintosh; Intel Mac OS X 10_15_7"
)
USER_AGENT = (
    f"Mozilla/5.0 ({_UA_OS}) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REFERER = "https://www.douyin.com/"
GUEST_URL = "https://ttwid.bytedance.com/ttwid/union/register/"
GUEST_BODY = (
    b'{"region":"cn","aid":1768,"needFid":false,"service":"www.ixigua.com",'
    b'"migrate_info":{"ticket":"","source":"node"},"cbUrlProtocol":"https","union":true}'
)

RISK_HTTP = {"401", "403", "405", "412", "429", "444"}
RISK_WORDS = ("verify_center", "captcha", "slide_verify", "ArgusSecurityPlugin", "Uifid Not Found",
              "Signature Not Found", "Sign Invalid", "Sign Expired")
LOGIN_WORDS = ("未登录",)
# 正文里的status_code（只有「数据解析失败」时TikTokDownloader才把正文记进日志）。
# 响应头里也有一个status_code，但值带引号（'0'），这里只认不带引号的整数。
_STATUS_CODE = re.compile(r"""['"]status_code['"]\s*:\s*(\d+)""")
LOGIN_CODES = {"8", "2483"}
RISK_CODES = {"10000", "10001", "2154", "2156"}
# 搜索被拦时正文里的search_nil_info（同样只在正文进日志时看得到）
_SEARCH_NIL_RISK = re.compile(
    r"""['"]search_nil_(?:type|item)['"]\s*:\s*['"](?:verify_check|hit_shark)['"]""")

# 要求过人机验证时抖音照样回200和一个合法的空结果，信号只在响应头里。TikTokDownloader
# 不记响应正文、但完整记录响应头（2026-12-02实测：搜索翻到第2页时回563字节，
# 响应头多了x-vc-bdturing-parameters，base64解出来是{"type":"verify","subtype":
# "semantic_reasoning",...}）。做法参照cv-cat/DouYin_Spider的check_risk_response。
_VERIFY_HEADERS = {
    "x-vc-bdturing-parameters": "要求过验证码",
    "bdturing-verify": "要求过验证码",
    "x-tt-verify-passport-decision": "要求账号安全验证",
}
_VERIFY_HEADER = re.compile(
    r"""['"](""" + "|".join(map(re.escape, _VERIFY_HEADERS))
    + r""")['"]\s*:\s*(?:'([^']+)'|"([^"]+)")""",
    re.IGNORECASE,
)
NETWORK_WORDS = ("请求超时", "网络异常")
BAD_JSON = "不是有效的 JSON"
NO_COMMENTS = "无评论"
SMALL_REPLY_BYTES = 500
DOWNLOAD_SECONDS = 900

_ABORT_HEADER = re.compile(
    r"""x-whale-throughput-abort-data['"]\s*:\s*['"]([A-Za-z0-9+/=_-]+)['"]""", re.IGNORECASE)
# 两种写法都要认：取数据的接口先记「Response Code: 403」；展开短链那条路遇到非2xx时
# 不记这一行，只记「响应码异常：HTTP Error 403: ...」
_HTTP_CODE = re.compile(r"(?:Response Code:|HTTP Error)\s*(\d{3})")
_LENGTH = re.compile(r"'content-length'\s*:\s*'(\d+)'")


HOW_TO_LOGIN = "请按docs/抖音.md把小号的登录信息填进TikTokDownloader的配置，再重启它。"


class CollectError(Exception):
    """没法归类的失败。记为failed，下次运行会重试。"""


def _verify_reason(log: str) -> str | None:
    """响应头里有没有「要过验证」的信号。有的话返回一句给人看的说明（不带原始值）。"""
    m = _VERIFY_HEADER.search(log)
    if not m:
        return None
    what = _VERIFY_HEADERS[m.group(1).lower()]
    try:
        value = (m.group(2) or m.group(3)).replace("+", "-").replace("/", "_")
        info = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        kind = info.get("subtype") or info.get("type") if isinstance(info, dict) else None
    except (ValueError, TypeError):
        kind = None
    return f"{what}（{kind}）" if kind else what


def _forced_login(log: str) -> bool:
    for value in _ABORT_HEADER.findall(log):
        try:
            decoded = base64.b64decode(value + "=" * (-len(value) % 4))
            if "强制登录" in decoded.decode("utf-8", "replace"):
                return True
        except ValueError:
            continue
    return False


def trouble_in(log: str, logged_in: bool) -> Exception | None:
    """日志里有没有「要登录」「被风控」「网络出错」的迹象。没有返回None。

    先判登录，再判风控：没登录时抖音回的也是一个空响应，和被拦截长得一样，只有响应头不同。
    """
    body_codes = set(_STATUS_CODE.findall(log))
    if _forced_login(log) or any(w in log for w in LOGIN_WORDS) or body_codes & LOGIN_CODES:
        if logged_in:
            return LoginRequired(f"抖音提示要登录：登录信息可能已失效。{HOW_TO_LOGIN}")
        return LoginRequired(f"抖音要求登录才能取这项内容。{HOW_TO_LOGIN}")
    verify = _verify_reason(log)
    if verify:
        return RiskControl(
            f"抖音风控：{verify}。请按docs/抖音.md在登录用的浏览器窗口里过一次验证，"
            "更新登录信息后再跑"
        )
    codes = set(_HTTP_CODE.findall(log))
    if codes & RISK_HTTP:
        return RiskControl(f"抖音风控：HTTP {'、'.join(sorted(codes & RISK_HTTP))}")
    if body_codes & RISK_CODES:
        return RiskControl(f"抖音风控：status_code {'、'.join(sorted(body_codes & RISK_CODES))}")
    if _SEARCH_NIL_RISK.search(log):
        return RiskControl("抖音风控：搜索结果被拦（search_nil_info）")
    for word in RISK_WORDS:
        if word in log:
            return RiskControl(f"抖音风控：{word}")
    if BAD_JSON in log:
        return RiskControl("抖音返回的不是正常数据（可能是验证码页或被拦截）")
    if any(w in log for w in NETWORK_WORDS):
        return CollectError("TikTokDownloader请求抖音时超时或网络出错")
    return None


def classify_failure(log: str, what: str, logged_in: bool) -> Exception:
    """接口回了空结果：根据日志里这次请求新增的内容判断是哪一类失败。

    what是这次在做什么：detail（单条作品）、comment、account、search、share。
    """
    found = trouble_in(log, logged_in)
    if found is not None:
        return found
    codes = set(_HTTP_CODE.findall(log))
    if not log.strip():
        return CollectError(
            "TikTokDownloader没有取到数据，也读不到它的日志，分不清原因。"
            "请在配置的[douyin]里填log_dir，并在TikTokDownloader里打开运行日志"
        )
    # 「数据解析失败」说明抖音回了一个它不认识的东西，不能当成作品不存在
    if what == "detail" and codes == {"200"} and "数据解析失败" not in log:
        sizes = [int(n) for n in _LENGTH.findall(log)]
        if sizes and max(sizes) < SMALL_REPLY_BYTES:
            return ItemUnavailable("作品不存在、已删除或不公开")
    return CollectError("TikTokDownloader没有取到数据，日志里看不出原因")


def _blocking(work: Callable[[], Any], seconds: float, what: str) -> Any:
    """在另一个线程里做一件会卡住的事，这里每隔一小会儿看一眼停止请求和总时限。"""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = work()
        except BaseException as e:  # noqa: BLE001 带回主线程再分类
            box["error"] = e

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    deadline = time.monotonic() + seconds
    while worker.is_alive():
        runner.check_stop()
        if time.monotonic() > deadline:
            raise CollectError(f"{what}超过{seconds:g}秒还没完成")
        worker.join(0.1)
    if "error" in box:
        raise box["error"]
    return box["value"]


class Client:
    def __init__(self, api_url: str, throttle: Throttle, log_dir: Path | None = None) -> None:
        self.api_url = api_url.rstrip("/")
        self.throttle = throttle
        self.log_dir = log_dir if log_dir and log_dir.is_dir() else None
        self._logged_in: bool | None = None
        self._guest = ""

    @property
    def logged_in(self) -> bool:
        """TikTokDownloader自己的配置里有没有登录信息。第一次用到时问它一次。

        登录信息只放在它那边（它算签名、续期都用自己配置里的那一份），不经过本管线。
        """
        if self._logged_in is None:
            cookie = self._request("GET", "/settings", None, 15).get("cookie")
            if isinstance(cookie, dict):
                text = " ".join(k for k, v in cookie.items() if v)
            else:
                text = str(cookie or "")
            self._logged_in = "sessionid" in text
        return self._logged_in

    # ---- 游客身份 ----

    def _guest_for_request(self) -> str:
        if not self._guest:
            self._guest = self._guest_cookie()
            self.throttle.mark()
            self.throttle.wait()
        return self._guest

    def _guest_cookie(self) -> str:
        """没有登录信息时向抖音要一个游客身份。只够取单条作品和评论。"""
        req = urllib.request.Request(
            GUEST_URL, data=GUEST_BODY, method="POST",
            headers={"Content-Type": "text/plain;charset=UTF-8", "Referer": REFERER,
                     "User-Agent": USER_AGENT},
        )

        def work() -> str:
            with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
                for line in resp.headers.get_all("Set-Cookie") or []:
                    if line.startswith("ttwid="):
                        return line.split(";", 1)[0]
            return ""

        try:
            cookie = _blocking(work, 20, "取游客身份")
        except urllib.error.HTTPError as e:
            raise RiskControl(f"取抖音游客身份被拒：HTTP {e.code}") from e
        except OSError as e:
            raise CollectError(f"取抖音游客身份时网络出错：{e}") from e
        if not cookie:
            raise CollectError("抖音没有给游客身份")
        return cookie

    # ---- 请求本机的TikTokDownloader ----

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        req = urllib.request.Request(
            self.api_url + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )

        def work() -> dict[str, Any]:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return json.loads(resp.read())

        try:
            reply = _blocking(work, timeout + 5, "等TikTokDownloader回应")
        except urllib.error.HTTPError as e:
            raise CollectError(f"TikTokDownloader报错：HTTP {e.code}") from e
        except (urllib.error.URLError, ConnectionError) as e:
            raise ToolMissing(
                f"连不上TikTokDownloader（{self.api_url}）。"
                "请先按docs/抖音.md把它以Web API模式启动。"
            ) from e
        except (OSError, ValueError) as e:
            raise CollectError(f"TikTokDownloader的回应读不了：{e}") from e
        if not isinstance(reply, dict):
            raise CollectError("TikTokDownloader的回应不是预期的格式")
        return reply

    def _log_sizes(self) -> dict[Path, int]:
        if not self.log_dir:
            return {}
        return {p: p.stat().st_size for p in self.log_dir.glob("*.log")}

    def _log_since(self, before: dict[Path, int]) -> str:
        if not self.log_dir:
            return ""
        parts = []
        for path in sorted(self.log_dir.glob("*.log")):
            start = before.get(path, 0)
            with path.open("rb") as f:
                f.seek(start)
                parts.append(f.read().decode("utf-8", "replace"))
        return "".join(parts)

    def call(
        self, path: str, body: dict[str, Any], what: str, timeout: float = 90
    ) -> tuple[Any, str]:
        """调一个取数据的接口。返回（数据，这次请求新增的日志）。

        数据为空时：评论区确实没有评论、搜索确实没结果，返回空；其余按日志分类后抛出。
        """
        payload = {**body, "source": True}
        if not self.logged_in:
            payload["cookie"] = self._guest_for_request()
        before = self._log_sizes()
        try:
            reply = self._request("POST", path, payload, timeout)
        finally:
            self.throttle.mark()
        log = self._log_since(before)
        data = reply.get("data")
        # 翻好几页的请求，前几页成功、后面某一页被拦或出错时，它仍把已拿到的部分当成功返回。
        # 所以有数据也要看日志：被风控必须整批停；半份列表不能当成全部
        trouble = trouble_in(log, self.logged_in)
        if trouble is not None and (data is None or not isinstance(trouble, CollectError)
                                    or what in ("account", "search")):
            if isinstance(data, list) and data and what in ("account", "search"):
                # 翻页中途被拦：前几页拿到的也不用，说清楚，免得以为只采到这么多
                how = "中断" if isinstance(trouble, CollectError) else "被拦"
                raise type(trouble)(
                    f"{trouble}（翻页中途{how}，已放弃前面拿到的{len(data)}条不完整结果）")
            raise trouble
        if data:
            return data, log
        if what == "comment" and NO_COMMENTS in log:
            return [], log
        if what == "search" and "为空" in str(reply.get("message") or ""):
            return [], log
        raise classify_failure(log, what, self.logged_in)

    def expand(self, text: str) -> str:
        """把分享短链（或带短链的分享文案）展开成完整地址。

        展开失败时TikTokDownloader会把原来的短链原样还回来，所以同样要看日志：
        被风控必须整批停，不能当成「这条链接不可用」跳过去接着请求。
        """
        before = self._log_sizes()
        try:
            reply = self._request("POST", "/douyin/share", {"text": text}, 30)
        finally:
            self.throttle.mark()
        log = self._log_since(before)
        trouble = trouble_in(log, self.logged_in)
        if trouble is not None:
            raise trouble
        url = str(reply.get("url") or "")
        if not url or url.strip() == text.strip() or "v.douyin.com" in url:
            if "404" in _HTTP_CODE.findall(log):
                raise ItemUnavailable("分享链接已失效")
            raise CollectError("分享链接没有展开成功")
        return url

    # ---- 下载 ----

    def download(self, urls: list[str], dest: Path) -> Path:
        """把视频文件下到dest。几个地址是同一个文件的不同下载节点，前一个不行换下一个。"""
        last: Exception | None = None
        for n, url in enumerate(urls):
            if n:
                self.throttle.wait()
            try:
                self._download_one(url, dest)
                return dest
            except (urllib.error.URLError, OSError, CollectError) as e:
                last = e
            finally:
                self.throttle.mark()
        raise CollectError(f"视频文件下载失败：{last}")

    def _download_one(self, url: str, dest: Path) -> None:
        part = dest.with_name(dest.name + ".part")
        # 有的下载节点不带来源页就拒绝
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Referer": REFERER})
        runner.check_stop()
        deadline = time.monotonic() + DOWNLOAD_SECONDS
        try:
            with urllib.request.urlopen(req, timeout=10) as resp, part.open("wb") as f:  # noqa: S310
                expected = int(resp.headers.get("Content-Length") or 0)
                got = 0
                while chunk := resp.read(256 * 1024):
                    runner.check_stop()
                    if time.monotonic() > deadline:
                        raise CollectError(f"下载超过{DOWNLOAD_SECONDS}秒")
                    f.write(chunk)
                    got += len(chunk)
            if got == 0 or (expected and got != expected):
                raise CollectError(f"文件没下完整：应有{expected}字节，实际{got}字节")
            part.replace(dest)
        finally:
            part.unlink(missing_ok=True)
