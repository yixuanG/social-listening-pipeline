"""用假的采集器测流程：断点续采、跳过、风控停批、连续失败停批。"""

from pathlib import Path

import pytest

from social_listening_pipeline import db, media, pipeline
from social_listening_pipeline.config import Config
from social_listening_pipeline.errors import ItemUnavailable, LoginRequired, RiskControl
from social_listening_pipeline.models import Comment, Video
from social_listening_pipeline.throttle import Throttle


class Fake:
    platform = "bilibili"

    def __init__(self, subtitles=(), fail=None):
        self.calls = []
        self.subtitles = set(subtitles)
        self.fail = fail or {}
        self.comment_set = [Comment("bilibili", "", "c1", "好", likes=1)]

    def _maybe_fail(self, action, key):
        self.calls.append((action, key))
        if (action, key) in self.fail:
            raise self.fail[(action, key)]

    def refs_for_creator(self, creator):
        self.calls.append(("list", creator))
        return ["BV1", "BV2", "BV3"]

    def refs_for_topic(self, topic, limit):
        self.calls.append(("search", topic))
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
        return [
            Comment("bilibili", video.video_id, c.comment_id, c.text, likes=c.likes)
            for c in self.comment_set
        ]

    def audio(self, video, work_dir):
        self._maybe_fail("audio", video.video_id)
        d = work_dir / f"dl-{video.video_id}"
        d.mkdir(parents=True, exist_ok=True)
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
    # 博主的投稿列表每次都要重新取（否则发现不了新视频），但每条视频不再请求
    assert again.calls == [("list", "1")] and s2.already_had == 3 and s2.new_videos == 0
    linked = conn.execute("SELECT COUNT(*) FROM run_videos WHERE run_id=?", (s2.run_id,))
    assert linked.fetchone()[0] == 3


def test_risk_control_stops_the_batch_and_resume_continues(conn, cfg):
    fake = Fake(fail={("fetch", "BV2"): RiskControl("412")})
    s = run(conn, cfg, fake, creator="1")
    assert "412" in s.stopped_reason
    assert ("fetch", "BV3") not in fake.calls
    assert not db.is_done(conn, "bilibili", "BV2", "metadata")  # 风控不算这条视频的问题

    assert conn.execute("SELECT COUNT(*) FROM progress WHERE video_id='BV2'").fetchone()[0] == 0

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
    assert again.calls == [("list", "1")]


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
    assert again.calls == [("search", "考研")] and s.already_had == 2


# ---- 以下每条对应代码审查里指出的一个问题 ----


def test_login_lost_stops_at_once_and_marks_nothing(conn, cfg):
    fake = Fake(fail={("fetch", "BV1"): LoginRequired("登录信息已失效")})
    s = run(conn, cfg, fake, creator="1")
    assert "登录信息已失效" in s.stopped_reason and s.failed == 0
    assert [c for c in fake.calls if c[0] == "fetch"] == [("fetch", "BV1")]
    assert conn.execute("SELECT COUNT(*) FROM progress").fetchone()[0] == 0


