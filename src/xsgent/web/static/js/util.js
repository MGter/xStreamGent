// 通用小工具：建元素、提示、剪贴板、存文件、Markdown 与代码高亮、按键名。
import markdownit from "../vendor/markdown-it.esm.min.mjs";
import hljs from "../vendor/highlight.min.js";

export const $ = (selector, root = document) => root.querySelector(selector);

/** 建元素：h("div.cls", {onclick, title}, 子节点…)；字符串一律按文本插入，不会被当成 HTML。 */
export function h(spec, props = {}, ...children) {
  const [tag, ...classes] = spec.split(".");
  const node = document.createElement(tag || "div");
  if (classes.length) node.className = classes.join(" ");
  for (const [key, value] of Object.entries(props ?? {})) {
    if (value === undefined || value === null) continue;
    if (key.startsWith("on") || key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

// 图标：24×24 线条图形，颜色随文字；只用在按钮里，文字说明由按钮的 title / aria-label 给出。
const ICONS = {
  flask: "M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3M8 15h8",
  mic: "M12 2a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3zM5 10v1a7 7 0 0 0 14 0v-1M12 18v4M9 22h6",
  plus: "M12 5v14M5 12h14", close: "M6 6l12 12M18 6L6 18", check: "M5 12.5l4.5 4.5L19 7.5", more: "M5 12h.01M12 12h.01M19 12h.01",
  up: "M12 19V5M6 11l6-6 6 6", down: "M12 5v14M6 13l6 6 6-6", back: "M19 12H5M11 6l-6 6 6 6", chevron: "M7 10l5 5 5-5",
  chat: "M4 5h16v11H10l-5 4v-4H4z", sessions: "M4 6h16M4 12h16M4 18h10", folder: "M3 6h6l2 2h10v11H3z", file: "M6 3h8l4 4v14H6zM14 3v4h4",
  git: "M6 8v8M8 6h4a4 4 0 0 1 4 4v0M6 8a2 2 0 1 0 0-4 2 2 0 0 0 0 4zM6 20a2 2 0 1 0 0-4 2 2 0 0 0 0 4zM16 14a2 2 0 1 0 0-4 2 2 0 0 0 0 4z",
  agents: "M12 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM5 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM19 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM12 8v4M5 15v-3h14v3",
  terminal: "M3 4h18v16H3zM7 9l3 3-3 3M13 15h4", layout: "M3 4h18v16H3zM12 4v16M12 12h9", copy: "M9 9h11v11H9zM5 15H4V4h11v1",
  settings: "M4 7h10M18 7h2M4 17h2M10 17h10M16 9a2 2 0 1 0 0-4 2 2 0 0 0 0 4zM8 19a2 2 0 1 0 0-4 2 2 0 0 0 0 4z",
  help: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.3-1 .8-1 1.7M12 17h.01",
  at: "M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0zm0 0v1.5a2.5 2.5 0 0 0 5 0V12a9 9 0 1 0-9 9h4",
  sun: "M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6L19 19M19 5l-1.4 1.4M6.4 17.6L5 19",
  moon: "M20 14.5A8.5 8.5 0 0 1 9.5 4 8.5 8.5 0 1 0 20 14.5z", refresh: "M20 11a8 8 0 0 0-14.5-3.5L4 9M4 4v5h5M4 13a8 8 0 0 0 14.5 3.5L20 15M20 20v-5h-5",
  upload: "M12 16V4M7 9l5-5 5 5M4 20h16", download: "M12 4v12M7 11l5 5 5-5M4 20h16", edit: "M4 20h4L20 8l-4-4L4 16zM13.5 6.5l4 4",
  quote: "M5 6v12M10 8h10M10 12h10M10 16h6", branch: "M6 4v16M6 14c8 0 12-2 12-8M15 8l3-3 3 3", archive: "M3 4h18v5H3zM5 9v11h14V9M10 13h4",
  unarchive: "M3 9h4M17 9h4M5 9v11h14V9M12 14V3M8 7l4-4 4 4",
  maximize: "M9 4H4v5M15 4h5v5M9 20H4v-5M15 20h5v-5", restore: "M4 9h5V4M20 9h-5V4M4 15h5v5M20 15h-5v5", swap: "M4 8h15M15 4l4 4-4 4M20 16H5M9 12l-4 4 4 4",
  shield: "M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z", sort: "M7 5v14M3.5 15.5L7 19l3.5-3.5M13 6h8M13 12h6M13 18h4", slash: "M15 4L9 20",
  trash: "M3 6h18M8 6V3h8v3M6 6l1 15h10l1-15M10 10v7M14 10v7",
  search: "M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14zM20 20l-4-4",
  chart: "M4 19V5M4 19h16M8 15v-4M12 15V8M16 15v-6M20 15v-3",
  metrics: "M4 20h16M7 20v-7M12 20V8M17 20v-11",
  effort: "M13 2L4.5 13.5H11l-1 8.5 8.5-11.5H12l1-8.5z",
  eye: "M2 12s4-7 10-7 10 7 10 7-4 7-10 7-10-7-10-7zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z",
  eyeOff: "M3 3l18 18M10.6 5.1A10 10 0 0 1 12 5c6 0 10 7 10 7a17 17 0 0 1-3.2 4.1M6.5 6.9A17 17 0 0 0 2 12s4 7 10 7a10 10 0 0 0 4-.8M9.9 9.9a3 3 0 0 0 4.2 4.2",
  sidebarLeft: "M3 4h18v16H3zM9 4v16",
  sidebarRight: "M3 4h18v16H3zM15 4v16",
  overview: "M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z",
  target: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM12 12h.01",
  task: "M9 11l3 3 8-8M4 12a8 8 0 1 0 16 0 8 8 0 0 0-16 0z",
  server: "M4 5h16v6H4zM4 13h16v6H4zM8 8h.01M8 16h.01",
  inbox: "M4 13h4l2 3h4l2-3h4M4 13l2-8h12l2 8v6a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1z",
  clock: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7v5l3.5 2",
  play: "M8 5l11 7-11 7z",
  power: "M12 3v8M6.3 6.3a8 8 0 1 0 11.4 0",
  image: "M4 5h16v14H4zM8.5 10a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zM20 15l-4.5-4.5L7 19",
  thumbUp: "M7 10v11M14 9V5a3 3 0 0 0-3-3l-4 9v10h11.3a2 2 0 0 0 2-1.7l1.3-8A2 2 0 0 0 19.6 9zM3 10h4v11H3z",
  thumbDown: "M17 14V3M10 15v4a3 3 0 0 0 3 3l4-9V3H5.7a2 2 0 0 0-2 1.7l-1.3 8A2 2 0 0 0 4.4 15zM17 3h4v11h-4z",
  paperclip: "M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48",
  camera: "M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2zM12 17a4 4 0 1 0 0-8 4 4 0 0 0 0 8z",
  expand: "M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7",
  shrink: "M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7",
  layers: "M12 3l9 5-9 5-9-5 9-5zM3 13l9 5 9-5M3 17l9 5 9-5",
  palette: "M12 3a9 9 0 0 0 0 18h1.5a2.5 2.5 0 0 0 1.8-4.2 1.5 1.5 0 0 1 1.1-2.5H18a3 3 0 0 0 3-3c0-4.6-4-8.3-9-8.3zM7.5 11.5h.01M9.5 7.5h.01M14.5 7.5h.01M16.5 11.5h.01",
  sparkles: "M12 3l1.6 4.8L18.5 9.5l-4.9 1.7L12 16l-1.6-4.8L5.5 9.5l4.9-1.7L12 3zM19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8L19 15z",
  pin: "M12 17v5M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16h14v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z",
  foldAll: "M7 4l5 5 5-5M7 20l5-5 5 5",
  unfoldAll: "M7 15l5 5 5-5M7 9l5-5 5 5",
  snowflake: "M12.00 2.80L12.00 21.20M19.97 7.40L4.03 16.60M19.97 16.60L4.03 7.40M7.81 5.30L12.00 6.60L16.19 5.30M15.71 5.02L16.68 9.30L19.90 12.28M19.90 11.72L16.68 14.70L15.71 18.98M16.19 18.70L12.00 17.40L7.81 18.70M8.29 18.98L7.32 14.70L4.10 11.72M4.10 12.28L7.32 9.30L8.29 5.02",
};

export function icon(name) {
  const filled = name === "stop" ? '<rect x="7" y="7" width="10" height="10" rx="1.5" fill="currentColor" stroke="none"/>' : `<path d="${ICONS[name]}"/>`;
  return h("span.icon", { ariaHidden: "true", innerHTML: `<svg viewBox="0 0 24 24">${filled}</svg>` });
}

/** 只有图标的按钮：label 同时作为悬停提示与读屏名称。 */
export const iconButton = (name, label, onclick, className = "", hint = null) =>
  h("button", { type: "button", "data-hint": hint, title: label, ariaLabel: label, onclick, className: `icon-button ${className}`.trim() }, icon(name));

/**
 * 从按钮弹出的菜单；items：{label, hint, icon, checked, danger, onclick}，null 为分隔线。
 * 用浏览器原生 popover：再点一次按钮、点外面或按 Esc 关闭；↑↓ Home End 移动。
 */
export function openMenu(anchor, items) {
  anchor.setAttribute("aria-haspopup", "menu");
  const box = h("div.menu", { popover: "auto", role: "menu" }, ...items.map((item) => (item === null ? h("hr") :
    h("button" + (item.danger ? ".danger" : ""), {
      type: "button", role: "menuitem", onclick: () => { box.hidePopover(); item.onclick(); },
    }, item.icon ? icon(item.icon) : null,
    h("span.menu-text", {}, h("span", {}, item.label), item.hint ? h("small", {}, item.hint) : null),
    item.checked ? icon("check") : null))));
  const entries = [...box.querySelectorAll("button")];
  box.addEventListener("keydown", (event) => {
    const at = entries.indexOf(document.activeElement);
    const next = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: entries.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    entries[(next + entries.length) % entries.length].focus();
  });
  // 打开期间把按钮登记为它的开关：浏览器不再把点按钮算作“点外面”，由下面这次点击负责收回，
  // 并拦住按钮自己的 onclick，否则会关掉又立刻重新打开
  const collapse = (event) => { event.preventDefault(); event.stopImmediatePropagation(); box.hidePopover(); };
  // 推迟登记：此刻可能还在处理打开菜单的那次点击，马上登记会被浏览器当场切回关闭
  setTimeout(() => {
    if (!box.matches(":popover-open")) return;
    anchor.popoverTargetElement = box;
    anchor.addEventListener("click", collapse, true);
  });
  box.addEventListener("beforetoggle", (event) => {
    anchor.ariaExpanded = String(event.newState === "open");
    if (event.newState === "open") return;
    anchor.removeEventListener("click", collapse, true);
    anchor.popoverTargetElement = null;
  });
  // 若触发按钮位于已打开的模态 <dialog> 内，popover 必须挂进该 dialog 内部，
  // 否则浏览器会把 dialog 外的 document.body 标为 inert，导致弹出菜单无法点击或聚焦。
  const host = anchor?.closest?.('dialog[open], [role="dialog"][aria-modal="true"]') ?? document.body;
  box.addEventListener("toggle", (event) => {
    if (event.newState !== "closed") return;
    if (
      box.contains(document.activeElement)
      || document.activeElement === document.body
      || document.activeElement === host
    ) anchor.focus();
    box.remove();
  });
  host.append(box);
  box.showPopover();
  const at = anchor.getBoundingClientRect(), { offsetWidth: width, offsetHeight: height } = box;
  const below = at.bottom + 4 + height <= innerHeight || at.top < height + 4;
  box.style.left = `${Math.max(8, Math.min(at.left, innerWidth - width - 8))}px`;
  box.style.top = `${Math.max(8, below ? Math.min(at.bottom + 4, innerHeight - height - 8) : at.top - height - 4)}px`;
  entries[0]?.focus();
}

/** 时间戳（秒）→ 紧凑相对时间：“刚刚 / 10m / 3h / 4d / 12-20”。 */
export function relativeTime(seconds) {
  const date = new Date(seconds * 1000), passed = Math.max(0, Date.now() / 1000 - seconds);
  if (passed < 60) return "刚刚";
  if (passed < 3600) return `${Math.floor(passed / 60)}m`;
  if (passed < 86400) return `${Math.floor(passed / 3600)}h`;
  if (passed < 7 * 86400) return `${Math.floor(passed / 86400)}d`;
  const two = (value) => String(value).padStart(2, "0");
  const day = `${two(date.getMonth() + 1)}-${two(date.getDate())}`;
  return date.getFullYear() === new Date().getFullYear() ? day : `${date.getFullYear()}-${day}`;
}

export function toast(text, level = "info") {
  const node = h("div.toast." + level, { onclick: () => node.remove() }, text);
  $("#toasts").append(node);
  setTimeout(() => node.remove(), level === "info" ? 4000 : 9000);
}

/** 允许通过标题栏拖动任意原生 <dialog>（双击标题栏复位居中；使用独立 CSS translate，不干扰入场 transform）。 */
export function makeDialogDraggable(dialog, handle = dialog?.querySelector(":scope > header")) {
  if (!dialog || !handle) return;
  dialog.classList.add("is-draggable");
  let offsetX = 0;
  let offsetY = 0;
  const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
  const interactiveSelector = "button, a, input, select, textarea, label, [role='button']";

  handle.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    if (event.target instanceof Element && event.target.closest(interactiveSelector)) return;
    event.preventDefault();
    handle.setPointerCapture?.(event.pointerId);
    const rect = dialog.getBoundingClientRect();
    const startX = event.clientX;
    const startY = event.clientY;
    const startOx = offsetX;
    const startOy = offsetY;
    const minDx = startOx - rect.right + 64;
    const maxDx = startOx + (window.innerWidth - rect.left - 64);
    const minDy = startOy + (8 - rect.top);
    const maxDy = startOy + (window.innerHeight - 48 - rect.top);

    dialog.classList.remove("is-resetting");
    dialog.classList.add("is-dragging");

    const onMove = (move) => {
      offsetX = Math.round(clamp(startOx + (move.clientX - startX), minDx, maxDx));
      offsetY = Math.round(clamp(startOy + (move.clientY - startY), minDy, maxDy));
      dialog.style.translate = `${offsetX}px ${offsetY}px`;
    };
    const finish = () => {
      dialog.classList.remove("is-dragging");
      handle.removeEventListener("pointermove", onMove);
      handle.removeEventListener("pointerup", finish);
      handle.removeEventListener("pointercancel", finish);
    };
    handle.addEventListener("pointermove", onMove);
    handle.addEventListener("pointerup", finish);
    handle.addEventListener("pointercancel", finish);
  });

  handle.addEventListener("dblclick", (event) => {
    if (event.target instanceof Element && event.target.closest(interactiveSelector)) return;
    if (offsetX === 0 && offsetY === 0) return;
    offsetX = 0;
    offsetY = 0;
    dialog.classList.add("is-resetting");
    dialog.style.translate = "0px 0px";
    const clear = () => dialog.classList.remove("is-resetting");
    dialog.addEventListener("transitionend", clear, { once: true });
    setTimeout(clear, 260);
  });
}

/** 执行一个异步操作，失败时弹提示；成功返回结果，失败返回 undefined。 */
export async function attempt(promise) {
  try {
    return await promise;
  } catch (error) {
    toast(error.message, "error");
    return undefined;
  }
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // 非 HTTPS 的局域网地址没有 clipboard 接口：退回到选中文本再复制
    const area = h("textarea", { value: text, style: "position:fixed;opacity:0" });
    (document.querySelector("dialog[open]") ?? document.body).append(area);
    const focused = document.activeElement;
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    focused?.focus();
    if (!ok) return toast("复制失败，请手动选择文本", "error");
  }
  toast("已复制到剪贴板");
}

