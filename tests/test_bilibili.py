import json
import os
import sys
from pathlib import Path

import pytest

from social_listening_pipeline import runner
from social_listening_pipeline.errors import ItemUnavailable, RiskControl
from social_listening_pipeline.platforms import bilibili
from social_listening_pipeline.platforms.bilibili import client as client_mod
from social_listening_pipeline.platforms.bilibili.client import Client, CollectError, LoginRequired
from social_listening_pipeline.platforms.bilibili.collector import BilibiliCollector
from social_listening_pipeline.throttle import Throttle

FIX = Path(__file__).parent / "fixtures" / "bilibili"


def info():
    return json.loads((FIX / "video_info.json").read_text(encoding="utf-8"))


def no_wait():
    return Throttle(0, 0, sleep=lambda s: None)


@pytest.fixture
def client(tmp_path):
    return Client(None, no_wait(), tmp_path / "tmp")


@pytest.fixture
def collector(client):
    return BilibiliCollector(client)


def test_normalize_real_output():
    v = bilibili.normalize_video(info())
    assert (v.video_id, v.views, v.likes, v.comments_count) == ("BV13x41117TL", 5900, 24, 17)
    assert v.favorites is None and v.shares is None  # yt-dlp不提供
    assert bilibili.aid_from(info()) == "8903802"


def test_multi_part_id_is_reduced_to_bv():
    d = info() | {"id": "BV1bK411W797_p1"}
    v = bilibili.normalize_video(d)
    assert v.video_id == "BV1bK411W797" and v.url.endswith("/BV1bK411W797")


def test_comments_from_real_response():
    replies = json.loads((FIX / "reply_page1.json").read_text(encoding="utf-8"))["data"]["replies"]
    cs = bilibili.normalize_comments("BV13x41117TL", replies + [{"rpid": 9, "root": 5}])
    assert len(cs) == 3 and cs[0].likes == 74 and cs[0].author_name == "观众1"
    assert all(c.parent_id == "" for c in cs)


def test_subtitle_prefers_human_and_ignores_danmaku():
    d = {"subtitles": {
        "danmaku": [{"ext": "xml", "url": "x"}],
        "ai-zh": [{"ext": "srt", "data": "AI"}],
        "zh-CN": [{"ext": "srt", "data": "人工"}],
    }}
    assert bilibili.subtitle_text(d) == ("zh-CN", "人工")
    assert bilibili.subtitle_text({"subtitles": {"danmaku": [{"ext": "xml"}]}}) is None


@pytest.mark.parametrize("other_langs", [("ai-ar", "ai-en"), ("en-US",)])
def test_subtitle_prefers_chinese_ai_over_other_languages(other_langs):
    tracks = {lang: [{"data": lang}] for lang in other_langs}
    tracks["ai-zh"] = [{"data": "中文"}]
    assert bilibili.subtitle_text({"subtitles": tracks}) == ("ai-zh", "中文")


def test_subtitle_can_fall_back_to_available_other_language():
    tracks = {"ai-zh": [{"ext": "srt"}], "en-US": [{"data": "English"}]}
    assert bilibili.subtitle_text({"subtitles": tracks}) == ("en-US", "English")


@pytest.mark.parametrize("stderr,kind", [
    ("ERROR: Request is blocked by server (412), please wait and try later.", RiskControl),
    ("ERROR: x: Unable to download JSON metadata: HTTP Error 412", RiskControl),
    ("ERROR: Request is rejected by server (352)", RiskControl),
    ("ERROR: [BiliBili] 1: This video may be deleted or geo-restricted.", ItemUnavailable),
    ("ERROR: This is a supporter-only video", ItemUnavailable),
    ("ERROR: Unable to extract initial state", CollectError),
    ("", CollectError),
])
def test_failure_classification(stderr, kind):
    assert isinstance(client_mod.classify_ytdlp_failure(stderr), kind)


def test_risk_wins_when_both_markers_present():
    e = client_mod.classify_ytdlp_failure("This video is restricted\nHTTP Error 412")
    assert isinstance(e, RiskControl)


