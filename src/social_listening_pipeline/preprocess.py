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
