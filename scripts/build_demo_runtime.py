"""构建只读演示版运行包（不含源码、不含采集/转写/清洗模块、不含数据库）。

用法（在目标平台 Python 3.12 环境中运行，需已安装 cython 和 setuptools）：
    python scripts/build_demo_runtime.py --target win-x64 --out dist/runtime-win-x64
    python scripts/build_demo_runtime.py --target macos-arm64 --out dist/runtime-macos-arm64
    python scripts/build_demo_runtime.py --target macos-x86_64 --out dist/runtime-macos-x86_64
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = REPO_ROOT / "src" / "social_listening_pipeline"

# 仅编译只读查库、检索界面、MCP服务和WorkBuddy接入模块；不包含任何采集/转写/清洗/导出代码
READONLY_MODULES = [
    "models",
    "preprocess",
    "search",
    "db",
    "config",
    "mcp_server",
    "ui_server",
    "demo_main",
]

WIN_PYTHON_URL = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
PBS_TAG = "20261201"
PBS_VERSION = "3.12.16"
MACOS_PYTHON_URLS = {
    "macos-arm64": (
        f"https://github.com/astral-sh/python-build-standalone/releases/download/{PBS_TAG}/"
        f"cpython-{PBS_VERSION}+{PBS_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
    ),
    "macos-x86_64": (
        f"https://github.com/astral-sh/python-build-standalone/releases/download/{PBS_TAG}/"
        f"cpython-{PBS_VERSION}+{PBS_TAG}-x86_64-apple-darwin-install_only_stripped.tar.gz"
    ),
}

# macOS python-build-standalone 中只读 MCP/UI 完全用不到的庞大标准库目录，清理可减重约 10MB
MACOS_PRUNE_RELPATHS = [
    "include",
    "share",
    "lib/python3.12/test",
    "lib/python3.12/idlelib",
    "lib/python3.12/tkinter",
    "lib/python3.12/turtledemo",
    "lib/python3.12/ensurepip",
    "lib/python3.12/pydoc_data",
    "lib/python3.12/lib2to3",
    "lib/python3.12/unittest",
    "lib/python3.12/venv",
    "lib/python3.12/distutils",
    "lib/tcl8",
    "lib/tcl8.6",
    "lib/tk8.6",
    "lib/itcl4.2.4",
    "lib/sqlite3.45.3",
    "lib/tdbc1.1.7",
    "lib/tdbcmysql1.1.7",
    "lib/tdbcodbc1.1.7",
    "lib/tdbcpostgres1.1.7",
    "lib/thread2.8.9",
]

RUN_PY = """import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from social_listening_pipeline.demo_main import main

raise SystemExit(main())
"""


def _download(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 1_000_000:
        return dest
    print(f"Downloading {url} ...", flush=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "social-listening-demo-builder/1.0"})
    with urllib.request.urlopen(req, timeout=180) as resp, tmp.open("wb") as f:
        shutil.copyfileobj(resp, f)
    os.replace(tmp, dest)
    return dest


def _compile_readonly_modules(app_pkg_dir: Path) -> None:
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError(
            f"必须在 Python 3.12 下编译（当前 {sys.version_info.major}.{sys.version_info.minor}）"
        )
    with tempfile.TemporaryDirectory(prefix="cython-build-") as td:
        work = Path(td)
        pkg_work = work / "social_listening_pipeline"
        pkg_work.mkdir(parents=True)
        (pkg_work / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
        for mod in READONLY_MODULES:
            shutil.copy2(SRC_PKG / f"{mod}.py", pkg_work / f"{mod}.py")

        setup_py = work / "setup.py"
        mod_list = ", ".join(repr(f"social_listening_pipeline/{m}.py") for m in READONLY_MODULES)
        setup_py.write_text(
            f"""from setuptools import setup
from Cython.Build import cythonize

