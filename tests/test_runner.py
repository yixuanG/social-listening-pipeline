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


# ---- 第三轮代码审查指出的问题 ----


def test_marker_without_newline_still_stops_at_once():
    code = (
        "import sys, time\n"
        "sys.stderr.write('WARNING: HTTP Error 412')\n"
        "sys.stderr.flush()\n"
        "time.sleep(30)\n"
    )
    start = time.monotonic()
    r = runner.run(script(code), timeout=60, abort_markers=["HTTP Error 412"])
    assert time.monotonic() - start < 10 and r.aborted_on == "HTTP Error 412"


def test_marker_split_across_two_writes_is_found():
    code = (
        "import sys, time\n"
        "sys.stderr.write('xx HTTP Err'); sys.stderr.flush(); time.sleep(0.5)\n"
        "sys.stderr.write('or 412 yy'); sys.stderr.flush(); time.sleep(30)\n"
    )
    r = runner.run(script(code), timeout=60, abort_markers=["HTTP Error 412"])
    assert r.aborted_on == "HTTP Error 412" and "HTTP Error 412" in r.stderr


def test_large_output_is_complete():
    code = (
        "import sys\n"
        "sys.stdout.write('a' * 1_500_000)\n"
        "sys.stderr.write('b' * 600_000)\n"
    )
    r = runner.run(script(code), abort_markers=["HTTP Error 412"])
    assert r.ok and len(r.stdout) == 1_500_000 and len(r.stderr) == 600_000


def test_grandchild_holding_the_pipes_does_not_lose_output_or_hang():
    code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print('tail')\n"
    )
    start = time.monotonic()
    r = runner.run(script(code), timeout=60)
    assert r.stdout == "tail\n" and r.returncode == 0
    assert time.monotonic() - start < 10


def test_sigterm_to_cli_also_stops_the_external_program(tmp_path):
    """采集被kill时，正在跑的外部程序不能留下继续请求。"""
    import os
    import signal
    import subprocess

    pidfile = tmp_path / "child.pid"
    child = tmp_path / "child.py"
    child.write_text(
        "import os, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import signal, sys\n"
        "from content_pipeline import runner\n"
        "def term(s, f):\n"
        "    raise KeyboardInterrupt\n"
        "signal.signal(signal.SIGTERM, term)\n"
        "try:\n"
        "    runner.run([sys.executable, sys.argv[1], sys.argv[2]], timeout=120)\n"
        "except KeyboardInterrupt:\n"
        "    sys.exit(130)\n"
    )
    p = subprocess.Popen([PY, str(parent), str(child), str(pidfile)])
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if pidfile.exists() and pidfile.read_text().strip():
            break
        time.sleep(0.05)
    child_pid = int(pidfile.read_text())
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=10) == 130
    time.sleep(0.3)
    try:
        os.kill(child_pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert not alive
