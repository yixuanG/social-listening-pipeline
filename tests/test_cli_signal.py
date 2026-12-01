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
        cli.wait(timeout=15)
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


def test_second_sigterm_is_ignored_once_cleanup_has_started():
    from content_pipeline import cli

    before = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(KeyboardInterrupt):
            cli.on_sigterm(signal.SIGTERM, None)
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, before)


def test_signal_arriving_right_after_child_starts_still_cleans_it_up(monkeypatch):
    """信号正好落在「子进程刚起来、还没记下来」的那一刻，子进程也必须被终止。"""
    import subprocess as sp

    from content_pipeline import runner

    started = []
    real = sp.Popen

    class PopenThenSignal(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            started.append(self.pid)
            os.kill(os.getpid(), signal.SIGTERM)  # 子进程已起来，调用方还没拿到它

    def term(signum, frame):
        raise KeyboardInterrupt

    before = signal.signal(signal.SIGTERM, term)
    monkeypatch.setattr(runner.subprocess, "Popen", PopenThenSignal)
    try:
        with pytest.raises(KeyboardInterrupt):
            runner.run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=120)
    finally:
        signal.signal(signal.SIGTERM, before)
    time.sleep(0.3)
    assert started
    with pytest.raises(ProcessLookupError):
        os.kill(started[0], 0)


def test_child_does_not_inherit_blocked_signals():
    from content_pipeline import runner

    code = (
        "import signal\n"
        "m = signal.pthread_sigmask(signal.SIG_BLOCK, [])\n"
        "print(int(signal.SIGTERM in m or signal.SIGINT in m))\n"
    )
    assert runner.run([sys.executable, "-c", code]).stdout.strip() == "0"