setup(
    name="social-listening-demo-ext",
    ext_modules=cythonize(
        [{mod_list}],
        compiler_directives={{
            "language_level": "3",
            "annotation_typing": False,
        }},
        quiet=False,
    ),
)
""",
            encoding="utf-8",
        )
        cmd = [sys.executable, str(setup_py), "build_ext", "--inplace"]
        subprocess.run(cmd, cwd=work, check=True)

        ext_suffix = ".pyd" if os.name == "nt" else ".so"
        built = sorted(pkg_work.glob(f"*{ext_suffix}"))
        if len(built) != len(READONLY_MODULES):
            raise RuntimeError(
                f"期望编出 {len(READONLY_MODULES)} 个二进制模块，实际 {len(built)}：{built}"
            )
        app_pkg_dir.mkdir(parents=True, exist_ok=True)
        for path in built:
            shutil.copy2(path, app_pkg_dir / path.name)


def _install_python_runtime(target: str, python_dir: Path, cache_dir: Path) -> Path:
    if target == "win-x64":
        archive = _download(WIN_PYTHON_URL, cache_dir / "python-3.12.10-embed-amd64.zip")
        python_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(python_dir)
        exe = python_dir / "python.exe"
        if not exe.is_file():
            raise RuntimeError(f"嵌入式 Python 缺少 python.exe：{exe}")
        return exe

    if target in MACOS_PYTHON_URLS:
        url = MACOS_PYTHON_URLS[target]
        archive = _download(url, cache_dir / Path(url).name)
        with tempfile.TemporaryDirectory(prefix="pbs-extract-") as td:
            with tarfile.open(archive, "r:gz") as tf:
                tf.extractall(td, filter="data")
            extracted = Path(td) / "python"
            if not extracted.is_dir():
                raise RuntimeError(f"解压 standalone Python 后未找到 python/ 目录：{td}")
            shutil.move(str(extracted), str(python_dir))
        for rel in MACOS_PRUNE_RELPATHS:
            p = python_dir / rel
            if p.is_dir():
                shutil.rmtree(p)
            elif p.is_file():
                p.unlink()
        # 移除 .pyc / __pycache__ 以外的静态库，保留动态库和标准库
        for a_file in (python_dir / "lib").glob("libpython*.a"):
            a_file.unlink()
        exe = python_dir / "bin" / "python3"
        if not exe.is_file():
            raise RuntimeError(f"standalone Python 缺少 bin/python3：{exe}")
        return exe

    raise ValueError(f"不支持的目标平台：{target}")


def _verify_no_source_leak(app_dir: Path) -> None:
    allowed_py = {
        app_dir / "run.py",
        app_dir / "social_listening_pipeline" / "__init__.py",
    }
    found_py = set(app_dir.rglob("*.py"))
    unexpected = sorted(found_py - allowed_py)
    if unexpected:
        raise RuntimeError(f"发现未预期的 .py 源码文件：{unexpected}")
    for pattern in ("*.c", "*.pyx", "*.pxd", "*.pyc"):
        bad = list(app_dir.rglob(pattern))
        if bad:
            raise RuntimeError(f"发现不该打包的中间文件 {pattern}：{bad}")


def _seed_smoke_db(db_path: Path) -> None:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from social_listening_pipeline import db
    from social_listening_pipeline.models import Comment, Creator, Transcript, Video

    with contextlib.closing(db.connect(db_path)) as conn:
        db.init(conn)
        db.upsert_creator(conn, Creator(platform="douyin", creator_id="c1", name="示例老师"))
        db.upsert_video(conn, Video(
            platform="douyin",
            video_id="v1",
            creator_id="c1",
            title="贵州省考申论归纳概括怎么拿高分",
            url="https://www.douyin.com/video/1",
            likes=88,
            duration_seconds=90,
        ))
        db.save_transcript(conn, Transcript(
            platform="douyin",
            video_id="v1",
            text="今天讲贵州省考申论归纳概括的总括词提炼方法。",
            source="local",
        ))
        db.replace_comments(conn, "douyin", "v1", [Comment(
            platform="douyin",
            video_id="v1",
            comment_id="cm1",
            author_name="一位观众",
            text="请问老师申论总括词怎么找？",
            likes=12,
        )])
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("VACUUM")
    # 确保可以只读打开
    with contextlib.closing(
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    ):
        pass


def _smoke_test_runtime(out_dir: Path, python_exe: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="demo-smoke-") as td:
        root = Path(td) / "SocialTopicDemo"
        shutil.copytree(out_dir, root, symlinks=True)
        db_path = root / "data" / "pipeline.db"
        _seed_smoke_db(db_path)
        skill_dir = root / "skill" / "social-topic-assistant"
        skill_dir.mkdir(parents=True)
        shutil.copy2(
            REPO_ROOT / "integrations" / "workbuddy" / "social-topic-assistant" / "SKILL.md",
            skill_dir / "SKILL.md",
        )
        wb_dir = Path(td) / "workbuddy-home"
        rel_py = python_exe.relative_to(out_dir)
        bundled_py = root / rel_py
        run_py = root / "app" / "run.py"

        # 1. check 命令
        proc1 = subprocess.run(
            [str(bundled_py), "-I", "-u", str(run_py), "check", "--db", str(db_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        checked = json.loads(proc1.stdout)
        assert checked["ok"] is True and checked["tools"] == 7 and checked["total_videos"] == 1

        # 2. tool 命令（无 MCP 时的命令行查库兜底）
        proc_tool = subprocess.run(
            [
                str(bundled_py), "-I", "-u", str(run_py),
                "tool", "topic_brief", "--db", str(db_path), "--query", "申论",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        brief = json.loads(proc_tool.stdout)
        assert brief["evidence_videos"] == 1 and brief["questions_total"] == 1

        # 3. install-workbuddy 命令（注册本地插件 + 写入 mcp.json + 拉起 stdio MCP 握手自检）
        proc2 = subprocess.run(
            [
                str(bundled_py), "-I", "-u", str(run_py),
                "install-workbuddy", "--root", str(root), "--workbuddy-dir", str(wb_dir),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        installed = json.loads(proc2.stdout)
        assert installed["ok"] is True and installed["cli_fallback_ok"] is True
        assert installed["tools"] == 7 and installed["total_videos"] == 1
        assert (wb_dir / "mcp.json").is_file()
        assert (wb_dir / "settings.json").is_file()
        assert (wb_dir / "plugins" / "installed_plugins.json").is_file()
        cache_dir = Path(installed["plugin_cache_dir"])
        assert (cache_dir / ".codebuddy-plugin" / "plugin.json").is_file()
        assert (cache_dir / "skills" / "social-topic-assistant" / "SKILL.md").is_file()
        print("Smoke test passed:", json.dumps(installed, ensure_ascii=False), flush=True)


def build(target: str, out_dir: Path, cache_dir: Path) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    app_dir = out_dir / "app"
    app_pkg_dir = app_dir / "social_listening_pipeline"
    _compile_readonly_modules(app_pkg_dir)
    (app_dir / "run.py").write_text(RUN_PY, encoding="utf-8")
    (app_pkg_dir / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")

    ui_src = SRC_PKG / "ui" / "index.html"
    if not ui_src.is_file():
        raise FileNotFoundError(f"缺少已构建的界面文件：{ui_src}")
    ui_dst = app_pkg_dir / "ui" / "index.html"
    ui_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ui_src, ui_dst)

    _verify_no_source_leak(app_dir)

    python_exe = _install_python_runtime(target, out_dir / "python", cache_dir)
    _smoke_test_runtime(out_dir, python_exe)

    manifest = {
        "target": target,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "modules": READONLY_MODULES,
        "ui_sha256": hashlib.sha256(ui_dst.read_bytes()).hexdigest()[:16],
    }
    (out_dir / "runtime-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Built runtime at {out_dir}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--target",
        required=True,
        choices=["win-x64", "macos-arm64", "macos-x86_64"],
    )
    parser.add_argument("--out", required=True)
    parser.add_argument("--cache-dir", default=str(Path(tempfile.gettempdir()) / "demo-py-cache"))
    args = parser.parse_args()
    build(args.target, Path(args.out).resolve(), Path(args.cache_dir).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
