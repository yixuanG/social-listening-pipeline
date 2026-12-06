"""小红书。浏览器用一个假的页面对象代替，不开真浏览器、不发请求。"""

import copy
import http.server
import json
import threading
import time
from pathlib import Path

import pytest

from social_listening_pipeline import db, media, pipeline, relevance
from social_listening_pipeline.config import Config
from social_listening_pipeline.errors import ItemUnavailable, LoginRequired, RiskControl
from social_listening_pipeline.platforms import xiaohongshu as xhs
from social_listening_pipeline.platforms.xiaohongshu.collector import (
    _PROMPT_TEXT,
    RISK_TEXT,
    SCROLL_WAIT,
    CollectError,
    PageText,
    XiaohongshuCollector,
    check_api,
    said_more,
)
from social_listening_pipeline.throttle import Throttle

SAMPLE = json.loads(
    (Path(__file__).parent / "fixtures/xiaohongshu/note_detail.json").read_text(encoding="utf-8")
)
NOTE = SAMPLE["note"]
VID = NOTE["noteId"]
UID = NOTE["user"]["userId"]


def entry(**note_changes):
    e = copy.deepcopy(SAMPLE)
    e["note"].update(note_changes)
    return e


# ---------- 转成统一格式 ----------

def test_real_sample_maps_to_the_shared_fields():
    v = xhs.normalize_video(NOTE)
    assert (v.platform, v.video_id) == ("xiaohongshu", VID)
    assert v.url == f"https://www.xiaohongshu.com/explore/{VID}"  # 规范地址不带会过期的凭证
    assert v.title == "示例标题｜一条视频笔记" and v.creator_id == UID
    assert v.published_at == 1792401917  # 原值是毫秒
    assert v.duration_seconds == pytest.approx(14.2)
    assert (v.likes, v.comments_count, v.favorites, v.shares) == (2607, 132, 2296, 1353)
    assert v.views is None
    c = xhs.normalize_creator(NOTE)
    assert (c.creator_id, c.name, c.followers) == (UID, "示例博主", None)
    page = {"interactions": [{"type": "follows", "count": "10+"},
                             {"type": "fans", "count": "1.2万"}]}
    assert xhs.normalize_creator(NOTE, page).followers == 12000
    assert xhs.tags_of(NOTE) == ["示例话题", "另一个话题"]


def test_title_falls_back_to_first_line_of_the_text():
    assert xhs.normalize_video({**NOTE, "title": ""}).title == "这是正文第一行"


@pytest.mark.parametrize("text, number", [
    ("2,607", 2607), ("132", 132), ("1.2万", 12000), ("10万+", 100000), ("1千+", 1000),
    ("3.5w", 35000), ("2k", 2000), (88, 88), ("", None), (None, None), ("赞", None), (True, None),
])
def test_counts_written_the_chinese_way(text, number):
    assert xhs.parse_count(text) == number


def test_smallest_stream_wins_whatever_the_bucket_is_called():
    note = copy.deepcopy(NOTE)
    note["video"]["media"]["stream"] = {
        "新名字": [{"masterUrl": "http://a/big.mp4", "size": 900, "duration": 5000}],
        "EF9": [{"masterUrl": "http://a/small.mp4", "backupUrls": ["http://b/small.mp4"],
                 "size": 300, "duration": 5000},
                {"masterUrl": "", "size": 1}],
        "空的": [],
    }
    s = xhs.pick_stream(note)
    assert s["urls"] == ["https://a/small.mp4", "https://b/small.mp4"] and s["size"] == 300
    note["video"]["media"]["stream"] = {}
    assert xhs.pick_stream(note) is None


def test_ids_and_tokens_are_read_from_links():
    f = xhs.video_id_from
    assert f(f"https://www.xiaohongshu.com/explore/{VID}?xsec_token=T&xsec_source=pc_feed") == VID
    assert f(f"https://www.rednote.com/discovery/item/{VID}") == VID
    assert f(f"https://www.xiaohongshu.com/user/profile/{UID}/{VID}") == VID
    assert f(VID) == VID
    assert f("https://xhslink.com/a/AbCdEf") is None
    assert f(f"https://www.xiaohongshu.com/user/profile/{UID}") is None  # 主页不是笔记
    assert xhs.user_id_from(f"https://www.xiaohongshu.com/user/profile/{UID}?x=1") == UID
    assert xhs.token_from(f"https://x/explore/{VID}?xsec_token=A%3D&xsec_source=pc_user") == (
        "A=", "pc_user")
    assert xhs.token_from(VID) == ("", "")


def test_download_link_expiry_is_read_from_the_address():
    assert xhs.links_expire_at(["https://c/x.mp4?sign=1&t=6B13B745"]) == 0x6B13B745
    assert xhs.links_expire_at(["https://c/x.mp4"]) is None


def test_comments_in_both_spellings_once_each():
    items = [
        {"id": "a", "content": "页面里的写法", "likeCount": "1,234", "createTime": 1792565302000,
         "userInfo": {"nickname": "甲"}},
        {"id": "b", "content": "接口里的写法", "like_count": "1.1万", "create_time": 1792565303000,
         "user_info": {"nickname": "乙"}},
        {"id": "a", "content": "重复"}, {"content": "没有编号"},
    ]
    got = xhs.normalize_comments(VID, items)
    assert [(c.comment_id, c.likes, c.published_at, c.author_name) for c in got] == [
        ("a", 1234, 1792565302, "甲"), ("b", 11000, 1792565303, "乙")]


def test_cards_of_both_shapes_keep_only_video_notes():
    a, b, c, d = ("a" * 24, "b" * 24, "c" * 24, "d" * 24)
    cards = [
        {"id": a, "xsecToken": "T1", "noteCard": {"type": "video"}},
        {"note_id": b, "xsec_token": "T2", "type": "video"},
        {"id": c, "model_type": "note", "note_card": {"type": "normal"}},  # 图文
        {"id": d, "model_type": "hot_query", "note_card": {"type": "video"}},  # 推荐词卡片
        {"id": "", "xsecToken": "T", "noteCard": {"type": "video"}},  # 没登录时编号是空的
        {"id": a, "noteCard": {"type": "video"}}, "乱的",
    ]
    assert xhs.card_refs(cards) == [(a, "T1"), (b, "T2")]


def test_same_note_seen_twice_keeps_its_place_and_whichever_token_came():
    """首屏给的卡片没带访问凭证、筛选后又给了带凭证的同一条：位置按先来的，凭证用后来的补上。"""
    a, b, n = "a" * 24, "b" * 24, "1" * 24
    cards = [
        {"id": a, "noteCard": {"type": "video"}},  # 页面里的形状，没带凭证
        {"id": b, "xsecToken": "TB", "noteCard": {"type": "video"}},
        {"id": a, "model_type": "note", "xsec_token": "TA", "note_card": {"type": "video"}},
        {"note_id": b, "xsec_token": "晚到的", "type": "video"},  # 已经有凭证的不换
        {"id": int(n), "noteCard": {"type": "video"}},  # 编号是数字还是文字，都是同一条
        {"note_id": n, "xsec_token": "TN", "type": "video"},
    ]
    assert xhs.card_refs(cards) == [(a, "TA"), (b, "TB"), (n, "TN")]
    c, page = make()
    page.sites["/search_result"] = {
        "state": {"search": cards[:1]},
        "api": [api("/v1/search/notes", {"items": cards[2:3], "has_more": False})],
    }
    page.sites[f"/explore/{a}"] = note_site(entry(noteId=a))
    assert c.refs_for_topic("贵州考公", 5) == [f"https://www.xiaohongshu.com/explore/{a}"]
    c.fetch(c.refs_for_topic("贵州考公", 5)[0])
    assert page.opened[-1].endswith(f"/explore/{a}?xsec_token=TA&xsec_source=pc_search")


# ---------- 假的浏览器页面 ----------

