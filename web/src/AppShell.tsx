import { Search } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { callTool, onLaterWorkbench, start, type Mode, type WorkbenchStart } from "./api";
import { ResultList } from "./components/ResultList";
import { Chip } from "./components/ui";
import { VideoDetail } from "./components/VideoDetail";
import { PLATFORM_NAMES, type Overview, type Platform, type SearchResponse, type SearchResultItem } from "./types";

const EXAMPLES = ["贵州省考", "进面", "申论"];
const PLATFORMS = Object.keys(PLATFORM_NAMES) as Platform[];

function useNarrow(limit = 760) {
  const [narrow, setNarrow] = useState(() => window.innerWidth < limit);
  useEffect(() => {
    const onResize = () => setNarrow(window.innerWidth < limit);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, [limit]);
  return narrow;
}

export function AppShell() {
  const [mode, setMode] = useState<Mode | null>(null);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [platform, setPlatform] = useState<Platform | null>(null);
  const [evidenceOnly, setEvidenceOnly] = useState(false);
  const [transcriptOnly, setTranscriptOnly] = useState(false);
  const [data, setData] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<SearchResultItem | null>(null);
  const [toast, setToast] = useState<{ text: string; tone: "ok" | "error" } | null>(null);
  const [manualCopy, setManualCopy] = useState<string | null>(null);
  const composing = useRef(false);
  const searchId = useRef(0);
  const toastTimer = useRef<number | undefined>(undefined);
  const inputRef = useRef<HTMLInputElement>(null);
  const narrow = useNarrow();

  const notify = useCallback((text: string, tone: "ok" | "error" = "ok") => {
    setToast({ text, tone });
    window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 2600);
  }, []);

  const runSearch = useCallback(async (q: string, p: Platform | null): Promise<number> => {
    // 只认最后一次搜索的结果：前一次慢了、后返回，也不会盖掉后一次
    const id = ++searchId.current;
    setLoadingMore(false); // 上一次搜索还在加载的下一页作废，按钮跟着新结果走
    const trimmed = q.trim();
    setQuery(trimmed);
    setSelected(null);
    setError("");
    if (!trimmed) {
      setData(null);
      setLoading(false);
      return id;
    }
    setLoading(true);
    try {
      const args: Record<string, unknown> = { query: trimmed, limit: 50 };
      if (p) args.platform = p;
      const result = await callTool<SearchResponse>("search_videos", args);
      if (id === searchId.current) setData(result);
    } catch (e) {
      if (id === searchId.current) {
        setError((e as Error).message);
        setData(null);
      }
    } finally {
      if (id === searchId.current) setLoading(false);
    }
    return id;
  }, []);

  const loadMore = useCallback(async () => {
    if (!data || data.next_offset == null || loadingMore) return;
    // 换了搜索就丢掉这一页，免得把旧词的结果接到新列表后面
    const id = searchId.current;
    setLoadingMore(true);
    try {
      const args: Record<string, unknown> = { query: data.query, limit: 50, offset: data.next_offset };
      if (platform) args.platform = platform;
      const page = await callTool<SearchResponse>("search_videos", args);
      if (id !== searchId.current) return;
      setData((prev) =>
        prev && prev.query === page.query
          ? { ...page, offset: 0, returned: prev.results.length + page.results.length, results: [...prev.results, ...page.results] }
          : prev,
      );
    } catch (e) {
      if (id === searchId.current) notify(`加载更多失败：${(e as Error).message}`, "error");
    } finally {
      if (id === searchId.current) setLoadingMore(false);
    }
  }, [data, loadingMore, platform, notify]);

  const applyWorkbench = useCallback(
    async (init: WorkbenchStart) => {
      setInput(init.query);
      const p = (init.platform as Platform | null | undefined) ?? null;
      setPlatform(p);
      let id: number;
      if (init.search) {
        // 助手打开面板时已经搜过，直接显示，不再请求一次
        id = ++searchId.current;
        setLoadingMore(false);
        setQuery(init.query);
        setSelected(null);
        setError("");
        setLoading(false);
        setData(init.search);
      } else if (init.query.trim()) {
        // 用这次搜索自己的编号：等待期间来了新的请求，编号对不上就不再改视图
        id = await runSearch(init.query, p);
      } else {
        // 只让打开某条视频、没给搜索词：清掉上一次的结果，免得左边还是旧列表
        id = ++searchId.current;
        setLoadingMore(false);
        setQuery("");
        setError("");
        setLoading(false);
        setData(null);
      }
      // 等搜索的这段时间里用户又搜了别的，或者助手又打开了别的：不再改当前视图
      if (id !== searchId.current) return;
      if (init.focus) {
        // 助手让面板直接打开某条视频（比如核对选题卡里引用的原话）
        const f = init.focus;
        const hit = init.search?.results.find((r) => r.platform === f.platform && r.video_id === f.video_id);
        setQuery(init.query.trim());
        setSelected(
          hit ?? ({ platform: f.platform as Platform, video_id: f.video_id, title: f.title ?? "" } as SearchResultItem),
        );
      }
    },
    [runSearch],
  );

  useEffect(() => {
    const setHeight = (h: number) => (document.getElementById("root")!.style.height = `${h}px`);
    onLaterWorkbench(applyWorkbench);
    start((theme) => document.documentElement.setAttribute("data-theme", theme), setHeight).then((s) => {
      if (s.theme) document.documentElement.setAttribute("data-theme", s.theme);
      if (s.height) setHeight(s.height);
      setMode(s.mode);
      callTool<Overview>("library_overview", {}).then(setOverview, (e: Error) => setError(e.message));
      if (s.initial?.query || s.initial?.focus) applyWorkbench(s.initial);
    });
  }, [applyWorkbench]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setManualCopy(null);
      const el = document.activeElement;
      const typing = el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement;
      if (e.key === "/" && !typing && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        inputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const shown = (data?.results ?? []).filter(
    (r) => (!evidenceOnly || r.evidence === "正文证据") && (!transcriptOnly || r.has_transcript),
  );
  const selectedKey = selected ? `${selected.platform}/${selected.video_id}` : null;
  const showDetail = !!selected;
  const listHidden = narrow && showDetail;

  const choosePlatform = (p: Platform | null) => {
    setPlatform(p);
    runSearch(input, p);
  };

  return (
    <div className="flex h-full flex-col">
      <header className="border-b border-line px-4 pt-3 pb-2.5">
        <form
          className="flex items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (!composing.current) runSearch(input, platform);
          }}
        >
          <label className="flex flex-1 items-center gap-2 rounded-lg border border-line bg-bg px-3 focus-within:border-accent">
            <Search size={16} className="text-muted" />
            <input
              ref={inputRef}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onCompositionStart={() => (composing.current = true)}
              // Safari里compositionend先于回车的keydown：晚一拍再复位
              onCompositionEnd={() => setTimeout(() => (composing.current = false), 0)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.nativeEvent.isComposing || e.keyCode === 229)) {
                  composing.current = true;
                }
              }}
              placeholder="搜一个具体的词，比如「进面」「申论」"
              aria-label="搜索词"
              className="h-10 min-w-0 flex-1 bg-transparent text-[15px] outline-none"
            />
          </label>
          <button type="submit" className="h-10 rounded-lg bg-accent px-4 text-on-accent hover:opacity-90">
            搜索
          </button>
        </form>
        <div className="mt-2 flex flex-wrap items-center gap-1.5">
          <Chip active={platform === null} onClick={() => choosePlatform(null)}>
            全部平台
          </Chip>
          {PLATFORMS.map((p) => {
            const n = data?.by_platform[PLATFORM_NAMES[p]];
            const has = overview?.platforms.some((x) => x.platform === p && x.videos > 0);
            if (!has) return null;
            return (
              <Chip key={p} active={platform === p} onClick={() => choosePlatform(platform === p ? null : p)}>
                {PLATFORM_NAMES[p]}
                {n != null && platform === null ? ` ${n}` : ""}
              </Chip>
            );
          })}
          <span className="mx-1 h-4 w-px bg-line" />
          <Chip active={evidenceOnly} onClick={() => setEvidenceOnly((v) => !v)}>
            只看正文证据
          </Chip>
          <Chip active={transcriptOnly} onClick={() => setTranscriptOnly((v) => !v)}>
            只看有逐字稿
          </Chip>
        </div>
      </header>

      <main className="flex min-h-0 flex-1">
        {!listHidden && (
          <section
            className={`min-h-0 overflow-y-auto ${showDetail && !narrow ? "w-[42%] max-w-[520px] border-r border-line" : "flex-1"}`}
            aria-label="检索结果"
          >
            {loading && <p className="p-6 text-muted">正在检索…</p>}
            {error && <p className="p-6 text-danger">{error}</p>}
            {!loading && !error && !data && <Welcome overview={overview} onPick={(q) => { setInput(q); runSearch(q, platform); }} />}
            {!loading && data && (
              <>
                <p className="border-b border-line px-4 py-2 text-[12px] text-muted">
                  「{data.query}」命中{data.matched_videos}条视频：{data.evidence_videos}条讲到了这个词，
                  {data.lead_only_videos}条只在标签或评论里
                  {data.returned < data.matched_videos && `（显示前${data.returned}条）`}。{data.note}
                </p>
                {shown.length ? (
                  <ResultList results={shown} query={data.query} selectedKey={selectedKey} onSelect={setSelected} />
                ) : (
                  <p className="p-6 text-muted">没有符合筛选的结果。</p>
                )}
                {data.next_offset != null && (
                  <div className="p-4 text-center">
                    <button
                      type="button"
                      onClick={loadMore}
                      disabled={loadingMore}
                      className="rounded border border-line px-3 py-1.5 text-[13px] hover:bg-panel disabled:opacity-50"
                    >
                      {loadingMore ? "正在加载…" : `再显示${Math.min(50, data.matched_videos - data.results.length)}条（还有${data.matched_videos - data.results.length}条）`}
                    </button>
                  </div>
                )}
              </>
            )}
          </section>
        )}
        {showDetail && selected && (
          <section className="min-h-0 min-w-0 flex-1" aria-label="视频详情">
            <VideoDetail
              key={selectedKey}
              platform={selected.platform}
              videoId={selected.video_id}
              query={query}
              notify={notify}
              onManualCopy={setManualCopy}
              onBack={narrow ? () => setSelected(null) : undefined}
            />
          </section>
        )}
      </main>

      <footer className="border-t border-line px-4 py-1.5 text-[12px] text-muted">
        {overview ? `${overview.library ? `${overview.library} · ` : ""}共${overview.total_videos}条视频` : ""}
        {mode === "panel" ? " · 在WorkBuddy里" : ""} · 按字面匹配，不懂同义词 · 视频里的考试资讯未经核实
      </footer>

      {manualCopy !== null && (
        <div className="fixed inset-0 z-20 flex items-center justify-center bg-black/40 p-4" role="dialog" aria-modal="true" aria-label="手动复制">
          <div className="w-full max-w-lg rounded-xl bg-bg p-4 shadow-xl">
            <p className="mb-2 text-[13px] text-muted">这里不允许直接写剪贴板。文字已经选中，按 ⌘C 复制：</p>
            <textarea
              readOnly
              autoFocus
              value={manualCopy}
              onFocus={(e) => e.currentTarget.select()}
              className="h-36 w-full resize-none rounded-md border border-line bg-panel p-2 text-[13px]"
            />
            <div className="mt-2 text-right">
              <button type="button" onClick={() => setManualCopy(null)} className="rounded-md border border-line px-3 py-1 text-[13px]">
                关闭
              </button>
            </div>
          </div>
        </div>
      )}
      {toast && (
        <div
          role="status"
          className={`fixed bottom-10 left-1/2 -translate-x-1/2 rounded-lg px-4 py-2 text-[13px] shadow-lg ${
            toast.tone === "ok" ? "bg-ok text-on-ok" : "bg-danger text-on-ok"
          }`}
        >
          {toast.text}
        </div>
      )}
    </div>
  );
}

