"""小红书的采集动作。由pipeline.py按步骤调用。

小红书的接口签名变得快，这里不自己请求接口，而是开一个真实的浏览器窗口照常浏览：
读页面里自带的数据，读页面自己发出的接口响应。浏览器由social_listening_pipeline.browser驱动。
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlparse

from ...download import fetch_file
from ...errors import ItemUnavailable, LoginRequired, RiskControl
from ...models import Comment, Video
from ...pipeline import Fetched
from ...throttle import Throttle
from . import (
    HOME,
    PLATFORM,
    card_refs,
    get,
    is_video,
    links_expire_at,
    normalize_comments,
    normalize_creator,
    normalize_video,
    pick_stream,
    token_from,
    user_id_from,
    video_id_from,
)

HOW_TO_LOGIN = "请运行 cpipe login xiaohongshu，在打开的窗口里用小号登录。"
RISK_STATUS = {403, 429, 461, 471}
RISK_CODES = {300011, 300012, 300013, 300015}  # 账号异常、网络异常、访问频繁、环境异常
LOGIN_CODES = {-100}  # 登录已过期
NEED_LOGIN_CODES = {-101}  # 无登录信息：这一项要登录才给
RISK_TEXT = ("请通过验证", "访问频繁", "安全验证", "滑块", "操作频繁")
GONE_TEXT = ("笔记不存在", "已被删除", "已删除", "内容不存在", "违规", "仅作者可见", "私密笔记")
NO_ACCESS_TEXT = ("暂时无法浏览",)
MAX_SCROLLS = 300
IDLE_SCROLLS = 3
EXPIRY_MARGIN = 120
COMMENT_BOXES = (".note-scroller", ".comments-container")  # 不同版式下评论区在哪一层

# 页面内嵌的数据包在一层代理里，有的字段还多包一层；un()把那一层剥掉
_STATE = "(() => {{ const s = window.__INITIAL_STATE__ || {{}};" \
         " const un = v => (v && v.value !== undefined) ? v.value" \
         " : ((v && v._value !== undefined) ? v._value : v); return {expr}; }})()"


class CollectError(Exception):
    """没法归类的失败。记为failed，下次运行会重试。"""


class PageLike(Protocol):
    def goto(self, url: str) -> str: ...
    def url(self) -> str: ...
    def eval_json(self, expression: str) -> Any: ...
    def text(self) -> str: ...
    def responses(self, part: str) -> list[dict[str, Any]]: ...
    def scroll(self, selector: str = "", pixels: int = 1600) -> None: ...


def check_api(responses: list[dict[str, Any]], logged_in: bool = True) -> list[dict[str, Any]]:
    """页面自己发的接口请求有没有被拦、有没有失败。有就抛出，不让调用方把缺了的当成没有。

    返回可以放心用的那些响应。没登录时，有的接口会回「无登录信息」（实测代码-101）：
    这不是出错，只是这一项游客看不到，把它滤掉；已登录时收到它说明登录失效了。
    """
    usable = []
    for r in responses:
        status, body = r.get("status"), r.get("json")
        code = body.get("code") if isinstance(body, dict) else None
        if status in RISK_STATUS or code in RISK_CODES:
            raise RiskControl(f"小红书风控：接口返回{status}，代码{code}")
        if code in NEED_LOGIN_CODES and not logged_in:
            continue
        if status == 401 or code in LOGIN_CODES or code in NEED_LOGIN_CODES:
            raise LoginRequired(f"小红书登录已过期。{HOW_TO_LOGIN}")
        if not isinstance(status, int) or status == 0 or status >= 400:
            raise CollectError(f"小红书接口请求失败（状态{status}）")
        if not isinstance(body, dict):
            raise CollectError("小红书接口的回应读不出来")
        if body.get("success") is False or code not in (None, 0):
            raise CollectError(f"小红书接口报错：代码{code} {str(body.get('msg') or '')[:60]}")
        usable.append(r)
    return usable


class XiaohongshuCollector:
    platform = PLATFORM

    def __init__(self, page: PageLike, throttle: Throttle) -> None:
        self.page = page
        self.throttle = throttle
        self.origin = ""  # 实际落在哪个站：国内是xiaohongshu.com，海外出口会被转到rednote.com
        self.logged_in = False
        self._tokens: dict[str, tuple[str, str]] = {}  # 笔记编号 → (访问凭证, 来源)
        self._creators: dict[str, dict[str, Any]] = {}  # 博主编号 → 主页上的资料
        self._open_id = ""  # 浏览器里现在开着哪条笔记
        self._open_comments: dict[str, Any] = {}

    # ---- 页面上的通用动作 ----

    def _state(self, expr: str) -> Any:
        return self.page.eval_json(_STATE.format(expr=expr))

    def _check_page(self) -> None:
        """现在这个页面是不是验证页、登录页。只看地址，不看页面上的字。"""
        path = urlparse(self.page.url()).path
        if path.startswith("/website-login/captcha"):
            raise RiskControl("小红书要求验证（验证码页）。在浏览器窗口里过完验证，过一阵再运行")
        if path.startswith("/website-login"):
            raise LoginRequired(f"小红书要求登录。{HOW_TO_LOGIN}")

    def _check_blocked_text(self) -> str:
        """该有的数据没拿到时才调：看页面上是不是写着被拦了。返回页面文字供调用方接着判断。

        数据正常时不能查这些词：笔记正文、评论里出现「滑块」「安全验证」是常事。
        """
        text = self.page.text()
        for word in RISK_TEXT:
            if word in text:
                raise RiskControl(f"小红书风控：页面提示「{word}」")
        return text

    def _go(self, url: str) -> str:
        final = self.page.goto(url)
        self.throttle.mark()
        self._open_id = ""
        self._check_page()
        return final

    def start(self) -> None:
        """第一次用：打开首页，看落在哪个站、登录了没有。"""
        if self.origin:
            return
        final = self._go(f"{HOME}/explore")
        u = urlparse(final)
        self.origin = f"{u.scheme}://{u.netloc}"
        me = check_api(self.page.responses("/user/me"), logged_in=False)  # 这时还不知道登录没有
        guest = None
        for r in me:
            data = (r.get("json") or {}).get("data") or {}
            if "guest" in data:
                guest = bool(data["guest"])
        if guest is None:
            info = self._state("un(s.user && s.user.userInfo)")
            if not isinstance(info, dict):
                self._check_blocked_text()
                info = {}
            guest = bool(info.get("guest", True))
        self.logged_in = not guest
        self.throttle.wait()

    def _need_login(self, what: str) -> None:
        self.start()
        if not self.logged_in:
            raise LoginRequired(f"小红书{what}需要登录。{HOW_TO_LOGIN}")

    def _note_url(self, video_id: str, token: str, source: str) -> str:
        path = "/discovery/item/" if "rednote" in self.origin else "/explore/"
        url = f"{self.origin}{path}{video_id}"
        if token:
            url += f"?xsec_token={quote(token, safe='')}&xsec_source={source or 'pc_feed'}"
        return url

    def _scroll_for(self, part: str, selectors: tuple[str, ...], take, enough,
                    must_finish: bool, strict: bool | None = None) -> None:
        """一边往下滚一边收页面发出的接口响应，直到平台说没有更多了，或已经够了。

        must_finish：平台明确说过还有更多、却连着几次滚不出新的时，算不算失败。
        拉博主全部笔记时算（不能把半份列表当全部）；评论不算（没登录时本来就滚不出更多）。
        平台从没说过「还有更多」时（比如笔记很少、第一屏就全了），滚不出新的就是到底了；
        strict给了的话，滚的过程中平台一旦说了还有更多，must_finish就改成strict。
        """
        idle = 0
        for _ in range(MAX_SCROLLS):
            if enough():
                return
            if idle >= IDLE_SCROLLS:
                if must_finish:
                    self._check_blocked_text()
                    raise CollectError("平台说还有更多，但往下滚不出来，列表没有取全")
                return
            self.throttle.wait()
            for selector in selectors:
                self.page.scroll(selector)
            got = self.page.responses(part)
            self.throttle.mark()
            self._check_page()
            got = check_api(got, self.logged_in)
            for r in got:
                data = r["json"].get("data") or {}
                take(data)
                if data.get("has_more") is False:
                    return
                if data.get("has_more") is True and strict is not None:
                    must_finish = strict
            idle = 0 if got else idle + 1
        if must_finish:
            raise CollectError(f"滚了{MAX_SCROLLS}次还没到底，列表没有取全")

    # ---- 找出要采哪些视频 ----

    def refs_for_creator(self, creator: str) -> list[str]:
        """博主的全部视频笔记。creator是主页链接或24位的博主编号。"""
        self._need_login("拉博主的全部笔记")
        user_id = user_id_from(creator)
        if not user_id:
            raise ValueError(f"看不出博主编号：{creator}")
        token, source = token_from(creator)
        url = f"{self.origin}/user/profile/{user_id}"
        if token:
            url += f"?xsec_token={quote(token, safe='')}&xsec_source={source or 'pc_feed'}"
        self._go(url)
        state = self._state(
            "{page: un(s.user && s.user.userPageData), notes: un(s.user && s.user.notes)}"
        ) or {}
        if isinstance(state.get("page"), dict):
            self._creators[user_id] = state["page"]
        first = state.get("notes") or []
        cards = list(first[0] if first and isinstance(first[0], list) else first)
        more, told = self._take_first(
            "/user_posted", lambda d: cards.extend(d.get("notes") or []))
        if not cards and not isinstance(state.get("page"), dict):
            self._check_blocked_text()
            raise CollectError("博主主页上没有读到数据")
        if more:
            self._scroll_for("/user_posted", ("",),
                             lambda d: cards.extend(d.get("notes") or []),
                             lambda: False, must_finish=told, strict=True)
        return self._remember(card_refs(cards), "pc_user")

    def _take_first(self, part: str, take) -> tuple[bool, bool]:
        """页面刚打开时自己发的那一批接口响应。

        返回（可能还有更多，平台明确说了还有更多）。一个响应都没有时是（True, False）。
        """
        got = check_api(self.page.responses(part), self.logged_in)
        more, told = True, False
        for r in got:
            data = r["json"].get("data") or {}
            take(data)
            if data.get("has_more") is False:
                more, told = False, False
            elif data.get("has_more") is True:
                told = more
        return more, told

    def refs_for_topic(self, topic: str, limit: int) -> list[str]:
        """按关键词搜，只留视频笔记，取前limit条。

        不去点页面上的「视频」筛选（那个界面改得勤），而是照默认结果往下翻、把图文滤掉。
        """
        self._need_login("按关键词搜索")
        self._go(f"{self.origin}/search_result?keyword={quote(topic)}&source=web_explore_feed")
        cards = list(self._state("un(s.search && s.search.feeds)") or [])
        more, _ = self._take_first(
            "/search/notes", lambda d: cards.extend(d.get("items") or []))
        if not cards:
            self._check_blocked_text()
        if more:
            # 搜索不要求取到底：要的只是前limit条，滚不出更多就用已有的
            self._scroll_for(
                "/search/notes", ("",), lambda d: cards.extend(d.get("items") or []),
                lambda: len(card_refs(cards)) >= limit, must_finish=False,
            )
        return self._remember(card_refs(cards), "pc_search")[:limit]

    def _remember(self, refs: list[tuple[str, str]], source: str) -> list[str]:
        urls = []
        for note_id, token in refs:
            if token:
                self._tokens[note_id] = (token, source)
            urls.append(f"{HOME}/explore/{note_id}")
        return urls

    def video_id_of(self, ref: str) -> str | None:
        """不开页面就能从链接里看出笔记编号时返回它。分享短链看不出，返回None。"""
        return video_id_from(ref)

    # ---- 每条视频的三个动作 ----

    def _load(self, ref: str) -> dict[str, Any]:
        """打开一条笔记的页面，取回它的数据。之后浏览器就停在这条笔记上。"""
        self.start()
        video_id = video_id_from(ref)
        token, source = token_from(ref)
        if video_id and not token:
            token, source = self._tokens.get(video_id, ("", ""))
        if video_id:
            final = self._go(self._note_url(video_id, token, source))
        else:
            final = self._go(ref)  # 分享短链：让浏览器自己跳到笔记页
            video_id = video_id_from(final)
            token, source = token_from(final)
            if not video_id:
                raise ItemUnavailable("这个链接不是一条笔记")
        entry = self._state(
            f"((s.note && s.note.noteDetailMap) || {{}})[{video_id!r}] || null"
        )
        api = check_api(self.page.responses("/comment/page"), self.logged_in)
        note = (entry or {}).get("note") or {}
        if not get(note, "noteId", "note_id"):
            text = self._check_blocked_text()
            if any(w in text for w in GONE_TEXT):
                raise ItemUnavailable("笔记已删除或不公开")
            blocked = urlparse(final).path.startswith("/404") or any(
                w in text for w in NO_ACCESS_TEXT
            )
            if blocked and not token:
                raise CollectError(
                    "这个链接不带访问凭证，小红书不让打开。请在小红书里点「分享→复制链接」，"
                    "用复制到的完整链接再试"
                )
            if blocked:
                raise ItemUnavailable("笔记打不开（已删除、不公开，或访问凭证过期）")
            raise CollectError("页面里没有找到这条笔记的数据")
        token = token or str(get(note, "xsecToken", "xsec_token") or "")  # 页面自己带的也行
        note["_xsec_token"], note["_xsec_source"] = token, source
        comments = (entry or {}).get("comments") or {}
        items = list(comments.get("list") or [])
        has_more = bool(comments.get("hasMore"))
        for r in api:
            data = r["json"].get("data") or {}
            items += data.get("comments") or []
            if "has_more" in data:
                has_more = bool(data["has_more"])
        self._open_id = video_id
        self._open_comments = {"items": items, "has_more": has_more}
        return note

    def fetch(self, ref: str) -> Fetched:
        note = self._load(ref)
        if not is_video(note):
            raise ItemUnavailable("图文笔记，没有口播视频")
        if not pick_stream(note):
            raise ItemUnavailable("没有可用的视频地址")
        user_id = str(get(note.get("user") or {}, "userId", "user_id") or "")
        return Fetched(
            video=normalize_video(note),
            creator=normalize_creator(note, self._creators.get(user_id)),
        )

    def _ref_from_raw(self, video: Video) -> str:
        token, source = video.raw.get("_xsec_token") or "", video.raw.get("_xsec_source") or ""
        if video.video_id in self._tokens:
            token, source = self._tokens[video.video_id]  # 这次运行刚拿到的更新
        return self._note_url(video.video_id, token, source)

    def comments(self, video: Video, top_n: int) -> list[Comment]:
        """前top_n条一级评论，按平台给的顺序（综合热度）。"""
        if self._open_id != video.video_id:
            self.start()
            self._load(self._ref_from_raw(video))
        box = self._open_comments
        items: list[dict[str, Any]] = box["items"]
        if box["has_more"]:
            self._scroll_for(
                "/comment/page", COMMENT_BOXES,
                lambda d: items.extend(d.get("comments") or []),
                lambda: len(normalize_comments(video.video_id, items)) >= top_n,
                must_finish=False,
            )
        return normalize_comments(video.video_id, items)[:top_n]

    def audio(self, video: Video, work_dir: Path) -> Path:
        """下载体积最小的一路视频，返回文件。抽音轨、删原片由调用方做。"""
        stream = pick_stream(video.raw)
        expires = links_expire_at(stream["urls"]) if stream else None
        if not stream or (expires is not None and expires < time.time() + EXPIRY_MARGIN):
            self.start()
            stream = pick_stream(self._load(self._ref_from_raw(video)))  # 地址过期：重新取
            if not stream:
                raise ItemUnavailable("没有可用的视频地址")
            self.throttle.wait()
        work_dir.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="dl-", dir=work_dir))
        try:
            return fetch_file(stream["urls"], tmp / f"{video.video_id}.mp4", self.throttle,
                              referer=f"{self.origin or HOME}/")
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)  # 失败时不留下临时目录
            raise