class FakePage:
    """按地址给页面内容。sites：地址里的一段文字 → 这个页面的样子。"""

    def __init__(self, origin="https://www.xiaohongshu.com", guest=False):
        self.origin = origin
        self.guest = guest
        self.sites: dict[str, dict] = {}
        self.opened: list[str] = []
        self.scrolls: list[str] = []
        self.now: dict = {}
        self._queue: list[dict] = []
        self.actions: list[str] = []
        self.asked: list[tuple[str, float]] = []  # 每次要接口响应时：(哪个接口, 最多等多久)

    def goto(self, url):
        self.opened.append(url)
        url = url.replace("https://www.xiaohongshu.com", self.origin)
        self.now = {"url": url, "state": {}, "text": "", "api": [], "on_scroll": []}
        for part, site in self.sites.items():
            if part in url:
                self.now.update(copy.deepcopy(site))
        home = url.endswith("/explore") and "url" not in self.sites.get("/explore", {})
        if home and not self.now["state"] and not self.now.get("bare"):
            self.now["api"] = [{"url": "x/api/sns/web/v2/user/me", "status": 200,
                                "json": {"data": {"guest": self.guest}}}]
        self._queue = list(self.now["api"])
        return self.now["url"]

    def url(self):
        return self.now["url"]

    def text(self):
        return self.now["text"]

    def eval_json(self, expression):
        state = self.now["state"]
        if "noteDetailMap" in expression:
            return state.get("note")
        if "userPageData" in expression:
            return state.get("user")
        if "s.search" in expression:
            return state.get("search")
        if "userInfo" in expression:
            return None if self.now.get("bare") else {"guest": self.guest}
        # 搜索页的「视频」筛选。filter：None=页面上没有筛选（默认），"no-panel"=面板没出来，
        # 一个接口响应列表=点上了，平台按筛选重新给的结果
        if "no-filter" in expression:
            self.actions.append("open-filter")
            self._queue += self.now.get("pending", [])  # 打开面板时混排那边刚回来的
            return "no-filter" if self.now.get("filter") is None else "opened"
        if "no-panel" in expression:
            self.actions.append("pick-video")
            f = self.now.get("filter")
            if isinstance(f, str):
                return f
            # late：点之前就发出、点之后才回来的混排结果；之后才是按筛选重新给的
            self._queue += self.now.get("late", []) + f
            return "clicked"
        if expression == _PROMPT_TEXT:  # 页面上显示着的字；user_text：其中用户写的那几块
            return {"page": self.now["text"], "skip": self.now.get("user_text", [])}
        raise AssertionError(expression)

    def responses(self, part, settle=0.5, wait=0.0):
        self.asked.append((part, wait))
        got = [r for r in self._queue if part in r["url"]]
        self._queue = [r for r in self._queue if all(r is not g for g in got)]
        return got

    def wait(self, seconds):
        self.actions.append(f"wait {seconds}")

    def scroll(self, selector="", pixels=1600):
        self.scrolls.append(selector)
        # 一轮里两种版式的评论区各滚一下，只有头一个真的能滚出东西
        if selector != ".comments-container" and self.now.get("late_on_scroll"):
            # 点筛选前发出、滚动时才回来的旧请求
            self._queue += self.now.pop("late_on_scroll")
        if selector != ".comments-container" and self.now["on_scroll"]:
            self._queue += self.now["on_scroll"].pop(0)
        return self.now.get("moves", True)


class Counting(Throttle):
    def __init__(self):
        super().__init__(0, 0, sleep=lambda s: None)
        self.waits = 0

    def wait(self):
        self.waits += 1
        return super().wait()


def make(page=None, **kw):
    page = page or FakePage(**kw)
    return XiaohongshuCollector(page, Counting()), page


def api(path, data, status=200, code=0):
    return {"url": f"https://edith.xiaohongshu.com/api/sns/web{path}", "status": status,
            "json": {"code": code, "data": data}}


def note_site(e=None, **more):
    return {"state": {"note": e if e is not None else entry()}, **more}


# ---------- 起步：落在哪个站、登录了没有 ----------

def test_start_learns_the_site_and_login_state_once():
    c, page = make(origin="https://www.rednote.com", guest=True)
    c.start()
    c.start()
    assert (c.origin, c.logged_in) == ("https://www.rednote.com", False)
    assert page.opened == ["https://www.xiaohongshu.com/explore"] and c.throttle.waits == 1
    assert make(guest=False)[0]._need_login("x") is None


def test_listing_and_search_refuse_without_login_before_touching_those_pages():
    c, page = make(guest=True)
    with pytest.raises(LoginRequired, match="cpipe login xiaohongshu"):
        c.refs_for_creator(UID)
    with pytest.raises(LoginRequired):
        c.refs_for_topic("考研数学", 10)
    assert len(page.opened) == 1


@pytest.mark.parametrize("site, kind", [
    ({"url": "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x"}, RiskControl),
    ({"url": "https://www.xiaohongshu.com/website-login?redirectPath=/website-login/captcha"},
     LoginRequired),
    ({"text": "请通过验证后继续访问", "bare": True}, RiskControl),  # 该有的数据一样都没有
    ({"text": "访问频繁，请稍后再试", "bare": True}, RiskControl),
])
def test_verification_and_login_pages_stop_everything(site, kind):
    c, page = make()
    page.sites["/explore"] = site
    with pytest.raises(kind):
        c.start()


@pytest.mark.parametrize("response, kind", [
    ({"status": 461, "json": None}, RiskControl),
    ({"status": 471, "json": {}}, RiskControl),
    ({"status": 200, "json": {"code": 300012}}, RiskControl),
    ({"status": 200, "json": {"code": 300013}}, RiskControl),
    ({"status": 200, "json": {"code": -100}}, LoginRequired),
])
def test_blocked_api_replies_are_recognised(response, kind):
    with pytest.raises(kind):
        check_api([{"status": 200, "json": {"code": 0}}, response])


@pytest.mark.parametrize("blocked, kind", [
    ({"status": 429, "json": None}, RiskControl),
    ({"status": 200, "json": {"code": -100}}, LoginRequired),
])
def test_ordinary_failure_cannot_mask_a_later_blocking_signal(blocked, kind):
    with pytest.raises(kind):
        check_api([{"status": 500, "json": {}}, blocked])


@pytest.mark.parametrize("response, word", [
    ({"status": 500, "json": {}}, "状态500"),
    ({"status": 0, "json": None}, "状态0"),  # 请求没发成
    ({"status": 200, "json": None}, "读不出来"),
    ({"status": 200, "json": {"success": False, "code": 300014, "msg": "别的错"}}, "300014"),
])
def test_failed_api_replies_are_errors_not_empty_results(response, word):
    with pytest.raises(CollectError, match=word):
        check_api([response])
    with pytest.raises(LoginRequired):
        check_api([{"status": 401, "json": None}])
    check_api([{"status": 200, "json": {"code": 0, "success": True, "data": {}}}])


def test_guest_being_told_to_log_in_by_one_api_is_not_a_failure():
    """实测：没登录时打开公开笔记，评论接口有时回「无登录信息」（-101），笔记本身照样能读。"""
    no_login = {"url": "x/api/sns/web/v2/comment/page", "status": 200,
                "json": {"code": -101, "success": False, "msg": "无登录信息，或登录信息为空"}}
    assert check_api([no_login], logged_in=False) == []
    with pytest.raises(LoginRequired):
        check_api([no_login], logged_in=True)  # 登录着却被这么说：登录失效了
    c, page = make(guest=True)
    page.sites[f"/explore/{VID}"] = note_site(api=[no_login])
    video = c.fetch(VID).video
    assert len(c.comments(video, 50)) == 3  # 页面自带的那几条还在


def test_ordinary_words_in_a_note_are_not_mistaken_for_verification():
    """正文、评论里写「滑块」「安全验证」「访问频繁」是常事，数据正常时不能因此停批。"""
    words = "教你做拖动滑块组件，顺便讲讲安全验证和访问频繁怎么处理，请通过验证"
    c, page = make()
    page.sites["/explore"] = {"text": words}
    page.sites[f"/explore/{VID}"] = note_site(
        text=words, on_scroll=[more_comments(0, 5, True), more_comments(5, 5, False)])
    video = c.fetch(VID).video
    assert len(c.comments(video, 50)) == 13
    page.sites[f"/user/profile/{UID}"] = {"text": words, "state": {"user": {"page": {}, "notes": [[
        {"id": "a" * 24, "xsecToken": "T", "noteCard": {"type": "video"}}]]}}}
    assert len(c.refs_for_creator(UID)) == 1


