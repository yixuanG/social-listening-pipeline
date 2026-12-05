import pytest

from social_listening_pipeline import db
from social_listening_pipeline import search as index
from social_listening_pipeline.models import Comment, Transcript, Video
from social_listening_pipeline.search import rebuild, search


def test_v3_backfill_is_atomic_runs_once_and_preserves_sources(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "v3.db")
    conn.executescript("""
        CREATE TABLE videos (platform TEXT, video_id TEXT, title TEXT, raw_json TEXT, url TEXT,
                             likes INTEGER, PRIMARY KEY (platform, video_id));
        CREATE TABLE transcripts (platform TEXT, video_id TEXT, text TEXT, source TEXT,
                                  model TEXT, created_at INTEGER, PRIMARY KEY (platform, video_id));
        CREATE TABLE comments (platform TEXT, video_id TEXT, comment_id TEXT, text TEXT,
                               likes INTEGER, PRIMARY KEY (platform, video_id, comment_id));
        INSERT INTO videos VALUES ('bilibili','1','讲ＡＩ','{"description":"作文"}','link',NULL),
                                  ('douyin','1','坏数据','{oops','other',0);
        INSERT INTO comments VALUES ('douyin','1','c','可搜评论',NULL);
        PRAGMA user_version=3;
    """)
    conn.execute(
        "INSERT INTO transcripts VALUES (?,?,?,?,?,?)",
        ("bilibili", "1", "第一段\r\n\r\n学\n习", "external", "model", 74),
    )
    conn.commit()

    def sources():
        return [
            list(conn.execute("SELECT * FROM " + table))
            for table in ("videos", "transcripts", "comments")
        ]

    originals = sources()
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("写入失败")

        patch.setattr(index, "index_metadata", fail)
        with pytest.raises(OSError):
            db.init(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert (
        conn.execute("SELECT name FROM sqlite_master WHERE name='search_text'").fetchone() is None
    )
    db.init(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    for word, field, platform in [
        ("ai", "title", "bilibili"),
        ("学习", "transcript", "bilibili"),
        ("作文", "caption", "bilibili"),
        ("评", "comment", "douyin"),
        ("坏", "title", "douyin"),
    ]:
        (result,) = search(conn, word)
        assert (result.platform, result.hits[0].field) == (platform, field)
    assert sources() == originals
    monkeypatch.setattr(index, "rebuild", lambda _: pytest.fail("v4不应再次回填"))
    db.init(conn)
    conn.close()


def test_search_aggregates_fields_limits_videos_and_takes_context(conn):
    a = Video("bilibili", "same", "first", "申论原题", raw={"description": "晚课讲申论"})
    b = Video("douyin", "same", "second", "申论技巧")  # 没逐字稿
    for v in (b, a):
        db.upsert_video(conn, v)
    body = "开头" * 80 + "第一个申论考点" + "后文" * 80
    db.save_transcript(conn, Transcript(a.platform, a.video_id, body, "external"))
    db.replace_comments(
        conn,
        a.platform,
        a.video_id,
        [
            Comment(a.platform, a.video_id, cid, text)
            for cid, text in [("2", "后续申论"), ("1", "首条申论%_")]
        ],
    )
    (r,) = search(conn, "申论", limit=1)
    assert (r.title, r.url, r.video_id) == (a.title, a.url, a.video_id)
    assert [h.field for h in r.hits] == ["title", "caption", "transcript", "comment"]
    assert "第一个申论考点" in r.hits[2].snippet and len(r.hits[2].snippet) < 80
    assert r.hits[3].snippet == "首条申论%_"
    assert [r.platform for r in search(conn, "申")] == [a.platform, b.platform]
    assert [r.platform for r in search(conn, "申", platform="douyin")] == [b.platform]
    assert [r.platform for r in search(conn, "%_")] == [a.platform]
    assert not search(conn, "原题晚课") and not search(conn, "%_后续")
    assert not search(conn, "' OR 1=1 --")
    with pytest.raises(ValueError):
        search(conn, "　 \n ")
    with pytest.raises(ValueError):
        search(conn, "词", limit=0)


def test_writes_replace_keep_and_rollback_index_with_sources(conn):
    p, vid = "bilibili", "1"
    v = Video(p, vid, "url", "旧标题", raw={"description": "旧文案"})
    db.upsert_video(conn, v)
    db.replace_comments(
        conn, p, vid, [Comment(p, vid, "1", "留存"), Comment(p, vid, "2", "旧评论")]
    )
    db.save_transcript(conn, Transcript(p, vid, "原稿", "external"))
    assert not db.save_transcript(
        conn, Transcript(p, vid, "不应写入", "local"), only_if_absent=True
    )
    assert not search(conn, "不应写入") and search(conn, "原稿")
    v.title, v.raw = "新标题", {}
    with pytest.raises(RuntimeError), db.atomic(conn):
        db.upsert_video(conn, v, commit=False)
        db.replace_comments(conn, p, vid, [], commit=False)
        db.save_transcript(conn, Transcript(p, vid, "新稿", "local"), commit=False)
        assert search(conn, "新稿") and not search(conn, "旧")
        raise RuntimeError("上层回滚")
    assert {h.field for h in search(conn, "旧")[0].hits} == {"title", "caption", "comment"}
    assert search(conn, "原稿") and not search(conn, "新稿")
    db.upsert_video(conn, v)
    db.replace_comments(conn, p, vid, [Comment(p, vid, "2", "新评论")], keep_old=True)
    assert search(conn, "留存") and search(conn, "新评论") and not search(conn, "旧")
    db.replace_comments(conn, p, vid, [])
    assert not search(conn, "留存") and not search(conn, "新评论")
    db.save_transcript(conn, Transcript(p, vid, "新稿", "local"))
    assert search(conn, "新稿") and not search(conn, "原稿")


def test_rebuild_repairs_index_idempotently_without_committing_outer_work(conn):
    db.upsert_video(conn, Video("douyin", "1", "url", "旧标题"))
    conn.execute("UPDATE videos SET title='手改'")
    assert not search(conn, "手改")
    assert rebuild(conn) == 1 and search(conn, "手改")
    conn.rollback()
    assert search(conn, "旧标题") and not search(conn, "手改")
    conn.execute("UPDATE videos SET title='手改'")
    conn.execute("INSERT INTO search_text VALUES ('douyin', '1', 'comment', 'stale', '过时')")
    conn.commit()
    for _ in range(2):
        assert rebuild(conn) == 1 and not conn.in_transaction
        assert search(conn, "手改") and not search(conn, "旧标题") and not search(conn, "过时")


def test_search_skips_caption_when_normalized_text_matches_title(conn):
    db.upsert_video(
        conn,
        Video("douyin", "1", "url1", "贵州省考怎么选岗", raw={"desc": "  贵州省考怎么选岗\n"}),
    )
    db.upsert_video(
        conn,
        Video("douyin", "2", "url2", "ＡＩ申论", raw={"desc": "ai申论"}),
    )
    db.upsert_video(
        conn,
        Video("bilibili", "3", "url3", "贵州省考复盘", raw={"description": "详细讲贵州省考"}),
    )
    (dy_same,) = search(conn, "贵州省考", platform="douyin")
    assert [h.field for h in dy_same.hits] == ["title"]
    (dy_norm,) = search(conn, "ai", platform="douyin")
    assert [h.field for h in dy_norm.hits] == ["title"]
    (bili_diff,) = search(conn, "贵州省考", platform="bilibili")
    assert [h.field for h in bili_diff.hits] == ["title", "caption"]
