import type { ReactNode } from "react";

import { findRanges } from "./normalize";

export { findRanges };

/** 把命中处包成<mark>；activeIndex那一处加data-active，并给每处编号方便跳转。 */
export function highlight(text: string, query: string, activeIndex = -1): ReactNode[] {
  const ranges = findRanges(text, query);
  if (!ranges.length) return [text];
  const out: ReactNode[] = [];
  let last = 0;
  ranges.forEach(([start, end], i) => {
    if (start > last) out.push(text.slice(last, start));
    out.push(
      <mark key={`${start}-${i}`} data-hit={i} data-active={i === activeIndex ? "true" : undefined}>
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
