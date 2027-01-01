// 对话面板：消息流、工具行、活动状态、斜杠菜单与输入框。
import { isCurrentComicVariant } from "./appearance.js";
// 每个对话面板是一个 ChatPane 实例，各看一个会话；几个面板看同一个会话时，事件同时更新它们，
// 从任一面板输入都进同一个会话的队列（像 tmux 的多个窗格挂在同一会话上）。
import { api, state } from "./api.js";
import { getAvatarVersion, renderAvatarButton, syncAvatarsIn } from "./avatars.js";
import { confirmBox } from "./dialogs.js";
import { downloadPath } from "./download.js";
import {
  clearPendingSubmit,
  reduceSnapshot,
  reduceStreamEvent,
  reduceUnchangedOpen,
  resolvePendingSubmit,
  shouldAcceptOpenReply,
  shouldAcceptResyncSnapshot,
} from "./chat_state.js";
import { PERMISSION_PRESETS, buildPermissionPanelState, permissionNetworkLabel } from "./permission_view.js";
import { editContextProfile, effectiveContextProfile, parseProfileWindow, resolveContextProfileRoute } from "./settings_state.js";
import { SpeechController } from "./speech_controller.js";
import { $, attempt, codeView, copyText, diffView, formatElapsed, formatSize, h, icon, iconButton, keyLabel, localLinkCandidate, markdown, openMenu, saveFile, store, toast } from "./util.js";
import { bindLocalMarkdownImages, markFileRef, openImageLightbox } from "./viewer.js";
import { renderWelcome, unmountWelcome } from "./welcome.js";

// 空会话里的起手建议：点一下填进输入框，不直接发送
const STARTERS = ["介绍一下这个项目的结构和入口", "审查还没提交的改动，指出问题", "运行测试，修复失败的用例", "给最近改动的代码补测试"];
const TAIL_SYNC_COUNT = 30; // 冷打开长会话时首帧同步渲染末尾条目数（首屏即见，零长任务）
const PREFIX_CHUNK_SIZE = 25; // 更早历史条目分片回填粒度
const SESSION_CACHE_MAX = 20; // 每个 ChatPane 本地缓存的已渲染会话 DOM 上限
const PREFETCH_CACHE_MAX = 24; // 侧栏悬停预取快照缓存上限
const PREFETCH_FRESH_MS = 20_000;
const WORKSPACE_REFS_MAX = 32;

const prefetchCache = new Map(); // sessionId -> { snapshot, at }
const prefetchInflight = new Map(); // sessionId -> Promise
const workspaceRefsCache = new Map(); // rootKey -> Map<candidate, info|null>

function touchMapLimit(map, key, value, max) {
  if (map.has(key)) map.delete(key);
  map.set(key, value);
  if (map.size > max) {
    const oldest = map.keys().next().value;
    if (oldest !== undefined) map.delete(oldest);
  }
}

function refsMapForRoot(rootKey) {
  if (!rootKey) return new Map();
  let map = workspaceRefsCache.get(rootKey);
  if (!map) {
    map = new Map();
    touchMapLimit(workspaceRefsCache, rootKey, map, WORKSPACE_REFS_MAX);
  } else {
    workspaceRefsCache.delete(rootKey);
    workspaceRefsCache.set(rootKey, map);
  }
  return map;
}

/** 悬停预取会话快照：预热服务端 View 并缓存到前端，点击时可直接 0ms 瞬切。 */
const deletedSessions = new Set();

export function markSessionDeleted(id) {
  if (!id) return;
  deletedSessions.add(id);
  prefetchCache.delete(id);
}

export function prefetchSession(id) {
  if (!id || deletedSessions.has(id)) return;
  const cached = prefetchCache.get(id);
  const now = performance.now();
  if (cached && now - cached.at < PREFETCH_FRESH_MS) return;
  if (prefetchInflight.has(id)) return;
  const args = cached?.snapshot?.version
    ? { session: id, knownVersion: cached.snapshot.version }
    : { session: id };
  const req = api.call("session.prefetch", args)
    .then((res) => {
      if (!res || deletedSessions.has(id)) return;
      if (res.unchanged && cached) {
        touchMapLimit(prefetchCache, id, {
          snapshot: { ...cached.snapshot, ...res, items: cached.snapshot.items },
          at: performance.now(),
        }, PREFETCH_CACHE_MAX);
      } else if (Array.isArray(res.items)) {
        touchMapLimit(prefetchCache, id, { snapshot: res, at: performance.now() }, PREFETCH_CACHE_MAX);
      }
    })
    .catch(() => {})
    .finally(() => {
      if (prefetchInflight.get(id) === req) prefetchInflight.delete(id);
    });
  prefetchInflight.set(id, req);
}

/** 使指定会话的预取缓存失效（如收到远端更新或被删除）。 */
export function invalidatePrefetch(id) {
  if (id) prefetchCache.delete(id);
}

const MAX_ATTACHMENTS = 10;
const MAX_RAW_IMAGE_BYTES = 20 * 1024 * 1024;
const MAX_RAW_FILE_BYTES = 50 * 1024 * 1024;
const CLIENT_COMPRESS_BYTES = 3.5 * 1024 * 1024;
const CLIENT_MAX_DIM = 2048;
const ALLOWED_IMAGE_MIMES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);
const IMAGE_EXT_RE = /\.(png|jpe?g|gif|webp)$/i;
const EXT_TO_IMAGE_MIME = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp" };

function newRequestId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `req_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}

function isImageFile(file) {
  if (!file) return false;
  if (file.type && file.type.startsWith("image/")) return true;
  return IMAGE_EXT_RE.test(file.name || "");
}

function guessImageMime(file) {
  if (file.type && file.type.startsWith("image/")) return file.type;
  const match = IMAGE_EXT_RE.exec(file.name || "");
  return match ? EXT_TO_IMAGE_MIME[match[1].toLowerCase()] || "image/png" : "image/png";
}

function bubbleTailSvg(side) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", `bubble-tail tail-${side}`);
  svg.setAttribute("viewBox", "0 0 7 12");
  svg.setAttribute("width", "7");
  svg.setAttribute("height", "12");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(ns, "path");
  path.setAttribute(
    "d",
    side === "left"
      ? "M7 0 L7 12 C4.5 9.6 2 7.2 0.3 5.9 C-0.1 5.6 -0.1 5.1 0.3 4.8 C2 3.5 4.5 1.8 7 0 Z"
      : "M0 0 L0 12 C2.5 9.6 5 7.2 6.7 5.9 C7.1 5.6 7.1 5.1 6.7 4.8 C5 3.5 2.5 1.8 0 0 Z"
  );
  path.setAttribute("fill", "currentColor");
  svg.append(path);
  return svg;
}

const SUBAGENT_NOTICE_KINDS = {
  "开始": { kind: "started", badge: "派出", mark: "" },
  "完成": { kind: "completed", badge: "完成", mark: "✓" },
  "超时": { kind: "timeout", badge: "超时", mark: "◷" },
  "失败": { kind: "failed", badge: "失败", mark: "✕" },
  "已取消": { kind: "cancelled", badge: "已取消", mark: "–" },
};

/** 解析单行子代理生命周期 notice（兼容全角/半角冒号与括号，拆分模型/思考胶囊）。 */
export function parseSubagentNotice(text) {
  if (typeof text !== "string") return null;
  const line = text.trim();
  if (!line || line.includes("\n")) return null;
  const match = /^子代理\s+(\S+)\s+(开始|完成|超时|失败|已取消)[：:]\s*(.*)$/.exec(line);
  if (!match) return null;
  const [, label, verb, rawBody] = match;
  const info = SUBAGENT_NOTICE_KINDS[verb];
  if (!info) return null;
  let description = rawBody.trim();
  let meta = "";
  const metaMatch = /[（(]\s*((?:模型|思考)[：:][^）)]+)\s*[）)]\s*$/.exec(description);
  if (metaMatch) {
    description = description.slice(0, metaMatch.index).trim();
    meta = metaMatch[1]
      .split(/\s*[·•]\s*/)
      .map((part) => part.replace(/^(?:模型|思考)[：:]\s*/, "").trim())
      .filter(Boolean)
      .join(" · ");
  }
  return { label, verb, kind: info.kind, badge: info.badge, mark: info.mark, description, meta };
}

/** 读取 File 为适合发送的 data URI；超大图或非常见格式在浏览器端转为 ≤2048px 的 JPEG/PNG。 */
async function readImageFile(file) {
  if (!isImageFile(file)) throw new Error("只能附加图片文件");
  const mediaType = guessImageMime(file);
  if (file.size > MAX_RAW_IMAGE_BYTES) throw new Error(`图片「${file.name || "图片"}」超过 20 MB 上限`);
  const dataUrl = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("读取图片失败"));
    reader.readAsDataURL(file);
  });
  const supported = ALLOWED_IMAGE_MIMES.has(mediaType);
  if (supported && file.size <= CLIENT_COMPRESS_BYTES) {
    return {
      kind: "image",
      name: file.name || `image.${mediaType.split("/")[1] || "png"}`,
      mediaType,
      size: file.size,
      dataUrl,
    };
  }
  const img = await new Promise((resolve, reject) => {
    const el = new Image();
    el.onload = () => resolve(el);
    el.onerror = () => reject(new Error("无法解码图片"));
    el.src = dataUrl;
  });
  const longSide = Math.max(img.naturalWidth || 1, img.naturalHeight || 1);
  const scale = Math.min(1, CLIENT_MAX_DIM / longSide);
  const width = Math.max(1, Math.round((img.naturalWidth || 1) * scale));
  const height = Math.max(1, Math.round((img.naturalHeight || 1) * scale));
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("浏览器不支持图片缩放");
  ctx.drawImage(img, 0, 0, width, height);
  const outType = supported && mediaType === "image/png" && file.size <= CLIENT_COMPRESS_BYTES ? "image/png" : "image/jpeg";
  const compressed = canvas.toDataURL(outType, 0.85);
  const approxBytes = Math.round(((compressed.split(",")[1] || "").length * 3) / 4);
  return {
    kind: "image",
    name: file.name || (outType === "image/jpeg" ? "image.jpg" : "image.png"),
    mediaType: outType,
    size: approxBytes,
    width,
    height,
    dataUrl: compressed,
  };
}

const SPINNER = "|/-\\";
const TOUCH = matchMedia("(hover: none) and (pointer: coarse)"); // 只有触屏键盘的设备
const REDUCED = matchMedia("(prefers-reduced-motion: reduce)");
const TOUCH_KEY_HINT = "回车换行";
const DESKTOP_KEY_HINT = "Shift/Alt+Enter、Ctrl+J 换行";
// 各活动在减动效/不支持 Unicode 时的静态符号（与 status.py 的 ACTIVITY_STATIC_UNICODE 一致）
const STATIC_GLYPHS = { idle: "·", thinking: "◌", responding: "●", reading: "▱", searching: "⌕", editing: "✎", executing: "▹", verifying: "◴", delegating: "⇢", compacting: "◌", waiting: "◷", awaiting_approval: "⏸", awaiting_user: "❓" };
// 旧 phase 到活动种类的回退（后端总会带 kind，这里兼容旧状态快照）
const PHASE_KINDS = { idle: "idle", thinking: "thinking", responding: "responding", tool_running: "executing", awaiting_approval: "awaiting_approval", awaiting_user: "awaiting_user", compacting: "compacting", evaluating: "verifying" };
// 浏览器能显示盲文字符时用 Unicode 动效，否则退回 |/-\ 字符帧
const UNICODE = (() => {
  try {
    const ctx = document.createElement("canvas").getContext("2d");
    if (!ctx) return true;
    ctx.font = "16px sans-serif";
    return ctx.measureText("⠋").width !== ctx.measureText("\uFFFD").width;
  } catch { return true; }
})();

/** token 数格式化成紧凑短文本：356 → 356，8200 → 8.2k（与 status.format_tokens 一致）。 */
function formatTokens(count) {
  const value = Math.max(0, Number(count) || 0);
  if (value < 1000) return String(Math.round(value));
  let scaled = value;
  for (const unit of ["k", "m", "b", "t"]) {
    scaled /= 1000;
    const rounded = Math.round(scaled * 10) / 10;
    if (rounded < 1000 || unit === "t") return `${String(rounded).replace(/\.0$/, "")}${unit}`;
  }
  return String(value);
}

/** 活动行左侧的动画符号：通常由 CSS 驱动；减动效用静态符号，不支持 Unicode 用 ASCII 帧。 */
function buildGlyph(kind, mode) {
  const staticGlyph = () => (UNICODE ? STATIC_GLYPHS[kind] ?? "·" : kind === "idle" ? "-" : "|");
  if (mode === "static") return h("span.act.act-static", {}, staticGlyph());
  if (mode === "ascii") return h("span.act.act-ascii", { "data-dynamic": "1" }, SPINNER[0]);
  const dots = () => h("span.act-dots", {}, h("span.act-dot"), h("span.act-dot"), h("span.act-dot"));
  switch (kind) {
    case "thinking":
    case "compacting":
      return h("span.act.act-" + kind, {}, dots());
    case "responding":
      return h("span.act.act-responding", {}, h("span.act-cursor"));
    case "reading":
      return h("span.act.act-reading", {}, h("span.act-track", {}, h("span.act-scan")));
    case "searching":
      return h("span.act.act-searching", {}, icon("search"));
    case "editing":
      return h("span.act.act-editing", {}, h("span.act-pencil", {}, "✎"));
    case "executing":
      return h("span.act.act-executing", {}, ...["▹", "▹", "▹"].map((char) => h("span.act-arrow", {}, char)));
    case "verifying":
      return h("span.act.act-verifying", {}, h("span.act-ring"));
    case "delegating":
      return h("span.act.act-delegating", {}, h("span.act-node"), h("span.act-link"), h("span.act-node"));
    case "waiting":
      return h("span.act.act-waiting", {}, dots());
    default:
      return h("span.act.act-static", {}, staticGlyph());
  }
}

/** 提问工具行（ask_user）的展开内容：完整题面、选项（推荐/已选）与回答文本，不展示原始 JSON。 */
function askToolDetails(details) {
  const options = Array.isArray(details.options) ? details.options : [];
  const selectedLabel = String(details.selectedLabel || "").trim();
  const hasSelected = Boolean(selectedLabel && options.some((opt) => String(opt?.label || "").trim() === selectedLabel));
  const list = options.length
    ? h("ul.ask-tool-options", {}, ...options.map((opt, idx) => {
      const label = String(opt?.label || "").trim();
      const chosen = hasSelected && label === selectedLabel;
      const cls = "ask-tool-opt" + (chosen ? ".is-selected" : hasSelected ? ".is-dim" : "") + (opt?.recommended ? ".is-recommended" : "");
      return h("li." + cls, {},
        h("span.ask-tool-opt-head", {},
          h("span.ask-tool-opt-idx", {}, chosen ? "✓" : `${idx + 1}.`),
          h("span.ask-tool-opt-label", {}, label),
          opt?.recommended ? h("span.ask-rec-badge", {}, icon("sparkles"), h("span", {}, "推荐")) : null,
          chosen ? h("span.ask-chosen-badge", {}, "已选") : null),
        opt?.description ? h("span.ask-tool-opt-desc", {}, opt.description) : null);
    }))
    : null;
  return h("div.tool-details.ask-tool-details", {},
    details.header ? h("div.ask-tool-header", {}, details.header) : null,
    h("div.ask-tool-question", {}, details.question || "（无题面）"),
    list,
    h("div.ask-tool-answer" + (details.isError ? ".is-error" : ""), {},
      h("span.dim", {}, "回答："),
      h("span", {}, details.text || "（空）")));
}

/** 工具行的展开内容；load 返回服务端给的完整参数与结果。 */
function toolDetails(details) {
  if (details?.format === "ask") return askToolDetails(details);
  const { format, text, header, path, start } = details;
  const body = format === "diff" ? diffView(text)
    : format === "code" ? codeView(text, path, start)
    : h("pre", {}, text || "（空输出）");
  return h("div.tool-details", {},
    details.arguments ? h("details", {}, h("summary", {}, "调用参数"), h("pre", {}, details.arguments)) : null,
    header ? h("div.dim", {}, header) : null, body);
}

/** 当前“展开/收起”快捷键的显示名（与 TUI 共用键位设置，默认 Ctrl+O）。 */
const expandKey = () => keyLabel(state.keys?.expand ?? "ctrl+o");

/** 改文件的增删：像 Claude Code 那样随工具行直接展开；full 时用完整 diff。 */
function changeDetails(change, full = false) {
  const lines = full && change.fullLines ? change.fullLines : change.lines;
  const hidden = change.fullLines ? change.fullLines.length - change.lines.length : change.hiddenLines ?? 0;
  const note = change.truncated && !full
    ? h("p.dim", {}, hidden > 0 ? `… 还有 ${hidden} 行（${expandKey()} 展开）` : "…只显示开头；完整改动见 Git 面板")
    : null;
  return h("div.tool-details.change", {}, diffView(lines.join("\n")), note);
}

/** 打开或收起一个工具条目；打开时按需加载详情。 */
async function setToolOpen(node, item, load, folded, open, full = false) {
  const existing = $(".tool-details", node);
  const change = item.change;
  if (!open) {
    if (!existing) return;
    existing.remove();
    if (change) folded?.add(item.id);
    return;
  }
  if (change) {
    if (existing && (!full || !change.fullLines || existing.dataset.full === "1")) return;
    existing?.remove();
    folded?.delete(item.id);
    const box = changeDetails(change, full);
    box.dataset.full = full && change.fullLines ? "1" : "";
    node.append(box);
    return;
  }
  if (existing) return;
  if (item.status === "running") return;
  const details = await attempt(load(item.id));
  if (details && !$(".tool-details", node)) node.append(toolDetails(details));
}

function toolNode(item, load, folded, downloadable = false) {
  const isAsk = item.name === "ask_user" || Boolean(item.ask);
  const change = item.change;
  const node = h("div.tool." + (item.status || "idle") + (isAsk ? ".ask-tool" : ""), {});
  const hidden = change ? change.hiddenLines ?? 0 : item.hiddenLines ?? 0;
  node._setDetailsOpen = (open, full = false) => setToolOpen(node, item, load, folded, open, full);
  node._detailsOpen = () => Boolean($(".tool-details", node));
  const button = isAsk
    ? h("button.tool-line", { type: "button", onclick: () => node._setDetailsOpen(!node._detailsOpen(), true), title: "点击展开或收起提问详情" },
      h("span.dot", {}, item.status === "running" ? "◐" : "❓"),
      h("b", {}, "提问"),
      item.args ? h("span.dim.args", {}, item.args) : null,
      item.summary ? h("span.summary", {}, "→ " + item.summary) : item.status === "running" ? h("span.dim", {}, "· 等待回答") : null,
      item.elapsed ? h("span.dim", {}, item.elapsed) : null)
    : h("button.tool-line", { type: "button", onclick: () => node._setDetailsOpen(!node._detailsOpen(), true), title: "点击展开或收起" },
      h("span.dot", {}, item.status === "running" ? "◐" : "●"),
      h("b", {}, item.name),
      item.elapsed ? h("span.dim", {}, item.elapsed) : null,
      h("span.dim.args", {}, item.args),
      change ? h("span.stats", {}, h("span.add", {}, `+${change.added}`), " ", h("span.del", {}, `-${change.removed}`), change.newFile ? h("span.dim", {}, " 新文件") : null)
        : item.summary ? h("span.summary", {}, "· " + item.summary) : null,
      hidden > 0 ? h("span.dim.hint", {}, `… +${hidden} 行（${expandKey()} 展开）`) : null);
  node.append(button);
  // 读写文件的调用：预留下载按钮，等确认这个文件确实在工作区里再显示（见 ChatPane.decorate）
  if (downloadable && item.file && item.status === "success") {
    node.classList.add("has-file");
    node.append(h("button.icon-button.tool-download", { type: "button", hidden: true, "data-ref-candidate": item.file }, icon("download")));
  }
  if (change && !folded?.has(item.id)) node.append(changeDetails(change, false));
  return node;
}

function inferErrorAction(item, chat = null) {
  if (item?.action && item.action.kind === "open_settings") return item.action;
  const text = String(item?.text ?? "");
  const lower = text.toLowerCase();
  const isKeyOrAuth = (
    lower.includes("api key")
    || text.includes("没有配置")
    || text.includes("密钥环境变量")
    || text.includes("已停用")
    || lower.includes("unauthorized")
    || lower.includes("authentication")
    || lower.includes("invalid_api_key")
    || /\b(401|403)\b/.test(text)
  );
  if (!isKeyOrAuth) return null;
  return {
    kind: "open_settings",
    tab: "模型来源",
    provider: chat?.meta?.modelProvider || "auto",
    label: "前往配置模型与 API",
  };
}

function systemNode(item, { chat = null } = {}) {
  const glyph = { info: "◈", notice: "!", warning: "⚠", error: "✗" }[item.level] ?? "◈";
  const [first, ...rest] = item.text.split("\n");
  if (item.level === "notice" && !rest.length) {
    const parsed = parseSubagentNotice(item.text);
    if (parsed) {
      const statusEl = parsed.kind === "started"
        ? h("span.sa-ev-icon", { ariaHidden: "true" }, icon("agents"))
        : h("span.sa-ev-mark", { ariaHidden: "true" }, parsed.mark);
      const agent = chat?.hooks.subagentByLabel?.(chat, parsed.label);
      const name = agent?.displayName || parsed.description || parsed.label;
      const tipParts = [`子代理 ${parsed.label} ${parsed.verb}`];
      if (parsed.description) tipParts.push(parsed.description);
      if (parsed.meta) tipParts.push(parsed.meta);
      const tip = tipParts.join(" · ");
      const content = [
        statusEl,
        h("span.sa-ev-badge", {}, parsed.badge),
        h("span.sa-ev-label", { title: name }, name),
        parsed.description && parsed.description !== name ? h("span.sa-ev-desc", { title: parsed.description }, parsed.description) : null,
        parsed.meta ? h("span.sa-ev-meta", { title: parsed.meta }, parsed.meta) : null,
      ];
      const card = chat
        ? h("button.subagent-event-card", {
          type: "button",
          title: `${tip}\n点击在右侧「子代理」面板定位`,
          onclick: () => chat.hooks.openSubagent?.(chat, { id: agent?.id, label: parsed.label }),
        }, ...content)
        : h("div.subagent-event-card", { title: tip }, ...content);
      return h(`div.system.notice.subagent-event.sa-ev-${parsed.kind}`, {}, card);
    }
  }
  const thinking = first.startsWith("💭");
  const stepUsage = Boolean(item.stepUsage) || /^耗时\s+\S+\s*·\s*↑\s*/.test(first);
  const kind = "system." + item.level + (thinking ? ".thinking" : "") + (stepUsage ? ".step-usage" : "");
  const isAlert = item.level === "notice" || item.level === "warning" || item.level === "error";
  const action = item.level === "error" ? inferErrorAction(item, chat) : null;
  const actionEl = action && chat?.hooks?.openSettings
    ? h("div.system-card-actions", {},
      h("button.system-action-btn.primary", {
        type: "button",
        onclick: (event) => {
          event.stopPropagation();
          chat.hooks.openSettings({
            tab: action.tab || "模型来源",
            expandProvider: action.provider || "auto",
          });
        },
      }, `${action.label || "前往配置模型与 API"} →`))
    : null;
  if (!rest.length) {
    if (isAlert) return h("div." + kind, {}, h("div.system-card", {}, h("div.system-card-text", {}, `${glyph} ${first}`), actionEl));
    return h("div." + kind, {}, `${glyph} ${first}`);
  }
  // 思考过程与短的命令输出直接展开；系统提示词等长文折叠
  const open = item.open ?? (rest.length <= 14);
  const summary = h("summary", {}, thinking ? first : `${glyph} ${first}`);
  const details = h(
    isAlert ? "details.system-card" : "details." + kind,
    { open },
    summary,
    h("pre", {}, rest.join("\n")),
    isAlert ? actionEl : null);
  return isAlert ? h("div." + kind, {}, details) : details;
}

function isProcessItem(item) {
  if (!item) return false;
  if (item.kind === "tool") return true;
  if (item.kind === "usage") return !item.final;
  if (item.kind === "system") {
    const first = (item.text ?? "").split("\n")[0] ?? "";
    const thinking = first.startsWith("💭");
    const stepUsage = Boolean(item.stepUsage) || /^耗时\s+\S+\s*·\s*↑\s*/.test(first);
    return thinking || stepUsage;
  }
  return false;
}

function summarizeProcessItems(items) {
  let toolCount = 0;
  let runningTools = 0;
  let errorTools = 0;
  let thinkingCount = 0;
  let toolElapsed = 0;
  let stepElapsed = 0;
  let hasStepUsage = false;
  let stepTokens = 0;
  let stepPrompt = 0;
  let stepCached = 0;
  let usageTokens = 0;
  let usagePrompt = 0;
  let usageCached = 0;

  for (const item of items) {
    if (!item) continue;
    if (item.kind === "tool") {
      toolCount += 1;
      if (item.status === "running") runningTools += 1;
      else if (item.status === "error") errorTools += 1;
      if (typeof item.elapsedSec === "number" && item.elapsedSec > 0) toolElapsed += item.elapsedSec;
    } else if (item.kind === "system") {
      const first = (item.text ?? "").split("\n")[0] ?? "";
      if (first.startsWith("💭")) thinkingCount += 1;
      const isStep = Boolean(item.stepUsage) || /^耗时\s+\S+\s*·\s*↑\s*/.test(first);
      if (isStep) {
        hasStepUsage = true;
        if (typeof item.elapsedSec === "number" && item.elapsedSec > 0) stepElapsed += item.elapsedSec;
        if (typeof item.totalTokens === "number" && item.totalTokens > 0) {
          stepTokens += item.totalTokens;
          stepPrompt += typeof item.promptTokens === "number" && item.promptTokens > 0 ? item.promptTokens : 0;
          stepCached += typeof item.cachedTokens === "number" && item.cachedTokens > 0 ? item.cachedTokens : 0;
        }
      }
    } else if (item.kind === "usage" && !item.final) {
      if (typeof item.totalTokens === "number" && item.totalTokens > 0) {
        usageTokens += item.totalTokens;
        usagePrompt += typeof item.promptTokens === "number" && item.promptTokens > 0 ? item.promptTokens : 0;
        usageCached += typeof item.cachedTokens === "number" && item.cachedTokens > 0 ? item.cachedTokens : 0;
      }
    }
  }

  const totalElapsed = hasStepUsage ? stepElapsed + toolElapsed : toolElapsed;
  const totalTokens = stepTokens > 0 ? stepTokens : usageTokens;
  const promptTokens = stepTokens > 0 ? stepPrompt : usagePrompt;
  const cachedTokens = stepTokens > 0 ? stepCached : usageCached;
  const cachePct = promptTokens > 0 && cachedTokens > 0
    ? Math.min(100, Math.round((cachedTokens / promptTokens) * 100))
    : null;
  const isRunning = runningTools > 0;

  let text;
  if (isRunning) {
    text = toolCount > 0 ? `正在工作 … · 已执行 ${toolCount} 次工具` : "正在处理中…";
  } else if (toolCount > 0) {
    if (totalElapsed > 0 || totalTokens > 0) {
      const parts = [];
      if (totalElapsed > 0) parts.push(`已工作 ${formatElapsed(totalElapsed)}`);
      parts.push(`执行 ${toolCount} 次工具`);
      if (totalTokens > 0) {
        parts.push(`消耗 ${formatTokens(totalTokens)} token${cachePct !== null ? `（缓存 ${cachePct}%）` : ""}`);
      }
      if (errorTools > 0) parts.push(`${errorTools} 项失败`);
      text = parts.join(" · ");
    } else {
      text = `执行 ${toolCount} 次工具${errorTools > 0 ? ` · ${errorTools} 项失败` : ""}`;
    }
  } else {
    const parts = [];
    if (totalElapsed > 0) parts.push(`已思考 ${formatElapsed(totalElapsed)}`);
    else if (thinkingCount > 0) parts.push("思考过程");
    if (totalTokens > 0) {
      parts.push(`消耗 ${formatTokens(totalTokens)} token${cachePct !== null ? `（缓存 ${cachePct}%）` : ""}`);
    }
    text = parts.length ? parts.join(" · ") : "运行过程";
  }

  return { text, isRunning, hasError: errorTools > 0, toolCount, thinkingCount };
}

/** 将 ISO 时间戳格式化为极简显示文本（今天 HH:MM，昨天/跨天自动补日期）与悬停完整时间。 */
export function formatMessageTime(iso, now = new Date()) {
  if (!iso || typeof iso !== "string") return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  const pad = (n) => String(n).padStart(2, "0");
  const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const full = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hhmm}:${pad(d.getSeconds())}`;
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const msgStart = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const diffDays = Math.round((todayStart - msgStart) / 86400000);
  let label = hhmm;
  if (diffDays === 1) {
    label = `昨天 ${hhmm}`;
  } else if (diffDays !== 0) {
    label = d.getFullYear() === now.getFullYear()
      ? `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hhmm}`
      : `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hhmm}`;
  }
  return { label, full, iso };
}

