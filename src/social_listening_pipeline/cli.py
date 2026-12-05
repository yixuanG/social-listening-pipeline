"""命令行入口：cpipe。"""

from __future__ import annotations

import argparse
import signal
import sys
from contextlib import closing, contextmanager
from pathlib import Path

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
    todo = 0
    for row in db.relevance_candidates(conn):
        old = db.get_relevance(conn, row["platform"], row["video_id"], row["topic"])
        if old is None or old["status"] != "done":
            todo += 1
    print(f"待判相关性（视频×主题）: {todo}")
    return 0


def cmd_export(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    conn = _open(cfg)
    topic = args.topic
    if not topic and args.run is not None:
        row = conn.execute("SELECT topic FROM runs WHERE run_id=?", (args.run,)).fetchone()
        topic = row["topic"] if row else ""
    out_dir = cfg.export_dir / export.safe_name(topic) if topic else cfg.export_dir
    keep = "all" if args.all else ("relevant" if args.only_relevant else "default")
    r = export.export(
        conn, out_dir, platform=args.platform, run_id=args.run, topic=topic or None, keep=keep
    )
    print(f"导出{r.count}条视频：{r.csv_path}")
    if topic:
        print(
            f"主题「{topic}」：滤掉{r.dropped}条，"
            f"另有{r.unjudged}条还没判过相关性（照常导出）"
        )
    return 0


def cmd_preprocess(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    from . import search

    with closing(_open(cfg)) as conn:
        count = search.rebuild(conn)
    print(f"已为{count}条视频重建搜索文本。")
    return 0


SEARCH_FIELDS = {"title": "标题", "caption": "平台文案", "transcript": "逐字稿", "comment": "评论"}


def _terminal_line(text: str) -> str:
    """不让平台文本里的换行和控制字符改写终端输出。"""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def cmd_search(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    from . import search
    from .preprocess import normalize_text

    if not normalize_text(args.query):
        print("搜索词不能为空。", file=sys.stderr)
        return 2
    with closing(_open(cfg)) as conn:
        results = search.search(conn, args.query, platform=args.platform, limit=args.limit)
    if not results:
        print("没有匹配的视频。")
        return 0
    for result in results:
        title = _terminal_line(result.title) or "（无标题）"
        print(f"[{result.platform}/{_terminal_line(result.video_id)}] {title}")
        if result.url:
            print(f"  {_terminal_line(result.url)}")
        for hit in result.hits:
            label = SEARCH_FIELDS[hit.field] + ("（仅话题标签）" if hit.tag_only else "")
            print(f"  {label}：{_terminal_line(hit.snippet)}")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """配置有问题也照常启动：错误放在每次调用的结果里，AI助手那边能看到原因。"""
    import json
    from pathlib import Path

    from . import mcp_server

    path = Path(args.config).expanduser() if args.config else config_mod.config_path()
    if args.print_config:
        print(json.dumps(mcp_server.workbuddy_config(path), ensure_ascii=False, indent=2))
        return 0
    return mcp_server.serve(path)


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


STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT) + (
    (signal.SIGBREAK,) if hasattr(signal, "SIGBREAK") else ()
)


def install_stop_handlers() -> dict:
    """Ctrl-C和kill都走停止请求。返回原来的处理方式，用完要恢复。"""
    return {sig: signal.signal(sig, on_stop_signal) for sig in STOP_SIGNALS}


def restore_handlers(previous: dict) -> None:
    for sig, handler in previous.items():
        signal.signal(sig, handler)


class CollectLockBusy(Exception):
    """已经有一个采集或导入任务在运行。"""


@contextmanager
def acquire_collect_lock(data_dir: Path):
    """获取跨平台采集/导入互斥锁（非阻塞）。退出块时自动释放。"""
    from filelock import FileLock, Timeout

    data_dir.mkdir(parents=True, exist_ok=True)
    lock = FileLock(data_dir / "collect.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout as e:
        raise CollectLockBusy from e
    try:
        yield lock
    finally:
        lock.release()


def cmd_collect(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    if not (args.creator or args.topic or args.video):
        print("至少给一个：--creator、--topic、--video", file=sys.stderr)
        return 2
    if args.platform not in ("bilibili", "douyin", "xiaohongshu"):
        print(f"{args.platform}还没实现", file=sys.stderr)
        return 2

    # 同一时间只允许一个采集在跑：两个一起跑会重复请求，间隔也不作数
    try:
        with acquire_collect_lock(cfg.data_dir):
            return _run_collect(cfg, args)
    except CollectLockBusy:
        print("已经有一个采集在运行，等它结束再试。", file=sys.stderr)
        return 2


def _run_collect(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    from . import pipeline, runner
    from .throttle import Throttle

    runner.reset_stop()  # 同一个进程里上一次采集留下的停止记号不带到这一次
    opened = None  # 这次采集开的浏览器窗口（只有小红书用）
    soft: tuple[type[Exception], ...] = ()
    throttle = Throttle(cfg.limits.delay_min_seconds, cfg.limits.delay_max_seconds)
    if args.platform == "douyin":
        from pathlib import Path

        from .platforms.douyin.client import Client as DouyinClient
        from .platforms.douyin.collector import DouyinCollector

        log_dir = Path(cfg.douyin.log_dir).expanduser() if cfg.douyin.log_dir else None
        client = DouyinClient(cfg.douyin.api_url, throttle, log_dir)
        collector = DouyinCollector(client)
        why = "取不到数据时分不清原因，一律记为失败。"
        if log_dir is None:
            print(f"没有配置TikTokDownloader的日志目录：{why}")
        elif client.log_dir is None:
            print(f"配置里的日志目录不存在（{log_dir}）：{why}")
        try:
            if not client.logged_in:
                print("TikTokDownloader里没有登录信息：只能采指定的单条视频和它的评论，"
                      "不能按博主或关键词采。")
        except Exception as e:  # noqa: BLE001 连不上、回应读不了：没法开始
            print(e, file=sys.stderr)
            return 2
    elif args.platform == "xiaohongshu":
        collector = None  # 要先开浏览器，放到下面和采集一起做，保证怎么退出都会把窗口关掉
    else:
        from .platforms.bilibili.client import Client
        from .platforms.bilibili.collector import BilibiliCollector

        client = Client(cfg.cookies_dir / "bilibili.txt", throttle, cfg.tmp_dir)
        collector = BilibiliCollector(client)
        if not client.logged_in:
            print("没有登录信息：只能采指定的单条视频，取不到字幕，评论最多3条。")

    previous = install_stop_handlers()

    try:
        if args.platform == "xiaohongshu":
            from . import browser as browser_mod
            from .platforms.xiaohongshu import collector as xhs_collector
            from .platforms.xiaohongshu.collector import XiaohongshuCollector

            # 找视频这一步出的错（列表没取全、浏览器窗口被关掉）：说清楚，不甩一屏报错
            soft = (browser_mod.BrowserError, xhs_collector.CollectError)
            try:
                opened = browser_mod.launch(
                    browser_mod.find_browser(cfg.browser.path), cfg.profile_dir("xiaohongshu"),
                    headless=cfg.browser.headless, track="/api/sns/web/",
                )
            except Exception as e:  # noqa: BLE001 浏览器没装、起不来：没法开始
                print(e, file=sys.stderr)
                return 2
            collector = XiaohongshuCollector(opened.page, throttle)
        conn = _open(cfg)
        s = pipeline.collect(
            conn, cfg, collector, throttle,
            creator=args.creator or "", topic=args.topic or "",
            videos=args.video, limit=args.limit, refresh=args.refresh,
        )
    except KeyboardInterrupt:
        print("\n已中断。再次运行同一条命令会从断点继续。", file=sys.stderr)
        return 130
    except soft as e:
        print(f"采集没有完成：{e}", file=sys.stderr)
        return 1
    finally:
        restore_handlers(previous)
        if opened is not None:
            opened.close()
    print(
        f"\n本次任务编号{s.run_id}：找到{s.found}条，新采{s.new_videos}条，以前采过{s.already_had}条，"
        f"有字幕{s.with_subtitle}条，评论{s.comments}条，音频{s.audio}个，"
        f"跳过{s.skipped}次，失败{s.failed}次"
    )
    if s.stopped_reason:
        print(f"提前停止：{s.stopped_reason}")
        return 3
    return 1 if s.failed else 0


def cmd_import(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    """把一个文件夹里已经下好的视频登记进库。不联网。"""
    from . import local_import

    folder = Path(args.folder).expanduser().resolve()
    data = cfg.data_dir.resolve()
    if folder == data or data in folder.parents or folder in data.parents:
        # 不然会把管线自己转出来的音频又当成新视频导一遍
        print("要导入的文件夹不能是数据目录，也不能在它里面或把它包在里面。", file=sys.stderr)
        return 2
    try:
        collector = local_import.LocalCollector(folder, args.platform, args.creator or "")
        refs = collector.refs()
    except local_import.BadImport as e:
        print(e, file=sys.stderr)
        return 2
    if not refs:
        print("这个文件夹里没有找到视频或音频文件。", file=sys.stderr)
        return 2
    # 和采集共用一把锁：两个一起跑会抢同一个转码中的文件
    try:
        with acquire_collect_lock(cfg.data_dir):
            return _run_import(cfg, collector, refs)
    except CollectLockBusy:
        print("已经有一个采集或导入在运行，等它结束再试。", file=sys.stderr)
        return 2


def _run_import(cfg: config_mod.Config, collector, refs: list[str]) -> int:
    from . import pipeline, runner
    from .throttle import Throttle

    runner.reset_stop()
    previous = install_stop_handlers()
    try:
        conn = _open(cfg)
        s = pipeline.collect(conn, cfg, collector, Throttle(0, 0), videos=refs)  # 本地文件不用等
    except KeyboardInterrupt:
        print("\n已中断。再次运行同一条命令会从断点继续。", file=sys.stderr)
        return 130
    finally:
        restore_handlers(previous)
    print(
        f"\n本次任务编号{s.run_id}：文件{s.found}个，新登记{s.new_videos}条，"
        f"以前导入过{s.already_had}条，转好音频{s.audio}个，失败{s.failed}次"
    )
    for line in s.errors:
        print(f"  {line}")
    if s.stopped_reason:
        print(f"提前停止：{s.stopped_reason}")
        return 3
    if s.audio:
        print("接下来运行 cpipe transcribe 转成文字。")
    return 1 if s.failed else 0


def cmd_login(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    """开一个浏览器窗口让使用者登录。登录状态留在这个平台专用的资料目录里。"""
    from . import browser as browser_mod
    from .platforms import xiaohongshu
    from .platforms.xiaohongshu.collector import XiaohongshuCollector
    from .throttle import Throttle

    if args.platform != "xiaohongshu":
        print(f"{args.platform}不用这个办法登录，见README。", file=sys.stderr)
        return 2
    try:
        opened = browser_mod.launch(
            browser_mod.find_browser(cfg.browser.path), cfg.profile_dir("xiaohongshu"),
            track="/api/sns/web/",
        )
    except Exception as e:  # noqa: BLE001
        print(e, file=sys.stderr)
        return 2
    try:
        opened.page.goto(f"{xiaohongshu.HOME}/explore")
        print("浏览器窗口已打开。请在里面用小号登录小红书（建议扫码）。")
        print("如果浏览器先弹出自己的欢迎页，先把它点完。登录好之后回到这里按回车。")
        input()
        # 和采集时用同一套办法判断登录了没有
        checker = XiaohongshuCollector(opened.page, Throttle(0, 0))
        checker.start()
        print("已登录。" if checker.logged_in else "还没有登录上。可以再运行一次这条命令。")
        return 0 if checker.logged_in else 1
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130
    except Exception as e:  # noqa: BLE001 窗口被关掉、被要求验证等：说清楚，不甩一屏报错
        print(f"没有完成：{e}", file=sys.stderr)
        return 1
    finally:
        opened.close()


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


def cmd_relevance(cfg: config_mod.Config, args: argparse.Namespace) -> int:
    from . import relevance, runner
    from .relevance import llm

    conn = _open(cfg)
    if args.run is not None and not args.topic:
        row = conn.execute("SELECT topic FROM runs WHERE run_id=?", (args.run,)).fetchone()
        if row is None:
            print(f"没有编号为{args.run}的采集任务", file=sys.stderr)
            return 2
        if not row["topic"]:
            print(f"任务{args.run}不是按主题采的，请用--topic指定要按哪个主题筛", file=sys.stderr)
            return 2
    judge = None
    if not args.dry_run:
        try:
            judge = llm.Judge(cfg.llm, sleep=runner.sleep)
        except llm.Unavailable as e:
            print(f"{e}\n这次只给规则能下结论的视频记结果。")
    runner.reset_stop()
    previous = install_stop_handlers()
    try:
        s = relevance.run(
            conn, cfg, judge, topic=args.topic, run_id=args.run, platform=args.platform,
            limit=args.limit, refresh=args.refresh, stale_only=args.stale,
            allow_no_transcript=args.allow_no_transcript, dry_run=args.dry_run,
        )
    except llm.Unavailable as e:
        print(f"大模型接口用不了，已停下：{e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断。判完的已经存好，再次运行会接着判。", file=sys.stderr)
        return 130
    finally:
        restore_handlers(previous)
    head = "试算（没有写库、没有调用大模型）：" if args.dry_run else ""
    print(
        f"\n{head}候选{s.candidates}条，规则判了{s.by_rule}条，大模型判了{s.by_llm}条"
        f"（相关{s.relevant}、沾边{s.partial}、不相关{s.irrelevant}），"
        f"以前判过{s.already_done}条，没判成{s.failed}条"
    )
    if s.need_llm:
        print(f"有{s.need_llm}条需要大模型判")
    if s.waiting_transcript:
        print(
            f"有{s.waiting_transcript}条还没有逐字稿，先跳过。"
            "请先运行cpipe transcribe，或加--allow-no-transcript只凭标题和简介判"
        )
    if s.stale and not args.stale and not args.refresh:
        print(f"有{s.stale}条旧结论的口径已经变了（改过主题说明，或后来有了逐字稿），可加--stale重判")
    if s.stopped_reason:
        print(f"提前停止：{s.stopped_reason}")
        return 3
    return 1 if s.failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cpipe", description="四平台视频内容采集管线")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="建库和数据目录").set_defaults(func=cmd_init)
    sub.add_parser("status", help="看库里有多少数据、各步骤还剩多少").set_defaults(func=cmd_status)
    p = sub.add_parser("preprocess", help="用库里的原始内容重建搜索文本")
    p.set_defaults(func=cmd_preprocess)

    p = sub.add_parser("search", help="在本地资料库里按字面检索视频")
    p.add_argument("query", help="搜索词或短语")
    p.add_argument("--platform", choices=PLATFORMS, help="只搜指定平台")
    p.add_argument("--limit", type=_positive_int, default=20, help="最多返回多少条视频（默认20）")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("export", help="导出表格和每条视频的Markdown")
    p.add_argument("--platform", choices=PLATFORMS)
    p.add_argument("--run", type=int, help="只导出某一次采集任务的视频")
    p.add_argument("--topic", help="按主题导出：默认滤掉判为不相关的")
    p.add_argument("--all", action="store_true", help="按主题导出时，不相关的也导出")
    p.add_argument("--only-relevant", action="store_true",
                   help="按主题导出时，沾边的也滤掉（还没判过的照常导出）")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("relevance", help="判断视频是否真的属于它的主题")
    p.add_argument("--run", type=int, help="只判某一次采集任务的视频")
    p.add_argument("--topic", help="按这个主题判；和--run一起用时可对任意任务的视频按该主题筛")
    p.add_argument("--platform", choices=PLATFORMS)
    p.add_argument("--limit", type=_positive_int, help="这次最多判多少条")
    p.add_argument("--refresh", action="store_true", help="判过的也重新判")
    p.add_argument("--stale", action="store_true", help="只重判口径已经变了的旧结论")
    p.add_argument("--allow-no-transcript", action="store_true",
                   help="还没有逐字稿的也判（只凭标题、简介、标签）")
    p.add_argument("--dry-run", action="store_true",
                   help="只看规则能判多少、多少要交给大模型，不写库、不调用大模型")
    p.set_defaults(func=cmd_relevance)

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

    p = sub.add_parser("import", help="把一个文件夹里已经下好的视频登记进库（不联网）")
    p.add_argument("folder", help="放视频的文件夹。里面可以有一份manifest.csv补充标题、博主等")
    p.add_argument("--platform", choices=PLATFORMS, default="channels",
                   help="这些视频算哪个平台的（默认视频号）")
    p.add_argument("--creator", help="博主名字。清单里没写时用它；也没给时用子文件夹名")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("login", help="开浏览器窗口登录（小红书用）")
    p.add_argument("platform", choices=PLATFORMS)
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("transcribe", help="把有音频、还没有逐字稿的视频转成文字")
    p.add_argument("--limit", type=_positive_int, help="这次最多转多少条")
    p.set_defaults(func=cmd_transcribe)

    p = sub.add_parser(
        "mcp", help="作为MCP服务运行（只读），让WorkBuddy等AI助手检索本地资料库"
    )
    p.add_argument("--config", help="配置文件路径；不填时和其他命令一样找默认配置")
    p.add_argument("--print-config", action="store_true",
                   help="不启动服务，打印一段可以填进WorkBuddy的mcp.json的配置")
    p.set_defaults(func=None)

    p = sub.add_parser("ui", help="在浏览器里打开检索界面（只读，只在本机能访问）")
    p.add_argument("--config", help="配置文件路径；不填时和其他命令一样找默认配置")
    p.add_argument("--port", type=_positive_int, default=8765, help="端口，默认8765")
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.set_defaults(func=None)

    args = parser.parse_args(argv)
    if args.command == "mcp":
        return cmd_mcp(args)
    if sys.platform == "win32":
        # Windows非UTF-8控制台下避免标题/评论里的emoji或生僻字触发编码异常
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                try:
                    reconfigure(encoding="utf-8", errors="replace")
                except (OSError, ValueError):
                    pass
    if args.command == "ui":
        from pathlib import Path

        from . import ui_server

        path = Path(args.config).expanduser() if args.config else config_mod.config_path()
        return ui_server.serve(path, args.port, open_browser=not args.no_open)
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    return args.func(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
