"""抖音。TikTokDownloader和下载节点都用本机起的假服务代替，不发真实请求。"""

import base64
import copy
import http.server
import json
import threading
import time
from pathlib import Path

import pytest

from social_listening_pipeline import db, media, pipeline, relevance, runner
from social_listening_pipeline.config import Config
from social_listening_pipeline.errors import (
    ItemUnavailable,
    LoginRequired,
    RiskControl,
    ToolMissing,
)
from social_listening_pipeline.platforms import douyin
from social_listening_pipeline.platforms.douyin import client as client_mod
from social_listening_pipeline.platforms.douyin.client import (
    Client,
    CollectError,
    classify_failure,
    trouble_in,
)
from social_listening_pipeline.platforms.douyin.collector import DouyinCollector
from social_listening_pipeline.throttle import Throttle

SAMPLE = json.loads(
    (Path(__file__).parent / "fixtures/douyin/aweme_detail.json").read_text(encoding="utf-8")
)
VID = SAMPLE["aweme_id"]
SEC = SAMPLE["author"]["sec_uid"]
LOGIN = "ttwid=t; sessionid=s; sessionid_ss=s"

# 以下几行是TikTokDownloader真实日志里的样子（2026-12-01实测）
FORCED_LOGIN = (
    "[INFO]:  Response Code: 200\n[INFO]:  Response Headers: {'content-type': 'text/plain; "
    "charset=utf-8', 'content-length': '0', 'x-whale-throughput-abort-data': "
    "'eyJjb250ZW50IjoiYW5vbnltb3VzIiwiaWQiOjUzLCJuYW1lIjoi5by65Yi255m75b2VIiwicG9zdF9hY3Rpb24i"
    "OiJbXSIsInNvdXJjZSI6Im5hbWVzcGFjZSJ9'}\n"
    "[ERROR]:  响应内容不是有效的 JSON 数据，请尝试更新 Cookie！\n[WARNING]:  获取作品数据失败\n"
)
EMPTY_BODY = (
    "[INFO]:  Response Code: 200\n[INFO]:  Response Headers: {'content-type': 'text/plain', "
    "'content-length': '0'}\n[ERROR]:  响应内容不是有效的 JSON 数据，请尝试更新 Cookie！\n"
)
GONE = (
    "[INFO]:  Response Code: 200\n[INFO]:  Response Headers: {'content-type': "
    "'application/json', 'content-length': '132'}\n[WARNING]:  获取作品数据失败\n"
)


def aweme(video_id=VID, **changes):
    a = copy.deepcopy(SAMPLE)
    a["aweme_id"] = video_id
    a["video"]["cdn_url_expired"] = int(time.time()) + 10000
    a.update(changes)
    return a


# ---------- 转成统一格式 ----------

def test_real_sample_maps_to_the_shared_fields():
    v = douyin.normalize_video(SAMPLE)
    assert (v.platform, v.video_id, v.url) == ("douyin", VID, f"https://www.douyin.com/video/{VID}")
    assert v.title == "#示例话题  这是一条示例文案" and v.creator_id == SEC
    assert v.duration_seconds == pytest.approx(19.782)  # 原值是毫秒
    assert (v.likes, v.comments_count, v.favorites, v.shares) == (323504, 14291, 3947, 10113)
    assert v.views is None  # 接口固定给0，不能当成0次播放
    assert v.published_at == 1620905839 and v.raw is SAMPLE
    c = douyin.normalize_creator(SAMPLE)
    assert (c.creator_id, c.name, c.followers) == (SEC, "示例博主", 11425298)
    assert douyin.tags_of(SAMPLE) == ["示例话题"]


def test_smallest_stream_is_chosen_for_audio():
    s = douyin.pick_stream(SAMPLE)
    assert s["size"] == 2367752 and "comet_bvc1_r3_adapt_lowest_720_1" in s["urls"][0]
    only_main = aweme()
    only_main["video"]["bit_rate"] = []
    assert douyin.pick_stream(only_main)["urls"][0].endswith("/play.mp4")
    only_main["video"]["play_addr"] = {"url_list": []}
    assert douyin.pick_stream(only_main) is None


