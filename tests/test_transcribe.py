from pathlib import Path

import pytest

from social_listening_pipeline import db, transcribe
from social_listening_pipeline.config import Transcribe as TranscribeConfig
from social_listening_pipeline.models import Transcript, Video


class Fake:
    name = "fake-model"

    def __init__(self, fail=()):
        self.seen = []
        self.fail = set(fail)

    def transcribe(self, audio_path: Path) -> str:
        self.seen.append(audio_path.stem)
        if audio_path.stem in self.fail:
            raise RuntimeError("坏音频")
        return f"  {audio_path.stem}的逐字稿  "


def add(conn, tmp_path, vid, audio=True, make_file=True):
    db.upsert_video(
        conn, Video("bilibili", vid, f"https://example.invalid/{vid}", duration_seconds=60)
    )
    if audio:
        f = tmp_path / f"{vid}.mp3"
        if make_file:
            f.write_text("x")
        db.set_audio_path(conn, "bilibili", vid, str(f))


def quiet(conn, worker, **kw):
    return transcribe.run(conn, worker, log=lambda m: None, **kw)


def test_only_videos_with_audio_are_transcribed(conn, tmp_path):
    add(conn, tmp_path, "BV1")
    add(conn, tmp_path, "BV2", audio=False)  # 音频还没下
    add(conn, tmp_path, "BV3")
    db.save_transcript(conn, Transcript("bilibili", "BV3", "已有字幕", "platform_subtitle"))
    fake = Fake()
    s = quiet(conn, fake)
    assert fake.seen == ["BV1"] and s.done == 1
    row = conn.execute(
        "SELECT text, source, model FROM transcripts WHERE video_id='BV1'"
    ).fetchone()
    assert tuple(row) == ("BV1的逐字稿", "local", "fake-model")
    # 没有音频的那条不能被记成失败
    assert conn.execute(
        "SELECT COUNT(*) FROM progress WHERE video_id='BV2' AND stage='transcript'"
    ).fetchone()[0] == 0


def test_rerun_does_nothing(conn, tmp_path):
    add(conn, tmp_path, "BV1")
    quiet(conn, Fake())
    again = Fake()
    assert quiet(conn, again).done == 0 and again.seen == []


def test_one_bad_audio_does_not_stop_the_rest_and_is_retried_later(conn, tmp_path):
    for v in ("BV1", "BV2", "BV3"):
        add(conn, tmp_path, v)
    s = quiet(conn, Fake(fail={"BV2"}))
    assert (s.done, s.failed) == (2, 1)
    again = Fake()
    quiet(conn, again)
    assert again.seen == ["BV2"]


def test_missing_audio_file_is_reported(conn, tmp_path):
    add(conn, tmp_path, "BV1", make_file=False)
    fake = Fake()
    s = quiet(conn, fake)
    assert s.missing_audio == 1 and fake.seen == []


def test_empty_result_counts_as_failure(conn, tmp_path):
    add(conn, tmp_path, "BV1")

    class Empty(Fake):
        def transcribe(self, audio_path):
            return "   "

    s = quiet(conn, Empty())
    assert s.failed == 1 and db.counts(conn)["transcripts"] == 0


def test_interrupt_keeps_finished_work(conn, tmp_path):
    for v in ("BV1", "BV2"):
        add(conn, tmp_path, v)

    class Stop(Fake):
        def transcribe(self, audio_path):
            if audio_path.stem == "BV2":
                raise KeyboardInterrupt
            return super().transcribe(audio_path)

    with pytest.raises(KeyboardInterrupt):
        quiet(conn, Stop())
    assert db.counts(conn)["transcripts"] == 1
    assert [r["video_id"] for r in db.pending_transcripts(conn)] == ["BV2"]


def test_limit(conn, tmp_path):
    for v in ("BV1", "BV2", "BV3"):
        add(conn, tmp_path, v)
    fake = Fake()
    assert quiet(conn, fake, limit=2).done == 2 and len(fake.seen) == 2


