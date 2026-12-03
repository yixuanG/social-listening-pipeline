"""用临时SQLite库测试搜索校验脚本的命令行协议。"""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from social_listening_pipeline import db
from social_listening_pipeline.models import Comment, Transcript, Video

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_search.py"
VIDEO_ID = "synthetic-video-id"
COMMENT_ID = "synthetic-comment-id"
TITLES = ("甲号标题标记", "乙号标题标记")
COMMENT_MARKER = "评论原文标记"
TRANSCRIPT_MARKER = "逐字稿原文标记"
STALE_MARKER = "过期索引标记"
QUERY = "申论"


@pytest.fixture
def search_db(tmp_path):
    path = tmp_path / "source.db"
    with closing(db.connect(path)) as conn:
        db.init(conn)
        db.upsert_video(conn, Video("channels", VIDEO_ID, "", TITLES[0]))
        db.upsert_video(conn, Video("bilibili", VIDEO_ID, "", TITLES[1]))
        db.replace_comments(
            conn,
            "channels",
            VIDEO_ID,
            [Comment("channels", VIDEO_ID, COMMENT_ID, f"{COMMENT_MARKER}{QUERY}")],
        )
        db.save_transcript(
            conn, Transcript("bilibili", VIDEO_ID, f"{TRANSCRIPT_MARKER}{QUERY}", "external")
        )
    return path


def run_check(path, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(path), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def assert_no_source_data(output):
    for private_value in (
        VIDEO_ID,
        COMMENT_ID,
        *TITLES,
        COMMENT_MARKER,
        TRANSCRIPT_MARKER,
        STALE_MARKER,
    ):
        assert private_value not in output


def test_reports_comment_only_and_missing_transcript_without_printing_source_data(search_db):
    original = search_db.read_bytes()
    result = run_check(search_db, "--query", QUERY, "--query", "纸鹤")

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "命中2条" in result.stdout
    assert "命中0条" in result.stdout
    assert "仅评论1" in result.stdout
    assert "无逐字稿1" in result.stdout
    assert_no_source_data(result.stdout + result.stderr)
    assert search_db.read_bytes() == original


def test_filters_by_platform_with_same_video_id(search_db):
    result = run_check(search_db, "--query", QUERY, "--platform", "channels")

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "命中1条" in result.stdout
    assert "仅评论1" in result.stdout
    assert "无逐字稿1" in result.stdout
    assert_no_source_data(result.stdout + result.stderr)


@pytest.mark.parametrize(
    ("statement", "query", "category"),
    [
        ("DELETE FROM search_text WHERE field = 'comment'", QUERY, "漏搜1"),
        (
            "UPDATE search_text SET text = ? WHERE field = 'title' AND platform = 'channels'",
            "纸鹤",
            "多搜1",
        ),
        ("UPDATE search_text SET field = 'caption' WHERE field = 'comment'", QUERY, "命中来源1"),
        ("UPDATE search_text SET text = ? WHERE field = 'comment'", QUERY, "摘录1"),
    ],
    ids=["missing-video", "unexpected-video", "wrong-field", "wrong-snippet"],
)
def test_v4_reports_drift_without_repairing_source(search_db, statement, query, category):
    with closing(sqlite3.connect(search_db)) as conn, conn:
        params = (f"{STALE_MARKER}{query}",) if "?" in statement else ()
        conn.execute(statement, params)
        assert conn.execute("PRAGMA user_version").fetchone() == (4,)
    corrupted = search_db.read_bytes()

    result = run_check(search_db, "--query", query)

    assert result.returncode == 1, (result.stdout, result.stderr)
    assert category in result.stdout
    assert_no_source_data(result.stdout + result.stderr)
    assert search_db.read_bytes() == corrupted


def test_v3_searches_migrated_copy_and_preserves_source(search_db):
    with closing(sqlite3.connect(search_db)) as conn, conn:
        conn.execute("DROP TABLE search_text")
        conn.execute("PRAGMA user_version=3")
    original = search_db.read_bytes()

    result = run_check(search_db, "--query", QUERY)

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "命中2条" in result.stdout
    assert "仅评论1" in result.stdout
    assert "无逐字稿1" in result.stdout
    assert_no_source_data(result.stdout + result.stderr)
    assert search_db.read_bytes() == original
    with closing(sqlite3.connect(search_db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (3,)
        search_table = conn.execute("SELECT 1 FROM sqlite_master WHERE name='search_text'")
        assert search_table.fetchone() is None


def test_missing_database_exits_two_without_creating_file(tmp_path):
    path = tmp_path / "missing.db"

    result = run_check(path, "--query", QUERY)

    assert result.returncode == 2, (result.stdout, result.stderr)
    assert not path.exists()


def test_empty_database_exits_two(tmp_path):
    path = tmp_path / "empty.db"
    with closing(db.connect(path)) as conn:
        db.init(conn)

    result = run_check(path, "--query", QUERY)

    assert result.returncode == 2, (result.stdout, result.stderr)
