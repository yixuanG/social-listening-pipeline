"""小红书的采集动作。由pipeline.py按步骤调用。

小红书的接口签名变得快，这里不自己请求接口，而是开一个真实的浏览器窗口照常浏览：
读页面里自带的数据，读页面自己发出的接口响应。浏览器由social_listening_pipeline.browser驱动。
"""

from __future__ import annotations

import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlparse

from ...browser import BrowserError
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
RISK_STATUS = {403, 406, 429, 461, 471}
# 账号异常、网络异常、访问频繁、环境异常；300017、300031也是频控（Spider_XHS、MediaCrawler的记录）
RISK_CODES = {300011, 300012, 300013, 300015, 300017, 300031}
LOGIN_CODES = {-100}  # 登录已过期
NEED_LOGIN_CODES = {-101}  # 无登录信息：这一项要登录才给
# 代码-1是笼统的失败，带着这些字时是被限了（比如「搜索次数已达今日上限」）
# 只认明确的说法：「系统异常」「参数异常」这类笼统的失败不算，记为一般失败、下次重试
LIMIT_WORDS = ("上限", "频繁", "限制", "验证", "账号异常", "频次异常", "环境异常", "访问异常")
# 页面卡住、该有的数据没拿到时才拿这些词去对平台的提示（不算用户写的内容，见PageText）
RISK_TEXT = ("请通过验证", "访问频繁", "安全验证", "滑块", "操作频繁", "安全限制", "访问频次异常",
             "请求太频繁", "今日上限", "已达上限", "达到上限", "账号异常",
             "Security Verification", "Requests too frequent")
LOGIN_TEXT = ("登录后查看搜索结果",)
GONE_TEXT = ("笔记不存在", "已被删除", "已删除", "内容不存在", "违规", "仅作者可见", "私密笔记")
NO_ACCESS_TEXT = ("暂时无法浏览",)
MAX_SCROLLS = 300
IDLE_SCROLLS = 3
SCROLL_WAIT = 3.0  # 搜索、博主列表滚动后最多等多久接口回来（一回来就往下走）；评论区不等
SEARCH_READY_POLLS = 8  # 搜索页打开后，最多看几轮（每轮最多等1.5秒）首屏结果到没到

# 搜索页「筛选 → 笔记类型 → 视频」。按看得见的文字找，不按位置找（界面改版时位置先变）。
# 做法参照xpzouying/xiaohongshu-mcp和jackwener/OpenCLI。第一步把筛选面板呼出来：
_OPEN_FILTER = """(() => {
  const f = document.querySelector(
    '.search-layout__top .filter, .filter.ai-chat-filter, div.filter');
  if (!f) return 'no-filter';
  for (const t of ['mouseover', 'mouseenter', 'mousemove'])
    f.dispatchEvent(new MouseEvent(t, {bubbles: true}));
  return 'opened';
})()"""
# 第二步在面板里点「视频」：
_PICK_VIDEO = """(() => {
  const panel = document.querySelector('div.filter-panel, .filter-panel');
  if (!panel) return 'no-panel';
  const visible = e => e.offsetParent !== null;
  for (const group of panel.querySelectorAll('div.filters, .filters')) {
    if (!(group.innerText || '').includes('笔记类型')) continue;
    for (const opt of group.querySelectorAll('*')) {
      if (opt.children.length === 0 && (opt.innerText || '').trim() === '视频' && visible(opt)) {
        opt.click();  // 点最里层的字：事件会往外冒，挂在外层选项上的处理也收得到
        return 'clicked';
      }
    }
  }
  return 'no-option';
})()"""
EXPIRY_MARGIN = 120
COMMENT_BOXES = (".note-scroller", ".comments-container")  # 不同版式下评论区在哪一层

# 页面内嵌的数据包在一层代理里，有的字段还多包一层；un()把那一层剥掉
_STATE = "(() => {{ const s = window.__INITIAL_STATE__ || {{}};" \
         " const un = v => (v && v.value !== undefined) ? v.value" \
         " : ((v && v._value !== undefined) ? v._value : v); return {expr}; }})()"


