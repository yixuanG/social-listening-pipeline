"""通过cpipe入口测试预处理、搜索和结果输出。"""

from contextlib import closing

import pytest

from social_listening_pipeline import cli, db
from social_listening_pipeline.models import Comment, Video


@pytest.fixture
def cli_data(tmp_path, monkeypatch):
    data = tmp_path / "data"
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{data.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(config))
    return data / "pipeline.db"


def test_existing_data_can_be_rebuilt_and_searched_by_cli(cli_data, capsys):
    with closing(db.connect(cli_data)) as conn:
        db.init(conn)
        db.upsert_video(conn, Video("bilibili", "1", "https://example.org/1", title="申论基础"))
        db.upsert_video(conn, Video("channels", "1", "", title="视频号样例\x1b[31m\n第二行"))
        db.replace_comments(conn, "channels", "1", [Comment("channels", "1", "c1", "讲了申论")])

    assert cli.main(["preprocess"]) == 0
    assert "2条视频" in capsys.readouterr().out
    assert cli.main(["search", "申论"]) == 0
    out = capsys.readouterr().out
    assert "[bilibili/1] 申论基础" in out
    assert "标题：申论基础" in out
    assert "https://example.org/1" in out
    assert "[channels/1]" in out and "评论：讲了申论" in out
    assert "\x1b" not in out and "\n第二行" not in out
    assert cli.main(["search", "申论", "--platform", "channels", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert "[channels/1]" in out and "[bilibili/1]" not in out
    assert cli.main(["search", "没匹配到的词"]) == 0
    assert "没有匹配的视频" in capsys.readouterr().out


def test_search_labels_tag_only_hits(cli_data, capsys):
    with closing(db.connect(cli_data)) as conn:
        db.init(conn)
        db.upsert_video(
            conn,
            Video(
                "xiaohongshu",
                "only-tag",
                "",
                title="备考闲聊",
                raw={"desc": "#申论经验[话题]#"},
            ),
        )
        db.upsert_video(conn, Video("xiaohongshu", "z-body", "", title="申论审题讲解"))

    assert cli.main(["search", "申论"]) == 0
    out = capsys.readouterr().out
    assert out.index("申论审题讲解") < out.index("备考闲聊")
    assert "平台文案（仅话题标签）：#申论经验[话题]#" in out


def test_search_rejects_empty_query_and_non_positive_limit(cli_data, capsys):
    assert cli.main(["search", " 　\t"]) == 2
    assert "搜索词不能为空" in capsys.readouterr().err
    assert not cli_data.exists()
    with pytest.raises(SystemExit) as exc:
        cli.main(["search", "申论", "--limit", "0"])
    assert exc.value.code == 2