@pytest.mark.parametrize("changes, word", [
    ({"status": {"is_delete": True}}, "删除"),
    ({"status": {"is_prohibited": True}}, "屏蔽"),
    ({"status": {"private_status": 1}}, "不公开"),
    ({"images": [{"uri": "x"}]}, "图文"),
    ({"aweme_type": 68}, "图文"),
    ({"aweme_type": 101}, "不是点播"),
    ({"video": {}}, "不是点播"),
])
def test_works_that_cannot_be_collected_say_why(changes, word):
    assert word in douyin.unavailable_reason(aweme(**changes))
    assert douyin.unavailable_reason(aweme()) is None


def test_ids_are_read_from_links_without_a_request():
    f = douyin.video_id_from
    assert f(f"https://www.douyin.com/video/{VID}?previous_page=x") == VID
    assert f(f"https://www.douyin.com/note/{VID}") == VID
    assert f(f"https://www.douyin.com/user/self?modal_id={VID}") == VID
    assert f(VID) == VID
    assert f("https://v.douyin.com/iAbCdEf/") is None
    assert f("https://www.douyin.com/user/123456789012345678") is None  # 主页不是作品
    assert douyin.sec_uid_from(f"https://www.douyin.com/user/{SEC}?from=x") == SEC
    assert douyin.sec_uid_from("https://v.douyin.com/iAbCdEf/") is None


def test_only_top_level_comments_once_each_in_given_order():
    items = [
        {"cid": "1", "text": "热评", "digg_count": 9, "create_time": 5, "reply_id": "0",
         "user": {"nickname": "甲"}},
        {"cid": "2", "text": "回复", "reply_id": "1"},
        {"cid": "1", "text": "重复"},
        {"cid": "3", "text": "次热"},
        {"text": "没有编号"},
    ]
    got = douyin.normalize_comments(VID, items)
    assert [(c.comment_id, c.text, c.likes, c.author_name) for c in got] == [
        ("1", "热评", 9, "甲"), ("3", "次热", None, "")]


def test_search_cards_of_every_shape_give_up_their_works():
    items = [
        {"aweme_info": {"aweme_id": "1"}},
        {"aweme_id": "2"},
        {"aweme_mix_info": {"mix_items": [{"aweme_id": "3"}, {"x": 1}]}},
        {"card_info": {"attached_info": {"aweme_list": [{"aweme_id": "4"}]}}},
        {"user_list": []}, "乱的",
    ]
    assert [a["aweme_id"] for a in douyin.awemes_in_search(items)] == ["1", "2", "3", "4"]


# ---------- 失败分类 ----------

@pytest.mark.parametrize("log, what, logged_in, kind, word", [
    (FORCED_LOGIN, "detail", False, LoginRequired, "docs/抖音.md"),
    (FORCED_LOGIN, "detail", True, LoginRequired, "失效"),
    ("数据解析失败 {'status_code': 2483}", "search", True, LoginRequired, "失效"),
    (EMPTY_BODY, "detail", True, RiskControl, "验证码"),
    ("Response Code: 403\nUifid Not Found", "detail", True, RiskControl, "403"),
    ("Response Code: 200\n...verify_center...", "account", True, RiskControl, "verify_center"),
    ("[ERROR]: 请求超时", "detail", True, CollectError, "超时"),
    (GONE, "detail", True, ItemUnavailable, "删除"),
    (GONE, "comment", True, CollectError, "看不出"),
    ("", "detail", True, CollectError, "log_dir"),
])
def test_empty_reply_is_classified_from_the_tool_log(log, what, logged_in, kind, word):
    e = classify_failure(log, what, logged_in)
    assert type(e) is kind and word in str(e)


# ---------- 假的TikTokDownloader ----------

