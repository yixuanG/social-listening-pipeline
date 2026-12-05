"""用真实的命令行入口测：采集被kill时，正在跑的外部程序也被终止。"""

import os
import signal
import subprocess
import sys
import time

import pytest


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_sigterm_to_real_cli_stops_ytdlp(tmp_path):
    pidfile = tmp_path / "ytdlp.pid"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    body = (
        "import os, time\n"
        f"open({str(pidfile)!r}, 'w', encoding='utf-8').write(str(os.getpid()))\n"
        "time.sleep(120)\n"
    )
    if sys.platform == "win32":
        script = bindir / "fake_ytdlp.py"
        script.write_text(body, encoding="utf-8")
        (bindir / "yt-dlp.cmd").write_text(
            f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
    else:
        fake = bindir / "yt-dlp"  # 冒充yt-dlp：记下自己的进程号，然后一直不结束
        fake.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
        fake.chmod(0o755)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'data_dir = "{(tmp_path / "data").as_posix()}"\n[limits]\ndelay_min_seconds = 0\n'
        "delay_max_seconds = 0\n",
        encoding="utf-8",
    )
    env = os.environ | {
        "SOCIAL_LISTENING_PIPELINE_CONFIG": str(cfg),
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
    }
    popen_kw = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if sys.platform == "win32"
        else {}
    )
    cli = subprocess.Popen(
        [sys.executable, "-m", "social_listening_pipeline.cli", "collect", "bilibili",
         "--video", "https://www.bilibili.com/video/BV13x41117TL"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **popen_kw,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if pidfile.exists() and pidfile.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.05)
        child = int(pidfile.read_text(encoding="utf-8"))
        stop_sig = signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM
        cli.send_signal(stop_sig)
        cli.send_signal(stop_sig)  # 连发两次也不能打断清理
        assert cli.wait(timeout=15) == 130
        time.sleep(0.3)
        assert not _pid_alive(child)
    finally:
        if cli.poll() is None:
            cli.kill()


def test_stop_request_between_start_and_registration_still_kills_child(monkeypatch):
    """停止请求正好落在「子进程刚起来、还没登记」的那一刻，子进程也必须被终止。

    处理函数不抛异常，所以不管信号由哪个线程收到、有没有别的线程，这个窗口都不会漏。
    """
    import subprocess as sp

    from social_listening_pipeline import runner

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
    assert not _pid_alive(started[0])


def test_stop_request_from_another_thread_while_running(tmp_path):
    import threading

    from social_listening_pipeline import runner

    threading.Timer(0.5, runner.request_stop).start()
    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        runner.run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=120)
    assert time.monotonic() - start < 10


def test_stop_request_is_repeatable_and_blocks_new_runs():
    from social_listening_pipeline import runner

    runner.request_stop()
    runner.request_stop()
    with pytest.raises(KeyboardInterrupt):
        runner.run([sys.executable, "-c", "print(1)"])
    with pytest.raises(KeyboardInterrupt):
        runner.sleep(30)


def test_handler_does_not_raise():
    from social_listening_pipeline import cli, runner

    cli.on_stop_signal(signal.SIGTERM, None)  # 不抛异常
    cli.on_stop_signal(signal.SIGTERM, None)
    assert runner.stop_requested()


# ---- 以下对应换用6.2 Sol后第一轮审查指出的问题 ----


def test_both_signals_are_routed_to_stop_request_and_restored_afterwards():
    from social_listening_pipeline import cli

    before = {sig: signal.getsignal(sig) for sig in cli.STOP_SIGNALS}
    previous = cli.install_stop_handlers()
    try:
        assert signal.getsignal(signal.SIGINT) is cli.on_stop_signal
        assert signal.getsignal(signal.SIGTERM) is cli.on_stop_signal
    finally:
        cli.restore_handlers(previous)
    assert {sig: signal.getsignal(sig) for sig in cli.STOP_SIGNALS} == before


def test_real_signal_during_interruptible_sleep_does_not_hang():
    """真实信号正好打断等待：处理函数不能把自己卡死。"""
    import threading

    from social_listening_pipeline import cli, runner

    previous = cli.install_stop_handlers()
    try:
        for delay in (0.05, 0.15, 0.3):
            runner.reset_stop()
            threading.Timer(delay, signal.raise_signal, (signal.SIGINT,)).start()
            begin = time.monotonic()
            with pytest.raises(KeyboardInterrupt):
                runner.sleep(30)
            assert time.monotonic() - begin < 5
    finally:
        cli.restore_handlers(previous)


def test_two_real_signals_in_a_row_do_not_hang():
    from social_listening_pipeline import cli, runner

    previous = cli.install_stop_handlers()
    try:
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGINT)
        time.sleep(0.05)
        assert runner.stop_requested()
    finally:
        cli.restore_handlers(previous)


def test_stop_does_not_leak_into_the_next_collect_in_same_process(tmp_path, monkeypatch):
    from social_listening_pipeline import cli, runner

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(cfg))
    seen = []
    monkeypatch.setattr(
        "social_listening_pipeline.pipeline.collect",
        lambda *a, **k: seen.append(runner.stop_requested()) or _Summary(),
    )
    runner.request_stop()  # 上一次采集被中断后留下的记号
    before = signal.getsignal(signal.SIGINT)
    assert cli.main(["collect", "bilibili", "--video", "BV13x41117TL"]) == 0
    assert seen == [False]
    assert signal.getsignal(signal.SIGINT) == before


class _Summary:
    run_id = 1
    found = new_videos = already_had = with_subtitle = comments = audio = skipped = failed = 0
    stopped_reason = ""


def test_handlers_are_restored_even_when_opening_the_database_fails(tmp_path, monkeypatch):
    from social_listening_pipeline import cli

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("SOCIAL_LISTENING_PIPELINE_CONFIG", str(cfg))

    def boom(cfg_):
        raise RuntimeError("库打不开")

    monkeypatch.setattr(cli, "_open", boom)
    before = {sig: signal.getsignal(sig) for sig in cli.STOP_SIGNALS}
    with pytest.raises(RuntimeError):
        cli.main(["collect", "bilibili", "--video", "BV13x41117TL"])
    assert {sig: signal.getsignal(sig) for sig in cli.STOP_SIGNALS} == before
