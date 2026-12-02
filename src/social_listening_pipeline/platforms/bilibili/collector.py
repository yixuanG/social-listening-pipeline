"""B站的采集动作。由pipeline.py按步骤调用。"""

from __future__ import annotations

import math
import random
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

from ... import runner
from ...errors import ItemUnavailable, LoginRequired, RiskControl
from ...models import Comment, Video
from ...pipeline import Fetched
from ...subtitles import srt_to_text
from . import (
    PLATFORM,
    aid_from,
    bv_from,
    normalize_comments,
    normalize_creator,
    normalize_video,
    subtitle_text,
)
from .client import LOGIN_LOST_MARKER, Client, CollectError

COMMENTS_PAGE_SIZE = 20
AUDIO_FORMAT = "bestaudio[ext=m4a]/bestaudio/best"
# 实测：B站有的下载服务器（upos-sz-mirrorcosov）会拒绝不带分段范围的请求，返回HTTP 567；
# 带上范围就正常。--http-chunk-size让yt-dlp的下载请求带上范围。
# 取一个很大的值：请求里有范围，但几GB以内的文件仍然一次下完，
# 不会拆成好几个连续请求（那些请求之间yt-dlp不等待）。
AUDIO_CHUNK = "4000M"

_VIDEO_PATH = re.compile(r"/video/(BV[0-9A-Za-z]{10}|av\d+)", re.I)


def _canonical(ref: str) -> str:
    """普通视频统一成带结尾斜杠的地址。不带斜杠时B站会先跳转一次，那次跳转yt-dlp不会等。

    只看地址里/video/后面的编号，不理会查询串里出现的别的编号。
    """
    if not ref.startswith("http"):
        return f"https://www.bilibili.com/video/{ref}/"
    m = _VIDEO_PATH.search(ref.split("?", 1)[0].split("#", 1)[0])
    return f"https://www.bilibili.com/video/{m.group(1)}/" if m else ref


SEARCH_PAGE_SIZE = 20
SEARCH_RETRY_WAIT = (20, 40)  # 搜索被412拦住后，隔多少秒再试那唯一一次


