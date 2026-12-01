"""不用大模型就能下结论的情况。

规则故意定得很保守：只有证据很足时才直接下结论，其余都交给大模型。
理由：只看「标题里有没有关键词」会放进标题党、博主名字里带这个词的、一词多义的，
也会漏掉标题没提但通篇在讲的。
"""

from __future__ import annotations

from dataclasses import dataclass

RULE_VERSION = "r1"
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


def _norm(text: str) -> str:
    """统一大小写和全角半角，去掉空白，方便比较。"""
    out = []
    for ch in text or "":
        code = ord(ch)
        if code == 0x3000:
            continue
        if 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        if ch.isspace():
            continue
        out.append(ch.lower())
    return "".join(out)


def _count(text: str, terms: tuple[str, ...]) -> int:
    return sum(text.count(_norm(t)) for t in terms if _norm(t))


def decide(
    topic: Topic, title: str, creator_name: str, tags: list[str], transcript: str
) -> RuleResult:
    if not topic.rule_shortcut:
        return RuleResult("")
    # 博主名字里带关键词不算数（比如「某某英文」发的日常视频），先从标题里拿掉
    clean_title = _norm(title)
    if creator_name.strip():
        clean_title = clean_title.replace(_norm(creator_name), "")
    for word in topic.exclude:
        if _norm(word) and _norm(word) in clean_title:
            return RuleResult("irrelevant", f"标题含排除词「{word}」")

    body = _norm(transcript)
    if not body:
        return RuleResult("")  # 没有逐字稿时不靠规则下结论
    in_title_or_tags = _count(clean_title, topic.terms) > 0 or _count(
        _norm(" ".join(tags)), topic.terms
    ) > 0
    if not in_title_or_tags:
        return RuleResult("")
    if _count(body, tuple(topic.exclude)) > 0:
        return RuleResult("")  # 正文里出现了排除词：交给大模型看上下文
    third = max(1, len(body) // 3)
    parts = [body[:third], body[third : 2 * third], body[2 * third :]]
    hits = [_count(p, topic.terms) for p in parts]
    if sum(hits) >= MIN_TRANSCRIPT_HITS and sum(1 for h in hits if h) >= 2:
        return RuleResult(
            "relevant", f"标题或标签提到，正文前中后共提到{sum(hits)}次"
        )
    return RuleResult("")
