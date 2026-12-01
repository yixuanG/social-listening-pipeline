"""命令行入口：cpipe。"""

from __future__ import annotations

import argparse
import signal
import sys

from . import config as config_mod
from . import db, export
from .models import PLATFORMS, STAGES


def _open(cfg: config_mod.Config):
    conn = db.connect(cfg.db_path)
    db.init(conn)
    return conn


def cmd_init(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    _open(cfg).close()
    cfg.audio_dir.mkdir(parents=True, exist_ok=True)
    print(f"库已就绪：{cfg.db_path}")
    return 0


def cmd_status(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    conn = _open(cfg)
    for table, n in db.counts(conn).items():
        print(f"{table}: {n}")
    for stage in STAGES:
        print(f"待做 {stage}: {len(db.pending(conn, stage))}")
    return 0


def cmd_export(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    conn = _open(cfg)
    path, n = export.export(conn, cfg.export_dir, platform=args.platform, run_id=args.run)
    print(f"导出{n}条视频：{path}")
    return 0


def _positive_int(text: str) -> int:
    n = int(text)
    if n <= 0:
        raise argparse.ArgumentTypeError("必须是大于0的整数")
    return n


def on_stop_signal(signum, frame) -> None:
    """Ctrl-C或kill：终止正在跑的外部程序，并让采集在下一个安全的位置退出。

    这里不直接抛异常，可以重复触发。详见runner.request_stop。
    """
    from . import runner

    runner.request_stop()


STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def install_stop_handlers() -> dict:
    """Ctrl-C和kill都走停止请求。返回原来的处理方式，用完要恢复。"""
    return {sig: signal.signal(sig, on_stop_signal) for sig in STOP_SIGNALS}


def restore_handlers(previous: dict) -> None:
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def cmd_collect(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    import fcntl

    from . import pipeline, runner
    from .throttle import Throttle

    if not (args.creator or args.topic or args.video):
        print("至少给一个：--creator、--topic、--video", file=sys.stderr)
        return 2
    if args.platform != "bilibili":
        print(f"{args.platform}还没实现", file=sys.stderr)
        return 2

    # 同一时间只允许一个采集在跑：两个一起跑会重复请求，间隔也不作数
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    lock = (cfg.data_dir / "collect.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("已经有一个采集在运行，等它结束再试。", file=sys.stderr)
        return 2

    from .platforms.bilibili.client import Client
    from .platforms.bilibili.collector import BilibiliCollector

    throttle = Throttle(cfg.limits.delay_min_seconds, cfg.limits.delay_max_seconds)
    client = Client(cfg.cookies_dir / "bilibili.txt", throttle, cfg.tmp_dir)
    collector = BilibiliCollector(client)
    if not client.logged_in:
        print("没有登录信息：只能采指定的单条视频，取不到字幕，评论最多3条。")

    runner.reset_stop()  # 同一个进程里上一次采集留下的停止记号不带到这一次
    previous = install_stop_handlers()

    try:
        conn = _open(cfg)
        s = pipeline.collect(
            conn, cfg, collector, throttle,
            creator=args.creator or "", topic=args.topic or "",
            videos=args.video, limit=args.limit, refresh=args.refresh,
        )
    except KeyboardInterrupt:
        print("\n已中断。再次运行同一条命令会从断点继续。", file=sys.stderr)
        return 130
    finally:
        restore_handlers(previous)
    print(
        f"\n本次任务编号{s.run_id}：找到{s.found}条，新采{s.new_videos}条，以前采过{s.already_had}条，"
        f"有字幕{s.with_subtitle}条，评论{s.comments}条，音频{s.audio}个，"
        f"跳过{s.skipped}次，失败{s.failed}次"
    )
    if s.stopped_reason:
        print(f"提前停止：{s.stopped_reason}")
        return 3
    return 1 if s.failed else 0


def cmd_transcribe(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    from . import transcribe

    try:
        worker = transcribe.make(cfg.transcribe)
        conn = _open(cfg)
        s = transcribe.run(conn, worker, limit=args.limit)
    except transcribe.BackendUnavailable as e:
        print(e, file=sys.stderr)
        return 2
    speed = f"，约{s.audio_seconds / s.work_seconds:.1f}倍实时" if s.work_seconds else ""
    kept = f"，已有别的逐字稿而保留{s.kept_existing}条" if s.kept_existing else ""
    print(f"\n转写完成{s.done}条，失败{s.failed}条，音频文件缺失{s.missing_audio}条{kept}{speed}")
    return 1 if s.failed or s.missing_audio else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cpipe", description="四平台视频内容采集管线")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="建库和数据目录").set_defaults(func=cmd_init)
    sub.add_parser("status", help="看库里有多少数据、各步骤还剩多少").set_defaults(func=cmd_status)

    p = sub.add_parser("export", help="导出表格和每条视频的Markdown")
    p.add_argument("--platform", choices=PLATFORMS)
    p.add_argument("--run", type=int, help="只导出某一次采集任务的视频")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("collect", help="采集：信息、字幕、评论、音频")
    p.add_argument("platform", choices=PLATFORMS)
    p.add_argument("--creator", help="博主主页链接或编号，采全部投稿")
    p.add_argument("--topic", help="主题关键词，按搜索结果采")
    p.add_argument("--video", action="append", help="单条视频链接，可重复")
    p.add_argument("--limit", type=int, default=50, help="按主题搜索时最多取多少条")
    p.add_argument(
        "--refresh", action="store_true",
        help="信息、字幕、评论重新取一遍（比如上次没登录，这次登录了）。音频不重下",
    )
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("transcribe", help="把有音频、还没有逐字稿的视频转成文字")
    p.add_argument("--limit", type=_positive_int, help="这次最多转多少条")
    p.set_defaults(func=cmd_transcribe)

    args = parser.parse_args(argv)
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    return args.func(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