# ---------- 单条笔记 ----------

def test_fetch_opens_the_note_with_its_token_and_keeps_the_token_in_raw():
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site()
    f = c.fetch(f"https://www.xiaohongshu.com/explore/{VID}?xsec_token=A%3D&xsec_source=pc_share")
    assert page.opened[-1] == (
        f"https://www.xiaohongshu.com/explore/{VID}?xsec_token=A%3D&xsec_source=pc_share")
    assert f.video.video_id == VID and f.creator.name == "示例博主"
    assert (f.video.raw["_xsec_token"], f.video.raw["_xsec_source"]) == ("A=", "pc_share")
    assert "xsec_token" not in f.video.url


def test_on_the_overseas_site_the_note_path_is_different():
    c, page = make(origin="https://www.rednote.com", guest=True)
    page.sites[f"/discovery/item/{VID}"] = note_site()
    assert c.fetch(VID).video.video_id == VID
    assert page.opened[-1] == f"https://www.rednote.com/discovery/item/{VID}"


def test_share_short_link_is_followed_by_the_browser():
    c, page = make()
    page.sites["xhslink.com"] = note_site(
        url=f"https://www.xiaohongshu.com/explore/{VID}?xsec_token=S&xsec_source=app_share")
    assert c.video_id_of("https://xhslink.com/a/AbCd") is None
    f = c.fetch("https://xhslink.com/a/AbCd")
    assert f.video.video_id == VID and f.video.raw["_xsec_token"] == "S"
    page.sites["xhslink.com"] = {"url": "https://www.xiaohongshu.com/explore"}
    with pytest.raises(ItemUnavailable, match="不是一条笔记"):
        c.fetch("https://xhslink.com/a/Gone")


@pytest.mark.parametrize("site, ref, kind, word", [
    (note_site(entry(type="normal")), VID, ItemUnavailable, "图文"),
    ({"text": "当前笔记暂时无法浏览"}, VID, CollectError, "复制链接"),
    ({"text": "当前笔记暂时无法浏览"}, f"https://x/explore/{VID}?xsec_token=T", ItemUnavailable,
     "打不开"),
    ({"url": "https://www.xiaohongshu.com/404/sec_abc"}, VID, CollectError, "复制链接"),
    ({"text": "你访问的笔记不存在"}, VID, ItemUnavailable, "删除"),
    ({"text": "别的什么页面"}, VID, CollectError, "没有找到"),
    ({"text": "安全验证"}, VID, RiskControl, "安全验证"),
])
def test_notes_that_cannot_be_read_are_sorted_by_why(site, ref, kind, word):
    c, page = make()
    page.sites[f"/explore/{VID}"] = site
    with pytest.raises(kind, match=word):
        c.fetch(ref)


def test_note_without_any_stream_is_skipped():
    e = entry()
    e["note"]["video"]["media"]["stream"] = {}
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site(e)
    with pytest.raises(ItemUnavailable, match="视频地址"):
        c.fetch(VID)


# ---------- 评论 ----------

def more_comments(start, n, has_more):
    items = [{"id": f"c{i}", "content": f"评{i}", "like_count": "1"}
             for i in range(start, start + n)]
    return [api("/v2/comment/page", {"comments": items, "has_more": has_more})]


def test_comments_reuse_the_open_page_and_scroll_its_comment_area_for_more():
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site(
        on_scroll=[more_comments(0, 20, True), more_comments(20, 20, True),
                   more_comments(40, 20, True)])
    video = c.fetch(VID).video
    opened = len(page.opened)
    got = c.comments(video, 40)
    assert len(got) == 40 and got[0].text == "示例评论1"  # 页面自带的3条在最前
    assert len(page.opened) == opened  # 没有重新打开页面
    assert page.scrolls == [".note-scroller", ".comments-container"] * 2  # 够了就不再滚
    assert c.throttle.waits >= 3


def test_comments_stop_when_there_are_no_more_or_scrolling_brings_nothing():
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site(on_scroll=[more_comments(0, 5, False)])
    assert len(c.comments(c.fetch(VID).video, 50)) == 8
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site()  # 说还有，但滚不出来（没登录时就是这样）
    assert len(c.comments(c.fetch(VID).video, 50)) == 3
    assert len(page.scrolls) == 3 * 2  # 试3次，每次两种版式的评论区都滚一下


def test_comments_after_a_restart_reopen_the_note_with_the_saved_token():
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site()
    video = xhs.normalize_video({**NOTE, "_xsec_token": "OLD", "_xsec_source": "pc_user"})
    e = entry()
    e["comments"]["hasMore"] = False
    page.sites[f"/explore/{VID}"] = note_site(e)
    assert len(c.comments(video, 50)) == 3
    assert page.opened[-1].endswith(f"/explore/{VID}?xsec_token=OLD&xsec_source=pc_user")


def test_risk_control_while_scrolling_comments_stops_everything():
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site(
        on_scroll=[[api("/v2/comment/page", None, status=461)]])
    video = c.fetch(VID).video
    with pytest.raises(RiskControl):
        c.comments(video, 50)


def test_first_comments_arriving_by_api_are_not_lost():
    e = entry()
    e["comments"] = {"list": [], "hasMore": False}
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site(e, api=more_comments(0, 4, False))
    assert len(c.comments(c.fetch(VID).video, 50)) == 4 and page.scrolls == []


# ---------- 博主、搜索 ----------

def cards(ids, kind="video"):
    return [{"note_id": i, "type": kind, "xsec_token": f"T-{i[:2]}"} for i in ids]


def test_creator_listing_scrolls_to_the_end_and_remembers_tokens():
    a, b, d = "a" * 24, "b" * 24, "d" * 24
    c, page = make()
    page.sites[f"/user/profile/{UID}"] = {
        "state": {"user": {
            "page": {"interactions": [{"type": "fans", "count": "3万"}]},
            "notes": [[{"id": a, "xsecToken": "T-aa", "noteCard": {"type": "video"}}]]}},
        "on_scroll": [[api("/v1/user_posted", {"notes": cards([b]) + cards(["c" * 24], "normal"),
                                               "has_more": True})],
                      [api("/v1/user_posted", {"notes": cards([d]), "has_more": False})]],
    }
    refs = c.refs_for_creator(f"https://www.xiaohongshu.com/user/profile/{UID}?xsec_token=U")
    assert refs == [f"https://www.xiaohongshu.com/explore/{x}" for x in (a, b, d)]
    assert "xsec_token=U" in page.opened[-1] and len(page.scrolls) == 2
    # 取单条时用上刚拿到的凭证，博主的粉丝数也带上
    page.sites[f"/explore/{a}"] = note_site(entry(noteId=a))
    f = c.fetch(refs[0])
    assert page.opened[-1].endswith(f"/explore/{a}?xsec_token=T-aa&xsec_source=pc_user")
    assert f.creator.followers == 30000
    with pytest.raises(ValueError):
        c.refs_for_creator("老王")


def test_search_scrolls_until_enough_videos_and_trims():
    ids = [f"{n:024x}" for n in range(1, 9)]
    c, page = make()
    page.sites["/search_result"] = {
        "state": {"search": [{"id": ids[0], "xsecToken": "T", "modelType": "note",
                              "noteCard": {"type": "video"}}]},
        "on_scroll": [[api("/v1/search/notes", {"items": [
            {"id": i, "model_type": "note", "xsec_token": "T", "note_card": {"type": "video"}}
            for i in ids[1:4]] + [{"id": "9" * 24, "model_type": "note",
                                   "note_card": {"type": "normal"}}], "has_more": True})],
            [api("/v1/search/notes", {"items": [
                {"id": i, "model_type": "note", "xsec_token": "T", "note_card": {"type": "video"}}
                for i in ids[4:]], "has_more": True})]],
    }
    refs = c.refs_for_topic("考研 数学", 3)
    assert len(refs) == 3 and len(page.scrolls) == 1
    assert "keyword=%E8%80%83%E7%A0%94%20%E6%95%B0%E5%AD%A6" in page.opened[-1]


