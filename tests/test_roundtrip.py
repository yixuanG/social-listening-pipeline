"""步骤0的验收：空库建好，一条假数据能存进去再导出来。"""

import csv
import json
from pathlib import Path

from social_listening_pipeline import db, export
from social_listening_pipeline.models import Comment, Transcript
from social_listening_pipeline.platforms import bilibili

FIXTURE = Path(__file__).parent / "fixtures" / "bilibili" / "video_info.json"


def load_info():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_store_and_export(conn, tmp_path):
    info = load_info()
    video = bilibili.normalize_video(info)
    run_id = db.start_run(conn, "bilibili", creator="10000001")
    db.upsert_creator(conn, bilibili.normalize_creator(info))
    assert db.upsert_video(conn, video, run_id) is True
    db.replace_comments(
        conn, "bilibili", video.video_id,
        [Comment("bilibili", video.video_id, "c1", "讲得清楚", likes=12, author_name="观众")],
    )
    db.save_transcript(conn, Transcript("bilibili", video.video_id, "大家好，今天讲……", "local"))
    db.finish_run(conn, run_id)

    csv_path, n = export.export(conn, tmp_path / "out", run_id=run_id)
    assert n == 1
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8-sig")))
    assert rows[0]["标题"] == info["title"]
    assert rows[0]["博主"] == "示例博主"
    assert rows[0]["有逐字稿"] == "是"
    md = next((tmp_path / "out" / "videos").glob("*.md")).read_text(encoding="utf-8")
    assert "大家好，今天讲" in md and "讲得清楚" in md


def test_same_video_is_not_duplicated(conn):
    video = bilibili.normalize_video(load_info())
    assert db.upsert_video(conn, video) is True
    assert db.upsert_video(conn, video) is False
    assert db.counts(conn)["videos"] == 1


def test_resume_skips_finished_stages(conn):
    video = bilibili.normalize_video(load_info())
    db.upsert_video(conn, video)
    assert db.is_done(conn, "bilibili", video.video_id, "metadata")
    assert [r["video_id"] for r in db.pending(conn, "transcript")] == [video.video_id]
    db.mark(conn, "bilibili", video.video_id, "transcript", status="failed", error="超时")
    assert len(db.pending(conn, "transcript")) == 1  # 失败的下次还要做
    db.save_transcript(conn, Transcript("bilibili", video.video_id, "文字", "local"))
    assert db.pending(conn, "transcript") == []


def test_raw_data_is_kept(conn):
    info = load_info()
    db.upsert_video(conn, bilibili.normalize_video(info))
    raw = conn.execute("SELECT raw_json FROM videos").fetchone()[0]
    assert json.loads(raw)["view_count"] == info["view_count"]


def test_old_database_is_upgraded_and_version_bumped(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE videos (
        platform TEXT NOT NULL, video_id TEXT NOT NULL, url TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '', creator_id TEXT NOT NULL DEFAULT '',
        published_at INTEGER, duration_seconds REAL, likes INTEGER, comments_count INTEGER,
        favorites INTEGER, shares INTEGER, views INTEGER, raw_json TEXT NOT NULL DEFAULT '{}',
        audio_path TEXT NOT NULL DEFAULT '', first_run_id INTEGER, PRIMARY KEY (platform, video_id)
    )""")
    old.execute("PRAGMA user_version=1")
    old.commit()
    old.close()
    c = db.connect(path)
    db.init(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"ref_alias", "ref_skips"} <= names


def test_newer_database_is_refused(tmp_path):
    import pytest

    c = db.connect(tmp_path / "new.db")
    c.execute("PRAGMA user_version=99")
    with pytest.raises(db.SchemaMismatch):
        db.init(c)


def test_safe_name_avoids_windows_reserved_names():
    assert export.safe_name("CON") == "_CON"
    assert export.safe_name("nul.") == "_nul"
    assert export.safe_name("考研数学.") == "考研数学"
