"""scripts/try_skill.py：用假的OpenAI兼容接口走一遍，确认工具调用、多轮对话和记录都对。"""

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "try_skill.py"


def load_script():
    spec = importlib.util.spec_from_file_location("try_skill", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_llm():
    """第一次回一个工具调用，看到工具结果后回一段文字。记下每次收到的请求。"""
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body)
            last = body["messages"][-1]
            if last["role"] == "user":
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": f"call_{len(seen)}", "type": "function",
                    "function": {"name": "topic_brief",
                                 "arguments": json.dumps({"query": "贵州省考"})},
                }]}
            else:
                message = {"role": "assistant", "content": f"看到了：{last['content'][:20]}"}
            data = json.dumps({"choices": [{"message": message}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/v1", seen
    httpd.shutdown()
    httpd.server_close()


def test_runs_turns_calls_tools_and_writes_log(library, fake_llm, tmp_path):
    base_url, seen = fake_llm
    config = library.library.config_path
    config.write_text(config.read_text(encoding="utf-8")
                      + f'\n[llm]\nbase_url = "{base_url}"\nmodel = "fake"\n', encoding="utf-8")
    out = tmp_path / "记录.md"
    code = load_script().main(["--config", str(config), "--out", str(out),
                               "--say", "第一句", "--say", "第二句"])
    assert code == 0
    log = out.read_text(encoding="utf-8")
    assert "## 第1轮" in log and "## 第2轮" in log
    assert log.count("调用`topic_brief`") == 2
    assert "看到了：" in log
    # 系统提示是技能正文（去掉开头的名字和说明）加服务说明；工具清单就是MCP服务的工具
    system = seen[0]["messages"][0]["content"]
    assert system.startswith("# 抖音选题助手") and "topic_brief" in system
    assert {t["function"]["name"] for t in seen[0]["tools"]} >= {"topic_brief", "find_in_video"}
    # 第二轮带着第一轮的全部上下文
    assert [m["role"] for m in seen[-1]["messages"]][:5] == [
        "system", "user", "assistant", "tool", "assistant"]


def test_reports_missing_llm_config(library, tmp_path, monkeypatch):
    module = load_script()
    monkeypatch.setattr(module.config_mod, "config_path", lambda: tmp_path / "other.toml")
    code = module.main(["--config", str(library.library.config_path),
                        "--out", str(tmp_path / "x.md"), "--say", "你好"])
    assert code == 2
