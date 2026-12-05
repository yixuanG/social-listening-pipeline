import json
import sys
from pathlib import Path

from social_listening_pipeline import db, demo_main
from social_listening_pipeline.mcp_server import Server
from social_listening_pipeline.models import Comment, Creator, Transcript, Video


def _seed_db(path: Path) -> Path:
    with db.connect(path) as conn:
        db.init(conn)
        db.upsert_creator(conn, Creator(platform="douyin", creator_id="c1", name="申论老师"))
        db.upsert_video(conn, Video(
            platform="douyin",
            video_id="v1",
            creator_id="c1",
            title="贵州省考申论归纳概括怎么拿高分",
            url="https://www.douyin.com/video/1",
            likes=120,
            duration_seconds=95,
        ))
        db.save_transcript(conn, Transcript(
            platform="douyin",
            video_id="v1",
            text="今天讲贵州省考申论归纳概括的总括词怎么写。",
            source="local",
        ))
        db.replace_comments(conn, "douyin", "v1", [Comment(
            platform="douyin",
            video_id="v1",
            comment_id="cm1",
            author_name="一位观众",
            text="老师请问申论总括词总是找不准怎么办？",
            likes=15,
        )])
    return path


def test_server_direct_db_path(tmp_path):
    db_path = _seed_db(tmp_path / "demo" / "data" / "pipeline.db")
    server = Server(db_path=db_path)
    out = server.call_tool("library_overview", {})
    assert not out.get("isError")
    assert out["structuredContent"]["total_videos"] == 1
    assert out["structuredContent"]["library"] == "demo"


def test_demo_main_check_and_install_workbuddy(tmp_path, capsys):
    root = tmp_path / "SocialTopicDemo"
    db_path = _seed_db(root / "data" / "pipeline.db")
    (root / "app").mkdir(parents=True)
    src_root = Path(__file__).resolve().parents[1] / "src"
    (root / "app" / "run.py").write_text(
        f"import sys\nsys.path.insert(0, {str(src_root)!r})\n"
        "from social_listening_pipeline.demo_main import main\n"
        "raise SystemExit(main())\n",
        encoding="utf-8",
    )
    skill_dir = root / "skill" / "social-topic-assistant"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# test skill\n", encoding="utf-8")

    assert demo_main.main(["check", "--db", str(db_path)]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["ok"] is True
    assert checked["total_videos"] == 1
    assert checked["tools"] == 7

    wb_dir = tmp_path / "workbuddy"
    wb_dir.mkdir()
    (wb_dir / "mcp.json").write_text(
        json.dumps({"mcpServers": {"keep-me": {"command": "echo"}}}),
        encoding="utf-8",
    )
    assert demo_main.main([
        "install-workbuddy",
        "--root",
        str(root),
        "--workbuddy-dir",
        str(wb_dir),
    ]) == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["ok"] is True
    assert installed["total_videos"] == 1
    assert installed["tools"] == 7
    assert (wb_dir / "skills" / "social-topic-assistant" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == "# test skill\n"
    assert (wb_dir / "mcp.json.bak").is_file()
    saved = json.loads((wb_dir / "mcp.json").read_text(encoding="utf-8"))
    assert "keep-me" in saved["mcpServers"]
    entry = saved["mcpServers"]["social-listening"]
    assert entry["command"] == str(Path(sys.executable).resolve())
    assert entry["connection_origin"] == "environment"
    assert entry["args"][-2:] == ["--db", str(db_path.resolve())]