@pytest.mark.parametrize("second, kind", [
    ([api("/v1/user_posted", None, status=500)], CollectError),
    ([api("/v1/user_posted", None, status=401)], LoginRequired),
    ([api("/v1/user_posted", {"notes": []}, code=300014)], CollectError),
    ([], CollectError),  # 平台说过还有更多，却再也滚不出来
])
def test_listing_that_breaks_off_midway_is_an_error_not_a_short_list(second, kind):
    c, page = make()
    page.sites[f"/user/profile/{UID}"] = {
        "state": {"user": {"page": {}, "notes": [[]]}},
        "on_scroll": [[api("/v1/user_posted", {"notes": cards(["a" * 24]), "has_more": True})],
                      second],
    }
    with pytest.raises(kind):
        c.refs_for_creator(UID)


def test_verification_page_appearing_while_scrolling_stops_everything():
    c, page = make()
    page.sites[f"/user/profile/{UID}"] = {
        "state": {"user": {"page": {}, "notes": [[]]}},
        "on_scroll": [[api("/v1/user_posted", {"notes": cards(["a" * 24]), "has_more": True})]],
    }
    real = page.scroll

    def scroll_then_bounce(selector="", pixels=1600):
        real(selector, pixels)
        if len(page.scrolls) == 2:
            page.now["url"] = "https://www.xiaohongshu.com/website-login/captcha?x=1"

    page.scroll = scroll_then_bounce
    with pytest.raises(RiskControl):
        c.refs_for_creator(UID)


def test_few_notes_all_on_the_first_screen_is_a_complete_list():
    c, page = make()
    page.sites[f"/user/profile/{UID}"] = {"state": {"user": {"page": {}, "notes": [[
        {"id": "a" * 24, "xsecToken": "T", "noteCard": {"type": "video"}}]]}}}
    assert len(c.refs_for_creator(UID)) == 1  # 平台从没说还有更多：滚不出新的就是到底了


def test_search_with_few_results_does_not_scroll_for_nothing():
    c, page = make()
    page.sites["/search_result"] = {"api": [api("/v1/search/notes", {"items": [
        {"id": "a" * 24, "model_type": "note", "xsec_token": "T", "note_card": {"type": "video"}}],
        "has_more": False})]}
    assert len(c.refs_for_topic("冷门词", 50)) == 1 and page.scrolls == []


def test_blocked_comment_reply_on_opening_a_note_stops_everything():
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site(api=[api("/v2/comment/page", None, status=461)])
    with pytest.raises(RiskControl):
        c.fetch(VID)


def test_token_the_page_itself_carries_is_kept_when_the_link_had_none():
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site()
    assert c.fetch(VID).video.raw["_xsec_token"] == "TOKEN_NOTE"


def test_listing_cut_short_by_risk_control_is_not_taken_as_complete():
    c, page = make()
    page.sites[f"/user/profile/{UID}"] = {
        "state": {"user": {"page": {}, "notes": [[]]}},
        "on_scroll": [[api("/v1/user_posted", {"notes": cards(["a" * 24]), "has_more": True})],
                      [api("/v1/user_posted", None, code=300013)]],
    }
    with pytest.raises(RiskControl):
        c.refs_for_creator(UID)


# ---------- 音频 ----------

class Files:
    def __init__(self):
        self.gets: list[str] = []
        self.files: dict[str, bytes] = {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.gets.append(self.path)
                outer.referer = self.headers.get("Referer")
                body = outer.files.get(self.path.split("?")[0])
                self.send_response(200 if body is not None else 403)
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                self.wfile.write(body or b"")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def files(monkeypatch):
    f = Files()
    # 真实地址是https的；测试里的假服务器只有http，不做这一步替换
    monkeypatch.setattr(xhs, "pick_stream", _plain_pick)
    monkeypatch.setattr(
        "social_listening_pipeline.platforms.xiaohongshu.collector.pick_stream", _plain_pick
    )
    yield f
    f.server.shutdown()
    f.server.server_close()


def _plain_pick(note):
    items = [i for group in note["video"]["media"]["stream"].values() for i in group]
    if not items:
        return None
    best = min(items, key=lambda i: i["size"])
    return {"urls": [best["masterUrl"], *best.get("backupUrls", [])], "size": best["size"],
            "duration_ms": best.get("duration")}


def with_stream(*urls, **note_changes):
    e = entry(**note_changes)
    e["note"]["video"]["media"]["stream"] = {
        "X": [{"masterUrl": urls[0], "backupUrls": list(urls[1:]), "size": 5, "duration": 1000}]}
    return e


def test_audio_downloads_the_file_and_falls_back_to_the_backup_address(files, tmp_path):
    files.files = {"/ok.mp4": b"video"}
    c, page = make()
    video = xhs.normalize_video(with_stream(files.url + "/bad.mp4", files.url + "/ok.mp4")["note"])
    got = c.audio(video, tmp_path / "work")
    assert got.read_bytes() == b"video" and got.name == f"{VID}.mp4"
    assert files.gets == ["/bad.mp4", "/ok.mp4"] and page.opened == []
    assert files.referer == "https://www.xiaohongshu.com/" and c.throttle.waits == 1


def test_expired_address_is_refreshed_by_reopening_the_note(files, tmp_path):
    files.files = {"/new.mp4": b"fresh"}
    old = with_stream(f"{files.url}/old.mp4?t={int(time.time()) - 10:X}",
                      _xsec_token="TK", _xsec_source="pc_user")["note"]
    c, page = make()
    page.sites[f"/explore/{VID}"] = note_site(with_stream(files.url + "/new.mp4"))
    assert c.audio(xhs.normalize_video(old), tmp_path / "work").read_bytes() == b"fresh"
    assert files.gets == ["/new.mp4"] and "xsec_token=TK" in page.opened[-1]


def test_failed_download_leaves_nothing_behind(files, tmp_path):
    c, _ = make()
    video = xhs.normalize_video(with_stream(files.url + "/bad.mp4")["note"])
    with pytest.raises(Exception, match="下载失败"):
        c.audio(video, tmp_path / "work")
    assert list((tmp_path / "work").iterdir()) == []


# ---------- 接进整个流程 ----------

def test_whole_run_through_the_pipeline(conn, tmp_path, monkeypatch, files):
    def fake_convert(src, dst, delete_source=True):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        return dst

    monkeypatch.setattr(media, "to_speech_audio", fake_convert)
    files.files = {"/ok.mp4": b"video"}
    a, b = "a" * 24, "b" * 24
    c, page = make()
    page.sites[f"/user/profile/{UID}"] = {"state": {"user": {"page": {}, "notes": [[
        {"id": a, "xsecToken": "T", "noteCard": {"type": "video"}},
        {"id": b, "xsecToken": "T", "noteCard": {"type": "video"}}]]}}}
    e = with_stream(files.url + "/ok.mp4", noteId=a)
    e["comments"]["hasMore"] = False
    page.sites[f"/explore/{a}"] = note_site(e)
    page.sites[f"/explore/{b}"] = {"text": "你访问的笔记不存在"}
    cfg = Config(data_dir=tmp_path / "data")
    s = pipeline.collect(conn, cfg, c, c.throttle, creator=UID, log=lambda m: None)
    assert (s.found, s.new_videos, s.comments, s.audio, s.skipped, s.failed) == (2, 1, 3, 1, 1, 0)
    row = conn.execute("SELECT * FROM videos").fetchone()
    assert row["platform"] == "xiaohongshu" and row["likes"] == 2607
    assert json.loads(row["raw_json"])["_xsec_token"] == "T"
    assert (cfg.audio_dir / "xiaohongshu" / f"{a}.mp3").read_bytes() == b"video"
    assert relevance._material(conn, "xiaohongshu", a)["tags"] == ["示例话题", "另一个话题"]
    assert "正文第一行" in relevance._material(conn, "xiaohongshu", a)["description"]
    assert db.counts(conn)["comments"] == 3


# ---------- 命令行：怎么退出都要把浏览器关掉 ----------

class FakeBrowser:
    def __init__(self, page):
        self.page = page
        self.closed = 0

    def close(self):
        self.closed += 1


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    from social_listening_pipeline import browser

    config = tmp_path / "config.toml"
    config.write_text(
        f'data_dir = "{(tmp_path / "data").as_posix()}"\n[limits]\ndelay_min_seconds = 0\n'
        "delay_max_seconds = 0\n", encoding="utf-8",
    )
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(config))
    page = FakePage()
    opened = FakeBrowser(page)
    monkeypatch.setattr(browser, "find_browser", lambda path="": "浏览器")
    monkeypatch.setattr(browser, "launch", lambda *a, **kw: opened)
    return page, opened


