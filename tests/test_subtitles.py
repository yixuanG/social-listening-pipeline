from social_listening_pipeline.subtitles import srt_to_text

SRT = """﻿1
00:00:00,000 --> 00:00:02,000
大家好

2
00:00:02,000 --> 00:00:04,500
今天讲<b>一个</b>知识点
第二行

3
00:00:04,500 --> 00:00:06,000
第二行
"""

VTT = """WEBVTT

NOTE 说明

00:00:00.000 --> 00:00:02.000 align:start
你好
"""


def test_srt():
    assert srt_to_text(SRT) == "大家好\n今天讲一个知识点\n第二行"


def test_vtt():
    assert srt_to_text(VTT) == "你好"


def test_text_that_looks_like_a_number_is_kept():
    srt = "1\n00:00:00,000 --> 00:00:01,000\n2026\n"
    assert srt_to_text(srt) == "2026"
