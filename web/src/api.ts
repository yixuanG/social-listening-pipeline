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

/** 优先用结构化结果；宿主没透传时退回解析文本（MCP服务两样都给）。 */
function unwrap<T>(result: ToolResult): T {
  if (result.isError) {
    throw new Error(result.content?.find((c) => c.type === "text")?.text ?? "出错了");
  }
  if (result.structuredContent !== undefined) return result.structuredContent as T;
  const text = result.content?.find((c) => c.type === "text")?.text;
  if (text) return JSON.parse(text) as T;
  throw new Error("没有收到结果");
}

export async function start(onTheme: (t: "light" | "dark") => void): Promise<Startup> {
  const fromUrl = new URLSearchParams(location.search).get("q") ?? "";
  const browserStart = { mode: "browser" as const, initial: fromUrl ? { query: fromUrl } : null };
  if (meta("cpipe-mode") === "browser") return browserStart;

  // 面板里会自己调整高度：双栏各自滚动，不让宿主按内容撑高
  const candidate = new App({ name: "短视频资料库", version: "0.1.0" }, {}, { autoResize: false });
  let resolveFirst: (v: WorkbenchStart | null) => void = () => {};
  const first = new Promise<WorkbenchStart | null>((resolve) => (resolveFirst = resolve));
  // 一定要在connect之前挂上：首个通知可能在握手时就到
  candidate.addEventListener("toolinput", (params) => {
    const q = (params.arguments as { query?: unknown } | undefined)?.query;
    if (typeof q === "string" && q) resolveFirst({ query: q });
  });
  candidate.addEventListener("toolresult", (params) => {
    try {
      resolveFirst(unwrap<WorkbenchStart>(params as ToolResult));
    } catch {
      resolveFirst(null);
    }
  });
  candidate.addEventListener("hostcontextchanged", (ctx) => {
    if (ctx.theme) onTheme(ctx.theme);
  });
  try {
    await Promise.race([
      candidate.connect(),
      new Promise((_, reject) => setTimeout(() => reject(new Error("timeout")), CONNECT_TIMEOUT_MS)),
    ]);
  } catch {
    return browserStart; // 不在MCP宿主里（比如 npm run dev 直接打开）
  }
  app = candidate;
  mode = "panel";
  const ctx = candidate.getHostContext();
  const dims = ctx?.containerDimensions as { height?: number; maxHeight?: number } | undefined;
  const height = dims?.height ?? dims?.maxHeight ?? DEFAULT_PANEL_HEIGHT;
  candidate.sendSizeChanged({ height }).catch(() => {});
  const initial = await Promise.race([
    first,
    new Promise<null>((resolve) => setTimeout(() => resolve(null), FIRST_RESULT_WAIT_MS)),
  ]);
  return { mode, initial, theme: ctx?.theme, height };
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

export async function openLink(url: string): Promise<void> {
  if (!/^https?:\/\//i.test(url)) throw new Error("只能打开网页链接");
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