class FakeTool:
    """按路径给回应。每个回应是（数据, 提示语, 要写进日志的内容）或一个接收请求体的函数。"""

    def __init__(self, tmp_path):
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[str] = []
        self.routes: dict[str, list] = {}
        self.files: dict[str, tuple[int, bytes, int | None]] = {}
        self.cookie: str | dict = ""  # 它自己配置里的登录信息
        self.log_dir = tmp_path / "Log"
        self.log_dir.mkdir()
        self.log_file = self.log_dir / "run.log"
        self.log_file.write_text("启动\n", encoding="utf-8")
        tool = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                tool.posts.append((self.path, body))
                if self.path == "/douyin/share":
                    url, log = tool.routes.get(self.path, [(None, "")])[0]
                    with tool.log_file.open("a", encoding="utf-8") as f:
                        f.write(log)
                    reply = {"url": url if url else body["text"]}  # 展开失败时它把原文还回来
                else:
                    queue = tool.routes.get(self.path) or [(None, "获取数据失败！", "")]
                    item = queue.pop(0) if len(queue) > 1 else queue[0]
                    data, message, log = item(body) if callable(item) else item
                    with tool.log_file.open("a", encoding="utf-8") as f:
                        f.write(log)
                    reply = {"message": message, "data": data}
                raw = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/settings":
                    raw = json.dumps({"cookie": tool.cookie, "browser_info": None}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                tool.gets.append(self.path)
                tool.headers = dict(self.headers)
                status, body, declared = tool.files.get(self.path, (404, b"", None))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body) if declared is None else declared))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def paths(self):
        return [p for p, _ in self.posts]


@pytest.fixture
def tool(tmp_path):
    t = FakeTool(tmp_path)
    yield t
    t.server.shutdown()
    t.server.server_close()


class Counting(Throttle):
    def __init__(self):
        super().__init__(0, 0, sleep=lambda s: None)
        self.waits = 0

    def wait(self):
        self.waits += 1
        return super().wait()


def make(tool, tmp_path, cookie=LOGIN, log=True):
    tool.cookie = cookie
    return DouyinCollector(Client(tool.url, Counting(), tool.log_dir if log else None))


OK = "获取数据成功！"


# ---------- 客户端 ----------

def test_tool_not_running_says_how_to_start_it(tmp_path):
    client = Client("http://127.0.0.1:9", Throttle(0, 0))
    with pytest.raises(ToolMissing, match="docs/抖音.md"):
        client.call("/douyin/detail", {"detail_id": VID}, "detail")


def test_empty_session_value_is_not_a_login(tool, tmp_path):
    assert not make(tool, tmp_path, cookie={"ttwid": "t", "sessionid": ""}).client.logged_in


@pytest.mark.parametrize("cookie", [LOGIN, {"ttwid": "t", "sessionid_ss": "s"}])
def test_login_lives_in_the_tool_and_never_passes_through_us(tool, tmp_path, cookie):
    tool.routes["/douyin/detail"] = [(aweme(), OK, "")]
    c = make(tool, tmp_path, cookie=cookie)
    assert c.client.logged_in
    c.fetch(VID)
    c.fetch(VID)
    assert tool.paths() == ["/douyin/detail", "/douyin/detail"]  # 不去改它的配置
    assert tool.posts[0][1] == {"detail_id": VID, "source": True}  # 请求里不带登录信息