/** 一条对话条目；chat 给了才带“复制、引用、分支”等按钮。 */
export function itemNode(item, { load, chat = null, folded = null } = {}) {
  if (item.kind === "tool") return toolNode(item, load ?? ((id) => chat.call("item", { item: id })), folded, Boolean(chat));
  if (item.kind === "usage") {
    const cls = "div.usage" + (item.final ? ".is-final" : "") + (item.intermediate ? ".is-intermediate" : "");
    return h(cls, {}, "✻ " + item.text);
  }
  if (item.kind === "system") return systemNode(item, { chat });
  const user = item.kind === "user";
  const rating = !user ? (item.feedback || "") : "";
  const feedbackBar = !user && chat && (item.ratable || rating)
    ? h(
        "span.feedback-actions",
        {},
        h(
          "button.icon-button.feedback-btn" + (rating === "up" ? ".active.up" : ""),
          {
            type: "button",
            title: rating === "up" ? "取消点赞" : "点赞这条回答",
            ariaLabel: rating === "up" ? "取消点赞" : "点赞这条回答",
            ariaPressed: String(rating === "up"),
            onclick: () => chat.rate(item.id, rating === "up" ? "" : "up"),
          },
          icon("thumbUp")
        ),
        h(
          "button.icon-button.feedback-btn" + (rating === "down" ? ".active.down" : ""),
          {
            type: "button",
            title: rating === "down" ? "取消点踩" : "点踩这条回答",
            ariaLabel: rating === "down" ? "取消点踩" : "点踩这条回答",
            ariaPressed: String(rating === "down"),
            onclick: () => chat.rate(item.id, rating === "down" ? "" : "down"),
          },
          icon("thumbDown")
        )
      )
    : null;
  const tools = chat && h("span.actions", {},
    iconButton("copy", "复制", () => copyText(item.text)),
    iconButton(user ? "edit" : "quote", user ? "填回输入框" : "引用到输入框", () => chat.insertText(user ? item.text : quote(item.text))),
    iconButton(user ? "refresh" : "branch", user ? "从这里重新提问（新会话，原会话保留）" : "从这里分支（新会话，原会话保留）", () => chat.fork(item.id)),
    user ? null : iconButton("download", "把这条回答存成 Markdown 文件", () => saveFile(`${chat.fileStem()}.md`, item.text, "text/markdown;charset=utf-8")));
  const foot = !user && (feedbackBar || tools)
    ? h("div.assistant-foot", {}, feedbackBar, tools)
    : tools;
  const body = user ? h("div.body.plain", {}, ...renderUserText(item.text)) : h("div.body.markdown", { innerHTML: markdown(item.text) });
  const bubbleWrap = h("div.bubble-wrap", {}, bubbleTailSvg(user ? "right" : "left"), body);
  const images = user && Array.isArray(item.images) && item.images.length
    ? h("div.user-images", {}, ...item.images.map((url, idx) =>
      h("button.user-image-thumb", {
        type: "button",
        title: `点击放大查看图片 ${idx + 1}`,
        ariaLabel: `查看图片 ${idx + 1}`,
        onclick: () => openImageLightbox(url),
      }, h("img", { src: url, alt: `附图 ${idx + 1}`, loading: "lazy" }))))
    : null;
  const files = user && Array.isArray(item.files) && item.files.length
    ? h("div.user-files", {}, ...item.files.map((f) => {
        const uploadName = f.uploadName || "";
        const canDownload = Boolean(uploadName && chat?.session);
        const sizeText = f.sizeText || (f.size ? formatSize(Number(f.size)) : "");
        const titleParts = [f.name || "文件"];
        if (f.path) titleParts.push(f.path);
        if (canDownload) titleParts.push("点击下载");
        const tag = canDownload
          ? "a.attach-chip.attach-file.user-file-chip"
          : "div.attach-chip.attach-file.user-file-chip";
        const attrs = canDownload
          ? {
              href: `/api/chat-upload?session=${encodeURIComponent(chat.session)}&name=${encodeURIComponent(uploadName)}`,
              download: f.name || uploadName,
              title: titleParts.join("\n"),
            }
          : { title: titleParts.join("\n") };
        return h(
          tag,
          attrs,
          h("span.attach-file-icon", {}, icon("file")),
          h(
            "span.attach-file-meta",
            {},
            h("span.attach-name", {}, f.name || "文件"),
            h(
              "span.attach-sub",
              {},
              sizeText || (f.inline ? "文本" : "附件"),
              f.inline ? h("span.attach-inline-badge", {}, "内联") : null
            )
          )
        );
      }))
    : null;
  if (user && !item.text) {
    body.hidden = true;
    bubbleWrap.hidden = true;
  }
  const displayName = item.name || (user ? "我" : "xSgent");
  const avatarBtn = renderAvatarButton(user ? "user" : "agent", displayName, { clickable: true });
  const timeInfo = formatMessageTime(item.at);
  const header = h(
    "header",
    {},
    h("span.msg-name", {}, displayName),
    timeInfo
      ? h("time.msg-time", { datetime: timeInfo.iso, title: timeInfo.full }, timeInfo.label)
      : null
  );
  const msgCol = h("div.msg-col", {}, header, images, files, bubbleWrap, foot);
  const article = user
    ? h("article.user", {}, msgCol, avatarBtn)
    : h("article.assistant", {}, avatarBtn, msgCol);
  syncMessageFold(article, item.text, user);
  return article;
}

const MSG_FOLD_LINE_THRESHOLD = 8;
const COMPOSER_FOLD_LINE_THRESHOLD = 6;

function countVisualLines(text) {
  const src = String(text ?? "");
  if (!src) return 0;
  let total = 0;
  for (const line of src.split("\n")) {
    total += Math.max(1, Math.ceil(line.length / 64));
  }
  return total;
}

/** 超长消息折叠控制：用户消息超 8 行默认折叠至 6 行，助手回复默认展开并支持手动收起。 */
function syncMessageFold(article, text, isUser) {
  if (!article) return;
  const body = $(".body", article);
  const msgCol = $(":scope > .msg-col", article);
  if (!body || !msgCol) return;
  const bubbleWrap = $(":scope > .bubble-wrap", msgCol);
  if (!bubbleWrap) return;

  const lines = countVisualLines(text);
  let bar = $(":scope > .msg-fold-bar", msgCol);
  if (lines <= MSG_FOLD_LINE_THRESHOLD || body.hidden) {
    body.classList.remove("is-foldable", "is-collapsed");
    bar?.remove();
    return;
  }

  body.classList.add("is-foldable");
  if (!bar) {
    const startCollapsed = Boolean(isUser);
    body.classList.toggle("is-collapsed", startCollapsed);
    const btn = h("button.msg-fold-btn", {
      type: "button",
      ariaExpanded: String(!startCollapsed),
      onclick: () => {
        const collapsed = body.classList.toggle("is-collapsed");
        btn.setAttribute("aria-expanded", String(!collapsed));
        const curLines = Number(bar.dataset.lines) || lines;
        btn.textContent = collapsed ? `展开（约 ${curLines} 行）` : "收起";
      },
    }, startCollapsed ? `展开（约 ${lines} 行）` : "收起");
    bar = h("div.msg-fold-bar", {}, btn);
    bar.dataset.lines = String(lines);
    bubbleWrap.after(bar);
    // Links/buttons clipped by a collapsed bubble remain keyboard accessible.
    if (!body.dataset.foldFocusBound) {
      body.dataset.foldFocusBound = "1";
      body.addEventListener("focusin", () => {
        if (body.classList.contains("is-collapsed")) $(".msg-fold-btn", msgCol)?.click();
      });
    }
  } else {
    bar.dataset.lines = String(lines);
    const btn = $(".msg-fold-btn", bar);
    const collapsed = body.classList.contains("is-collapsed");
    if (btn) btn.textContent = collapsed ? `展开（约 ${lines} 行）` : "收起";
  }
}

const quote = (text) => text.trim().split("\n").map((line) => "> " + line).join("\n") + "\n\n";

const AT_REF_RE = /@\[((?:\\\]|[^\]\n])+)\]/g;

/** 将包含 `@[工作区相对路径]` 的文本切分为普通文本与引用片段（纯函数，便于单测）。 */
export function parseAtRefs(text) {
  const src = String(text ?? "");
  const parts = [];
  let last = 0;
  AT_REF_RE.lastIndex = 0;
  let m;
  while ((m = AT_REF_RE.exec(src)) !== null) {
    if (m.index > last) parts.push({ kind: "text", text: src.slice(last, m.index) });
    const raw = m[0];
    const path = m[1].replaceAll("\\]", "]");
    parts.push({ kind: "ref", raw, path });
    last = m.index + raw.length;
  }
  if (last < src.length) parts.push({ kind: "text", text: src.slice(last) });
  return parts;
}

/** 将用户消息纯文本安全渲染为 DOM 节点列表（不拼 innerHTML）。 */
function renderUserText(text) {
  return parseAtRefs(text).map((part) => {
    if (part.kind === "text") return document.createTextNode(part.text);
    return h("span.at-ref", { "data-at-ref": part.path }, `@${part.path}`);
  });
}

