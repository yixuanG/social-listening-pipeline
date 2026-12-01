from pathlib import Path

import pytest

from content_pipeline import db, transcribe
from content_pipeline.config import Transcribe as TranscribeConfig
from content_pipeline.models import Transcript, Video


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

    from content_pipeline.transcribe.qwen_mlx import QwenMlx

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

    from content_pipeline.transcribe.qwen_mlx import QwenMlx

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
