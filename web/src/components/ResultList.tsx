import type { SearchResultItem } from "../types";
import { highlight } from "../text";
import { SourceTag } from "./ui";

function ResultCard({
  item,
  query,
  selected,
  onSelect,
}: {
  item: SearchResultItem;
  query: string;
  selected: boolean;
  onSelect: () => void;
}) {
  return (
    <li>
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected ? "true" : undefined}
        className={`w-full border-b border-line px-4 py-3 text-left transition ${
          selected ? "bg-accent-soft shadow-[inset_2px_0_0_var(--accent)]" : "hover:bg-panel/60"
        }`}
      >
        <span className="flex items-baseline gap-2 text-[12px] text-muted">
          <span className="font-medium text-fg">{item.platform_name}</span>
          {item.creator && <span className="truncate">{item.creator}</span>}
          {item.published && <span className="shrink-0">{item.published}</span>}
          {!item.has_transcript && <span className="shrink-0">· 无逐字稿</span>}
        </span>
        <span className="mt-0.5 line-clamp-2 block font-medium leading-6">{item.title || "（无标题）"}</span>
        <span className="mt-1.5 block space-y-1">
          {item.hits.map((hit) => (
            <span key={hit.source} className="flex gap-2 text-[13px] leading-6 text-muted">
              <SourceTag source={hit.source} />
              <span className="line-clamp-2 min-w-0">{highlight(hit.snippet, query)}</span>
            </span>
          ))}
        </span>
      </button>
    </li>
  );
}

export function ResultList({
  results,
  query,
  selectedKey,
  onSelect,
}: {
  results: SearchResultItem[];
  query: string;
  selectedKey: string | null;
  onSelect: (item: SearchResultItem) => void;
}) {
  const evidence = results.filter((r) => r.evidence === "正文证据");
  const leads = results.filter((r) => r.evidence !== "正文证据");
  const group = (title: string, hint: string, items: SearchResultItem[]) =>
    items.length > 0 && (
      <section>
        <h2 className="sticky top-0 z-10 border-b border-line bg-bg/95 px-4 py-1.5 text-[12px] text-muted backdrop-blur">
          <span className="font-medium text-fg">{title}</span> · {items.length}条
          <span className="ml-1.5">{hint}</span>
        </h2>
        <ul>
          {items.map((item) => {
            const key = `${item.platform}/${item.video_id}`;
            return (
              <ResultCard
                key={key}
                item={item}
                query={query}
                selected={key === selectedKey}
                onSelect={() => onSelect(item)}
              />
            );
          })}
        </ul>
      </section>
    );
  return (
    <>
      {group("讲到了这个词", "标题、文案或逐字稿里出现", evidence)}
      {group("只在标签或评论里", "线索，不能说明视频在讲这个", leads)}
    </>
  );
}