def test_unknown_backend():
    with pytest.raises(transcribe.BackendUnavailable):
        transcribe.make(TranscribeConfig(backend="nope"))


# ---- 以下每条对应代码审查里指出的一个问题 ----


def block_mlx(monkeypatch):
    import builtins

    real = builtins.__import__

    def block(name, *a, **k):
        if name == "mlx_qwen3_asr":
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", block)


def test_missing_dependency_stops_the_batch_before_touching_anything(conn, tmp_path, monkeypatch):
    """走公开入口：没装依赖时整批停下并给出安装提示，不给任何一条音频记失败。"""
    block_mlx(monkeypatch)
    for v in ("BV1", "BV2"):
        add(conn, tmp_path, v)
    worker = transcribe.make(TranscribeConfig())
    with pytest.raises(transcribe.BackendUnavailable, match="asr-mlx"):
        quiet(conn, worker)
    assert conn.execute(
        "SELECT COUNT(*) FROM progress WHERE stage='transcript'"
    ).fetchone()[0] == 0


def test_empty_language_is_refused():
    with pytest.raises(transcribe.BackendUnavailable, match="language"):
        transcribe.make(TranscribeConfig(language="  "))


def test_truncated_result_is_not_saved_as_done(conn, tmp_path, monkeypatch):
    import sys
    import types

    from social_listening_pipeline.transcribe.qwen_mlx import QwenMlx

    class Result:
        text = "只转了一半"
        truncated = True

    fake_lib = types.SimpleNamespace(
        load_model=lambda model_id: (object(), None), transcribe=lambda path, **kw: Result()
    )
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", fake_lib)
    add(conn, tmp_path, "BV1")
    s = quiet(conn, QwenMlx("m", "Chinese"))
    assert s.failed == 1 and db.counts(conn)["transcripts"] == 0
    assert [r["video_id"] for r in db.pending_transcripts(conn)] == ["BV1"]  # 下次还会再转


def test_complete_result_passes_language_and_context(conn, tmp_path, monkeypatch):
    import sys
    import types

    from social_listening_pipeline.transcribe.qwen_mlx import QwenMlx

    seen = {}

    class Result:
        text = "完整的稿子"
        truncated = False

    def fake_transcribe(path, **kw):
        seen.update(kw)
        return Result()

    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", types.SimpleNamespace(
        load_model=lambda model_id: ("模型", None), transcribe=fake_transcribe
    ))
    add(conn, tmp_path, "BV1")
    assert quiet(conn, QwenMlx("m", "Chinese", "滴妹")).done == 1
    assert seen == {"model": "模型", "language": "Chinese", "context": "滴妹"}


def test_transcript_written_meanwhile_by_someone_else_is_kept(conn, tmp_path):
    """转写进行中，另一个连接（比如同时在跑的采集）写入了平台字幕：不能被盖掉。"""
    add(conn, tmp_path, "BV1")
    other = db.connect(Path(conn.execute("PRAGMA database_list").fetchone()[2]))

    class Slow(Fake):
        def transcribe(self, audio_path):
            db.save_transcript(
                other, Transcript("bilibili", "BV1", "平台字幕", "platform_subtitle")
            )
            return super().transcribe(audio_path)

    s = quiet(conn, Slow())
    other.close()
    row = conn.execute("SELECT text, source FROM transcripts WHERE video_id='BV1'").fetchone()
    assert tuple(row) == ("平台字幕", "platform_subtitle")
    assert s.done == 0 and s.kept_existing == 1


def test_a_failing_item_does_not_block_the_queue_under_a_limit(conn, tmp_path):
    add(conn, tmp_path, "BV1", make_file=False)  # 音频丢了，总是失败
    add(conn, tmp_path, "BV2")
    quiet(conn, Fake(), limit=1)
    second = Fake()
    quiet(conn, second, limit=1)
    assert second.seen == ["BV2"]


