"""用真实的命令行入口测：采集被kill时，正在跑的外部程序也被终止。"""

import os
import signal
import subprocess
import sys
import time

import pytest


def test_sigterm_to_real_cli_stops_ytdlp(tmp_path):
    pidfile = tmp_path / "ytdlp.pid"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "yt-dlp"  # 冒充yt-dlp：记下自己的进程号，然后一直不结束
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(120)\n"
    )
    fake.chmod(0o755)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'data_dir = "{tmp_path / "data"}"\n[limits]\ndelay_min_seconds = 0\n'
        "delay_max_seconds = 0\n"
    )
    env = os.environ | {
        "CONTENT_PIPELINE_CONFIG": str(cfg),
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
    }
    cli = subprocess.Popen(
        [sys.executable, "-m", "content_pipeline.cli", "collect", "bilibili",
         "--video", "https://www.bilibili.com/video/BV13x41117TL"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.05)
        child = int(pidfile.read_text())
        cli.send_signal(signal.SIGTERM)
        cli.send_signal(signal.SIGTERM)  # 连发两次也不能打断清理
        assert cli.wait(timeout=15) == 130
        time.sleep(0.3)
        try:
            os.kill(child, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        assert not alive
    finally:
        if cli.poll() is None:
            cli.kill()


def test_stop_request_between_start_and_registration_still_kills_child(monkeypatch):
    """停止请求正好落在「子进程刚起来、还没登记」的那一刻，子进程也必须被终止。

    处理函数不抛异常，所以不管信号由哪个线程收到、有没有别的线程，这个窗口都不会漏。
    """
    import subprocess as sp

    from content_pipeline import runner

    started = []
    real = sp.Popen

    class PopenThenStop(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            started.append(self.pid)
            runner.request_stop()  # 子进程已起来，调用方还没拿到它

    monkeypatch.setattr(runner.subprocess, "Popen", PopenThenStop)
    begin = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        runner.run([sys.executable, "-c", "import time; time.sleep(600)"], timeout=900)
    # 必须是被立刻终止的，而不是等子进程自己跑完
    assert time.monotonic() - begin < 10
    time.sleep(0.3)
    assert started
    with pytest.raises(ProcessLookupError):
        os.kill(started[0], 0)


def test_stop_request_from_another_thread_while_running(tmp_path):
    import threading

    from content_pipeline import runner

    threading.Timer(0.5, runner.request_stop).start()
    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        runner.run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=120)
    assert time.monotonic() - start < 10


def test_stop_request_is_repeatable_and_blocks_new_runs():
    from content_pipeline import runner

    runner.request_stop()
    runner.request_stop()
    with pytest.raises(KeyboardInterrupt):
        runner.run([sys.executable, "-c", "print(1)"])
    with pytest.raises(KeyboardInterrupt):
        runner.sleep(30)


def test_handler_does_not_raise():
    from content_pipeline import cli, runner

    cli.on_stop_signal(signal.SIGTERM, None)  # 不抛异常
    cli.on_stop_signal(signal.SIGTERM, None)
    assert runner.stop_requested()
