"""用真实的命令行入口测：采集被kill时，正在跑的外部程序也被终止。"""

import os
import signal
import subprocess
import sys
import time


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
