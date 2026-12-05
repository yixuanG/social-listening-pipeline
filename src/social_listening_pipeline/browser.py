"""驱动一个真实的浏览器窗口：打开页面、读页面里的数据、拿页面自己发出的接口响应。

给接口签名变得很快的平台用（小红书）：不自己算签名，让浏览器照常访问，我们只在旁边看。
走的是Chromium系浏览器都支持的调试接口（Chrome、ego lite、Edge都行），只用标准库。

浏览器用单独的资料目录启动，和使用者平时用的浏览器互不相干；登录状态留在那个目录里。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import runner
from .errors import ToolMissing

_IS_WINDOWS = sys.platform == "win32"


def _windows_candidates() -> tuple[str, ...]:
    import winreg

    roots = [
        p
        for p in (
            os.environ.get("LOCALAPPDATA"),
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
        )
        if p
    ]
    found: list[str] = []

    def add(path: str) -> None:
        cleaned = path.strip().strip('"')
        if cleaned and cleaned not in found:
            found.append(cleaned)

    def add_app_paths(exe: str) -> None:
        subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    value, _ = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            if isinstance(value, str):
                add(value)

    # 按顺序找：ego lite、Chrome、Chromium、Edge；同一浏览器先查常见目录，再查注册表兜底
    specs = (
        (r"ego lite\ego lite.exe", ""),
        (r"Google\Chrome\Application\chrome.exe", "chrome.exe"),
        (r"Chromium\Application\chrome.exe", ""),
        (r"Microsoft\Edge\Application\msedge.exe", "msedge.exe"),
    )
    for rel, reg_exe in specs:
        for root in roots:
            add(str(Path(root) / rel))
        if reg_exe:
            add_app_paths(reg_exe)
    return tuple(found)


CANDIDATES: tuple[str, ...] = (
    _windows_candidates()
    if _IS_WINDOWS
    else (
        "/Applications/ego lite.app/Contents/MacOS/ego lite",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    )
)
ON_PATH = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
    "msedge",
)
POLL = 0.2
STOP_PATIENCE = (10, 5)  # 请它退出后等几秒；不退就强制结束，再等几秒


class BrowserError(Exception):
    """浏览器这边出了问题：没连上、页面没反应、调试接口报错。"""


def find_browser(configured: str = "") -> str:
    if configured:
        path = Path(configured).expanduser()
        if path.is_file():
            return str(path)
        raise ToolMissing(f"配置里的浏览器不存在：{path}")
    for path in CANDIDATES:
        if Path(path).is_file():
            return path
    for name in ON_PATH:
        found = shutil.which(name)
        if found:
            return found
    raise ToolMissing(
        "没有找到可用的浏览器。请安装Chrome（或ego lite、Chromium、Edge），"
        "或在配置的[browser]里用path指定它的位置。"
    )


# ---------- 调试接口用的长连接（WebSocket，RFC 6455里用得到的那一小部分） ----------

class WebSocket:
    def __init__(self, url: str, timeout: float = 10) -> None:
        u = urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise BrowserError("浏览器的调试接口没有回应")
            head += chunk
        head, _, rest = head.partition(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise BrowserError("浏览器的调试接口拒绝了连接")
        self._buf = rest
        self._parts: list[bytes] = []

    def send(self, text: str) -> None:
        self._send_frame(0x1, text.encode())

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        mask = os.urandom(4)
        # 客户端发出的内容按协议要和一个随机数异或。用大整数一次算完，比逐字节快得多
        key = (mask * (n // 4 + 1))[:n]
        masked = (int.from_bytes(payload, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")
        try:
            self.sock.sendall(head + mask + masked)
        except OSError as e:
            raise BrowserError(f"和浏览器的连接断了（窗口被关掉了？）：{e}") from e

    def _frame(self) -> tuple[bool, int, bytes] | None:
        """缓冲区里有一个完整的帧就取出来；不够就返回None，已收到的部分留着。"""
        buf = self._buf
        if len(buf) < 2:
            return None
        n = buf[1] & 0x7F
        at = 2
        if n == 126:
            if len(buf) < 4:
                return None
            n, at = struct.unpack("!H", buf[2:4])[0], 4
        elif n == 127:
            if len(buf) < 10:
                return None
            n, at = struct.unpack("!Q", buf[2:10])[0], 10
        if len(buf) < at + n:
            return None
        self._buf = buf[at + n:]
        return bool(buf[0] & 0x80), buf[0] & 0x0F, buf[at:at + n]

    def recv(self, timeout: float) -> str | None:
        """收一条完整的消息。timeout秒内没有就返回None（收到一半的内容不会丢）。"""
        deadline = time.monotonic() + timeout
        while True:
            frame = self._frame()
            if frame is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.sock.settimeout(remaining)
                try:
                    chunk = self.sock.recv(65536)
                except TimeoutError:
                    return None
                except OSError as e:
                    raise BrowserError(f"和浏览器的连接断了（窗口被关掉了？）：{e}") from e
                if not chunk:
                    raise BrowserError("和浏览器的连接断了（窗口被关掉了？）")
                self._buf += chunk
                continue
            fin, opcode, payload = frame
            if opcode == 0x9:  # 对方问「还在吗」，要答一声
                self._send_frame(0xA, payload)
            elif opcode == 0x8:
                raise BrowserError("浏览器关闭了连接（窗口被关掉了？）")
            elif opcode in (0x0, 0x1, 0x2):
                self._parts.append(payload)
                if fin:
                    text = b"".join(self._parts).decode("utf-8", "replace")
                    self._parts = []
                    return text

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# ---------- 一个页面 ----------

class Page:
    """一个浏览器标签页。track：只留意地址里带这段文字的接口响应，别的不记。"""

    def __init__(self, ws: WebSocket, track: str = "/api/") -> None:
        self.ws = ws
        self.track = track
        self._id = 0
        self._requests: dict[str, dict[str, Any]] = {}
        self._finished: list[str] = []
        self._sent = 0  # 记下的请求按发出的先后编号
        self._newest: dict[str, int] = {}  # 接口地址（不带参数）→ 发往它的最新一个请求的编号
        self._loaded = False
        self.call("Page.enable")
        self.call("Network.enable")

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30) -> dict:
        self._id += 1
        mine = self._id
        self.ws.send(json.dumps({"id": mine, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            runner.check_stop()
            if time.monotonic() > deadline:
                raise BrowserError(f"浏览器{timeout:g}秒内没有回应（{method}）")
            raw = self.ws.recv(POLL)
            if raw is None:
                continue
            msg = json.loads(raw)
            if msg.get("id") == mine:
                if "error" in msg:
                    raise BrowserError(f"{method}：{msg['error'].get('message', '')}")
                return msg.get("result") or {}
            self._on_event(msg)

    def wait(self, seconds: float) -> None:
        """等一会儿，同时把这段时间里页面发生的事记下来。能被停止请求打断。"""
        deadline = time.monotonic() + seconds
        while True:
            runner.check_stop()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            raw = self.ws.recv(min(POLL, remaining))
            if raw is not None:
                self._on_event(json.loads(raw))

    def _on_event(self, msg: dict[str, Any]) -> None:
        method, p = msg.get("method"), msg.get("params") or {}
        rid = p.get("requestId")
        if method == "Page.loadEventFired":
            self._loaded = True
        elif method == "Network.requestWillBeSent":
            request = p.get("request") or {}
            if self.track in request.get("url", "") and request.get("method") != "OPTIONS":
                self._sent += 1
                endpoint = request["url"].split("?", 1)[0]
                self._newest[endpoint] = self._sent
                self._requests[rid] = {"url": request["url"], "status": 0,
                                       "sent": self._sent, "endpoint": endpoint}
        elif method == "Network.responseReceived" and rid in self._requests:
            response = p.get("response") or {}
            self._requests[rid]["status"] = response.get("status", 0)
            # 要求过验证时，有的网站（小红书）在响应头里带verifytype、verifyuuid
            headers = {str(k).lower(): v for k, v in (response.get("headers") or {}).items()}
            verify = headers.get("verifytype") or headers.get("verifyuuid")
            if verify:
                self._requests[rid]["verify"] = str(verify)
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            if rid in self._requests and rid not in self._finished:
                if method == "Network.loadingFailed" and p.get("canceled"):
                    self._requests[rid]["canceled"] = True  # 页面自己不要这个请求了
                self._finished.append(rid)

    def goto(self, url: str, timeout: float = 45, settle: float = 2.0) -> str:
        """打开一个地址，等页面加载完再多等一小会儿（让它自己的接口请求发完）。返回最终地址。"""
        # 先把已经到了、还没读的旧消息读完再清记录：不然上一个页面迟到的「加载完成」
        # 会被当成这次的，页面还没加载完就往下走
        while (raw := self.ws.recv(0.01)) is not None:
            self._on_event(json.loads(raw))
        self._loaded = False
        self._requests.clear()
        self._finished.clear()
        self._newest.clear()
        result = self.call("Page.navigate", {"url": url}, timeout)
        if result.get("errorText"):
            raise BrowserError(f"页面打不开：{result['errorText']}")
        deadline = time.monotonic() + timeout
        while not self._loaded:
            if time.monotonic() > deadline:
                raise BrowserError(f"页面{timeout:g}秒还没加载完")
            self.wait(POLL)
        self.wait(settle)
        return self.url()

    def evaluate(self, expression: str) -> Any:
        result = self.call(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True}
        )
        if result.get("exceptionDetails"):
            text = (result["exceptionDetails"].get("exception") or {}).get("description", "")
            raise BrowserError(f"页面里的脚本出错：{text[:200]}")
        return (result.get("result") or {}).get("value")

    def eval_json(self, expression: str) -> Any:
        """在页面里算一个表达式，结果先在页面里转成JSON文本再取回来。

        不能直接取对象：有的网站把数据包在一层代理里，直接取回来是空的。
        """
        text = self.evaluate(f"JSON.stringify(({expression}) ?? null)")
        return json.loads(text) if isinstance(text, str) else None

    def url(self) -> str:
        return str(self.evaluate("location.href") or "")

    def text(self, limit: int = 3000) -> str:
        """页面上看得见的文字的开头一段，用来认验证页、报错页。"""
        js = f"(document.body ? document.body.innerText : '').slice(0, {limit})"
        return str(self.evaluate(js) or "")

    def responses(self, part: str, settle: float = 0.5, wait: float = 0.0) -> list[dict[str, Any]]:
        """页面自己发出的、地址里带part的接口请求里，已经收完的那些。每个只给一次。

        「收完」包括没成功的：请求失败、被页面自己取消的也在里面（没收到响应头时status为0）。
        wait：最多再等这么久，等到至少有一个收完就提前往下走（滚动后接口回得慢时用）。
        每项：{"url", "status", "json"}，响应头要求过验证时多一个"verify"，
        被页面自己取消的多一个"canceled"。内容取不到或不是JSON时json为None。
        读的时候页面已经又往同一个接口（地址相同，不看参数）发了更新的请求的，多一个"superseded"：
        页面的状态以最新那个请求为准，这一个是上一轮的。"canceled"本身分不清是页面换了查询条件
        把它顶掉了，还是页面自己等超时了、收到出错的响应后不要了；要认前一种得看"superseded"。
        """
        def mine(info: dict[str, Any] | None) -> bool:
            return info is not None and part in info["url"]

        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and not any(
            mine(self._requests.get(rid)) for rid in self._finished
        ):
            self.wait(POLL)
        self.wait(settle)
        out = []
        for rid in list(self._finished):
            info = self._requests.get(rid)
            if not mine(info):
                continue
            self._finished.remove(rid)
            del self._requests[rid]
            body = None
            try:
                got = self.call("Network.getResponseBody", {"requestId": rid})
                raw = got.get("body") or ""
                if got.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", "replace")
                body = json.loads(raw)
            except (BrowserError, ValueError):
                pass
            item = {"url": info["url"], "status": info["status"], "json": body}
            for extra in ("verify", "canceled"):
                if info.get(extra):
                    item[extra] = info[extra]
            if info["sent"] < self._newest.get(info["endpoint"], 0):
                item["superseded"] = True
            out.append(item)
        return out

    def scroll(self, selector: str = "", pixels: int = 1600) -> bool:
        """往下滚一段，返回页面真的动了没有。

        selector给了就滚那个区域（它自己不能滚时找它外面第一个能滚的，都不能滚就滚整页）。
        没给时滚整页；整页本身不能滚时（有的网站整页固定、内容在里面一层滚，比如小红书新版搜索页），
        找画面里占地最大的那个能滚的区域。立刻滚到位，不用平滑动画：动画没走完就去
        等接口，容易以为没滚出新内容。

        用页面脚本滚，不用模拟滚轮：实测模拟滚轮在窗口被挡住或没在前台时会一直等不到回应。
        """
        target = f"document.querySelector({json.dumps(selector)})" if selector else "null"
        moved = self.evaluate(
            f"(() => {{ let e = {target}; const n = {int(pixels)};"
            " const canScroll = x => x && x.scrollHeight > x.clientHeight + 1;"
            " while (e && e !== document.body && !canScroll(e)) e = e.parentElement;"
            " if (!e || e === document.body || e === document.documentElement) {"
            "   e = null; const root = document.scrollingElement || document.documentElement;"
            f"   if ({'false' if selector else 'true'} && !canScroll(root)) {{ let best = 0;"
            "     for (const x of document.querySelectorAll('*')) {"
            "       const st = getComputedStyle(x).overflowY;"
            "       if ((st !== 'auto' && st !== 'scroll') || !canScroll(x)) continue;"
            "       const r = x.getBoundingClientRect();"
            "       const area = Math.max(0, Math.min(r.right, innerWidth) - Math.max(r.left, 0))"
            "         * Math.max(0, Math.min(r.bottom, innerHeight) - Math.max(r.top, 0));"
            "       if (area > best) { best = area; e = x; } } } }"
            " if (e) { const b = e.scrollTop; e.scrollBy({top: n, behavior: 'instant'});"
            "   return e.scrollTop !== b; }"
            " const b = window.scrollY; window.scrollBy({top: n, behavior: 'instant'});"
            " return window.scrollY !== b; })()"
        )
        return bool(moved)


# ---------- 启动和关闭 ----------

def _stop(proc: subprocess.Popen, ws: WebSocket | None = None) -> None:
    """关掉浏览器，连同它启动的子进程，确认它真的退出了（不然资料目录会一直被占着）。"""
    try:
        if ws is not None:
            try:
                # 先请浏览器通过调试接口优雅退出，让登录状态干净落盘
                ws.send(json.dumps({"id": 0, "method": "Browser.close"}))
            except BrowserError:
                pass
            ws.close()
        if _IS_WINDOWS:
            if proc.poll() is None and ws is not None:
                try:
                    proc.wait(timeout=STOP_PATIENCE[0])
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                runner._kill_group(proc)
                try:
                    proc.wait(timeout=STOP_PATIENCE[1])
                except subprocess.TimeoutExpired:
                    pass
            else:
                # 主进程虽已退出，仍清一次Job Object，防止渲染/辅助子进程残留占用资料目录
                runner._kill_group(proc)
            return
        for sig, patience in zip((signal.SIGTERM, signal.SIGKILL), STOP_PATIENCE, strict=True):
            if proc.poll() is not None:
                return
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=patience)
            except subprocess.TimeoutExpired:
                continue
    finally:
        runner._release_group(proc)


class Browser:
    def __init__(self, proc: subprocess.Popen, port: int, page: Page) -> None:
        self.proc = proc
        self.port = port
        self.page = page

    def close(self) -> None:
        _stop(self.proc, self.page.ws)

    def __enter__(self) -> Browser:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get_json(port: int, path: str, method: str = "GET") -> Any:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
        return json.loads(resp.read())


def launch(
    binary: str, profile_dir: Path, headless: bool = False, track: str = "/api/",
    timeout: float = 40,
) -> Browser:
    """用单独的资料目录开一个浏览器窗口，连上它的一个标签页。

    调试端口自己挑一个空闲的，不用「0=让浏览器自己挑」：实测用0时网页能看出这个浏览器
    正被程序控制（navigator.webdriver为true），指定端口就看不出。
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    if not _IS_WINDOWS:
        profile_dir.chmod(0o700)  # 里面有登录状态
    port = _free_port()
    args = [binary, f"--user-data-dir={profile_dir}", f"--remote-debugging-port={port}",
            "--no-first-run", "--no-default-browser-check"]
    if headless:
        args.append("--headless=new")
    popen_kwargs = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if _IS_WINDOWS
        else {"start_new_session": True}
    )
    proc = subprocess.Popen(  # noqa: S603
        [*args, "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **popen_kwargs,
    )
    runner._attach_group(proc)
    ws: WebSocket | None = None
    try:
        deadline = time.monotonic() + timeout
        started = time.monotonic()
        target = None
        while target is None:
            runner.check_stop()
            if proc.poll() is not None:
                raise BrowserError(
                    "浏览器刚启动就退出了。多半是这个资料目录已经被另一个浏览器窗口开着，"
                    "把那个窗口关掉再试。"
                )
            if time.monotonic() > deadline:
                raise BrowserError(f"浏览器{timeout:g}秒还没启动好")
            try:
                pages = [t for t in _get_json(port, "/json/list") if t.get("type") == "page"]
                if pages:
                    target = pages[0]
                elif time.monotonic() - started > 3:
                    # 有的浏览器第一次用新资料目录时只开一个引导页，没有普通标签页：自己开一个
                    target = _get_json(port, "/json/new?about:blank", "PUT")
            except (OSError, ValueError):
                target = None
            if target is None:
                time.sleep(POLL)
        ws = WebSocket(target["webSocketDebuggerUrl"])
        page = Page(ws, track)
        page.call("Page.bringToFront")
        return Browser(proc, port, page)
    except BaseException:
        _stop(proc, ws)
        raise