def test_failed_exit_is_not_success_even_with_json_on_stdout(monkeypatch, client):
    # 实测：搜索被412拦截时，yt-dlp退出码是1，但标准输出仍是一份合法JSON
    monkeypatch.setattr(runner, "run", lambda args, timeout=0, **kw: runner.Result(
        1, '{"entries": [null], "playlist_count": 0}', "ERROR: HTTP Error 412: Precondition Failed"
    ))
    with pytest.raises(RiskControl):
        client.ytdlp_json(["x"])


def test_cookie_file_is_never_handed_to_ytdlp_directly(monkeypatch, tmp_path):
    cookies = tmp_path / "bilibili.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    seen = {}

    def fake(args, timeout=0, **kw):
        path = Path(args[args.index("--cookies") + 1])
        seen["path"], seen["content"] = path, path.read_text()
        path.write_text("被yt-dlp改写")
        return runner.Result(0, "{}", "")

    monkeypatch.setattr(runner, "run", fake)
    Client(cookies, no_wait(), tmp_path / "tmp").ytdlp_json(["x"])
    assert seen["path"] != cookies and seen["content"].startswith("# Netscape")
    assert cookies.read_text() == "# Netscape HTTP Cookie File\n"
    assert not seen["path"].exists()


def test_listing_keeps_only_ordinary_videos():
    data = {"entries": [
        {"url": "https://www.bilibili.com/video/BV1aaaaaaaaa", "ie_key": "BiliBili"},
        None,
        {"url": "https://space.bilibili.com/1/lists/2", "ie_key": "BilibiliCollectionList"},
        {"url": "https://www.bilibili.com/bangumi/play/ep1", "ie_key": "BiliBiliBangumi"},
        {"url": "https://www.bilibili.com/video/BV1aaaaaaaaa", "ie_key": "BiliBili"},
        {"url": "http://www.bilibili.com/video/av8903802"},
    ]}
    assert BilibiliCollector._video_urls(data) == [
        "https://www.bilibili.com/video/BV1aaaaaaaaa",
        "http://www.bilibili.com/video/av8903802",
    ]


def test_creator_and_search_need_login(collector):
    c = collector
    with pytest.raises(LoginRequired):
        c.refs_for_creator("313580179")
    with pytest.raises(LoginRequired):
        c.refs_for_topic("考研", 5)


def test_fetch_rejects_non_ordinary(monkeypatch, collector):
    c = collector
    monkeypatch.setattr(c.client, "ytdlp_json", lambda extra: ({"_type": "playlist"}, ""))
    with pytest.raises(ItemUnavailable):
        c.fetch("BV13x41117TL")


def test_fetch_with_subtitle(monkeypatch, collector):
    c = collector
    d = info()
    d["subtitles"]["zh-CN"] = [{"ext": "srt", "data": "1\n00:00:00,000 --> 00:00:01,000\n你好\n"}]
    c = collector
    monkeypatch.setattr(c.client, "ytdlp_json", lambda extra: (d, ""))
    f = c.fetch("BV13x41117TL")
    assert f.transcript == ("你好", "bilibili:zh-CN")
    assert "data" not in f.video.raw["subtitles"]["zh-CN"][0]


def test_comments_stop_at_top_n_and_page_end(monkeypatch, collector):
    c = collector
    v = bilibili.normalize_video(info())
    calls = []

    def page(url, **kw):
        pn = int(url.split("pn=")[1].split("&")[0])
        calls.append(pn)
        assert kw["referer"] == f"https://www.bilibili.com/video/{v.video_id}/"
        return {"replies": [
            {"rpid": pn * 100 + i, "root": 0, "like": 1, "content": {"message": "x"}}
            for i in range(20)
        ]}

    monkeypatch.setattr(c.client, "get_json", page)
    assert len(c.comments(v, 50)) == 50 and calls == [1, 2, 3]
    calls.clear()
    monkeypatch.setattr(c.client, "get_json", lambda url, **kw: calls.append(1) or {"replies": [
        {"rpid": 1, "root": 0, "content": {"message": "x"}}]})
    assert len(c.comments(v, 50)) == 1 and calls == [1]


def test_failed_audio_download_leaves_no_temp_dir(monkeypatch, tmp_path, collector):
    c = collector

    def boom(extra, timeout=900):
        raise CollectError("HTTP Error 567")

    monkeypatch.setattr(c.client, "ytdlp", boom)
    (tmp_path / "work").mkdir()
    with pytest.raises(CollectError):
        c.audio(bilibili.normalize_video(info()), tmp_path / "work")
    assert list((tmp_path / "work").iterdir()) == []


