"""在SQLite的临时快照上，把检索结果与直接扫源表的结果逐一核对。"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from time import perf_counter

from social_listening_pipeline import config, db
from social_listening_pipeline.models import PLATFORMS
from social_listening_pipeline.preprocess import extract_caption, normalize_text
from social_listening_pipeline.search import SearchResult, search

DEFAULT_QUERIES = ("申", "考公", "申论", "贵州考公", "ＡＩ", "检索验收无命中qz4f7k")
FIELDS = {"title": "标题", "caption": "平台文案", "transcript": "逐字稿", "comment": "评论"}
DEEP_OFFSET = 1000


@dataclass
class SourceVideo:
    title: str
    url: str
    fields: dict[str, list[str]]


def load_sources(
    conn: sqlite3.Connection,
    platform: str | None,
) -> dict[tuple[str, str], SourceVideo]:
    """不读取search_text；与正式检索共用规范化规则，但匹配独立走Python子串。"""
    videos = {}
    for plat, vid, title, url, raw_json in conn.execute(
        "SELECT platform, video_id, title, url, raw_json FROM videos"
    ):
        if platform is not None and plat != platform:
            continue
        try:
            raw = json.loads(raw_json)
        except (ValueError, TypeError, RecursionError):
            raw = None
        videos[plat, vid] = SourceVideo(
            title,
            url,
            {
                "title": [normalize_text(title)],
                "caption": [normalize_text(extract_caption(plat, raw))],
            },
        )
    for table, field in (("transcripts", "transcript"), ("comments", "comment")):
        for plat, vid, text in conn.execute(f"SELECT platform, video_id, text FROM {table}"):
            if video := videos.get((plat, vid)):
                video.fields.setdefault(field, []).append(normalize_text(text))
    return videos


def matches_snippet(snippet: str, needle: str, texts: list[str]) -> bool:
    # 省略号由显示添加；原始文本的省略号已经被NFKC规范成英文点。
    body = snippet.removeprefix("…").removesuffix("…")
    return needle in body and any(body in text for text in texts)


def check_query(
    conn: sqlite3.Connection,
    videos: dict[tuple[str, str], SourceVideo],
    query: str,
    platform: str | None,
) -> bool:
    needle = normalize_text(query)
    expected = {}
    coverage: Counter[str] = Counter()
    for key, video in videos.items():
        matching = {
            field: [text for text in texts if needle in text]
            for field, texts in video.fields.items()
        }
        matching = {field: texts for field, texts in matching.items() if texts}
        if not matching:
            continue
        expected[key] = matching
        coverage.update(matching.keys())
        coverage["comment_only"] += matching.keys() == {"comment"}
        coverage["caption_only"] += matching.keys() == {"caption"}
        coverage["no_transcript"] += "transcript" not in video.fields
        transcripts = matching.get("transcript", [])
        coverage["deep"] += any(text.index(needle) >= DEEP_OFFSET for text in transcripts)

    costs = []
    results: list[SearchResult] = []
    for _ in range(5):
        start = perf_counter()
        # 不让限额把错平台的额外命中藏掉；另跑limit=3验证限额行为。
        results = search(conn, query, platform=platform, limit=2**63 - 1)
        costs.append((perf_counter() - start) * 1000)
    keys = [(r.platform, r.video_id) for r in results]
    actual = set(keys)
    issues: Counter[str] = Counter()
    issues["漏搜"] = len(expected.keys() - actual)
    issues["多搜"] = len(actual - expected.keys())
    issues["重复视频"] = len(keys) - len(actual)
    if search(conn, query, platform=platform, limit=3) != results[:3]:
        issues["限额"] += 1
    for result in results:
        key = (result.platform, result.video_id)
        if key not in expected:
            continue
        by_field = expected[key]
        if (result.title, result.url) != (videos[key].title, videos[key].url):
            issues["视频信息"] += 1
        if Counter(h.field for h in result.hits) != Counter(by_field.keys()):
            issues["命中来源"] += 1
        for hit in result.hits:
            source_texts = by_field.get(hit.field)
            if source_texts and not matches_snippet(hit.snippet, needle, source_texts):
                issues["摘录"] += 1

    errors = "、".join(f"{kind}{count}" for kind, count in issues.items() if count)
    fields = "、".join(f"{label}{coverage[field]}" for field, label in FIELDS.items())
    status = "失败" if errors else "通过"
    print(
        f"{status} {query!r}：命中{len(actual)}条（原文{len(expected)}条）；"
        f"{fields}；仅文案{coverage['caption_only']}、仅评论{coverage['comment_only']}、"
        f"无逐字稿{coverage['no_transcript']}、逐字稿深处{coverage['deep']}；"
        f"查询中位数{median(costs):.2f}ms" + (f"；差异：{errors}" if errors else "")
    )
    return not errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="在本地只读核对检索结果，不输出视频原文或ID")
    parser.add_argument("--db", type=Path, help="SQLite文件（默认读取cpipe本机配置）")
    parser.add_argument("--query", action="append", help="用自己的搜索词代替默认词，可重复")
    parser.add_argument("--platform", choices=PLATFORMS, help="只验收指定平台")
    args = parser.parse_args(argv)
    queries = args.query or DEFAULT_QUERIES
    if any(not normalize_text(query) for query in queries):
        parser.error("搜索词不能为空")
    try:
        path = (args.db or config.load().db_path).expanduser().resolve()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(":memory:")) as snapshot:
                source.backup(snapshot)
                db.init(snapshot)  # 旧库结构只在内存副本上升级
                videos = load_sources(snapshot, args.platform)
                if not videos:
                    parser.error("没有视频样本可验收")
                print(f"样本：{args.platform or '全部平台'}，{len(videos)}条视频")
                checks = [check_query(snapshot, videos, q, args.platform) for q in queries]
                return 0 if all(checks) else 1
    except (config.ConfigError, db.SchemaMismatch, sqlite3.Error) as e:
        parser.error(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