/** 把一段文字存成文件：内容就在页面里，不经过服务端。 */
export function saveFile(name, text, type = "text/plain;charset=utf-8") {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const link = h("a", { href: url, download: name, hidden: true });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

export function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024, unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return `${value.toFixed(1)} ${units[unit]}`;
}

const escapeHtml = (text) => text.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const HIGHLIGHT_LIMIT = 300_000; // 超过这么多字符就不高亮，避免卡住页面
const CACHE_TEXT_LIMIT = 40_000;
const HL_CACHE_MAX = 300;
const MD_CACHE_MAX = 200;
const hlCache = new Map();
const mdCache = new Map();

function lruGet(cache, key) {
  const hit = cache.get(key);
  if (hit === undefined) return undefined;
  cache.delete(key);
  cache.set(key, hit);
  return hit;
}

function lruSet(cache, key, value, max) {
  if (cache.has(key)) cache.delete(key);
  cache.set(key, value);
  if (cache.size > max) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) cache.delete(oldest);
  }
}

export function highlight(text, language) {
  if (!language || text.length > HIGHLIGHT_LIMIT || !hljs.getLanguage(language)) return escapeHtml(text);
  if (text.length <= CACHE_TEXT_LIMIT) {
    const key = `${language}\0${text}`;
    const cached = lruGet(hlCache, key);
    if (cached !== undefined) return cached;
    const html = hljs.highlight(text, { language, ignoreIllegals: true }).value;
    lruSet(hlCache, key, html, HL_CACHE_MAX);
    return html;
  }
  return hljs.highlight(text, { language, ignoreIllegals: true }).value;
}

