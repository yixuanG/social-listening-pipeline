import io
import json
import sqlite3
import subprocess
import sys

import pytest

from social_listening_pipeline import db
from social_listening_pipeline.mcp_server import TOOLS, Server, serve
from social_listening_pipeline.models import Comment, Creator, Transcript, Video

# 2026-01-13 12:00 北京时间
PUBLISHED = 1768276800


def call(server, name, args=None):
    result = server.call_tool(name, args or {})
    assert not result.get("isError"), result
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"]


def error_text(server, name, args):
    result = server.call_tool(name, args)
    assert result["isError"]
    return result["content"][0]["text"]


def test_search_separates_evidence_from_tag_only_leads(library):
    out = call(library, "search_videos", {"query": "贵州省考"})
    assert out["matched_videos"] == 2
    assert (out["evidence_videos"], out["lead_only_videos"]) == (1, 1)
    first, second = out["results"]
    assert (first["video_id"], first["evidence"]) == ("BV1", "正文证据")
    assert first["creator"] == "贵州公考" and first["published"] == "2026-01-13"
    assert first["has_transcript"] is True and first["platform_name"] == "B站"
    assert second["evidence"] == "仅线索"
    assert all("仅话题标签" in h["source"] for h in second["hits"])


def test_search_counts_everything_but_returns_limit(library):
    out = call(library, "search_videos", {"query": "贵州省考", "limit": 1})
    assert out["matched_videos"] == 2 and out["returned"] == 1
    assert out["by_platform"] == {"B站": 1, "小红书": 1}


def test_search_pages_past_the_limit(library):
    first = call(library, "search_videos", {"query": "贵州省考", "limit": 1})
    assert first["matched_videos"] > 1 and first["offset"] == 0 and first["next_offset"] == 1
    seen = [(r["platform"], r["video_id"]) for r in first["results"]]
    offset = first["next_offset"]
    while offset is not None:
        page = call(library, "search_videos", {"query": "贵州省考", "limit": 1, "offset": offset})
        assert page["offset"] == offset and page["matched_videos"] == first["matched_videos"]
        seen += [(r["platform"], r["video_id"]) for r in page["results"]]
        offset = page["next_offset"]
    assert len(seen) == len(set(seen)) == first["matched_videos"]
    past = call(library, "search_videos", {"query": "贵州省考", "offset": 999})
    assert past["results"] == [] and past["next_offset"] is None


def test_search_hints_when_nothing_or_only_leads(library):
    assert "换更短" in call(library, "search_videos", {"query": "不存在的词"})["note"]
    lead = call(library, "search_videos", {"query": "贵州省考", "platform": "xiaohongshu"})
    assert "不能说明" in lead["note"]


def test_long_titles_are_shortened_in_lists(library):
    out = call(library, "list_videos", {"platform": "douyin"})
    assert out["videos"][0]["title"].endswith("…")
    assert len(out["videos"][0]["title"]) == 81
    full = call(library, "get_video", {"platform": "douyin", "video_id": "d1"})
    assert full["title"] == "无关" * 100


def test_get_video_pages_transcript_and_sorts_comments(library):
    out = call(library, "get_video", {"platform": "bilibili", "video_id": "BV1",
                                      "transcript_chars": 100, "comments_limit": 1})
    t = out["transcript"]
    assert t["source"] == "平台字幕" and t["offset"] == 0 and len(t["text"]) == 100
    assert t["next_offset"] == 100
    assert out["caption"] == "省考扫盲"
    assert [c["author"] for c in out["comments"]] == ["乙"]

    rest = call(library, "get_video", {"platform": "bilibili", "video_id": "BV1",
                                       "transcript_offset": 100, "transcript_chars": 30000})
    assert rest["transcript"]["next_offset"] is None
    assert t["text"] + rest["transcript"]["text"] == (
        call(library, "get_video", {"platform": "bilibili", "video_id": "BV1",
                                    "transcript_chars": 30000})["transcript"]["text"]
    )


def test_get_video_without_transcript_or_comments(library):
    out = call(library, "get_video", {"platform": "xiaohongshu", "video_id": "n1",
                                      "comments_limit": 0})
    assert out["transcript"] is None and "comments" not in out
    assert out["likes"] is None  # 平台没给的数字留空，不是0


