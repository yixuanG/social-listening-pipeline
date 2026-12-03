/*
 * 检索在后端按 preprocess.normalize_text 归\u4e00化后匹配：统\u4e00全半角（NFKC）、大小写，
 * 空白压成\u4e00个空格，汉字之间的单个换行直接去掉（字幕常在词中间断行），多个换行是段落。
 * 页面显示的是原文，所以先按同\u4e00规则生成归\u4e00化文本，并记下每个UTF-16码元对应原文的位置，
 * 再把命中位置映射回原文。
 *
 * 已知和后端不完全\u4e00致的地方（实际中文素材里极少见）：NFKC按单个字符做，组合附加符号不会合成；
 * 大小写用toLowerCase，不是Python的casefold（ß等少数字母不同）。
 */
const HAN = /[\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u{20000}-\u{3134f}]/u;
const LINE_BREAK = /\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028]/g;
// 和Python的\s\u4e00致：比JS的\s多了\x1c-\x1f和\x85
const SPACE = /[\s\x1c-\x1f\x85]/;

export interface Normalized {
  text: string;
  starts: number[]; // 归\u4e00化文本第i个UTF-16码元对应原文的起点
  ends: number[]; // 和终点（不含）
}

export function mapNormalize(raw: string): Normalized {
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
  const push = (piece: string, start: number, end: number) => {
    for (let k = 0; k < piece.length; k++) {
      text += piece[k];
      starts.push(start);
      ends.push(end);
    }
  };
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
      push(rep, offsets[i], offsets[j]);
      i = j;
      continue;
    }
    push(chars[i].normalize("NFKC").toLowerCase(), offsets[i], offsets[i + 1]);
    i++;
  }
  return { text, starts, ends };
}

export function normalizeQuery(query: string): string {
  return mapNormalize(query).text.trim();
}

/** 所有命中在原文里的 [起点, 终点)，按位置排好、互不重叠。 */
export function findRanges(raw: string, query: string): [number, number][] {
  const q = normalizeQuery(query);
  if (!q) return [];
  const n = mapNormalize(raw);
  const out: [number, number][] = [];
  for (let i = n.text.indexOf(q); i !== -1; i = n.text.indexOf(q, i + q.length)) {
    const start = n.starts[i];
    const end = n.ends[i + q.length - 1];
    const last = out[out.length - 1];
    // \u4e00个原文字符展开成多个字时（…→...），几处命中会落在同\u4e00个原文字符上：合并
    if (last && start < last[1]) last[1] = Math.max(last[1], end);
    else out.push([start, end]);
  }
  return out;
}

/** 后端计数口径：归\u4e00化文本里不重叠的出现次数。 */
export function countMatches(raw: string, query: string): number {
  const q = normalizeQuery(query);
  if (!q) return 0;
  const t = mapNormalize(raw).text;
  let n = 0;
  for (let i = t.indexOf(q); i !== -1; i = t.indexOf(q, i + q.length)) n++;
  return n;
}
