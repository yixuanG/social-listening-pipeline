// 和 mcp_server.py 里各工具的 structuredContent 对应

export type Platform = "bilibili" | "douyin" | "xiaohongshu" | "channels";

export const PLATFORM_NAMES: Record<Platform, string> = {
  bilibili: "B站",
  douyin: "抖音",
  xiaohongshu: "小红书",
  channels: "视频号",
};

export type Evidence = "正文证据" | "仅线索";

export interface SearchHit {
  source: string; // 标题 / 平台文案 / 逐字稿 / 评论，可能带「（仅话题标签）」
  snippet: string;
}

export interface SearchResultItem {
  platform: Platform;
  platform_name: string;
  video_id: string;
  title: string;
  url: string;
  creator: string;
  published: string | null;
  has_transcript: boolean;
  evidence: Evidence;
  hits: SearchHit[];
}

export interface SearchResponse {
  query: string;
  matched_videos: number;
  evidence_videos: number;
  lead_only_videos: number;
  by_platform: Record<string, number>;
  returned: number;
  offset: number;
  next_offset: number | null;
  note: string;
  results: SearchResultItem[];
}

export interface VideoDetail {
  platform: Platform;
  platform_name: string;
  video_id: string;
  title: string;
  url: string;
  creator: { name: string; followers: number | null; url: string };
  published: string | null;
  duration_seconds: number | null;
  likes: number | null;
  comments_count: number | null;
  favorites: number | null;
  shares: number | null;
  views: number | null;
  caption: string;
  note: string;
  transcript: null | {
    source: string;
    total_chars: number;
    offset: number;
    text: string;
    next_offset: number | null;
  };
  comments?: {
    author: string;
    text: string;
    likes: number | null;
    published: string | null;
    is_reply: boolean;
  }[];
  relevance: { topic: string; verdict: string; reason: string; judged_by: string }[];
}

export interface Overview {
  library: string;
  total_videos: number;
  platforms: {
    platform: Platform;
    platform_name: string;
    videos: number;
    with_transcript: number;
    comments: number;
  }[];
}
