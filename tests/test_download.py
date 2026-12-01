"""文件下载：换节点、没下完整、不留半截文件。"""

import http.server
import threading

import pytest

from social_listening_pipeline import download
from social_listening_pipeline.throttle import Throttle


@pytest.fixture
def cdn():
    files = {"/ok": (200, b"video", None), "/short": (200, b"vid", 5000),
             "/empty": (200, b"", None)}
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Referer")))
            status, body, declared = files.get(self.path, (403, b"", None))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body) if declared is None else declared))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    server.server_close()


def quiet():
    return Throttle(0, 0, sleep=lambda s: None)


def test_next_node_is_tried_and_referer_is_sent(cdn, tmp_path):
    base, seen = cdn
    dest = tmp_path / "v.mp4"
    assert download.fetch_file([base + "/no", base + "/ok"], dest, quiet(), "https://r/") == dest
    assert dest.read_bytes() == b"video" and seen == [("/no", "https://r/"), ("/ok", "https://r/")]


@pytest.mark.parametrize("path", ["/short", "/empty", "/no"])
def test_incomplete_or_empty_or_refused_download_fails_and_leaves_nothing(cdn, tmp_path, path):
    base, _ = cdn
    with pytest.raises(download.DownloadError, match="下载失败"):
        download.fetch_file([base + path], tmp_path / "v.mp4", quiet(), "https://r/")
    assert list(tmp_path.iterdir()) == []