def test_without_login_a_guest_identity_is_fetched_once(tool, tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(Client, "_guest_cookie", lambda self: asked.append(1) or "ttwid=guest")
    tool.routes["/douyin/detail"] = [(aweme(), OK, "")]
    c = make(tool, tmp_path, cookie="")
    assert not c.client.logged_in
    c.fetch(VID)
    c.fetch(VID)
    assert asked == [1] and tool.paths() == ["/douyin/detail"] * 2
    assert c.throttle.waits == 1  # 要到游客身份后、发第一个请求前要等
    assert tool.posts[0][1]["cookie"] == "ttwid=guest"


def test_only_this_calls_log_lines_are_read(tool, tmp_path):
    tool.log_file.write_text("Response Code: 403\n", encoding="utf-8")  # 以前的请求留下的
    tool.routes["/douyin/detail"] = [(None, "获取数据失败！", GONE)]
    with pytest.raises(ItemUnavailable):
        make(tool, tmp_path).fetch(VID)


def test_without_log_dir_failures_are_plain_failures(tool, tmp_path):
    tool.routes["/douyin/detail"] = [(None, "获取数据失败！", FORCED_LOGIN)]
    with pytest.raises(CollectError, match="log_dir"):
        make(tool, tmp_path, log=False).fetch(VID)


# ---------- 采集动作 ----------

def test_listing_and_search_need_login_and_ask_nothing_without_it(tool, tmp_path):
    c = make(tool, tmp_path, cookie="")
    with pytest.raises(LoginRequired, match="docs/抖音.md"):
        c.refs_for_creator(SEC)
    with pytest.raises(LoginRequired):
        c.refs_for_topic("考研数学", 10)
    assert tool.posts == []


def test_creator_listing_is_reused_so_fetch_makes_no_second_request(tool, tmp_path):
    tool.routes["/douyin/account"] = [([aweme("1" * 19), aweme("2" * 19), aweme("1" * 19)], OK, "")]
    c = make(tool, tmp_path)
    refs = c.refs_for_creator(f"https://www.douyin.com/user/{SEC}")
    assert refs == [douyin.video_url("1" * 19), douyin.video_url("2" * 19)]
    assert tool.posts[0] == ("/douyin/account", {"sec_user_id": SEC, "tab": "post",
                                                  "source": True})
    assert c.fetch(refs[0]).video.video_id == "1" * 19
    assert tool.paths() == ["/douyin/account"]
    tool.routes["/douyin/detail"] = [(aweme("1" * 19), OK, "")]
    c.fetch(refs[0])  # 第二次要的是新数据（比如刷新），这时才去请求
    assert tool.paths()[-1] == "/douyin/detail"


def test_creator_given_as_share_link_is_expanded_first(tool, tmp_path):
    tool.routes["/douyin/share"] = [(f"https://www.douyin.com/user/{SEC}", "")]
    tool.routes["/douyin/account"] = [([aweme()], OK, "")]
    c = make(tool, tmp_path)
    assert c.refs_for_creator("https://v.douyin.com/iAbCdEf/") == [douyin.video_url(VID)]
    assert c.throttle.waits == 1  # 展开和拉列表是两次请求，中间要等
    with pytest.raises(ValueError):
        c.refs_for_creator("老王")


def test_half_a_listing_from_an_expired_login_is_not_taken_as_the_whole(tool, tmp_path):
    tool.routes["/douyin/account"] = [
        ([aweme()], OK, "[WARNING]:  配置文件 cookie 参数未登录，数据获取已提前结束\n")]
    with pytest.raises(LoginRequired, match="失效"):
        make(tool, tmp_path).refs_for_creator(SEC)


@pytest.mark.parametrize("path, run, late_log, kind", [
    ("/douyin/account", lambda c: c.refs_for_creator(SEC), "Response Code: 403\n", RiskControl),
    ("/douyin/search/video", lambda c: c.refs_for_topic("数学", 30), EMPTY_BODY, RiskControl),
    ("/douyin/account", lambda c: c.refs_for_creator(SEC), "[ERROR]: 请求超时\n", CollectError),
    ("/douyin/comment", lambda c: c.comments(douyin.normalize_video(aweme()), 50),
     "...verify_center...\n", RiskControl),
])
def test_pages_fetched_before_trouble_are_not_passed_off_as_success(
    tool, tmp_path, path, run, late_log, kind
):
    first_page = [{"cid": "1", "text": "好", "reply_id": "0", **aweme()}]
    tool.routes[path] = [(first_page, OK, "Response Code: 200\n" + late_log)]
    with pytest.raises(kind):
        run(make(tool, tmp_path))


def test_comments_cut_short_by_a_network_error_are_kept(tool, tmp_path):
    items = [{"cid": "1", "text": "好", "reply_id": "0"}]
    tool.routes["/douyin/comment"] = [(items, OK, "Response Code: 200\n[ERROR]: 请求超时\n")]
    assert len(make(tool, tmp_path).comments(douyin.normalize_video(aweme()), 50)) == 1


def test_search_asks_for_enough_pages_and_trims_to_the_limit(tool, tmp_path):
    cards = [{"aweme_info": aweme(str(n) * 19)} for n in range(1, 8)]
    tool.routes["/douyin/search/video"] = [(cards, OK, "")]
    c = make(tool, tmp_path)
    assert len(c.refs_for_topic("考研数学", 5)) == 5
    body = tool.posts[-1][1]
    assert (body["keyword"], body["pages"], body["count"]) == ("考研数学", 1, 10)
    c.refs_for_topic("考研数学", 25)
    assert tool.posts[-1][1]["pages"] == 3
    tool.routes["/douyin/search/video"] = [(None, "搜索结果为空！", "")]
    assert c.refs_for_topic("没人搜的词", 5) == []


def test_fetch_refuses_wrong_work_and_skips_what_cannot_be_collected(tool, tmp_path):
    c = make(tool, tmp_path)
    tool.routes["/douyin/detail"] = [(aweme("9" * 19), OK, "")]
    with pytest.raises(CollectError, match="不是这条"):
        c.fetch(VID)
    tool.routes["/douyin/detail"] = [(aweme(images=[{"uri": "x"}]), OK, "")]
    with pytest.raises(ItemUnavailable, match="图文"):
        c.fetch(VID)


def test_share_link_to_a_work_is_expanded(tool, tmp_path):
    tool.routes["/douyin/share"] = [(f"https://www.douyin.com/video/{VID}?x=1", "")]
    tool.routes["/douyin/detail"] = [(aweme(), OK, "")]
    c = make(tool, tmp_path)
    assert c.video_id_of("https://v.douyin.com/iAbCdEf/") is None
    assert c.fetch("https://v.douyin.com/iAbCdEf/").video.video_id == VID
    assert c.throttle.waits == 1  # 展开和取作品是两次请求，中间要等
    tool.routes["/douyin/share"] = [(f"https://www.douyin.com/user/{SEC}", "")]
    with pytest.raises(ItemUnavailable, match="不是一条作品"):
        c.fetch("https://v.douyin.com/someone/")


@pytest.mark.parametrize("log, kind", [
    # 展开短链遇到非2xx时，工具的日志是这个样子（不是「Response Code: 403」）
    ("[ERROR]:  响应码异常：HTTP Error 403: Forbidden\n", RiskControl),
    ("[ERROR]:  响应码异常：HTTP Error 429: Too Many Requests\n", RiskControl),
    ("[ERROR]:  请求超时：timed out\n", CollectError),
    ("[ERROR]:  响应码异常：HTTP Error 404: Not Found\n", ItemUnavailable),
    ("", CollectError),
])
def test_share_link_that_did_not_expand_is_judged_from_the_log(tool, tmp_path, log, kind):
    """展开失败时工具把短链原样还回来。被风控不能当成「这条不可用」跳过去接着请求。"""
    tool.routes["/douyin/share"] = [(None, log)]
    c = make(tool, tmp_path)
    with pytest.raises(kind):
        c.fetch("https://v.douyin.com/iAbCdEf/")
    with pytest.raises(kind):
        c.refs_for_creator("https://v.douyin.com/iAbCdEf/")
    assert tool.paths() == ["/douyin/share"] * 2  # 没有接着往下请求


def test_short_unrecognised_reply_is_not_mistaken_for_a_deleted_work(tool, tmp_path):
    tool.routes["/douyin/detail"] = [(None, "获取数据失败！", GONE + "[ERROR]:  数据解析失败\n")]
    with pytest.raises(CollectError):
        make(tool, tmp_path).fetch(VID)


def test_same_size_streams_prefer_h264():
    a = aweme()
    a["video"]["bit_rate"] = [
        {"format": "mp4", "is_h265": 1, "play_addr": {"data_size": 9, "url_list": ["http://x/265"]}},
        {"format": "mp4", "is_h265": 0, "play_addr": {"data_size": 9, "url_list": ["http://x/264"]}},
    ]
    assert douyin.pick_stream(a)["urls"] == ["http://x/264"]


def test_odd_shaped_search_cards_do_not_crash():
    items = [{"card_info": {"attached_info": "{...}"}}, {"aweme_mix_info": "x"},
             {"card_info": "x"}, {"aweme_info": {"aweme_id": "1"}}]
    assert [a["aweme_id"] for a in douyin.awemes_in_search(items)] == ["1"]


def test_comments_top_n_and_a_truly_empty_comment_area(tool, tmp_path):
    items = [{"cid": str(n), "text": f"评{n}", "reply_id": "0"} for n in range(60)]
    tool.routes["/douyin/comment"] = [(items, OK, "")]
    c = make(tool, tmp_path)
    video = douyin.normalize_video(aweme())
    assert len(c.comments(video, 50)) == 50
    body = tool.posts[-1][1]
    assert (body["detail_id"], body["pages"], body["count"], body["reply"]) == (VID, 3, 20, False)
    tool.routes["/douyin/comment"] = [(None, "获取数据失败！", f"[INFO]:  作品 {VID} 无评论\n")]
    assert c.comments(video, 50) == []
    tool.routes["/douyin/comment"] = [(None, "获取数据失败！", EMPTY_BODY)]
    with pytest.raises(RiskControl):
        c.comments(video, 50)


def test_comments_without_log_dir_only_trust_a_zero_count(tool, tmp_path):
    tool.routes["/douyin/comment"] = [(None, "获取数据失败！", "")]
    c = make(tool, tmp_path, log=False)
    video = douyin.normalize_video(aweme())
    with pytest.raises(CollectError):
        c.comments(video, 50)
    video.comments_count = 0
    assert c.comments(video, 50) == []


def with_urls(tool, *paths, expired=False):
    a = aweme()
    a["video"]["bit_rate"] = [{"format": "mp4", "is_h265": 0, "play_addr": {
        "data_size": 5, "url_list": [tool.url + p for p in paths]}}]
    if expired:
        a["video"]["cdn_url_expired"] = int(time.time()) - 5
    return a


def test_audio_downloads_with_referer_and_falls_back_to_the_next_node(tool, tmp_path):
    tool.files = {"/bad.mp4": (403, b"", None), "/ok.mp4": (200, b"video", None)}
    c = make(tool, tmp_path)
    video = douyin.normalize_video(with_urls(tool, "/bad.mp4", "/ok.mp4"))
    got = c.audio(video, tmp_path / "work")
    assert got.read_bytes() == b"video" and got.name == f"{VID}.mp4"
    assert tool.gets == ["/bad.mp4", "/ok.mp4"] and tool.posts == []
    assert c.throttle.waits == 1  # 换下一个下载节点前要等
    assert tool.headers["Referer"] == "https://www.douyin.com/"


def test_failed_or_cut_short_download_leaves_nothing_behind(tool, tmp_path):
    tool.files = {"/bad.mp4": (403, b"", None), "/short.mp4": (200, b"vid", 5000)}
    c = make(tool, tmp_path)
    video = douyin.normalize_video(with_urls(tool, "/bad.mp4", "/short.mp4"))
    with pytest.raises(CollectError, match="下载失败"):
        c.audio(video, tmp_path / "work")
    assert list((tmp_path / "work").iterdir()) == []


def test_expired_links_are_refreshed_before_downloading(tool, tmp_path):
    tool.files = {"/new.mp4": (200, b"fresh", None)}
    tool.routes["/douyin/detail"] = [(with_urls(tool, "/new.mp4"), OK, "")]
    c = make(tool, tmp_path)
    video = douyin.normalize_video(with_urls(tool, "/old.mp4", expired=True))
    assert c.audio(video, tmp_path / "work").read_bytes() == b"fresh"
    assert tool.gets == ["/new.mp4"] and tool.paths() == ["/douyin/detail"]
    assert c.throttle.waits == 1  # 重取地址和下载之间要等


def test_stop_request_ends_a_long_listing_wait_at_once(tool, tmp_path):
    def slow(body):
        time.sleep(3)
        return [aweme()], OK, ""

    tool.routes["/douyin/account"] = [slow]
    c = make(tool, tmp_path)
    threading.Timer(0.3, runner.request_stop).start()
    began = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        c.refs_for_creator(SEC)
    assert time.monotonic() - began < 1.5


# ---------- 接进整个流程 ----------

@pytest.fixture
def cfg(tmp_path, monkeypatch):
    def fake_convert(src: Path, dst: Path, delete_source=True):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        return dst

    monkeypatch.setattr(media, "to_speech_audio", fake_convert)
    return Config(data_dir=tmp_path / "data")


def collect(conn, cfg, collector, **kw):
    return pipeline.collect(conn, cfg, collector, collector.throttle, log=lambda m: None, **kw)


def test_whole_run_by_creator_then_rerun_asks_nothing(conn, cfg, tool, tmp_path):
    tool.files = {"/ok.mp4": (200, b"video", None)}
    works = [with_urls(tool, "/ok.mp4"), aweme("2" * 19, images=[{"uri": "x"}])]
    tool.routes["/douyin/account"] = [(works, OK, "")]
    tool.routes["/douyin/comment"] = [([{"cid": "1", "text": "好", "reply_id": "0"}], OK, "")]
    s = collect(conn, cfg, make(tool, tmp_path), creator=SEC)
    assert (s.found, s.new_videos, s.comments, s.audio, s.skipped, s.failed) == (2, 1, 1, 1, 1, 0)
    row = conn.execute("SELECT * FROM videos").fetchone()
    assert row["platform"] == "douyin" and row["favorites"] == 3947 and row["views"] is None
    assert conn.execute("SELECT name FROM creators").fetchone()[0] == "示例博主"
    assert (cfg.audio_dir / "douyin" / f"{VID}.mp3").read_bytes() == b"video"
    before = len(tool.posts)
    s2 = collect(conn, cfg, make(tool, tmp_path), creator=SEC)
    assert s2.new_videos == 0 and s2.audio == 0 and s2.comments == 0
    assert tool.paths()[before:] == ["/douyin/account"]  # 只重新拉了列表


def test_tool_going_away_stops_the_batch_without_marking_videos(conn, cfg, tmp_path):
    class Gone:
        platform = "douyin"

        def video_id_of(self, ref):
            return ref

        def fetch(self, ref):
            raise ToolMissing("连不上TikTokDownloader")

    s = pipeline.collect(conn, cfg, Gone(), Throttle(0, 0), videos=["1" * 19, "2" * 19],
                         log=lambda m: None)
    assert "连不上" in s.stopped_reason and s.failed == 0
    assert conn.execute("SELECT COUNT(*) FROM progress").fetchone()[0] == 0


def test_hashtags_reach_the_relevance_rules(conn):
    db.upsert_video(conn, douyin.normalize_video(aweme()))
    assert relevance._material(conn, "douyin", VID)["tags"] == ["示例话题"]


def test_guest_identity_request_shape(monkeypatch):
    seen = {}

    class Resp:
        class headers:  # noqa: N801
            @staticmethod
            def get_all(name):
                return ["x=1", "ttwid=abc; Path=/; HttpOnly"]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout):
        seen["url"], seen["method"] = req.full_url, req.get_method()
        return Resp()

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", fake_open)
    c = Client("http://x", Throttle(0, 0))
    assert c._guest_cookie() == "ttwid=abc"
    assert seen == {"url": client_mod.GUEST_URL, "method": "POST"}