def test_find_in_video_reports_every_place_without_repeating(library):
    out = call(library, "find_in_video", {"platform": "bilibili", "video_id": "BV1",
                                          "query": "申论", "context_chars": 20})
    assert out["counts"] == {"逐字稿": 3}
    # 三处挨得很近，落在同一段摘录里
    assert len(out["hits"]) == 1 and out["hits"][0]["at_percent"] == 0

    far = call(library, "find_in_video", {"platform": "bilibili", "video_id": "BV1",
                                          "query": "进面"})
    sources = [h["source"] for h in far["hits"]]
    assert sources == ["逐字稿", "评论"]
    assert far["hits"][0]["at_percent"] > 90
    assert far["hits"][1]["author"] == "甲"


def test_find_in_video_respects_max_hits(library):
    out = call(library, "find_in_video", {"platform": "bilibili", "video_id": "BV1",
                                          "query": "中间", "context_chars": 10, "max_hits": 2})
    assert len(out["hits"]) == 2 and out["counts"]["逐字稿"] == 2000


def test_find_in_video_counts_comments_after_excerpts_run_out(library):
    out = call(library, "find_in_video", {"platform": "bilibili", "video_id": "BV1",
                                          "query": "进面", "max_hits": 1})
    assert [h["source"] for h in out["hits"]] == ["逐字稿"]
    assert out["counts"] == {"逐字稿": 1, "评论": 1}


def test_list_videos_filters(library, conn):
    run = db.start_run(conn, "bilibili", topic="贵州考公")
    db.link_run(conn, run, "bilibili", "BV1")
    conn.commit()
    in_run = call(library, "list_videos", {"run_id": run})["videos"]
    assert [v["video_id"] for v in in_run] == ["BV1"]
    assert call(library, "list_videos", {"creator": "公考"})["total"] == 1
    assert call(library, "list_videos", {"has_transcript": False})["total"] == 2
    page = call(library, "list_videos", {"limit": 2})
    assert page["total"] == 3 and page["next_offset"] == 2
    assert page["videos"][0]["video_id"] == "BV1"  # 有发布时间的排前


def test_overview(library):
    out = call(library, "library_overview")
    assert out["total_videos"] == 3
    bili = next(p for p in out["platforms"] if p["platform"] == "bilibili")
    assert (bili["videos"], bili["with_transcript"], bili["comments"]) == (1, 1, 2)


@pytest.mark.parametrize("name,args,expected", [
    ("search_videos", {"query": "  "}, "不能为空"),
    ("search_videos", {"query": "申论", "limit": 0}, "limit"),
    ("search_videos", {"query": "申论", "platform": "weibo"}, "不认识的平台"),
    ("search_videos", {"query": 3}, "要是文字"),
    ("get_video", {"platform": "bilibili", "video_id": "nope"}, "库里没有"),
    ("get_video", {"platform": "bilibili"}, "缺少参数video_id"),
    ("list_videos", {"has_transcript": "yes"}, "true或false"),
    ("list_videos", {"offset": 2**70}, "offset"),
    ("list_videos", {"run_id": True}, "要是整数"),
    ("get_video", {"platform": "bilibili", "video_id": "BV1", "transcript_offset": -1},
     "transcript_offset"),
])
def test_bad_arguments_come_back_as_tool_errors(library, name, args, expected):
    assert expected in error_text(library, name, args)


def test_does_not_write_to_the_library(library, conn):
    before = conn.execute("SELECT COUNT(*) FROM search_text").fetchone()[0]
    for name, args in [("search_videos", {"query": "申论"}), ("library_overview", {}),
                       ("get_video", {"platform": "bilibili", "video_id": "BV1"})]:
        call(library, name, args)
    assert conn.execute("SELECT COUNT(*) FROM search_text").fetchone()[0] == before
    with pytest.raises(sqlite3.OperationalError):
        library.library.open().execute("DELETE FROM videos")


