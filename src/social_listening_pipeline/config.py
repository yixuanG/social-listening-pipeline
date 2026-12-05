"""读取本机配置。配置文件在仓库之外，不进版本管理。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("~/.config/social-listening-pipeline/config.toml")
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
    timeout_seconds: float = 60
    request_interval: float = 0.5  # 两次请求之间至少隔多久（秒）
    recall_bias: str = "high"  # high：拿不准算沾边（宁可多留）；strict：拿不准算不相关


@dataclass(frozen=True)
class Douyin:
    api_url: str = "http://127.0.0.1:5555"  # 本机TikTokDownloader的Web API地址
    log_dir: str = ""  # TikTokDownloader的Volume/Log目录。填了才能分清风控、要登录、作品不可用


@dataclass(frozen=True)
class Browser:
    path: str = ""  # 用哪个浏览器。留空：依次找ego lite、Chrome、Chromium、Edge
    headless: bool = False  # 不显示窗口。不建议：更容易被认出是程序在操作，也没法手动过验证


@dataclass(frozen=True)
class TopicConfig:
    description: str = ""
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    rule_shortcut: bool = True


@dataclass(frozen=True)
class Config:
    data_dir: Path
    limits: Limits = field(default_factory=Limits)
    transcribe: Transcribe = field(default_factory=Transcribe)
    llm: LLM = field(default_factory=LLM)
    douyin: Douyin = field(default_factory=Douyin)
    browser: Browser = field(default_factory=Browser)
    topics: dict[str, TopicConfig] = field(default_factory=dict)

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

    def profile_dir(self, platform: str) -> Path:
        """给某个平台专用的浏览器资料目录。登录状态在里面，和日常用的浏览器互不相干。"""
        return self.data_dir / "browser" / platform

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "exports"


class ConfigError(Exception):
    pass


LOCAL_CONFIG_NAMES = (Path("config.toml"), Path(".config/config.toml"))


def config_path() -> Path:
    env = os.environ.get("SOCIAL_LISTENING_PIPELINE_CONFIG")
    if env:
        return Path(env).expanduser()
    roots: list[Path] = []
    for root in (Path.cwd(), REPO_ROOT):
        resolved = root.resolve()
        if resolved not in roots:
            roots.append(resolved)
    for root in roots:
        for rel in LOCAL_CONFIG_NAMES:
            candidate = root / rel
            if candidate.is_file():
                return candidate
    return DEFAULT_CONFIG_PATH.expanduser()


def load(path: Path | None = None) -> Config:
    path = (path or config_path()).expanduser()
    if not path.exists():
        raise ConfigError(
            f"找不到配置文件：{path}\n请把仓库里的config.example.toml复制到这个位置再修改。"
        )
    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        hint = ""
        if any(w in str(e) for w in ("\\", "escape", "Invalid hex")):
            hint = (
                "\n提示：Windows路径里的反斜杠在双引号里会被当成转义符，"
                "请改用单引号（例如 'C:\\Users\\...'）或正斜杠（\"C:/Users/...\"）。"
            )
        raise ConfigError(f"配置文件格式不对（{path}）：{e}{hint}") from e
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
        douyin=_section(Douyin, raw, "douyin", path),
        browser=_section(Browser, raw, "browser", path),
        topics=_topics(raw, path),
    )


def _topics(raw: dict, path: Path) -> dict[str, TopicConfig]:
    out: dict[str, TopicConfig] = {}
    known = {f.name for f in fields(TopicConfig)}
    for name, values in (raw.get("topics") or {}).items():
        if not isinstance(values, dict):
            raise ConfigError(f"{path}的[topics.\"{name}\"]写法不对，应该是一段配置")
        unknown = sorted(set(values) - known)
        if unknown:
            raise ConfigError(
                f"{path}的[topics.\"{name}\"]里有不认识的项：{'、'.join(unknown)}。"
                f"支持：{'、'.join(sorted(known))}。"
            )
        values = dict(values)
        for key in ("include", "exclude"):
            if key in values:
                if not isinstance(values[key], list):
                    raise ConfigError(f"{path}的[topics.\"{name}\"]里{key}应该是一个列表")
                values[key] = tuple(str(x) for x in values[key])
        out[name] = TopicConfig(**values)
    return out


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
