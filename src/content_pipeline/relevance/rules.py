"""不用大模型就能下结论的情况。

规则故意定得很保守：只有证据很足时才直接下结论，其余都交给大模型。
理由：只看「标题里有没有关键词」会放进标题党、博主名字里带这个词的、一词多义的，
也会漏掉标题没提但通篇在讲的。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

RULE_VERSION = "r4"
MIN_TRANSCRIPT_HITS = 3


@dataclass(frozen=True)
class Topic:
    name: str
    description: str = ""
    include: tuple[str, ...] = ()  # 同义词、下位概念，命中也算
    exclude: tuple[str, ...] = ()  # 出现在标题里就直接排除
    rule_shortcut: bool = True  # False：不走规则，全部交给大模型

    @property
    def terms(self) -> tuple[str, ...]:
        return tuple(t for t in (self.name, *self.include) if t.strip())


@dataclass(frozen=True)
class RuleResult:
    verdict: str  # relevant / irrelevant / ""（规则下不了结论）
    reason: str = ""


def _ascii_word(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _norm(text: str) -> str:
    """统一大小写和全角半角，去掉空白，方便比较。两个英文单词之间的空格留一个。"""
    out: list[str] = []
    gap = False
    for ch in text or "":
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        if ch.isspace():  # 包括全角空格
            gap = True
            continue
        if gap and out and _ascii_word(out[-1]) and _ascii_word(ch):
            out.append(" ")
        gap = False
        out.append(ch.lower())
    return "".join(out)


def _hits(text: str, terms: tuple[str, ...]) -> list[int]:
    """text里提到这些词的每一处的起始位置。text要先经过_norm。

    纯英文数字的词按整词匹配（「AI」不算在「chair」里）。互相重叠的命中只算一处，
    所以同一个词写成「Python」「python」「ＰＹＴＨＯＮ」三种也不会重复计数。
    """
    spans: list[tuple[int, int]] = []
    for key in filter(None, map(_norm, terms)):
        if all(_ascii_word(c) or c == " " for c in key):
            pattern = rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])"
        else:
            pattern = re.escape(key)
        spans += [m.span() for m in re.finditer(pattern, text)]
    starts: list[int] = []
    last_end = -1
    for start, end in sorted(spans):
        if start >= last_end:
            starts.append(start)
        last_end = max(last_end, end)
    return starts


def _count(text: str, terms: tuple[str, ...]) -> int:
    return len(_hits(text, terms))


def decide(
    topic: Topic, title: str, creator_name: str, tags: list[str], transcript: str
) -> RuleResult:
    if not topic.rule_shortcut:
        return RuleResult("")
    # 博主名字里带关键词不算数（比如「某某英文」发的日常视频），先从标题里拿掉
    clean_title = _norm(title)
    if creator_name.strip():
        # 换成一个分隔符而不是直接删：删掉会把名字两边的字拼在一起，凭空拼出或拆掉一个词
        clean_title = clean_title.replace(_norm(creator_name), "\x00")
    for word in topic.exclude:
        if _count(clean_title, (word,)):
            return RuleResult("irrelevant", f"标题含排除词「{word}」")

    body = _norm(transcript)
    if not body:
        return RuleResult("")  # 没有逐字稿时不靠规则下结论
    # 标签逐个比，不把相邻的标签拼起来
    in_title_or_tags = _count(clean_title, topic.terms) > 0 or any(
        _count(_norm(tag), topic.terms) for tag in tags
    )
    if not in_title_or_tags:
        return RuleResult("")
    if _count(body, tuple(topic.exclude)) > 0:
        return RuleResult("")  # 正文里出现了排除词：交给大模型看上下文
    # 在整篇稿子上找，再看命中落在前、中、后哪一段。先切开再找的话，切口会把单词切成假的整词
    hits = _hits(body, topic.terms)
    parts = {min(2, start * 3 // len(body)) for start in hits}
    if len(hits) >= MIN_TRANSCRIPT_HITS and len(parts) >= 2:
        return RuleResult("relevant", f"标题或标签提到，正文前中后共提到{len(hits)}次")
    return RuleResult("")
