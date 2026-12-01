"""把本机一个文件夹里已经下好的视频（或音频）登记进库，接着走抽音频、转写、筛选、导出。

给采不了的平台兜底（比如视频号）：不管文件是用什么办法下来的，放进一个文件夹就能导入。
不联网、不碰任何账号。使用者的原文件只读不改、不删。

文件夹里可以放一份manifest.csv补充信息（列都可以不写，只有file必填）：
file, video_id, url, title, creator, creator_id, published_at, likes, comments_count,
favorites, shares
"""

from __future__ import annotations

import csv
import hashlib
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from . import runner
from .errors import ItemUnavailable
from .models import Comment, Creator, Video
from .pipeline import Fetched

MEDIA_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".flv", ".m4v", ".m4a", ".mp3", ".wav", ".aac"}
MANIFEST = "manifest.csv"
HASH_BYTES = 1024 * 1024
COUNTS = ("likes", "comments_count", "favorites", "shares")


class BadImport(Exception):
    """清单或文件夹有问题，没法导入。"""


def file_id(path: Path) -> str:
    """按文件内容算一个编号：同一个文件再导入一次还是同一条，换个名字也认得出。"""
    h = hashlib.sha256()
    h.update(str(path.stat().st_size).encode())
    with path.open("rb") as f:
        h.update(f.read(HASH_BYTES))
    return "local_" + h.hexdigest()[:16]


def _timestamp(text: str) -> int | None:
    text = text.strip()
    if not text:
        return None
    if text.isdigit():
        n = int(text)
        return n // 1000 if n > 10**11 else n  # 毫秒的也认
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())  # 按本机时区
        except ValueError:
            continue
    raise BadImport(f"看不懂的时间：{text}（可以写2026-12-01、2026-12-01 20:30，或秒级时间戳）")


def _number(text: str, column: str) -> int | None:
    text = text.strip().replace(",", "")
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError as e:
        raise BadImport(f"{column}这一列应该是数字：{text}") from e


def read_manifest(folder: Path) -> dict[str, dict[str, str]]:
    """清单里每个文件的补充信息，按文件的完整路径索引。没有清单返回空。"""
    path = folder / MANIFEST
    if not path.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    with path.open(newline="", encoding="utf-8-sig") as f:  # Excel存的带BOM，也认
        reader = csv.DictReader(f)
        if "file" not in (reader.fieldnames or []):
            raise BadImport(f"{path}里要有一列叫file，写每个视频的文件名")
        for n, row in enumerate(reader, 2):
            name = (row.get("file") or "").strip()
            if not name:
                continue
            target = (folder / name).resolve()
            if folder.resolve() not in target.parents:
                raise BadImport(f"{path}第{n}行：文件要在这个文件夹里面：{name}")
            if not target.is_file():
                raise BadImport(f"{path}第{n}行：找不到文件：{name}")
            out[str(target)] = {k: (v or "").strip() for k, v in row.items() if k}
    return out


def find_files(folder: Path) -> list[Path]:
    """文件夹里（含子文件夹）所有的视频、音频文件，按路径排序。"""
    if not folder.is_dir():
        raise BadImport(f"不是一个文件夹：{folder}")
    return sorted(
        p.resolve() for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in MEDIA_SUFFIXES and not p.name.startswith(".")
    )


class LocalCollector:
    """把本地文件当成「已经采到的视频」，接进和各平台一样的流程。"""

    def __init__(self, folder: Path, platform: str, creator: str = "") -> None:
        self.platform = platform
        self.folder = folder.resolve()
        self.creator = creator.strip()
        self.manifest = read_manifest(self.folder)
        self._ids: dict[str, str] = {}

    def refs(self) -> list[str]:
        return [str(p) for p in find_files(self.folder)]

    def refs_for_creator(self, creator: str) -> list[str]:
        raise NotImplementedError

    def refs_for_topic(self, topic: str, limit: int) -> list[str]:
        raise NotImplementedError

    def video_id_of(self, ref: str) -> str | None:
        if ref not in self._ids:
            given = self.manifest.get(ref, {}).get("video_id", "")
            self._ids[ref] = given or file_id(Path(ref))
        return self._ids[ref]

    def fetch(self, ref: str) -> Fetched:
        path = Path(ref)
        info = self.manifest.get(ref, {})
        # 没写博主时：命令里给的名字；再没有就用所在的子文件夹名（直接放在最外层的不算）
        folder_name = path.parent.name if path.parent != self.folder else ""
        name = info.get("creator") or self.creator or folder_name
        creator_id = info.get("creator_id") or (f"local:{name}" if name else "")
        video = Video(
            platform=self.platform,
            video_id=self.video_id_of(ref) or "",
            url=info.get("url") or path.as_uri(),
            title=info.get("title") or path.stem,
            creator_id=creator_id,
            published_at=_timestamp(info.get("published_at", "")),
            duration_seconds=_duration(path),
            **{c: _number(info.get(c, ""), c) for c in COUNTS},
            raw={"local_file": str(path), "manifest": info},
        )
        creator = Creator(self.platform, creator_id, name) if creator_id else None
        return Fetched(video=video, creator=creator)

    def comments(self, video: Video, top_n: int) -> list[Comment]:
        raise ItemUnavailable("本地导入的视频没有评论")

    def audio(self, video: Video, work_dir: Path) -> Path:
        """给流程一份副本去转码。流程用完会把它所在的临时目录整个删掉，所以绝不能交出原文件。"""
        source = Path(str(video.raw.get("local_file") or ""))
        if not source.is_file():
            raise ItemUnavailable(f"原文件不在了：{source}")
        work_dir.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="import-", dir=work_dir))
        try:
            return Path(shutil.copy2(source, tmp / f"{video.video_id}{source.suffix.lower()}"))
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise


def _duration(path: Path) -> float | None:
    """用ffprobe量时长。量不出来（没装、文件怪）就留空，不拦着导入。"""
    try:
        r = runner.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)], timeout=60,
        )
        return float(r.stdout.strip()) if r.ok and r.stdout.strip() else None
    except (OSError, ValueError):
        return None

