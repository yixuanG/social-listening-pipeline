import { ArrowDown, ArrowLeft, ArrowUp, Copy, ExternalLink, MessageSquareShare } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { callTool, canSendToChat, copyText, isWebUrl, openLink, sendToChat } from "../api";
import { citation, findRanges, formatCount, formatDuration, highlight } from "../text";
import type { VideoDetail as Detail } from "../types";
import { Button, SourceTag, TabButton, TabList } from "./ui";

interface FoundHit {
  source: string;
  excerpt: string;
  verbatim?: boolean; // false：统一过大小写、全半角和标点，不是一字不差的原话
  at_percent?: number;
  author?: string;
  likes?: number | null;
}
interface FindResponse {
  counts: Record<string, number>;
  hits: FoundHit[];
  has_transcript: boolean;
}

type Tab = "quotes" | "transcript" | "comments" | "info";
const MAX_TRANSCRIPT_PAGES = 20; // 每页3万字，够读完最长的逐字稿

async function loadVideo(platform: string, videoId: string, alive: () => boolean): Promise<Detail> {
  const first = await callTool<Detail>("get_video", {
    platform,
    video_id: videoId,
    transcript_chars: 30000,
    comments_limit: 50,
  });
  let t = first.transcript;
  let pages = 1;
  // 已经切到别的视频就不再往下拉
  while (t && t.next_offset != null && pages < MAX_TRANSCRIPT_PAGES && alive()) {
    const more = await callTool<Detail>("get_video", {
      platform,
      video_id: videoId,
      transcript_offset: t.next_offset,
      transcript_chars: 30000,
      comments_limit: 0,
    });
    t = { ...t, text: t.text + (more.transcript?.text ?? ""), next_offset: more.transcript?.next_offset ?? null };
    pages += 1;
  }
  return { ...first, transcript: t };
}

export function VideoDetail({
  platform,
  videoId,
  query,
  onBack,
  notify,
  onManualCopy,
}: {
  platform: string;
  videoId: string;
  query: string;
  onBack?: () => void;
  notify: (text: string, tone?: "ok" | "error") => void;
  onManualCopy: (text: string) => void;
}) {
  const [video, setVideo] = useState<Detail | null>(null);
  const [found, setFound] = useState<FindResponse | null>(null);
  const [error, setError] = useState("");
  const [tab, setTab] = useState<Tab>("quotes");
  const [active, setActive] = useState(0);
  const transcriptRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let live = true;
    setVideo(null);
    setFound(null);
    setError("");
    setActive(0);
    Promise.all([
      loadVideo(platform, videoId, () => live),
      query.trim()
        ? callTool<FindResponse>("find_in_video", {
            platform,
            video_id: videoId,
            query,
            context_chars: 80,
            max_hits: 30,
          })
        : Promise.resolve(null),
    ])
      .then(([v, f]) => {
        if (!live) return;
        setVideo(v);
        setFound(f);
        setTab(f && f.hits.length ? "quotes" : v.transcript ? "transcript" : "info");
      })
      .catch((e: Error) => live && setError(e.message));
    return () => {
      live = false;
    };
  }, [platform, videoId, query]);

  const transcript = video?.transcript?.text ?? "";
  const spots = useMemo(() => findRanges(transcript, query), [transcript, query]);

  useEffect(() => {
    if (tab !== "transcript") return;
    transcriptRef.current
      ?.querySelector(`mark[data-hit="${active}"]`)
      ?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [active, tab, spots.length]);

  if (error) return <p className="p-6 text-danger">{error}</p>;
  if (!video) return <p className="p-6 text-muted">正在读取…</p>;

  const source = {
    platform_name: video.platform_name,
    creator: video.creator.name,
    title: video.title,
    published: video.published,
    url: video.url,
  };

  async function copyQuote(excerpt: string, where: string) {
    const text = citation(excerpt, where, source);
    if (await copyText(text)) notify("已复制原话和出处");
    else onManualCopy(text);
  }
  async function shareQuote(excerpt: string, where: string) {
    try {
      await sendToChat(`这段原话：\n${citation(excerpt, where, source)}`);
      notify("已发到对话");
    } catch (e) {
      notify((e as Error).message, "error");
    }
  }
  async function open() {
    try {
      await openLink(video!.url);
    } catch (e) {
      notify((e as Error).message, "error");
    }
  }

  const tabs: { key: Tab; label: string; show: boolean }[] = [
    { key: "quotes", label: `原话${found ? ` ${found.hits.length}` : ""}`, show: !!query.trim() },
    { key: "transcript", label: "逐字稿", show: !!video.transcript },
    { key: "comments", label: `评论 ${video.comments?.length ?? 0}`, show: true },
    { key: "info", label: "文案和信息", show: true },
  ];

  return (
    <article className="flex h-full min-h-0 flex-col">
      <header className="border-b border-line px-5 pt-4 pb-3">
        {onBack && (
          <Button variant="ghost" className="-ml-3 mb-1" onClick={onBack}>
            <ArrowLeft size={15} /> 返回结果
          </Button>
        )}
        <div className="flex flex-wrap items-baseline gap-x-2 text-[12px] text-muted">
          <span className="font-medium text-fg">{video.platform_name}</span>
          {video.creator.name && <span>{video.creator.name}</span>}
          {video.published && <span>{video.published}发布</span>}
          {video.duration_seconds != null && <span>{formatDuration(video.duration_seconds)}</span>}
          <span>赞 {formatCount(video.likes)}</span>
          {video.views != null && <span>播放 {formatCount(video.views)}</span>}
        </div>
        <h1 className="mt-1 text-[18px] leading-7 font-semibold tracking-tight">{video.title || "（无标题）"}</h1>
        {isWebUrl(video.url) && (
          <div className="mt-2 flex flex-wrap gap-2">
            <Button variant="primary" onClick={open}>
              <ExternalLink size={15} /> 打开原视频
            </Button>
          </div>
        )}
        <div className="mt-3 overflow-x-auto">
          <TabList>
            {tabs
              .filter((t) => t.show)
              .map((t) => (
                <TabButton
                  key={t.key}
                  id={`tab-${t.key}`}
                  controls="detail-panel"
                  selected={tab === t.key}
                  onClick={() => setTab(t.key)}
                >
                  {t.label}
                </TabButton>
              ))}
          </TabList>
        </div>
      </header>

      <div
        id="detail-panel"
        role="tabpanel"
        aria-labelledby={`tab-${tab}`}
        className="min-h-0 flex-1 overflow-y-auto px-5 py-4"
      >
        {tab === "quotes" && found && (
          <QuoteList found={found} query={query} onCopy={copyQuote} onShare={canSendToChat() ? shareQuote : undefined} />
        )}

        {tab === "transcript" && video.transcript && (
          <>
            <div className="sticky -top-4 z-10 -mx-5 -mt-4 mb-3 flex items-center gap-2 border-b border-line bg-bg/95 px-5 py-1.5 text-[12px] text-muted backdrop-blur">
              <span>{video.transcript.source} · {video.transcript.total_chars}字</span>
              {spots.length > 0 && (
                <>
                  <span className="ml-auto">
                    「{query}」第{active + 1}/{spots.length}处
                  </span>
                  <Button variant="ghost" size="icon" aria-label="上一处" onClick={() => setActive((a) => (a - 1 + spots.length) % spots.length)}>
                    <ArrowUp size={15} />
                  </Button>
                  <Button variant="ghost" size="icon" aria-label="下一处" onClick={() => setActive((a) => (a + 1) % spots.length)}>
                    <ArrowDown size={15} />
                  </Button>
                </>
              )}
            </div>
            <div ref={transcriptRef} className="text-[15px] leading-8 whitespace-pre-wrap">
              {highlight(transcript, query, active)}
            </div>
          </>
        )}

        {tab === "comments" && (
          <ul className="space-y-3">
            {(video.comments ?? []).map((c, i) => (
              <li key={i} className="border-b border-line pb-3 last:border-0">
                <div className="text-[12px] text-muted">
                  {c.author || "匿名"} · 赞 {formatCount(c.likes)}
                  {c.is_reply && " · 回复"}
                  {c.published && ` · ${c.published}`}
                </div>
                <p className="mt-0.5">{highlight(c.text, query)}</p>
              </li>
            ))}
            {!video.comments?.length && <p className="text-muted">没有采到评论。</p>}
          </ul>
        )}

        {tab === "info" && (
          <div className="space-y-4">
            <section>
              <h3 className="text-[12px] text-muted">平台文案</h3>
              <p className="mt-1 whitespace-pre-wrap">{video.caption ? highlight(video.caption, query) : "（没有）"}</p>
            </section>
            {video.relevance.length > 0 && (
              <section>
                <h3 className="text-[12px] text-muted">主题相关性</h3>
                <ul className="mt-1 space-y-1">
                  {video.relevance.map((r) => (
                    <li key={r.topic}>
                      「{r.topic}」：{r.verdict}
                      <span className="text-muted"> — {r.reason}（{r.judged_by}）</span>
                    </li>
                  ))}
                </ul>
              </section>
            )}
            {!video.transcript && <p className="text-muted">这条视频还没有逐字稿，只能搜到标题、文案和评论。</p>}
            <p className="text-[12px] text-muted">{video.note}</p>
          </div>
        )}
      </div>
    </article>
  );
}