def test_missing_or_old_library_is_explained(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    server = Server(config)
    assert "cpipe init" in error_text(server, "library_overview", {})
    assert not (tmp_path / "data" / "pipeline.db").exists()  # 不替用户建库

    (tmp_path / "data").mkdir()
    old = sqlite3.connect(tmp_path / "data" / "pipeline.db")
    old.execute("PRAGMA user_version=3")
    old.close()
    assert "cpipe status" in error_text(server, "library_overview", {})


def test_bad_config_is_reported_per_call(tmp_path):
    server = Server(tmp_path / "missing.toml")
    assert "配置有问题" in error_text(server, "library_overview", {})


def external_assets(html: str) -> list[str]:
    """真正的标签里引用的外部脚本和样式（脚本内容里的字符串不算）。"""
    from html.parser import HTMLParser

    found: list[str] = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "script" and a.get("src"):
                found.append(a["src"])
            if tag == "link" and a.get("rel") == "stylesheet":
                found.append(a.get("href") or "")

    Parser().feed(html)
    return found


def rpc(server, message):
    reply = server.respond(json.dumps(message, ensure_ascii=False))
    return reply


def test_protocol_handshake_and_tool_list(library):
    reply = rpc(library, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18"}})
    result = reply["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert "resources" in result["capabilities"]
    assert "search_videos" in result["instructions"]
    unknown = rpc(library, {"jsonrpc": "2.0", "id": 2, "method": "initialize",
                            "params": {"protocolVersion": "1999-01-01"}})
    assert unknown["result"]["protocolVersion"] == "2025-06-18"

    tools = rpc(library, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})["result"]["tools"]
    assert [t["name"] for t in tools] == [t["name"] for t in TOOLS]
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    assert all(t["inputSchema"]["type"] == "object" for t in tools)


def test_protocol_errors(library):
    assert rpc(library, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert rpc(library, {"jsonrpc": "2.0", "id": 1, "method": "nope"})["error"]["code"] == -32601
    bad_tool = rpc(library, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "drop_table", "arguments": {}}})
    assert bad_tool["error"]["code"] == -32602
    assert library.respond("{not json")["error"]["code"] == -32700
    assert rpc(library, {"jsonrpc": "2.0", "id": 3, "method": "ping"})["result"] == {}
    assert rpc(library, {"jsonrpc": "2.0", "id": 4, "method": "prompts/list"})["result"] == {
        "prompts": []
    }


def test_serve_writes_only_protocol_messages(library, monkeypatch, capsys):
    def noisy(*args, **kwargs):
        print("这行不能进标准输出")
        return {"x": 1}

    monkeypatch.setitem(
        sys.modules["social_listening_pipeline.mcp_server"].HANDLERS, "search_videos", noisy
    )
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "search_videos", "arguments": {"query": "申论"}}},
    ]
    stdin = io.BytesIO(
        b"\n".join(json.dumps(m, ensure_ascii=False).encode() for m in lines) + b"\n\n"
    )
    stdout = io.BytesIO()
    serve(library.library.config_path, stdin=stdin, stdout=stdout)
    replies = [json.loads(line) for line in stdout.getvalue().decode().splitlines()]
    assert [r["id"] for r in replies] == [1, 2]
    assert "这行不能进标准输出" in capsys.readouterr().err


def test_cli_runs_as_stdio_server(library):
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "search_videos", "arguments": {"query": "贵州省考"}}},
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "social_listening_pipeline.cli", "mcp",
         "--config", str(library.library.config_path)],
        input="\n".join(json.dumps(m, ensure_ascii=False) for m in messages).encode(),
        capture_output=True, timeout=60, check=True,
    )
    replies = [json.loads(line) for line in proc.stdout.decode().splitlines()]
    assert replies[1]["result"]["structuredContent"]["matched_videos"] == 2


def test_print_config_points_back_to_this_command(tmp_path):
    config = tmp_path / "config.toml"
    proc = subprocess.run(
        [sys.executable, "-m", "social_listening_pipeline.cli", "mcp", "--config", str(config),
         "--print-config"],
        capture_output=True, timeout=60, check=True,
    )
    entry = json.loads(proc.stdout)["mcpServers"]["social-listening"]
    assert entry["command"] == sys.executable
    assert entry["args"][-3:] == ["mcp", "--config", str(config.resolve())]


def test_relevance_includes_legacy_rows_and_skips_failed(library, conn):
    db.save_relevance(conn, "bilibili", "BV1", "贵州考公", "partial", "提到省考", "m", "llm", "h")
    # 旧版本的结论：只有is_relevant，没有三档
    conn.execute("""INSERT INTO relevance (platform, video_id, topic, is_relevant, reason, status)
                    VALUES ('bilibili', 'BV1', '申论', 0, '旧结论', 'done')""")
    db.mark_relevance_failed(conn, "bilibili", "BV1", "进面", "超时")
    conn.commit()
    out = call(library, "get_video", {"platform": "bilibili", "video_id": "BV1"})
    assert [(r["topic"], r["verdict"]) for r in out["relevance"]] == [
        ("申论", "不相关"), ("贵州考公", "沾边"),
    ]
    topics = {t["topic"]: t for t in call(library, "library_overview")["relevance_by_topic"]}
    assert topics["申论"]["irrelevant"] == 1 and topics["贵州考公"]["partial"] == 1
    assert "进面" not in topics


