"""为字面检索生成可重建的文本。"""

import re
import unicodedata

_WHITESPACE = re.compile(r"\s+")
_PARAGRAPH_SEPARATOR = "\N{PARAGRAPH SEPARATOR}"
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\N{LINE SEPARATOR}]")
_CAPTION_FIELDS = {"bilibili": "description", "douyin": "desc", "xiaohongshu": "desc"}


def _is_han(char: str) -> bool:
    return char == "〇" or unicodedata.name(char, "").startswith(
        ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
    )


def normalize_text(text: str) -> str:
    """统一宽度、大小写和空白，保留段落边界。"""
    text = unicodedata.normalize("NFKC", text).casefold().strip()

    def replace_whitespace(match: re.Match[str]) -> str:
        whitespace = match.group()
        lines = _LINE_BREAK.findall(whitespace)
        if len(lines) > 1 or _PARAGRAPH_SEPARATOR in whitespace:
            return "\n\n"
        if lines and _is_han(text[match.start() - 1]) and _is_han(text[match.end()]):
            return ""
        return " "

    return _WHITESPACE.sub(replace_whitespace, text)


def _whitespace_replacement(text: str, match: re.Match[str]) -> str:
    whitespace = match.group()
    lines = _LINE_BREAK.findall(whitespace)
    if len(lines) > 1 or _PARAGRAPH_SEPARATOR in whitespace:
        return "\n\n"
    if (lines and match.start() > 0 and match.end() < len(text)
            and _is_han(text[match.start() - 1]) and _is_han(text[match.end()])):
        return ""
    return " "


def normalize_with_offsets(text: str) -> tuple[str, list[int], list[int]] | None:
    """和normalize_text同样的结果，外加每个字对应原文的位置 [起点, 终点)，用来把命中处摘回原文。

    逐字做NFKC，和normalize_text整段做在极少数组合字符上会不同：不同时返回None，调用方退回不映射。
    """
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for i, ch in enumerate(text):
        for piece in unicodedata.normalize("NFKC", ch).casefold():
            chars.append(piece)
            starts.append(i)
            ends.append(i + 1)
    s = "".join(chars)
    lo, hi = 0, len(s)
    while lo < hi and s[lo].isspace():
        lo += 1
    while hi > lo and s[hi - 1].isspace():
        hi -= 1
    s, starts, ends = s[lo:hi], starts[lo:hi], ends[lo:hi]
    out: list[str] = []
    out_starts: list[int] = []
    out_ends: list[int] = []
    last = 0
    for m in _WHITESPACE.finditer(s):
        out.append(s[last:m.start()])
        out_starts += starts[last:m.start()]
        out_ends += ends[last:m.start()]
        rep = _whitespace_replacement(s, m)
        out.append(rep)
        out_starts += [starts[m.start()]] * len(rep)
        out_ends += [ends[m.end() - 1]] * len(rep)
        last = m.end()
    out.append(s[last:])
    out_starts += starts[last:]
    out_ends += ends[last:]
    normalized = "".join(out)
    if normalized != normalize_text(text):
        return None
    return normalized, out_starts, out_ends


def tidy_whitespace(text: str) -> str:
    """原文摘录排成一行：空白压成一个空格，汉字之间的换行去掉（字幕断行），不改字的写法。"""
    text = text.strip()
    return _WHITESPACE.sub(
        lambda m: "" if _whitespace_replacement(text, m) == "" else " ", text
    )


def extract_caption(platform: str, raw: object) -> str:
    """从已知的原始数据结构取正文，保留原始文字和格式。"""
    if not isinstance(raw, dict):
        return ""
    if "local_file" in raw:
        # 导入器会保留清单中显式提供的额外列，包括文案。
        manifest = raw.get("manifest")
        if isinstance(manifest, dict):
            for field in ("caption", "description"):
                caption = manifest.get(field)
                if isinstance(caption, str) and caption.strip():
                    return caption
        return ""

    field = _CAPTION_FIELDS.get(platform)
    if field is None:
        return ""
    caption = raw.get(field)
    return caption if isinstance(caption, str) and caption.strip() else ""
