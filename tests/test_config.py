import pytest

from social_listening_pipeline import config


def test_loads_example_config(tmp_path):
    text = (config.REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")
    p = tmp_path / "config.toml"
    text = text.replace("~/social-listening-pipeline-data", str(tmp_path / "d"))
    p.write_text(text, encoding="utf-8")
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


def test_old_field_name_gives_a_readable_error(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        f'data_dir = "{tmp_path / "d"}"\n[transcribe]\nbackend = "local"\nlocal_model = ""\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError) as e:
        config.load(p)
    msg = str(e.value)
    assert "local_model" in msg and "[transcribe]" in msg and "config.example.toml" in msg


def test_topics_section(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        f'data_dir = "{tmp_path / "d"}"\n[llm]\nrecall_bias = "strict"\n'
        '[topics."考研数学"]\ndescription = "数一二三"\ninclude = ["线代"]\n',
        encoding="utf-8",
    )
    cfg = config.load(p)
    assert cfg.llm.recall_bias == "strict"
    assert cfg.topics["考研数学"].include == ("线代",) and cfg.topics["考研数学"].rule_shortcut


def test_topic_with_unknown_field_is_explained(tmp_path):
    p = tmp_path / "config.toml"
    text = f'data_dir = "{tmp_path / "d"}"\n[topics."x"]\nsynonyms = ["a"]\n'
    p.write_text(text, encoding="utf-8")
    with pytest.raises(config.ConfigError, match="synonyms"):
        config.load(p)
