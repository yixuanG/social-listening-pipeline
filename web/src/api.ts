/**
 * 页面和数据之间的桥。两种运行方式，调用同一组只读工具：
 * - 浏览器：cpipe ui 起的本机服务，POST /api/tools/<名字>。服务在页面里注入
 *   <meta name="cpipe-mode" content="browser"> 和一次性令牌，页面据此判断，不靠猜。
 * - WorkBuddy面板：MCP Apps，经宿主转给MCP服务。
 */
import { App } from "@modelcontextprotocol/ext-apps/app-with-deps";
import type { SearchResponse } from "./types";

export type Mode = "browser" | "panel";

interface ToolResult {
  isError?: boolean;
  content?: { type: string; text?: string }[];
  structuredContent?: unknown;
}

/** open_workbench 的返回：助手打开面板时带的搜索词和首屏结果。 */
export interface WorkbenchStart {
  query: string;
  platform?: string | null;
  search?: SearchResponse | null;
  /** 直接打开这条视频的详情 */
  focus?: { platform: string; video_id: string; title?: string } | null;
}

export interface Startup {
  mode: Mode;
  initial: WorkbenchStart | null;
  theme?: "light" | "dark";
  height?: number;
}

let mode: Mode = "browser";
let app: App | null = null;

const meta = (name: string) =>
  document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content ?? "";
const TOKEN = meta("cpipe-token");

const CONNECT_TIMEOUT_MS = 5000;
const FIRST_RESULT_WAIT_MS = 1500;
const DEFAULT_PANEL_HEIGHT = 640;

/** 优先用结构化结果；宿主没透传时退回解析文本（大多数工具的文本就是同一份JSON）。 */
function unwrap<T>(result: ToolResult): T {
  if (result.isError) {
    throw new Error(result.content?.find((c) => c.type === "text")?.text ?? "出错了");
  }
  if (result.structuredContent != null) return result.structuredContent as T;
  const text = result.content?.find((c) => c.type === "text")?.text;
  if (text) {
    try {
      return JSON.parse(text) as T;
    } catch {
      throw new Error("宿主没有转来结构化结果");
    }
  }
  throw new Error("没有收到结果");
}

function inputToStart(args: unknown): WorkbenchStart | null {
  const a = (args ?? {}) as { query?: unknown; platform?: unknown; video_id?: unknown };
  const query = typeof a.query === "string" ? a.query : "";
  const platform = typeof a.platform === "string" ? a.platform : null;
  const focus =
    platform && typeof a.video_id === "string" && a.video_id ? { platform, video_id: a.video_id } : null;
  if (!query.trim() && !focus) return null;
  return { query, platform: focus ? null : platform, focus };
}

let startPromise: Promise<Startup> | null = null;
let laterResult: ((start: WorkbenchStart) => void) | null = null;

/** 面板开着时，助手又调了一次open_workbench：把新的搜索交给页面。 */
export function onLaterWorkbench(cb: (start: WorkbenchStart) => void): void {
  laterResult = cb;
}

/** 只启动一次（React开发模式会挂载两次）。 */
export function start(
  onTheme: (t: "light" | "dark") => void,
  onHeight: (h: number) => void,
): Promise<Startup> {
  startPromise ??= doStart(onTheme, onHeight);
  return startPromise;
}