# ---------- 要求过验证（2026-12-02实测） ----------

def _verify_header(info, name="x-vc-bdturing-parameters", quote="'"):
    value = base64.b64encode(json.dumps(info).encode()).decode().rstrip("=")
    return (f"[INFO]:  Response Code: 200\n[INFO]:  Response Headers: {{{quote}content-length"
            f"{quote}: {quote}563{quote}, {quote}{name}{quote}: {quote}{value}{quote}, "
            f"{quote}status_code{quote}: {quote}0{quote}, {quote}bd-tt-error-code{quote}: "
            f"{quote}0{quote}}}\n")


BDTURING = _verify_header({"code": "10000", "from": "shark_admin", "type": "verify",
                           "subtype": "semantic_reasoning", "region": "cn"})
PAGE_OK = ("[INFO]:  Response Code: 200\n[INFO]:  Response Headers: {'content-length': '21438', "
           "'status_code': '0', 'bd-tt-error-code': '0'}\n")


@pytest.mark.parametrize("log, kind, word", [
    (BDTURING, RiskControl, "semantic_reasoning"),
    (_verify_header({"subtype": "slide"}, "X-Vc-Bdturing-Parameters", '"'), RiskControl, "slide"),
    ("Response Headers: {'x-vc-bdturing-parameters': '@@not-base64@@'}", RiskControl, "验证码"),
    ("Response Headers: {'bdturing-verify': 'xyz'}", RiskControl, "验证码"),
    ("Response Headers: {'x-tt-verify-passport-decision': 'e30'}", RiskControl, "安全验证"),
    ("数据解析失败 {'status_code': 8}", LoginRequired, "失效"),
    ("数据解析失败 {'status_code': 10001, 'data': None}", RiskControl, "10001"),
    ("数据解析失败 {'search_nil_info': {'search_nil_item': 'hit_shark'}}", RiskControl,
     "search_nil_info"),
    ('数据解析失败 {"search_nil_info": {"search_nil_type": "verify_check"}}', RiskControl,
     "search_nil_info"),
])
def test_verification_and_body_codes_are_recognised(log, kind, word):
    e = trouble_in(log, True)
    assert type(e) is kind and word in str(e)
    assert "eyJ" not in str(e)  # 不把原始的base64值带进报错