def test_missing_audio_can_be_retried_once_the_file_is_back(conn, tmp_path):
    add(conn, tmp_path, "BV1", make_file=False)
    quiet(conn, Fake())
    (tmp_path / "BV1.mp3").write_text("x")
    assert quiet(conn, Fake()).done == 1


def test_limit_must_be_positive(conn):
    with pytest.raises(ValueError):
        db.pending_transcripts(conn, 0)


def test_missing_dependency_gives_install_hint(monkeypatch, tmp_path):
    block_mlx(monkeypatch)
    worker = transcribe.make(TranscribeConfig())
    with pytest.raises(transcribe.BackendUnavailable, match="asr-mlx"):
        worker._load()


# ---- 以下对应换用6.2 Sol后第一轮审查指出的问题 ----


def test_local_failure_does_not_mark_an_existing_transcript_as_failed(conn, tmp_path):
    """转写期间别人写入了平台字幕，随后本地转写失败：那份字幕的状态不能被改成失败。"""
    add(conn, tmp_path, "BV1")
    other = db.connect(Path(conn.execute("PRAGMA database_list").fetchone()[2]))

    class FailAfterSubtitleArrives(Fake):
        def transcribe(self, audio_path):
            db.save_transcript(
                other, Transcript("bilibili", "BV1", "平台字幕", "platform_subtitle")
            )
            raise transcribe.Truncated("没转完")

    s = quiet(conn, FailAfterSubtitleArrives())
    other.close()
    assert (s.failed, s.kept_existing) == (0, 1)
    assert db.is_done(conn, "bilibili", "BV1", "transcript")
    assert db.pending_transcripts(conn) == []  # 不会再被拿去转


def test_failed_items_take_turns_under_a_limit(conn, tmp_path):
    import time

    for v in ("BV1", "BV2", "BV3"):
        add(conn, tmp_path, v)
    seen = []
    for _ in range(6):
        fake = Fake(fail={"BV1", "BV2", "BV3"})
        quiet(conn, fake, limit=1)
        seen += fake.seen
        time.sleep(0.005)  # 连着跑，间隔只有几毫秒
    # 三条都失败过之后继续轮流，而不是总盯着第一条
    assert seen == ["BV1", "BV2", "BV3", "BV1", "BV2", "BV3"]


def test_chinese_config_with_almost_no_chinese_output_is_refused(conn, tmp_path):
    add(conn, tmp_path, "BV1")

    class Translated(Fake):
        language = "Chinese"

        def transcribe(self, audio_path):
            return "Hello, I am introducing a song today. It reached number one on the chart."

    s = quiet(conn, Translated())
    assert s.failed == 1 and db.counts(conn)["transcripts"] == 0
    assert "language" in s.errors[0]


def test_mixed_chinese_and_english_is_accepted():
    mixed = "今天介绍The Chainsmokers的Closer，这是一首EDM电子舞风的歌曲。"
    transcribe.check_language(mixed, "Chinese")
    transcribe.check_language("Hello world, this is a fully English talk about music.", "English")
    transcribe.check_language("OK", "Chinese")  # 太短，不判断


def test_empty_queue_does_not_load_the_model(conn):
    class MustNotPrepare(Fake):
        def prepare(self):
            raise AssertionError("没有待转写的音频时不该加载模型")

    assert quiet(conn, MustNotPrepare()).done == 0


def test_bad_model_gives_a_readable_error(monkeypatch):
    import sys
    import types

    from social_listening_pipeline.transcribe.qwen_mlx import QwenMlx

    def boom(model_id):
        raise OSError("找不到模型文件")

    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", types.SimpleNamespace(load_model=boom))
    with pytest.raises(transcribe.BackendUnavailable, match="model"):
        QwenMlx("不存在的模型", "Chinese").prepare()


