"""主题相关性筛选：判断每条视频是否真的属于它被归到的主题。

按关键词搜来的视频噪音很大。先用保守的规则给证据很足的直接下结论，其余交给大模型。
结论按「视频+主题」记在relevance表里：一条视频可以先按博主采到，后来又被某个关键词搜到，
每个主题各有各的结论。判完一条存一条，中断不丢，重跑不重复判。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from .. import db, runner
from ..config import Config
from ..platforms import douyin, xiaohongshu
from . import llm, rules
from .rules import Topic

MAX_CONSECUTIVE_BUSY = 3


@dataclass
class Summary:
    candidates: int = 0
    by_rule: int = 0
    by_llm: int = 0
    relevant: int = 0
    partial: int = 0
    irrelevant: int = 0
    already_done: int = 0
    waiting_transcript: int = 0
    need_llm: int = 0  # 只在dry_run时统计
    failed: int = 0
    stale: int = 0
    stopped_reason: str = ""
    errors: list[str] = field(default_factory=list)


def topic_for(cfg: Config, name: str) -> Topic:
    t = cfg.topics.get(name)
    if t is None:
        return Topic(name)
    return Topic(name, t.description, t.include, t.exclude, t.rule_shortcut)


def fingerprint(topic: Topic, bias: str, transcript: str) -> str:
    """判的时候用到的口径和材料。改了主题说明、有了逐字稿、逐字稿换了内容，旧结论都算过期。"""
    text_hash = hashlib.sha256(transcript.encode()).hexdigest()[:16] if transcript else ""
    payload = [
        llm.PROMPT_VERSION, rules.RULE_VERSION, topic.name, topic.description,
        list(topic.include), list(topic.exclude), topic.rule_shortcut, bias, text_hash,
    ]
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def _material(conn: sqlite3.Connection, platform: str, video_id: str) -> dict:
    row = conn.execute(
        """SELECT v.title, v.raw_json, COALESCE(c.name, '') AS creator,
                  COALESCE(t.text, '') AS transcript
           FROM videos v
           LEFT JOIN creators c ON c.platform=v.platform AND c.creator_id=v.creator_id
           LEFT JOIN transcripts t ON t.platform=v.platform AND t.video_id=v.video_id
           WHERE v.platform=? AND v.video_id=?""",
        (platform, video_id),
    ).fetchone()
    try:
        raw = json.loads(row["raw_json"] or "{}")
    except json.JSONDecodeError:
        raw = {}
    tags = raw.get("tags") or []
    if not tags and platform == "douyin":
        tags = douyin.tags_of(raw)
    if platform == "xiaohongshu":
        tags = xiaohongshu.tags_of(raw)
    return {
        "title": row["title"] or "",
        "creator": row["creator"],
        "transcript": row["transcript"],
        "description": str(raw.get("description") or raw.get("desc") or ""),
        "tags": [str(t) for t in tags] if isinstance(tags, list) else [],
    }


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    judge: llm.Judge | None,
    topic: str | None = None,
    run_id: int | None = None,
    platform: str | None = None,
    limit: int | None = None,
    refresh: bool = False,
    stale_only: bool = False,
    allow_no_transcript: bool = False,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> Summary:
    """judge为None时只能给规则下得了结论的视频记结果（dry_run或没配大模型时）。"""
    try:
        return _run(conn, cfg, judge, topic, run_id, platform, limit, refresh, stale_only,
                    allow_no_transcript, dry_run, log)
    except BaseException:
        conn.rollback()  # 被打断时可能正写到一半：先撤掉
        raise


def _run(conn, cfg, judge, topic, run_id, platform, limit, refresh, stale_only,
         allow_no_transcript, dry_run, log) -> Summary:
    s = Summary()
    bias = cfg.llm.recall_bias
    rows = db.relevance_candidates(conn, topic, run_id, platform)
    s.candidates = len(rows)

    todo = []
    for row in rows:
        p, vid, name = row["platform"], row["video_id"], row["topic"]
        m = _material(conn, p, vid)
        t = topic_for(cfg, name)
        fp = fingerprint(t, bias, m["transcript"])
        old = db.get_relevance(conn, p, vid, name)
        done = old is not None and old["status"] == "done"
        is_stale = done and old["prompt_hash"] != fp
        if is_stale:
            s.stale += 1
        if done and not refresh and not (stale_only and is_stale):
            s.already_done += 1
            continue
        if stale_only and not is_stale:
            continue
        if not m["transcript"] and not allow_no_transcript:
            s.waiting_transcript += 1
            continue
        tried = old["updated_at"] if old is not None else -1
        todo.append((tried, p, vid, name, m, t, fp))
    todo.sort(key=lambda x: x[:4])  # 没试过的在前；失败过的里最久没试的先试
    if limit:
        todo = todo[:limit]

    busy_streak = 0
    for i, (_, p, vid, name, m, t, fp) in enumerate(todo, 1):
        runner.check_stop()  # 收到Ctrl-C或kill：判完的已经存好，在这里退出
        ruled = rules.decide(t, m["title"], m["creator"], m["tags"], m["transcript"])
        if ruled.verdict:
            if not dry_run:
                db.save_relevance(conn, p, vid, name, ruled.verdict, ruled.reason,
                                  f"rule:{rules.RULE_VERSION}", "rule", fp)
            s.by_rule += 1
            _tally(s, ruled.verdict)
            log(
                f"[{i}/{len(todo)}] {p} {vid}「{name}」规则："
                f"{_label(ruled.verdict)}，{ruled.reason}"
            )
            continue
        if dry_run or judge is None:
            s.need_llm += 1
            continue
        messages = llm.build_messages(
            t, bias, m["title"], m["creator"], m["description"], m["tags"], m["transcript"]
        )
        try:
            j = judge.judge(messages)
        except llm.Unavailable:
            raise
        except llm.Busy as e:
            busy_streak += 1
            s.failed += 1
            db.mark_relevance_failed(conn, p, vid, name, str(e))
            log(f"[{i}/{len(todo)}] {p} {vid}「{name}」没判成：{e}")
            if busy_streak >= MAX_CONSECUTIVE_BUSY:
                s.stopped_reason = (
                    f"大模型接口连续{busy_streak}次不可用，先停下。稍后重新运行会接着判。"
                )
                break
            continue
        except llm.ItemFailed as e:
            busy_streak = 0
            s.failed += 1
            s.errors.append(f"{p} {vid} {name}: {e}")
            db.mark_relevance_failed(conn, p, vid, name, str(e))
            log(f"[{i}/{len(todo)}] {p} {vid}「{name}」没判成：{e}")
            continue
        busy_streak = 0
        db.save_relevance(conn, p, vid, name, j.verdict, j.reason, j.model, "llm", fp, j.raw)
        s.by_llm += 1
        _tally(s, j.verdict)
        log(f"[{i}/{len(todo)}] {p} {vid}「{name}」{j.model}：{_label(j.verdict)}，{j.reason}")
    runner.check_stop()  # 判最后一条时收到的停止请求也要算数（结果已经存好）
    return s


LABELS = {"relevant": "相关", "partial": "沾边", "irrelevant": "不相关"}


def _label(verdict: str) -> str:
    return LABELS.get(verdict, verdict)


def _tally(s: Summary, verdict: str) -> None:
    setattr(s, verdict, getattr(s, verdict) + 1)
