"""读取本机配置。配置文件在仓库之外，不进版本管理。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("~/.config/content-pipeline/config.toml")
REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Limits:
    comments_top_n: int = 50
    delay_min_seconds: float = 3.0
    delay_max_seconds: float = 10.0
    keep_video: bool = False


@dataclass(frozen=True)
class Transcribe:
    backend: str = "qwen-mlx"
    model: str = "mlx-community/Qwen3-ASR-1.7B-8bit"
    language: str = "Chinese"
    context: str = ""


@dataclass(frozen=True)
class LLM:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    fallback_model: str = ""


@dataclass(frozen=True)
class Config:
    data_dir: Path
    limits: Limits = field(default_factory=Limits)
    transcribe: Transcribe = field(default_factory=Transcribe)
    llm: LLM = field(default_factory=LLM)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pipeline.db"

    @property
    def audio_dir(self) -> Path:
        return self.data_dir / "audio"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def cookies_dir(self) -> Path:
        return self.data_dir / "cookies"

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "exports"


class ConfigError(Exception):
    pass


def config_path() -> Path:
    return Path(os.environ.get("CONTENT_PIPELINE_CONFIG", DEFAULT_CONFIG_PATH)).expanduser()


def load(path: Path | None = None) -> Config:
    path = (path or config_path()).expanduser()
    if not path.exists():
        raise ConfigError(
            f"找不到配置文件：{path}\n请把仓库里的config.example.toml复制到这个位置再修改。"
        )
    with path.open("rb") as f:
        raw = tomllib.load(f)
    if "data_dir" not in raw:
        raise ConfigError(f"{path}里缺少data_dir")
    data_dir = Path(raw["data_dir"]).expanduser().resolve()
    if data_dir == REPO_ROOT or REPO_ROOT in data_dir.parents:
        raise ConfigError(f"data_dir不能放在仓库目录里：{data_dir}")
    return Config(
        data_dir=data_dir,
        limits=_section(Limits, raw, "limits", path),
        transcribe=_section(Transcribe, raw, "transcribe", path),
        llm=_section(LLM, raw, "llm", path),
    )


def _section(cls, raw: dict, name: str, path: Path):
    """读配置里的一段。有不认识的项时说清楚是哪一项、在哪个文件，而不是抛一串看不懂的错误。"""
    values = dict(raw.get(name, {}))
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(values) - known)
    if unknown:
        raise ConfigError(
            f"{path}的[{name}]里有不认识的项：{'、'.join(unknown)}。\n"
            f"这一段现在支持：{'、'.join(sorted(known))}。"
            "可能是版本更新后改了名字，请对照仓库里的config.example.toml修改。"
        )
    return cls(**values)
