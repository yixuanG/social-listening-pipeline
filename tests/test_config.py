import pytest

from content_pipeline import config


def test_loads_example_config(tmp_path):
    text = (config.REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")
    p = tmp_path / "config.toml"
    p.write_text(text.replace("~/content-pipeline-data", str(tmp_path / "d")), encoding="utf-8")
    cfg = config.load(p)
    assert cfg.limits.comments_top_n == 50
    assert cfg.limits.keep_video is False
    assert cfg.db_path == (tmp_path / "d").resolve() / "pipeline.db"


def test_data_dir_inside_repo_is_rejected(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(f'data_dir = "{config.REPO_ROOT / "data"}"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load(p)


def test_missing_config_gives_readable_error(tmp_path):
    with pytest.raises(config.ConfigError, match="config.example.toml"):
        config.load(tmp_path / "none.toml")
