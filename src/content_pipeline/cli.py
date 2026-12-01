"""命令行入口：cpipe。"""

from __future__ import annotations

import argparse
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cpipe", description="四平台视频内容采集管线")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="建库和数据目录").set_defaults(func=cmd_init)
    sub.add_parser("status", help="看库里有多少数据、各步骤还剩多少").set_defaults(func=cmd_status)

    p = sub.add_parser("export", help="导出表格和每条视频的Markdown")
    p.add_argument("--platform", choices=PLATFORMS)
    p.add_argument("--run", type=int, help="只导出某一次采集任务的视频")
    p.set_defaults(func=cmd_export)

    args = parser.parse_args(argv)
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    return args.func(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