# 页面上显示着的字，外加其中「不算数」的那几块各自的字，交给PageText去对词。
# 两样都让浏览器自己读（innerText），而且是同一次、同一个样子下读的：哪些字显示着、怎么连成行、
# 空格怎么算，都以浏览器为准，这里不自己拼，也不另拿一套规则去猜哪个元素显示着。
# 不算数的有两种：
# - 用户写的内容（笔记卡片、笔记正文、评论）和整块透明的元素：各自成行，词不会跨到它外面去，
#   把它的字单独读出来，由PageText按次数减掉。只取最外面一层（免得里外各算一遍）。
#   它的字进没进整页的字，看它里面有没有排出来的东西（display:none的没有；display:contents的
#   自己没有盒子、里面的字照样排出来，要算）；排出来之后哪些字不显示，仍由innerText说了算。
# - 夹在一行字中间的透明元素（「安全<透明的×>验证」，眼睛看到的是「安全验证」）：减次数对不上，
#   得让它从这行字里消失。读之前临时挂一张样式表把它设成visibility:hidden（不占字、不动排版），
#   读完撤掉。样式表挂在document.adoptedStyleSheets上，不碰页面的元素和属性。
#   （display:contents的元素没有盒子，opacity对它不起作用，不算透明。）
_PROMPT_TEXT = r"""(() => {
  const body = document.body;
  if (!body) return {page: '', skip: []};
  const mine = '.note-item, .comment-item, #detail-desc, .note-text';
  const skip = new Set(body.querySelectorAll(mine));
  const inline = [];
  for (const el of body.querySelectorAll('*')) {
    const style = getComputedStyle(el);
    if (parseFloat(style.opacity) !== 0 || style.display === 'contents') continue;
    if (/^(inline|ruby)/.test(style.display)) inline.push(el); else skip.add(el);
  }
  const path = el => {
    const steps = [];
    for (; el && el !== document.documentElement; el = el.parentElement) {
      let n = 1;
      for (let s = el.previousElementSibling; s; s = s.previousElementSibling) n++;
      steps.unshift(':nth-child(' + n + ')');
    }
    return [':root', ...steps].join('>');
  };
  const laidOut = el => {
    const range = document.createRange();
    range.selectNodeContents(el);
    return range.getClientRects().length > 0;
  };
  const read = () => {
    const out = [];
    for (const el of skip) {
      let p = el.parentElement;
      while (p && !skip.has(p)) p = p.parentElement;
      if (!p && laidOut(el) && el.innerText) out.push(el.innerText);
    }
    return {page: body.innerText || '', skip: out};
  };
  if (!inline.length) return read();
  const before = [...document.adoptedStyleSheets];
  try {
    const sheet = new CSSStyleSheet();
    for (const el of inline) {
      const p = path(el);
      sheet.insertRule(p + ',' + p + ' *{visibility:hidden!important;transition:none!important}');
    }
    document.adoptedStyleSheets = [...before, sheet];
    return read();
  } finally {
    document.adoptedStyleSheets = before;
  }
})()"""


class PageText:
    """页面上平台自己写的字里有没有某个词。

    不去拼「去掉用户内容之后的文字」，只数次数：整页显示着的字里这个词出现几次，
    减去用户写的内容（和整块透明的元素）里出现的几次，还有剩就是平台写的。
    这样标题、评论里的「安全验证」不会被当成平台在拦人，卡片外面的「访问频繁」也漏不掉。
    两边的字是浏览器同一次读出来的（见_PROMPT_TEXT），减的那几块都是整页的字里原样有的。
    """

    def __init__(self, raw: Any) -> None:
        raw = raw if isinstance(raw, dict) else {}
        self.page = self._tidy(raw.get("page"))
        self.skip = [self._tidy(t) for t in raw.get("skip") or []]

    @staticmethod
    def _tidy(text: Any) -> str:
        return re.sub(r"[^\S\n]+", " ", str(text or ""))  # 各种空格（含不换行空格）都当一个空格

    def has(self, word: str) -> bool:
        return self.page.count(word) > sum(t.count(word) for t in self.skip)

    def first(self, words: tuple[str, ...]) -> str | None:
        return next((w for w in words if self.has(w)), None)