@pytest.mark.parametrize("site, code", [
    ({"text": "你访问的笔记不存在"}, 0),  # 正常跑完（这条被跳过）
    ({"url": "https://www.xiaohongshu.com/website-login/captcha"}, 3),  # 被要求验证，提前停
])
def test_collect_closes_the_browser_however_it_ends(cli_env, site, code, capsys):
    from social_listening_pipeline import cli

    page, opened = cli_env
    page.sites[f"/explore/{VID}"] = site
    assert cli.main(["collect", "xiaohongshu", "--video", VID]) == code
    assert opened.closed == 1


def test_partial_search_exits_with_an_error_without_fetching_any_notes(cli_env, capsys):
    from social_listening_pipeline import cli

    page, opened = cli_env
    page.sites["/search_result"] = {"state": {"search": cards([VID])}}
    assert cli.main(["collect", "xiaohongshu", "--topic", "贵州考公", "--limit", "2"]) == 1
    out = capsys.readouterr()
    assert "没有取全" in out.err and "找到" not in out.out
    assert len(page.opened) == 2 and opened.closed == 1  # 只开首页和搜索页，没采半份列表


def test_collect_reports_a_closed_window_without_a_traceback(cli_env, capsys):
    from social_listening_pipeline import browser, cli

    page, opened = cli_env

    def gone(url):
        raise browser.BrowserError("和浏览器的连接断了（窗口被关掉了？）")

    page.goto = gone
    assert cli.main(["collect", "xiaohongshu", "--creator", UID]) == 1
    assert "窗口被关掉" in capsys.readouterr().err and opened.closed == 1


def test_login_says_whether_it_worked_and_closes_the_window(cli_env, monkeypatch, capsys):
    from social_listening_pipeline import cli

    page, opened = cli_env
    monkeypatch.setattr("builtins.input", lambda: "")
    page.guest = True
    assert cli.main(["login", "xiaohongshu"]) == 1
    page.guest = False
    assert cli.main(["login", "xiaohongshu"]) == 0
    out = capsys.readouterr().out
    assert "还没有登录上" in out and "已登录" in out and opened.closed == 2


# ---------- 搜索：只要视频、不悄悄少给（2026-12-02实测问题） ----------

def search_cards(ids, kind="video"):
    return [{"id": i, "model_type": "note", "xsec_token": "T", "note_card": {"type": kind}}
            for i in ids]


def test_search_switches_to_the_video_filter_when_it_can():
    v = [f"{n:024x}" for n in range(1, 6)]
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["9" * 24], "normal")
                                          + search_cards(v[:1]), "has_more": True})],
        "filter": [api("/v1/search/notes", {"items": search_cards(v[1:4]), "has_more": True})],
    }
    refs = c.refs_for_topic("贵州考公", 3)
    assert [r.rsplit("/", 1)[1] for r in refs] == v[:3]  # 首屏的视频和筛选后的都算，图文滤掉
    assert page.actions == ["open-filter", "wait 1.0", "pick-video"] and page.scrolls == []
    assert page.asked[-1] == ("/search/notes", 1.0)  # 点了之后等平台重新给结果


@pytest.mark.parametrize("filter_state", [None, "no-panel", "no-option"])
def test_search_falls_back_to_mixed_results_without_the_filter(filter_state):
    v = [f"{n:024x}" for n in range(1, 4)]
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(v[:1]), "has_more": True})],
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(v[1:]), "has_more": True})]],
        "filter": filter_state,
    }
    assert len(c.refs_for_topic("贵州考公", 3)) == 3 and len(page.scrolls) == 1


def test_search_does_not_open_filter_when_first_screen_already_has_enough():
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
    }
    assert len(c.refs_for_topic("贵州考公", 1)) == 1
    assert page.actions == page.scrolls == []


@pytest.mark.parametrize("from_state", [False, True])
def test_search_with_cards_but_no_confirmed_end_does_not_return_a_short_list(from_state):
    c, page = make()
    cards = search_cards(["a" * 24])
    page.sites["/search_result"] = ({"state": {"search": cards}} if from_state else {
        "api": [api("/v1/search/notes", {"items": cards})],
    })
    with pytest.raises(CollectError, match="没有取全"):
        c.refs_for_topic("贵州考公", 20)


def test_search_reaching_the_requested_count_on_the_final_scroll_succeeds(monkeypatch):
    monkeypatch.setattr("social_listening_pipeline.platforms.xiaohongshu.collector.MAX_SCROLLS", 1)
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(["b" * 24]),
                                                "has_more": True})]],
    }
    assert len(c.refs_for_topic("贵州考公", 2)) == 2


@pytest.mark.parametrize("moves, word", [(False, "页面滚不动"), (True, "没有新的结果")])
def test_search_that_cannot_go_on_although_more_was_promised_is_an_error(moves, word):
    """以前会悄悄返回首屏那几条（14:09「贵州考公」要100条只给了1条）。"""
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "moves": moves,
    }
    with pytest.raises(CollectError, match=word):
        c.refs_for_topic("贵州考公", 100)


@pytest.mark.parametrize("text, kind", [
    ("搜索次数已达今日上限", RiskControl),
    ("今日搜索次数已达上限", RiskControl),
    ("当前搜索次数已达到上限，明天再来", RiskControl),
    ("Security Verification", RiskControl),
    ("登录后查看搜索结果", LoginRequired),
])
def test_search_stuck_on_a_blocking_page_says_why(text, kind):
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "text": text,
    }
    with pytest.raises(kind):
        c.refs_for_topic("贵州考公", 100)
    assert len(page.scrolls) == 1  # 一次没有新数据，就检查同页提示，不继续滚动


def test_search_page_with_nothing_at_all_is_not_an_empty_result():
    c, page = make()
    page.sites["/search_result"] = {}
    with pytest.raises(CollectError, match="没有读到结果"):
        c.refs_for_topic("贵州考公", 20)
    page.sites["/search_result"] = {"text": "登录后查看搜索结果"}
    with pytest.raises(LoginRequired):
        c.refs_for_topic("贵州考公", 20)


def test_search_the_platform_says_is_empty_is_empty():
    c, page = make()
    page.sites["/search_result"] = {"api": [api("/v1/search/notes", {"items": [],
                                                                     "has_more": False})]}
    assert c.refs_for_topic("没人搜的词", 20) == [] and page.actions == []


def test_verification_jump_with_cached_cards_stops_before_touching_the_filter():
    c, page = make()
    page.sites["/search_result"] = {"state": {"search": search_cards(["a" * 24])},
                                    "filter": "no-panel"}
    real = page.responses

    def with_jump(part, settle=0.5, wait=0.0):
        if part == "/search/notes":
            page.now["url"] = "https://www.xiaohongshu.com/website-login/captcha?x=1"
        return real(part, settle, wait)

    page.responses = with_jump
    with pytest.raises(RiskControl):
        c.refs_for_topic("贵州考公", 2)
    assert page.actions == page.scrolls == []


def test_verification_page_that_appears_late_is_caught_while_waiting():
    c, page = make()
    page.sites["/search_result"] = {}
    real = page.responses

    def late_bounce(part, settle=0.5, wait=0.0):
        page.now["url"] = "https://www.xiaohongshu.com/website-login/captcha?x=1"
        return real(part)

    page.responses = late_bounce
    with pytest.raises(RiskControl):
        c.refs_for_topic("贵州考公", 20)