function Welcome({ overview, onPick }: { overview: Overview | null; onPick: (q: string) => void }) {
  return (
    <div className="mx-auto max-w-xl px-6 py-10">
      <h1 className="text-[18px] font-semibold">在本地视频资料库里找原话</h1>
      {overview && (
        <ul className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-[13px] text-muted">
          {overview.platforms.map((p) => (
            <li key={p.platform}>
              {p.platform_name} {p.videos}条（{p.with_transcript}条有逐字稿）
            </li>
          ))}
        </ul>
      )}
      <p className="mt-5 text-[13px] text-muted">试试：</p>
      <div className="mt-1.5 flex flex-wrap gap-2">
        {EXAMPLES.map((q) => (
          <Chip key={q} active={false} onClick={() => onPick(q)}>
            {q}
          </Chip>
        ))}
      </div>
      <ul className="mt-6 list-disc space-y-1 pl-5 text-[13px] text-muted">
        <li>只认字面，不懂同义词。搜「贵州省考」比「贵州考公」更容易找到正文里的讲解。</li>
        <li>「只在标签或评论里」的结果是线索，不能说明视频在讲这个。</li>
        <li>点开一条视频，「原话」里每段都能复制，出处一起带上。按 / 键回到搜索框。</li>
      </ul>
    </div>
  );
}