def test_database_busy_on_save_skips_that_item_only(conn, tmp_path, monkeypatch):
    import sqlite3

    for v in ("BV1", "BV2"):
        add(conn, tmp_path, v)
    real = db.save_transcript
    calls = []

    def busy_once(conn_, t, **kw):
        calls.append(t.video_id)
        if t.video_id == "BV1":
            raise sqlite3.OperationalError("database is locked")
        return real(conn_, t, **kw)

    monkeypatch.setattr(db, "save_transcript", busy_once)
    s = quiet(conn, Fake())
    assert (s.done, s.failed) == (1, 1)
    assert [r["video_id"] for r in db.pending_transcripts(conn)] == ["BV1"]


# ---- 以下对应6.2 Sol第二轮审查指出的问题 ----


def test_subtitle_saved_between_check_and_failure_mark_is_not_marked_failed(conn, tmp_path):
    """另一个连接正好在「看有没有稿子」和「记失败」之间写入了平台字幕。

    判断和写入是同一条语句，所以不管它落在哪一刻，都不会留下「有完整稿子、状态是失败」的记录。
    """
    add(conn, tmp_path, "BV1")
    other = db.connect(Path(conn.execute("PRAGMA database_list").fetchone()[2]))
    real_rollback_then_mark = db.mark_transcript_failed

    def subtitle_arrives_just_before_the_statement(conn_, platform, video_id, error):
        db.save_transcript(other, Transcript(platform, video_id, "平台字幕", "platform_subtitle"))
        return real_rollback_then_mark(conn_, platform, video_id, error)

    import social_listening_pipeline.db as db_mod

    orig = db_mod.mark_transcript_failed
    db_mod.mark_transcript_failed = subtitle_arrives_just_before_the_statement
    try:
        s = quiet(conn, Fake(fail={"BV1"}))
    finally:
        db_mod.mark_transcript_failed = orig
        other.close()
    assert (s.failed, s.kept_existing) == (0, 1)
    assert db.is_done(conn, "bilibili", "BV1", "transcript")
    assert db.pending_transcripts(conn) == []


def test_mark_transcript_failed_is_a_single_conditional_statement(conn, tmp_path):
    add(conn, tmp_path, "BV1")
    assert db.mark_transcript_failed(conn, "bilibili", "BV1", "坏了") is True
    db.save_transcript(conn, Transcript("bilibili", "BV1", "稿子", "platform_subtitle"))
    assert db.mark_transcript_failed(conn, "bilibili", "BV1", "又坏了") is False
    assert db.is_done(conn, "bilibili", "BV1", "transcript")


def test_database_busy_while_recording_failure_does_not_stop_the_batch(conn, tmp_path, monkeypatch):
    import sqlite3

    for v in ("BV1", "BV2"):
        add(conn, tmp_path, v)
    real = db.mark_transcript_failed

    def busy_for_first(conn_, platform, video_id, error):
        if video_id == "BV1":
            raise sqlite3.OperationalError("database is locked")
        return real(conn_, platform, video_id, error)

    monkeypatch.setattr(db, "mark_transcript_failed", busy_for_first)
    fake = Fake(fail={"BV1"})
    s = quiet(conn, fake)
    assert fake.seen == ["BV1", "BV2"] and s.done == 1 and s.failed == 1


# ---- 以下对应6.2 Sol第三轮审查指出的问题 ----


def test_ctrl_c_swallowed_by_a_database_wait_still_stops_the_batch(conn, tmp_path, monkeypatch):
    """等数据库锁时按了Ctrl-C：数据库那一层把它变成了「库被占用」错误。

    不能因此接着转下一条，必须停下。
    """
    import os
    import signal
    import sqlite3

    for v in ("BV1", "BV2"):
        add(conn, tmp_path, v)

    def interrupted_while_waiting(conn_, platform, video_id, error):
        # 模拟：信号到达，处理函数照常抛出打断，但被数据库那一层吃掉，换成了库忙错误
        try:
            os.kill(os.getpid(), signal.SIGINT)
            for _ in range(1000):
                pass
        except KeyboardInterrupt:
            pass
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "mark_transcript_failed", interrupted_while_waiting)
    fake = Fake(fail={"BV1"})
    with pytest.raises(KeyboardInterrupt):
        quiet(conn, fake)
    assert fake.seen == ["BV1"]  # 没有接着转第二条
    assert db.counts(conn)["transcripts"] == 0


