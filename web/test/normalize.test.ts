// 页面高亮和后端检索对拍：期望次数由 tests/test_ui_normalize_cases.py 按后端结果核对过
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { countMatches, findRanges } from "../src/normalize.ts";

const cases: { name: string; text: string; query: string; count: number }[] = JSON.parse(
  readFileSync(new URL("./normalize-cases.json", import.meta.url), "utf8"),
);

for (const c of cases) {
  test(c.name, () => {
    assert.equal(countMatches(c.text, c.query), c.count);
    const ranges = findRanges(c.text, c.query);
    let last = 0;
    for (const [start, end] of ranges) {
      assert.ok(start >= last && end > start && end <= c.text.length, `区间越界或重叠：${start}-${end}`);
      last = end;
    }
  });
}

test("emoji之后高亮位置不偏", () => {
  const text = "🔥贵州省考";
  const [[start, end]] = findRanges(text, "省考");
  assert.equal(text.slice(start, end), "省考");
});

test("跨换行命中映射回原文", () => {
  const text = "贵州\n省考";
  const [[start, end]] = findRanges(text, "贵州省考");
  assert.equal(text.slice(start, end), "贵州\n省考");
});
