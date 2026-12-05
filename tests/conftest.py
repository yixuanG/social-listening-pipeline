import pytest

from social_listening_pipeline import db
from social_listening_pipeline.mcp_server import Server
from social_listening_pipeline.models import Comment, Creator, Transcript, Video

# 2026-01-13 12:00 北京时间
PUBLISHED = 1768276800


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "data" / "pipeline.db")
    db.init(c)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def clear_stop_request():
    from social_listening_pipeline import runner

    runner.reset_stop()
    yield
    runner.reset_stop()


@pytest.fixture
def library(conn, tmp_path):
    data_dir = tmp_path / "data"
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{data_dir.as_posix()}"\n', encoding="utf-8")
    db.upsert_creator(conn, Creator("bilibili", "u1", "贵州公考"))
    db.upsert_video(conn, Video(
        "bilibili", "BV1", "https://b/BV1", "一个视频讲清楚贵州省考", creator_id="u1",
        published_at=PUBLISHED, likes=261, raw={"description": "省考扫盲"},
    ))
    long_text = "开场寒暄。" + "这里讲申论。" * 3 + "中间" * 2000 + "结尾讲进面分数。"
    db.save_transcript(conn, Transcript("bilibili", "BV1", long_text, "platform_subtitle", "zh"))
    db.replace_comments(conn, "bilibili", "BV1", [
        Comment("bilibili", "BV1", "c1", "进面了！", likes=5, author_name="甲"),
        Comment("bilibili", "BV1", "c2", "求资料", likes=50, author_name="乙"),
    ])
    db.upsert_video(conn, Video(
        "xiaohongshu", "n1", "https://x/n1", "#贵州省考[话题]# 日常",
        raw={"desc": "#贵州省考[话题]# 今天去爬山"},
    ))
    db.upsert_video(conn, Video("douyin", "d1", "https://d/d1", "无关" * 100))
    conn.commit()
    return Server(config)
