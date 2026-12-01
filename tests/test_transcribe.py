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


def test_missing_dependency_gives_install_hint(monkeypatch, tmp_path):
    import builtins

    real = builtins.__import__

    def block(name, *a, **k):
        if name == "mlx_qwen3_asr":
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", block)
    worker = transcribe.make(TranscribeConfig())
    with pytest.raises(transcribe.BackendUnavailable, match="asr-mlx"):
        worker._load()