@pytest.mark.parametrize("log", [
    PAGE_OK,
    "Response Headers: {'status_code': '8', 'x-tt-logid': '1'}",  # 响应头里的值带引号，不算
    "Response Headers: {'status_code': '10000'}",
    "数据解析失败 {'status_code': 80}",  # 80不是8
    "数据解析失败 {'aweme_status_code': 8, 'status_code_str': '2154'}",
    "Response Headers: {'x-vc-bdturing-parameters': ''}",  # 头在但没有值
    "{'search_nil_info': {'search_nil_type': 'empty_session'}}",
])
def test_lookalikes_are_not_trouble(log):
    assert trouble_in(log, True) is None


@pytest.mark.parametrize("log, word", [
    ("Response Headers: {'bdturing-verify': '{\"type\":\"verify\"}'}", "验证码"),  # 值里有双引号
    ("Response Headers: {'bdturing-verify': '\"quoted\"'}", "验证码"),  # 值以双引号开头
    ("Response Headers: {'x-vc-bdturing-parameters': '"
     + base64.urlsafe_b64encode(json.dumps({"subtype": "slide", "d": "??>>"}).encode()).decode()
     + "'}", "slide"),  # URL-safe的base64
    ("Response Code: 403\nSignature Not Found", "403"),
    ("数据解析失败 Sign Invalid", "Sign Invalid"),
    ("数据解析失败 Sign Expired", "Sign Expired"),
])
def test_other_verification_shapes_and_signature_rejections(log, word):
    e = trouble_in(log, True)
    assert isinstance(e, RiskControl) and word in str(e)