class CollectError(Exception):
    """没法归类的失败。记为failed，下次运行会重试。"""


class PageLike(Protocol):
    def goto(self, url: str) -> str: ...
    def url(self) -> str: ...
    def eval_json(self, expression: str) -> Any: ...
    def text(self) -> str: ...
    def responses(self, part: str, settle: float = 0.5, wait: float = 0.0
                  ) -> list[dict[str, Any]]: ...
    def scroll(self, selector: str = "", pixels: int = 1600) -> bool | None: ...
    def wait(self, seconds: float) -> None: ...


def check_api(responses: list[dict[str, Any]], logged_in: bool = True,
              skip_replaced: bool = False) -> list[dict[str, Any]]:
    """页面自己发的接口请求有没有被拦、有没有失败。有就抛出，不让调用方把缺了的当成没有。

    返回可以放心用的那些响应。没登录时，有的接口会回「无登录信息」（实测代码-101）：
    这不是出错，只是这一项游客看不到，把它滤掉；已登录时收到它说明登录失效了。
    skip_replaced：被新请求顶掉的旧请求不算失败，滤掉。只在我们点了筛选之后用：
    页面换查询条件时会把还没回来的上一个请求取消掉，改发一个新的。要两样证据都在才算：
    页面取消了它（canceled），而且页面已经又往同一个接口发了更新的请求（superseded）。
    光有「取消」不够：页面自己等超时、收到出错的响应后中止下载，浏览器报的也是取消。
    风控、登录信号和HTTP报错都先认，轮不到这条豁免。同批中有风控或登录信号时，
    即使先遇到了一般失败，也要按风控或登录失效停下整批。
    """
    usable = []
    failure = None
    for r in responses:
        status, body = r.get("status"), r.get("json")
        code = body.get("code") if isinstance(body, dict) else None
        if status in RISK_STATUS or code in RISK_CODES:
            raise RiskControl(f"小红书风控：接口返回{status}，代码{code}")
        if r.get("verify"):
            raise RiskControl(f"小红书风控：要求过验证（{str(r['verify'])[:20]}）")
        msg = str(body.get("msg") or "") if isinstance(body, dict) else ""
        if code == -1 and any(w in msg for w in LIMIT_WORDS):
            raise RiskControl(f"小红书风控：{msg[:60]}")
        if code in NEED_LOGIN_CODES and not logged_in:
            continue
        if status == 401 or code in LOGIN_CODES or code in NEED_LOGIN_CODES:
            raise LoginRequired(f"小红书登录已过期。{HOW_TO_LOGIN}")
        if isinstance(status, int) and status >= 400:  # 先于「取消」：收到报错后才中止的也是报错
            failure = failure or f"小红书接口请求失败（状态{status}）"
        elif skip_replaced and r.get("canceled") and r.get("superseded"):
            continue
        elif not isinstance(status, int) or status == 0:
            failure = failure or f"小红书接口请求失败（状态{status}）"
        elif not isinstance(body, dict):
            failure = failure or "小红书接口的回应读不出来"
        elif body.get("success") is False or code not in (None, 0):
            failure = failure or f"小红书接口报错：代码{code} {msg[:60]}"
        else:
            usable.append(r)
    if failure:
        raise CollectError(failure)
    return usable


