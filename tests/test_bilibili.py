import json
from pathlib import Path

import pytest

from content_pipeline import runner
from content_pipeline.errors import ItemUnavailable, RiskControl
from content_pipeline.platforms import bilibili
from content_pipeline.platforms.bilibili import client as client_mod
from content_pipeline.platforms.bilibili.client import Client, CollectError, LoginRequired
from content_pipeline.platforms.bilibili.collector import BilibiliCollector
from content_pipeline.throttle import Throttle

FIX = Path(__file__).parent / "fixtures" / "bilibili"


def info():
    return json.loads((FIX / "video_info.json").read_text(encoding="utf-8"))


def no_wait():
    return Throttle(0, 0, sleep=lambda s: None)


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


def test_failed_exit_is_not_success_even_with_json_on_stdout(monkeypatch):
    # 实测：搜索被412拦截时，yt-dlp退出码是1，但标准输出仍是一份合法JSON
    monkeypatch.setattr(runner, "run", lambda args, timeout=0: runner.Result(
        1, '{"entries": [null], "playlist_count": 0}', "ERROR: HTTP Error 412: Precondition Failed"
    ))
    with pytest.raises(RiskControl):
        Client(None).ytdlp_json(["x"])


def test_cookie_file_is_never_handed_to_ytdlp_directly(monkeypatch, tmp_path):
    cookies = tmp_path / "bilibili.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    seen = {}

    def fake(args, timeout=0):
        path = Path(args[args.index("--cookies") + 1])
        seen["path"], seen["content"] = path, path.read_text()
        path.write_text("被yt-dlp改写")
        return runner.Result(0, "{}", "")

    monkeypatch.setattr(runner, "run", fake)
    Client(cookies).ytdlp_json(["x"])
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


def test_creator_and_search_need_login():
    c = BilibiliCollector(Client(None), no_wait())
    with pytest.raises(LoginRequired):
        c.refs_for_creator("313580179")
    with pytest.raises(LoginRequired):
        c.refs_for_topic("考研", 5)


def test_fetch_rejects_non_ordinary(monkeypatch):
    c = BilibiliCollector(Client(None), no_wait())
    monkeypatch.setattr(c.client, "ytdlp_json", lambda extra: ({"_type": "playlist"}, ""))
    with pytest.raises(ItemUnavailable):
        c.fetch("BV13x41117TL")


def test_fetch_with_subtitle(monkeypatch):
    d = info()
    d["subtitles"]["zh-CN"] = [{"ext": "srt", "data": "1\n00:00:00,000 --> 00:00:01,000\n你好\n"}]
    c = BilibiliCollector(Client(None), no_wait())
    monkeypatch.setattr(c.client, "ytdlp_json", lambda extra: (d, ""))
    f = c.fetch("BV13x41117TL")
    assert f.transcript == ("你好", "bilibili:zh-CN")
    assert "data" not in f.video.raw["subtitles"]["zh-CN"][0]


def test_comments_stop_at_top_n_and_page_end(monkeypatch):
    c = BilibiliCollector(Client(None), no_wait())
    v = bilibili.normalize_video(info())
    calls = []

    def page(url):
        pn = int(url.split("pn=")[1].split("&")[0])
        calls.append(pn)
        return {"replies": [
            {"rpid": pn * 100 + i, "root": 0, "like": 1, "content": {"message": "x"}}
            for i in range(20)
        ]}

    monkeypatch.setattr(c.client, "get_json", page)
    assert len(c.comments(v, 50)) == 50 and calls == [1, 2, 3]
    calls.clear()
    monkeypatch.setattr(c.client, "get_json", lambda url: calls.append(1) or {"replies": [
        {"rpid": 1, "root": 0, "content": {"message": "x"}}]})
    assert len(c.comments(v, 50)) == 1 and calls == [1]


def test_failed_audio_download_leaves_no_temp_dir(monkeypatch, tmp_path):
    c = BilibiliCollector(Client(None), no_wait())

    def boom(extra, timeout=900):
        raise CollectError("HTTP Error 567")

    monkeypatch.setattr(c.client, "ytdlp", boom)
    with pytest.raises(CollectError):
        c.audio(bilibili.normalize_video(info()), tmp_path)
    assert list(tmp_path.iterdir()) == []
