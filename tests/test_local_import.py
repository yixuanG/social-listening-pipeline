"""本地文件夹导入。不联网；转码用假的代替。"""

import pytest

from content_pipeline import cli, db, local_import, media, pipeline
from content_pipeline.config import Config
from content_pipeline.local_import import BadImport, LocalCollector
from content_pipeline.throttle import Throttle


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    def fake_convert(src, dst, delete_source=True):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"mp3:" + src.read_bytes())
        return dst

    monkeypatch.setattr(media, "to_speech_audio", fake_convert)
    monkeypatch.setattr(local_import, "_duration", lambda path: 12.5)
    return Config(data_dir=tmp_path / "data")


@pytest.fixture
def folder(tmp_path):
    f = tmp_path / "下载的视频"
    (f / "老王讲数学").mkdir(parents=True)
    (f / "第一条.mp4").write_bytes(b"one")
    (f / "老王讲数学" / "第二条.MOV").write_bytes(b"two")
    (f / "说明.txt").write_text("不是视频")
    (f / ".隐藏.mp4").write_bytes(b"x")
    return f


def run(conn, cfg, collector):
    return pipeline.collect(conn, cfg, collector, Throttle(0, 0), videos=collector.refs(),
                            log=lambda m: None)


def test_folder_is_imported_and_the_users_files_are_left_alone(conn, cfg, folder):
    before = sorted(p.name for p in folder.rglob("*"))
    s = run(conn, cfg, LocalCollector(folder, "channels"))
    assert (s.found, s.new_videos, s.audio, s.failed) == (2, 2, 2, 0)
    rows = {r["title"]: r for r in conn.execute(
        "SELECT v.*, c.name FROM videos v LEFT JOIN creators c ON c.creator_id=v.creator_id")}
    assert set(rows) == {"第一条", "第二条"}
    one, two = rows["第一条"], rows["第二条"]
    assert one["platform"] == "channels" and one["video_id"].startswith("local_")
    assert one["duration_seconds"] == 12.5 and one["url"].startswith("file://")
    assert one["name"] is None and two["name"] == "老王讲数学"  # 子文件夹名当博主
    audio = cfg.audio_dir / "channels" / f"{two['video_id']}.mp3"
    assert audio.read_bytes() == b"mp3:two"
    # 流程会删掉它拿到的文件所在的目录：拿到的必须是副本，原文件夹一个文件都不能少
    assert sorted(p.name for p in folder.rglob("*")) == before
    assert (folder / "第一条.mp4").read_bytes() == b"one"
    assert [r["status"] for r in conn.execute(
        "SELECT status FROM progress WHERE stage='comments'")] == ["skipped", "skipped"]
    assert len(db.pending_transcripts(conn)) == 2


def test_importing_again_or_after_renaming_adds_nothing(conn, cfg, folder):
    run(conn, cfg, LocalCollector(folder, "channels"))
    (folder / "第一条.mp4").rename(folder / "改了名字.mp4")
    s = run(conn, cfg, LocalCollector(folder, "channels"))
    assert (s.new_videos, s.audio) == (0, 0) and db.counts(conn)["videos"] == 2


def test_same_size_different_content_are_different_videos(tmp_path):
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_bytes(b"aaaa")
    b.write_bytes(b"bbbb")
    assert local_import.file_id(a) != local_import.file_id(b)
    b.write_bytes(b"aaaa")
    assert local_import.file_id(a) == local_import.file_id(b)


def test_manifest_fills_in_what_the_file_cannot_tell(conn, cfg, folder):
    (folder / "manifest.csv").write_text(
        "﻿file,video_id,url,title,creator,published_at,likes,comments_count\n"
        "第一条.mp4,export/abc123,https://channels.example.invalid/v/1,考研数学冲刺,小林,"
        '2026-11-30 20:30,"1,234",56\n'
        "老王讲数学/第二条.MOV,,,,,1796000000,,\n", encoding="utf-8")
    run(conn, cfg, LocalCollector(folder, "channels", creator="命令里给的名字"))
    v = dict(conn.execute("SELECT * FROM videos WHERE video_id='export/abc123'").fetchone())
    assert (v["title"], v["url"], v["likes"], v["comments_count"]) == (
        "考研数学冲刺", "https://channels.example.invalid/v/1", 1234, 56)
    assert v["published_at"] is not None and v["creator_id"] == "local:小林"
    other = dict(conn.execute("SELECT * FROM videos WHERE video_id!='export/abc123'").fetchone())
    assert other["title"] == "第二条" and other["published_at"] == 1796000000
    assert other["creator_id"] == "local:命令里给的名字"  # 清单没写：命令里的优先于文件夹名


@pytest.mark.parametrize("text, word", [
    ("title\n标题\n", "file"),
    ("file\n不存在.mp4\n", "找不到文件"),
    ("file\n../外面.mp4\n", "文件夹里面"),
    ("file,published_at\n第一条.mp4,昨天\n", "时间"),
    ("file,likes\n第一条.mp4,很多\n", "数字"),
])
def test_bad_manifest_says_which_line_and_why(conn, cfg, folder, tmp_path, text, word):
    (tmp_path / "外面.mp4").write_bytes(b"x")
    (folder / "manifest.csv").write_text(text, encoding="utf-8")
    with pytest.raises(BadImport, match=word):
        collector = LocalCollector(folder, "channels")
        collector.fetch(str((folder / "第一条.mp4").resolve()))


def test_source_file_gone_before_audio_step_is_skipped_not_fatal(conn, cfg, folder):
    c = LocalCollector(folder, "channels")
    video = c.fetch(str((folder / "第一条.mp4").resolve())).video
    (folder / "第一条.mp4").unlink()
    from content_pipeline.errors import ItemUnavailable

    with pytest.raises(ItemUnavailable, match="不在了"):
        c.audio(video, cfg.tmp_dir)
    assert not list(cfg.tmp_dir.glob("import-*"))


def test_command_reports_and_handles_an_empty_or_missing_folder(
    conn, cfg, folder, tmp_path, monkeypatch, capsys
):
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{tmp_path / "data"}"\n', encoding="utf-8")
    monkeypatch.setenv("CONTENT_PIPELINE_CONFIG", str(config))
    assert cli.main(["import", str(folder), "--creator", "老王"]) == 0
    out = capsys.readouterr().out
    assert "文件2个，新登记2条" in out and "cpipe transcribe" in out
    empty = tmp_path / "空的"
    empty.mkdir()
    assert cli.main(["import", str(empty)]) == 2
    assert cli.main(["import", str(tmp_path / "没有这个文件夹")]) == 2
    assert "没有找到" in capsys.readouterr().err
