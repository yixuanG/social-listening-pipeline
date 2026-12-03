import http.client
import json
import threading

import pytest

from social_listening_pipeline import ui_server


@pytest.fixture
def ui(library):
    httpd = ui_server.make_server(library.library.config_path, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def request(httpd, method, path, body=None, headers=None):
    port = httpd.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers={"Host": f"127.0.0.1:{port}", **(headers or {})})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def call(httpd, name, args, **headers):
    hdrs = {"X-Cpipe-Token": httpd.token, "Content-Type": "application/json", **headers}
    status, data = request(httpd, "POST", f"/api/tools/{name}", json.dumps(args), hdrs)
    return status, json.loads(data)


def test_page_is_marked_as_browser_and_carries_token(ui):
    status, data = request(ui, "GET", "/")
    html = data.decode()
    assert status == 200
    assert 'name="cpipe-mode" content="browser"' in html
    assert f'content="{ui.token}"' in html


def test_tool_calls_match_mcp_results(ui, library):
    status, body = call(ui, "search_videos", {"query": "贵州省考"})
    assert status == 200
    assert body == library.call_tool("search_videos", {"query": "贵州省考"})
    status, body = call(ui, "get_video", {"platform": "bilibili", "video_id": "nope"})
    assert status == 200 and body["isError"]


@pytest.mark.parametrize("headers", [
    {"X-Cpipe-Token": "wrong"},
    {"X-Cpipe-Token": None},
    {"Origin": "http://evil.example"},
])
def test_requests_without_token_or_from_other_sites_are_refused(ui, headers):
    hdrs = {"X-Cpipe-Token": ui.token, **headers}
    hdrs = {k: v for k, v in hdrs.items() if v is not None}
    status, _ = request(ui, "POST", "/api/tools/library_overview", "{}", hdrs)
    assert status == 403


def test_other_host_names_are_refused(ui):
    # DNS重绑定：浏览器发来的Host是攻击者的域名
    status, _ = request(ui, "GET", "/", headers={"Host": "evil.example:80"})
    assert status == 403
    status, _ = request(ui, "POST", "/api/tools/library_overview", "{}",
                        {"Host": "evil.example", "X-Cpipe-Token": ui.token})
    assert status == 403


def test_same_origin_requests_are_allowed(ui):
    port = ui.server_address[1]
    status, body = call(ui, "library_overview", {}, Origin=f"http://127.0.0.1:{port}")
    assert status == 200 and body["structuredContent"]["total_videos"] == 3


@pytest.mark.parametrize("path,body,code", [
    ("/api/tools/no_such_tool", "{}", 404),
    ("/api/other", "{}", 404),
    ("/api/tools/library_overview", "not json", 400),
    ("/api/tools/library_overview", "[]", 400),
])
def test_bad_requests(ui, path, body, code):
    status, _ = request(ui, "POST", path, body, {"X-Cpipe-Token": ui.token})
    assert status == code


def test_oversized_body_is_refused(ui):
    status, _ = request(ui, "POST", "/api/tools/library_overview", "x" * (70 * 1024),
                        {"X-Cpipe-Token": ui.token})
    assert status == 400


def test_query_string_still_serves_page(ui):
    status, data = request(ui, "GET", "/?q=%E7%94%B3%E8%AE%BA")
    assert status == 200 and b"cpipe-token" in data


def test_page_cannot_be_framed_by_other_sites(ui):
    port = ui.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
    resp = conn.getresponse()
    resp.read()
    assert resp.getheader("X-Frame-Options") == "DENY"
    assert "frame-ancestors 'none'" in resp.getheader("Content-Security-Policy")
    conn.close()


def test_preflight_gets_no_cors_permission(ui):
    port = ui.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("OPTIONS", "/api/tools/library_overview", headers={
        "Host": f"127.0.0.1:{port}", "Origin": "http://evil.example",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-cpipe-token",
    })
    resp = conn.getresponse()
    resp.read()
    assert resp.status >= 400 and resp.getheader("Access-Control-Allow-Origin") is None
    conn.close()


@pytest.mark.parametrize("origin,ok", [
    ("null", False),
    ("http://localhost:{port}", True),
    ("https://127.0.0.1:{port}", False),
])
def test_origin_rules(ui, origin, ok):
    port = ui.server_address[1]
    status, _ = request(ui, "POST", "/api/tools/library_overview", "{}",
                        {"X-Cpipe-Token": ui.token, "Origin": origin.format(port=port)})
    assert (status == 200) == ok


@pytest.mark.parametrize("length", ["-1", "abc"])
def test_bad_content_length(ui, length):
    port = ui.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest("POST", "/api/tools/library_overview", skip_host=True)
    conn.putheader("Host", f"127.0.0.1:{port}")
    conn.putheader("X-Cpipe-Token", ui.token)
    conn.putheader("Content-Length", length)
    conn.endheaders()
    resp = conn.getresponse()
    resp.read()
    assert resp.status == 400
    conn.close()


def test_missing_page_explains_how_to_build(ui, monkeypatch):
    monkeypatch.setattr(ui_server, "page_html", lambda: None)
    status, data = request(ui, "GET", "/")
    assert status == 200 and "npm run build" in data.decode()