@pytest.mark.parametrize("response, kind", [
    ({"status": 406, "json": {}}, RiskControl),
    ({"status": 200, "json": {"code": 300017}}, RiskControl),
    ({"status": 200, "json": {"code": 300031}}, RiskControl),
    ({"status": 200, "json": {"code": -1, "msg": "搜索次数已达今日上限"}}, RiskControl),
    ({"status": 461, "json": None, "verify": "102"}, RiskControl),
    ({"status": 200, "json": {"code": 0, "data": {}}, "verify": "102"}, RiskControl),
    ({"status": 200, "json": {"code": -1, "msg": "参数错误"}}, CollectError),
    ({"status": 200, "json": {"code": -1, "msg": "系统异常，请稍后再试"}}, CollectError),
    ({"status": 200, "json": {"code": -1, "msg": "账号异常"}}, RiskControl),
])
def test_more_kinds_of_blocked_replies_are_recognised(response, kind):
    with pytest.raises(kind):
        check_api([{"url": "x", **response}])


def test_inner_note_type_decides_even_if_the_card_has_its_own_type():
    from social_listening_pipeline.platforms.xiaohongshu import card_refs

    card = {"id": "a" * 24, "type": "note", "note_card": {"type": "video"}}
    assert card_refs([card]) == [("a" * 24, "")]


def test_filter_clicked_but_no_new_results_still_honours_more_is_coming():
    """点上了却没等到新结果：平台说过的「还有更多」照样作数，滚不出来就报错，不悄悄少给。"""
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": [],
    }
    with pytest.raises(CollectError):
        c.refs_for_topic("贵州考公", 20)
    page.sites["/search_result"]["on_scroll"] = [[api("/v1/search/notes", {
        "items": search_cards(["b" * 24]), "has_more": False})]]
    assert len(c.refs_for_topic("贵州考公", 20)) == 2


def test_late_mixed_reply_arriving_after_the_click_is_not_taken_as_the_filtered_one():
    c, page = make()
    page.sites["/search_result"] = {
        "state": {"search": [{"id": "a" * 24, "xsecToken": "T", "modelType": "note",
                              "noteCard": {"type": "video"}}]},
        "late": [api("/v1/search/notes", {"items": [], "has_more": False})],  # 混排迟到的
        "filter": [],
    }
    refs = c.refs_for_topic("贵州考公", 20)
    assert [r.rsplit("/", 1)[1] for r in refs] == ["a" * 24]  # 已有的那条没被它清掉


def test_first_reply_with_no_items_but_more_coming_scrolls_on():
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": [], "has_more": True})],
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(["a" * 24]),
                                                "has_more": False})]],
    }
    assert len(c.refs_for_topic("贵州考公", 20)) == 1 and len(page.scrolls) == 1


def test_verification_jump_arriving_together_with_results_is_caught():
    c, page = make()
    page.sites["/search_result"] = {"api": [api("/v1/search/notes", {
        "items": search_cards(["a" * 24]), "has_more": False})]}
    real = page.responses

    def with_jump(part, settle=0.5, wait=0.0):
        got = real(part, settle, wait)
        if got and part == "/search/notes":
            page.now["url"] = "https://www.xiaohongshu.com/website-login/captcha?x=1"
        return got

    page.responses = with_jump
    with pytest.raises(RiskControl):
        c.refs_for_topic("贵州考公", 20)


def test_late_first_screen_restarts_the_gap_before_the_filter_click():
    from social_listening_pipeline.throttle import Throttle as RealThrottle

    page = FakePage()
    now, slept = [0.0], []

    def sleep(s):
        slept.append(s)
        now[0] += s

    c = XiaohongshuCollector(page, RealThrottle(2, 2, sleep=sleep, clock=lambda: now[0]))
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": "no-panel",
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(["b" * 24]),
                                                "has_more": False})]],
    }
    real = page.responses

    def slow_first(part, settle=0.5, wait=0.0):
        got = real(part, settle, wait)
        if got and part == "/search/notes":
            now[0] += 1.4  # 首屏结果在打开页面后1.4秒才回来
        return got

    page.responses = slow_first
    slept.clear()
    c.refs_for_topic("贵州考公", 20)
    assert slept and slept[1] == pytest.approx(2)  # 点筛选前从结果回来时算起，等满2秒


def test_comment_scrolling_does_not_wait_longer_than_before():
    c, page = make()
    waits = []
    real = page.responses

    def noting(part, settle=0.5, wait=0.0):
        waits.append((part, wait))
        return real(part, settle, wait)

    page.responses = noting
    page.sites[f"/explore/{VID}"] = note_site(api=[api("/v2/comment/page", {
        "comments": [], "has_more": True})])
    c.comments(c.fetch(f"https://www.xiaohongshu.com/explore/{VID}").video, 50)
    assert all(w == 0.0 for p, w in waits if "comment" in p)


def test_filter_that_leaves_no_videos_is_an_empty_result():
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["9" * 24], "normal"),
                                          "has_more": True})],
        "filter": [api("/v1/search/notes", {"items": [], "has_more": False})],
    }
    assert c.refs_for_topic("贵州考公", 20) == [] and page.scrolls == []


def test_rare_word_with_everything_on_the_first_screen_neither_filters_nor_scrolls():
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24, "b" * 24]),
                                          "has_more": False})],
        "filter": [api("/v1/search/notes", {"items": [], "has_more": False})],
    }
    assert len(c.refs_for_topic("冷门词", 50)) == 2
    assert page.actions == [] and page.scrolls == []


def test_request_time_is_recorded_only_after_the_filtered_results_arrive():
    """记早了，接下来的第一次滚动就不会隔开。"""
    page = FakePage()
    order = page.actions

    class Marking(Counting):
        def mark(self):
            order.append("mark")
            super().mark()

    c = XiaohongshuCollector(page, Marking())
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": [api("/v1/search/notes", {"items": search_cards(["b" * 24, "c" * 24]),
                                            "has_more": True})],
    }
    real = page.responses

    def noting(part, settle=0.5, wait=0.0):
        got = real(part, settle, wait)
        if got and "pick-video" in order:
            order.append("filtered results")
        return got

    page.responses = noting
    c.refs_for_topic("贵州考公", 2)
    tail = order[order.index("pick-video"):]
    assert tail.index("filtered results") < tail.index("mark")


def test_page_swapped_for_a_verification_page_mid_filter_is_risk_control():
    from social_listening_pipeline.browser import BrowserError

    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": "no-panel",
    }
    real = page.eval_json

    def bounce(expression):
        if "no-panel" in expression:
            page.now["url"] = "https://www.xiaohongshu.com/website-login/captcha?x=1"
            raise BrowserError("页面里的脚本出错：Execution context was destroyed")
        return real(expression)

    page.eval_json = bounce
    with pytest.raises(RiskControl):
        c.refs_for_topic("贵州考公", 20)


def test_verification_page_reached_during_the_last_wait_is_still_caught():
    from social_listening_pipeline.platforms.xiaohongshu import collector as mod

    c, page = make()
    page.sites["/search_result"] = {}
    real, calls = page.responses, []

    def late(part, settle=0.5, wait=0.0):
        if part == "/search/notes":
            calls.append(part)
        if len(calls) == mod.SEARCH_READY_POLLS:  # 最后一轮等待时才跳过去
            page.now["url"] = "https://www.xiaohongshu.com/website-login/captcha?x=1"
        return real(part)

    page.responses = late
    with pytest.raises(RiskControl):
        c.refs_for_topic("贵州考公", 20)


def test_verification_jump_arriving_together_with_filtered_results_is_caught():
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": [api("/v1/search/notes", {"items": search_cards(["b" * 24]),
                                            "has_more": False})],
    }
    real = page.responses

    def with_jump(part, settle=0.5, wait=0.0):
        got = real(part, settle, wait)
        if got and "pick-video" in page.actions:  # 筛选后的结果到了，同时页面跳去了验证页
            page.now["url"] = "https://www.xiaohongshu.com/website-login/captcha?x=1"
        return got

    page.responses = with_jump
    with pytest.raises(RiskControl):
        c.refs_for_topic("贵州考公", 20)


