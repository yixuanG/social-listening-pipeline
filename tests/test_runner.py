"""用真实的子进程测外部程序的调用。"""

import sys
import time

from content_pipeline import runner

PY = sys.executable


def script(code: str) -> list[str]:
    return [PY, "-u", "-c", code]


def test_normal_run():
    r = runner.run(script("import sys; print('out'); print('err', file=sys.stderr)"))
    assert r.ok and r.stdout == "out\n" and r.stderr == "err\n"


def test_killed_as_soon_as_marker_appears():
    code = (
        "import sys, time\n"
        "print('WARNING: HTTP Error 412: Precondition Failed', file=sys.stderr)\n"
        "time.sleep(30)\n"
        "print('不该走到这里')\n"
    )
    start = time.monotonic()
    r = runner.run(script(code), timeout=60, abort_markers=["HTTP Error 412"])
    assert time.monotonic() - start < 10
    assert r.aborted_on == "HTTP Error 412" and not r.ok
    assert "HTTP Error 412" in r.stderr and "不该走到这里" not in r.stdout


def test_timeout_keeps_what_was_already_printed():
    code = (
        "import sys, time\n"
        "print('已经打印的警告', file=sys.stderr)\n"
        "time.sleep(30)\n"
    )
    r = runner.run(script(code), timeout=2)
    assert r.timed_out and r.returncode == 124 and not r.ok
    assert "已经打印的警告" in r.stderr and "超过2秒" in r.stderr


def test_nonzero_exit():
    r = runner.run(script("import sys; sys.exit(3)"))
    assert r.returncode == 3 and not r.ok
