"""本地文件夹导入。不联网；转码用假的代替。"""

import pytest

from social_listening_pipeline import cli, db, local_import, media, pipeline
from social_listening_pipeline.config import Config
from social_listening_pipeline.local_import import BadImport, LocalCollector
from social_listening_pipeline.throttle import Throttle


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
    assert one["duration_seconds"] == 12.5
    assert one["url"] == ""  # 没给链接就留空：导出的表格里不出现本机路径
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
        "第一条.mp4,export_abc-123,https://channels.example.invalid/v/1,考研数学冲刺,小林,"
        '2026-11-30 20:30,"1,234",56\n'
        "老王讲数学/第二条.MOV,,,,,1796000000,,\n", encoding="utf-8")
    s = run(conn, cfg, LocalCollector(folder, "channels", creator="命令里给的名字"))
    assert (s.new_videos, s.audio, s.failed) == (2, 2, 0)
    assert (cfg.audio_dir / "channels" / "export_abc-123.mp3").exists()
    v = dict(conn.execute("SELECT * FROM videos WHERE video_id='export_abc-123'").fetchone())
    assert (v["title"], v["url"], v["likes"], v["comments_count"]) == (
        "考研数学冲刺", "https://channels.example.invalid/v/1", 1234, 56)
    assert v["published_at"] is not None and v["creator_id"] == "local:小林"
    other = dict(conn.execute("SELECT * FROM videos WHERE video_id!='export_abc-123'").fetchone())
    assert other["title"] == "第二条" and other["published_at"] == 1796000000
    assert other["creator_id"] == "local:命令里给的名字"  # 清单没写：命令里的优先于文件夹名


@pytest.mark.parametrize("text, word", [
    ("title\n标题\n", "file"),
    ("file\n第一条.mp4\n不存在.mp4\n", "第3行：找不到文件"),
    ("file\n../外面.mp4\n", "第2行：文件要在这个文件夹里面"),
    ("file,published_at\n第一条.mp4,2026-12-01\n老王讲数学/第二条.MOV,昨天\n",
     "第3行：看不懂的时间"),
    ("file,likes\n第一条.mp4,很多\n", "第2行：likes这一列应该是数字"),
    ("file,likes\n第一条.mp4,inf\n", "第2行：likes"),
    ("file,video_id\n第一条.mp4,export/abc123\n", "第2行：video_id只能用"),
    ("file,video_id\n第一条.mp4,..\n", "第2行：video_id只能用"),
    ("file,video_id\n第一条.mp4,same\n老王讲数学/第二条.MOV,same\n", "第3行：video_id和第2行重复"),
    ("file\n第一条.mp4\n第一条.mp4\n", "第3行：这个文件在清单里写了两次"),
])
def test_bad_manifest_names_the_line_and_imports_nothing(
    conn, cfg, folder, tmp_path, monkeypatch, capsys, text, word
):
    (tmp_path / "外面.mp4").write_bytes(b"x")
    (folder / "manifest.csv").write_text(text, encoding="utf-8")
    with pytest.raises(BadImport, match=word):
        LocalCollector(folder, "channels")
    # 走命令也一样：前面几行再正常，也一条都不导入
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(config))
    assert cli.main(["import", str(folder)]) == 2
    assert db.counts(conn)["videos"] == 0 and word.split("：")[-1][:4] in capsys.readouterr().err


def test_manifest_saved_in_another_encoding_or_with_untidy_headers(conn, cfg, folder):
    (folder / "manifest.csv").write_bytes("file,title\n第一条.mp4,标题\n".encode("gbk"))
    with pytest.raises(BadImport, match="UTF-8"):
        LocalCollector(folder, "channels")
    (folder / "manifest.csv").write_text(" File , Title \n第一条.mp4,新标题\n", encoding="utf-8")
    c = LocalCollector(folder, "channels")
    assert c.fetch(str((folder / "第一条.mp4").resolve())).video.title == "新标题"