def test_interrupt_watch_restores_the_previous_handler(conn):
    import signal

    before = signal.getsignal(signal.SIGINT)
    quiet(conn, Fake())
    assert signal.getsignal(signal.SIGINT) is before


def test_progress_write_failure_is_reported(conn, tmp_path, monkeypatch):
    import sqlite3

    add(conn, tmp_path, "BV1")

    def readonly(conn_, platform, video_id, error):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(db, "mark_transcript_failed", readonly)
    lines = []
    transcribe.run(conn, Fake(fail={"BV1"}), log=lines.append)
    assert any("进度没有记上" in line and "readonly" in line for line in lines)


# ---- 以下对应6.2 Sol第四轮确认指出的问题 ----


def test_interrupt_in_the_middle_of_saving_leaves_nothing_uncommitted(conn, tmp_path, monkeypatch):
    """存逐字稿存到一半被打断：调用方之后再提交，也不能把半截内容存进去。"""
    add(conn, tmp_path, "BV1")

    def half_written_then_interrupted(conn_, t, **kw):
        conn_.execute(
            "INSERT INTO transcripts (platform, video_id, text, source, model, created_at) "
            "VALUES (?,?,?,?,?,0)", (t.platform, t.video_id, t.text, t.source, t.model),
        )
        raise KeyboardInterrupt  # 还没来得及记完成、也没提交

    monkeypatch.setattr(db, "save_transcript", half_written_then_interrupted)
    with pytest.raises(KeyboardInterrupt):
        quiet(conn, Fake())
    conn.commit()  # 调用方接着用这个连接
    assert db.counts(conn)["transcripts"] == 0


def test_interrupt_in_the_middle_of_recording_failure_leaves_nothing(conn, tmp_path, monkeypatch):
    add(conn, tmp_path, "BV1")

    def half_written_then_interrupted(conn_, platform, video_id, error):
        conn_.execute(
            "INSERT OR REPLACE INTO progress (platform, video_id, stage, status, error, updated_at)"
            " VALUES (?,?,'transcript','failed',?,0)", (platform, video_id, error),
        )
        raise KeyboardInterrupt

    monkeypatch.setattr(db, "mark_transcript_failed", half_written_then_interrupted)
    with pytest.raises(KeyboardInterrupt):
        quiet(conn, Fake(fail={"BV1"}))
    conn.commit()
    assert conn.execute(
        "SELECT COUNT(*) FROM progress WHERE stage='transcript'"
    ).fetchone()[0] == 0


def test_interrupt_caught_elsewhere_still_prevents_saving_the_last_item(conn, tmp_path):
    """处理函数没有抛出打断（比如调用方自己装的函数只是记一笔）：最后一条也不能照常存下。"""
    import os
    import signal

    add(conn, tmp_path, "BV1")
    noted = []
    before = signal.signal(signal.SIGINT, lambda s, f: noted.append(s))

    class InterruptedDuringLast(Fake):
        def transcribe(self, audio_path):
            os.kill(os.getpid(), signal.SIGINT)
            for _ in range(1000):
                pass
            return super().transcribe(audio_path)

    try:
        with pytest.raises(KeyboardInterrupt):
            quiet(conn, InterruptedDuringLast())
    finally:
        signal.signal(signal.SIGINT, before)
    assert noted and db.counts(conn)["transcripts"] == 0


def test_ignored_sigint_stays_ignored(conn, tmp_path):
    import os
    import signal

    add(conn, tmp_path, "BV1")
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)

    class SignalDuring(Fake):
        def transcribe(self, audio_path):
            os.kill(os.getpid(), signal.SIGINT)
            return super().transcribe(audio_path)

    try:
        assert quiet(conn, SignalDuring()).done == 1  # 调用方要忽略，就照常做完
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGINT, before)