def test_results_from_before_and_after_the_filter_are_all_kept_once_each():
    """不分辨哪批是筛选前的：都是这个词的结果，全收下；重复的只算一次。"""
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "pending": [api("/v1/search/notes", {"items": search_cards(["f" * 24])})],  # 点之前回来的
        "late": [api("/v1/search/notes", {"items": search_cards(["d" * 24]), "has_more": True})],
        "filter": [api("/v1/search/notes", {"items": search_cards(["a" * 24, "b" * 24]),
                                            "has_more": True})],
        "late_on_scroll": [api("/v1/search/notes", {"items": search_cards(["e" * 24])})],
        "on_scroll": [[], [api("/v1/search/notes", {"items": search_cards(["c" * 24]),
                                                    "has_more": False})]],
    }
    refs = c.refs_for_topic("贵州考公", 9)
    assert [r.rsplit("/", 1)[1][0] for r in refs] == ["a", "f", "d", "b", "e", "c"]
    assert page.asked[-2:] == [("/search/notes", SCROLL_WAIT)] * 2  # 滚动后等接口


def test_click_that_does_not_filter_cannot_wipe_what_was_already_found():
    """点了「视频」却没触发筛选，随后回来一个混排请求说「没有了」、不带卡片：
    首屏已经拿到的视频还在，不会变成空结果。"""
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24, "b" * 24]),
                                          "has_more": True})],
        "filter": [api("/v1/search/notes", {"items": [], "has_more": False})],
    }
    refs = c.refs_for_topic("贵州考公", 20)
    assert [r.rsplit("/", 1)[1] for r in refs] == ["a" * 24, "b" * 24] and page.scrolls == []


def test_search_without_the_filter_waits_for_the_reply_while_scrolling():
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(["b" * 24]),
                                                "has_more": False})]],
    }
    assert len(c.refs_for_topic("贵州考公", 5)) == 2
    assert page.asked[-1] == ("/search/notes", SCROLL_WAIT)


def _mixed_up(order):
    both = [api("/v1/search/notes", {"items": search_cards(["b" * 24]), "has_more": False}),
            api("/v1/search/notes", {"items": search_cards(["c" * 24]), "has_more": True})]
    return both[::order]


@pytest.mark.parametrize("order", [1, -1])
def test_replies_arriving_together_that_disagree_do_not_end_the_listing(order):
    """同一批里一个说到底了、一个说还有：都收下，接着滚去确认，不让「到底了」抢先收场。"""
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "on_scroll": [_mixed_up(order),
                      [api("/v1/search/notes", {"items": search_cards(["d" * 24]),
                                                "has_more": False})]],
    }
    assert len(c.refs_for_topic("贵州考公", 9)) == 4 and len(page.scrolls) == 2
    page.sites["/search_result"]["on_scroll"] = [_mixed_up(order)]
    with pytest.raises(CollectError, match="没有取全"):  # 确认不了就报错，不把三条当全部
        c.refs_for_topic("贵州考公", 9)


@pytest.mark.parametrize("order", [1, -1])
def test_stale_mixed_reply_saying_the_end_cannot_cut_the_filtered_search_short(order):
    """首屏A、还有更多；点筛选后同一批里回来两个：混排的旧请求（空的、到底了）和
    筛选的新请求（B、还有更多）。下一次滚动取得到C，不能停在A、B。"""
    c, page = make()
    stale = api("/v1/search/notes", {"items": [], "has_more": False})
    fresh = api("/v1/search/notes", {"items": search_cards(["b" * 24]), "has_more": True})
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": [stale, fresh][::order],
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(["c" * 24]),
                                                "has_more": False})]],
    }
    refs = c.refs_for_topic("贵州考公", 9)
    assert [r.rsplit("/", 1)[1][0] for r in refs] == ["a", "b", "c"] and len(page.scrolls) == 1


def _old(reply):
    return {**reply, "superseded": True}  # 浏览器说：页面后来又往这个接口发了新请求


def test_end_of_list_from_a_request_the_page_has_moved_on_from_does_not_count():
    """旧请求说的「到底了」单独回来时（新请求的结果还在路上、或早已收下）也不作数。"""
    end = _old(api("/v1/search/notes", {"items": [], "has_more": False}))
    fresh = api("/v1/search/notes", {"items": search_cards(["b" * 24]), "has_more": True})
    last = api("/v1/search/notes", {"items": search_cards(["c" * 24]), "has_more": False})
    first = api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})
    # 点了之后旧的先到：接着等新的
    c, page = make()
    page.sites["/search_result"] = {"api": [first], "late": [end], "filter": [],
                                    "on_scroll": [[last]]}
    real, polls = page.responses, []

    def slow(part, settle=0.5, wait=0.0):
        if "pick-video" in page.actions and not page.scrolls:
            polls.append(1)
            if len(polls) == 2:
                page._queue.append(fresh)
        return real(part, settle, wait)

    page.responses = slow
    refs = c.refs_for_topic("贵州考公", 9)
    assert [r.rsplit("/", 1)[1][0] for r in refs] == ["a", "b", "c"] and len(polls) == 2
    # 新的先到、旧的滚动时才到，这一下还没滚出东西：再滚
    c, page = make()
    page.sites["/search_result"] = {"api": [first], "filter": [fresh], "late_on_scroll": [end],
                                    "on_scroll": [[], [last]]}
    refs = c.refs_for_topic("贵州考公", 9)
    assert [r.rsplit("/", 1)[1][0] for r in refs] == ["a", "b", "c"] and len(page.scrolls) == 2


def test_what_a_batch_of_replies_says_about_more():
    def r(more, old=False):
        reply = api("/v1/search/notes", {"items": []} if more is None else {"has_more": more})
        return _old(reply) if old else reply

    assert said_more([]) is None and said_more([r(None)]) is None
    assert said_more([r(False)]) is False and said_more([r(True)]) is True
    assert said_more([r(False), r(True)]) is True and said_more([r(True), r(False)]) is True
    assert said_more([r(False, old=True)]) is None  # 上一轮的「到底了」不作数
    assert said_more([r(True, old=True)]) is True  # 上一轮的「还有更多」仍是一句承诺
    assert said_more([r(False, old=True), r(True)]) is True
    # 连着翻了两页、一起回来：前一页说还有、最新一页说到底了，就是到底了
    assert said_more([r(True, old=True), r(False)]) is False
    assert said_more([r(False), r(True, old=True)]) is False


def test_late_mixed_reply_without_has_more_keeps_the_promise_of_more():
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "pending": [api("/v1/search/notes", {"items": search_cards(["b" * 24])})],  # 没写has_more
        "filter": [],
    }
    with pytest.raises(CollectError):  # 平台说过还有更多，滚不出来就不能当成全部
        c.refs_for_topic("贵州考公", 20)


def _jump_on_last_filter_wait(page):
    from social_listening_pipeline.platforms.xiaohongshu import collector as mod

    real, waits = page.responses, []

    def late(part, settle=0.5, wait=0.0):
        if "pick-video" in page.actions:
            waits.append(1)
            if len(waits) == mod.SEARCH_READY_POLLS:
                page.now["url"] = "https://www.xiaohongshu.com/website-login/captcha?x=1"
        return real(part, settle, wait)

    page.responses = late


def test_jump_during_the_last_filter_wait_is_caught_by_the_filter_step():
    """筛选这一步自己就要发现：不靠后面的步骤兜底。"""
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": [],
    }
    _jump_on_last_filter_wait(page)
    with pytest.raises(RiskControl):
        c._need_login("x")
        c._go(f"{c.origin}/search_result?keyword=x")
        c._only_videos()


def test_late_risk_reply_from_before_the_filter_still_stops_everything():
    """筛选后只要新请求的数据，但旧请求带回来的风控照样要认。"""
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "late": [api("/v1/search/notes", None, status=429)],
        "filter": [api("/v1/search/notes", {"items": search_cards(["b" * 24]),
                                            "has_more": True})],
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(["c" * 24]),
                                                "has_more": False})]],
    }
    with pytest.raises(RiskControl):
        c.refs_for_topic("贵州考公", 5)