def test_download_is_attempted_once_and_risk_control_propagates(monkeypatch, tmp_path, collector):
    calls = []

    def risk(extra, timeout=900):
        calls.append(1)
        raise RiskControl("412")

    monkeypatch.setattr(collector.client, "ytdlp", risk)
    with pytest.raises(RiskControl):
        collector.audio(bilibili.normalize_video(info()), tmp_path / "work")
    assert len(calls) == 1


# ---- 以下每条对应代码审查里指出的一个问题 ----


def test_risk_warning_with_exit_zero_still_stops(monkeypatch, client):
    monkeypatch.setattr(runner, "run", lambda args, timeout=0, **kw: runner.Result(
        0, "{}", "WARNING: [BiliBili] Unable to download JSON: HTTP Error 412: Precondition Failed"
    ))
    with pytest.raises(RiskControl):
        client.ytdlp_json(["x"])


def test_ytdlp_ignores_user_config_and_gets_spacing_in_range(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(runner, "run", lambda args, timeout=0, **kw: (
        seen.append(args) or runner.Result(0, "{}", "")
    ))
    c = Client(None, Throttle(3, 10, sleep=lambda s: None), tmp_path / "tmp")
    for _ in range(20):
        c.ytdlp_json(["x"])
    assert all("--ignore-config" in a for a in seen)
    gaps = [float(a[a.index("--sleep-requests") + 1]) for a in seen]
    assert all(3 <= g <= 10 for g in gaps) and len(set(gaps)) > 1


def test_leftover_cookie_copies_are_removed_on_start(tmp_path):
    stale = tmp_path / "tmp" / "cpipe-cookies-abc"
    stale.mkdir(parents=True)
    (stale / "cookies.txt").write_text("secret")
    Client(None, no_wait(), tmp_path / "tmp")
    assert not stale.exists()
    if os.name != "nt":
        assert (tmp_path / "tmp").stat().st_mode & 0o777 == 0o700


def test_redirect_waits_before_following(tmp_path):
    import http.server
    import threading

    times = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            times.append(self.path)
            if self.path == "/a":
                self.send_response(302)
                self.send_header("Location", "/b")
                self.end_headers()
            else:
                body = b'{"code": 0, "data": {"ok": 1}}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    slept = []
    now = [0.0]

    def sleep(s):
        slept.append(s)
        now[0] += s

    c = Client(None, Throttle(3, 10, sleep=sleep, clock=lambda: now[0]), tmp_path / "tmp")
    try:
        assert c.get_json(f"http://127.0.0.1:{srv.server_port}/a") == {"ok": 1}
    finally:
        srv.shutdown()
    assert times == ["/a", "/b"] and len(slept) == 1 and 3 <= slept[0] <= 10


def test_login_lost_is_reported_as_login_required(monkeypatch, tmp_path):
    cookies = tmp_path / "bilibili.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    c = BilibiliCollector(Client(cookies, no_wait(), tmp_path / "tmp"))
    monkeypatch.setattr(c.client, "ytdlp_json", lambda extra: (
        info(), "WARNING: [BiliBili] Subtitles are only available when logged in."
    ))
    with pytest.raises(LoginRequired):
        c.fetch("BV13x41117TL")


# ---- 第二轮代码审查指出的问题 ----


def test_audio_download_waits_before_media_and_uses_no_redirect_url(monkeypatch, tmp_path):
    seen = []

    def ok(extra, timeout=900):
        seen.append(extra)
        (Path(extra[extra.index("-o") + 1]).parent / "a.m4a").write_text("x")

    c = BilibiliCollector(Client(None, Throttle(3, 10, sleep=lambda s: None), tmp_path / "t"))
    monkeypatch.setattr(c.client, "ytdlp", ok)
    c.audio(bilibili.normalize_video(info()), tmp_path / "work")
    a = seen[0]
    assert a[a.index("--sleep-interval") + 1] == "3"
    assert a[a.index("--max-sleep-interval") + 1] == "10"
    assert "--http-chunk-size" in a  # 分段下载：不带范围的请求会被部分服务器拒绝（567）
    assert a[-1] == "https://www.bilibili.com/video/BV13x41117TL/"  # 带斜杠，免去一次跳转


def test_fetch_uses_no_redirect_url(monkeypatch, collector):
    seen = []
    monkeypatch.setattr(
        collector.client, "ytdlp_json", lambda extra: (seen.append(extra) or (info(), ""))
    )
    collector.fetch("https://www.bilibili.com/video/BV13x41117TL?spm=1")
    assert seen[0][-1] == "https://www.bilibili.com/video/BV13x41117TL/"


def test_not_logged_in_code_means_login_lost(tmp_path):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = '{"code": -101, "message": "账号未登录"}'.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/x"
        cookies = tmp_path / "bilibili.txt"
        cookies.write_text("# Netscape HTTP Cookie File\n")
        with pytest.raises(LoginRequired):  # 有登录信息却被告知未登录：失效了，整批停
            Client(cookies, no_wait(), tmp_path / "t").get_json(url)
        with pytest.raises(ItemUnavailable):  # 本来就没登录：只是这一项取不到
            Client(None, no_wait(), tmp_path / "t").get_json(url)
    finally:
        srv.shutdown()


def test_canonical_url_only_looks_at_the_video_path():
    from social_listening_pipeline.platforms.bilibili.collector import _canonical

    assert _canonical("http://www.bilibili.com/video/av123") == (
        "https://www.bilibili.com/video/av123/"
    )
    assert _canonical("https://www.bilibili.com/video/av123?from=BV13x41117TL") == (
        "https://www.bilibili.com/video/av123/"
    )
    assert _canonical("BV13x41117TL") == "https://www.bilibili.com/video/BV13x41117TL/"
    assert _canonical("https://www.bilibili.com/bangumi/play/ep1") == (
        "https://www.bilibili.com/bangumi/play/ep1"
    )


def test_video_id_is_not_taken_from_the_query_string(collector):
    assert collector.video_id_of("https://www.bilibili.com/video/av123?from=BV13x41117TL") is None


def test_slow_drip_response_can_be_abandoned_on_stop(tmp_path):
    """服务器慢慢滴数据：收到停止请求后要能马上放手，而不是一直读下去。"""
    import http.server
    import threading

    from social_listening_pipeline import runner

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(200):
                    self.wfile.write(b" " * 20000)
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    import time

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Timer(0.5, runner.request_stop).start()
    begin = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            Client(None, no_wait(), tmp_path / "t").get_json(
                f"http://127.0.0.1:{srv.server_port}/x"
            )
    finally:
        srv.shutdown()
    assert time.monotonic() - begin < 5


# ---- 以下对应6.2 Sol第二轮审查指出的问题 ----


def _serve(handler_body):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                handler_body(self)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_one_byte_at_a_time_cannot_outlast_the_total_time_limit(tmp_path, monkeypatch):
    """服务器一个字节一个字节地给：总时限到了就必须放手。"""
    import time

    def drip(h):
        h.send_response(200)
        h.end_headers()
        for _ in range(400):
            h.wfile.write(b" ")
            h.wfile.flush()
            time.sleep(0.05)

    monkeypatch.setattr(client_mod, "MAX_RESPONSE_SECONDS", 0.5)
    srv = _serve(drip)
    begin = time.monotonic()
    try:
        with pytest.raises(CollectError, match="还没收完"):
            Client(None, no_wait(), tmp_path / "t").get_json(
                f"http://127.0.0.1:{srv.server_port}/x"
            )
    finally:
        srv.shutdown()
    assert time.monotonic() - begin < 2


def test_stop_during_one_byte_drip_returns_at_once(tmp_path):
    import threading
    import time

    from social_listening_pipeline import runner

    def drip(h):
        h.send_response(200)
        h.end_headers()
        for _ in range(400):
            h.wfile.write(b" ")
            h.wfile.flush()
            time.sleep(0.05)

    srv = _serve(drip)
    threading.Timer(0.4, runner.request_stop).start()
    begin = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            Client(None, no_wait(), tmp_path / "t").get_json(
                f"http://127.0.0.1:{srv.server_port}/x"
            )
    finally:
        srv.shutdown()
    assert time.monotonic() - begin < 2


def test_body_shorter_than_declared_length_is_rejected(tmp_path):
    def short(h):
        body = b'{"code": 0, "data": {"ok": 1}}'
        h.send_response(200)
        h.send_header("Content-Length", str(len(body) + 100))
        h.end_headers()
        h.wfile.write(body)

    srv = _serve(short)
    try:
        with pytest.raises(CollectError):
            Client(None, no_wait(), tmp_path / "t").get_json(
                f"http://127.0.0.1:{srv.server_port}/x"
            )
    finally:
        srv.shutdown()


def test_http_403_is_still_risk_control_and_500_is_plain_failure(tmp_path):
    def status(code):
        def h_(h):
            h.send_response(code)
            h.send_header("Content-Length", "0")
            h.end_headers()
        return h_

    for code, kind in ((403, RiskControl), (412, RiskControl), (500, CollectError)):
        srv = _serve(status(code))
        try:
            with pytest.raises(kind):
                Client(None, no_wait(), tmp_path / "t").get_json(
                    f"http://127.0.0.1:{srv.server_port}/x"
                )
        finally:
            srv.shutdown()


def test_abandoned_request_does_not_follow_a_later_redirect(tmp_path, monkeypatch):
    """主线程已经因超时放手，服务器这时才回302：不能再去请求跳转目标。"""
    import time

    hits = []

    def late_redirect(h):
        hits.append(h.path)
        if h.path == "/a":
            time.sleep(1.0)  # 比总时限长
            h.send_response(302)
            h.send_header("Location", "/b")
            h.end_headers()
        else:
            body = b'{"code": 0, "data": {}}'
            h.send_response(200)
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)

    monkeypatch.setattr(client_mod, "MAX_RESPONSE_SECONDS", 0.3)
    srv = _serve(late_redirect)
    try:
        with pytest.raises(CollectError, match="还没收完"):
            Client(None, no_wait(), tmp_path / "t").get_json(
                f"http://127.0.0.1:{srv.server_port}/a"
            )
        time.sleep(1.5)  # 等那个被放手的请求收到302
    finally:
        srv.shutdown()
    assert hits == ["/a"]


