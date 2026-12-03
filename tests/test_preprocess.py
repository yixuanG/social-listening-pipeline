import pytest

from social_listening_pipeline.preprocess import extract_caption, normalize_text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", ""),
        (" \r\n\t　 ", ""),
        ("　ＡＢＣ１２３：Straße，中文!?  ", "abc123:strasse,中文!?"),
        ("考  公\tAI 课", "考 公 ai 课"),
        ("申\n论", "申论"),
        ("申\r\n\t论\r课", "申论课"),
        ("𠮷\n字，二\n〇", "𠮷字,二〇"),
        ("甲\N{LINE SEPARATOR}乙", "甲乙"),
        ("甲\N{PARAGRAPH SEPARATOR}乙", "甲\n\n乙"),
        ("申\r\n  \r\n\n论", "申\n\n论"),
        ("考公。\n申论、面试", "考公。 申论、面试"),
        ("Hello\nWORLD\n考试", "hello world 考试"),
    ],
)
def test_normalize_text(text, expected):
    assert normalize_text(text) == expected


@pytest.mark.parametrize(
    ("platform", "field"),
    [("bilibili", "description"), ("douyin", "desc"), ("xiaohongshu", "desc")],
)
def test_extract_caption_preserves_text(platform, field):
    caption = "  ＡＩ备考\r\n第二行 #示例话题  "
    raw = {"title": "标题", "tags": ["考公"], field: caption}
    assert extract_caption(platform, raw) == caption


@pytest.mark.parametrize("value", [None, "", " \r\n\t", {}, ["文案"], 42])
def test_extract_caption_ignores_empty_and_non_text_fields(value):
    assert extract_caption("bilibili", {"description": value}) == ""


@pytest.mark.parametrize(
    ("platform", "raw"),
    [
        ("bilibili", None),
        ("bilibili", [{"description": "正文"}]),
        ("bilibili", '{"description": "正文"}'),
        ("bilibili", {"tags": ["考公"], "title": "标题", "desc": "其他字段"}),
        ("douyin", {"description": "其他字段", "author": {"desc": "签名"}}),
        ("xiaohongshu", {"note_card": {"desc": "嵌套文本"}, "tagList": [{"name": "考公"}]}),
        ("channels", {"desc": "未知结构"}),
        ("unknown", {"description": "未知平台"}),
        ("channels", {"local_file": "/fixtures/example.mp4", "manifest": {"title": "标题"}}),
        ("douyin", {"local_file": "/fixtures/example.mp4", "desc": "清单以外的字段"}),
        ("channels", {"local_file": "/fixtures/example.mp4", "manifest": ["正文"]}),
    ],
)
def test_extract_caption_uses_only_known_fields(platform, raw):
    assert extract_caption(platform, raw) == ""


@pytest.mark.parametrize("platform", ["channels", "douyin"])
@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"caption": "正文一", "description": "正文二"}, "正文一"),
        ({"caption": "  ", "description": "正文二"}, "正文二"),
        ({"caption": ["无效"], "description": {"text": "无效"}}, ""),
    ],
)
def test_extract_caption_from_local_manifest(platform, fields, expected):
    raw = {"local_file": "/fixtures/example.mp4", "manifest": {"file": "example.mp4", **fields}}
    assert extract_caption(platform, raw) == expected
