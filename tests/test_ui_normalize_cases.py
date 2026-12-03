"""web/test/normalize-cases.json 是页面高亮和后端检索的对拍用例。

这里确认文件里的期望次数就是后端 normalize_text 的结果；页面那边由
web/test/normalize.test.ts 用同一份文件检查（CI的ui任务里跑）。
"""

import json
from pathlib import Path

from social_listening_pipeline.preprocess import normalize_text

CASES = Path(__file__).parent.parent / "web" / "test" / "normalize-cases.json"


def backend_count(text: str, query: str) -> int:
    t, q = normalize_text(text), normalize_text(query).strip()
    n, i = 0, t.find(q)
    while q and i != -1:
        n += 1
        i = t.find(q, i + len(q))
    return n


def test_cases_match_backend():
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    assert len(cases) >= 10
    for case in cases:
        assert backend_count(case["text"], case["query"]) == case["count"], case["name"]
