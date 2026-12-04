"""不开WorkBuddy，在命令行里试一遍技能：用同一份技能说明和同一组工具，跟一个大模型走一段多轮对话。

模型走配置里[llm]那个OpenAI兼容接口（比如本机magpie里的WorkBuddy模型），
工具直接调本仓库的MCP服务，只读。每一轮说什么由 --say 给出，可以给多次，按顺序说。
结果写成一份Markdown记录：每一轮用户说了什么、模型调了哪些工具（参数和结果摘要）、最后答了什么。

    uv run python scripts/try_skill.py \\
        --say "帮我想几个申论的选题" --say "给第1张卡起几个标题，写个开头" \\
        --out /tmp/试用记录.md

用来检查技能说明写得够不够清楚。模型不同，效果会不同；最终以在WorkBuddy里实际用为准。
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from social_listening_pipeline import config as config_mod
from social_listening_pipeline import mcp_server

REPO = Path(__file__).resolve().parent.parent
DEFAULT_SKILL = REPO / "integrations" / "workbuddy" / "social-topic-assistant" / "SKILL.md"
MAX_TOOL_ROUNDS = 12  # 一轮对话里最多连着调多少次工具
RESULT_PREVIEW = 600  # 记录里每个工具结果留多少字


def skill_body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if text.startswith("---"):
        text = text.split("---", 2)[2]  # 去掉开头的名字和说明
    return text.strip()


def openai_tools() -> list[dict]:
    return [{"type": "function", "function": {
        "name": t["name"], "description": t["description"], "parameters": t["inputSchema"],
    }} for t in mcp_server.TOOLS]


def chat(llm: config_mod.LLM, model: str, messages: list[dict], tools: list[dict]) -> dict:
    headers = {"Content-Type": "application/json"}
    if llm.api_key:
        headers["Authorization"] = f"Bearer {llm.api_key}"
    body = json.dumps({"model": model, "messages": messages, "tools": tools}).encode()
    req = urllib.request.Request(llm.base_url.rstrip("/") + "/chat/completions", body, headers)
    with urllib.request.urlopen(req, timeout=max(llm.timeout_seconds, 180)) as resp:
        return json.load(resp)["choices"][0]["message"]


def _error(text: str) -> dict:
    return {"isError": True, "content": [{"type": "text", "text": text}]}


def run(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else config_mod.config_path()
    llm = config_mod.load(config_path).llm
    if not llm.base_url and config_path != config_mod.config_path():
        try:  # Demo库这类配置常不带模型设置：借默认配置的
            llm = config_mod.load(config_mod.config_path()).llm
        except config_mod.ConfigError:
            pass
    if not llm.base_url:
        print("配置里[llm]的base_url没填，没法调模型。", file=sys.stderr)
        return 2
    model = args.model or llm.model
    server = mcp_server.Server(config_path)
    system = (skill_body(Path(args.skill)) + "\n\n## 资料库服务的说明\n\n"
              + mcp_server.INSTRUCTIONS)
    messages: list[dict] = [{"role": "system", "content": system}]
    tools = openai_tools()
    log = [f"# 技能试用记录\n\n- 模型：`{model}`\n- 技能：`{Path(args.skill).name}`\n"
           f"- 资料库：{server.library.name()}\n- 时间：{time.strftime('%Y-%m-%d %H:%M')}\n"]

    for turn, said in enumerate(args.say, 1):
        print(f"[{turn}/{len(args.say)}] {said}", file=sys.stderr)
        messages.append({"role": "user", "content": said})
        log.append(f"\n## 第{turn}轮\n\n**用户：** {said}\n")
        for _ in range(MAX_TOOL_ROUNDS):
            try:
                reply = chat(llm, model, messages, tools)
            except (urllib.error.URLError, http.client.HTTPException, OSError,
                    KeyError, IndexError, TypeError, ValueError) as e:
                log.append(f"\n**出错：** 调模型失败：{e}\n")
                print(f"调模型失败：{e}", file=sys.stderr)
                Path(args.out).write_text("".join(log), encoding="utf-8")
                return 1
            calls = reply.get("tool_calls") or []
            messages.append({k: v for k, v in reply.items() if v is not None})
            if not calls:
                log.append(f"\n**助手：**\n\n{reply.get('content') or '（空）'}\n")
                break
            for call in calls:
                name = call["function"]["name"]
                raw_args = call["function"].get("arguments") or "{}"
                try:
                    call_args = json.loads(raw_args)
                except ValueError:
                    call_args = None
                if not isinstance(call_args, dict):
                    # 不替模型猜参数：告诉它错在哪，让它重来
                    result = _error(f"参数要是一个JSON对象，收到的是：{raw_args[:200]}")
                    call_args = raw_args
                else:
                    try:
                        result = server.call_tool(name, call_args)
                    except LookupError:
                        result = _error(f"没有工具{name}")
                text = result["content"][0]["text"]
                flag = "（出错）" if result.get("isError") else ""
                shown = call_args if isinstance(call_args, str) else json.dumps(
                    call_args, ensure_ascii=False)
                log.append(f"\n- 调用`{name}`{flag} `{shown}`"
                           f"\n  > {text[:RESULT_PREVIEW].replace(chr(10), ' ')}"
                           f"{'…' if len(text) > RESULT_PREVIEW else ''}\n")
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
        else:
            log.append("\n**停下：** 连续调用工具太多次，没有给出回答。后面几轮不再进行。\n")
            break
    Path(args.out).write_text("".join(log), encoding="utf-8")
    print(f"记录已写到 {args.out}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--say", action="append", required=True, help="用户这一轮说的话，可给多次")
    parser.add_argument("--out", required=True, help="记录写到哪个Markdown文件")
    parser.add_argument("--config", help="配置文件路径；不填用默认配置")
    parser.add_argument("--model", help="模型名；不填用配置里[llm]的model")
    parser.add_argument("--skill", default=str(DEFAULT_SKILL), help="技能说明SKILL.md的路径")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
