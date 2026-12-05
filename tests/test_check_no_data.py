import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "check_no_data.py"
_HAS_GIT = shutil.which("git") is not None


def check(tmp_path, files: dict[str, str]) -> tuple[int, str]:
    if not _HAS_GIT:
        pytest.skip("环境里没有git命令")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name, text in files.items():
        f = tmp_path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    r = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=tmp_path, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    return r.returncode, r.stdout


def test_netscape_cookie_file_is_caught_whatever_its_name(tmp_path):
    line = "\t".join([".example.invalid", "TRUE", "/", "FALSE", "1999999999", "name", "value"])
    code, out = check(tmp_path, {"nested/bilibili.txt": line + "\n"})
    assert code == 1 and "cookie" in out


def test_session_cookie_without_expiry_is_caught(tmp_path):
    line = "\t".join([".example.invalid", "TRUE", "/", "FALSE", "", "name", "value"])
    code, _ = check(tmp_path, {"x/y.txt": line + "\n"})
    assert code == 1


def test_source_file_with_cookie_in_name_is_fine(tmp_path):
    code, out = check(tmp_path, {"nested/test_cookie_parser.py": "x = 1\n"})
    assert code == 0, out


def test_cookie_data_file_name_is_caught(tmp_path):
    code, _ = check(tmp_path, {"data/cookies.txt": "anything\n"})
    assert code == 1


def test_ordinary_tab_separated_text_is_fine(tmp_path):
    code, out = check(tmp_path, {"notes.tsv": "平台\t视频\t标题\n"})
    assert code == 0, out


def test_script_is_importable():
    spec = importlib.util.spec_from_file_location("check_no_data", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(mod.main)