def said_more(responses: list[dict[str, Any]]) -> bool | None:
    """一批列表接口的响应合起来看：平台说还有更多（True）、说到底了（False），还是没说（None）。

    翻到哪了以页面最新发出的那个请求为准。后面又发了新请求的（superseded）是上一轮的，
    比如点筛选之前发的混排请求：它说「到底了」不作数，它说「还有更多」仍当一句承诺记着
    （宁可多滚一次去确认）。同一批里说法打架时也按还有更多算，接着滚去确认：
    不让一句「到底了」抢先收场。之后滚不出东西会报错，不会悄悄少给。
    """
    latest, older = [], []
    for r in responses:
        more = (r["json"].get("data") or {}).get("has_more")
        if isinstance(more, bool):
            (older if r.get("superseded") else latest).append(more)
    if latest:
        return any(latest)
    return True if any(older) else None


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

    def _check_blocked_text(self) -> PageText:
        """该有的数据没拿到时才调：看页面上是不是写着被拦了。返回页面文字供调用方接着判断。

        数据正常时不能查这些词：笔记正文、评论里出现「滑块」「安全验证」是常事。
        """
        text = PageText(self.page.eval_json(_PROMPT_TEXT))
        if word := text.first(RISK_TEXT):
            raise RiskControl(f"小红书风控：页面提示「{word}」")
        if word := text.first(LOGIN_TEXT):
            raise LoginRequired(f"小红书要求登录：页面提示「{word}」。{HOW_TO_LOGIN}")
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
                    must_finish: bool, strict: bool | None = None,
                    reply_wait: float = 0.0, skip_replaced: bool = False) -> None:
        """一边往下滚一边收页面发出的接口响应，直到平台说没有更多了，或已经够了。

        must_finish：没得到「到底了」的确认，也没凑够数量时，滚不出新的算不算失败。
        搜索一律算；博主列表只在平台明确说过「还有更多」时算；评论不算。
        strict给了的话，滚的过程中平台一旦说了还有更多，must_finish就改成strict。
        """
        idle = 0
        if enough():
            return
        for _ in range(MAX_SCROLLS):
            self.throttle.wait()
            moves = [self.page.scroll(selector) for selector in selectors]
            moved = None if all(m is None for m in moves) else any(bool(m) for m in moves)
            got = self.page.responses(part, wait=reply_wait)
            self.throttle.mark()
            self._check_page()
            got = check_api(got, self.logged_in, skip_replaced)
            for r in got:  # 一批里的都收下再看到没到底
                take(r["json"].get("data") or {})
            more = said_more(got)
            if more is False or enough():
                return
            if more is True and strict is not None:
                must_finish = strict
            idle = 0 if got else idle + 1
            if must_finish and not got:
                self._check_blocked_text()  # 同页的验证提示，不能等到再滚几轮才看
            if idle >= IDLE_SCROLLS:
                if must_finish:
                    why = "页面滚不动" if moved is False else "滚了也没有新的结果回来"
                    raise CollectError(f"平台没有确认已经到底，且{why}，列表没有取全")
                return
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
                             lambda: False, must_finish=told, strict=True,
                             reply_wait=SCROLL_WAIT)
        return self._remember(card_refs(cards), "pc_user")

    def _take_first(self, part: str, take) -> tuple[bool, bool]:
        """页面刚打开时自己发的那一批接口响应。

        返回（可能还有更多，平台明确说了还有更多）。一个响应都没有时是（True, False）。
        """
        return self._read_replies(check_api(self.page.responses(part), self.logged_in), take)

    def refs_for_topic(self, topic: str, limit: int) -> list[str]:
        """按关键词搜视频笔记，取前limit条。

        先试着点页面上的「筛选 → 笔记类型 → 视频」，这样每一页都是视频，翻得少；
        点不到（界面改了、面板没出来）就照默认的图文视频混排往下翻、把图文滤掉。
        不去分辨哪一批结果是筛选前的、哪一批是筛选后的：都是这个词的搜索结果，全收下，
        图文和重复的在最后滤掉。筛选只是让后面每一页里视频多一些，没生效也不会出错。
        不到limit条、平台也没确认已经到底时，滚不出来就报错，不把半份结果当成全部。
        """
        self._need_login("按关键词搜索")
        self._go(f"{self.origin}/search_result?keyword={quote(topic)}&source=web_explore_feed")
        cards: list[dict[str, Any]] = []
        take = lambda d: cards.extend(d.get("items") or [])  # noqa: E731
        enough = lambda: len(card_refs(cards)) >= limit  # noqa: E731
        more, told = self._search_first_screen(cards, take)
        clicked = False
        if cards and more and not enough():  # 首屏够了或到底了，都不用再点筛选
            clicked, got = self._only_videos()
            more, told = self._read_replies(got, take, more, told)
        if not cards and more and not told:
            self._check_page()
            self._check_blocked_text()
            raise CollectError(
                "搜索页没有读到结果，也没有收到平台「没有结果」的确认（可能还没加载出来，或被拦了）"
            )
        if more and not enough():
            self._scroll_for(
                "/search/notes", ("",), take, enough, must_finish=True,
                reply_wait=SCROLL_WAIT, skip_replaced=clicked,
            )
        self._check_page()  # 双保险：前面每一步拿到结果后都已查过，这里再看一眼
        return self._remember(card_refs(cards), "pc_search")[:limit]

    def _search_first_screen(self, cards: list, take) -> tuple[bool, bool]:
        """等搜索页的首屏结果到齐。返回（可能还有更多，平台明确说了还有更多）。

        页面内嵌的结果一开始可能是空的，接口要过一会儿才回来，所以多看几轮。
        """
        cards.extend(self._state("un(s.search && s.search.feeds)") or [])
        for _ in range(SEARCH_READY_POLLS):
            self._check_page()  # 验证页常常在打开后几秒才跳过去
            got = check_api(self.page.responses("/search/notes", wait=1.0), self.logged_in)
            self._check_page()  # 等待途中也可能跳走，即使现有首屏卡片也不能接着点筛选
            if got:
                self.throttle.mark()  # 首屏结果晚到：下一个动作从这时起隔开
                return self._read_replies(got, take)
            if cards:
                return True, False
        return True, False

    @staticmethod
    def _read_replies(got: list[dict[str, Any]], take, more: bool = True,
                      told: bool = False) -> tuple[bool, bool]:
        """把一批列表接口响应里的卡片收下，返回更新后的（可能还有更多，平台明确说了还有更多）。

        这一批合起来没说有没有更多的（见said_more），不改传进来的判断。
        """
        for r in got:
            take(r["json"].get("data") or {})
        said = said_more(got)
        return (more, told) if said is None else (said, said)

    def _only_videos(self) -> tuple[bool, list[dict[str, Any]]]:
        """点「视频」筛选。返回（点了没有, 这期间回来的搜索结果）。

        点了之后等一等平台按筛选重新给的结果，等到（或等够了）再往下走；
        等到结果之后才记下请求时刻，免得接下来的第一次滚动不隔开就发。
        点了之后，页面会把还没回来的上一个请求取消掉、改发新的：这种不算失败（见check_api）。
        别的失败照样报错。只等到旧请求的结果时接着等：筛选后翻到哪了，要新请求来说。
        """
        self.throttle.wait()
        got: list[dict[str, Any]] = []
        clicked = False
        try:
            try:
                if self.page.eval_json(_OPEN_FILTER) != "opened":
                    return False, got
                self.page.wait(1.0)
                got = check_api(self.page.responses("/search/notes", settle=0), self.logged_in)
                clicked = True  # 点击的脚本跑到一半出错时，说不准点没点上：按点了算
                picked = self.page.eval_json(_PICK_VIDEO)
            except BrowserError:
                # 页面脚本跑到一半页面换了（常见的是被跳去验证页）：先看是不是验证页
                self._check_page()
                return clicked, got
            if picked != "clicked":
                return False, got
            for _ in range(SEARCH_READY_POLLS):
                self._check_page()
                new = check_api(self.page.responses("/search/notes", wait=1.0),
                                self.logged_in, skip_replaced=True)
                got += new
                if any(not r.get("superseded") for r in new):
                    self._check_page()
                    return True, got
            self._check_page()  # 最后一轮没等到结果时也可能刚好跳走了
            return True, got
        finally:
            self.throttle.mark()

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
            if text.first(GONE_TEXT):
                raise ItemUnavailable("笔记已删除或不公开")
            blocked = urlparse(final).path.startswith("/404") or bool(text.first(NO_ACCESS_TEXT))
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