# ---- 搜索：带签名的网页版接口 ----

def test_wbi_signature_matches_published_example():
    """bilibili-API-collect文档docs/misc/sign/wbi.md里的样例。"""
    key = client_mod.mixin_key("7cd084941338484aae1ad9425b84077c",
                               "4932caff0ff746eab6f01bf08b70ac45")
    assert key == "ea1db124af3c7062474693fa704f4ff8"
    assert client_mod.wbi_query({"foo": "114", "bar": "514", "zab": 1919810}, key, 1702204169) == (
        "bar=514&foo=114&wts=1702204169&zab=1919810&w_rid=8f6f2b5b3d485fe1886cec6a0be8c5d4")


def test_wbi_query_encodes_space_as_percent20_and_drops_reserved_chars():
    q = client_mod.wbi_query({"keyword": "贵州 考公!'()*"}, "k" * 32, 1)
    assert "+" not in q and "%20" in q and "%21" not in q and "%28" not in q
    assert q.startswith("keyword=%E8%B4%B5%E5%B7%9E%20%E8%80%83%E5%85%AC&wts=1&w_rid=")


NAV = {"wbi_img": {"img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                   "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"}}


def _hit(bvid, kind="video"):
    return {"type": kind, "bvid": bvid, "arcurl": f"http://www.bilibili.com/video/{bvid}"}


class FakeApi:
    """替掉Client.get_json：按顺序给出搜索结果，记下每次请求；像真的一样在请求后打点。"""

    def __init__(self, client, pages):
        self.client, self.pages, self.calls = client, list(pages), []

    def __call__(self, url, timeout=20, referer="", origin=""):
        self.calls.append((url, referer, origin))
        self.client.throttle.mark()
        if "/x/web-interface/nav" in url:
            return NAV
        out = self.pages.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    def searches(self):
        return [c for c in self.calls if "/wbi/search/type" in c[0]]


def _search_setup(monkeypatch, tmp_path, pages):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    slept, now = [], [0.0]

    def sleep(s):
        slept.append(s)
        now[0] += s

    c = Client(cookies, Throttle(3, 10, sleep=sleep, clock=lambda: now[0]), tmp_path / "tmp")
    api = FakeApi(c, pages)
    monkeypatch.setattr(c, "get_json", api)
    retry_waits = []
    monkeypatch.setattr(runner, "sleep", lambda s: retry_waits.append(s))
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: now[0])  # 密钥缓存也用假时钟
    return BilibiliCollector(c), api, slept, retry_waits, now


def test_topic_search_uses_signed_api_and_returns_bv_links(monkeypatch, tmp_path):
    pages = [
        {"numPages": 3, "result": [_hit("BV1aa411c7aa"), _hit("BV1bb411c7bb"),
                                   _hit("x", "ketang"), _hit("BV1aa411c7aa")]},
        {"numPages": 3, "result": [_hit("BV1cc411c7cc"), _hit("BV1dd411c7dd")]},
    ]
    c, api, slept, _, _ = _search_setup(monkeypatch, tmp_path, pages)
    refs = c.refs_for_topic("贵州 考公", 3)
    assert refs == ["https://www.bilibili.com/video/BV1aa411c7aa/",
                    "https://www.bilibili.com/video/BV1bb411c7bb/",
                    "https://www.bilibili.com/video/BV1cc411c7cc/"]
    assert all(c.video_id_of(r) for r in refs)  # 库里已有的视频可以不发请求就跳过
    first, second = api.searches()
    assert "w_rid=" in first[0] and "wts=" in first[0] and "search_type=video" in first[0]
    assert "keyword=%E8%B4%B5%E5%B7%9E%20%E8%80%83%E5%85%AC" in first[0] and "page=1" in first[0]
    assert "page=2" in second[0]
    assert first[1].startswith("https://search.bilibili.com/") and first[2] == (
        "https://search.bilibili.com")
    assert len([x for x in api.calls if "/nav" in x[0]]) == 1  # 签名密钥只取一次
    # 取密钥之后、每翻一页之前都隔开（假时钟里请求本身不花时间，所以每次都要等满3～10秒）
    assert len(slept) == 2 and all(3 <= s <= 10 for s in slept)


def test_topic_search_stops_at_last_page_or_empty_page(monkeypatch, tmp_path):
    c, api, _, _, _ = _search_setup(monkeypatch, tmp_path, [
        {"numPages": 1, "result": [_hit("BV1aa411c7aa")]}])
    assert len(c.refs_for_topic("考研", 100)) == 1 and len(api.searches()) == 1
    c, api, _, _, _ = _search_setup(monkeypatch, tmp_path, [
        {"numPages": 5, "result": [_hit("BV1aa411c7aa")]}, {"numPages": 5, "result": []}])
    assert len(c.refs_for_topic("考研", 100)) == 1 and len(api.searches()) == 2


def test_topic_search_retries_412_once_after_long_wait_with_fresh_key(monkeypatch, tmp_path):
    c, api, slept, retry_waits, _ = _search_setup(monkeypatch, tmp_path, [
        RiskControl("B站风控：HTTP 412"), {"numPages": 1, "result": [_hit("BV1aa411c7aa")]}])
    assert len(c.refs_for_topic("考研", 5)) == 1
    assert len(api.searches()) == 2
    assert len(retry_waits) == 1 and 20 <= retry_waits[0] <= 40
    assert len([x for x in api.calls if "/nav" in x[0]]) == 2  # 重试前换了一遍签名密钥
    # 两次取密钥之后都隔开再发搜索
    assert len(slept) == 2 and all(3 <= s <= 10 for s in slept)


def test_expired_wbi_key_is_fetched_again_and_followed_by_a_gap(monkeypatch, tmp_path):
    hit = {"numPages": 1, "result": [_hit("BV1aa411c7aa")]}
    c, api, slept, _, now = _search_setup(monkeypatch, tmp_path, [hit, hit])
    c.refs_for_topic("考研", 5)
    now[0] += client_mod.WBI_KEY_TTL + 1
    slept.clear()
    c.refs_for_topic("考研", 5)
    assert len([x for x in api.calls if "/nav" in x[0]]) == 2
    assert len(slept) == 1 and 3 <= slept[0] <= 10  # 重取密钥后没有紧接着发搜索


def test_topic_search_stops_after_second_412(monkeypatch, tmp_path):
    c, api, _, retry_waits, _ = _search_setup(monkeypatch, tmp_path, [
        RiskControl("B站风控：HTTP 412"), RiskControl("B站风控：HTTP 412")])
    with pytest.raises(RiskControl):
        c.refs_for_topic("考研", 5)
    assert len(api.searches()) == 2 and len(retry_waits) == 1


@pytest.mark.parametrize("err", [
    RiskControl("B站风控：返回码-352 风控校验失败"),
    RiskControl("B站风控：返回码-412 请求被拦截"),
    RiskControl("B站风控：要求人机验证（v_voucher）"),
    RiskControl("B站风控：HTTP 429"),
    CollectError("返回码-500 服务器错误"),
])
def test_topic_search_does_not_retry_other_failures(monkeypatch, tmp_path, err):
    c, api, _, retry_waits, _ = _search_setup(monkeypatch, tmp_path, [err])
    with pytest.raises(type(err)):
        c.refs_for_topic("考研", 5)
    assert len(api.searches()) == 1 and retry_waits == []


# ---- 请求头、登录信息、人机验证 ----

def test_get_json_sends_browser_headers_and_keeps_server_cookies(tmp_path):
    seen = []

    def handler(h):
        seen.append(dict(h.headers))
        body = b'{"code": 0, "data": {"ok": 1}}'
        h.send_response(200)
        if len(seen) == 1:
            h.send_header("Set-Cookie", "b_lsid=fresh; Path=/")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv = _serve(handler)
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n"
                       "127.0.0.1\tFALSE\t/\tFALSE\t4102444800\tSESSDATA\tabc\n")
    c = Client(cookies, no_wait(), tmp_path / "tmp")
    url = f"http://127.0.0.1:{srv.server_port}/x"
    try:
        c.get_json(url, referer="https://www.bilibili.com/video/BV1aa411c7aa/")
        c.get_json(url)
    finally:
        srv.shutdown()
    h = seen[0]
    expected_os = "Windows NT" if sys.platform == "win32" else "Mac OS X"
    assert h["User-Agent"] == client_mod.USER_AGENT and expected_os in h["User-Agent"]
    assert h["Referer"] == "https://www.bilibili.com/video/BV1aa411c7aa/"
    assert h["Origin"] == "https://www.bilibili.com" and h["Accept-Language"].startswith("zh-CN")
    assert h["Sec-Fetch-Mode"] == "cors" and "SESSDATA=abc" in h["Cookie"]
    assert "b_lsid=fresh" in seen[1]["Cookie"]  # 服务器中途给的cookie，下一次请求带上
    assert "b_lsid" not in cookies.read_text()  # 但不写回导出的登录信息


