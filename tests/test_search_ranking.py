import pytest

from social_listening_pipeline import db
from social_listening_pipeline.models import Comment, Transcript, Video
from social_listening_pipeline.platforms.xiaohongshu import normalize_video
from social_listening_pipeline.search import SearchHit, search


def test_content_ranks_before_tags_and_comments_before_applying_limit(conn):
    p = "douyin"
    videos = [
        Video("bilibili", "z", "comment-url", "提问"),
        Video(p, "1", "tag-url", "无关正文", raw={"desc": "#贵州省考#贵州公务员"}),
        Video(p, "2", "caption-url", "复习笔记", raw={"desc": "正文讲贵州历年考题"}),
        Video(p, "3", "transcript-url", "讲义", raw={"desc": "#贵州省考"}),
        Video("xiaohongshu", "1", "title-url", "贵州课程"),
    ]
    for video in reversed(videos):
        db.upsert_video(conn, video)
    db.replace_comments(conn, "bilibili", "z", [Comment("bilibili", "z", "c", "评论问贵州")])
    db.save_transcript(conn, Transcript(p, "3", "逐字稿讲贵州", "external"))

    results = search(conn, "贵州")
    assert [(r.platform, r.video_id) for r in results] == [
        (p, "2"),
        (p, "3"),
        ("xiaohongshu", "1"),
        ("bilibili", "z"),
        (p, "1"),
    ]
    assert [r.hits for r in results] == [
        [SearchHit("caption", "正文讲贵州历年考题")],
        [SearchHit("caption", "#贵州省考", tag_only=True), SearchHit("transcript", "逐字稿讲贵州")],
        [SearchHit("title", "贵州课程")],
        [SearchHit("comment", "评论问贵州")],
        [SearchHit("caption", "#贵州省考#贵州公务员", tag_only=True)],
    ]
    assert search(conn, "贵州", limit=1) == results[:1]
    assert search(conn, "贵州", platform=p, limit=2) == results[:2]
    assert (results[0].title, results[0].url) == ("复习笔记", "caption-url")


@pytest.mark.parametrize(
    ("platform", "text", "query"),
    [
        ("xiaohongshu", "复习资料#贵州考公考编[话题]#", "贵州"),
        ("xiaohongshu", "复习资料 #贵州 考公［话题］＃ #备考[话题]#", "贵州 考公"),
        ("douyin", "复习资料#贵州省考#贵州公务员", "贵州公务员"),
        ("douyin", "复习资料 #贵州省考 #贵州公务员", "贵州省考 #贵州公务员"),
        ("douyin", "复习资料#贵州省考#贵州公务员", "#贵州省考#贵州公务员"),
    ],
)
def test_platform_tags_remain_literal_hits_in_title_and_caption(conn, platform, text, query):
    video = Video(platform, "1", "url", text, raw={"desc": f"补充说明 {text}"})
    db.upsert_video(conn, video)

    (result,) = search(conn, query)
    assert result.title == text
    assert [h.field for h in result.hits] == ["title", "caption"]
    assert all(h.tag_only and query in h.snippet for h in result.hits)


@pytest.mark.parametrize(
    ("platform", "tag"),
    [("xiaohongshu", "#贵州考公考编[话题]#"), ("douyin", "#贵州省考#贵州公务员")],
)
def test_title_and_caption_excerpts_prefer_first_body_match(conn, platform, tag):
    gap = "过渡" * 40
    text = f"{tag}，{gap}首先讲贵州真题。{gap}再讲贵州考点。{tag}"
    db.upsert_video(conn, Video(platform, "1", "url", text, raw={"desc": f"{text} 补充说明"}))

    (result,) = search(conn, "贵州")
    assert [h.field for h in result.hits] == ["title", "caption"]
    for hit in result.hits:
        assert not hit.tag_only
        assert "首先讲贵州真题" in hit.snippet
        assert "#" not in hit.snippet


@pytest.mark.parametrize("later_body", [False, True])
def test_truncated_caption_title_keeps_tag_match_marked_as_tag(conn, later_body):
    desc = "复习" * 37 + "#贵州考公考编[话题]#"
    if later_body:
        desc += "\n讲解贵州考公的备考方法。"
    video = normalize_video({"noteId": "1", "desc": desc})
    assert "贵州考公" in video.title and "[话题]#" not in video.title
    db.upsert_video(conn, video)
    db.upsert_video(conn, Video("xiaohongshu", "2", "url", "贵州考公讲解"))

    results = search(conn, "贵州考公")
    candidate = next(r for r in results if r.video_id == "1")
    assert [h.tag_only for h in candidate.hits] == [True, not later_body]
    if not later_body:
        assert search(conn, "贵州考公", limit=1)[0].video_id == "2"


def test_literal_hit_can_cross_tag_boundary(conn):
    text = "复习资料#贵州省考，接着讲题"
    db.upsert_video(conn, Video("douyin", "1", "url", text))

    (result,) = search(conn, "贵州省考,接着")
    assert result.hits == [SearchHit("title", "复习资料#贵州省考,接着讲题")]
