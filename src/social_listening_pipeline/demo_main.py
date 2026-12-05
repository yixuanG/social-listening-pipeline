# ruff: noqa: E501
"""只读演示版入口：仅提供 MCP 服务、命令行查库兜底、本地检索界面、自检和 WorkBuddy 插件一键接入。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import mcp_server, ui_server

PLUGIN_NAME = "social-topic-assistant"
PLUGIN_VERSION = "1.1.0"
MARKETPLACE_NAME = "workbuddy-plugins-local"
PLUGIN_KEY = f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"

PLUGIN_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#1e293b"/>'
    '<path d="M32 13a14 14 0 0 0-8 25.5V44a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5.5'
    'A14 14 0 0 0 32 13z" fill="#facc15"/>'
    '<rect x="26" y="49" width="12" height="4" rx="2" fill="#facc15"/>'
    '<path d="M28 30l3 3 6-7" fill="none" stroke="#1e293b" stroke-width="3"'
    ' stroke-linecap="round" stroke-linejoin="round"/></svg>\n'
)

PLUGIN_MANIFEST: dict[str, Any] = {
    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
    "name": PLUGIN_NAME,
    "version": PLUGIN_VERSION,
    "description": "用本地短视频资料库做同行盘点、选题卡、标题和开头，每条都带出处",
    "author": {"name": "SolverLab"},
    "skills": "./skills",
    "extensions": {
        "ai.workbuddy": {
            "schemaVersion": "1.0.0",
            "display": {
                "displayName": {"zh": "社媒选题助手", "en": "Social Topic Assistant"},
                "description": {
                    "zh": (
                        "用本地短视频资料库里同行的视频、逐字稿和评论，"
                        "做同行盘点、选题卡、标题和开头，每条都带出处"
                    ),
                    "en": (
                        "Peer review, topic cards, titles and hooks from a local "
                        "short-video library, every claim sourced"
                    ),
                },
            },
        }
    },
}

PLUGIN_README = (
    "# 社媒选题助手（演示版）\n\n"
    "本地插件，内置 59 条同行视频资料库只读查询能力与 `social-topic-assistant` 技能。\n"
)


def _ensure_utf8_stdout() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8", errors="replace")


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return {}
    loaded = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} 根节点不是 JSON 对象")
    return loaded


def _write_json_atomic(path: Path, data: Any, backup: bool = False) -> Path | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    if backup and path.is_file():
        backup_path = path.with_name(path.name + ".bak")
        shutil.copy2(path, backup_path)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return backup_path


def _build_skill_with_fallback(base_skill: str, python_exe: Path, run_py: Path, db_path: Path) -> str:
    py_s = str(python_exe)
    run_s = str(run_py)
    db_s = str(db_path)
    if os.name == "nt":
        prefix = f'& "{py_s}" -I -u "{run_s}" tool'
        ui_cmd = f'& "{py_s}" -I -u "{run_s}" ui --db "{db_s}"'
    else:
        prefix = f'"{py_s}" -I -u "{run_s}" tool'
        ui_cmd = f'"{py_s}" -I -u "{run_s}" ui --db "{db_s}"'

    fallback_block = f"""
## 本机资料库调用方式（重要：永远先查库，不要迷茫）

本插件已经自带完整的本地只读资料库（不是互联网实时搜索，但里面有现成的同行视频、逐字稿和评论）。

1. **优先调用 `social-listening` MCP 工具**：`library_overview`、`topic_brief`、`search_videos`、`find_in_video`、`get_video`、`list_videos`、`open_workbench`。
2. **如果当前对话里没有看到上述 MCP 工具（无需向用户解释或要求配置）**，直接用终端/命令工具调用下面这套本机只读命令，返回格式与 MCP 工具完全一致（UTF-8 JSON）：
   - 看库概况：`{prefix} library_overview --db "{db_s}"`
   - 话题全貌（做同行盘点/选题卡）：`{prefix} topic_brief --db "{db_s}" --query 申论`（可选加 `--platform douyin`、`--max-minutes 5`、`--top-videos 10`、`--questions 15`）
   - 字面检索：`{prefix} search_videos --db "{db_s}" --query 进面 --limit 10`（可选加 `--platform douyin`、`--offset 0`）
   - 视频内找原话：`{prefix} find_in_video --db "{db_s}" --platform douyin --video-id <编号> --query 进面`
   - 读整条视频逐字稿和评论：`{prefix} get_video --db "{db_s}" --platform douyin --video-id <编号>`
   - 浏览视频列表：`{prefix} list_videos --db "{db_s}" --limit 20`（可选加 `--platform douyin`、`--creator 博主名`）
   - 打开浏览器检索界面（当 `open_workbench` MCP 工具不可用且用户想自己翻看原话时）：后台启动 `{ui_cmd}` 并把本机地址告诉用户。