async function doStart(
  onTheme: (t: "light" | "dark") => void,
  onHeight: (h: number) => void,
): Promise<Startup> {
  const fromUrl = new URLSearchParams(location.search).get("q") ?? "";
  const browserStart = { mode: "browser" as const, initial: fromUrl ? { query: fromUrl } : null };
  if (meta("cpipe-mode") === "browser") return browserStart;

  // 面板里会自己调整高度：双栏各自滚动，不让宿主按内容撑高
  const candidate = new App({ name: "短视频资料库", version: "0.1.0" }, {}, { autoResize: false });
  // 工具参数（toolinput）通常先到，带首屏结果的toolresult后到。以toolresult为准，
  // 等不到才用参数自己搜。面板打开以后再来的toolresult交给onLaterWorkbench。
  let fromInput: WorkbenchStart | null = null;
  let settled = false;
  // 等超时后已经拿参数自己搜了：这次调用的toolresult晚到时丢掉，免得盖掉用户之后的操作
  let dropLateFirst = false;
  let resolveFirst: (v: WorkbenchStart | null) => void = () => {};
  const first = new Promise<WorkbenchStart | null>((resolve) => (resolveFirst = resolve));
  // 一定要在connect之前挂上：首个通知可能在握手时就到
  candidate.addEventListener("toolinput", (params) => {
    fromInput = inputToStart(params.arguments) ?? fromInput;
  });
  candidate.addEventListener("toolresult", (params) => {
    const failed = (params as ToolResult).isError === true;
    let value: WorkbenchStart | null = null;
    if (!failed) {
      try {
        value = unwrap<WorkbenchStart>(params as ToolResult);
      } catch {
        value = null; // 宿主没转来结构化结果：用参数里的搜索词
      }
    }
    // 工具本身报错（比如视频不存在）时不退回参数，免得拿着错的视频编号去查
    const merged = failed ? null : value?.query || value?.focus ? value : fromInput;
    fromInput = null; // 每次结果用完就清掉，下一次调用不会误用这一次的参数
    if (!settled) {
      settled = true;
      resolveFirst(merged);
    } else if (dropLateFirst) {
      dropLateFirst = false;
    } else if (merged) {
      laterResult?.(merged);
    }
  });
  candidate.addEventListener("hostcontextchanged", (ctx) => {
    if (ctx.theme) onTheme(ctx.theme);
    const h = panelHeight(ctx.containerDimensions);
    if (h) {
      onHeight(h);
      candidate.sendSizeChanged({ height: h }).catch(() => {});
    }
  });
  try {
    await Promise.race([
      candidate.connect(),
      new Promise((_, reject) => setTimeout(() => reject(new Error("timeout")), CONNECT_TIMEOUT_MS)),
    ]);
  } catch {
    candidate.close().catch(() => {});
    return browserStart; // 不在MCP宿主里（比如直接打开了构建出来的文件）
  }
  app = candidate;
  mode = "panel";
  const ctx = candidate.getHostContext();
  const height = panelHeight(ctx?.containerDimensions) ?? DEFAULT_PANEL_HEIGHT;
  candidate.sendSizeChanged({ height }).catch(() => {});
  const initial = await Promise.race([
    first,
    new Promise<WorkbenchStart | null>((resolve) =>
      setTimeout(() => {
        if (settled) return;
        settled = true;
        dropLateFirst = fromInput !== null;
        resolve(fromInput);
      }, FIRST_RESULT_WAIT_MS),
    ),
  ]);
  return { mode, initial, theme: ctx?.theme, height };
}

function panelHeight(dims: unknown): number | undefined {
  const d = dims as { height?: number; maxHeight?: number } | undefined;
  return d?.height ?? d?.maxHeight;
}

export async function callTool<T>(name: string, args: Record<string, unknown>): Promise<T> {
  if (app) {
    return unwrap<T>((await app.callServerTool({ name, arguments: args })) as ToolResult);
  }
  const resp = await fetch(`/api/tools/${encodeURIComponent(name)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Cpipe-Token": TOKEN },
    body: JSON.stringify(args),
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(body.error ?? `请求失败（${resp.status}）`);
  return unwrap<T>(body as ToolResult);
}

export const isWebUrl = (url: string): boolean => /^https?:\/\//i.test(url);

export async function openLink(url: string): Promise<void> {
  if (!isWebUrl(url)) throw new Error("只能打开网页链接");
  if (app) {
    const r = await app.openLink({ url });
    if ((r as { isError?: boolean }).isError) throw new Error(`WorkBuddy没有打开链接，请手动复制：${url}`);
    return;
  }
  window.open(url, "_blank", "noopener,noreferrer");
}

/** 复制到剪贴板。都失败时返回false，由界面提示手动复制。 */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // 旧办法：有的嵌入页面不给新接口，但允许这个
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  } catch {
    return false;
  }
}

export const canSendToChat = () => app !== null;

/** 面板里：把一段话作为用户消息发回WorkBuddy对话。 */
export async function sendToChat(text: string): Promise<void> {
  if (!app) throw new Error("只有在WorkBuddy里才能发到对话");
  const r = await app.sendMessage({ role: "user", content: [{ type: "text", text }] });
  if ((r as { isError?: boolean }).isError) throw new Error("WorkBuddy没有接收这条消息");
}

export const currentMode = () => mode;
