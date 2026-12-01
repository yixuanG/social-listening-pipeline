"""浏览器驱动。长连接部分用假的对端测；真浏览器的测试只访问本机起的页面。"""

import base64
import hashlib
import http.server
import json
import os
import socket
import struct
import threading

import pytest

from content_pipeline import browser
from content_pipeline.errors import ToolMissing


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
        page.scroll("#inner", 500)  # 它自己不能滚，要滚到外面那层
        more = page.responses("/api/more", settle=1.5)
        assert [r["status"] for r in more] == [461]
        assert page.evaluate("navigator.webdriver") is False  # 网页看不出是程序在操作
    assert (tmp_path / "profile").stat().st_mode & 0o777 == 0o700