def test_late_risk_reply_arriving_while_scrolling_after_the_filter_stops_everything():
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": [api("/v1/search/notes", {"items": search_cards(["b" * 24]),
                                            "has_more": True})],
        "late_on_scroll": [api("/v1/search/notes", None, status=429)],
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(["c" * 24]),
                                                "has_more": False})]],
    }
    with pytest.raises(RiskControl):
        c.refs_for_topic("贵州考公", 5)


# ---------- 点了筛选之后：被新请求顶掉的旧请求不算失败，别的照旧 ----------

# 页面换了筛选条件：自己把上一个请求取消了（canceled），改发了新的（superseded）
CANCELED = {"url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes", "status": 0,
            "json": None, "canceled": True, "superseded": True}
# 只是被取消、后面没有新请求：页面自己等超时了（实测AbortSignal.timeout报的也是canceled）
TIMED_OUT = {k: v for k, v in CANCELED.items() if k != "superseded"}
FAILED = {"url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes", "status": 500,
          "json": None}
FILTERED = [api("/v1/search/notes", {"items": search_cards(["b" * 24]), "has_more": True})]


def filtered_site(**more):
    return {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "filter": FILTERED,
        "on_scroll": [[api("/v1/search/notes", {"items": search_cards(["c" * 24]),
                                                "has_more": False})]],
        **more,
    }


# 取消的那个什么时候回来：点的时候、滚动时。筛选结果回没回来（没回来就是接着按混排翻）都一样
@pytest.mark.parametrize("when", ["late", "late_on_scroll"])
@pytest.mark.parametrize("filtered", [FILTERED, []])
def test_request_the_page_canceled_after_the_click_does_not_break_the_search(when, filtered):
    c, page = make()
    page.sites["/search_result"] = filtered_site(filter=filtered, **{when: [CANCELED]})
    refs = c.refs_for_topic("贵州考公", 5)
    assert [r.rsplit("/", 1)[1][0] for r in refs] == (["a", "b", "c"] if filtered else ["a", "c"])


@pytest.mark.parametrize("when", ["late", "late_on_scroll"])
@pytest.mark.parametrize("filtered", [FILTERED, []])
@pytest.mark.parametrize("bad, word", [
    (FAILED, "状态500"),
    ({**FAILED, "status": 0}, "状态0"),  # 没发成，但不是页面自己取消的
    ({**FAILED, "status": 200}, "读不出来"),
    (TIMED_OUT, "状态0"),  # 取消了，但没有新请求顶上来：是超时，不是换了查询条件
    ({**FAILED, "status": 0, "superseded": True}, "状态0"),  # 后面有新请求，但它是自己断的
    ({**CANCELED, "status": 500}, "状态500"),  # 收到500之后才中止的：还是500
    ({**TIMED_OUT, "status": 502}, "状态502"),
])
def test_request_that_really_failed_after_the_click_is_still_an_error(when, filtered, bad, word):
    c, page = make()
    page.sites["/search_result"] = filtered_site(filter=filtered, **{when: [bad]})
    with pytest.raises(CollectError, match=word):
        c.refs_for_topic("贵州考公", 5)


@pytest.mark.parametrize("when", ["late", "late_on_scroll"])
@pytest.mark.parametrize("reply, kind", [
    (api("/v1/search/notes", None, status=429), RiskControl),
    ({**CANCELED, "status": 429}, RiskControl),  # 收到429之后才被取消的
    ({**FAILED, "status": 461, "verify": "102"}, RiskControl),
    (api("/v1/search/notes", None, code=300011), RiskControl),
    ({**FAILED, "status": 200, "json": {"code": -1, "msg": "搜索次数已达今日上限"}}, RiskControl),
    (api("/v1/search/notes", None, code=-100), LoginRequired),
])
def test_reply_saying_blocked_stops_the_search_whenever_it_arrives(when, reply, kind):
    c, page = make()
    page.sites["/search_result"] = filtered_site(**{when: [reply]})
    with pytest.raises(kind):
        c.refs_for_topic("贵州考公", 5)


@pytest.mark.parametrize("filter_state", [None, "no-panel", "no-option"])
def test_canceled_request_without_any_click_is_a_failure_as_before(filter_state):
    c, page = make()
    page.sites["/search_result"] = filtered_site(filter=filter_state, late_on_scroll=[CANCELED])
    with pytest.raises(CollectError, match="状态0"):
        c.refs_for_topic("贵州考公", 5)


def test_canceled_reply_alone_does_not_end_the_wait_for_filtered_results():
    """点了之后先回来一个被取消的旧请求，筛选结果下一轮才到：要接着等，等到了再往下走。"""
    c, page = make()
    page.sites["/search_result"] = filtered_site(filter=[], late=[CANCELED])
    real, polls = page.responses, []

    def slow(part, settle=0.5, wait=0.0):
        if "pick-video" in page.actions and not page.scrolls:
            polls.append(1)
            if len(polls) == 2:
                page._queue += FILTERED
        return real(part, settle, wait)

    page.responses = slow
    refs = c.refs_for_topic("贵州考公", 2)
    assert [r.rsplit("/", 1)[1][0] for r in refs] == ["a", "b"]
    assert len(polls) == 2 and page.scrolls == []


def test_skipping_canceled_requests_is_opt_in_and_never_hides_a_blocking_signal():
    with pytest.raises(CollectError, match="状态0"):
        check_api([CANCELED])  # 别处照旧：请求没发成不能当成没有数据
    assert check_api([CANCELED], skip_replaced=True) == []
    assert check_api([{**CANCELED, "status": 200}], skip_replaced=True) == []  # 响应头到了才被顶掉
    with pytest.raises(RiskControl):
        check_api([{**CANCELED, "verify": "102"}], skip_replaced=True)
    with pytest.raises(CollectError, match="状态500"):
        check_api([FAILED], skip_replaced=True)
    with pytest.raises(CollectError, match="状态0"):
        check_api([TIMED_OUT], skip_replaced=True)  # 光有「取消」不够
    with pytest.raises(CollectError, match="状态500"):
        check_api([{**CANCELED, "status": 500}], skip_replaced=True)  # HTTP报错先认


# ---------- 页面提示：平台写的才算，用户写的不算 ----------

def test_page_text_counts_a_word_only_when_the_platform_wrote_it():
    card = "官网安全验证步骤，滑块怎么过"
    assert PageText({"page": f"筛选\n{card}", "skip": [card]}).first(RISK_TEXT) is None
    both = PageText({"page": f"访问频繁，请稍后再试\n{card}\n访问频繁怎么办", "skip": [
        card, "访问频繁怎么办"]})
    assert both.first(RISK_TEXT) == "访问频繁" and not both.has("安全验证")
    assert PageText({"page": "Security\u00a0Verification", "skip": []}).has("Security Verification")
    assert PageText(None).first(RISK_TEXT) is None  # 页面脚本什么都没给


def test_words_users_wrote_on_a_stuck_page_are_not_taken_for_a_block():
    """搜索卡住时，卡片标题里的「安全验证」不算风控；卡片外面平台写了才算。"""
    card = "官网安全验证步骤，滑块怎么过"
    c, page = make()
    page.sites["/search_result"] = {
        "api": [api("/v1/search/notes", {"items": search_cards(["a" * 24]), "has_more": True})],
        "text": f"筛选\n{card}", "user_text": [card],
    }
    with pytest.raises(CollectError, match="没有新的结果"):
        c.refs_for_topic("贵州考公", 100)
    page.sites["/search_result"]["text"] += "\n请通过验证"
    with pytest.raises(RiskControl, match="请通过验证"):
        c.refs_for_topic("贵州考公", 100)


def test_deleted_note_is_told_by_the_platforms_words_not_by_a_comment():
    c, page = make()
    comment = "评论里说笔记不存在"
    page.sites[f"/explore/{VID}"] = {"text": comment, "user_text": [comment]}
    with pytest.raises(CollectError, match="没有找到"):
        c.fetch(f"https://www.xiaohongshu.com/explore/{VID}?xsec_token=T")
    page.sites[f"/explore/{VID}"]["text"] += "\n笔记不存在"
    with pytest.raises(ItemUnavailable):
        c.fetch(f"https://www.xiaohongshu.com/explore/{VID}?xsec_token=T")
