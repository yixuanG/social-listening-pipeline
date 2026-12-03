import type { ReactNode } from "react";

/*
 * 检索在后端按 preprocess.normalize_text 归一化后匹配：统一全半角（NFKC）、大小写，
 * 空白压成一个空格，汉字之间的单个换行直接去掉（字幕常在词中间断行）。
 * 页面显示的是原文，所以先按同一规则生成归一化文本，并记下每个字对应原文的位置，
 * 再把命中位置映射回原文。
 */
const HAN = /[\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u{20000}-\u{2fa1f}]/u;
const LINE_BREAK = /\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028]/g;
const SPACE = /\s/;

interface Normalized {
  text: string;
  starts: number[]; // 归一化文本第i个字对应原文的起点
  ends: number[]; // 和终点（不含）
}

export function normalizeQuery(query: string): string {
  return mapNormalize(query).text.trim();
}

function mapNormalize(raw: string): Normalized {
  let text = "";
  const starts: number[] = [];
  const ends: number[] = [];
  const chars = Array.from(raw);
  const offsets: number[] = [];
  let o = 0;
  for (const c of chars) {
    offsets.push(o);
    o += c.length;
  }
  offsets.push(o);
  let i = 0;
  while (i < chars.length) {
    if (SPACE.test(chars[i])) {
      let j = i;
      while (j < chars.length && SPACE.test(chars[j])) j++;
      const run = chars.slice(i, j).join("");
      const lines = run.match(LINE_BREAK)?.length ?? 0;
      const prev = i > 0 ? chars[i - 1] : "";
      const next = j < chars.length ? chars[j] : "";
      let rep = " ";
      if (lines > 1 || run.includes("\u2029")) rep = "\n\n";
      else if (lines === 1 && HAN.test(prev) && HAN.test(next)) rep = "";
      for (const r of rep) {
        text += r;
        starts.push(offsets[i]);
        ends.push(offsets[j]);
      }
      i = j;
      continue;
    }
    const mapped = chars[i].normalize("NFKC").toLowerCase();
    for (const r of mapped) {
      text += r;
      starts.push(offsets[i]);
      ends.push(offsets[i + 1]);
    }
    i++;
  }
  return { text, starts, ends };
}

/** 所有命中在原文里的 [起点, 终点)。 */
export function findRanges(raw: string, query: string): [number, number][] {
  const q = normalizeQuery(query);
  if (!q) return [];
  const n = mapNormalize(raw);
  const out: [number, number][] = [];
  for (let i = n.text.indexOf(q); i !== -1; i = n.text.indexOf(q, i + q.length)) {
    out.push([n.starts[i], n.ends[i + q.length - 1]]);
  }
  return out;
}

/** 把命中处包成<mark>；activeIndex那一处加data-active，并给每处编号方便跳转。 */
export function highlight(text: string, query: string, activeIndex = -1): ReactNode[] {
  const ranges = findRanges(text, query);
  if (!ranges.length) return [text];
  const out: ReactNode[] = [];
  let last = 0;
  ranges.forEach(([start, end], i) => {
    if (start > last) out.push(text.slice(last, start));
    out.push(
      <mark key={start} data-hit={i} data-active={i === activeIndex ? "true" : undefined}>
        {text.slice(start, end)}
      </mark>,
    );
    last = end;
  });
  if (last < text.length) out.push(text.slice(last));
  return out;
}

export function formatCount(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n >= 10000) return `${(n / 10000).toFixed(n >= 100000 ? 0 : 1)}万`;
  return String(n);
}

export function formatDuration(seconds: number | null): string {
  if (seconds == null) return "";
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return m ? `${m}分${s ? `${s}秒` : ""}` : `${s}秒`;
}

export interface CitationSource {
  platform_name: string;
  creator: string;
  title: string;
  published: string | null;
  url: string;
}

/** 「复制这段和出处」的格式：原话在前，出处一行在后。 */
export function citation(excerpt: string, where: string, v: CitationSource): string {
  const clean = excerpt.replace(/^…|…$/g, "").trim();
  const by = v.creator ? `${v.creator}，` : "";
  const date = v.published ? `${v.published}发布，` : "";
  return `「${clean}」\n——${v.platform_name}·${by}《${v.title}》（${where}），${date}${v.url}`;
}