export const languageOf = (path) => path.split("/").pop().split(".").pop().toLowerCase();

/** 本机路径按平台选显示分隔符：Windows 盘符/UNC 路径用反斜杠，其余（POSIX 或远端工作区）用正斜杠。 */
export function pathSeparatorOf(path, fallback = "/") {
  if (typeof path !== "string" || !path) return fallback;
  if (/^[A-Za-z]:[\\/]/.test(path) || path.startsWith("\\\\")) return "\\";
  return "/";
}

/** 路径最后一段，兼容 Windows 与 POSIX 分隔符；末尾分隔符忽略，根路径返回空串。 */
export function pathBaseName(path) {
  const text = String(path ?? "").replace(/[\\/]+$/, "");
  return text.split(/[\\/]/).pop() || "";
}

function normalizePosixPath(path) {
  const abs = path.startsWith("/");
  const parts = [];
  for (const seg of path.split("/")) {
    if (!seg || seg === ".") continue;
    if (seg === "..") {
      if (parts.length && parts[parts.length - 1] !== "..") parts.pop();
      else if (!abs) parts.push("..");
    } else {
      parts.push(seg);
    }
  }
  const joined = parts.join("/");
  return abs ? `/${joined}` : joined;
}

/** 规范化本地工作区图片路径；空串、data/blob/http(s)/协议相对/api/static/锚点返回 null。 */
export function normalizeLocalImageSrc(rawSrc, baseDir = "") {
  if (typeof rawSrc !== "string") return null;
  let src = rawSrc.trim();
  if (!src) return null;
  if (/^(data:|blob:|https?:\/\/|\/\/|\/api\/|\/static\/|#)/i.test(src)) return null;
  if (/^file:\/\//i.test(src)) {
    src = src.replace(/^file:\/\//i, "");
    if (/^\/[A-Za-z]:\//.test(src)) src = src.slice(1);
  } else if (/^[a-z][a-z0-9+.-]*:/i.test(src)) {
    return null;
  }
  src = src.split(/[?#]/)[0];
  if (!src) return null;
  try {
    src = decodeURIComponent(src);
  } catch {
    // 非法百分号编码保留原样
  }
  const cleanBase = typeof baseDir === "string" ? baseDir.trim() : "";
  const combined = cleanBase && !src.startsWith("/") ? `${cleanBase}/${src}` : src;
  const normalized = normalizePosixPath(combined);
  return normalized || null;
}

/** 解析 `<a href="...">` 为可向 `files.locate` 查询的本地路径候选；非本地链接或异常字符返回 null。 */
export function localLinkCandidate(href, baseDir = "") {
  if (typeof href !== "string") return null;
  const trimmed = href.trim();
  if (!trimmed || trimmed.length > 512) return null;
  if (/[\u0000-\u001f\u007f]/.test(trimmed)) return null;
  const normalized = normalizeLocalImageSrc(trimmed, baseDir);
  if (!normalized || normalized.length > 512) return null;
  if (/[\u0000-\u001f\u007f]/.test(normalized)) return null;
  return normalized;
}

const md = markdownit({ html: false, linkify: true, highlight });
const defaultValidateLink = md.validateLink.bind(md);
md.validateLink = (url) => {
  if (/^file:\/\//i.test(String(url ?? "").trim())) return true;
  return defaultValidateLink(url);
};
const openLink = md.renderer.rules.link_open ?? ((tokens, i, options, env, self) => self.renderToken(tokens, i, options));
md.renderer.rules.link_open = (tokens, i, ...rest) => {
  const href = tokens[i].attrGet("href") ?? "";
  if (localLinkCandidate(href) === null) {
    tokens[i].attrSet("target", "_blank");
    tokens[i].attrSet("rel", "noopener noreferrer");
  }
  return openLink(tokens, i, ...rest);
};
const defaultRenderImage = md.renderer.rules.image ?? ((tokens, i, options, env, self) => self.renderToken(tokens, i, options));
md.renderer.rules.image = (tokens, i, options, env, self) => {
  const token = tokens[i];
  const rawSrc = token.attrGet("src") ?? "";
  token.attrSet("loading", "lazy");
  if (normalizeLocalImageSrc(rawSrc) !== null) {
    if (token.attrs) token.attrs = token.attrs.filter(([name]) => name !== "src");
    token.attrSet("data-local-src", rawSrc);
    const prevClass = token.attrGet("class");
    token.attrSet("class", prevClass ? `${prevClass} md-local-img` : "md-local-img");
  }
  return defaultRenderImage(tokens, i, options, env, self);
};
// 代码块：标题栏写语言名并带“复制”按钮（点击由下面的全局监听处理，流式重排后仍有效）
md.renderer.rules.fence = (tokens, i) => {
  const language = tokens[i].info.trim().split(/\s+/)[0];
  return `<div class="codeblock"><div class="codebar"><span>${escapeHtml(language || "文本")}</span><span>` +
    `<button type="button" data-save-code="${escapeHtml(language)}" title="把这段代码存成文件">下载</button><button type="button" data-copy-code>复制</button></span></div>` +
    `<pre><code>${highlight(tokens[i].content, language)}</code></pre></div>`;
};
// 代码块存成文件时的扩展名；围栏上直接写了文件名（```main.c）就用它
const CODE_EXTENSIONS = {
  python: "py", py: "py", javascript: "js", js: "js", typescript: "ts", ts: "ts", jsx: "jsx", tsx: "tsx", bash: "sh", sh: "sh", shell: "sh", zsh: "sh",
  json: "json", yaml: "yaml", yml: "yml", toml: "toml", ini: "ini", markdown: "md", md: "md", html: "html", xml: "xml", css: "css", sql: "sql", csv: "csv",
  c: "c", h: "h", cpp: "cpp", "c++": "cpp", cc: "cc", hpp: "hpp", cmake: "cmake", makefile: "mk", rust: "rs", rs: "rs", go: "go", java: "java", kotlin: "kt",
  swift: "swift", ruby: "rb", php: "php", lua: "lua", perl: "pl", powershell: "ps1", diff: "diff", patch: "patch",
};
const codeFileName = (language) => (/^[\w.-]+\.[A-Za-z0-9]{1,8}$/.test(language) ? language : `代码片段.${CODE_EXTENSIONS[language.toLowerCase()] ?? "txt"}`);
document.addEventListener("click", (event) => {
  const button = event.target.closest?.("[data-copy-code], [data-save-code]");
  if (!button) return;
  const code = $("pre", button.closest(".codeblock")).textContent;
  if (button.dataset.saveCode === undefined) copyText(code.replace(/\n$/, ""));
  else saveFile(codeFileName(button.dataset.saveCode), code);
});
export function markdown(text) {
  if (!text) return "";
  if (text.length <= CACHE_TEXT_LIMIT) {
    const cached = lruGet(mdCache, text);
    if (cached !== undefined) return cached;
    const html = md.render(text);
    lruSet(mdCache, text, html, MD_CACHE_MAX);
    return html;
  }
  return md.render(text);
}

/** 带行号的代码块。 */
export function codeView(text, path, start = 1) {
  const body = text.replace(/\n$/, "");
  const count = body.split("\n").length;
  const numbers = Array.from({ length: count }, (_, i) => start + i).join("\n");
  return h("div.code", {}, start ? h("pre.line-numbers", { ariaHidden: "true" }, numbers) : null,
    h("pre.hljs", { innerHTML: highlight(body, languageOf(path)) }));
}

export function diffView(text) {
  const pre = h("pre.diff");
  const heads = /^(diff --git |index |--- |\+\+\+ |Index: |new file mode|deleted file mode|similarity index|rename )/;
  for (const line of text.replace(/\n$/, "").split("\n")) {
    const kind = heads.test(line) ? "head" : line.startsWith("@@") ? "hunk" : line[0] === "+" ? "add" : line[0] === "-" ? "del" : "";
    pre.append(h("span" + (kind && "." + kind), {}, line + "\n"));
  }
  return pre;
}

export function formatElapsed(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes}m${String(total % 60).padStart(2, "0")}s`;
  return `${Math.floor(minutes / 60)}h${String(minutes % 60).padStart(2, "0")}m`;
}

/** 浏览器按键 → 与 TUI 相同的键名（ctrl+o、shift+tab、f7），两边共用一份键位设置。 */
export function keyName(event) {
  if (typeof event?.key !== "string" || !event.key) return "";
  let base = event.key.toLowerCase();
  if (["control", "shift", "alt", "meta"].includes(base)) return "";
  if (event.altKey && typeof event.code === "string" && /^Key[A-Z]$/.test(event.code)) base = event.code[3].toLowerCase();
  const names = { " ": "space", arrowup: "up", arrowdown: "down", arrowleft: "left", arrowright: "right", "/": "slash" };
  base = names[base] ?? base;
  const parts = [];
  if (event.ctrlKey) parts.push("ctrl");
  if (event.altKey) parts.push("alt");
  if (event.metaKey) parts.push("meta");
  if (event.shiftKey && (event.ctrlKey || event.altKey || base.length > 1)) parts.push("shift");
  return [...parts, base].join("+");
}

export const keyLabel = (key) =>
  key.split("+").map((part) => (part.length <= 3 && !["alt", "tab"].includes(part) ? part.toUpperCase() : part[0].toUpperCase() + part.slice(1))).join("+");

export const isFunctionKey = (key) => /(^|\+)f\d+$/.test(key);

/** 焦点在终端里时这个键是否仍归界面：只留定位面板与最大化（与 tui/keymap.py 的 works_in_terminal 一致）。 */
export const worksInTerminal = (id, key) => isFunctionKey(key) || (key.startsWith("alt+") && (id.startsWith("panel.") || id === "maximize"));

export function store(key, value) {
  if (value === undefined) {
    try { return JSON.parse(localStorage.getItem("xsgent:" + key)); } catch { return null; }
  }
  if (value === null || value === "") localStorage.removeItem("xsgent:" + key);
  else localStorage.setItem("xsgent:" + key, JSON.stringify(value));
  return value;
}