def test_v_voucher_means_human_verification(tmp_path):
    def handler(h):
        body = b'{"code": 0, "data": {"v_voucher": "voucher_x"}}'
        h.send_response(200)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv = _serve(handler)
    c = Client(None, no_wait(), tmp_path / "tmp")
    try:
        with pytest.raises(RiskControl, match="v_voucher"):
            c.get_json(f"http://127.0.0.1:{srv.server_port}/x")
    finally:
        srv.shutdown()


def test_ytdlp_uses_the_same_user_agent(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(runner, "run", lambda args, timeout=0, **kw: (
        seen.append(args) or runner.Result(0, "{}", "")))
    Client(None, no_wait(), tmp_path / "tmp").ytdlp_json(["x"])
    assert seen[0][seen[0].index("--user-agent") + 1] == client_mod.USER_AGENT


@pytest.mark.parametrize("status, body, word", [
    (412, b"", "HTTP 412"),
    (200, b'{"code": -412, "message": "request was banned"}', "返回码-412"),
])
def test_412_messages_that_search_retry_relies_on(tmp_path, status, body, word):
    """搜索只对「HTTP 412」重试；JSON里的-412不重试。重试判断靠报错文字，这里把文字锁住。"""
    def handler(h):
        h.send_response(status)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv = _serve(handler)
    try:
        with pytest.raises(RiskControl) as e:
            Client(None, no_wait(), tmp_path / "tmp").get_json(
                f"http://127.0.0.1:{srv.server_port}/x")
    finally:
        srv.shutdown()
    assert word in str(e.value)
    assert ("HTTP 412" in str(e.value)) == (status == 412)


def test_nav_without_keys_is_a_plain_failure(monkeypatch, tmp_path):
    c = Client(None, no_wait(), tmp_path / "tmp")
    monkeypatch.setattr(c, "get_json", lambda url, **kw: {"wbi_img": {"img_url": None}})
    with pytest.raises(CollectError, match="wbi_img"):
        c.wbi_key()