def test_overview_lists_recent_runs(library, conn):
    run = db.start_run(conn, "bilibili", topic="贵州考公")
    db.link_run(conn, run, "bilibili", "BV1")
    conn.commit()
    latest = call(library, "library_overview")["recent_runs"][0]
    assert latest["run_id"] == run and latest["videos"] == 1 and latest["finished"] is False
    assert len(latest["started"]) == 10


def test_unknown_arguments_are_rejected(library):
    text = error_text(library, "list_videos", {"topic": "申论"})
    assert "topic" in text and "platform" in text
    assert "不支持参数" in error_text(library, "library_overview", {"x": 1})


def test_null_optional_arguments_mean_not_given(library):
    out = call(library, "list_videos", {"run_id": None, "limit": None, "platform": None})
    assert out["total"] == 3
    assert call(library, "search_videos", {"query": "申论", "limit": None})["returned"] == 1


def test_transcript_edges(library):
    none = call(library, "get_video", {"platform": "bilibili", "video_id": "BV1",
                                       "transcript_chars": 0})
    assert none["transcript"]["text"] == "" and none["transcript"]["next_offset"] is None
    past = call(library, "get_video", {"platform": "bilibili", "video_id": "BV1",
                                       "transcript_offset": 10**6})
    assert past["transcript"]["text"] == "" and past["transcript"]["next_offset"] is None


def test_list_last_page_and_past_end(library):
    assert call(library, "list_videos", {"offset": 2, "limit": 5})["next_offset"] is None
    past = call(library, "list_videos", {"offset": 50})
    assert past["videos"] == [] and past["next_offset"] is None


def test_comments_with_unknown_likes_sort_last_and_replies_marked(library, conn):
    db.replace_comments(conn, "bilibili", "BV1", [
        Comment("bilibili", "BV1", "c1", "没赞数", author_name="甲"),
        Comment("bilibili", "BV1", "c2", "回复", likes=1, author_name="乙", parent_id="c9"),
    ])
    conn.commit()
    out = call(library, "get_video", {"platform": "bilibili", "video_id": "BV1"})
    assert [(c["author"], c["is_reply"]) for c in out["comments"]] == [("乙", True), ("甲", False)]


def test_comment_only_match_is_a_lead(library):
    out = call(library, "search_videos", {"query": "求资料"})
    assert out["results"][0]["evidence"] == "仅线索"
    assert out["results"][0]["hits"][0]["source"] == "评论"


def test_newer_library_and_broken_config(tmp_path):
    (tmp_path / "data").mkdir()
    newer = sqlite3.connect(tmp_path / "data" / "pipeline.db")
    newer.execute("PRAGMA user_version=99")
    newer.close()
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    assert "更新代码" in error_text(Server(config), "library_overview", {})
    config.write_text("data_dir = [", encoding="utf-8")
    assert "配置有问题" in error_text(Server(config), "library_overview", {})
    assert "配置有问题" in error_text(Server(tmp_path), "library_overview", {})  # 路径是目录


@pytest.mark.parametrize("message,code", [
    ({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []}, -32602),
    ({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
      "params": {"name": "library_overview", "arguments": []}}, -32602),
    ({"jsonrpc": "2.0", "id": 1, "method": 123}, -32600),
    ({"jsonrpc": "2.0", "id": 1}, -32600),
])
def test_malformed_requests(library, message, code):
    assert rpc(library, message)["error"]["code"] == code


def test_client_responses_are_ignored(library):
    assert rpc(library, {"jsonrpc": "2.0", "id": 7, "result": {}}) is None


def test_open_workbench_returns_first_page_and_short_text(library):
    result = library.call_tool("open_workbench", {"query": "贵州省考"})
    value = result["structuredContent"]
    assert value["query"] == "贵州省考" and value["search"]["matched_videos"] == 2
    # 给助手的文字只是摘要，结果在面板里
    text = result["content"][0]["text"]
    assert "检索面板" in text and "results" not in text
    assert result["_meta"]["ui"]["resourceUri"] == "ui://social-listening/workbench"
    empty = library.call_tool("open_workbench", {})["structuredContent"]
    assert empty == {"query": "", "platform": None, "search": None, "focus": None}