/** 行内代码或链接里的写法是否值得去问服务端“这是不是工作区里的文件”；不像路径的返回 null。 */
function refCandidate(el) {
  if (el.dataset.atRef) return el.dataset.atRef;
  if (el.dataset.refCandidate) return el.dataset.refCandidate;
  if (el.tagName === "A") {
    return localLinkCandidate(el.getAttribute("href") ?? "");
  }
  const text = (el.textContent ?? "").trim();
  if (!text || text.length > 300 || /[\s<>"'`|*?$;&(){}=,!]/.test(text) || /^[-@]/.test(text)) return null;
  if (/^[\d.]+$/.test(text) || !/[\p{L}\p{N}]/u.test(text)) return null; // 版本号、纯符号
  return text;
}

export class ChatPane {
  /**
   * hooks（app.js 提供）：shared(chat) → 页面上是否还有别的面板看着它的会话；
   * changed(chat, {snapshot, previous, finished}) 换了会话（快照）或状态信息变了；closed(chat) 面板关掉了；
   * runUi(chat, request) 需要界面配合的命令；remote(chat, extra) 打开远端会话前先连机器。
   */
  constructor(pane, hooks) {
    this.pane = pane;
    this.hooks = hooks;
    this.session = pane.opts.session ?? "";
    this.version = 0;
    this.streamRev = 0;
    this.resyncing = null;
    this.pendingSubmit = null;
    this.meta = null;
    this.nodes = new Map(); // 条目 id → {item, node}
    this.nodeItems = new WeakMap(); // DOM 节点 → item（供过程分组汇总使用）
    this.dirty = new Set();
    this.folded = new Set(); // 用户手动收起的改文件条目
    this.refs = new Map(); // 提到的写法 → {path, folder, size}；查过但不是工作区里的文件记 null
    this.refQueue = new Set();
    this.refTimer = 0;
    this.status = null;
    this.statusAt = 0;
    this.menu = [];
    this.picked = -1;
    this.cycled = null;
    this.history = [];
    this.historyIndex = null;
    this.draft = "";
    this.draftTimer = 0;
    this.flushTimer = 0;
    this.stagedKey = "";
    this.metricsKey = "";
    this.totalTimeKey = "";
    this.sendKey = "";
    this.attachments = []; // 待发送的图片附件
    this.attachSeq = 0;
    this.sessionCache = new Map(); // sessionId -> 已挂载的离线隐藏面板与状态（LRU，零节点搬迁瞬切）
    this.pendingPrefix = []; // 尚未回填的更早历史条目（按时间升序）
    this.prefixIdle = 0;
    this.openSeq = 0;
    this.timer = 0;
    this.build();
  }

  #syncStatusTimer() {
    const active = Boolean(this.status?.active);
    if (active && !this.timer) {
      this.timer = setInterval(() => {
        if (!this.status?.active) {
          this.#syncStatusTimer();
          return;
        }
        if (typeof document !== "undefined" && document.hidden) return;
        this.drawStatus();
      }, 100);
    } else if (!active && this.timer) {
      clearInterval(this.timer);
      this.timer = 0;
    }
  }

  #cancelPrefixRender() {
    if (this.prefixIdle) {
      if (typeof cancelIdleCallback === "function") cancelIdleCallback(this.prefixIdle);
      else clearTimeout(this.prefixIdle);
      this.prefixIdle = 0;
    }
  }

  #flushDraft() {
    if (this.draftTimer) {
      clearTimeout(this.draftTimer);
      this.draftTimer = 0;
    }
    if (this.session) store("draft:" + this.session, this.prompt.value);
  }

  #flushPendingDeltas() {
    if (this.flushTimer) {
      clearTimeout(this.flushTimer);
      this.flushTimer = 0;
    }
    if (!this.dirty.size) return;
    for (const key of this.dirty) {
      const entry = this.nodes.get(key);
      if (!entry) continue;
      $(".body", entry.node).innerHTML = markdown(entry.item.text);
      syncMessageFold(entry.node, entry.item.text, entry.item.kind === "user");
      this.decorate(entry.node);
    }
    this.dirty.clear();
  }

  #rootKey(meta = this.meta) {
    if (!meta?.root) return "";
    return `${meta.remote ?? ""}\0${meta.root}`;
  }

  #createTranscriptEl() {
    const el = h("div.transcript", { tabIndex: -1 });
    el.classList.toggle("hide-thinking", this.hideThinking);
    el.classList.toggle("hide-process", this.hideProcess);
    let scrollRaf = 0;
    el.addEventListener("scroll", () => {
      if (scrollRaf || el !== this.transcript) return;
      scrollRaf = requestAnimationFrame(() => {
        scrollRaf = 0;
        if (el !== this.transcript) return;
        if (this.pendingPrefix.length && el.scrollTop < 600) {
          this.#renderPrefixChunk(PREFIX_CHUNK_SIZE * 2);
        }
        if (this.atBottom()) this.drawJump(0); else this.drawJump();
      });
    }, { passive: true });
    return el;
  }

  /** 将当前正在显示的会话面板以 content-visibility:hidden 原地保活，切回时零重建瞬切。 */
  #stashCurrentSession() {
    if (!this.session || !this.meta || !this.transcript) return;
    this.#flushDraft();
    this.#flushPendingDeltas();
    this.#cancelPrefixRender();
    if (this.refTimer) {
      clearTimeout(this.refTimer);
      this.refTimer = 0;
    }
    const atBottom = this.atBottom();
    const scrollTop = this.transcript.scrollTop;
    const oldEl = this.transcript;
    oldEl.classList.remove("transcript");
    oldEl.classList.add("transcript-cached");
    oldEl.setAttribute("aria-hidden", "true");
    oldEl.tabIndex = -1;
    if (this.sessionCache.has(this.session)) {
      const prev = this.sessionCache.get(this.session);
      if (prev.el && prev.el !== oldEl) prev.el.remove();
      this.sessionCache.delete(this.session);
    }
    this.sessionCache.set(this.session, {
      el: oldEl,
      version: this.version,
      streamRev: this.streamRev,
      meta: this.meta,
      status: this.status,
      nodes: this.nodes,
      folded: this.folded,
      history: this.history,
      scrollTop,
      atBottom,
      unseen: this.unseen,
      pendingPrefix: this.pendingPrefix,
      avatarVersion: getAvatarVersion(),
      blank: this.el.classList.contains("blank"),
    });
    if (this.sessionCache.size > SESSION_CACHE_MAX) {
      const oldestKey = this.sessionCache.keys().next().value;
      const oldest = this.sessionCache.get(oldestKey);
      this.sessionCache.delete(oldestKey);
      oldest?.el?.remove();
    }
    this.transcript = null;
  }

  #activateFreshTranscript() {
    if (this.transcript) {
      this.transcript.replaceChildren();
      return;
    }
    const el = this.#createTranscriptEl();
    this.transcriptWrap.insertBefore(el, this.promptDock);
    this.transcript = el;
  }

  /** 从原地保活的隐藏面板瞬时切回目标会话：仅切 2 个 CSS 类，零 DOM 搬迁与布局重算。 */
  #restoreCachedSession(id, cached) {
    this.sessionCache.delete(id);
    this.#cancelPrefixRender();
    if (this.refTimer) {
      clearTimeout(this.refTimer);
      this.refTimer = 0;
    }
    this.dirty.clear();
    this.refQueue.clear();
    if (this.transcript && this.transcript !== cached.el) {
      this.transcript.remove();
    }
    this.transcript = cached.el;
    this.transcript.classList.remove("transcript-cached");
    this.transcript.classList.add("transcript");
    this.transcript.removeAttribute("aria-hidden");
    this.transcript.classList.toggle("hide-thinking", this.hideThinking);
    this.transcript.classList.toggle("hide-process", this.hideProcess);
    this.#syncProcessGroups(this.transcript);
    this.#commitState(reduceSnapshot(this.#stateSnapshot(), {
      meta: { ...cached.meta, id },
      version: cached.version,
      streamRev: cached.streamRev,
    }).state);
    this.meta = cached.meta;
    this.nodes = cached.nodes;
    this.folded = cached.folded;
    this.history = cached.history;
    this.refs = refsMapForRoot(this.#rootKey(cached.meta));
    this.pendingPrefix = cached.pendingPrefix ?? [];
    if (cached.avatarVersion !== getAvatarVersion()) {
      syncAvatarsIn(this.transcript);
    }
    this.el.classList.toggle("blank", cached.blank);
    if (cached.blank) this.refreshWelcome();
    if (cached.atBottom) {
      this.toBottom();
    } else {
      this.transcript.scrollTop = cached.scrollTop;
      this.drawJump(cached.unseen ?? 0);
    }
    this.showStatus(cached.status);
    this.refreshChat();
    this.drawQuickTools();
    this.resetInput(false);
    if (this.pendingPrefix.length) this.#schedulePrefixRender();
  }

  build() {
    this.head = h("div.welcome");
    this.hideThinking = Boolean(store("hideThinking"));
    this.hideProcess = Boolean(store("hideProcess"));
    this.dismissedSuggestions = null; // 仅关闭这一次的建议批次签名（或 "__pending__"）
    this.transcript = this.#createTranscriptEl();
    this.unseen = 0; // 往上翻看期间新来的条目数
    this.jump = h("button.jump", { type: "button", hidden: true, title: "回到最新（输入框里按 Ctrl+End）", onclick: () => this.toBottom() });
    this.promptDock = h("div.session-prompt-dock", { hidden: true, "aria-live": "polite" });
    this.suggestions = h("div.suggestions", { hidden: true });
    this.transcriptWrap = h("div.transcript-wrap", {}, this.transcript, this.promptDock, this.suggestions, this.jump);
    // 下载、预览按钮与 Markdown 图片灯箱随流式重排与面板切换复用：统一在 transcriptWrap 上代理点击
    this.transcriptWrap.addEventListener("click", (event) => {
      if (!this.transcript || !this.transcript.contains(event.target)) return;
      const preview = event.target.closest?.("[data-preview]");
      if (preview) {
        event.preventDefault();
        this.hooks.openViewer?.(preview.dataset.preview, this.session);
        return;
      }
      const folderTrigger = event.target.closest?.("[data-open-folder]");
      if (folderTrigger) {
        event.preventDefault();
        this.hooks.openFolder?.(folderTrigger.dataset.openFolder, this.session);
        return;
      }
      const trigger = event.target.closest?.("[data-download]");
      if (trigger) {
        event.preventDefault();
        downloadPath(this.session, trigger.dataset.download);
        return;
      }
      const localLink = event.target.closest?.(".body.markdown a[href]");
      if (localLink && localLinkCandidate(localLink.getAttribute("href") ?? "") !== null) {
        event.preventDefault();
        toast("工作区内未找到该文件", "warning");
        return;
      }
      const img = event.target.closest?.(".body.markdown img:not(.is-broken)");
      if (img && img.getAttribute("src") && !img.closest("a[href], button")) {
        event.preventDefault();
        openImageLightbox(img.src, {
          session: this.session,
          path: img.dataset.resolvedPath || "",
          onOpenFile: (p) => this.hooks.openViewer?.(p, this.session),
        });
      }
    });
    this._onSkinChange = () => this.drawSuggestions();
    this._pickedSuggestion = null;
    this._suggestKey = "";
    this._suggestDwellMs = 0;
    this._suggestVisibleAt = null;
    this._syncSuggestDwell = () => {
      const now = performance.now();
      const active = document.visibilityState === "visible" && (typeof document.hasFocus !== "function" || document.hasFocus()) && this.suggestions && !this.suggestions.hidden;
      if (active) {
        if (this._suggestVisibleAt == null) this._suggestVisibleAt = now;
      } else if (this._suggestVisibleAt != null) {
        this._suggestDwellMs += Math.max(0, now - this._suggestVisibleAt);
        this._suggestVisibleAt = null;
      }
    };
    window.addEventListener("xsgent:skin-change", this._onSkinChange);
    document.addEventListener("visibilitychange", this._syncSuggestDwell);
    window.addEventListener("focus", this._syncSuggestDwell);
    window.addEventListener("blur", this._syncSuggestDwell);
    this.processQuickBtn = h("button.icon-button.quick-toggle", {
      type: "button",
      onclick: () => this.setProcessHidden(!this.hideProcess),
    });
    this.suggestQuickBtn = h("button.icon-button.quick-toggle", {
      type: "button",
      onclick: (event) => this.openSuggestMenu(event.currentTarget),
    });
    this.composerQuickTools = h("div.composer-quick-tools", {}, this.processQuickBtn, this.suggestQuickBtn);
    this.goal = h("div.goal", { hidden: true });
    this.activity = h("div.activity", { role: "status", hidden: true });
    this.statusLabel = h("b.status-label");
    this.statusMeta = h("span.dim.status-meta");
    this.statusGlyph = null;
    this.statusGlyphKey = "";
    this.statusRowReady = false;
    this.slash = h("div.slash-menu", { role: "listbox", hidden: true });
    this.queueBar = h("div.queue-bar", { hidden: true, ariaLabel: "排队消息" });
    this.stagedArea = h("div.staged-area", { hidden: true, ariaLabel: "暂存区" });
    this.attachBar = h("div.attach-bar", { hidden: true, ariaLabel: "待发送附件" });
    this.fileInput = h("input", {
      type: "file",
      multiple: true,
      hidden: true,
      onchange: async () => {
        const files = [...(this.fileInput.files || [])];
        this.fileInput.value = "";
        await this.addFiles(files);
      },
    });
    this.prompt = h("textarea.prompt", { rows: 1, readOnly: true, placeholder: "正在打开会话…", "data-hint": "panel.chat", ariaLabel: "输入消息" });
    this.speech = new SpeechController({
      api,
      getSession: () => this.session,
      getDraft: () => this.prompt.value,
      getCursor: () => this.prompt.selectionStart ?? this.prompt.value.length,
      canRecord: () => this._speechOpening || !this.session || !this.meta ? "请先打开一个会话。" :
        this.meta.archived ? "会话已归档，请先恢复。" : "",
      // A temporary slash-menu draft might hide the user's original text.
      // Hold a manual preview instead of silently changing that command.
      canAutoInsert: () => !this.meta?.archived && !(this.prompt.value === "/" && this.beforeSlash),
      insert: (text, cursor) => this.insertSpeechText(text, cursor),
    });
    this.model = h("button.chip.model", { type: "button", title: "切换本会话的模型", ariaLabel: "切换模型", onclick: () => this.pick("/model ", this.model) });
    this.effort = h("button.chip.effort", { type: "button", title: "切换本会话的思考强度（/effort）", onclick: () => this.openEffortPopover(this.effort) });
    this.permission = h("button.chip", { type: "button", "aria-haspopup": "dialog", ariaExpanded: "false", onclick: () => this.openPermissionPopover(this.permission) });
    this.ctxMeter = h("button.ctx-meter", {
      type: "button",
      title: "当前上下文窗口占用，点击调整上下文长度",
      "aria-haspopup": "dialog",
      ariaExpanded: "false",
      onclick: () => this.openContextPopover(this.ctxMeter),
    });
    this.metrics = h("button.composer-metrics", {
      type: "button",
      title: "打开统计可视化面板",
      onclick: () => this.hooks.openMetrics?.(),
    });
    this.totalTimeText = h("span");
    this.totalTime = h("button.composer-elapsed", {
      type: "button",
      hidden: true,
      title: "本会话 Harness 主动运行总用时（不含审批与等待询问时间），点击打开统计面板",
      onclick: () => this.hooks.openMetrics?.(),
    }, icon("clock"), this.totalTimeText);
    this.freezeBtn = h("button.round.freeze-btn", {
      type: "button",
      hidden: true,
      title: "冰冻会话（暂停主代理、子代理与运行中子进程，保留现场状态）",
      ariaLabel: "冰冻会话",
      onclick: () => this.toggleFreeze(),
    }, icon("snowflake"));
    this.stop = h("button.round.stop", { type: "button", hidden: true, title: "停止（Ctrl+C）", ariaLabel: "停止当前回合", onclick: () => this.interrupt() }, icon("stop"));
    this.stage = h("button.stage-btn", { type: "button", hidden: true, title: "放入暂存区（Enter），本轮结束后自动发送", ariaLabel: "放入暂存区", onclick: () => this.submit("stage") }, icon("inbox"), h("span", {}, "暂存"));
    this.inject = h("button.primary.round.inject-btn", { type: "button", hidden: true, title: "直接插入当前回合（Ctrl+Enter）", ariaLabel: "直接插入当前回合", onclick: () => this.submit("inject") }, icon("up"));
    this.send = h("button.primary.round", { title: "发送（Enter）", ariaLabel: "发送" }, icon("up"));
    this.composerMetaBar = h("div.composer-meta-bar", {}, this.ctxMeter, this.metrics, h("span.spacer"), this.totalTime);
    this.composerFolded = false;
    this.composerFoldBtn = h("button.msg-fold-btn.composer-fold-btn", {
      type: "button",
      ariaExpanded: "true",
      onclick: () => {
        this.composerFolded = !this.composerFolded;
        this.prompt.classList.toggle("is-folded", this.composerFolded);
        this.resize();
      },
    }, "收起输入框");
    this.composerFoldRow = h("div.composer-fold-row", { hidden: true }, this.composerFoldBtn);
    this.promptMirror = h("div.prompt-mirror", { ariaHidden: "true" });
    this.promptWrap = h("div.prompt-wrap", {}, this.promptMirror, this.prompt);
    this.attachBtn = iconButton("paperclip", "添加文件或图片（也可直接粘贴或拖入）", () => this.fileInput.click(), "composer-attach-btn");
    this.slashBtn = iconButton("slash", "命令", () => this.toggleCommands(), "composer-slash-btn");
    this.mobileConfigOpen = false;
    const configId = `composer-config-${newRequestId()}`;
    this.mobileConfigLabel = h("span.composer-config-label", {}, "权限状态未知");
    this.mobileConfigBtn = h("button.icon-button.composer-mobile-config-btn", {
      type: "button",
      title: "模型、思考强度与权限设置",
      ariaLabel: "模型与权限设置（权限状态未知）",
      ariaExpanded: "false",
      "aria-controls": configId,
      onclick: () => {
        this.toggleMobileConfig();
        if (this.mobileConfigOpen) this.model.focus();
        else this.mobileConfigBtn.focus();
      },
    }, icon("settings"), this.mobileConfigLabel);
    this.mobileMetaDot = h("span.mobile-meta-dot", { ariaHidden: "true" });
    this.mobileMetaText = h("span.mobile-meta-text", {}, "统计");
    this.mobileMetaBtn = h("button.icon-button.composer-mobile-meta-btn", {
      type: "button",
      title: "查看会话用量、上下文与耗时",
      ariaLabel: "会话状态与用量信息",
      "aria-haspopup": "dialog",
      ariaExpanded: "false",
      onclick: () => this.openMobileMetaPopover(this.mobileMetaBtn),
    }, this.mobileMetaDot, this.mobileMetaText);
    this.composerBox = h("div.composer-box", {}, this.attachBar, this.composerFoldRow, this.speech.row, this.promptWrap, h("div.composer-bar", {},
      h("div.composer-config", { id: configId, role: "group", ariaLabel: "当前会话配置" },
        this.model, this.effort, this.permission),
      h("div.composer-actions", { role: "group", ariaLabel: "输入与运行操作" },
        this.slashBtn,
        this.composerQuickTools, this.attachBtn, this.mobileConfigBtn, this.mobileMetaBtn, this.speech.button,
        this.stage, this.inject, this.freezeBtn, this.stop, this.send)), this.fileInput);
    const form = h("form.composer", { onsubmit: (event) => { event.preventDefault(); this.submit("stage"); } }, this.composerMetaBar, this.composerBox);
    this.freezeBanner = h("div.freeze-banner", { hidden: true, role: "status" });
    this.setupBanner = h("div.model-setup-banner", { hidden: true, role: "status" });
    this.el = h("section.panel.chat", { ariaLabel: "对话" }, this.head, this.transcriptWrap, this.goal, this.activity, this.slash, this.queueBar, this.stagedArea, this.freezeBanner, this.setupBanner, form);
    this.drawQuickTools();
    this.prompt.addEventListener("input", () => { this.historyIndex = null; this.beforeSlash = ""; if (!this.prompt.value.trim()) this._pickedSuggestion = null; this.onEdited(); });
    this.prompt.addEventListener("scroll", () => { if (this.promptMirror) this.promptMirror.scrollTop = this.prompt.scrollTop; });
    this.prompt.addEventListener("blur", () => { if (document.hasFocus()) this.showMenu([]); }); // 点到别处就收起命令菜单
    this.prompt.addEventListener("paste", (event) => this.onPaste(event));
    this.composerBox.addEventListener("dragover", (event) => this.onDragOver(event));
    this.composerBox.addEventListener("dragleave", (event) => this.onDragLeave(event));
    this.composerBox.addEventListener("drop", (event) => this.onDrop(event));
    // 点菜单（含滚动条）和“/”按钮不抢走输入框的焦点
    for (const el of [this.slash, $("[aria-label=命令]", form)]) el.addEventListener("mousedown", (event) => event.preventDefault());
    this.prompt.addEventListener("keydown", (event) => this.onKey(event));
    this._compactMql = window.matchMedia("(max-width: 768px), (pointer: coarse)");
    this._onCompactChange = () => {
      if (!this._isCompactViewport()) {
        if (this._closeMobileMetaPopover) {
          this._closeMobileMetaPopover();
          (this.ctxMeter.hidden ? this.metrics : this.ctxMeter).focus();
        } else if (document.activeElement === this.mobileMetaBtn) {
          (this.ctxMeter.hidden ? this.metrics : this.ctxMeter).focus();
        }
        if (this.mobileConfigOpen) this.toggleMobileConfig(false);
        if (document.activeElement === this.mobileConfigBtn) this.model.focus();
      } else if (!this.mobileConfigOpen && [this.model, this.effort, this.permission].includes(document.activeElement)) {
        this.mobileConfigBtn.focus();
      }
      this.drawSend();
      this.resize();
    };
    this._compactMql.addEventListener("change", this._onCompactChange);
    this._onComposerResize = () => {
      this._closeMobileMetaPopover?.(true);
      this.resize();
    };
    window.addEventListener("resize", this._onComposerResize);
    this.composerBox.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !event.defaultPrevented && this.mobileConfigOpen) {
        this.toggleMobileConfig(false);
        this.mobileConfigBtn.focus();
        event.preventDefault();
      }
    });
  }

  // ---- 面板接口 ------------------------------------------------------------------

  /** 标题栏按钮：隐藏/显示运行过程（只看对话）以及折叠/展开思考过程。 */
  tools() {
    const processLabel = () => (this.hideProcess ? "显示运行过程" : "只看对话（隐藏运行过程，保留最终耗时与用量）");
    const processBtn = iconButton(this.hideProcess ? "chat" : "layers", processLabel(), () => {
      this.setProcessHidden(!this.hideProcess);
      processBtn.replaceChildren(icon(this.hideProcess ? "chat" : "layers"));
      processBtn.title = processBtn.ariaLabel = processLabel();
    });
    const label = () => (this.hideThinking ? "显示思考过程" : "折叠思考过程（只看回复）");
    const button = iconButton(this.hideThinking ? "eye" : "eyeOff", label(), () => {
      this.setThinkingHidden(!this.hideThinking);
      button.replaceChildren(icon(this.hideThinking ? "eye" : "eyeOff"));
      button.title = button.ariaLabel = label();
    });
    return [processBtn, button];
  }

  /** 隐藏/显示运行过程（折叠/展开内联过程摘要组），保留对话和最终总结耗时与用量。 */
  setProcessHidden(hidden) {
    const stick = this.transcript ? this.atBottom() : false;
    this.hideProcess = Boolean(hidden);
    store("hideProcess", this.hideProcess ? true : null);
    this.transcript?.classList.toggle("hide-process", this.hideProcess);
    this.#syncProcessGroups(this.transcript, { clearManual: true });
    this.drawQuickTools();
    if (stick) this.toBottom();
    this.hooks.changed?.(this, {});
  }

  /** 更新输入框上方的两个图标快捷开关（只看对话 / 预测下一问）。 */
  drawQuickTools() {
    if (this.processQuickBtn) {
      const hp = Boolean(this.hideProcess);
      const pTip = hp ? "过程已折叠 · 点击展开" : "过程已展开 · 点击折叠";
      this.processQuickBtn.className = "icon-button quick-toggle" + (hp ? " active" : "");
      this.processQuickBtn.removeAttribute("title");
      this.processQuickBtn.dataset.tip = pTip;
      this.processQuickBtn.setAttribute("aria-label", pTip);
      this.processQuickBtn.setAttribute("aria-pressed", String(hp));
      this.processQuickBtn.replaceChildren(icon(hp ? "foldAll" : "unfoldAll"));
    }
    if (this.suggestQuickBtn) {
      const st = this.suggestState();
      const active = st.enabled && !st.dismissed;
      const sTitle = !st.enabled
        ? (st.override === false ? "下一问建议：本会话已关闭（点击开启或调整）" : "下一问建议：已永久关闭（点击开启或调整）")
        : st.dismissed
          ? "下一问建议：本次已隐藏（点击重新显示或调整）"
          : "下一问建议：已开启（点击关闭或调整）";
      this.suggestQuickBtn.className = "icon-button quick-toggle" + (active ? " active" : " is-off");
      this.suggestQuickBtn.title = sTitle;
      this.suggestQuickBtn.setAttribute("aria-label", sTitle);
      this.suggestQuickBtn.setAttribute("aria-pressed", String(active));
      this.suggestQuickBtn.replaceChildren(icon("sparkles"));
    }
  }

  #createProcessGroup() {
    const dot = h("span.process-dot", { ariaHidden: "true", hidden: true });
    const summary = h("span.process-summary");
    const chevron = h("span.process-chevron", { ariaHidden: "true" }, "▸");
    const toggle = h("button.process-toggle", {
      type: "button",
      ariaExpanded: String(!this.hideProcess),
      onclick: (event) => {
        event.stopPropagation();
        const nextCollapsed = !group.classList.contains("collapsed");
        group.dataset.manual = nextCollapsed ? "closed" : "open";
        this.#applyGroupCollapsed(group);
      },
    }, chevron, dot, summary);
    const body = h("div.process-body");
    const group = h("div.process-group", {}, toggle, body);
    group._toggle = toggle;
    group._body = body;
    group._hasToolsOrThinking = false;
    this.#applyGroupCollapsed(group);
    return group;
  }

  #removeProcessGroup(group) {
    group?._toggle?.remove();
    group?.remove();
  }

  #syncProcessDock(group) {
    if (!group?.isConnected || !group._toggle) return;
    const prev = group.previousElementSibling;
    if (prev?.matches?.("article.assistant")) {
      const msgCol = prev.querySelector(".msg-col");
      if (msgCol) {
        let foot = msgCol.querySelector(":scope > .assistant-foot");
        if (!foot) {
          foot = h("div.assistant-foot");
          msgCol.append(foot);
        }
        if (group._toggle.parentElement !== foot) foot.append(group._toggle);
        group._toggle.classList.add("docked");
        group.classList.add("is-docked");
        return;
      }
    }
    if (group._toggle.parentElement !== group) group.prepend(group._toggle);
    group._toggle.classList.remove("docked");
    group.classList.remove("is-docked");
  }

  #syncAllProcessDocks(container) {
    if (!container) return;
    for (const group of container.querySelectorAll(":scope > .process-group")) {
      this.#syncProcessDock(group);
      this.#applyGroupCollapsed(group);
    }
  }

  #applyGroupCollapsed(group) {
    const manual = group.dataset.manual;
    const collapsed = manual === "open" ? false : manual === "closed" ? true : this.hideProcess;
    group.classList.toggle("collapsed", collapsed);
    const toggle = group._toggle;
    if (toggle) {
      toggle.setAttribute("aria-expanded", String(!collapsed));
      const next = group.nextElementSibling;
      const redundant = !group._hasToolsOrThinking
        && Boolean(next?.classList.contains("usage") && next?.classList.contains("is-final"))
        && collapsed;
      toggle.hidden = redundant;
    }
  }

  #syncProcessGroups(container, { clearManual = false } = {}) {
    if (!container) return;
    for (const group of container.querySelectorAll(":scope > .process-group")) {
      if (clearManual) delete group.dataset.manual;
      this.#syncProcessDock(group);
      this.#applyGroupCollapsed(group);
    }
  }

  #refreshProcessGroup(group) {
    if (!group) return;
    const body = group._body;
    if (!body) return;
    const items = [];
    for (const child of body.children) {
      const item = this.nodeItems.get(child);
      if (item) items.push(item);
    }
    const { text, isRunning, hasError, toolCount, thinkingCount } = summarizeProcessItems(items);
    group._hasToolsOrThinking = toolCount > 0 || thinkingCount > 0;
    group.classList.toggle("is-running", isRunning);
    group.classList.toggle("has-error", hasError);
    const toggle = group._toggle;
    const dot = toggle?.querySelector(".process-dot");
    const summary = toggle?.querySelector(".process-summary");
    if (dot) dot.hidden = !isRunning;
    if (summary) summary.textContent = text;
    if (toggle) {
      toggle.dataset.running = isRunning ? "1" : "";
      toggle.dataset.hasError = hasError ? "1" : "";
      toggle.title = isRunning ? "正在执行（点击展开或收起过程）" : "点击展开或收起运行过程";
    }
    this.#syncProcessDock(group);
    this.#applyGroupCollapsed(group);
  }

  #mergeAdjacentProcessGroups(group) {
    if (!group?.isConnected) return group;
    let target = group;
    const prev = target.previousElementSibling;
    if (prev?.classList.contains("process-group")) {
      if (prev._body && target._body) {
        prev._body.append(...target._body.childNodes);
        this.#removeProcessGroup(target);
        target = prev;
      }
    }
    const next = target.nextElementSibling;
    if (next?.classList.contains("process-group")) {
      if (target._body && next._body) {
        target._body.append(...next._body.childNodes);
        this.#removeProcessGroup(next);
      }
    }
    this.#refreshProcessGroup(target);
    return target;
  }

  /** 折叠/展开所有思考条目（💭），并记住选择。 */
  setThinkingHidden(hidden) {
    this.hideThinking = hidden;
    store("hideThinking", hidden ? true : null);
    this.transcript.classList.toggle("hide-thinking", hidden);
    this.hooks.changed?.(this, {});
  }

  /** 当前会话是否启用下一问建议。 */
  suggestState() {
    const s = this.meta?.suggest;
    const enabled = s ? Boolean(s.enabled) : true;
    const global = s ? Boolean(s.global) : true;
    const override = s?.override ?? null;
    const items = this.meta?.suggestions ?? [];
    const suggesting = Boolean(this.meta?.suggesting);
    const hasBatch = suggesting || items.length > 0;
    const dismissed = this.isSuggestionsDismissed();
    return { enabled, global, override, items, suggesting, hasBatch, dismissed };
  }

  isSuggestionsDismissed() {
    if (!this.dismissedSuggestions) return false;
    if (this.meta?.suggesting) return this.dismissedSuggestions === "__pending__";
    const items = this.meta?.suggestions ?? [];
    return items.length > 0 && this.dismissedSuggestions === JSON.stringify(items);
  }

  dismissSuggestionsOnce() {
    const items = this.meta?.suggestions ?? [];
    if (this.meta?.suggesting) this.dismissedSuggestions = "__pending__";
    else if (items.length) this.dismissedSuggestions = JSON.stringify(items);
    this.drawSuggestions();
    this.drawQuickTools();
    this.hooks.changed?.(this, {});
  }

  restoreSuggestionsOnce() {
    this.dismissedSuggestions = null;
    this.drawSuggestions();
    this.drawQuickTools();
    this.hooks.changed?.(this, {});
  }

  async setSuggestEnabled(scope, enabled) {
    if (!this.session) return;
    const reply = await attempt(api.call("session.suggest", { session: this.session, scope, enabled }));
    if (!reply) return;
    if (enabled !== false) this.dismissedSuggestions = null;
    if (scope === "global") {
      toast(enabled ? "已永久开启下一问建议（全局生效）" : "已永久关闭下一问建议（全局生效）");
    } else if (enabled === null) {
      toast("本会话下一问建议已恢复跟随全局设置");
    } else {
      toast(enabled ? "已为本会话开启下一问建议" : "已为本会话关闭下一问建议");
    }
    this.drawSuggestions();
    this.drawQuickTools();
    this.hooks.changed?.(this, {});
  }

  openSuggestDismissMenu(anchor) {
    openMenu(anchor, [
      { icon: "close", label: "仅关闭这一次", hint: "隐藏当前建议，下一轮回答后仍会生成", onclick: () => this.dismissSuggestionsOnce() },
      { icon: "eyeOff", label: "本会话关闭", hint: "当前会话不再生成和显示建议，可在顶栏重新打开", onclick: () => this.setSuggestEnabled("session", false) },
      { icon: "power", label: "永久关闭", hint: "全局关闭（所有会话生效，写入设置）", danger: true, onclick: () => this.setSuggestEnabled("global", false) },
    ]);
  }

  openSuggestMenu(anchor) {
    const st = this.suggestState();
    const items = [];
    if (st.dismissed && st.hasBatch) {
      items.push({ icon: "sparkles", label: "重新显示本次建议", hint: "恢复刚才隐藏的下一问建议", onclick: () => this.restoreSuggestionsOnce() });
      items.push(null);
    }
    if (st.enabled && st.hasBatch && !st.dismissed) {
      items.push({ icon: "close", label: "仅隐藏这一次", hint: "下一轮回答后仍会生成", onclick: () => this.dismissSuggestionsOnce() });
      items.push(null);
    }
    items.push(
      {
        icon: "sparkles",
        label: "本会话开启",
        hint: st.override === true ? "当前已为本会话单独开启" : "仅在当前会话启用",
        checked: st.override === true,
        onclick: () => this.setSuggestEnabled("session", true),
      },
      {
        icon: "eyeOff",
        label: "本会话关闭",
        hint: st.override === false ? "当前已为本会话单独关闭" : "仅停止当前会话的下一问建议",
        checked: st.override === false,
        onclick: () => this.setSuggestEnabled("session", false),
      },
      ...(st.override !== null ? [{
        icon: "refresh",
        label: `跟随全局（当前${st.global ? "开启" : "关闭"}）`,
        checked: false,
        onclick: () => this.setSuggestEnabled("session", null),
      }] : []),
      null,
      {
        icon: st.global ? "power" : "sparkles",
        label: st.global ? "永久关闭（全局）" : "永久开启（全局）",
        hint: st.global ? "所有会话不再生成，可在顶栏或设置里重新打开" : "所有未单独覆盖的会话恢复生成",
        danger: st.global,
        onclick: () => this.setSuggestEnabled("global", !st.global),
      },
    );
    openMenu(anchor, items);
  }

  drawSuggestions() {
    if (!this.suggestions || !this.meta) return;
    const { suggesting, suggestions: rawItems = [], suggestionItems = [] } = this.meta;
    const items = rawItems;
    if (this.meta.running) {
      this.dismissedSuggestions = null;
      this.suggestions.hidden = true;
      this.suggestions.replaceChildren();
      return;
    }
    if (!suggesting && items.length && this.dismissedSuggestions === "__pending__") {
      this.dismissedSuggestions = JSON.stringify(items);
    }
    const dismissed = this.isSuggestionsDismissed();
    const visible = (suggesting || items.length > 0) && !dismissed;
    this.suggestions.hidden = !visible;
    if (!visible) {
      this._syncSuggestDwell?.();
      this._suggestKey = "";
      this._suggestDwellMs = 0;
      this._suggestVisibleAt = null;
      this.suggestions.replaceChildren();
      return;
    }
    const isP5 = isCurrentComicVariant();
    const dirIcons = { execute: "⚡", deepen: "🧭", verify: "🛡", pivot: "🌀", expand: "✨" };
    const normalized = suggestionItems.length
      ? suggestionItems
      : items.map((text) => ({ text, direction: "", label: "" }));
    const plainTexts = normalized.map((entry) => entry.text);

    const closeBtn = h("button.icon-button.suggestions-close", {
      type: "button",
      title: "关闭下一问建议（仅一次 / 本会话 / 永久）",
      ariaLabel: "关闭下一问建议",
      onclick: (event) => {
        event.stopPropagation();
        this.openSuggestDismissMenu(event.currentTarget);
      },
    }, icon("close"));

    if (suggesting) {
      this.suggestions.classList.remove("is-structured");
      this.suggestions.replaceChildren(
        h("div.suggestions-head", {},
          h("span.dim.suggestions-status", {}, isP5 ? "★ 正在构思剧情分岔…" : "正在生成下一步建议…"),
          closeBtn)
      );
      return;
    }

    this.suggestions.classList.add("is-structured");
    const head = h("div.suggestions-head", {},
      h("span.suggestions-title", {}, isP5 ? "★ TAKE YOUR PICK · 剧情分岔" : "下一步建议"),
      closeBtn);
    const list = h("div.suggestions-list", {},
      ...normalized.map((entry, idx) => {
        const dir = entry.direction || "";
        const label = entry.label || "";
        const badgeText = isP5 && dir && dirIcons[dir] ? `${dirIcons[dir]} ${label}` : label;
        const children = [];
        if (badgeText) children.push(h("span.suggestion-dir", {}, badgeText));
        children.push(h("span.suggestion-text", {}, entry.text));
        return h("button.suggestion-chip", {
          type: "button",
          ...(dir ? { "data-dir": dir } : {}),
          onclick: () => {
            this._pickedSuggestion = { index: idx, direction: dir || "execute", text: entry.text };
            this.suggest(entry.text, plainTexts);
          },
        }, ...children);
      })
    );
    const nextKey = JSON.stringify(plainTexts);
    if (this._suggestKey !== nextKey) {
      this._suggestKey = nextKey;
      this._suggestDwellMs = 0;
      this._suggestVisibleAt = null;
      this._pickedSuggestion = null;
    }
    this.suggestions.replaceChildren(head, list);
    this._syncSuggestDwell?.();
  }

  title() {
    return this.meta ? `${this.meta.running ? "⟳ " : ""}${this.meta.title ?? "新会话"}` : "对话";
  }

  serialize() {
    return { session: this.session };
  }

  focus() {
    this.prompt.focus();
  }

  /** 把回答存成文件时用的名字：会话标题去掉文件名里不能有的字符。 */
  fileStem() {
    return (this.meta?.title ?? "").replace(/[\\/:*?"<>|\u0000-\u001f]/g, " ").trim().slice(0, 60) || "回答";
  }

  destroy() {
    ++this.openSeq; // invalidate all outstanding open/resync replies
    this.resyncing = null;
    this.speech?.destroy();
    this._closePermissionPopover?.();
    this._closeEffortPopover?.();
    this._closeContextPopover?.();
    this._closeMobileMetaPopover?.();
    if (this._onSkinChange) window.removeEventListener("xsgent:skin-change", this._onSkinChange);
    if (this._compactMql && this._onCompactChange) {
      this._compactMql.removeEventListener?.("change", this._onCompactChange);
      window.removeEventListener("resize", this._onComposerResize);
    }
      if (this._syncSuggestDwell) {
        document.removeEventListener("visibilitychange", this._syncSuggestDwell);
        window.removeEventListener("focus", this._syncSuggestDwell);
        window.removeEventListener("blur", this._syncSuggestDwell);
      }
    clearInterval(this.timer);
    clearTimeout(this.flushTimer);
    clearTimeout(this.draftTimer);
    clearTimeout(this.refTimer);
    this.#cancelPrefixRender();
    this.#flushDraft();
    for (const cached of this.sessionCache.values()) cached.el?.remove();
    this.sessionCache.clear();
    if (this.session && !this.hooks.shared(this)) api.call("session.close", { session: this.session }).catch(() => {});
    this.hooks.closed(this);
  }

  /** 针对本面板会话的操作。 */
  call(op, args = {}) {
    return api.call(op, { session: this.session, ...args });
  }

  /** 离开当前会话时带上 leave：页面上没有别的面板再看它，服务端就停止推送。 */
  leaving() {
    return this.session && !this.hooks.shared(this) ? { leave: this.session } : {};
  }

  // ---- 会话 ----------------------------------------------------------------------

  /** 打开会话；命中本地 DOM 缓存或悬停预取时 0ms 瞬切并后台校验版本号，未命中则常规加载。 */
  async open(id, fallback = "") {
    if (deletedSessions.has(id)) {
      toast("会话已删除", "warning");
      return;
    }
    this._closePermissionPopover?.();
    this._closeEffortPopover?.();
    this._closeContextPopover?.();
    this._closeMobileMetaPopover?.();
    const seq = ++this.openSeq;
    const previous = this.session;
    this._speechOpening = id !== previous;
    if (this._speechOpening) this.speech?.cancel();
    const leaveArgs = id && id !== previous ? this.leaving() : {};
    if (id) this.hooks.opening?.(this, id);

    try {
      // 快路径 1：本面板已渲染过的会话 DOM 缓存（切回旧会话 1–3ms 瞬切）
      if (id && id !== previous && this.sessionCache.has(id)) {
        const cached = this.sessionCache.get(id);
        this.#stashCurrentSession();
        this.#restoreCachedSession(id, cached);
        this.hooks.changed(this, {
          snapshot: { meta: cached.meta, status: cached.status, approvals: null, asks: null, subagents: null, metrics: null },
          previous,
          optimistic: true,
        });
        try {
          const reply = await api.call("session.open", {
            session: id,
            knownVersion: cached.version,
            ...leaveArgs,
          });
          if (!shouldAcceptOpenReply(this.openSeq, seq)) return;
          if (reply.unchanged) {
            this.applyUnchangedOpen(reply);
          } else {
            this.showSnapshot(reply, { previous: id, skipStash: true });
          }
        } catch (error) {
          if (!shouldAcceptOpenReply(this.openSeq, seq)) return;
          this.sessionCache.delete(id);
          prefetchCache.delete(id);
          await this.#handleOpenError(error, id, fallback, seq);
        }
        return;
      }

      // 快路径 2：悬停预取命中（无需等网络 RTT，首帧即绘出末尾窗口，同时后台订阅并校验版本）
      const prefetched = id && id !== previous ? prefetchCache.get(id) : null;
      if (prefetched && Array.isArray(prefetched.snapshot?.items)) {
        this.#stashCurrentSession();
        this.showSnapshot(prefetched.snapshot, { previous, skipStash: true });
        try {
          const reply = await api.call("session.open", {
            session: id,
            knownVersion: prefetched.snapshot.version,
            ...leaveArgs,
          });
          if (!shouldAcceptOpenReply(this.openSeq, seq)) return;
          if (reply.unchanged) {
            this.applyUnchangedOpen(reply);
          } else {
            this.showSnapshot(reply, { previous: id, skipStash: true });
          }
        } catch (error) {
          if (!shouldAcceptOpenReply(this.openSeq, seq)) return;
          prefetchCache.delete(id);
          await this.#handleOpenError(error, id, fallback, seq);
        }
        return;
      }

      // 常规路径：直接向服务端请求完整快照
      try {
        const snapshot = await api.call("session.open", { session: id, ...this.leaving() });
        if (!shouldAcceptOpenReply(this.openSeq, seq)) return;
        this.showSnapshot(snapshot);
      } catch (error) {
        if (!shouldAcceptOpenReply(this.openSeq, seq)) return;
        await this.#handleOpenError(error, id, fallback, seq);
      }
    } finally {
      if (shouldAcceptOpenReply(this.openSeq, seq)) {
        this._speechOpening = false;
        this.hooks.opening?.(this, "");
      }
    }
  }

  async #handleOpenError(error, id, fallback, seq) {
    if (error.extra?.remote) { // 远端会话：先连上它所在的机器
      const snapshot = await this.hooks.remote(this, error.extra);
      if (!shouldAcceptOpenReply(this.openSeq, seq)) return;
      if (snapshot) this.showSnapshot(snapshot);
      else if (!this.meta) this.open("");
      return;
    }
    toast(error.message, "error");
    if (id && !this.meta) this.open(fallback && fallback !== id ? fallback : ""); // 记住的会话已不存在
  }

  async newSession(cwd = "") {
    const seq = ++this.openSeq;
    this._speechOpening = true;
    this.speech?.cancel();
    try {
      const snapshot = await attempt(api.call("session.new", { cwd, session: this.session, ...this.leaving() }));
      if (snapshot && shouldAcceptOpenReply(this.openSeq, seq)) this.showSnapshot(snapshot, { listDirty: true });
    } finally {
      if (shouldAcceptOpenReply(this.openSeq, seq)) this._speechOpening = false;
    }
  }

  /** 服务端确认已缓存版本未变：仅同步元信息、活动状态与审批，不碰消息流 DOM。 */
  #stateSnapshot() {
    return {
      session: this.session,
      version: this.version,
      streamRev: this.streamRev,
      openSeq: this.openSeq,
      pendingSubmit: this.pendingSubmit,
      running: Boolean(this.meta?.running),
    };
  }

  #commitState(next) {
    if (this.session !== next.session) {
      this.speech?.cancel();
      this.toggleMobileConfig(false);
      this._closeMobileMetaPopover?.();
    }
    this.session = next.session;
    this.version = next.version;
    this.streamRev = next.streamRev;
    this.pendingSubmit = next.pendingSubmit;
  }

  applyUnchangedOpen(reply) {
    this.#commitState(reduceUnchangedOpen(this.#stateSnapshot(), reply));
    this.meta = reply.meta;
    this.showStatus(reply.status);
    this.refreshChat();
    this.hooks.changed(this, { snapshot: reply, previous: this.session, unchanged: true });
  }

  showSnapshot(snapshot, { previous = this.session, skipStash = false, listDirty = false } = {}) {
    // A reconnect/resync must preserve the live text and attachment draft,
    // including edits made inside the debounce window. Initial open has no
    // confirmed session and must not overwrite the saved draft.
    const preserveDraft = Boolean(this.meta && this.session === snapshot.meta?.id);
    if (preserveDraft) this.#flushDraft();
    if (this.session && snapshot.meta?.id !== this.session) {
      this._closePermissionPopover?.();
      this._closeEffortPopover?.();
      this._closeContextPopover?.();
    }
    if (!skipStash && this.session && this.session !== snapshot.meta.id && this.meta) {
      this.#stashCurrentSession();
    }
    const stale = this.sessionCache.get(snapshot.meta.id);
    if (stale) {
      stale.el?.remove();
      this.sessionCache.delete(snapshot.meta.id);
    }
    this.#activateFreshTranscript();
    const reduced = reduceSnapshot(this.#stateSnapshot(), snapshot, { previous });
    this.#commitState(reduced.state);
    this.meta = snapshot.meta;
    this.showTranscript(snapshot.items, { preserveDraft });
    this.showStatus(snapshot.status);
    this.refreshChat();
    this.hooks.changed(this, { snapshot, previous, listDirty });
  }

  async resyncStream() {
    if (!this.session) return;
    const request = { session: this.session, openSeq: this.openSeq };
    // A pending resync for a previous open generation cannot block the new one.
    if (this.resyncing?.session === request.session && this.resyncing.openSeq === request.openSeq) return;
    this.resyncing = request;
    try {
      const snapshot = await api.call("session.open", { session: request.session });
      if (shouldAcceptResyncSnapshot(this.#stateSnapshot(), request, snapshot)) {
        this.showSnapshot(snapshot, { previous: request.session, skipStash: true });
      }
    } catch {
      // 暂不可用时等待后续帧或连接恢复
    } finally {
      if (this.resyncing === request) this.resyncing = null;
    }
  }

  applyMeta(meta, finished) {
    const same = this.meta?.id === meta.id;
    if ((this.meta?.modelTarget ?? this.meta?.model) !== (meta.modelTarget ?? meta.model) || meta.archived) {
      this._closeEffortPopover?.();
      this._closeContextPopover?.();
    }
    this.meta = meta;
    this.refreshChat();
    if (same) this.refreshWelcome();
    if (finished) this.recheckRefs(); // 回合里新建的文件：之前提到时还不存在
    this.hooks.changed(this, { finished });
  }

  /** 服务端推来的本会话事件。 */
  handle(event) {
    const prevSession = this.session;
    const step = reduceStreamEvent(this.#stateSnapshot(), event);
    if (step.action === "drop_stale") return; // 丢弃重复/过期帧
    if (step.action === "resync") {
      this.resyncStream();
      return;
    }
    this.#commitState(step.state);
    if (step.invalidatePrefetch && prevSession) prefetchCache.delete(prevSession);
    const actions = {
      item: ({ item }) => this.upsertItem(item),
      delta: ({ id, text }) => this.appendDelta(id, text),
      status: ({ status }) => this.showStatus(status),
      meta: ({ meta }) => this.applyMeta(meta, step.finished),
      switch: ({ snapshot }) => this.showSnapshot(snapshot, { skipStash: true }),
      closed: ({ text }) => {
        toast(text, "warning");
        this.sessionCache.delete(prevSession);
        prefetchCache.delete(prevSession);
        this.meta = null;
        this.open("");
      },
    };
    actions[event.type]?.(event);
  }

  // ---- 消息流 --------------------------------------------------------------------

  atBottom() {
    const { transcript } = this;
    return transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 60;
  }

  keepBottom(change) {
    const stick = this.atBottom();
    const prevTop = stick ? 0 : this.transcript.scrollTop;
    change();
    if (stick) {
      this.transcript.scrollTop = this.transcript.scrollHeight;
    } else {
      this.transcript.scrollTop = prevTop;
    }
    return stick;
  }

  /** 往上翻看时显示“回到最新”（同 Claude Code）；unseen 给出时重设新内容计数。 */
  drawJump(unseen = this.unseen) {
    this.unseen = unseen;
    this.jump.hidden = this.atBottom();
    this.jump.textContent = `↓ 回到最新${this.unseen ? ` · ${this.unseen} 条新内容` : ""}`;
  }

  toBottom() {
    this.transcript.scrollTop = this.transcript.scrollHeight;
    this.drawJump(0);
  }

  #buildBatchFragment(items) {
    const frag = document.createDocumentFragment();
    let group = null;
    for (const item of items) {
      const node = itemNode(item, { chat: this, folded: this.folded });
      this.nodes.set(item.id, { item, node });
      this.nodeItems.set(node, item);
      this.#resolveLocalImages(node);
      this.#collectRefs(node);
      if (isProcessItem(item)) {
        if (!group) {
          group = this.#createProcessGroup();
          frag.append(group);
        }
        group._body.append(node);
      } else {
        if (group) {
          this.#refreshProcessGroup(group);
          group = null;
        }
        frag.append(node);
      }
    }
    if (group) this.#refreshProcessGroup(group);
    return frag;
  }

  #schedulePrefixRender() {
    if (this.prefixIdle || !this.pendingPrefix.length) return;
    const run = () => {
      this.prefixIdle = 0;
      if (!this.transcript || !this.pendingPrefix.length) return;
      this.#renderPrefixChunk(PREFIX_CHUNK_SIZE);
      if (this.pendingPrefix.length) this.#schedulePrefixRender();
    };
    if (typeof requestIdleCallback === "function") {
      this.prefixIdle = requestIdleCallback(run, { timeout: 1200 });
    } else {
      this.prefixIdle = setTimeout(run, 60);
    }
  }

  #renderPrefixChunk(count) {
    if (!this.pendingPrefix.length || !this.transcript) return;
    const take = Math.min(count, this.pendingPrefix.length);
    const slice = this.pendingPrefix.splice(this.pendingPrefix.length - take, take);
    const stick = this.atBottom();
    const prevHeight = stick ? 0 : this.transcript.scrollHeight;
    const prevTop = stick ? 0 : this.transcript.scrollTop;
    const frag = this.#buildBatchFragment(slice);
    const existingFirst = this.transcript.firstElementChild;
    const fragLast = frag.lastElementChild;
    if (existingFirst?.classList.contains("process-group") && fragLast?.classList.contains("process-group")) {
      const existingBody = existingFirst._body;
      const fragBody = fragLast._body;
      if (existingBody && fragBody) {
        existingBody.prepend(...fragBody.childNodes);
        this.#removeProcessGroup(fragLast);
        this.#refreshProcessGroup(existingFirst);
      }
    }
    this.transcript.prepend(frag);
    this.#syncAllProcessDocks(this.transcript);
    if (stick) {
      this.transcript.scrollTop = this.transcript.scrollHeight;
    } else {
      const delta = this.transcript.scrollHeight - prevHeight;
      if (delta > 0) this.transcript.scrollTop = prevTop + delta;
    }
    this.#scheduleLocateRefs();
  }

  flushPrefix() {
    this.#cancelPrefixRender();
    if (this.pendingPrefix.length) {
      this.#renderPrefixChunk(this.pendingPrefix.length);
    }
  }

  showTranscript(items, { preserveDraft = false } = {}) {
    this.#cancelPrefixRender();
    if (this.refTimer) {
      clearTimeout(this.refTimer);
      this.refTimer = 0;
    }
    this.nodes = new Map();
    this.folded = new Set();
    this.dirty.clear();
    this.refs = refsMapForRoot(this.#rootKey());
    this.refQueue.clear();
    this.pendingPrefix = [];
    this.history = items.filter((item) => item.kind === "user").map((item) => item.text);

    // 批量用 DocumentFragment 一次性挂载（1 次布局替代原先 140+ 次强制同步布局）；
    // 长会话先渲染末尾窗口保证首帧 < 5ms，其余历史在空闲帧无感向上补齐。
    let tail = items;
    if (items.length > TAIL_SYNC_COUNT + 6) {
      this.pendingPrefix = items.slice(0, items.length - TAIL_SYNC_COUNT);
      tail = items.slice(items.length - TAIL_SYNC_COUNT);
    }
    const frag = this.#buildBatchFragment(tail);
    this.transcript.replaceChildren(frag);
    this.#syncAllProcessDocks(this.transcript);
    this.refreshWelcome(items);
    this.toBottom();
    this.resetInput(false, preserveDraft);
    this.#scheduleLocateRefs();
    if (this.pendingPrefix.length) this.#schedulePrefixRender();
  }

  /** 还没有对话时显示引导页；一旦有了消息就让位给消息流。 */
  refreshWelcome(items = null) {
    const { meta } = this;
    const hasChat = items
      ? items.some((item) => item.kind === "user" || item.kind === "assistant")
      : (this.pendingPrefix.some((item) => item.kind === "user" || item.kind === "assistant")
        || [...this.nodes.values()].some(({ item }) => item.kind === "user" || item.kind === "assistant"));
    const blank = !hasChat;
    this.el.classList.toggle("blank", blank);
    if (!blank) {
      unmountWelcome(this.head);
      return;
    }
    if (!meta) return;
    renderWelcome(this.head, {
      meta,
      starters: STARTERS,
      onSuggest: (text, batch) => this.suggest(text, batch),
    });
  }

  upsertItem(item) {
    const existing = this.nodes.get(item.id);
    if (
      item?.kind === "tool"
      && item.status !== "running"
      && /^(write_file|edit_file|apply_patch|run_command|worktree_apply)$/.test(item.name ?? "")
    ) {
      this.hooks.diffDirty?.(this, item);
    }
    const stuck = this.keepBottom(() => {
      const node = itemNode(item, { chat: this, folded: this.folded });
      this.nodeItems.set(node, item);
      const nextIsProcess = isProcessItem(item);
      if (existing) {
        const oldNode = existing.node;
        const parent = oldNode.parentElement;
        const oldGroup = parent?.classList.contains("process-body") && parent.parentElement?.classList.contains("process-group")
          ? parent.parentElement
          : null;
        if (oldGroup && nextIsProcess) {
          oldNode.replaceWith(node);
          this.#refreshProcessGroup(oldGroup);
        } else if (oldGroup && !nextIsProcess) {
          const prevSib = oldNode.previousElementSibling;
          const nextSib = oldNode.nextElementSibling;
          oldNode.remove();
          if (!prevSib && !nextSib) {
            oldGroup._toggle?.remove();
            oldGroup.replaceWith(node);
          } else if (!nextSib) {
            oldGroup.after(node);
            this.#refreshProcessGroup(oldGroup);
          } else if (!prevSib) {
            oldGroup.before(node);
            this.#refreshProcessGroup(oldGroup);
          } else {
            const afterGroup = this.#createProcessGroup();
            const afterBody = afterGroup._body;
            let cursor = nextSib;
            while (cursor) {
              const following = cursor.nextElementSibling;
              afterBody.append(cursor);
              cursor = following;
            }
            oldGroup.after(node, afterGroup);
            this.#refreshProcessGroup(oldGroup);
            this.#refreshProcessGroup(afterGroup);
          }
          if (node.nextElementSibling?.classList.contains("process-group")) {
            this.#syncProcessDock(node.nextElementSibling);
            this.#applyGroupCollapsed(node.nextElementSibling);
          }
        } else if (!oldGroup && !nextIsProcess) {
          const sameChatBody = (item.kind === "assistant" || item.kind === "user")
            && existing.item.kind === item.kind
            && existing.item.text === item.text
            && existing.item.name === item.name
            && existing.item.at === item.at;
          if (sameChatBody) {
            const oldCol = $(".msg-col", oldNode);
            const newCol = $(".msg-col", node);
            const oldFoot = oldCol && ($(".assistant-foot", oldCol) || $(":scope > .actions", oldCol));
            const newFoot = newCol && ($(".assistant-foot", newCol) || $(":scope > .actions", newCol));
            if (oldFoot && newFoot) oldFoot.replaceWith(newFoot);
            else if (oldFoot && !newFoot) oldFoot.remove();
            else if (!oldFoot && newFoot && oldCol) oldCol.append(newFoot);
            this.nodeItems.set(oldNode, item);
            this.nodes.set(item.id, { item, node: oldNode });
            const nextGroup = oldNode.nextElementSibling;
            if (nextGroup?.classList.contains("process-group")) {
              this.#syncProcessDock(nextGroup);
              this.#applyGroupCollapsed(nextGroup);
            }
            return;
          }
          oldNode.replaceWith(node);
          const nextGroup = node.nextElementSibling;
          if (nextGroup?.classList.contains("process-group")) {
            this.#syncProcessDock(nextGroup);
            this.#applyGroupCollapsed(nextGroup);
          }
          const prevGroup = node.previousElementSibling;
          if (prevGroup?.classList.contains("process-group")) {
            this.#applyGroupCollapsed(prevGroup);
          }
        } else {
          const group = this.#createProcessGroup();
          group._body.append(node);
          oldNode.replaceWith(group);
          this.#mergeAdjacentProcessGroups(group);
        }
      } else if (nextIsProcess) {
        const last = this.transcript.lastElementChild;
        if (last?.classList.contains("process-group")) {
          last._body.append(node);
          this.#refreshProcessGroup(last);
        } else {
          const group = this.#createProcessGroup();
          group._body.append(node);
          this.transcript.append(group);
          this.#refreshProcessGroup(group);
        }
      } else {
        const prev = this.transcript.lastElementChild;
        this.transcript.append(node);
        if (prev?.classList.contains("process-group")) {
          this.#applyGroupCollapsed(prev);
        }
      }
      this.nodes.set(item.id, { item, node });
      // 工具刚把文件写出来：之前查过“不存在”的结论作废
      if (item.kind === "tool" && item.file && item.status === "success" && this.refs.get(item.file) === null) this.recheckRefs();
      else this.decorate(node);
    });
    if (item.kind === "user" || item.kind === "assistant") this.el.classList.remove("blank");
    if (!stuck && !existing) this.drawJump(this.unseen + 1);
  }

  appendDelta(id, text) {
    const entry = this.nodes.get(id);
    if (!entry) return;
    entry.item.text += text;
    this.dirty.add(id);
    // 流式输出按固定节奏整体重排，不跟着每个字刷新
    this.flushTimer ||= setTimeout(() => {
      this.flushTimer = 0;
      this.keepBottom(() => {
        for (const key of this.dirty) {
          const { item, node } = this.nodes.get(key);
          $(".body", node).innerHTML = markdown(item.text);
          syncMessageFold(node, item.text, item.kind === "user");
          this.decorate(node);
        }
        this.dirty.clear();
      });
    }, 90);
  }

  // ---- 提到的文件 ----------------------------------------------------------------

  #resolveLocalImages(node) {
    if (!this.session) return;
    for (const body of node.querySelectorAll(".body.markdown")) {
      bindLocalMarkdownImages(body, this.session);
    }
  }

  #collectRefs(node) {
    for (const el of node.querySelectorAll(".body.markdown code, .body.markdown a[href], .body.plain .at-ref, [data-ref-candidate]")) {
      if (el.dataset.ref || el.closest("pre")) continue;
      const candidate = refCandidate(el);
      if (!candidate) continue;
      const info = this.refs.get(candidate);
      if (info) markFileRef(el, info);
      else if (info === undefined) this.refQueue.add(candidate);
    }
  }

  #scheduleLocateRefs() {
    if (this.refQueue.size) this.refTimer ||= setTimeout(() => this.locateRefs(), 120);
  }

  /** 给消息里提到的工作区文件配查看与下载按钮，并解析 Markdown 本地图片。 */
  decorate(node) {
    this.#resolveLocalImages(node);
    this.#collectRefs(node);
    this.#scheduleLocateRefs();
  }

  /** 成批问服务端：这些写法里哪些是工作区里真实存在的文件或目录。 */
  async locateRefs() {
    this.refTimer = 0;
    const session = this.session;
    const refsMap = this.refs;
    const paths = [...this.refQueue].slice(0, 200);
    for (const path of paths) this.refQueue.delete(path);
    if (!paths.length || !session) return;
    const found = await api.call("files.locate", { session, paths }).catch(() => null);
    if (!found) return;
    for (const path of paths) refsMap.set(path, found[path] ?? null);
    if (session !== this.session) return; // 等结果时换了会话（已写入共享工作区缓存）
    for (const { node } of this.nodes.values()) this.#collectRefs(node);
    this.#scheduleLocateRefs();
  }

  /** 忘掉“不存在”的结论再查一遍：回合结束、工具写出新文件之后。 */
  recheckRefs() {
    for (const [path, info] of this.refs) if (!info) this.refs.delete(path);
    for (const { node } of this.nodes.values()) this.#collectRefs(node);
    this.#scheduleLocateRefs();
  }

  async fork(item) {
    this.speech?.cancel();
    const snapshot = await attempt(this.call("session.fork", { item, ...this.leaving() }));
    if (!snapshot) return;
    this.showSnapshot(snapshot, { listDirty: true });
    if (snapshot.draft) this.setPrompt(snapshot.draft);
    toast("已分支为新会话，原会话不受影响");
  }

  async rate(item, rating) {
    await attempt(this.call("session.feedback", { item, rating }));
  }

  // ---- 活动状态、目标与建议 ------------------------------------------------------

  showStatus(next) {
    this.status = next;
    this.statusAt = performance.now();
    this.#syncStatusTimer();
    this.drawStatus();
  }

  drawStatus() {
    const { status, activity } = this;
    activity.hidden = !status?.active;
    const liveRate = status?.active && !status?.waiting ? Number(status.rate || 0) : 0;
    this.hooks.liveRate?.(this, liveRate);
    this.drawMetrics(liveRate);
    this.drawTotalTime();
    this._refreshMobileMetaPopover?.();
    if (activity.hidden) return;
    const now = performance.now();
    const paused = Boolean(status.waiting || status.paused);
    const kind = paused ? "awaiting_approval" : status.kind || PHASE_KINDS[status.phase] || "thinking";
    const frame = Math.floor(now / 100);
    const passed = paused ? 0 : (now - this.statusAt) / 1000;
    activity.classList.toggle("waiting", paused);
    activity.dataset.kind = kind;
    const mode = paused || kind === "awaiting_approval" || kind === "idle" ? "static"
      : !UNICODE ? "ascii" : REDUCED.matches ? "static" : "css";
    if (!this.statusRowReady) {
      activity.replaceChildren(this.statusLabel, this.statusMeta);
      this.statusRowReady = true;
    }
    const glyphKey = `${kind}:${mode}`;
    if (glyphKey !== this.statusGlyphKey || !this.statusGlyph) {
      this.statusGlyphKey = glyphKey;
      this.statusGlyph?.remove();
      this.statusGlyph = buildGlyph(kind, mode);
      activity.prepend(this.statusGlyph);
    }
    if (this.statusGlyph.dataset.dynamic === "1") this.statusGlyph.textContent = SPINNER[frame % SPINNER.length];
    this.statusLabel.textContent = status.label ?? "";
    this.statusLabel.className = "status-label" + (!paused && kind === "thinking" ? " shimmer" : "");
    const step = Number(status.step ?? status.phase ?? 0);
    const turn = Number(status.turn ?? 0);
    const rate = Number(status.rate || 0);
    const isModel = kind === "thinking" || kind === "responding";
    const showTokens = isModel && (status.up || status.down);
    const parts = [formatElapsed(step + passed)];
    if (showTokens) parts.push(`↑ ${formatTokens(status.up ?? 0)} ↓ ${formatTokens(status.down ?? 0)}`);
    if (isModel && rate > 0) parts.push(`${rate >= 100 ? Math.round(rate) : rate.toFixed(1)} tok/s`);
    parts.push(`本轮 ${formatElapsed(turn + passed)}`);
    this.statusMeta.textContent = paused
      ? ` · 本轮 ${formatElapsed(turn)} · 等待确认（计时已暂停）`
      : ` ${parts.join(" · ")}`;
  }

  /** 是否有收起的工具详情或长提示（供全局 Ctrl+O 判断展开还是收起）。 */
  hasCollapsed() {
    if (this.pendingPrefix.some((item) => item.kind === "tool" && item.status !== "running")) return true;
    for (const { item, node } of this.nodes.values()) {
      if (item.kind === "tool" && item.status !== "running" && node._detailsOpen && !node._detailsOpen()) return true;
      if (item.kind === "system") {
        const details = node.matches?.("details") ? node : node.querySelector?.("details.system-card");
        if (details && !details.open) return true;
      }
    }
    return false;
  }

  /** Ctrl+O：一次展开或收起本面板的全部工具详情与长提示。 */
  setExpanded(expand) {
    this.flushPrefix();
    if (expand && this.transcript) {
      for (const group of this.transcript.querySelectorAll(":scope > .process-group.collapsed")) {
        group.dataset.manual = "open";
        this.#applyGroupCollapsed(group);
      }
    }
    for (const { item, node } of this.nodes.values()) {
      if (item.kind === "tool" && item.status !== "running") node._setDetailsOpen?.(expand, true);
      if (item.kind === "system") {
        const details = node.matches?.("details") ? node : node.querySelector?.("details.system-card");
        if (details) details.open = expand;
      }
    }
  }

  refreshChat() {
    const { goal, running, suggesting, suggestions: items } = this.meta;
    this.goal.hidden = !goal;
    if (goal) this.goal.replaceChildren(h("b", {}, `⊙ 目标（${goal.status}）`), h("span.dim", {}, ` ${goal.detail} · `), goal.text);
    const { model, effort, permission } = this.meta;
    const effortCurrent = effort?.current ?? "auto";
    const shownModel = effortCurrent !== "auto" && model.endsWith(` · ${effortCurrent}`)
      ? model.slice(0, -(effortCurrent.length + 3))
      : model;
    const visionHint = this.meta.vision === true ? "（支持识图）" : this.meta.vision === false ? "（不支持识图）" : "";
    this.model.title = `当前模型：${shownModel}${visionHint}（点击切换）`;
    this.model.setAttribute("aria-label", `切换模型（当前：${shownModel}）`);
    this.model.replaceChildren(
      ...[
        h("span.model-icon", { ariaHidden: "true" }, icon("sparkles")),
        this.meta.vision === true
          ? h("span.vision-dot", { title: "支持识图", ariaHidden: "true" }, icon("eye"))
          : null,
        h("span.chip-label", {}, shownModel),
        h("span.chip-chevron", { ariaHidden: "true" }, icon("chevron")),
      ].filter(Boolean),
    );
    this.effort.className = `chip effort${effortCurrent !== "auto" ? " active-effort" : ""}`;
    this.effort.title = `思考强度：${effort?.label ?? effortCurrent}（${effort?.override ? "本会话指定" : "跟随全局"}；点击切换或输入 /effort）`;
    this.effort.setAttribute("aria-label", `思考强度：${effort?.label ?? effortCurrent}`);
    this.effort.replaceChildren(
      icon("effort"),
      h("span.chip-label", {}, effortCurrent === "auto" ? "自动" : effortCurrent),
      h("span.chip-chevron", { ariaHidden: "true" }, icon("chevron")),
    );
    this.permission.className = `chip perm ${permission.level}`;
    const networkLabel = permissionNetworkLabel(permission);
    this.mobileConfigLabel.textContent = `${permission.label} · ${networkLabel}`;
    this.mobileConfigBtn.dataset.level = permission.level;
    this.mobileConfigBtn.title = `模型与权限设置（当前：${permission.label}；${networkLabel}）`;
    this.mobileConfigBtn.setAttribute("aria-label", this.mobileConfigBtn.title);
    this.permission.title = `读写权限：${permission.label}；${permission.networkSummary ?? networkLabel}（${keyLabel(state.keys.permission)} 快速切换）`;
    this.permission.setAttribute("aria-label", `读写权限：${permission.label}；${networkLabel}`);
    this.permission.replaceChildren(
      icon("shield"),
      h("span.chip-label", {}, `${permission.label} · ${networkLabel}`),
      h("span.chip-chevron", { ariaHidden: "true" }, icon("chevron")),
    );
    this.drawAttachments();
    this.drawContext();
    this.drawMetrics();
    this.drawTotalTime();
    this._refreshMobileMetaPopover?.();
    this.drawQueue();
    this.drawStaged();
    this.drawSend();
    this.drawSuggestions();
    this.drawSetupBanner();
    this.drawQuickTools();
    this._syncPermissionPopover?.();
  }

  /** 当前模型尚未配置 API key 时，在输入区上方给出一步直达配置引导条；配好后自动消失。 */
  drawSetupBanner() {
    if (!this.setupBanner) return;
    const unconfigured = this.meta?.modelConfigured === false;
    this.setupBanner.hidden = !unconfigured;
    if (!unconfigured) return;
    const modelName = this.meta?.model || "当前模型";
    const provider = this.meta?.modelProvider || "auto";
    this.setupBanner.replaceChildren(
      h("span.model-setup-text", {},
        h("span.model-setup-icon", { "aria-hidden": "true" }, "⚠"),
        h("span", {},
          h("strong.model-setup-model", {}, modelName),
          " 尚未配置 API Key，第一步请先配置基础模型与 API",
        ),
      ),
      h("button.model-setup-btn.primary", {
        type: "button",
        onclick: () => this.hooks.openSettings?.({ tab: "模型来源", expandProvider: provider }),
      }, "前往配置模型与 API →"),
    );
  }

  /** 输入区上下文窗口占用指示器（已用 / 上限 + 进度条），点击弹出上下文长度调节浮层。 */
  drawContext() {
    if (!this.ctxMeter) return;
    const ctx = this.meta?.context || {};
    const max = Number(ctx.max) || 0;
    const used = Math.max(0, Number(ctx.used) || 0);
    const ratio = max > 0 ? Math.min(1, used / max) : 0;
    const pct = Math.round(ratio * 100);
    const cls = ratio >= 0.85 ? "bad" : ratio >= 0.65 ? "warn" : "good";
    this.ctxMeter.hidden = max <= 0;
    this.ctxMeter.className = `ctx-meter ${cls}`;
    const prefix = ctx.estimated ? "≈" : "";
    this.ctxMeter.title = `上下文窗口：${prefix}${used.toLocaleString()} / ${max.toLocaleString()} tokens（${pct}%）${ctx.estimated ? " · 本地估算" : " · 服务端实测"}，点击调整上下文长度`;
    const fill = h("span.ctx-fill");
    fill.style.width = `${pct}%`;
    this.ctxMeter.replaceChildren(
      h("span.ctx-track", {}, fill),
      h("span.ctx-text", {}, `${ctx.label} (${pct}%)`),
    );
    if (this.mobileMetaBtn && this.mobileMetaDot && this.mobileMetaText) {
      this.mobileMetaBtn.dataset.level = cls;
      this.mobileMetaText.textContent = max > 0 ? `${pct}%` : "统计";
      this.mobileMetaBtn.setAttribute(
        "aria-label",
        max > 0 ? `会话状态与用量信息，上下文占用 ${pct}%` : "会话状态与用量信息",
      );
    }
  }

  /** 队列暂停栏：停止回合后保留排队消息，提供一键恢复发送或清空。 */
  drawQueue() {
    if (!this.queueBar) return;
    const items = this.meta?.queuedItems ?? [];
    const paused = Boolean(this.meta?.queuePaused);
    if (!items.length || !paused) {
      this.queueBar.hidden = true;
      this.queueBar.replaceChildren();
      return;
    }
    const preview = items[0].length > 60 ? `${items[0].slice(0, 60)}…` : items[0];
    this.queueBar.hidden = false;
    this.queueBar.replaceChildren(
      h("span.queue-label", {}, `已暂停 · 排队 ${items.length} 条`),
      h("span.dim.queue-preview", { title: items.join("\n") }, preview),
      h("span.spacer"),
      h("button.staged-link", { type: "button", onclick: () => this.resumeQueue() }, "恢复发送"),
      h("button.staged-link", { type: "button", onclick: () => this.clearQueue() }, "清空"),
    );
  }

  resumeQueue() {
    return attempt(this.call("queue.resume"));
  }

  clearQueue() {
    return attempt(this.call("queue.clear"));
  }

  /** 输入区右下角的轻量统计胶囊（速率、缓存命中、用量），点击打开右侧统计面板。 */
  drawMetrics(liveRate = 0) {
    if (!this.metrics || !this.meta) return;
    const m = this.meta.metrics ?? {};
    const rate = liveRate > 0 ? liveRate : Number(m.tokPerSec || 0);
    const cacheRate = m.cacheRate;
    const key = `${rate >= 100 ? Math.round(rate) : rate.toFixed(1)}|${cacheRate ?? ""}|${this.meta.usage ?? ""}`;
    if (key === this.metricsKey) return;
    this.metricsKey = key;
    const cacheCls = cacheRate === null || cacheRate === undefined ? "" : cacheRate >= 0.7 ? "good" : cacheRate >= 0.4 ? "warn" : "bad";
    const parts = [];
    if (rate > 0) parts.push(h("span.rate", {}, `${rate >= 100 ? Math.round(rate) : rate.toFixed(1)} tok/s`));
    if (cacheRate !== null && cacheRate !== undefined) parts.push(h("span.metric-extra." + cacheCls, {}, `缓存 ${Math.round(cacheRate * 100)}%`));
    parts.push(h("span.metric-extra", {}, `${this.meta.usage} tok`));
    this.metrics.replaceChildren(...parts);
  }

  /** 对话框右上角的本会话 Harness 主动运行总用时（排除审批与等待询问时间）。 */
  drawTotalTime() {
    if (!this.totalTime || !this.totalTimeText) return;
    const baseSec = Math.max(0, Number(this.meta?.activeSec || 0));
    const active = Boolean(this.status?.active);
    const paused = active && Boolean(this.status?.waiting || this.status?.paused);
    const passed = active && !paused ? Math.max(0, (performance.now() - this.statusAt) / 1000) : 0;
    const liveTurnSec = active ? Math.max(0, Number(this.status?.turn || 0) + passed) : 0;
    const totalSec = baseSec + liveTurnSec;
    const hidden = !active && totalSec < 0.05;
    const label = `总用时 ${formatElapsed(totalSec)}`;
    const running = active && !paused;
    const key = `${hidden ? "h" : "v"}|${running ? "r" : ""}|${paused ? "p" : ""}|${label}`;
    if (key === this.totalTimeKey) return;
    this.totalTimeKey = key;
    this.totalTime.hidden = hidden;
    this.totalTime.classList.toggle("is-running", running);
    this.totalTime.classList.toggle("is-paused", paused);
    this.totalTime.title = paused
      ? "本会话 Harness 主动运行总用时（等待确认中，计时已暂停），点击打开统计面板"
      : "本会话 Harness 主动运行总用时（不含审批与等待询问时间），点击打开统计面板";
    this.totalTimeText.textContent = label;
  }

  /** 暂存区：运行中发送的新消息先停在这里，本轮正常结束后自动按序提交；期间可编辑、删除或点 ↑ 直接插入。 */
  drawStaged() {
    if (!this.stagedArea) return;
    const items = this.meta?.staged ?? [];
    const running = Boolean(this.meta?.running);
    const archived = Boolean(this.meta?.archived);
    if (!items.length) {
      this.stagedKey = "";
      this.stagedArea.hidden = true;
      this.stagedArea.replaceChildren();
      return;
    }
    const key = JSON.stringify({ running, archived, items });
    if (key === this.stagedKey) return;
    this.stagedKey = key;
    this.stagedArea.hidden = false;
    const hint = items.some((item) => item.origin === "recovered")
      ? "已从中断恢复，请确认后手动发送或丢弃"
      : (running ? "本轮结束后自动发送 · 点 ↑ 立即插入" : "可编辑、删除或点 ↑ 立即发送");
    const header = h("div.staged-head", {},
      icon("inbox"),
      h("b", {}, "暂存区"),
      h("span.staged-count", {}, String(items.length)),
      h("span.dim.staged-hint", {}, hint),
      h("span.spacer"),
      items.length > 1 ? h("button.staged-link", { type: "button", title: "按顺序全部放回输入框", onclick: () => this.takeAllStaged() }, "全部放回") : null);
    const list = h("div.staged-list", {}, ...items.map((item) => {
      const injectTitle = running ? "直接插入当前回合（下一次模型请求前送达）" : "立即发送为新回合";
      const injectBtn = h("button.staged-inject", {
        type: "button",
        disabled: archived,
        title: injectTitle,
        ariaLabel: running ? "直接插入当前回合" : "发送",
        onclick: () => this.injectStaged(item.id),
      }, icon("up"));
      const names = item.attachmentNames || [];
      const allImages = Array.isArray(item.attachmentKinds) && item.attachmentKinds.length
        ? item.attachmentKinds.every((k) => k === "image")
        : names.length > 0 && names.every((n) => IMAGE_EXT_RE.test(n));
      const attTag = item.attachmentCount
        ? h("span.staged-att-tag", { title: names.join("、") }, `📎 ${item.attachmentCount} ${allImages ? "张图片" : "个附件"}`)
        : null;
      const recoveredBadge = item.origin === "recovered"
        ? h("span.staged-recovered-badge", { title: item.note || "已从中断恢复，请确认后发送或丢弃" }, "已从中断恢复")
        : null;
      return h("div.staged-item", { class: item.origin === "recovered" ? "is-recovered" : "" },
        h("div.staged-text", { title: item.text }, recoveredBadge, attTag, item.text),
        h("div.staged-actions", {},
          injectBtn,
          iconButton("edit", "放回输入框编辑或补充", () => this.takeStaged(item.id)),
          iconButton("close", "移出暂存区", () => this.removeStaged(item.id))));
    }));
    this.stagedArea.replaceChildren(header, list);
  }

  async injectStaged(id) {
    const result = await attempt(this.call("staged.inject", { id }));
    if (!result) return;
    this.toBottom();
    if (result.mode === "injected") toast("已加入直接插入，下一次模型请求前送达");
    else if (result.mode === "queued") toast("当前正在执行命令，已排队等待结束后执行");
  }

  async takeStaged(id) {
    const result = await attempt(this.call("staged.take", { id }));
    if (!result) return;
    this.restoreStagedAttachments(result.attachments);
    if (result.text) this.insertText(result.text);
  }

  async takeAllStaged() {
    const result = await attempt(this.call("staged.take_all"));
    if (!result) return;
    this.restoreStagedAttachments(result.attachments);
    if (result.text) this.insertText(result.text);
  }

  restoreStagedAttachments(list) {
    if (!Array.isArray(list) || !list.length) return;
    for (const att of list) {
      if (this.attachments.length >= MAX_ATTACHMENTS) break;
      if (att.dataUrl) {
        this.attachments.push({ ...att, kind: "image", id: `att_${++this.attachSeq}`, uploading: false });
      } else if (att.kind === "file" && att.uploadName) {
        this.attachments.push({ ...att, kind: "file", id: `att_${++this.attachSeq}`, uploading: false });
      }
    }
    this.drawAttachments();
    this.drawSend();
  }

  removeStaged(id) {
    return attempt(this.call("staged.remove", { id }));
  }

  // ---- 文件与图片附件（粘贴 / 拖拽 / 按钮选择） ----------------------------------

  addImageFiles(files) {
    return this.addFiles(files);
  }

  async addFiles(files) {
    if (!files?.length) return;
    const uploads = [];
    for (const file of files) {
      if (this.attachments.length >= MAX_ATTACHMENTS) {
        toast(`单条消息最多附带 ${MAX_ATTACHMENTS} 个附件`, "warning");
        break;
      }
      if (isImageFile(file)) {
        try {
          const item = await readImageFile(file);
          this.attachments.push({ ...item, id: `att_${++this.attachSeq}` });
        } catch (error) {
          toast(error.message || "添加图片失败", "error");
        }
        continue;
      }
      if (file.size > MAX_RAW_FILE_BYTES) {
        toast(`文件「${file.name || "文件"}」超过 50 MB 上限`, "error");
        continue;
      }
      if (!this.session) {
        toast("请先打开会话后再添加文件", "error");
        continue;
      }
      const id = `att_${++this.attachSeq}`;
      const pending = {
        id,
        kind: "file",
        name: file.name || "未命名文件",
        mediaType: file.type || "application/octet-stream",
        size: file.size || 0,
        uploading: true,
      };
      this.attachments.push(pending);
      uploads.push({ id, file, session: this.session });
    }
    this.drawAttachments();
    this.drawSend();

    if (!uploads.length) return;
    await Promise.all(uploads.map(async ({ id, file, session }) => {
      try {
        const url = `/api/chat-upload?session=${encodeURIComponent(session)}&name=${encodeURIComponent(file.name || "file")}`;
        const response = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": file.type || "application/octet-stream" },
          body: file,
        });
        const rawText = await response.text();
        let data = null;
        try { data = rawText ? JSON.parse(rawText) : null; } catch { /* ignore */ }
        if (!response.ok) {
          throw new Error(data?.error || data?.message || `上传失败（HTTP ${response.status}）`);
        }
        if (this.session !== session) return;
        const idx = this.attachments.findIndex((item) => item.id === id);
        if (idx < 0) return;
        if (data?.kind === "image" && data?.dataUrl) {
          this.attachments[idx] = {
            ...this.attachments[idx],
            ...data,
            id,
            kind: "image",
            name: data.name || file.name || "image.png",
            uploading: false,
          };
        } else {
          this.attachments[idx] = {
            ...this.attachments[idx],
            ...data,
            id,
            kind: "file",
            name: data?.name || file.name || "未命名文件",
            size: data?.size ?? file.size ?? 0,
            uploading: false,
          };
        }
      } catch (error) {
        if (this.session === session) {
          this.attachments = this.attachments.filter((item) => item.id !== id);
        }
        toast(error.message || `上传「${file.name || "文件"}」失败`, "error");
      } finally {
        if (this.session === session) {
          this.drawAttachments();
          this.drawSend();
        }
      }
    }));
  }

  removeAttachment(id) {
    this.attachments = this.attachments.filter((item) => item.id !== id);
    this.drawAttachments();
    this.drawSend();
  }

  drawAttachments() {
    if (!this.attachBar) return;
    if (!this.attachments.length) {
      this.attachBar.hidden = true;
      this.attachBar.replaceChildren();
      return;
    }
    this.attachBar.hidden = false;
    const chips = this.attachments.map((item) => {
      if (item.kind === "file") {
        const subParts = [item.uploading ? "上传中…" : formatSize(Number(item.size) || 0)];
        return h("div.attach-chip.attach-file" + (item.uploading ? ".uploading" : ""), {
          title: item.summary ? `${item.name} · ${item.summary}` : item.name,
        },
        h("span.attach-file-icon", { ariaHidden: "true" }, icon("file")),
        h("span.attach-file-meta", {},
          h("span.attach-name", {}, item.name),
          h("span.attach-sub", {},
            subParts.join(" · "),
            !item.uploading && item.inlineText ? h("span.attach-inline-badge", {}, "内联") : null)),
        h("button.attach-remove", {
          type: "button",
          title: "移除文件",
          ariaLabel: `移除 ${item.name}`,
          onclick: () => this.removeAttachment(item.id),
        }, icon("close")));
      }
      return h("div.attach-chip", { title: item.name },
        h("img.attach-thumb", {
          src: item.dataUrl,
          alt: item.name,
          onclick: () => openImageLightbox(item.dataUrl),
        }),
        h("span.attach-name", {}, item.name),
        h("button.attach-remove", {
          type: "button",
          title: "移除图片",
          ariaLabel: `移除 ${item.name}`,
          onclick: () => this.removeAttachment(item.id),
        }, icon("close")));
    });
    const hasImage = this.attachments.some((item) => item.kind !== "file" && item.dataUrl);
    const warn = hasImage && this.meta?.vision === false
      ? h("div.vision-warn", {}, "⚠ 当前模型不支持识图，发送时图片会降级为文字占位（可切换模型）")
      : null;
    this.attachBar.replaceChildren(...[h("div.attach-list", {}, ...chips), warn].filter(Boolean));
  }

  async onPaste(event) {
    const data = event.clipboardData;
    if (!data) return;
    const files = [];
    for (const item of data.items || []) {
      if (item.kind === "file") {
        const file = item.getAsFile();
        if (file) files.push(file);
      }
    }
    if (!files.length) {
      for (const file of data.files || []) {
        if (file) files.push(file);
      }
    }
    if (!files.length) return; // 纯文本粘贴走浏览器默认行为
    event.preventDefault();
    await this.addFiles(files);
  }

  onDragOver(event) {
    const types = [...(event.dataTransfer?.types || [])];
    if (!types.includes("Files")) return;
    event.preventDefault();
    this.composerBox.classList.add("drag-over");
  }

  onDragLeave(event) {
    if (event.currentTarget === this.composerBox && !this.composerBox.contains(event.relatedTarget)) {
      this.composerBox.classList.remove("drag-over");
    }
  }

  async onDrop(event) {
    this.composerBox.classList.remove("drag-over");
    const files = [...(event.dataTransfer?.files || [])];
    if (!files.length) return;
    event.preventDefault();
    await this.addFiles(files);
  }

  // ---- 输入框 --------------------------------------------------------------------

  /** 运行中且有输入时给出明确选项：暂存（Enter） / 直接插入（↑ / Ctrl+Enter） / 停止。 */
  drawSend() {
    const running = Boolean(this.meta?.running);
    const value = this.prompt.value.trim();
    const hasAttachments = this.attachments.length > 0;
    const uploading = this.attachments.some((item) => item.uploading);
    const empty = !value && !hasAttachments;
    const isSlash = value.startsWith("/") && !hasAttachments;
    const archived = Boolean(this.meta?.archived);
    const dual = running && !empty && !isSlash;
    const frozen = Boolean(this.meta?.frozen);
    this.stop.hidden = !running;
    this.el?.classList.toggle("is-frozen", frozen);
    if (this.freezeBtn) {
      this.freezeBtn.hidden = !running && !frozen;
      this.freezeBtn.classList.toggle("is-frozen", frozen);
      this.freezeBtn.setAttribute("aria-pressed", frozen ? "true" : "false");
      this.freezeBtn.title = frozen
        ? "解冻并恢复会话（主代理、子代理与子进程继续执行）"
        : "冰冻会话（暂停主代理、子代理与运行中子进程，保留现场状态）";
      this.freezeBtn.setAttribute("aria-label", frozen ? "解冻会话" : "冰冻会话");
    }
    if (this.freezeBanner) {
      this.freezeBanner.hidden = !frozen;
      if (frozen) {
        const parts = ["会话已冰冻（现场状态已保留）"];
        if (this.meta?.frozenChildren > 0) parts.push(`含 ${this.meta.frozenChildren} 个子代理`);
        if (this.meta?.trackedPids > 0) parts.push(`${this.meta.trackedPids} 个子进程已挂起`);
        if (this.meta?.freezeReason) parts.push(`原因：${this.meta.freezeReason}`);
        this.freezeBanner.replaceChildren(
          h("span.freeze-banner-left", {}, icon("snowflake"), h("span.freeze-banner-text", {}, parts.join(" · "))),
          h("button.primary.small.freeze-resume-btn", { type: "button", onclick: () => this.toggleFreeze() }, icon("play"), h("span", {}, "解冻继续")),
        );
      } else {
        this.freezeBanner.replaceChildren();
      }
    }
    this.stage.hidden = !dual;
    this.inject.hidden = !dual;
    this.send.hidden = running && (empty || dual);
    const sessionReady = Boolean(this.session && this.meta?.id === this.session);
    this.prompt.readOnly = archived || !sessionReady;
    if (archived && this.speech?.run) this.speech.cancel();
    const compact = this._isCompactViewport();
    this.prompt.placeholder = !sessionReady
      ? "正在打开会话…"
      : archived
      ? "会话已归档，请先恢复再运行"
      : running
        ? (compact ? (TOUCH.matches ? "继续输入（点击暂存或插入）" : "继续输入（Enter 暂存）") : "继续输入、粘贴文件或截图：Enter 暂存（本轮后自动发送）· Ctrl+Enter 直接插入")
        : (compact ? "输入消息，或 / 使用命令" : "描述任务、直接粘贴文件或截图，或输入 / 使用命令");
    const canResumeQueue = !running && empty && Boolean(this.meta?.queuePaused) && Boolean(this.meta?.queuedItems?.length);
    this.send.disabled = !sessionReady || archived || uploading || (empty && !canResumeQueue);
    this.send.title = uploading ? "正在上传附件，请稍候…" : canResumeQueue ? "恢复发送队列中的消息（Enter）" : "发送（Enter）";
    this.send.ariaLabel = uploading ? "正在上传附件" : canResumeQueue ? "恢复发送队列" : "发送";
    this.stage.disabled = !sessionReady || archived || uploading || empty;
    this.inject.disabled = !sessionReady || archived || uploading || empty;
  }

  /** 模型、思考强度菜单：候选与斜杠补全同源，选中即执行对应命令。 */
  async pick(line, anchor) {
    if (this.picking) return; // 连点时只开一个菜单
    this.picking = true;
    const items = await attempt(this.call("complete", { line }));
    this.picking = false;
    if (!items) return;
    if (!items.length) return toast("没有可选项");
    openMenu(anchor, items.map((item) => ({
      label: item.label, hint: item.text.replace(/（当前）$|^当前(模型|预设)$/, ""), checked: /（当前）$|^当前/.test(item.text), danger: item.value.endsWith("danger-full-access"),
      onclick: async () => {
        if (item.value.endsWith("danger-full-access") && !await confirmBox("完全访问会跳过沙箱与审批：助手可以不经确认修改任何文件、执行任何命令。\n仅在你信任的环境里使用。", "切换到完全访问")) return;
        await attempt(this.call("input", { text: item.value }));
        this.prompt.focus();
      },
    })));
  }

  /** 思考强度「油门指针仪表盘 + 分档滑块」弹层：与 /effort 补全同源，支持拖表盘/拖滑块/点档位。 */
  async openEffortPopover(anchor) {
    if (this._closeEffortPopover) {
      this._closeEffortPopover();
      return;
    }
    if (this.picking || !this.session || this.meta?.archived) return;
    const session = this.session;
    const openSeq = this.openSeq;
    const epoch = api.epoch;
    const model = this.meta?.modelTarget ?? this.meta?.model;
    const current = () => this.session === session && this.openSeq === openSeq &&
      api.epoch === epoch && (this.meta?.modelTarget ?? this.meta?.model) === model && !this.meta?.archived && anchor?.isConnected;
    this.picking = true;
    const rawItems = await attempt(this.call("complete", { line: "/effort ", session }));
    this.picking = false;
    if (!rawItems || !current()) return;
    if (!rawItems.length) return toast("没有可选项");
    if (!anchor?.isConnected) return;

    const EFFORT_META = {
      auto: { short: "自动", name: "自动档", desc: "由模型按任务复杂度自行分配思考深度" },
      off: { short: "关", name: "关闭思考", desc: "直接输出回答，最快响应、零推理开销" },
      minimal: { short: "微", name: "微弱推理", desc: "极轻快思，适合简单问答与小改动" },
      low: { short: "低", name: "低强度", desc: "快速梳理要点，兼顾响应速度与准确度" },
      medium: { short: "中", name: "中等深度", desc: "日常编码与分析的均衡主力档" },
      high: { short: "高", name: "高强度", desc: "多步深入推演，攻克复杂架构与排错" },
      xhigh: { short: "极高", name: "极限全开", desc: "拉满思考预算，应对最棘手的硬核难题" },
    };
    const CANONICAL = ["auto", "off", "minimal", "low", "medium", "high", "xhigh"];

    let defaultItem = null;
    const stops = [];
    for (const item of rawItems) {
      const key = String(item.value || "").replace(/^\/effort\s+/, "").trim().toLowerCase();
      if (!key) continue;
      if (key === "default") {
        defaultItem = item;
        continue;
      }
      const meta = EFFORT_META[key] ?? { short: key, name: item.label || key, desc: item.text || "" };
      stops.push({
        key,
        value: item.value,
        short: meta.short,
        name: meta.name,
        desc: meta.desc,
        checked: /（当前）$|^当前/.test(item.text || ""),
      });
    }
    stops.sort((a, b) => {
      const ia = CANONICAL.indexOf(a.key);
      const ib = CANONICAL.indexOf(b.key);
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    });
    if (!stops.length) return this.pick("/effort ", anchor);

    const currentKey = String(this.meta?.effort?.current ?? "auto").toLowerCase();
    let activeIdx = Math.max(0, stops.findIndex((s) => s.key === currentKey || s.checked));
    let committedIdx = activeIdx;
    let closed = false;
    let busy = false;

    const NS = "http://www.w3.org/2000/svg";
    const svgEl = (tag, attrs = {}, ...children) => {
      const el = document.createElementNS(NS, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
      el.append(...children);
      return el;
    };

    const cx = 120;
    const cy = 106;
    const r = 82;
    const arcLen = Math.PI * r;
    const gradId = `effort-arc-grad-${Math.random().toString(36).slice(2, 8)}`;

    const defs = svgEl("defs", {},
      svgEl("linearGradient", { id: gradId, x1: "0%", y1: "100%", x2: "100%", y2: "0%" },
        svgEl("stop", { offset: "0%", "stop-color": "var(--blue)" }),
        svgEl("stop", { offset: "45%", "stop-color": "var(--primary)" }),
        svgEl("stop", { offset: "78%", "stop-color": "var(--accent)" }),
        svgEl("stop", { offset: "100%", "stop-color": "var(--red)" }),
      ),
    );

    const arcPathD = `M ${cx - r} ${cy} A ${r} ${r} 0 0 1 ${cx + r} ${cy}`;
    const trackArc = svgEl("path", {
      class: "effort-gauge-track",
      d: arcPathD,
      fill: "none",
      "stroke-width": "10",
      "stroke-linecap": "round",
    });
    const activeArc = svgEl("path", {
      class: "effort-gauge-fill",
      d: arcPathD,
      fill: "none",
      stroke: `url(#${gradId})`,
      "stroke-width": "10",
      "stroke-linecap": "round",
      "stroke-dasharray": arcLen.toFixed(2),
      "stroke-dashoffset": arcLen.toFixed(2),
    });

    const tickGroup = svgEl("g", { class: "effort-gauge-ticks" });
    const tickNodes = stops.map((stop, idx) => {
      const ratio = stops.length > 1 ? idx / (stops.length - 1) : 1;
      const rad = Math.PI - ratio * Math.PI; // PI (left) -> 0 (right)
      const isHot = stop.key === "xhigh" || (stop.key === "high" && stops.length <= 5);
      const x1 = cx + Math.cos(rad) * (r - 13);
      const y1 = cy - Math.sin(rad) * (r - 13);
      const x2 = cx + Math.cos(rad) * (r - 20);
      const y2 = cy - Math.sin(rad) * (r - 20);
      const line = svgEl("line", {
        class: "effort-tick" + (isHot ? " is-hot" : ""),
        x1: x1.toFixed(1),
        y1: y1.toFixed(1),
        x2: x2.toFixed(1),
        y2: y2.toFixed(1),
      });
      const hitX = cx + Math.cos(rad) * r;
      const hitY = cy - Math.sin(rad) * r;
      const hit = svgEl("circle", {
        class: "effort-tick-hit",
        cx: hitX.toFixed(1),
        cy: hitY.toFixed(1),
        r: "12",
      });
      hit.addEventListener("click", (e) => {
        e.stopPropagation();
        setPreview(idx, false);
        void commitIdx(idx);
      });
      tickGroup.append(line, hit);
      return line;
    });

    // 油门指针（默认竖直向上指向 12 点，绕中心 (120, 106) 旋转 -90deg ~ +90deg）
    const needleGroup = svgEl("g", {
      class: "effort-needle",
      style: `transform-origin: ${cx}px ${cy}px;`,
    },
      svgEl("polygon", {
        class: "effort-needle-blade",
        points: `${cx - 3.6},${cy + 4} ${cx + 3.6},${cy + 4} ${cx + 1},${cy - 68} ${cx - 1},${cy - 68}`,
      }),
      svgEl("circle", { class: "effort-needle-hub", cx, cy, r: "8" }),
      svgEl("circle", { class: "effort-needle-core", cx, cy, r: "3.2" }),
    );

    const svg = svgEl("svg", {
      class: "effort-gauge-svg",
      viewBox: "0 0 240 124",
      role: "img",
      "aria-label": "思考强度油门表盘",
    }, defs, trackArc, activeArc, tickGroup, needleGroup);

    const readoutName = h("span.effort-readout-name");
    const readoutCode = h("code.effort-readout-code");
    const readoutDesc = h("div.effort-readout-desc");

    const slider = h("input.effort-slider", {
      type: "range",
      min: "0",
      max: String(Math.max(0, stops.length - 1)),
      step: "1",
      value: String(activeIdx),
      ariaLabel: "思考强度滑块",
    });

    const stopButtons = stops.map((stop, idx) => h("button.effort-stop-btn" + (stop.key === "xhigh" ? ".is-hot" : ""), {
      type: "button",
      onclick: () => {
        setPreview(idx, false);
        void commitIdx(idx);
      },
    }, stop.short));

    const setPreview = (idx, scrubbing = false) => {
      const clamped = Math.max(0, Math.min(stops.length - 1, Math.round(idx)));
      activeIdx = clamped;
      const stop = stops[clamped];
      const ratio = stops.length > 1 ? clamped / (stops.length - 1) : 1;
      const deg = -90 + ratio * 180;
      const hot = stop.key === "xhigh" || stop.key === "high";
      needleGroup.classList.toggle("is-scrubbing", scrubbing);
      needleGroup.style.transform = `rotate(${deg.toFixed(1)}deg)`;
      activeArc.style.strokeDashoffset = (arcLen * (1 - Math.max(0.03, ratio))).toFixed(2);
      pop.classList.toggle("is-high", stop.key === "high");
      pop.classList.toggle("is-max", stop.key === "xhigh");
      readoutName.textContent = stop.name;
      readoutCode.textContent = stop.key;
      readoutDesc.textContent = stop.desc;
      slider.value = String(clamped);
      slider.style.setProperty("--effort-pct", `${(ratio * 100).toFixed(1)}%`);
      stopButtons.forEach((btn, i) => {
        btn.classList.toggle("is-active", i === clamped);
        btn.setAttribute("aria-pressed", String(i === clamped));
      });
      tickNodes.forEach((line, i) => {
        line.classList.toggle("is-lit", i <= clamped);
        line.classList.toggle("is-current", i === clamped);
      });
      void hot;
    };

    const commitIdx = async (idx) => {
      const target = stops[idx];
      if (!target || busy || closed || !current()) return;
      if (idx === committedIdx && !this.meta?.effort?.override && target.key === currentKey) return;
      busy = true;
      pop.setAttribute("aria-busy", "true");
      const ok = await attempt(this.call("input", { text: target.value, session }));
      busy = false;
      if (closed || !current()) return;
      pop.removeAttribute("aria-busy");
      if (ok !== undefined) committedIdx = idx;
      setPreview(committedIdx, false);
    };

    slider.addEventListener("input", () => setPreview(Number(slider.value), true));
    slider.addEventListener("change", () => {
      const idx = Number(slider.value);
      setPreview(idx, false);
      void commitIdx(idx);
    });

    // 支持直接在仪表盘圆弧上按住拖动旋转油门指针
    const idxFromPointer = (event) => {
      const rect = svg.getBoundingClientRect();
      const px = ((event.clientX - rect.left) / rect.width) * 240;
      const py = ((event.clientY - rect.top) / rect.height) * 124;
      const dx = px - cx;
      const dy = Math.max(0, cy - py);
      const angle = Math.atan2(dy, dx); // PI (left) -> 0 (right)
      const ratio = Math.max(0, Math.min(1, 1 - angle / Math.PI));
      return Math.round(ratio * (stops.length - 1));
    };
    svg.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || event.target?.classList?.contains("effort-tick-hit")) return;
      event.preventDefault();
      svg.setPointerCapture?.(event.pointerId);
      setPreview(idxFromPointer(event), true);
      const onMove = (move) => setPreview(idxFromPointer(move), true);
      const finish = (up) => {
        svg.removeEventListener("pointermove", onMove);
        svg.removeEventListener("pointerup", finish);
        svg.removeEventListener("pointercancel", finish);
        if (up.type === "pointercancel") {
          setPreview(committedIdx, false);
          return;
        }
        const idx = idxFromPointer(up);
        setPreview(idx, false);
        void commitIdx(idx);
      };
      svg.addEventListener("pointermove", onMove);
      svg.addEventListener("pointerup", finish);
      svg.addEventListener("pointercancel", finish);
    });

    const resetBtn = defaultItem
      ? h("button.effort-reset-btn", {
          type: "button",
          title: defaultItem.text || "恢复全局默认",
          onclick: async () => {
            if (busy || closed || !current()) return;
            busy = true;
            pop.setAttribute("aria-busy", "true");
            const result = await attempt(this.call("input", { text: defaultItem.value, session }));
            busy = false;
            if (closed || !current()) return;
            pop.removeAttribute("aria-busy");
            if (result !== undefined) {
              close();
              this.prompt.focus();
            }
          },
        }, "恢复默认")
      : null;

    const pop = h("div.effort-popover", { role: "dialog", ariaLabel: "思考强度调节" },
      h("div.effort-pop-head", {},
        h("span.effort-pop-title", {}, "思考强度"),
        h("div.effort-pop-actions", {},
          resetBtn,
          h("button.icon-button.perm-pop-close", { type: "button", ariaLabel: "关闭", onclick: () => close() }, icon("close")),
        ),
      ),
      h("div.effort-gauge-wrap", {},
        svg,
        h("div.effort-readout", {},
          h("div.effort-readout-top", {}, readoutName, readoutCode),
          readoutDesc,
        ),
      ),
      h("div.effort-slider-wrap", {},
        slider,
        h("div.effort-stops", { style: `grid-template-columns: repeat(${stops.length}, minmax(0, 1fr))` }, ...stopButtons),
      ),
    );

    const position = () => {
      const rect = anchor.getBoundingClientRect();
      const pad = 10;
      const w = Math.min(316, window.innerWidth - pad * 2);
      pop.style.width = `${w}px`;
      const left = Math.max(pad, Math.min(rect.left - 36, window.innerWidth - w - pad));
      pop.style.left = `${left}px`;
      const hEst = pop.offsetHeight || 242;
      const top = rect.top - hEst - 8 >= pad ? rect.top - hEst - 8 : Math.max(pad, window.innerHeight - hEst - pad);
      pop.style.top = `${top}px`;
    };

    const onDocDown = (event) => {
      if (!pop.contains(event.target) && !anchor.contains(event.target)) close();
    };
    const onKey = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopImmediatePropagation();
        close();
        anchor.focus();
      }
    };
    const close = () => {
      if (closed) return;
      closed = true;
      pop.remove();
      document.removeEventListener("pointerdown", onDocDown, true);
      window.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", position);
      anchor.setAttribute("aria-expanded", "false");
      if (this._closeEffortPopover === close) this._closeEffortPopover = null;
    };

    const initialIdx = activeIdx;
    this._closeEffortPopover = close;
    document.body.append(pop);
    // 先把指针放在 0 位，下一帧再回弹扫到当前档位，开表盘有点火拉针质感
    setPreview(0, true);
    position();
    requestAnimationFrame(() => {
      if (!closed) setPreview(initialIdx, false);
    });
    anchor.setAttribute("aria-expanded", "true");
    document.addEventListener("pointerdown", onDocDown, true);
    window.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", position);
    slider.focus({ preventScroll: true });
  }

  /** 上下文窗口长度快速调节弹层：直接修改当前模型路由的 window_tokens 并落盘，同时保留高级设置与统计入口。 */
  async openContextPopover(anchor) {
    if (this._closeContextPopover) {
      this._closeContextPopover();
      return;
    }
    if (this.picking || !this.session || this.meta?.archived) return;
    const session = this.session;
    const openSeq = this.openSeq;
    const epoch = api.epoch;
    const model = this.meta?.modelTarget ?? this.meta?.model;
    const current = () => this.session === session && this.openSeq === openSeq &&
      api.epoch === epoch && (this.meta?.modelTarget ?? this.meta?.model) === model && !this.meta?.archived && anchor?.isConnected &&
      (anchor !== this.mobileMetaBtn || this._isCompactViewport());
    this.picking = true;
    const data = await attempt(api.call("settings.get", { session }));
    this.picking = false;
    if (!data?.settingsRevision || !current()) return;

    const providers = Array.isArray(data.providers) ? data.providers : [];
    // The raw model route is authoritative; the display string can contain a
    // user-defined label or an effort suffix and is not a settings key.
    const activeModel = String(this.meta?.modelTarget || data.model || "").trim();
    const route = resolveContextProfileRoute(activeModel, providers);
    const profiles = data.modelContextProfiles && typeof data.modelContextProfiles === "object" && !Array.isArray(data.modelContextProfiles)
      ? structuredClone(data.modelContextProfiles)
      : {};
    let revision = data.settingsRevision;
    let currentProfile = route ? effectiveContextProfile(profiles, route) : null;
    let closed = false;
    let busy = false;

    const PRESETS = [
      { label: "32K", tokens: 32_000 },
      { label: "64K", tokens: 64_000 },
      { label: "128K", tokens: 128_000 },
      { label: "200K", tokens: 200_000 },
      { label: "256K", tokens: 256_000 },
      { label: "1M", tokens: 1_000_000 },
    ];
    const fmtTok = (n) => {
      if (!Number.isFinite(n) || n <= 0) return "默认";
      if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n % 1_000_000 === 0 ? 0 : 1)}M`;
      if (n >= 1_000) return `${Math.round(n / 1_000)}K`;
      return String(n);
    };

    const ctx = this.meta?.context || {};
    const used = Math.max(0, Number(ctx.used) || 0);
    const max = Number(ctx.max) || 0;
    const pct = max > 0 ? Math.round(Math.min(1, used / max) * 100) : 0;

    const errorEl = h("div.ctx-pop-error", { hidden: true, role: "status" });
    const input = h("input.ctx-pop-input", {
      type: "text",
      inputmode: "numeric",
      autocomplete: "off",
      value: currentProfile?.window_tokens != null ? String(currentProfile.window_tokens) : "",
      placeholder: `留空跟随默认（当前 ${fmtTok(max)}）`,
      ariaLabel: "上下文窗口上限（Tokens）",
    });

    const syncPresetState = (val) => {
      const parsed = parseProfileWindow(val);
      const isValidCustom = typeof parsed === "number" && Number.isInteger(parsed) && parsed >= 4096;
      for (const { btn, tokens } of presetNodes) {
        const active = tokens === null ? (val.trim() === "") : (isValidCustom && parsed === tokens);
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", String(active));
      }
      if (val.trim() !== "" && !isValidCustom) {
        errorEl.hidden = false;
        errorEl.textContent = "请输入不少于 4096 的整数（Tokens）";
      } else {
        errorEl.hidden = true;
        errorEl.textContent = "";
      }
    };

    const saveWindow = async (rawValue) => {
      if (busy || closed || !current()) return;
      if (!revision) return toast("设置版本已失效，请重新打开后核对", "warning");
      if (!route) return toast("当前未选定模型，无法设置上下文窗口", "warning");
      const trimmed = String(rawValue ?? "").trim();
      const parsed = trimmed === "" ? null : parseProfileWindow(trimmed);
      if (trimmed !== "" && (typeof parsed !== "number" || !Number.isInteger(parsed) || parsed < 4096)) {
        errorEl.hidden = false;
        errorEl.textContent = "请输入不少于 4096 的整数（Tokens）";
        input.focus();
        return;
      }
      const nextEntry = (parsed !== null || currentProfile?.ratios != null)
        ? { window_tokens: parsed, ratios: currentProfile?.ratios ?? null }
        : null;
      const nextProfiles = editContextProfile(profiles, route, nextEntry, providers);
      busy = true;
      pop.setAttribute("aria-busy", "true");
      const operationId = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
      const reply = await attempt(api.call("settings.save", {
        modelContextProfiles: nextProfiles,
        expectedRevision: revision,
        operationId,
      }));
      busy = false;
      if (closed || !current()) return;
      pop.removeAttribute("aria-busy");
      if (!reply?.settingsRevision || reply.operationId !== operationId) {
        revision = "";
        return toast("设置保存未确认，请重新打开核对", "warning");
      }
      revision = reply.settingsRevision;
      Object.keys(profiles).forEach((k) => delete profiles[k]);
      Object.assign(profiles, nextProfiles);
      currentProfile = nextEntry;
      toast(parsed ? `已保存配置上限 ${fmtTok(parsed)}（${parsed.toLocaleString()} tokens），实际窗口受模型能力限制` : "上下文窗口已恢复跟随默认");
      close();
    };

    const presetNodes = [
      ...PRESETS.map((p) => {
        const btn = h("button.ctx-preset-btn", {
          type: "button",
          onclick: () => {
            input.value = String(p.tokens);
            syncPresetState(input.value);
            void saveWindow(input.value);
          },
        }, p.label);
        return { btn, tokens: p.tokens };
      }),
      (() => {
        const btn = h("button.ctx-preset-btn", {
          type: "button",
          onclick: () => {
            input.value = "";
            syncPresetState("");
            void saveWindow("");
          },
        }, "默认");
        return { btn, tokens: null };
      })(),
    ];

    input.addEventListener("input", () => syncPresetState(input.value));
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        void saveWindow(input.value);
      }
    });

    const pop = h("div.ctx-popover", { role: "dialog", ariaLabel: "调整上下文窗口长度" },
      h("div.effort-pop-head", {},
        h("span.effort-pop-title", {}, "调整上下文长度"),
        h("button.icon-button.perm-pop-close", { type: "button", ariaLabel: "关闭", onclick: () => close() }, icon("close")),
      ),
      h("div.ctx-pop-meta", {},
        h("span.ctx-pop-route", {}, route?.key || activeModel || "默认模型"),
        h("span.ctx-pop-usage", {}, `已用 ${fmtTok(used)} / ${fmtTok(max)}（${pct}%）`),
      ),
      h("div.ctx-preset-grid", {}, ...presetNodes.map((n) => n.btn)),
      h("div.ctx-pop-input-row", {},
        input,
        h("button.primary.ctx-pop-apply", { type: "button", onclick: () => void saveWindow(input.value) }, "应用"),
      ),
      errorEl,
      h("div.ctx-pop-footer", {},
        h("button.ctx-pop-link", {
          type: "button",
          onclick: () => {
            close();
            this.hooks.openSettings?.({ tab: "模型与网络" });
          },
        }, "高级压缩比例…"),
        h("button.ctx-pop-link", {
          type: "button",
          onclick: () => {
            close();
            this.hooks.openMetrics?.();
          },
        }, "查看统计详情 →"),
      ),
    );

    const position = () => {
      if (anchor === this.mobileMetaBtn && !this._isCompactViewport()) {
        close();
        (this.ctxMeter.hidden ? this.metrics : this.ctxMeter).focus({ preventScroll: true });
        return;
      }
      const rect = anchor.getBoundingClientRect();
      const pad = 10;
      const w = Math.min(340, window.innerWidth - pad * 2);
      pop.style.width = `${w}px`;
      const left = Math.max(pad, Math.min(rect.left, window.innerWidth - w - pad));
      pop.style.left = `${left}px`;
      const hEst = pop.offsetHeight || 228;
      const top = rect.top - hEst - 8 >= pad ? rect.top - hEst - 8 : Math.max(pad, window.innerHeight - hEst - pad);
      pop.style.top = `${top}px`;
    };

    const onDocDown = (event) => {
      if (!pop.contains(event.target) && !anchor.contains(event.target)) close();
    };
    const onKey = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopImmediatePropagation();
        close();
        anchor.focus();
      }
    };
    const close = () => {
      if (closed) return;
      closed = true;
      pop.remove();
      document.removeEventListener("pointerdown", onDocDown, true);
      window.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", position);
      anchor.setAttribute("aria-expanded", "false");
      if (this._closeContextPopover === close) this._closeContextPopover = null;
    };

    syncPresetState(input.value);
    this._closeContextPopover = close;
    document.body.append(pop);
    position();
    anchor.setAttribute("aria-expanded", "true");
    document.addEventListener("pointerdown", onDocDown, true);
    window.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", position);
    input.focus({ preventScroll: true });
  }

  /** 分层权限与沙箱策略弹层：读写范围、严格沙箱、网络策略与规则清理各自独立联动。 */
  openPermissionPopover(anchor) {
    if (this._closePermissionPopover) {
      this._closePermissionPopover();
      return;
    }
    if (!this.meta?.permission || !this.session || this.meta.archived) return;

    const session = this.session;
    const openSeq = this.openSeq;
    const epoch = api.epoch;
    const pop = h("div.perm-popover", { role: "dialog", ariaLabel: "权限与沙箱策略" });
    let busy = false;
    let confirming = false;
    let closed = false;
    const current = () => !closed && this.session === session && this.openSeq === openSeq &&
      api.epoch === epoch && !this.meta?.archived && anchor.isConnected;
    const signature = (perm) => JSON.stringify([perm?.preset, perm?.label, perm?.strict, perm?.requestedNetwork]);
    let lastRender = "";
    let prevStrictOpen = null;
    const runPermCommand = async (arg, displayedPermission, confirmation = null) => {
      if (!current() || busy || !buildPermissionPanelState(displayedPermission).known ||
          signature(this.meta?.permission) !== signature(displayedPermission)) return;
      const expected = {
        expectedPreset: displayedPermission.preset,
        expectedLabel: displayedPermission.label,
        expectedStrict: displayedPermission.strict,
        expectedNetwork: displayedPermission.requestedNetwork,
      };
      busy = true;
      pop.setAttribute("aria-busy", "true");
      try {
        if (confirmation) {
          confirming = true;
          const agreed = await confirmBox(confirmation[0], confirmation[1]);
          confirming = false;
          if (!agreed || !current() || signature(this.meta?.permission) !== signature(displayedPermission)) return;
        }
        const result = await api.call("permission.update", { session, action: arg, ...expected });
        if (current() && arg === "forget-all") toast(`已撤销 ${result.removed} 条本会话审批规则`);
      } catch (err) {
        if (current()) toast(err?.message || "权限修改失败或结果待同步", "warning");
      } finally {
        busy = false;
        confirming = false;
        if (current()) {
          pop.removeAttribute("aria-busy");
          // Use authoritative metadata from the server, never an optimistic selection.
          void this.resyncStream();
          renderBody();
        }
      }
    };

    const renderBody = () => {
      if (!current()) { close(); return; }
      const permission = this.meta?.permission;
      const view = buildPermissionPanelState(permission);
      const renderKey = JSON.stringify([permission, busy]);
      if (lastRender === renderKey) return;
      lastRender = renderKey;
      const presetCards = PERMISSION_PRESETS.map((opt) => {
        const disabled = busy || !view.known || Boolean(opt.danger && view.dangerDisabled);
        const selected = view.preset === opt.id;
        return h("button.perm-radio-card" + (selected ? ".selected" : "") + (opt.danger ? ".is-danger" : "") + (disabled ? ".is-disabled" : ""), {
          type: "button",
          role: "radio",
          ariaChecked: String(selected),
          disabled,
          onclick: async () => {
            if (disabled || selected) return;
            await runPermCommand(opt.id, permission, opt.danger ? ["完全访问会跳过沙箱与审批：助手可以不经确认修改任何文件、执行任何命令。\n仅在你信任的环境里使用。", "切换到完全访问"] : null);
          },
        },
          h("span.perm-radio-dot", { ariaHidden: "true" }),
          h("span.perm-radio-body", {},
            h("span.perm-radio-name", {}, opt.label, h("code.perm-radio-code", {}, opt.id)),
            h("span.perm-radio-desc", {}, opt.desc),
            disabled && view.dangerConflictHint ? h("span.perm-conflict-note", {}, view.dangerConflictHint) : null,
          ),
        );
      });

      const strictRow = h("button.perm-switch-row", {
        type: "button",
        role: "switch",
        ariaLabel: "请求严格隔离",
        ariaChecked: String(view.strict),
        disabled: busy || view.strictDisabled,
        onclick: () => runPermCommand(view.strict ? "strict-off" : "strict-on", permission, view.strict ? ["关闭严格隔离后，兼容模式不保证禁网或敏感文件读隔离。", "关闭严格隔离"] : null),
      },
        h("span.perm-radio-body", {},
          h("span.perm-radio-name", {}, "请求严格隔离"),
          h("span.perm-radio-desc", {}, "默认请求禁网，后端能力不足时拒绝执行，不自动降级"),
        ),
        h("span.perm-switch-track", { ariaHidden: "true" }),
      );

      const netAllowed = !view.networkDisabled && view.network === "allow";
      const netSwitchRow = h("button.perm-switch-row.perm-sub-switch", {
        type: "button",
        role: "switch",
        ariaLabel: "允许沙箱内联网",
        ariaChecked: String(netAllowed),
        disabled: busy || view.networkDisabled,
        onclick: () => (netAllowed
          ? runPermCommand("network-deny", permission)
          : runPermCommand("network-allow", permission, ["放行严格模式下整条网络轴（非域名白名单）。", "允许联网"])),
      },
        h("span.perm-radio-body", {},
          h("span.perm-radio-name", {}, "允许沙箱内联网"),
          h("span.perm-radio-desc", {}, netAllowed
            ? "已放行严格模式下整条网络轴（非域名白名单）"
            : "默认禁止外部网络连接，开启后需再次确认"),
        ),
        h("span.perm-switch-track", { ariaHidden: "true" }),
      );

      const strictOpen = !view.networkDisabled;
      const shouldAnimateOpen = prevStrictOpen === false && strictOpen;
      const shouldAnimateClose = prevStrictOpen === true && !strictOpen;
      const netSubWrap = h("div.perm-sub-switch-wrap" + ((strictOpen && !shouldAnimateOpen) || shouldAnimateClose ? ".is-open" : ""), {
        ariaHidden: String(view.networkDisabled),
      },
        h("div.perm-sub-switch-inner", {}, netSwitchRow),
      );
      if (view.networkDisabled) netSubWrap.inert = true;
      prevStrictOpen = strictOpen;
      if (shouldAnimateOpen) requestAnimationFrame(() => netSubWrap.classList.add("is-open"));
      else if (shouldAnimateClose) requestAnimationFrame(() => netSubWrap.classList.remove("is-open"));

      const forgetBtn = h("button.perm-forget-btn", {
        type: "button",
        disabled: busy || !view.known,
        onclick: () => runPermCommand("forget-all", permission, ["撤销本会话全部已记住的始终允许规则。", "清除规则"]),
      }, "清除本会话「始终允许」规则");

      pop.replaceChildren(
        h("div.perm-pop-head", {},
          h("span.perm-pop-title", {}, "权限与沙箱策略"),
          h("button.icon-button.perm-pop-close", { type: "button", ariaLabel: "关闭", onclick: () => close() }, icon("close")),
        ),
        h("div.perm-pop-section", {},
          h("div.perm-pop-label-row", {}, h("span.perm-pop-label", {}, "读写范围"), view.preset === null ? h("span.perm-pop-hint", {}, permission?.label || "未知预设") : null),
          h("div.perm-radio-list", { role: "radiogroup", ariaLabel: "读写范围" }, ...presetCards),
        ),
        h("div.perm-pop-section", {},
          h("div.perm-pop-label-row", {}, h("span.perm-pop-label", {}, "严格沙箱")),
          strictRow,
          netSubWrap,
        ),
        h("div.perm-pop-footer", {}, forgetBtn),
      );
    };

    const position = () => {
      const rect = anchor.getBoundingClientRect();
      const pad = 10;
      const w = Math.min(420, window.innerWidth - pad * 2);
      pop.style.width = `${w}px`;
      const left = Math.max(pad, Math.min(rect.left, window.innerWidth - w - pad));
      pop.style.left = `${left}px`;
      const hEst = pop.offsetHeight || 380;
      const top = rect.top - hEst - 8 >= pad ? rect.top - hEst - 8 : Math.max(pad, window.innerHeight - hEst - pad);
      pop.style.top = `${top}px`;
    };

    const onDocDown = (event) => {
      if (!confirming && !pop.contains(event.target) && !anchor.contains(event.target)) close();
    };
    const onKey = (event) => {
      if (event.key === "Escape" && !confirming) {
        event.preventDefault();
        event.stopImmediatePropagation();
        close();
        anchor.focus();
      }
    };
    const close = () => {
      if (closed) return;
      closed = true;
      pop.remove();
      document.removeEventListener("pointerdown", onDocDown, true);
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", position);
      anchor.setAttribute("aria-expanded", "false");
      this._closePermissionPopover = null;
      this._syncPermissionPopover = null;
    };

    this._closePermissionPopover = close;
    this._syncPermissionPopover = () => { if (!current()) { close(); return; } renderBody(); position(); };
    renderBody();
    document.body.append(pop);
    position();
    pop.querySelector("button:not([disabled])")?.focus();
    anchor.setAttribute("aria-expanded", "true");
    document.addEventListener("pointerdown", onDocDown, true);
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", position);
  }

  syncPromptMirror() {
    if (!this.promptMirror) return;
    try {
      const val = this.prompt.value;
      if (!val || !val.includes("@[")) {
        this.promptMirror.hidden = true;
        this.promptMirror.textContent = "";
        return;
      }
      const parts = parseAtRefs(val);
      if (!parts.some((p) => p.kind === "ref")) {
        this.promptMirror.hidden = true;
        this.promptMirror.textContent = "";
        return;
      }
      const nodes = parts.map((p) => (
        p.kind === "ref"
          ? h("mark.at-ref-mark", {}, p.raw)
          : document.createTextNode(p.text)
      ));
      if (val.endsWith("\n")) nodes.push(document.createTextNode("\u200b"));
      this.promptMirror.hidden = false;
      this.promptMirror.replaceChildren(...nodes);
      this.promptMirror.style.height = this.prompt.style.height || `${this.prompt.clientHeight}px`;
      this.promptMirror.scrollTop = this.prompt.scrollTop;
    } catch {
      this.promptMirror.hidden = true;
    }
  }

  resize() {
    const val = this.prompt.value;
    const lines = countVisualLines(val);
    const showFold = lines > COMPOSER_FOLD_LINE_THRESHOLD;
    if (this.composerFoldRow) {
      this.composerFoldRow.hidden = !showFold;
      if (!showFold && this.composerFolded) {
        this.composerFolded = false;
        this.prompt.classList.remove("is-folded");
      }
      if (this.composerFoldBtn) {
        this.composerFoldBtn.setAttribute("aria-expanded", String(!this.composerFolded));
        this.composerFoldBtn.textContent = this.composerFolded ? `展开输入框（约 ${lines} 行）` : "收起输入框";
      }
    }
    if (this.composerFolded) {
      this.prompt.style.height = "92px";
      this.prompt.style.overflowY = "auto";
      this.syncPromptMirror();
      return;
    }
    if (!val) {
      if (this.prompt.style.height !== "") this.prompt.style.height = "";
      this.prompt.style.overflowY = "hidden";
      this.syncPromptMirror();
      return;
    }
    this.prompt.style.height = "auto";
    const maxHeight = this._isCompactViewport() ? Math.min(innerHeight * 0.34, 168) : innerHeight * 0.4;
    const scrollHeight = this.prompt.scrollHeight;
    this.prompt.style.height = `${Math.min(scrollHeight, maxHeight)}px`;
    this.prompt.style.overflowY = scrollHeight > maxHeight ? "auto" : "hidden";
    this.syncPromptMirror();
  }

  /** 移动端统计是当前会话的实时投影，不对历史统计做缓存。 */
  openMobileMetaPopover(anchor) {
    if (this._closeMobileMetaPopover) {
      this._closeMobileMetaPopover(true);
      return;
    }
    if (!anchor?.isConnected || !this._isCompactViewport()) return;
    this._closePermissionPopover?.();
    this._closeEffortPopover?.();
    this._closeContextPopover?.();

    let closed = false;
    const values = {};
    const row = (key, label) => {
      values[key] = h("span.mobile-meta-val");
      return h("div.mobile-meta-row", {}, h("span.dim", {}, label), values[key]);
    };
    const fill = h("span.ctx-fill");
    const bar = h("div.mobile-meta-bar", {}, h("span.ctx-track", {}, fill));
    const closeBtn = iconButton("close", "关闭信息框", () => close(true), "mobile-meta-close");
    const adjustBtn = h("button.ctx-pop-link", {
      type: "button",
      onclick: () => {
        close(true);
        this.openContextPopover(anchor);
      },
    }, "调整上下文");
    const metricsBtn = h("button.ctx-pop-link", {
      type: "button",
      onclick: () => {
        close(true);
        this.hooks.openMetrics?.();
      },
    }, "打开统计面板");
    const pop = h("div.mobile-meta-popover", {
      role: "dialog",
      ariaLabel: "会话状态与用量",
    },
      h("div.mobile-meta-head", {}, h("strong", {}, "会话状态与用量"), closeBtn),
      h("div.mobile-meta-rows", {},
        row("context", "上下文窗口"), bar, row("usage", "累计用量"),
        row("rate", "输出速率"), row("cache", "缓存命中"), row("elapsed", "主动运行"),
      ),
      h("div.mobile-meta-footer", {}, adjustBtn, metricsBtn),
    );

    const position = () => {
      const rect = anchor.getBoundingClientRect();
      const width = Math.min(320, window.innerWidth - 20);
      pop.style.width = `${width}px`;
      pop.style.left = `${Math.max(10, Math.min(rect.right - width, window.innerWidth - width - 10))}px`;
      const height = pop.getBoundingClientRect().height;
      pop.style.bottom = `${Math.min(Math.max(10, window.innerHeight - rect.top + 8), Math.max(10, window.innerHeight - height - 10))}px`;
    };
    let refreshKey = null;
    const refresh = () => {
      const ctx = this.meta?.context || {};
      const max = Number(ctx.max) || 0;
      const used = Math.max(0, Number(ctx.used) || 0);
      const ratio = max > 0 ? Math.min(1, used / max) : 0;
      const pct = Math.round(ratio * 100);
      const cls = ratio >= 0.85 ? "bad" : ratio >= 0.65 ? "warn" : "good";
      const m = this.meta?.metrics || {};
      const liveRate = this.status?.active && !this.status?.waiting ? Number(this.status.rate || 0) : 0;
      const rate = liveRate > 0 ? liveRate : Number(m.tokPerSec || 0);
      const cacheRate = m.cacheRate;
      const elapsed = (this.totalTimeText?.textContent || "总用时 0s").replace(/^总用时\s*/, "");
      const rateText = rate > 0 ? `${rate >= 100 ? Math.round(rate) : rate.toFixed(1)} tok/s` : "—";
      const cacheText = cacheRate != null ? `${Math.round(cacheRate * 100)}%` : "—";
      const disabled = !this.session || Boolean(this.meta?.archived);
      const key = JSON.stringify([max, used, Boolean(ctx.estimated), this.meta?.usage, rateText, cacheText, elapsed, disabled]);
      if (key === refreshKey) return;
      refreshKey = key;
      values.context.textContent = max > 0
        ? `${ctx.estimated ? "≈" : ""}${used.toLocaleString()} / ${max.toLocaleString()} (${pct}%)` : "未知";
      bar.className = `mobile-meta-bar ${cls}`;
      bar.hidden = max <= 0;
      fill.style.width = `${pct}%`;
      values.usage.textContent = this.meta?.usage != null ? `${this.meta.usage} tok` : "暂无";
      values.rate.textContent = rateText;
      values.cache.textContent = cacheText;
      values.elapsed.textContent = elapsed;
      adjustBtn.disabled = disabled;
      position();
    };
    const onOutside = (event) => {
      if (!pop.contains(event.target) && !anchor.contains(event.target)) close(false);
    };
    const onKey = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopImmediatePropagation();
        close(true);
      }
    };
    const close = (restoreFocus) => {
      if (closed) return;
      closed = true;
      document.removeEventListener("pointerdown", onOutside, true);
      document.removeEventListener("focusin", onOutside, true);
      window.removeEventListener("keydown", onKey, true);
      pop.remove();
      anchor.setAttribute("aria-expanded", "false");
      anchor.classList.remove("active");
      this._closeMobileMetaPopover = null;
      this._refreshMobileMetaPopover = null;
      if (restoreFocus && anchor.isConnected) {
        const target = this._isCompactViewport() ? anchor : this.ctxMeter.hidden ? this.metrics : this.ctxMeter;
        target.focus({ preventScroll: true });
      }
    };

    document.body.append(pop);
    anchor.setAttribute("aria-expanded", "true");
    anchor.classList.add("active");
    this._closeMobileMetaPopover = close;
    this._refreshMobileMetaPopover = refresh;
    refresh();
    document.addEventListener("pointerdown", onOutside, true);
    document.addEventListener("focusin", onOutside, true);
    window.addEventListener("keydown", onKey, true);
    closeBtn.focus({ preventScroll: true });
  }

  _isCompactViewport() {
    return Boolean(this._compactMql?.matches);
  }

  toggleMobileConfig(force) {
    const next = typeof force === "boolean" ? force : !this.mobileConfigOpen;
    this.mobileConfigOpen = next;
    this.composerBox?.classList.toggle("is-mobile-config-open", next);
    if (this.mobileConfigBtn) {
      this.mobileConfigBtn.setAttribute("aria-expanded", String(next));
      this.mobileConfigBtn.classList.toggle("active", next);
    }
  }

  /** “/”按钮：展开命令列表，再点收回，并还原展开前写到一半的内容。 */
  toggleCommands() {
    if (this.prompt.value === "/" && this.menu.length) {
      this.setPrompt(this.beforeSlash ?? "");
      this.beforeSlash = "";
      return;
    }
    if (this.prompt.value === "/") return this.setPrompt("/"); // 菜单被 Esc 收起过：重新展开
    this.beforeSlash = this.prompt.value;
    this.setPrompt("/");
  }

  setPrompt(text) {
    this.prompt.value = text;
    this.prompt.focus();
    this.prompt.setSelectionRange(text.length, text.length);
    this.onEdited();
  }

  /** 点了一条建议：替换空输入或另一条建议；自己写的内容不覆盖，接在后面。 */
  suggest(text, choices) {
    const { value } = this.prompt;
    if (!value.trim() || choices.includes(value)) this.setPrompt(text);
    else this.insertText(text);
  }

  insertText(text) {
    this.setPrompt(this.prompt.value ? `${this.prompt.value.trimEnd()}\n${text}` : text);
  }

  insertAtCursor(text) {
    const line = this.prompt.value;
    if (line.startsWith("/") && !line.includes("\n")) {
      this.prompt.value = this.beforeSlash ?? "";
      this.beforeSlash = "";
      this.showMenu([]);
      const end = this.prompt.value.length;
      this.prompt.setSelectionRange(end, end);
    }
    const start = this.prompt.selectionStart ?? this.prompt.value.length;
    const end = this.prompt.selectionEnd ?? start;
    this.prompt.setRangeText(text, start, end, "end");
    this.prompt.focus();
    this.onEdited();
  }

  /** Voice dictation is plain draft insertion: never consume selections,
   * clear beforeSlash or trigger submission. */
  insertSpeechText(text, cursor) {
    if (this.meta?.archived) return;
    const at = Math.max(0, Math.min(this.prompt.value.length, cursor ?? this.prompt.value.length));
    this.prompt.setRangeText(text, at, at, "end");
    this.prompt.focus();
    this.historyIndex = null;
    this._pickedSuggestion = null;
    this.onEdited();
  }

  resetInput(rebuildHistory = true, preserveDraft = false) {
    if (rebuildHistory) {
      this.history = [...this.nodes.values()].filter(({ item }) => item.kind === "user").map(({ item }) => item.text);
    }
    this.historyIndex = null;
    if (!preserveDraft) {
      this.attachments = [];
      this.drawAttachments();
      this.prompt.value = store("draft:" + this.session) ?? "";
      this.speech?.draftChanged();
    }
    this.resize();
    this.drawSend();
    this.cycled = null;
    this.showMenu([]);
  }

  onEdited() {
    this.speech?.draftChanged();
    this.pendingSubmit = null;
    this.resize();
    this.drawSend();
    this.cycled = null;
    if (this.session) {
      clearTimeout(this.draftTimer);
      const sid = this.session;
      const val = this.prompt.value;
      this.draftTimer = setTimeout(() => {
        this.draftTimer = 0;
        if (this.session === sid) store("draft:" + sid, val);
      }, 250);
    }
    this.refreshMenu();
  }

  async refreshMenu() {
    const line = this.prompt.value;
    if (!line.startsWith("/") || line.includes("\n")) return this.showMenu([]);
    const items = await this.call("complete", { line }).catch(() => []);
    if (this.prompt.value !== line || document.activeElement !== this.prompt) return; // 等结果时又输入了内容：以新的为准
    this.showMenu(items.length === 1 && items[0].value === line ? [] : items);
  }

  showMenu(items) {
    this.menu = items;
    this.picked = items.length ? 0 : -1;
    this.drawMenu();
  }

  drawMenu() {
    const box = this.slash;
    box.hidden = !this.menu.length;
    box.replaceChildren(...this.menu.map((item, index) =>
      h("div" + (index === this.picked ? ".active" : ""), {
        role: "option",
        ariaSelected: String(index === this.picked),
        onmousedown: (event) => { event.preventDefault(); this.accept(index); },
      }, h("b", {}, item.label), h("span.dim", {}, item.text))));
    $(".active", box)?.scrollIntoView({ block: "nearest" });
  }

  /** 填入一个候选；保留菜单，继续按 Tab 切到下一个。 */
  accept(index) {
    this.picked = index;
    const value = this.menu[index].value;
    clearTimeout(this.draftTimer);
    this.draftTimer = 0;
    this.prompt.value = this.cycled = /^\/\S+$/.test(value) ? value + " " : value;
    this.prompt.setSelectionRange(this.cycled.length, this.cycled.length);
    this.speech?.draftChanged();
    this.drawSend();
    this.resize();
    store("draft:" + this.session, this.prompt.value);
    this.drawMenu();
  }

  complete() {
    const items = this.isSuggestionsDismissed() ? [] : (this.meta.suggestions ?? []);
    if (!this.prompt.value || (this.cycled !== null && items.includes(this.cycled))) {
      if (!items.length) return;
      this.prompt.value = this.cycled = items[(items.indexOf(this.cycled) + 1) % items.length];
      this.speech?.draftChanged();
      this.drawSend();
      this.resize();
    } else if (this.menu.length) {
      this.accept(this.cycled === null ? this.picked : (this.picked + 1) % this.menu.length);
    }
  }

  browseHistory(step) {
    if (this.historyIndex === null) {
      if (step > 0 || !this.history.length) return false;
      this.draft = this.prompt.value;
      this.historyIndex = this.history.length;
    }
    const next = this.historyIndex + step;
    if (next < 0) return true;
    this.historyIndex = next >= this.history.length ? null : next;
    this.prompt.value = this.historyIndex === null ? this.draft : this.history[this.historyIndex];
    this.speech?.draftChanged();
    this.drawSend();
    this.resize();
    return true;
  }

  async submit(mode = "stage") {
    if (!this.session || this.meta?.id !== this.session) return;
    if (this.meta?.archived) return toast("会话已归档，请先恢复再运行");
    if (this.attachments.some((item) => item.uploading)) {
      return toast("正在上传附件，请稍候", "warning");
    }
    const text = this.prompt.value.trim();
    const sentAttachments = this.attachments.slice();
    if (!text && !sentAttachments.length && !this.meta?.running && this.meta?.queuePaused && this.meta?.queuedItems?.length) {
      await this.resumeQueue();
      return;
    }
    if ((!text && !sentAttachments.length) || !this.session || this.sending) return; // 上一条还没发完：连按回车不重复发送
    const session = this.session;
    const running = Boolean(this.meta?.running);
    const isSlash = text.startsWith("/") && !sentAttachments.length;
    const effectiveMode = running && !isSlash ? mode : "stage";
    const payload = { session, text, mode: effectiveMode };
    if (!isSlash && this.meta?.suggestionItems?.length) {
      this._syncSuggestDwell?.();
      const liveDwell = this._suggestDwellMs + (this._suggestVisibleAt != null ? Math.max(0, performance.now() - this._suggestVisibleAt) : 0);
      const picked = this._pickedSuggestion;
      payload.choiceMeta = {
        activeDwellMs: Math.round(liveDwell),
        ...(picked ? { pickedIndex: picked.index, pickedDirection: picked.direction, pickedText: picked.text } : {}),
      };
    }
    if (sentAttachments.length) {
      payload.attachments = sentAttachments.map((item) =>
        item.kind === "file"
          ? {
              kind: "file",
              name: item.name,
              uploadName: item.uploadName,
              mediaType: item.mediaType,
              size: item.size,
            }
          : {
              kind: "image",
              name: item.name,
              mediaType: item.mediaType,
              size: item.size,
              dataUrl: item.dataUrl,
            }
      );
    }
    const attKeys = sentAttachments.map((item) =>
      item.kind === "file"
        ? `f:${item.uploadName || item.name}:${item.size || 0}`
        : `i:${item.name}:${item.size || 0}:${(item.dataUrl || "").slice(-32)}`
    ).join("|");
    const signature = `${session}\0${effectiveMode}\0${text}\0${attKeys}`;
    const nextPending = resolvePendingSubmit(this.pendingSubmit, signature, newRequestId);
    const { requestId } = nextPending;
    this.pendingSubmit = nextPending;
    payload.requestId = requestId;
    this.sending = true;
    let result;
    try {
      result = await api.call("input", payload);
    } catch (error) {
      return toast(error.message, "error"); // 没发出去：原文、图片与 requestId 保留便于重试去重
    } finally {
      this.sending = false;
    }
    this.pendingSubmit = clearPendingSubmit(this.pendingSubmit, requestId);
    if (this.session === session) {
      this.toggleMobileConfig(false);
      if (this.prompt.value.trim() === text) this.prompt.value = "";
      this._pickedSuggestion = null;
      if (sentAttachments.length) {
        const sentIds = new Set(sentAttachments.map((item) => item.id));
        this.attachments = this.attachments.filter((item) => !sentIds.has(item.id));
        this.drawAttachments();
      }
      this.onEdited();
    }
    store("draft:" + session, null);
    if (text && this.history.at(-1) !== text) this.history.push(text);
    this.historyIndex = null;
    if (result?.staged) {
      toast("已放入暂存区，本轮结束后保留；点 ↑ 可直接插入");
    } else {
      this.toBottom(); // 自己提问或直接插入：回到最新
    }
    if (result?.ui) this.hooks.runUi(this, result);
  }

  interrupt() {
    return attempt(this.call("interrupt"));
  }

  async toggleFreeze() {
    if (!this.session) return;
    const frozen = Boolean(this.meta?.frozen);
    const endpoint = frozen
      ? `/api/sessions/${encodeURIComponent(this.session)}/unfreeze`
      : `/api/sessions/${encodeURIComponent(this.session)}/freeze`;
    try {
      const resp = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: frozen ? "{}" : JSON.stringify({ reason: "用户手动暂停" }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        toast(data.error || "切换暂停状态失败", "error");
        return;
      }
      if (this.meta) {
        this.meta = {
          ...this.meta,
          frozen: Boolean(data.frozen),
          freezeReason: String(data.reason || ""),
          frozenChildren: Number(data.frozen_children || 0),
          trackedPids: Number(data.tracked_pids || 0),
        };
        this.refreshChat();
      }
      toast(data.frozen ? "会话已暂停（含子代理与运行中子进程），点击 ▶ 可恢复" : "会话已恢复执行");
    } catch (err) {
      toast(err?.message || "切换暂停状态失败", "error");
    }
  }

  onKey(event) {
    if (event.isComposing || event.keyCode === 229) return; // 输入法选词中
    const plain = !event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey;
    const newline = (event.key === "Enter" && event.altKey) || (event.key === "j" && event.ctrlKey && !event.altKey && !event.metaKey);
    if (newline) { // 与 TUI 相同的换行键：Alt+Enter、Ctrl+J（Shift+Enter 由浏览器自己处理）
      event.preventDefault();
      this.prompt.setRangeText("\n", this.prompt.selectionStart, this.prompt.selectionEnd, "end");
      this.onEdited();
    } else if (event.key === "Enter" && plain && TOUCH.matches && !this.menu.length) {
      // 手机键盘没有 Shift：回车就是换行，发送用右下角的按钮
    } else if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      const { value } = this.prompt;
      const inject = (event.ctrlKey || event.metaKey) && Boolean(this.meta?.running);
      // 命令还没打完（如 /perm）：先补全成选中的候选，再按一次才执行
      if (this.menu.length && this.cycled === null && !/\s$/.test(value) && !this.menu.some((item) => item.value.trim() === value)) this.accept(this.picked);
      else this.submit(inject ? "inject" : "stage");
    } else if (event.key === "Tab" && plain) {
      event.preventDefault();
      this.complete();
    } else if (event.key === "End" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      this.toBottom();
    } else if (event.key === "Escape" && this.menu.length) {
      event.preventDefault(); // 只收起菜单，留在输入框
      this.showMenu([]);
    } else if (plain && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
      const step = event.key === "ArrowUp" ? -1 : 1;
      if (this.menu.length) {
        event.preventDefault();
        this.accept((this.picked + (this.cycled === null && step > 0 ? 0 : step) + this.menu.length) % this.menu.length);
        return;
      }
      // 多行输入里先移动光标，到了首/末行再翻历史
      const { selectionStart: at, value } = this.prompt;
      const edge = step < 0 ? !value.slice(0, at).includes("\n") : !value.slice(at).includes("\n");
      if (edge && this.browseHistory(step)) event.preventDefault();
    }
  }
}
