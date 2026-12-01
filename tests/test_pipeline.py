"""用假的采集器测流程：断点续采、跳过、风控停批、连续失败停批。"""

from pathlib import Path

import pytest

from content_pipeline import db, media, pipeline
from content_pipeline.config import Config
from content_pipeline.errors import ItemUnavailable, RiskControl
from content_pipeline.models import Comment, Video
from content_pipeline.throttle import Throttle


class Fake:
    platform = "bilibili"

    def __init__(self, subtitles=(), fail=None):
        self.calls = []
        self.subtitles = set(subtitles)
        self.fail = fail or {}

    def _maybe_fail(self, action, key):
        self.calls.append((action, key))
        if (action, key) in self.fail:
            raise self.fail[(action, key)]

    def refs_for_creator(self, creator):
        return ["BV1", "BV2", "BV3"]

    def refs_for_topic(self, topic, limit):
        return ["av1", "av2"][:limit]

    def video_id_of(self, ref):
        return ref if ref.startswith("BV") else None

    def fetch(self, ref):
        self._maybe_fail("fetch", ref)
        vid = ref.replace("av", "BV")
        v = Video("bilibili", vid, f"https://example.invalid/{vid}", title=vid)
        t = ("字幕文本", "bilibili:zh") if vid in self.subtitles else None
        return pipeline.Fetched(v, None, t)

    def comments(self, video, top_n):
        self._maybe_fail("comments", video.video_id)
        return [Comment("bilibili", video.video_id, "c1", "好", likes=1)]

    def audio(self, video, work_dir):
        self._maybe_fail("audio", video.video_id)
        d = work_dir / f"dl-{video.video_id}"
        d.mkdir(parents=True)
        (d / "a.m4a").write_text("x")
        return d / "a.m4a"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    def fake_convert(src: Path, dst: Path, delete_source=True):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text("mp3")
        return dst

    monkeypatch.setattr(media, "to_speech_audio", fake_convert)
    return Config(data_dir=tmp_path / "data")


def run(conn, cfg, fake, **kw):
    return pipeline.collect(
        conn, cfg, fake, Throttle(0, 0, sleep=lambda s: None), log=lambda m: None, **kw
    )


def test_full_run_then_rerun_makes_no_requests(conn, cfg):
    fake = Fake(subtitles={"BV2"})
    s = run(conn, cfg, fake, creator="1")
    assert (s.found, s.new_videos, s.with_subtitle, s.comments, s.audio) == (3, 3, 1, 3, 2)
    assert ("audio", "BV2") not in fake.calls  # 有字幕的不下音频
    assert not list(cfg.audio_dir.glob("dl-*"))  # 原始下载已清掉
    assert db.pending(conn, "transcript") != []  # BV1、BV3等转写

    again = Fake(subtitles={"BV2"})
    s2 = run(conn, cfg, again, creator="1")
    assert again.calls == [] and s2.already_had == 3 and s2.new_videos == 0
    linked = conn.execute("SELECT COUNT(*) FROM run_videos WHERE run_id=?", (s2.run_id,))
    assert linked.fetchone()[0] == 3


def test_risk_control_stops_the_batch_and_resume_continues(conn, cfg):
    fake = Fake(fail={("fetch", "BV2"): RiskControl("412")})
    s = run(conn, cfg, fake, creator="1")
    assert "412" in s.stopped_reason
    assert ("fetch", "BV3") not in fake.calls
    assert not db.is_done(conn, "bilibili", "BV2", "metadata")  # 风控不算这条视频的问题

    resumed = Fake()
    s2 = run(conn, cfg, resumed, creator="1")
    assert [c for c in resumed.calls if c[0] == "fetch"] == [("fetch", "BV2"), ("fetch", "BV3")]
    assert s2.stopped_reason == "" and db.counts(conn)["videos"] == 3


def test_unavailable_video_is_skipped_for_good(conn, cfg):
    fake = Fake(fail={("fetch", "BV2"): ItemUnavailable("已删除")})
    s = run(conn, cfg, fake, creator="1")
    assert s.skipped == 1 and s.new_videos == 2 and s.stopped_reason == ""
    again = Fake()
    run(conn, cfg, again, creator="1")
    assert again.calls == []


def test_failed_step_is_retried_next_run_without_redoing_others(conn, cfg):
    fake = Fake(fail={("comments", "BV1"): RuntimeError("超时")})
    s = run(conn, cfg, fake, videos=["BV1"])
    assert s.failed == 1 and s.audio == 1
    again = Fake()
    run(conn, cfg, again, videos=["BV1"])
    assert again.calls == [("comments", "BV1")]


def test_three_failures_in_a_row_stop_the_batch(conn, cfg):
    boom = RuntimeError("坏了")
    fake = Fake(fail={("fetch", f"BV{i}"): boom for i in (1, 2, 3)})
    s = run(conn, cfg, fake, creator="1")
    assert "连续3次失败" in s.stopped_reason and s.failed == 3


def test_search_links_are_remembered(conn, cfg):
    run(conn, cfg, Fake(), topic="考研")
    again = Fake()
    s = run(conn, cfg, again, topic="考研")
    assert again.calls == [] and s.already_had == 2