def test_workbench_tool_and_resource_are_linked(library):
    tools = rpc(library, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    tool = next(t for t in tools if t["name"] == "open_workbench")
    uri = tool["_meta"]["ui"]["resourceUri"]
    assert tool["_meta"]["ui/resourceUri"] == uri
    listed = rpc(library, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"})["result"]
    assert [r["uri"] for r in listed["resources"]] == [uri]
    read = rpc(library, {"jsonrpc": "2.0", "id": 3, "method": "resources/read",
                         "params": {"uri": uri}})["result"]["contents"][0]
    assert read["mimeType"] == "text/html;profile=mcp-app"
    assert read["_meta"]["ui"]["permissions"] == {"clipboardWrite": {}}
    assert read["text"].lstrip().lower().startswith("<!doctype html>")
    # 自包含：面板里不能再从外面加载脚本和样式
    assert external_assets(read["text"]) == []
    missing = rpc(library, {"jsonrpc": "2.0", "id": 4, "method": "resources/read",
                            "params": {"uri": "ui://other"}})
    assert missing["error"]["code"] == -32602


@pytest.mark.parametrize("args,expected", [
    ({"platform": "weibo"}, "不认识的平台"),
    ({"query": 3}, "要是文字"),
    ({"topic": "x"}, "不支持参数"),
])
def test_open_workbench_validates_arguments(library, args, expected):
    assert expected in error_text(library, "open_workbench", args)


def test_open_workbench_blank_query_and_platform_filter(library):
    blank = library.call_tool("open_workbench", {"query": "   "})["structuredContent"]
    assert blank["search"] is None
    only = library.call_tool("open_workbench", {"query": "贵州省考", "platform": "xiaohongshu"})
    found = only["structuredContent"]["search"]
    assert found["matched_videos"] == 1 and found["results"][0]["platform"] == "xiaohongshu"


def test_missing_page_is_a_protocol_error(library, monkeypatch):
    from social_listening_pipeline import mcp_server

    def missing():
        raise mcp_server._RpcError(-32603, "界面文件ui/index.html还没构建")

    monkeypatch.setattr(mcp_server, "_workbench_html", missing)
    reply = rpc(library, {"jsonrpc": "2.0", "id": 1, "method": "resources/read",
                          "params": {"uri": mcp_server.UI_URI}})
    assert reply["error"]["code"] == -32603 and "构建" in reply["error"]["message"]


def test_topic_brief_ranks_evidence_and_collects_questions(library, conn):
    db.upsert_video(conn, Video("douyin", "d2", "https://d/d2", "贵州省考怎么选岗", likes=900,
                                published_at=PUBLISHED))
    db.replace_comments(conn, "douyin", "d2", [
        Comment("douyin", "d2", "q1", "230分能进面吗？", likes=40),
        Comment("douyin", "d2", "q2", "230分能进面吗?", likes=3),   # 同一个问题，只留一条
        Comment("douyin", "d2", "q3", "说得好", likes=99),          # 不是提问
        Comment("douyin", "d2", "q4", "咋办", likes=1),             # 太短
    ])
    conn.commit()
    out = call(library, "topic_brief", {"query": "贵州省考"})
    # 只在话题标签里出现的小红书笔记不算正文证据
    assert out["evidence_videos"] == 2 and out["lead_only_videos"] == 1
    assert [v["video_id"] for v in out["top_videos"]] == ["d2", "BV1"]
    assert out["top_videos"][1]["opening"].startswith("开场寒暄")
    assert out["top_videos"][0]["opening"] is None  # 没有逐字稿
    assert [q["question"] for q in out["audience_questions"]] == ["230分能进面吗？"]
    assert out["audience_questions"][0]["likes"] == 40
    assert [c["creator"] for c in out["creators"]] == ["贵州公考"]
    assert out["unknown_creator_videos"] == 1  # 不知道博主的不进排行，单独计数
    assert out["by_month"] == {"2026-01": 2}
    assert out["by_platform"] == {"B站": 1, "抖音": 1}


def test_topic_brief_limits_and_empty(library):
    out = call(library, "topic_brief", {"query": "贵州省考", "top_videos": 1, "questions": 0})
    assert len(out["top_videos"]) == 1 and out["audience_questions"] == []
    none = call(library, "topic_brief", {"query": "不存在的词"})
    assert none["evidence_videos"] == 0 and "换更短" in none["note"]
    assert "不能为空" in error_text(library, "topic_brief", {"query": "  "})


def test_skill_only_mentions_tools_and_fields_that_exist(library, conn):
    import re
    from pathlib import Path

    # 放一条观众提问，好让提问的字段也算进「存在的字段」
    db.replace_comments(conn, "bilibili", "BV1", [
        Comment("bilibili", "BV1", "q", "资料分析怎么提速啊", likes=3)])
    conn.commit()

    skill = (Path(__file__).parent.parent / "integrations" / "workbuddy"
             / "social-topic-assistant" / "SKILL.md").read_text(encoding="utf-8")
    brief = call(library, "topic_brief", {"query": "贵州省考"})
    known = {t["name"] for t in TOOLS} | set(brief) | set(brief["top_videos"][0])
    known |= {p for t in TOOLS for p in t["inputSchema"]["properties"]}
    known |= set(brief["audience_questions"][0])
    found = call(library, "find_in_video",
                 {"platform": "bilibili", "video_id": "BV1", "query": "贵州省考"})
    known |= set(found) | set(found["hits"][0])
    mentioned = set(re.findall(r"`([a-z][a-z_]+)`", skill))
    assert mentioned - known == set()


@pytest.mark.parametrize("text,areas", [
    ("资料分析一篇做八九分钟，怎么提速", ["行测·资料分析", "备考规划"]),
    ("申论归纳概括写不写总括词", ["申论·归纳概括"]),
    ("申论到底怎么学", ["申论（总体）"]),
    ("230分能进面吗", ["选岗和考情"]),
    ("要是能上岸你怎么不考", []),
    ("结构化面试怎么答", ["面试"]),
    ("资料分析一篇做几分钟", ["行测·资料分析"]),     # 几分钟不是分数
    ("今年招录计划出了吗", ["选岗和考情"]),          # 招录计划不是备考计划
    ("进面概率大吗", ["选岗和考情"]),                # 概率不一定是数量关系
    ("华图和贵鲸报班选哪个", ["选岗和考情"]),
    ("概括一下考情", []),
    ("数资怎么提速", ["行测·数量关系", "行测·资料分析", "备考规划"]),
])
def test_exam_areas(text, areas):
    from social_listening_pipeline.mcp_server import exam_areas

    assert exam_areas(text) == areas


def test_topic_brief_short_videos_skip_compilations(library, conn):
    db.upsert_video(conn, Video("bilibili", "BV9", "https://b/BV9", "【全108集】贵州省考系统课",
                                likes=99999, duration_seconds=60))
    db.upsert_video(conn, Video("douyin", "d3", "https://d/d3", "贵州省考申论讲解",
                                likes=10, duration_seconds=1200))
    conn.commit()
    everything = call(library, "topic_brief", {"query": "贵州省考"})
    assert everything["top_videos"][0]["video_id"] == "BV9"
    assert everything["top_videos"][0]["compilation"] is True
    short = call(library, "topic_brief", {"query": "贵州省考", "max_minutes": 5})
    ids = [v["video_id"] for v in short["top_videos"]]
    assert ids == ["BV1"]  # 合集和超长的去掉；BV1时长不详，照常算


def test_topic_brief_question_dedupe_keeps_most_liked(library, conn):
    db.replace_comments(conn, "bilibili", "BV1", [
        Comment("bilibili", "BV1", "a", "资料分析怎么提速啊", likes=None),
        Comment("bilibili", "BV1", "b", "资料分析怎么提速啊？", likes=2),
        Comment("bilibili", "BV1", "c", "资料分析怎么提速啊?", likes=80),
        Comment("bilibili", "BV1", "d", "申论怎么学才好呢", likes=0),
        Comment("bilibili", "BV1", "e", "大作文怎么开头比较好", likes=None),
    ])
    conn.commit()
    out = call(library, "topic_brief", {"query": "贵州省考"})
    qs = [(q["question"], q["likes"]) for q in out["audience_questions"]]
    assert qs == [
        ("资料分析怎么提速啊?", 80), ("申论怎么学才好呢", 0), ("大作文怎么开头比较好", None),
    ]
    assert out["questions_total"] == 3
    assert out["questions_by_area"] == {
        "行测·资料分析": 1, "申论·大作文": 1, "申论（总体）": 1, "备考规划": 1,
    }
    # 不带评论者昵称；出处字段够写引用、够打开面板
    assert all(set(q) == {"question", "likes", "areas", "under_video", "url", "platform_name",
                          "platform", "video_id", "creator", "published"}
               for q in out["audience_questions"])
    assert out["audience_questions"][0]["video_id"] == "BV1"


def test_topic_brief_keeps_same_question_on_each_platform(library, conn):
    db.upsert_video(conn, Video("douyin", "d9", "https://d/d9", "贵州省考申论讲解"))
    db.replace_comments(conn, "bilibili", "BV1", [
        Comment("bilibili", "BV1", "a", "资料分析怎么提速啊", likes=7)])
    db.replace_comments(conn, "douyin", "d9", [
        Comment("douyin", "d9", "b", "资料分析怎么提速啊？", likes=900)])
    conn.commit()
    out = call(library, "topic_brief", {"query": "贵州省考"})
    got = {(q["platform"], q["video_id"], q["likes"]) for q in out["audience_questions"]}
    assert {("bilibili", "BV1", 7), ("douyin", "d9", 900)} <= got


def test_topic_brief_counts_creators_by_account_not_name(library, conn):
    for cid in ("u1", "u2"):
        db.upsert_creator(conn, Creator("douyin", cid, "同名老师"), commit=False)
    db.upsert_video(conn, Video("douyin", "n1", "https://d/n1", "贵州省考一", creator_id="u1"))
    db.upsert_video(conn, Video("douyin", "n2", "https://d/n2", "贵州省考二", creator_id="u2"))
    conn.commit()
    out = call(library, "topic_brief", {"query": "贵州省考", "platform": "douyin"})
    same = [c for c in out["creators"] if c["creator"] == "同名老师"]
    assert [c["videos"] for c in same] == [1, 1]


def test_topic_brief_platform_filter_and_lead_only_comments(library, conn):
    db.upsert_video(conn, Video("douyin", "d4", "https://d/d4", "日常vlog"))
    db.replace_comments(conn, "douyin", "d4", [
        Comment("douyin", "d4", "x", "贵州省考怎么准备呀", likes=500),
    ])
    conn.commit()
    out = call(library, "topic_brief", {"query": "贵州省考"})
    # 只在评论里提到的视频是线索，它的评论不进观众提问
    assert "d4" not in [v["video_id"] for v in out["top_videos"]]
    assert all(q["url"] != "https://d/d4" for q in out["audience_questions"])
    only = call(library, "topic_brief", {"query": "贵州省考", "platform": "bilibili"})
    assert only["by_platform"] == {"B站": 1}


def test_topic_brief_opening_truncated_and_bounds(library):
    top = call(library, "topic_brief", {"query": "贵州省考"})["top_videos"][0]
    assert top["opening"].endswith("…") and len(top["opening"]) == 121
    for args, expected in [({"top_videos": 0}, "top_videos"), ({"questions": 51}, "questions"),
                           ({"max_minutes": 0}, "max_minutes")]:
        assert expected in error_text(library, "topic_brief", {"query": "贵州省考", **args})


def test_open_workbench_can_focus_one_video(library):
    result = library.call_tool("open_workbench", {"query": "申论", "platform": "bilibili",
                                                   "video_id": "BV1"})
    value = result["structuredContent"]
    assert value["focus"]["video_id"] == "BV1" and value["platform"] is None
    assert "详情" in result["content"][0]["text"]
    assert "platform" in error_text(library, "open_workbench", {"video_id": "BV1"})
    assert "库里没有" in error_text(library, "open_workbench",
                                    {"platform": "bilibili", "video_id": "nope"})


def test_find_in_video_quotes_original_text(library, conn):
    db.upsert_video(conn, Video("douyin", "d5", "https://d/d5", "申论复盘2024贵州申论B卷，第三题"))
    db.save_transcript(conn, Transcript("douyin", "d5", "大家好\n今天讲贵州\n申论B卷的第三题。",
                                        "local", "m"))
    conn.commit()
    out = call(library, "find_in_video", {"platform": "douyin", "video_id": "d5",
                                          "query": "申论b卷", "context_chars": 20})
    excerpts = {h["source"]: h["excerpt"] for h in out["hits"]}
    assert excerpts["标题"] == "申论复盘2024贵州申论B卷，第三题"  # 大写B、全角逗号照原样
    assert excerpts["逐字稿"] == "大家好今天讲贵州申论B卷的第三题。"


def test_short_douyin_compilation_titles_are_kept(library, conn):
    db.upsert_video(conn, Video("douyin", "d6", "https://d/d6", "贵州省考高频易错成语合集",
                                likes=500, duration_seconds=90))
    db.upsert_video(conn, Video("bilibili", "BV7", "https://b/BV7", "贵州省考系统课",
                                likes=900, duration_seconds=60))
    conn.commit()
    ids = [v["video_id"] for v in
           call(library, "topic_brief", {"query": "贵州省考", "max_minutes": 5})["top_videos"]]
    assert "d6" in ids and "BV7" not in ids


def test_topic_brief_says_when_duration_filter_removed_everything(library, conn):
    db.upsert_video(conn, Video("bilibili", "BV1", "https://b/BV1", "一个视频讲清楚贵州省考",
                                duration_seconds=3600))
    conn.commit()
    out = call(library, "topic_brief", {"query": "贵州省考", "max_minutes": 5})
    assert out["evidence_videos"] == 0 and "被max_minutes筛掉" in out["note"]
    assert out["filtered_out_videos"] > 0


def test_find_in_video_falls_back_when_offsets_cannot_map(library, conn):
    db.upsert_video(conn, Video("douyin", "d7", "https://d/d7", "cafe\u0301申论讲解"))
    conn.commit()
    out = call(library, "find_in_video", {"platform": "douyin", "video_id": "d7",
                                          "query": "申论"})
    assert out["counts"] == {"标题": 1} and "申论" in out["hits"][0]["excerpt"]
    # 映射不上时摘录被统一过写法，不能当原话
    assert out["hits"][0]["verbatim"] is False
    ok = call(library, "find_in_video",
              {"platform": "bilibili", "video_id": "BV1", "query": "贵州省考"})
    assert ok["hits"] and all(h["verbatim"] for h in ok["hits"])


def test_open_workbench_focus_without_query(library):
    value = library.call_tool("open_workbench", {"platform": "bilibili",
                                                  "video_id": "BV1"})["structuredContent"]
    assert value["query"] == "" and value["search"] is None
    assert value["focus"]["video_id"] == "BV1"


def test_find_in_video_skips_duplicate_caption_and_includes_creator(library, conn):
    db.upsert_creator(conn, Creator("douyin", "du1", "贵州李老师"))
    db.upsert_video(
        conn,
        Video(
            "douyin", "d_dup", "https://d/d_dup", "贵州省考怎么选岗",
            creator_id="du1", raw={"desc": "  贵州省考怎么选岗\n"},
        ),
    )
    db.upsert_video(
        conn,
        Video("douyin", "d_norm", "https://d/d_norm", "ＡＩ申论", raw={"desc": "ai申论"}),
    )
    conn.commit()

    found = call(library, "find_in_video",
                 {"platform": "douyin", "video_id": "d_dup", "query": "贵州省考"})
    assert found["creator"] == "贵州李老师"
    assert found["counts"] == {"标题": 1}
    assert [h["source"] for h in found["hits"]] == ["标题"]

    searched = call(library, "search_videos", {"query": "贵州省考", "platform": "douyin"})
    assert [h["source"] for h in searched["results"][0]["hits"]] == ["标题"]

    norm = call(library, "find_in_video",
                {"platform": "douyin", "video_id": "d_norm", "query": "ai"})
    assert norm["creator"] == ""
    assert norm["counts"] == {"标题": 1}
    assert [h["source"] for h in norm["hits"]] == ["标题"]

    # 标题和文案不同时两边都照常计入，并带上博主名
    bili = call(library, "find_in_video",
                {"platform": "bilibili", "video_id": "BV1", "query": "省考"})
    assert bili["creator"] == "贵州公考"
    assert bili["counts"] == {"标题": 1, "平台文案": 1}


def test_open_workbench_fallback_command_matches_config(library, tmp_path, monkeypatch):
    from social_listening_pipeline import config as config_mod

    cfg = library.library.config_path
    text = library.call_tool("open_workbench", {"query": "贵州省考"})["content"][0]["text"]
    assert f"cpipe ui --config {cfg.resolve()}" in text

    spaced_dir = tmp_path / "my demo"
    spaced_dir.mkdir()
    spaced_cfg = spaced_dir / "config.toml"
    spaced_cfg.write_text(f'data_dir = "{tmp_path / "data"}"\n', encoding="utf-8")
    spaced_text = Server(spaced_cfg).call_tool("open_workbench", {})["content"][0]["text"]
    assert f"cpipe ui --config '{spaced_cfg.resolve()}'" in spaced_text

    monkeypatch.delenv("SOCIAL_LISTENING_PIPELINE_CONFIG", raising=False)
    monkeypatch.setattr(config_mod, "DEFAULT_CONFIG_PATH", cfg)
    for srv in (Server(None), Server(cfg)):
        default_text = srv.call_tool("open_workbench", {})["content"][0]["text"]
        assert "cpipe ui，" in default_text and "--config" not in default_text