function QuoteList({
  found,
  query,
  onCopy,
  onShare,
}: {
  found: FindResponse;
  query: string;
  onCopy: (excerpt: string, where: string) => void;
  onShare?: (excerpt: string, where: string) => void;
}) {
  if (!found.hits.length) {
    return <p className="text-muted">这条视频里没有找到「{query}」。</p>;
  }
  const total = Object.values(found.counts).reduce((a, b) => a + b, 0);
  return (
    <>
      <p className="mb-3 text-[12px] text-muted">
        共{total}处：
        {Object.entries(found.counts)
          .map(([k, n]) => `${k}${n}处`)
          .join("，")}
        {total > found.hits.length && "（相邻的合并成一段）"}
      </p>
      <ul className="space-y-3">
        {found.hits.map((h, i) => {
          const where = h.source === "逐字稿" && h.at_percent != null ? `逐字稿约${h.at_percent}%处` : h.source;
          return (
            <li key={i} className="rounded-xl border border-line bg-bg p-4 shadow-sm">
              <div className="mb-2 flex items-center gap-2 text-[12px] text-muted">
                <SourceTag source={h.source} />
                {h.at_percent != null && <span>约{h.at_percent}%处</span>}
                {h.author && <span>{h.author} · 赞 {formatCount(h.likes)}</span>}
              </div>
              <p className="text-[15px] leading-7">{highlight(h.excerpt, query)}</p>
              {h.verbatim === false ? (
                <p className="mt-2 text-[12px] text-muted">
                  这段摘录统一过写法（大小写、全半角、标点），不是一字不差的原话，引用前请到{h.source}里核对。
                </p>
              ) : (
              <div className="mt-3 flex gap-2">
                <Button onClick={() => onCopy(h.excerpt, where)}>
                  <Copy size={14} /> 复制这段和出处
                </Button>
                {onShare && (
                  <Button onClick={() => onShare(h.excerpt, where)}>
                    <MessageSquareShare size={14} /> 发到对话
                  </Button>
                )}
              </div>
              )}
            </li>
          );
        })}
      </ul>
    </>
  );
}