class BilibiliCollector:
    platform = PLATFORM

    def __init__(self, client: Client) -> None:
        self.client = client
        self.throttle = client.throttle

    # ---- 找出要采哪些视频 ----

    def refs_for_creator(self, creator: str) -> list[str]:
        """博主的全部投稿。creator可以是数字编号或主页链接。"""
        self._need_login("拉博主的全部投稿")
        m = re.search(r"(\d{3,})", creator)
        if not m:
            raise ValueError(f"看不出博主编号：{creator}")
        url = f"https://space.bilibili.com/{m.group(1)}/video"
        self.throttle.wait()
        data, _ = self.client.ytdlp_json(["--flat-playlist", url])
        return self._video_urls(data)

    def refs_for_topic(self, topic: str, limit: int) -> list[str]:
        """按关键词搜视频（综合排序），取前limit条。

        不用yt-dlp的bilisearch：它打的是旧搜索接口，没有签名、不带来源页，浏览器标识还每次随机，
        登录后大约每两三次就被412拦一次。这里照网页搜索页的做法，请求带签名的新接口
        /x/web-interface/wbi/search/type，直接拿到BV号。
        """
        self._need_login("按关键词搜索")
        urls: list[str] = []
        page = 1
        while len(urls) < limit:
            if page > 1:
                self.throttle.wait()
            data = self._search_page(topic, page)
            for item in data.get("result") or []:
                bvid = item.get("bvid") if item.get("type", "video") == "video" else None
                url = f"https://www.bilibili.com/video/{bvid}/" if bvid else ""
                if url and url not in urls:
                    urls.append(url)
            if not data.get("result") or page >= int(data.get("numPages") or 0):
                break
            page += 1
        return urls[:limit]

    def _search_page(self, topic: str, page: int) -> dict:
        """取一页搜索结果。

        被HTTP 412拦住时只再试一次：先等SEARCH_RETRY_WAIT秒、换一遍签名密钥。
        还是412就当风控整批停下，不在短时间里接着撞（那样只会延长封禁）。
        别的风控（返回码-352、要求人机验证、429等）一律不重试。
        """
        params = {"search_type": "video", "keyword": topic, "page": page,
                  "page_size": SEARCH_PAGE_SIZE, "order": "totalrank"}
        for attempt in range(2):
            try:
                return self.client.get_wbi_json(
                    "https://api.bilibili.com/x/web-interface/wbi/search/type", params,
                    referer=f"https://search.bilibili.com/all?keyword={quote(topic, safe='')}",
                    origin="https://search.bilibili.com",
                )
            except RiskControl as e:
                if "HTTP 412" not in str(e) or attempt == 1:
                    raise
                self.client.forget_wbi_key()
                runner.sleep(random.uniform(*SEARCH_RETRY_WAIT))
        raise AssertionError("不会走到这里")

    @staticmethod
    def _video_urls(data: dict) -> list[str]:
        urls: list[str] = []
        for entry in data.get("entries") or []:
            if not entry:
                continue
            url = entry.get("url") or ""
            # 合集、番剧、课程、音频稿件不是普通投稿，跳过
            if entry.get("ie_key", "BiliBili") != "BiliBili" or "/video/" not in url:
                continue
            if url not in urls:
                urls.append(url)
        return urls

    def video_id_of(self, ref: str) -> str | None:
        """不发请求就能从链接里看出视频编号（BV号）时返回它，看不出返回None。"""
        return bv_from(ref.split("?", 1)[0].split("#", 1)[0])

    # ---- 每条视频的三个动作 ----

    def fetch(self, ref: str) -> Fetched:
        """视频信息和字幕，一次yt-dlp调用。"""
        url = _canonical(ref)
        info, stderr = self.client.ytdlp_json(
            ["--skip-download", "--no-playlist", "--write-subs", "--sub-langs", "all,-danmaku", url]
        )
        if info.get("_type", "video") != "video" or info.get("extractor_key") != "BiliBili":
            raise ItemUnavailable("不是普通投稿（合集、番剧、课程或互动视频）")
        if self.client.logged_in and LOGIN_LOST_MARKER in stderr:
            raise LoginRequired("登录信息已失效，请重新导出cookies/bilibili.txt")
        video = normalize_video(info)
        transcript = None
        sub = subtitle_text(info)
        if sub:
            lang, srt = sub
            text = srt_to_text(srt)
            if text:
                transcript = (text, f"bilibili:{lang}")
            # 字幕正文已经取出来了，不在原始数据里再存一份
            for items in (info.get("subtitles") or {}).values():
                for item in items or []:
                    item.pop("data", None)
        return Fetched(video=video, creator=normalize_creator(info), transcript=transcript)

    def comments(self, video: Video, top_n: int) -> list[Comment]:
        """热度最高的前top_n条一级评论。"""
        aid = aid_from(video.raw)
        if not aid:
            raise CollectError("原始数据里找不到评论接口要用的数字编号")
        out: list[Comment] = []
        pages = math.ceil(top_n / COMMENTS_PAGE_SIZE)
        for pn in range(1, pages + 1):
            if pn > 1:
                self.throttle.wait()
            data = self.client.get_json(
                "https://api.bilibili.com/x/v2/reply"
                f"?pn={pn}&ps={COMMENTS_PAGE_SIZE}&oid={aid}&type=1&sort=2",
                # 和在视频页里看评论时一样，来源页是这条视频
                referer=f"https://www.bilibili.com/video/{video.video_id}/",
            )
            batch = normalize_comments(video.video_id, data.get("replies") or [])
            seen = {c.comment_id for c in out}
            out += [c for c in batch if c.comment_id not in seen]
            if len(data.get("replies") or []) < COMMENTS_PAGE_SIZE:
                break
        return out[:top_n]

    def audio(self, video: Video, work_dir: Path) -> Path:
        """只下载音频，不下画面。返回下载到的原始文件。"""
        work_dir.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="dl-", dir=work_dir))
        try:
            self.client.ytdlp([
                "-f", AUDIO_FORMAT, "--no-playlist", "--http-chunk-size", AUDIO_CHUNK,
                # 取完下载地址到真正开始下载之间也要等
                "--sleep-interval", f"{self.throttle.min_seconds:g}",
                "--max-sleep-interval", f"{self.throttle.max_seconds:g}",
                "-o", str(tmp / "%(id)s.%(ext)s"), _canonical(video.url),
            ])
            files = [p for p in tmp.iterdir() if p.is_file() and not p.name.endswith(".part")]
            if not files:
                raise CollectError("yt-dlp没有报错，但没有下载到文件")
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)  # 失败时不留下临时目录
            raise
        return max(files, key=lambda p: p.stat().st_size)

    def _need_login(self, what: str) -> None:
        if not self.client.logged_in:
            raise LoginRequired(
                f"B站{what}需要登录信息。请把浏览器导出的cookies.txt放到数据目录的"
                "cookies/bilibili.txt。"
            )
