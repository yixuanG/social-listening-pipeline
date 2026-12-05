"""浏览器驱动。长连接部分用假的对端测；真浏览器的测试只访问本机起的页面。"""

import base64
import hashlib
import http.server
import json
import os
import socket
import struct
import threading
import time

import pytest

from social_listening_pipeline import browser
from social_listening_pipeline.errors import LoginRequired, RiskControl, ToolMissing


def frame(payload: bytes, opcode=0x1, fin=True) -> bytes:
    head = bytes([(0x80 if fin else 0) | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


class Peer:
    """假的对端：握手后把script里的字节按顺序发出去，并记下收到的原始字节。"""

    def __init__(self, script: list[bytes]):
        self.received = b""
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.url = f"ws://127.0.0.1:{self.srv.getsockname()[1]}/devtools/page/1"
        self.go = threading.Event()
        threading.Thread(target=self._run, args=(script,), daemon=True).start()

    def _run(self, script):
        conn, _ = self.srv.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += conn.recv(4096)
        lines = head.split(b"\r\n")
        key = [x.split(b": ")[1] for x in lines if x.startswith(b"Sec-WebSocket-Key")][0]
        accept = base64.b64encode(hashlib.sha1(  # noqa: S324
            key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                     b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        for chunk in script:
            if chunk == b"WAIT":
                self.go.wait(5)
                continue
            conn.sendall(chunk)
        conn.settimeout(0.5)
        try:
            while data := conn.recv(65536):
                self.received += data
        except OSError:
            pass


def unmask(raw: bytes) -> tuple[int, bytes]:
    n, at = raw[1] & 0x7F, 2
    if n == 126:
        n, at = struct.unpack("!H", raw[2:4])[0], 4
    elif n == 127:
        n, at = struct.unpack("!Q", raw[2:10])[0], 10
    mask, body = raw[at:at + 4], raw[at + 4:at + 4 + n]
    return raw[0] & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(body))


def test_messages_of_every_size_and_split_ones_arrive_whole():
    big = ("中" * 30000).encode()
    whole = frame("短的".encode()) + frame(b"x" * 300) + frame(big)
    split = frame(b"he", fin=False) + frame(b"llo", opcode=0x0)
    peer = Peer([whole[:5], whole[5:70000], whole[70000:], split])
    ws = browser.WebSocket(peer.url)
    assert ws.recv(2) == "短的"
    assert ws.recv(2) == "x" * 300
    assert ws.recv(2) == "中" * 30000
    assert ws.recv(2) == "hello"


def test_half_a_message_survives_a_timeout():
    msg = frame(b"abcdef")
    peer = Peer([msg[:4], b"WAIT", msg[4:]])
    ws = browser.WebSocket(peer.url)
    assert ws.recv(0.2) is None  # 只到了一半：不丢，也不当成一条
    peer.go.set()
    assert ws.recv(2) == "abcdef"


def test_ping_is_answered_and_close_is_reported():
    peer = Peer([frame(b"hi", opcode=0x9), frame(b"after"), frame(b"", opcode=0x8)])
    ws = browser.WebSocket(peer.url)
    assert ws.recv(2) == "after"
    with pytest.raises(browser.BrowserError, match="关"):
        ws.recv(2)
    ws.send("问" * 200)
    ws.close()
    import time
    time.sleep(0.8)
    pong_len = 2 + 4 + 2
    assert unmask(peer.received[:pong_len]) == (0xA, b"hi")
    assert unmask(peer.received[pong_len:]) == (0x1, ("问" * 200).encode())


def test_missing_browser_says_what_to_do(tmp_path, monkeypatch):
    with pytest.raises(ToolMissing, match="不存在"):
        browser.find_browser(str(tmp_path / "nope"))
    monkeypatch.setattr(browser, "CANDIDATES", ())
    monkeypatch.setattr(browser.shutil, "which", lambda name: None)
    with pytest.raises(ToolMissing, match="安装Chrome"):
        browser.find_browser()
    real = tmp_path / "chrome"
    real.write_text("")
    assert browser.find_browser(str(real)) == str(real)


# ---------- 真浏览器（只访问本机页面）。没有浏览器或在自动检查环境里时跳过 ----------

PAGE = """<html><body style="height:5000px">
<div id=box style="height:200px;overflow:auto"><div id=inner style="height:3000px">x</div></div>
<script>window.__S__ = new Proxy({a: {b: [1, "中"]}}, {});
fetch('/api/first?x=1'); fetch('/other');
document.getElementById('box').addEventListener('scroll', () => {
  if (!window.done) { window.done = 1; fetch('/api/more'); } });
</script>hello</body></html>"""


@pytest.fixture
def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/api/"):
                body = json.dumps({"path": self.path, "big": "y" * 200000}).encode()
                self.send_response(461 if "more" in self.path else 200)
            else:
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _binary():
    if os.environ.get("CI"):
        return None
    try:
        return browser.find_browser()
    except ToolMissing:
        return None


@pytest.mark.skipif(_binary() is None, reason="没有可用的浏览器，或在自动检查环境里")
def test_real_browser_reads_state_and_the_pages_own_api_replies(site, tmp_path):
    with browser.launch(_binary(), tmp_path / "profile", headless=True) as b:
        page = b.page
        assert page.goto(site + "/page", settle=0.5) == site + "/page"
        assert page.eval_json("window.__S__") == {"a": {"b": [1, "中"]}}  # 代理包着的也取得到
        assert "hello" in page.text()
        first = page.responses("/api/first")
        assert [(r["status"], len(r["json"]["big"])) for r in first] == [(200, 200000)]
        assert page.responses("/api/first") == []  # 每个响应只给一次
        t = time.monotonic()
        page.wait(0.2)  # 让/api/first以外的请求也有机会收完
        assert page.responses("/api/none", settle=0, wait=0.6) == []
        assert time.monotonic() - t >= 0.75  # 别的接口收完了不算，要等满
        page.scroll("#inner", 500)  # 它自己不能滚，要滚到外面那层
        more = page.responses("/api/more", settle=1.5)
        assert [r["status"] for r in more] == [461]
        assert page.evaluate("navigator.webdriver") is False  # 网页看不出是程序在操作
    if os.name != "nt":
        assert (tmp_path / "profile").stat().st_mode & 0o777 == 0o700


def reply(n: int, result=None) -> bytes:
    return frame(json.dumps({"id": n, "result": result or {}}).encode())


def event(method: str, **params) -> bytes:
    return frame(json.dumps({"method": method, "params": params}).encode())


def test_events_arriving_while_waiting_for_a_reply_are_kept():
    peer = Peer([
        reply(1), reply(2),  # 打开页面对象时的两次设置
        event("Network.requestWillBeSent", requestId="r1",
              request={"url": "http://x/api/a", "method": "GET"}),
        event("Network.responseReceived", requestId="r1", response={"status": 200}),
        event("Network.loadingFinished", requestId="r1"),
        reply(3, {"result": {"value": "ok"}}),
        b"WAIT",
        reply(4, {"body": '{"n": 1}'}),
    ])
    page = browser.Page(browser.WebSocket(peer.url))
    assert page.evaluate("1") == "ok"  # 这次等回应的时候，上面三条事件先到
    threading.Timer(0.3, peer.go.set).start()
    assert page.responses("/api/a", settle=0.05) == [
        {"url": "http://x/api/a", "status": 200, "json": {"n": 1}}]


def test_closed_window_is_reported_plainly_not_as_a_raw_socket_error():
    peer = Peer([reply(1), reply(2)])
    page = browser.Page(browser.WebSocket(peer.url))
    page.ws.sock.close()  # 相当于窗口被关掉、连接没了
    with pytest.raises(browser.BrowserError, match="连接断了"):
        page.evaluate("1")


@pytest.mark.skipif(_binary() is None, reason="没有可用的浏览器，或在自动检查环境里")
def test_real_browser_second_page_does_not_inherit_the_first_ones_replies(site, tmp_path):
    with browser.launch(_binary(), tmp_path / "profile", headless=True) as b:
        page = b.page
        page.goto(site + "/page", settle=0.5)
        page.goto(site + "/page?second", settle=0.5)
        got = page.responses("/api/first")
        assert len(got) == 1  # 只有第二个页面自己发的那一次，第一个页面的没混进来
        # 页面内嵌数据外面包的那一层（两种写法）都剥得掉
        page.evaluate("window.__INITIAL_STATE__ = {user: {userInfo: {value: {guest: true}},"
                      " notes: {_value: [[1]]}}}")
        from social_listening_pipeline.platforms.xiaohongshu.collector import _STATE
        assert page.eval_json(_STATE.format(expr="un(s.user.userInfo)")) == {"guest": True}
        assert page.eval_json(_STATE.format(expr="un(s.user.notes)")) == [[1]]


def test_failed_launch_leaves_no_browser_process_behind(tmp_path, monkeypatch):
    import subprocess
    import sys

    started = []
    real_popen = subprocess.Popen

    def popen(args, **kw):
        # 一个不理会「请退出」的假浏览器：只有强制结束才停
        code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        proc = real_popen([sys.executable, "-c", code], **kw)
        started.append(proc)
        return proc

    monkeypatch.setattr(browser.subprocess, "Popen", popen)
    monkeypatch.setattr(browser, "STOP_PATIENCE", (0.5, 3))
    with pytest.raises(browser.BrowserError, match="还没启动好"):
        browser.launch("假浏览器", tmp_path / "p", timeout=1.5)
    assert started and started[0].poll() is not None  # 已经确实退出，不会占着资料目录


def test_verification_marks_in_reply_headers_are_kept():
    peer = Peer([
        reply(1), reply(2),
        event("Network.requestWillBeSent", requestId="r1",
              request={"url": "http://x/api/a", "method": "POST"}),
        event("Network.responseReceived", requestId="r1",
              response={"status": 461, "headers": {"Verifytype": "102", "Verifyuuid": "u"}}),
        event("Network.loadingFinished", requestId="r1"),
        reply(3, {"result": {"value": "ok"}}),
        reply(4, {"body": "{}"}),
    ])
    page = browser.Page(browser.WebSocket(peer.url))
    assert page.evaluate("1") == "ok"
    peer.go.set()
    got = page.responses("/api/a", settle=0.05)
    assert got[0]["verify"] == "102" and got[0]["status"] == 461


# 整页固定不能滚、内容在里面一层滚（小红书新版搜索页就是这样）；筛选面板要先呼出来
INNER_PAGE = """<!doctype html><html><body style="margin:0;height:100vh;overflow:hidden">
<div class="filter">筛选</div>
<div class="filter-panel" style="display:none"><div class="filters"><span>笔记类型</span>
<div class="tags"><span>不限</span></div>
<div class="tags" id="vt"><span>视频</span></div></div></div>
<div class="wrapper" style="height:90vh;overflow-y:auto"><div style="height:5000px">x</div></div>
<script>
document.querySelector('.filter').addEventListener('mouseover', () => {
  document.querySelector('.filter-panel').style.display = 'block'; });
document.getElementById('vt').addEventListener('click', () => fetch('/api/search/notes?video'));
document.querySelector('.wrapper').addEventListener('scroll', () => {
  if (!window.done) { window.done = 1; setTimeout(() => fetch('/api/search/notes?p2'), 800); } });
</script></body></html>"""


@pytest.fixture
def inner_site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if "slow" in self.path:
                time.sleep(1)  # 慢到来得及被页面取消
            body = b'{"ok": 1}' if self.path.startswith("/api/") else INNER_PAGE.encode()
            if "broken" in self.path:  # 报错的响应头先到，内容拖着不给完
                self.send_response(500)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(1)
                return
            self.send_response(200)
            if not self.path.startswith("/api/"):
                self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.skipif(_binary() is None, reason="没有可用的浏览器，或在自动检查环境里")
def test_real_browser_scrolls_the_inner_area_and_waits_for_the_slow_reply(inner_site, tmp_path):
    from social_listening_pipeline.platforms.xiaohongshu.collector import _OPEN_FILTER, _PICK_VIDEO

    with browser.launch(_binary(), tmp_path / "profile", headless=True) as b:
        page = b.page
        page.goto(inner_site + "/search", settle=0.3)
        assert page.scroll("#nope") is False  # 给了区域却找不到：只试整页，不去别处乱滚
        assert page.evaluate("document.querySelector('.wrapper').scrollTop") == 0
        assert page.scroll() is True  # 整页滚不动，找到里面那层滚了
        assert page.responses("/search/notes", settle=0) == []  # 接口0.8秒后才发
        got = page.responses("/search/notes", settle=0, wait=3)
        assert [r["url"].rsplit("?", 1)[1] for r in got] == ["p2"]
        assert page.eval_json(_OPEN_FILTER) == "opened"
        page.wait(0.3)
        assert page.eval_json(_PICK_VIDEO) == "clicked"
        got = page.responses("/search/notes", settle=0, wait=3)
        assert [r["url"].rsplit("?", 1)[1] for r in got] == ["video"]
        # 页面换筛选条件时自己取消掉的旧请求：记成「被取消」，和别的失败分得开
        page.evaluate("(() => { const c = new AbortController();"
                      " fetch('/api/search/notes?slow', {signal: c.signal}).catch(() => {});"
                      " setTimeout(() => c.abort(), 150); })()")
        got = page.responses("/search/notes", settle=0, wait=3)
        assert [(r["url"].rsplit("?", 1)[1], r["status"], r.get("canceled"), r["json"])
                for r in got] == [("slow", 0, True, None)]
        assert "superseded" not in got[0]  # 光是取消，后面没有新请求顶上来

        def seen(script, n=1):
            page.evaluate(script)
            got = []
            for _ in range(5):
                got += page.responses("/search/notes", settle=0.2, wait=3)
                if len(got) >= n:
                    break
            return {r["url"].rsplit("?", 1)[1]: (r["status"], r.get("canceled"),
                                                 r.get("superseded")) for r in got}

        # 页面自己等超时、收到报错后中止下载：浏览器报的同样是「取消」，但后面没有新请求
        assert seen("fetch('/api/search/notes?slow', {signal: AbortSignal.timeout(150)})"
                    ".catch(() => {})") == {"slow": (0, True, None)}
        assert seen("(() => { const c = new AbortController();"
                    " fetch('/api/search/notes?broken', {signal: c.signal})"
                    ".then(r => r.text()).catch(() => {});"
                    " setTimeout(() => c.abort(), 300); })()") == {"broken": (500, True, None)}
        # 换查询条件：取消旧的、发新的。旧的才带「被新请求顶掉」的记号，新的没有
        assert seen("(() => { const c = new AbortController();"
                    " fetch('/api/search/notes?slow', {signal: c.signal}).catch(() => {});"
                    " setTimeout(() => { c.abort(); fetch('/api/search/notes?new'); }, 150); })()",
                    n=2) == {"slow": (0, True, True), "new": (200, None, None)}
        # 别的接口发了新请求不算顶掉它
        assert seen("(() => { const c = new AbortController();"
                    " fetch('/api/search/notes?slow', {signal: c.signal}).catch(() => {});"
                    " setTimeout(() => { c.abort(); fetch('/api/other'); }, 150); })()"
                    ) == {"slow": (0, True, None)}


# 页面卡住时读平台的提示。每行：页面上的一段内容 → 该判成什么（None=不是被拦）、
# 平台写了的词、平台没写的词（用户写的、没显示出来的都算没写）。只在本机造的页面上试，不连小红书。
CARD = '<section class="note-item">官网安全验证步骤，滑块怎么过</section>'
PROMPTS = [
    # 同一行里被标签拆开的字连起来读；不同块里的字不能拼到一起；词之间的空格留着
    ("<p><strong>访问</strong>频繁</p>", RiskControl, "访问频繁", ""),
    ("<p>账号<strong>异常</strong>，请稍后</p>", RiskControl, "账号异常", ""),
    ("<div><span>访问</span></div><div><span>频繁</span></div>", None, "", "访问频繁"),
    ("<p>访问<br>频繁</p>", None, "", "访问频繁"),
    ("<span>Security</span> <span>Verification</span>", RiskControl, "Security Verification", ""),
    ("<span>Security</span>\n  <b>Verification</b>", RiskControl, "Security Verification", ""),
    ("<p>Security&nbsp;Verification</p>", RiskControl, "Security Verification", ""),
    # 用户写的内容不算；但放着它的容器里、它外面的平台提示要算
    (f'<div class="feeds-container">{CARD}</div>', None, "", "安全验证"),
    (f'<div class="feeds-container">{CARD}<p>访问频繁，请稍后再试</p>{CARD}</div>',
     RiskControl, "访问频繁", "安全验证"),
    (f'<div class="feeds-container"><strong>访问</strong>频繁{CARD}</div>',
     RiskControl, "访问频繁", "安全验证"),
    (f'<div class="feeds-container">{CARD}<span>Security</span> <span>Verification</span></div>',
     RiskControl, "Security Verification", "安全验证"),
    ('<p>访问<span style="display:contents">频繁</span>'
     '<span class="note-text">教你过安全验证</span></p>', RiskControl, "访问频繁", "安全验证"),
    (f'<div class="feeds-container"><div>访问</div>{CARD}<div>频繁</div></div>',
     None, "", "访问频繁"),
    (f'<div class="feeds-container"><span>访问</span>{CARD}<span>频繁</span></div>',
     None, "", "访问频繁"),  # 中间隔着一张卡片：不是一句话
    # 平台和用户写了同一个词：平台那一次要算
    (f'<div class="feeds-container">{CARD}<p>请完成安全验证</p></div>',
     RiskControl, "安全验证", "滑块"),
    ('<div class="comment-item">滑块好难<span class="note-text">滑块</span></div>',
     None, "", "滑块"),  # 用户内容里套着用户内容：只减一遍
    ('<div class="comment-item">好难<span class="note-text">滑块</span></div><p>请拖动滑块</p>',
     RiskControl, "滑块", ""),  # 里外各减一遍的话，平台写的这一次就被抵掉了
    ('<div class="note-scroller"><div id="detail-desc">教你过安全验证</div>'
     '<div class="comment-item">滑块好难</div><span class="note-text">访问频繁怎么办</span>'
     '<p>笔记不存在</p></div>', None, "笔记不存在", "安全验证"),
    # 平台提示用了desc这个类名也照读；「已达上限」的各种说法都算被限
    ('<p class="desc">今日搜索次数已达上限</p>', RiskControl, "已达上限", ""),
    ('<p class="desc">搜索次数已达今日上限</p>', RiskControl, "今日上限", ""),
    ("<p>登录后查看搜索结果</p>", LoginRequired, "登录后查看搜索结果", ""),
    # 没显示出来的、脚本里的不算
    ('<div style="display:none">请通过验证</div>', None, "", "请通过验证"),
    ('<div style="visibility:hidden">操作频繁</div>', None, "", "操作频繁"),
    ('<div style="opacity:0">请求太频繁</div>', None, "", "请求太频繁"),
    ('<div style="opacity:0"><p style="opacity:0">访问频繁</p></div>', None, "", "访问频繁"),
    ('<div><p>没有更多了<span style="opacity:0">访问频繁</span></p></div>',
     None, "没有更多了", "访问频繁"),
    (f'<div style="content-visibility:hidden">访问频繁{CARD}</div>', None, "", "访问频繁"),
    (f'<div style="display:none">访问频繁{CARD}</div><p>安全验证</p>',
     RiskControl, "安全验证", "访问频繁"),  # 没显示的卡片不拿来抵平台写的那一次
    (f'<div style="content-visibility:hidden">{CARD}</div><p>滑块</p>', RiskControl, "滑块", ""),
    (f'<div class="feeds-container">{CARD}<div style="display:none">请通过验证</div>'
     '<div style="visibility:hidden">操作频繁</div>滑<i style="display:none">x</i>块</div>',
     RiskControl, "滑块", "请通过验证"),
    (f'<div class="feeds-container" style="visibility:hidden">访问频繁{CARD}'
     '<p style="visibility:visible">笔记不存在</p></div>', None, "笔记不存在", "访问频繁"),
    ('<script type="application/json">{"msg": "今日上限"}</script><style>.x{content:"滑块"}'
     "</style>", None, "", "今日上限"),
    (f'<div class="feeds-container">{CARD}<script type="application/json">{{"msg": "今日上限"}}'
     "</script></div>", None, "", "今日上限"),
    # 用户内容的外层没有自己的盒子（display:contents），字照样显示着：照样算用户写的，只减一遍
    ('<span class="note-text" style="display:contents"><span class="note-text">安全验证</span>'
     "</span>", None, "", "安全验证"),
    ('<div class="comment-item" style="display:contents">滑块好难</div><p>请拖动滑块</p>',
     RiskControl, "滑块", ""),
    ('<div style="display:none"><span class="note-text" style="display:contents">滑块</span></div>'
     "<p>请拖动滑块</p>", RiskControl, "滑块", ""),  # 没显示的不拿来抵，外层没盒子也一样
    # 一行字中间夹着透明的字：眼睛看到的是连着的，按连着的读；透明的那几个字不算
    ('<p>安全<span style="opacity:0">×</span>验证</p>', RiskControl, "安全验证", "×"),
    ('<p>安全<span style="opacity:0;transition:all 1s">×<b>y</b></span>验证</p>',
     RiskControl, "安全验证", "×"),
    ('<p>请通过<i style="opacity:0">滑块</i>验证，滑块在下方</p>', RiskControl, "请通过验证", ""),
    ('<p>访问<span style="opacity:0">频繁</span></p>', None, "访问", "访问频繁"),
    ('<span class="note-text">教你过安全<span style="opacity:0">×</span>验证</span>',
     None, "", "安全验证"),  # 用户内容里夹着透明的字：连起来之后仍是用户写的
    # 整块透明的：把上下隔成两行，不是一句话
    ('<div>访问<div style="opacity:0">×</div>频繁</div>', None, "", "访问频繁"),
    # display:contents的元素没有盒子，opacity对它不起作用：字是显示着的
    ('<p><span style="display:contents;opacity:0">访问频繁</span></p>',
     RiskControl, "访问频繁", ""),
]


@pytest.mark.skipif(_binary() is None, reason="没有可用的浏览器，或在自动检查环境里")
def test_real_browser_reads_the_platforms_prompts_and_not_what_users_wrote(inner_site, tmp_path):
    from social_listening_pipeline.platforms.xiaohongshu.collector import (
        _PROMPT_TEXT,
        PageText,
        XiaohongshuCollector,
    )
    from social_listening_pipeline.throttle import Throttle

    with browser.launch(_binary(), tmp_path / "profile", headless=True) as b:
        page = b.page
        page.goto(inner_site + "/search", settle=0.3)
        c = XiaohongshuCollector(page, Throttle(0, 0, sleep=lambda s: None))
        assert PageText(page.eval_json(_PROMPT_TEXT)).has("筛选")  # 页面上本来的字也读得到
        page.evaluate("document.querySelector('.wrapper').insertAdjacentHTML("
                      "'afterbegin', '<div id=stage></div>')")
        wrong = []
        for html, kind, has, has_not in PROMPTS:
            page.evaluate(f"document.getElementById('stage').innerHTML = {json.dumps(html)}")
            before = page.evaluate("document.documentElement.outerHTML")
            text = PageText(page.eval_json(_PROMPT_TEXT))
            try:
                c._check_blocked_text()
                got = None
            except (RiskControl, LoginRequired) as e:
                got = type(e)
            if got is not kind or (has and not text.has(has)) or (has_not and text.has(has_not)):
                wrong.append((html, got, text.page, text.skip))
            if (page.evaluate("document.documentElement.outerHTML") != before
                    or page.evaluate("document.adoptedStyleSheets.length") != 0):
                wrong.append((html, "读提示时改动了页面"))
        assert wrong == []


def scripted_page(monkeypatch, script):
    """一个不连浏览器的页面：等的时候时间照常走，script里写好第几秒到哪条事件。"""
    peer = Peer([reply(1), reply(2)])
    page = browser.Page(browser.WebSocket(peer.url))
    start = time.monotonic()
    todo = sorted(script, key=lambda x: x[0])

    def recv(timeout):
        if todo and time.monotonic() - start >= todo[0][0]:
            return json.dumps(todo.pop(0)[1])
        time.sleep(min(timeout, 0.02))
        return None

    monkeypatch.setattr(page.ws, "recv", recv)
    monkeypatch.setattr(page, "call", lambda method, params=None, timeout=30: {"body": "{}"})
    return page


def sent(rid):
    return {"method": "Network.requestWillBeSent", "params": {
        "requestId": rid, "request": {"url": f"http://x/api/{rid}", "method": "GET"}}}


def done(rid, **failed):
    method = "Network.loadingFailed" if failed else "Network.loadingFinished"
    return {"method": method, "params": {"requestId": rid, **failed}}


def test_waiting_for_replies_ends_as_soon_as_one_arrives_or_at_the_deadline(monkeypatch):
    page = scripted_page(monkeypatch, [(0.4, done("a"))])
    page._on_event(sent("a"))
    t = time.monotonic()
    got = page.responses("/api/", settle=0, wait=3)
    assert len(got) == 1 and 0.35 <= time.monotonic() - t < 2  # 一回来就走，不等满
    page = scripted_page(monkeypatch, [(0.1, done("a"))])
    page._on_event(sent("a"))
    t = time.monotonic()
    assert page.responses("/api/none", settle=0, wait=0.6) == []  # 别的接口收完了不算
    assert time.monotonic() - t >= 0.6


def test_request_the_page_canceled_is_told_apart_from_one_that_failed(monkeypatch):
    page = scripted_page(monkeypatch, [])
    for rid in ("gone", "down"):
        page._on_event(sent(rid))
    page._on_event(done("gone", errorText="net::ERR_ABORTED", canceled=True))
    page._on_event(done("down", errorText="net::ERR_CONNECTION_RESET", canceled=False))
    got = {r["url"][-4:]: r for r in page.responses("/api/", settle=0)}
    assert got["gone"]["status"] == 0 and got["gone"]["canceled"] is True
    assert got["down"]["status"] == 0 and "canceled" not in got["down"]


def test_reply_overtaken_by_a_newer_request_to_the_same_api_is_marked(monkeypatch):
    def ask(rid, url):
        return {"method": "Network.requestWillBeSent", "params": {
            "requestId": rid, "request": {"url": url, "method": "POST"}}}

    page = scripted_page(monkeypatch, [])
    page._on_event(ask("old", "http://x/api/search/notes?a=1"))
    page._on_event(ask("else", "http://x/api/user/me"))
    page._on_event(done("old", errorText="net::ERR_ABORTED", canceled=True))
    page._on_event(ask("new", "http://x/api/search/notes?a=2"))  # 取消在前、新请求在后也认得出
    page._on_event(done("new"))
    page._on_event(done("else"))
    got = {r["url"].rsplit("/", 1)[1]: r.get("superseded") for r in page.responses("/api/", 0)}
    assert got == {"notes?a=1": True, "notes?a=2": None, "me": None}
    page._on_event(ask("last", "http://x/api/search/notes?a=3"))
    page._on_event(done("last"))
    assert "superseded" not in page.responses("/api/", settle=0)[0]  # 前面的读走了也不影响