def test_interrupted_while_saving_subtitle_leaves_nothing_half_done(conn, cfg, monkeypatch):
    """信息已写、字幕还没写的那一刻被打断：整步都不算做完，下次重做，字幕不会丢。"""
    real = db.save_transcript

    def die(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(db, "save_transcript", die)
    with pytest.raises(KeyboardInterrupt):
        run(conn, cfg, Fake(subtitles={"BV1"}), videos=["BV1"])
    assert db.counts(conn)["videos"] == 0
    assert not db.is_done(conn, "bilibili", "BV1", "metadata")

    monkeypatch.setattr(db, "save_transcript", real)
    again = Fake(subtitles={"BV1"})
    run(conn, cfg, again, videos=["BV1"])
    assert db.counts(conn)["transcripts"] == 1
    assert ("audio", "BV1") not in again.calls


def test_comments_and_their_done_mark_are_written_together(conn, cfg, monkeypatch):
    real = db.mark

    def die_on_comments(conn_, platform, video_id, stage, *a, **k):
        if stage == "comments":
            raise KeyboardInterrupt
        return real(conn_, platform, video_id, stage, *a, **k)

    monkeypatch.setattr(db, "mark", die_on_comments)
    with pytest.raises(KeyboardInterrupt):
        run(conn, cfg, Fake(), videos=["BV1"])
    conn.rollback()
    assert db.counts(conn)["comments"] == 0  # 没有「评论已入库但没记完成」的中间状态


def test_refetching_comments_replaces_instead_of_piling_up(conn, cfg):
    run(conn, cfg, Fake(), videos=["BV1"])
    changed = Fake()
    changed.comment_set = [Comment("bilibili", "", "c9", "新热评", likes=99)]
    run(conn, cfg, changed, videos=["BV1"], refresh=True)
    rows = conn.execute("SELECT comment_id FROM comments WHERE video_id='BV1'").fetchall()
    assert [r[0] for r in rows] == ["c9"]


def test_unavailable_search_link_is_remembered(conn, cfg):
    fake = Fake(fail={("fetch", "av1"): ItemUnavailable("已删除")})
    run(conn, cfg, fake, topic="考研")
    again = Fake(fail={("fetch", "av1"): ItemUnavailable("已删除")})
    run(conn, cfg, again, topic="考研")
    assert ("fetch", "av1") not in again.calls


def test_refresh_picks_up_subtitle_obtained_later(conn, cfg):
    run(conn, cfg, Fake(), videos=["BV1"])  # 第一次没有字幕，下了音频
    assert db.counts(conn)["transcripts"] == 0
    plain = Fake(subtitles={"BV1"})
    run(conn, cfg, plain, videos=["BV1"])
    assert plain.calls == []  # 普通重跑仍然不发请求
    later = Fake(subtitles={"BV1"})
    s = run(conn, cfg, later, videos=["BV1"], refresh=True)
    assert s.with_subtitle == 1 and db.counts(conn)["transcripts"] == 1
    assert ("audio", "BV1") not in later.calls  # 音频不重下
    assert db.counts(conn)["videos"] == 1 and s.new_videos == 0


def test_audio_already_on_disk_is_registered_without_downloading(conn, cfg):
    dst = cfg.audio_dir / "bilibili" / "BV1.mp3"
    dst.parent.mkdir(parents=True)
    dst.write_text("已经转好的音频")
    fake = Fake()
    run(conn, cfg, fake, videos=["BV1"])
    assert ("audio", "BV1") not in fake.calls
    assert db.get_video(conn, "bilibili", "BV1")["audio_path"] == str(dst)


def test_keep_video_moves_original_to_a_known_place(conn, tmp_path, cfg):
    from social_listening_pipeline.config import Limits

    keep = Config(data_dir=cfg.data_dir, limits=Limits(keep_video=True))
    run(conn, keep, Fake(), videos=["BV1"])
    assert (keep.audio_dir / "bilibili" / "original" / "BV1.m4a").exists()
    assert not list(keep.tmp_dir.glob("dl-*"))


def test_wait_is_measured_from_the_end_of_the_previous_step(conn, cfg):
    """上一步本身花了很久，下一步之前仍然要等够间隔。"""
    now = [0.0]
    slept = []

    def sleep(sec):
        slept.append(sec)
        now[0] += sec

    class Slow(Fake):
        def fetch(self, ref):
            now[0] += 100  # 这一步花了100秒
            return super().fetch(ref)

    pipeline.collect(
        conn, cfg, Slow(), Throttle(3, 10, sleep=sleep, clock=lambda: now[0]),
        videos=["BV1"], log=lambda m: None,
    )
    assert len(slept) == 2 and all(3 <= x <= 10 for x in slept)  # 评论前、音频前各等一次


# ---- 第二轮代码审查指出的问题 ----


def test_failed_comment_write_keeps_old_comments(conn, cfg):
    run(conn, cfg, Fake(), videos=["BV1"])
    # 让库拒绝第二条新评论，模拟写到一半出错
    conn.execute(
        "CREATE TRIGGER reject BEFORE INSERT ON comments WHEN NEW.comment_id='bad' "
        "BEGIN SELECT RAISE(ABORT, '拒绝'); END"
    )
    conn.commit()
    broken = Fake()
    broken.comment_set = [
        Comment("bilibili", "", "n1", "新1"),
        Comment("bilibili", "", "bad", "新2"),
    ]
    s = run(conn, cfg, broken, videos=["BV1"], refresh=True)
    assert s.failed == 1
    rows = conn.execute("SELECT comment_id FROM comments WHERE video_id='BV1'").fetchall()
    assert [r[0] for r in rows] == ["c1"]  # 旧评论原样保留，没有半批新评论
    status = conn.execute(
        "SELECT status FROM progress WHERE video_id='BV1' AND stage='comments'"
    ).fetchone()[0]
    assert status == "failed"


def test_fewer_comments_on_refresh_are_merged_not_dropped(conn, cfg):
    full = Fake()
    full.comment_set = [Comment("bilibili", "", f"c{i}", "评论") for i in range(50)]
    run(conn, cfg, full, videos=["BV1"])
    anon = Fake()
    anon.comment_set = [Comment("bilibili", "", "c0", "评论"), Comment("bilibili", "", "new", "新")]
    run(conn, cfg, anon, videos=["BV1"], refresh=True)
    ids = {r[0] for r in conn.execute("SELECT comment_id FROM comments WHERE video_id='BV1'")}
    assert len(ids) == 51 and "new" in ids  # 已有的没丢，新出现的也收了


def test_anonymous_comment_refusal_does_not_stop_other_work(conn, cfg):
    fake = Fake(fail={("comments", "BV1"): ItemUnavailable("这一项需要登录才能取")})
    s = run(conn, cfg, fake, creator="1")
    assert s.stopped_reason == "" and s.new_videos == 3 and s.audio == 3


def test_existing_transcript_means_no_audio_download_on_refresh(conn, cfg):
    from social_listening_pipeline.models import Transcript

    first = Fake(fail={("audio", "BV1"): RuntimeError("567")})
    run(conn, cfg, first, videos=["BV1"])  # 音频失败过
    db.save_transcript(conn, Transcript("bilibili", "BV1", "人工校对稿", "external"))
    later = Fake(subtitles={"BV1"})
    run(conn, cfg, later, videos=["BV1"], refresh=True)
    assert ("audio", "BV1") not in later.calls
    assert db.is_done(conn, "bilibili", "BV1", "audio")


def test_platform_subtitle_does_not_overwrite_existing_transcript(conn, cfg):
    from social_listening_pipeline.models import Transcript

    run(conn, cfg, Fake(), videos=["BV1"])
    db.save_transcript(conn, Transcript("bilibili", "BV1", "人工校对稿", "external"))
    run(conn, cfg, Fake(subtitles={"BV1"}), videos=["BV1"], refresh=True)
    row = conn.execute("SELECT text, source FROM transcripts WHERE video_id='BV1'").fetchone()
    assert tuple(row) == ("人工校对稿", "external")


def test_refresh_retries_a_link_that_was_skipped_before(conn, cfg):
    run(conn, cfg, Fake(fail={("fetch", "av1"): ItemUnavailable("已删除")}), topic="考研")
    back = Fake()
    run(conn, cfg, back, topic="考研", refresh=True)
    assert ("fetch", "av1") in back.calls


def test_keep_video_original_survives_a_failed_conversion(conn, cfg, monkeypatch):
    from social_listening_pipeline.config import Limits

    def broken(src, dst, delete_source=True):
        raise media.MediaError("转码失败")

    monkeypatch.setattr(media, "to_speech_audio", broken)
    keep = Config(data_dir=cfg.data_dir, limits=Limits(keep_video=True))
    s = run(conn, keep, Fake(), videos=["BV1"])
    assert s.failed == 1
    assert (keep.audio_dir / "bilibili" / "original" / "BV1.m4a").exists()


# ---- 最终确认时指出的问题 ----


def test_transcript_added_between_runs_cancels_pending_audio(conn, cfg):
    from social_listening_pipeline.models import Transcript

    run(conn, cfg, Fake(fail={("audio", "BV1"): RuntimeError("失败")}), videos=["BV1"])
    db.save_transcript(conn, Transcript("bilibili", "BV1", "人工稿", "external"))
    again = Fake()
    run(conn, cfg, again, videos=["BV1"])  # 普通续采，不加refresh
    assert again.calls == [] and db.is_done(conn, "bilibili", "BV1", "audio")


# ---- 以下对应换用6.2 Sol后第一轮审查指出的问题 ----


def test_step_finished_after_stop_request_is_not_recorded_as_done(conn, cfg):
    """评论取回来的时候已经收到了停止请求：不写库、不记完成，下次重取。"""
    from social_listening_pipeline import runner

    class StopDuringComments(Fake):
        def comments(self, video, top_n):
            runner.request_stop()
            return super().comments(video, top_n)

    with pytest.raises(KeyboardInterrupt):
        run(conn, cfg, StopDuringComments(), videos=["BV1"])
    assert db.counts(conn)["comments"] == 0
    assert not db.is_done(conn, "bilibili", "BV1", "comments")
    assert db.is_done(conn, "bilibili", "BV1", "metadata")  # 之前已完成的不受影响


def test_error_after_stop_request_is_not_recorded_as_failed(conn, cfg):
    from social_listening_pipeline import runner

    class FailAfterStop(Fake):
        def comments(self, video, top_n):
            runner.request_stop()
            raise RuntimeError("被打断造成的超时")

    with pytest.raises(KeyboardInterrupt):
        run(conn, cfg, FailAfterStop(), videos=["BV1"])
    assert conn.execute(
        "SELECT COUNT(*) FROM progress WHERE video_id='BV1' AND stage='comments'"
    ).fetchone()[0] == 0


def test_metadata_fetched_after_stop_request_is_not_written(conn, cfg):
    from social_listening_pipeline import runner

    class StopDuringFetch(Fake):
        def fetch(self, ref):
            runner.request_stop()
            return super().fetch(ref)

    with pytest.raises(KeyboardInterrupt):
        run(conn, cfg, StopDuringFetch(), videos=["BV1"])
    assert db.counts(conn)["videos"] == 0
