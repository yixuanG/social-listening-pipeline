import pytest

from social_listening_pipeline import config


def test_loads_example_config(tmp_path):
    text = (config.REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")
    p = tmp_path / "config.toml"
    text = text.replace("~/social-listening-pipeline-data", (tmp_path / "d").as_posix())
    p.write_text(text, encoding="utf-8")
    cfg = config.load(p)
    assert cfg.limits.comments_top_n == 50
    assert cfg.limits.keep_video is False
    assert cfg.db_path == (tmp_path / "d").resolve() / "pipeline.db"


def test_data_dir_inside_repo_is_rejected(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(f'data_dir = "{(config.REPO_ROOT / "data").as_posix()}"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load(p)


def test_missing_config_gives_readable_error(tmp_path):
    with pytest.raises(config.ConfigError, match="config.example.toml"):
        config.load(tmp_path / "none.toml")


def test_old_field_name_gives_a_readable_error(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        f'data_dir = "{(tmp_path / "d").as_posix()}"\n'
        '[transcribe]\nbackend = "local"\nlocal_model = ""\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError) as e:
        config.load(p)
    msg = str(e.value)
    assert "local_model" in msg and "[transcribe]" in msg and "config.example.toml" in msg


def test_topics_section(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        f'data_dir = "{(tmp_path / "d").as_posix()}"\n[llm]\nrecall_bias = "strict"\n'
        '[topics."考研数学"]\ndescription = "数一二三"\ninclude = ["线代"]\n',
        encoding="utf-8",
    )
    cfg = config.load(p)
    assert cfg.llm.recall_bias == "strict"
    assert cfg.topics["考研数学"].include == ("线代",) and cfg.topics["考研数学"].rule_shortcut


def test_topic_with_unknown_field_is_explained(tmp_path):
    p = tmp_path / "config.toml"
    text = f'data_dir = "{(tmp_path / "d").as_posix()}"\n[topics."x"]\nsynonyms = ["a"]\n'
    p.write_text(text, encoding="utf-8")
    with pytest.raises(config.ConfigError, match="synonyms"):
        config.load(p)


def test_windows_backslash_in_toml_gives_readable_hint(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('data_dir = "C:\\Users\\demo\\data"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="单引号"):
        config.load(p)


def test_config_path_lookup_order(tmp_path, monkeypatch):
    monkeypatch.delenv("SOCIAL_LISTENING_PIPELINE_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "repo")
    # 项目和当前目录都没有配置时，退回默认路径
    assert config.config_path() == config.DEFAULT_CONFIG_PATH.expanduser()

    # 识别 .config/config.toml
    dot_cfg = tmp_path / ".config" / "config.toml"
    dot_cfg.parent.mkdir(parents=True)
    dot_cfg.write_text("", encoding="utf-8")
    assert config.config_path() == dot_cfg.resolve()

    # 根目录 config.toml 优先于 .config/config.toml
    root_cfg = tmp_path / "config.toml"
    root_cfg.write_text("", encoding="utf-8")
    assert config.config_path() == root_cfg.resolve()

    # 环境变量最高优先级
    env_cfg = tmp_path / "custom.toml"
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(env_cfg))
    assert config.config_path() == env_cfg
