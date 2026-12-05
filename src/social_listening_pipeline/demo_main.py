"""只读演示版入口：仅提供 MCP 服务、本地检索界面、自检和 WorkBuddy 一键配置。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import mcp_server, ui_server


def _ensure_utf8_stdout() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8", errors="replace")


def run_check(db_path: Path) -> dict[str, Any]:
    server = mcp_server.Server(db_path=db_path)
    init_res = server.handle("initialize", {"protocolVersion": "2025-06-18"})
    tools_res = server.handle("tools/list", {})
    overview_res = server.call_tool("library_overview", {})
    if overview_res.get("isError"):
        raise RuntimeError(overview_res["content"][0]["text"])
    overview = overview_res["structuredContent"]
    wb_res = server.handle("resources/read", {"uri": mcp_server.UI_URI})
    html = wb_res["contents"][0]["text"]
    if len(html) < 1000:
        raise RuntimeError("检索面板界面文件异常偏小")
    return {
        "ok": True,
        "server": init_res["serverInfo"]["name"],
        "tools": len(tools_res["tools"]),
        "total_videos": overview["total_videos"],
        "platforms": overview["platforms"],
        "workbench_bytes": len(html.encode("utf-8")),
    }


def _probe_stdio_mcp(command: str, args: list[str]) -> dict[str, Any]:
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "library_overview", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/read",
         "params": {"uri": mcp_server.UI_URI}},
    ]
    payload = (
        "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
    ).encode("utf-8")
    proc = subprocess.run(
        [command, *args],
        input=payload,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"MCP 服务启动失败（退出码 {proc.returncode}）：{err}")
    lines = [line for line in proc.stdout.decode("utf-8", errors="replace").splitlines()
             if line.strip()]
    if len(lines) != len(requests):
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"MCP 服务返回条数不对（期望 {len(requests)}，实际 {len(lines)}）：{err}"
        )
    replies = {msg["id"]: msg for msg in (json.loads(line) for line in lines)}
    for req_id in (1, 2, 3, 4):
        if "error" in replies[req_id]:
            raise RuntimeError(f"MCP 请求 {req_id} 报错：{replies[req_id]['error']}")
    overview_res = replies[3]["result"]
    if overview_res.get("isError"):
        raise RuntimeError(f"library_overview 失败：{overview_res['content'][0]['text']}")
    html = replies[4]["result"]["contents"][0]["text"]
    return {
        "tools": len(replies[2]["result"]["tools"]),
        "total_videos": overview_res["structuredContent"]["total_videos"],
        "workbench_bytes": len(html.encode("utf-8")),
    }


def _find_bundled_python(root: Path) -> Path:
    candidates = [
        root / "python" / "python.exe",
        root / "python" / "bin" / "python3",
        root / "python" / "bin" / "python",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return Path(sys.executable).resolve()


def install_workbuddy(root: Path, workbuddy_dir: Path | None = None) -> dict[str, Any]:
    root = root.expanduser().resolve()
    wb_dir = (workbuddy_dir or (Path.home() / ".workbuddy")).expanduser().resolve()
    db_path = (root / "data" / "pipeline.db").resolve()
    run_py = (root / "app" / "run.py").resolve()
    skill_src = (root / "skill" / "social-topic-assistant" / "SKILL.md").resolve()

    for label, path in [("数据库", db_path), ("启动入口", run_py), ("技能说明", skill_src)]:
        if not path.is_file():
            raise FileNotFoundError(f"缺少{label}文件：{path}")

    python_exe = _find_bundled_python(root)
    server_args = ["-I", "-u", str(run_py), "serve", "--db", str(db_path)]
    probe = _probe_stdio_mcp(str(python_exe), server_args)

    skill_dst_dir = wb_dir / "skills" / "social-topic-assistant"
    skill_dst_dir.mkdir(parents=True, exist_ok=True)
    skill_dst = skill_dst_dir / "SKILL.md"
    shutil.copy2(skill_src, skill_dst)

    mcp_path = wb_dir / "mcp.json"
    wb_dir.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    config_data: dict[str, Any] = {}
    if mcp_path.is_file():
        backup_path = wb_dir / "mcp.json.bak"
        shutil.copy2(mcp_path, backup_path)
        raw_text = mcp_path.read_text(encoding="utf-8-sig").strip()
        if raw_text:
            loaded = json.loads(raw_text)
            if not isinstance(loaded, dict):
                raise ValueError(f"{mcp_path} 根节点不是 JSON 对象")
            config_data = loaded

    servers = config_data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        config_data["mcpServers"] = servers

    servers["social-listening"] = {
        "command": str(python_exe),
        "args": server_args,
        "connection_origin": "environment",
    }
    tmp_path = wb_dir / f"mcp.json.tmp.{os.getpid()}"
    tmp_path.write_text(json.dumps(config_data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    os.replace(tmp_path, mcp_path)

    return {
        "ok": True,
        "install_root": str(root),
        "mcp_json": str(mcp_path),
        "mcp_backup": str(backup_path) if backup_path else None,
        "skill_path": str(skill_dst),
        **probe,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="social-topic-demo")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="启动只读 MCP 服务（stdio）")
    p_serve.add_argument("--db", required=True, help="pipeline.db 路径")

    p_ui = sub.add_parser("ui", help="启动本机浏览器检索界面")
    p_ui.add_argument("--db", required=True, help="pipeline.db 路径")
    p_ui.add_argument("--port", type=int, default=8765)
    p_ui.add_argument("--no-browser", action="store_true")

    p_check = sub.add_parser("check", help="检查资料库和检索面板是否可用")
    p_check.add_argument("--db", required=True, help="pipeline.db 路径")

    p_install = sub.add_parser("install-workbuddy", help="把演示版接入 WorkBuddy 并自检")
    p_install.add_argument("--root", required=True, help="演示版解压目录")
    p_install.add_argument("--workbuddy-dir", help="WorkBuddy 配置目录（默认 ~/.workbuddy）")

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        return mcp_server.serve(db_path=Path(args.db))
    if args.cmd == "ui":
        _ensure_utf8_stdout()
        return ui_server.serve(None, port=args.port, open_browser=not args.no_browser,
                               db_path=Path(args.db))
    if args.cmd == "check":
        _ensure_utf8_stdout()
        print(json.dumps(run_check(Path(args.db)), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "install-workbuddy":
        _ensure_utf8_stdout()
        wb_dir = Path(args.workbuddy_dir) if args.workbuddy_dir else None
        out = install_workbuddy(Path(args.root), workbuddy_dir=wb_dir)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