3. **不要因为没有 MCP 工具就停下来或反复强调「这不是互联网资料」**：直接用上面的本地只读命令查完库，按下面规定的格式正常产出同行盘点、选题卡、标题开头和脚本大纲。
"""
    # 插在第一个二级标题之前，让模型最先看到
    marker = "\n## "
    idx = base_skill.find(marker)
    if idx != -1:
        return base_skill[:idx] + "\n" + fallback_block + base_skill[idx:]
    return base_skill.rstrip() + "\n" + fallback_block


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


def run_tool_cli(db_path: Path, name: str, tool_args: dict[str, Any]) -> dict[str, Any]:
    server = mcp_server.Server(db_path=db_path)
    res = server.call_tool(name, tool_args)
    if res.get("isError"):
        raise RuntimeError(res["content"][0]["text"])
    return res["structuredContent"]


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


def _write_plugin_tree(
    dst_dir: Path,
    skill_text: str,
    mcp_entry: dict[str, Any],
) -> None:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    (dst_dir / ".codebuddy-plugin").mkdir(parents=True, exist_ok=True)
    (dst_dir / ".codebuddy-plugin" / "plugin.json").write_text(
        json.dumps(PLUGIN_MANIFEST, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dst_dir / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"social-listening": mcp_entry}},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dst_dir / "ai.workbuddy" / "assets").mkdir(parents=True, exist_ok=True)
    (dst_dir / "ai.workbuddy" / "assets" / "icon.svg").write_text(
        PLUGIN_ICON_SVG, encoding="utf-8"
    )
    (dst_dir / "README.md").write_text(PLUGIN_README, encoding="utf-8")
    skill_dir = dst_dir / "skills" / PLUGIN_NAME
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(skill_text, encoding="utf-8")


def _register_local_plugin(
    wb_dir: Path,
    skill_text: str,
    mcp_entry: dict[str, Any],
) -> dict[str, str]:
    now = _now_iso()
    plugins_dir = wb_dir / "plugins"
    market_dir = plugins_dir / "marketplaces" / MARKETPLACE_NAME
    market_plugin_dir = market_dir / PLUGIN_NAME
    cache_plugin_dir = plugins_dir / "cache" / MARKETPLACE_NAME / PLUGIN_NAME / PLUGIN_VERSION

    # 1. 写入本地插件市场源码目录与缓存目录（WorkBuddy 从这两处加载插件清单、图标与技能）
    _write_plugin_tree(market_plugin_dir, skill_text, mcp_entry)
    _write_plugin_tree(cache_plugin_dir, skill_text, mcp_entry)

    # 2. 更新 workbuddy-plugins-local/.codebuddy-plugin/marketplace.json
    market_json_path = market_dir / ".codebuddy-plugin" / "marketplace.json"
    market_data = _read_json_dict(market_json_path)
    market_data.setdefault("name", MARKETPLACE_NAME)
    market_data.setdefault("description", f"{MARKETPLACE_NAME} marketplace (auto-generated)")
    plugins_list = market_data.get("plugins")
    if not isinstance(plugins_list, list):
        plugins_list = []
    plugins_list = [
        p for p in plugins_list
        if not (isinstance(p, dict) and p.get("name") == PLUGIN_NAME)
    ]
    plugins_list.append({
        "name": PLUGIN_NAME,
        "source": f"./{PLUGIN_NAME}",
        "description": PLUGIN_MANIFEST["description"],
        "version": PLUGIN_VERSION,
    })
    market_data["plugins"] = plugins_list
    _write_json_atomic(market_json_path, market_data)

    # 3. 更新 known_marketplaces.json
    known_path = plugins_dir / "known_marketplaces.json"
    known_data = _read_json_dict(known_path)
    known_data[MARKETPLACE_NAME] = {
        "type": "directory",
        "source": {"source": "directory", "path": str(market_dir)},
        "installLocation": str(market_dir),
        "description": f"{MARKETPLACE_NAME} marketplace (auto-generated)",
        "lastUpdated": now,
        "autoUpdate": False,
        "autoUpdateSource": "user",
    }
    _write_json_atomic(known_path, known_data)

    # 4. 更新 installed_plugins.json
    installed_path = plugins_dir / "installed_plugins.json"
    installed_data = _read_json_dict(installed_path)
    installed_data.setdefault("version", 2)
    installed_plugins = installed_data.get("plugins")
    if not isinstance(installed_plugins, dict):
        installed_plugins = {}
        installed_data["plugins"] = installed_plugins
    installed_plugins[PLUGIN_KEY] = [{
        "scope": "user",
        "installPath": str(cache_plugin_dir),
        "version": PLUGIN_VERSION,
        "installedAt": now,
        "lastUpdated": now,
    }]
    _write_json_atomic(installed_path, installed_data)

    # 5. 更新 .local-plugins-seen.json
    seen_path = plugins_dir / ".local-plugins-seen.json"
    seen_list: list[str] = []
    if seen_path.is_file():
        raw_seen = seen_path.read_text(encoding="utf-8-sig").strip()
        if raw_seen:
            parsed = json.loads(raw_seen)
            if isinstance(parsed, list):
                seen_list = [str(x) for x in parsed]
    if PLUGIN_NAME not in seen_list:
        seen_list.append(PLUGIN_NAME)
    _write_json_atomic(seen_path, seen_list)

    # 6. 合并更新 settings.json（启用插件 + 注册本地市场，备份原文件）
    settings_path = wb_dir / "settings.json"
    settings_data = _read_json_dict(settings_path)
    enabled = settings_data.get("enabledPlugins")
    if not isinstance(enabled, dict):
        enabled = {}
        settings_data["enabledPlugins"] = enabled
    enabled[PLUGIN_KEY] = True

    extra_markets = settings_data.get("extraKnownMarketplaces")
    if not isinstance(extra_markets, dict):
        extra_markets = {}
        settings_data["extraKnownMarketplaces"] = extra_markets
    extra_markets[MARKETPLACE_NAME] = {
        "source": {"source": "directory", "path": str(market_dir)},
        "autoUpdate": False,
    }
    _write_json_atomic(settings_path, settings_data, backup=True)

    # 7. 清理旧版单独装在 ~/.workbuddy/skills/social-topic-assistant 的副本，避免在「技能」和「插件」两处重复
    old_standalone_skill = wb_dir / "skills" / PLUGIN_NAME
    if old_standalone_skill.exists():
        shutil.rmtree(old_standalone_skill)

    return {
        "plugin_key": PLUGIN_KEY,
        "plugin_cache_dir": str(cache_plugin_dir),
        "plugin_market_dir": str(market_plugin_dir),
        "settings_json": str(settings_path),
    }


def install_workbuddy(root: Path, workbuddy_dir: Path | None = None) -> dict[str, Any]:
    root = root.expanduser().resolve()
    wb_dir = (workbuddy_dir or (Path.home() / ".workbuddy")).expanduser().resolve()
    db_path = (root / "data" / "pipeline.db").resolve()
    run_py = (root / "app" / "run.py").resolve()
    skill_src = (root / "skill" / PLUGIN_NAME / "SKILL.md").resolve()

    for label, path in [("数据库", db_path), ("启动入口", run_py), ("技能说明", skill_src)]:
        if not path.is_file():
            raise FileNotFoundError(f"缺少{label}文件：{path}")

    python_exe = _find_bundled_python(root)
    server_args = ["-I", "-u", str(run_py), "serve", "--db", str(db_path)]
    probe = _probe_stdio_mcp(str(python_exe), server_args)

    # 验证命令行兜底工具也工作正常
    cli_probe = subprocess.run(
        [str(python_exe), "-I", "-u", str(run_py), "tool", "library_overview", "--db", str(db_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=True,
    )
    cli_overview = json.loads(cli_probe.stdout)
    if cli_overview.get("total_videos") != probe["total_videos"]:
        raise RuntimeError("命令行查库兜底与 MCP 查库结果不一致")

    base_skill = skill_src.read_text(encoding="utf-8")
    skill_text = _build_skill_with_fallback(base_skill, python_exe, run_py, db_path)

    mcp_entry = {
        "command": str(python_exe),
        "args": server_args,
        "connection_origin": "environment",
    }

    # 1. 注册为 WorkBuddy 本地插件（「我的 → 插件 → 我创建的 → 社媒选题助手」和「＋ → 插件」）
    plugin_info = _register_local_plugin(wb_dir, skill_text, mcp_entry)

    # 2. 同步写入 ~/.workbuddy/mcp.json（用于 WorkBuddy 侧边检索面板与原生 MCP 工具）
    mcp_path = wb_dir / "mcp.json"
    config_data = _read_json_dict(mcp_path)
    servers = config_data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        config_data["mcpServers"] = servers
    servers["social-listening"] = mcp_entry
    backup_path = _write_json_atomic(mcp_path, config_data, backup=True)

    return {
        "ok": True,
        "install_root": str(root),
        "mcp_json": str(mcp_path),
        "mcp_backup": str(backup_path) if backup_path else None,
        "cli_fallback_ok": True,
        **plugin_info,
        **probe,
    }


def _collect_tool_args(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if args.args_json:
        raw = sys.stdin.read() if args.args_json == "-" else args.args_json
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            raise ValueError("--args 必须是 JSON 对象")
        out.update(loaded)
    for key in (
        "query",
        "platform",
        "video_id",
        "creator",
        "limit",
        "offset",
        "top_videos",
        "questions",
        "max_minutes",
        "context_chars",
        "max_hits",
        "transcript_offset",
        "transcript_chars",
        "comments_limit",
        "run_id",
    ):
        val = getattr(args, key, None)
        if val is not None:
            out[key] = val
    if args.has_transcript is not None:
        out["has_transcript"] = args.has_transcript == "true"
    return out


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

    p_tool = sub.add_parser("tool", help="直接通过命令行调用只读查库工具（返回 JSON）")
    p_tool.add_argument(
        "name",
        choices=[
            "library_overview",
            "topic_brief",
            "search_videos",
            "find_in_video",
            "get_video",
            "list_videos",
        ],
    )
    p_tool.add_argument("--db", required=True, help="pipeline.db 路径")
    p_tool.add_argument("--args", dest="args_json", help="JSON 对象参数，或 '-' 从标准输入读取")
    p_tool.add_argument("--query")
    p_tool.add_argument("--platform")
    p_tool.add_argument("--video-id", dest="video_id")
    p_tool.add_argument("--creator")
    p_tool.add_argument("--limit", type=int)
    p_tool.add_argument("--offset", type=int)
    p_tool.add_argument("--top-videos", dest="top_videos", type=int)
    p_tool.add_argument("--questions", type=int)
    p_tool.add_argument("--max-minutes", dest="max_minutes", type=int)
    p_tool.add_argument("--context-chars", dest="context_chars", type=int)
    p_tool.add_argument("--max-hits", dest="max_hits", type=int)
    p_tool.add_argument("--transcript-offset", dest="transcript_offset", type=int)
    p_tool.add_argument("--transcript-chars", dest="transcript_chars", type=int)
    p_tool.add_argument("--comments-limit", dest="comments_limit", type=int)
    p_tool.add_argument("--run-id", dest="run_id", type=int)
    p_tool.add_argument("--has-transcript", dest="has_transcript", choices=["true", "false"])

    p_install = sub.add_parser("install-workbuddy", help="把演示版注册为 WorkBuddy 本地插件并自检")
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
    if args.cmd == "tool":
        _ensure_utf8_stdout()
        out = run_tool_cli(Path(args.db), args.name, _collect_tool_args(args))
        print(json.dumps(out, ensure_ascii=False, indent=2))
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
