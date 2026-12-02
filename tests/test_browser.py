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
from social_listening_pipeline.errors import ToolMissing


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
        {"url": "http://x/api/a", "status": 200, "json": {"n": 1}, "seq": 1}]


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
            body = b'{"ok": 1}' if self.path.startswith("/api/") else INNER_PAGE.encode()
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
        # 页面卡住时只看平台的提示：笔记卡片里用户写的字不算
        from social_listening_pipeline.platforms.xiaohongshu.collector import _PROMPT_TEXT
        page.evaluate("document.querySelector('.wrapper').insertAdjacentHTML('afterbegin',"
                      " '<div class=\"feeds-container\"><section class=\"note-item\">"
                      "官网安全验证步骤</section><p>访问频繁，请稍后再试</p></div>"
                      "<div class=\"note-scroller\"><p>笔记不存在</p></div>"
                      "<div style=\"display:none\">请通过验证</div>"
                      "<div style=\"visibility:hidden\">操作频繁</div>"
                      "<div style=\"opacity:0\">请求太频繁</div>"
                      "<p class=\"desc\">今日搜索次数已达上限</p>"
                      "<p>账号<strong>异常</strong>，请稍后</p>"
                      "<script type=\"application/json\">{\"msg\": \"今日上限\"}</script>')")
        assert "安全验证" in page.text()
        prompt = page.eval_json(_PROMPT_TEXT)
        assert "安全验证" not in prompt  # 笔记卡片里用户写的
        assert "请通过验证" not in prompt and "今日上限" not in prompt  # 隐藏的、脚本里的
        assert "操作频繁" not in prompt and "请求太频繁" not in prompt  # 看不见、全透明的
        assert "已达上限" in prompt  # 平台提示用了desc这个类名也照读
        assert "账号异常" in prompt  # 被标签拆开的字连起来读
        assert "访问频繁" in prompt and "笔记不存在" in prompt and "筛选" in prompt  # 真的提示


def test_replies_carry_their_request_order_so_old_and_new_can_be_told_apart(
    monkeypatch,
):
    peer = Peer([reply(1), reply(2)])
    page = browser.Page(browser.WebSocket(peer.url))

    def ev(method, **params):
        page._on_event({"method": method, "params": params})

    ev("Network.requestWillBeSent", requestId="r1",
       request={"url": "http://x/api/old", "method": "GET"})
    monkeypatch.setattr(page.ws, "recv", lambda timeout: None)
    before = page.request_mark()
    ev("Network.requestWillBeSent", requestId="r2",
       request={"url": "http://x/api/new", "method": "GET"})
    for rid in ("r2", "r1"):  # 新的先回来，旧的这时才回来
        ev("Network.responseReceived", requestId=rid, response={"status": 200})
        ev("Network.loadingFinished", requestId=rid)
    bodies = {"r1": '{"n": 1}', "r2": '{"n": 2}'}
    monkeypatch.setattr(page, "call", lambda method, params=None, timeout=30: {
        "body": bodies[params["requestId"]]})
    got = page.responses("/api/", settle=0, after=before)
    # 两个都给出，按seq分得出新旧：标记之前发出、之后才回来的那个seq不大于标记
    assert sorted((r["seq"] > before, r["json"]["n"]) for r in got) == [(False, 1), (True, 2)]
    assert page.responses("/api/", settle=0) == []


def test_request_mark_counts_requests_still_waiting_in_the_socket():
    peer = Peer([reply(1), reply(2),
                 event("Network.requestWillBeSent", requestId="r1",
                       request={"url": "http://x/api/old", "method": "GET"})])
    page = browser.Page(browser.WebSocket(peer.url))
    time.sleep(0.2)  # 让这条事件先到，但还没被读
    assert page.request_mark() == 1  # 读掉已到的事件再给编号，旧请求算在标记之前

