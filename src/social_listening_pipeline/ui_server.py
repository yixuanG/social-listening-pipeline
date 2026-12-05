"""浏览器里用的检索界面：本机HTTP服务，只绑127.0.0.1，只用标准库。

页面和WorkBuddy面板是同一份HTML（ui/index.html，由web/目录构建）。页面里的检索、读视频
都调用MCP服务的同一组只读工具：这里用 POST /api/tools/<工具名> 转给 mcp_server.Server。
"""

from __future__ import annotations

import json
import secrets
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

from . import mcp_server

# 每次启动生成一个令牌写进页面，页面调用接口时放在这个头里。
# 别的网站拿不到令牌；带自定义头的跨站请求还要先预检，这里不回预检。
TOKEN_HEADER = "X-Cpipe-Token"
MAX_BODY = 64 * 1024


def page_html() -> str | None:
    local_ui = Path(__file__).resolve().parent / "ui" / "index.html"
    if local_ui.is_file():
        try:
            return local_ui.read_text(encoding="utf-8")
        except OSError:
            return None
    try:
        return resources.files(__package__).joinpath("ui/index.html").read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None


MISSING_PAGE = (
    '<!doctype html><meta charset="utf-8"><title>界面还没构建</title>'
    "<p>没有找到界面文件 ui/index.html。"
    "在仓库的 web/ 目录运行 <code>npm ci && npm run build</code> 后再启动。</p>"
)


def browser_page(token: str) -> str:
    """告诉页面它在浏览器里跑，并带上令牌。"""
    html = page_html() or MISSING_PAGE
    marker = (f'<meta name="cpipe-mode" content="browser">'
              f'<meta name="cpipe-token" content="{token}">')
    return html.replace("<head>", "<head>" + marker, 1)


def make_handler(server: mcp_server.Server, port_holder: dict, token: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cpipe-ui"

        def log_message(self, fmt: str, *args) -> None:  # 默认会打到标准错误，太吵
            pass

        def _origins(self) -> set[str]:
            port = port_holder["port"]
            return {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _host_ok(self) -> bool:
            # 防DNS重绑定：只认本机地址加本服务端口
            return self.headers.get("Host", "") in self._origins()

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            return origin is None or origin in {f"http://{h}" for h in self._origins()}

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            # 不许别的网页把它嵌进框里（WorkBuddy面板不走这个服务，不受影响）
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, value) -> None:
            self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def do_GET(self) -> None:
            if not self._host_ok():
                self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
                return
            if urlsplit(self.path).path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, browser_page(token).encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def do_POST(self) -> None:
            given = self.headers.get(TOKEN_HEADER) or ""
            if not (self._host_ok() and self._origin_ok()
                    and secrets.compare_digest(given, token)):
                self._json(HTTPStatus.FORBIDDEN, {"error": "只接受本机界面发来的请求"})
                return
            prefix = "/api/tools/"
            if not self.path.startswith(prefix):
                self._json(HTTPStatus.NOT_FOUND, {"error": "没有这个接口"})
                return
            name = self.path[len(prefix):]
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "请求太大或长度不对"})
                return
            try:
                args = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "请求不是合法的JSON"})
                return
            if not isinstance(args, dict):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "参数要是对象"})
                return
            try:
                result = server.call_tool(name, args)
            except LookupError:
                self._json(HTTPStatus.NOT_FOUND, {"error": f"没有这个工具：{name}"})
                return
            # 和MCP工具结果同一形状，页面两种模式用同一段代码解析
            self._json(HTTPStatus.OK, result)

    return Handler


def make_server(
    config_path: Path | None,
    port: int = 0,
    db_path: Path | None = None,
) -> ThreadingHTTPServer:
    holder: dict = {"port": port}
    token = secrets.token_urlsafe(24)
    httpd = ThreadingHTTPServer(
        ("127.0.0.1", port),
        make_handler(mcp_server.Server(config_path, db_path=db_path), holder, token),
    )
    httpd.token = token  # type: ignore[attr-defined]  # 测试要用
    holder["port"] = httpd.server_address[1]
    return httpd


def serve(
    config_path: Path | None,
    port: int = 8765,
    open_browser: bool = True,
    db_path: Path | None = None,
) -> int:
    try:
        httpd = make_server(config_path, port, db_path=db_path)
    except OSError as e:
        print(f"端口{port}用不了（{e.strerror}）。换一个：cpipe ui --port 8766", file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"检索界面：{url}  （只在本机能打开；按Ctrl-C停止）")
    if page_html() is None:
        print("提醒：界面文件还没构建，见README。", file=sys.stderr)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