def test_listing_cut_short_by_a_network_error_says_interrupted_not_blocked(tool, tmp_path):
    first_page = [{"aweme_info": aweme("1" * 19)}]
    tool.routes["/douyin/search/video"] = [(first_page, OK, PAGE_OK + "[ERROR]: 请求超时\n")]
    with pytest.raises(CollectError, match="中途中断"):
        make(tool, tmp_path).refs_for_topic("贵州考公", 30)


def test_search_stopped_half_way_by_verification_is_not_taken_as_the_whole(tool, tmp_path):
    """第1页正常、第2页要求过验证码：不能当成只搜到10条，要整批停下并说清楚。"""
    first_page = [{"aweme_info": aweme(str(n) * 19)} for n in range(1, 10)] + [
        {"aweme_info": aweme("1" + "0" * 18)}]
    tool.routes["/douyin/search/video"] = [(first_page, OK, PAGE_OK + BDTURING)]
    with pytest.raises(RiskControl) as e:
        make(tool, tmp_path).refs_for_topic("贵州考公", 100)
    assert "semantic_reasoning" in str(e.value) and "10条" in str(e.value)


def test_search_blocked_on_the_first_page_is_not_an_empty_result(tool, tmp_path):
    tool.routes["/douyin/search/video"] = [(None, "搜索结果为空！", BDTURING)]
    with pytest.raises(RiskControl, match="验证码"):
        make(tool, tmp_path).refs_for_topic("贵州省考", 30)
    # 真的搜不到（日志里没有验证信号）仍然是空结果
    tool.routes["/douyin/search/video"] = [(None, "搜索结果为空！", PAGE_OK)]
    assert make(tool, tmp_path).refs_for_topic("没人搜的词", 30) == []