def test_missing_ffprobe_only_leaves_the_duration_empty(conn, folder, tmp_path, monkeypatch):
    def fake_convert(src, dst, delete_source=True):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"mp3")
        return dst

    monkeypatch.setattr(media, "to_speech_audio", fake_convert)
    monkeypatch.setenv("PATH", str(tmp_path / "空的PATH"))  # 这里面什么工具都没有
    s = run(conn, Config(data_dir=tmp_path / "data"), LocalCollector(folder, "channels"))
    assert (s.new_videos, s.audio, s.failed, s.stopped_reason) == (2, 2, 0, "")
    assert [r[0] for r in conn.execute("SELECT duration_seconds FROM videos")] == [None, None]


def test_links_pointing_outside_are_ignored_and_duplicates_count_once(folder, tmp_path):
    outside = tmp_path / "外面.mp4"
    outside.write_bytes(b"x")
    try:
        (folder / "指到外面.mp4").symlink_to(outside)
        (folder / "又一个名字.mp4").symlink_to(folder / "第一条.mp4")
    except OSError as e:
        if getattr(e, "winerror", None) == 1314:
            pytest.skip("Windows未开启开发者模式，没有创建符号链接的权限")
        raise
    assert [p.name for p in local_import.find_files(folder)] == ["第一条.mp4", "第二条.MOV"]


def test_keep_video_setting_still_leaves_the_users_file_in_place(conn, cfg, folder):
    import dataclasses

    keep = dataclasses.replace(cfg, limits=dataclasses.replace(cfg.limits, keep_video=True))
    s = run(conn, keep, LocalCollector(folder, "channels"))
    assert s.audio == 2 and (folder / "第一条.mp4").read_bytes() == b"one"
    assert len(list((keep.audio_dir / "channels" / "original").iterdir())) == 2


def test_data_folder_itself_cannot_be_imported(conn, cfg, tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    (data / "audio" / "channels").mkdir(parents=True)
    (data / "audio" / "channels" / "x.mp3").write_bytes(b"x")
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{data.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(config))
    for target in (data, data / "audio", tmp_path):
        assert cli.main(["import", str(target)]) == 2
    assert "数据目录" in capsys.readouterr().err and db.counts(conn)["videos"] == 0


def test_import_waits_its_turn_when_a_collect_is_running(conn, cfg, folder, tmp_path, monkeypatch):
    data = tmp_path / "data"
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{data.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(config))
    with cli.acquire_collect_lock(data):
        assert cli.main(["import", str(folder)]) == 2
        assert cli.main(["collect", "bilibili", "--video", "BV13x41117TL"]) == 2
    assert db.counts(conn)["videos"] == 0
    # 锁释放后可以重新获取并正常导入
    assert cli.main(["import", str(folder)]) == 0
    assert db.counts(conn)["videos"] == 2


def test_source_file_gone_before_audio_step_is_skipped_not_fatal(conn, cfg, folder):
    c = LocalCollector(folder, "channels")
    video = c.fetch(str((folder / "第一条.mp4").resolve())).video
    (folder / "第一条.mp4").unlink()
    from social_listening_pipeline.errors import ItemUnavailable

    with pytest.raises(ItemUnavailable, match="不在了"):
        c.audio(video, cfg.tmp_dir)
    assert not list(cfg.tmp_dir.glob("import-*"))


def _refuse(src, dst, delete_source=True):
    raise media.MediaError("转音频失败")


def test_command_reports_and_handles_an_empty_or_missing_folder(
    conn, cfg, folder, tmp_path, monkeypatch, capsys
):
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(config))
    assert cli.main(["import", str(folder), "--creator", "老王"]) == 0
    out = capsys.readouterr().out
    assert "文件2个，新登记2条" in out and "cpipe transcribe" in out
    (folder / "假的.mp4").write_bytes(b"not a video")
    monkeypatch.setattr(media, "to_speech_audio", _refuse)
    assert cli.main(["import", str(folder)]) == 1
    assert "cpipe transcribe" not in capsys.readouterr().out  # 一个都没转成就不提示下一步
    empty = tmp_path / "空的"
    empty.mkdir()
    assert cli.main(["import", str(empty)]) == 2
    assert cli.main(["import", str(tmp_path / "没有这个文件夹")]) == 2
    assert "没有找到" in capsys.readouterr().err
