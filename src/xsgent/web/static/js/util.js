// 通用小工具：建元素、提示、剪贴板、Markdown 与代码高亮、按键名。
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

export function toast(text, level = "info") {
  const node = h("div.toast." + level, { onclick: () => node.remove() }, text);
  $("#toasts").append(node);
  setTimeout(() => node.remove(), level === "info" ? 4000 : 9000);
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

const escapeHtml = (text) => text.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const HIGHLIGHT_LIMIT = 300_000; // 超过这么多字符就不高亮，避免卡住页面

export function highlight(text, language) {
  if (!language || text.length > HIGHLIGHT_LIMIT || !hljs.getLanguage(language)) return escapeHtml(text);
  return hljs.highlight(text, { language, ignoreIllegals: true }).value;
}

export const languageOf = (path) => path.split("/").pop().split(".").pop().toLowerCase();

const md = markdownit({ html: false, linkify: true, highlight });
const openLink = md.renderer.rules.link_open ?? ((tokens, i, options, env, self) => self.renderToken(tokens, i, options));
md.renderer.rules.link_open = (tokens, i, ...rest) => {
  tokens[i].attrSet("target", "_blank");
  tokens[i].attrSet("rel", "noopener noreferrer");
  return openLink(tokens, i, ...rest);
};
export const markdown = (text) => md.render(text);

/** 带行号的代码块。 */
export function codeView(text, path, start = 1) {
  const body = text.replace(/\n$/, "");
  const count = body.split("\n").length;
  const numbers = Array.from({ length: count }, (_, i) => start + i).join("\n");
  return h("div.code", {}, start ? h("pre.gutter", { ariaHidden: "true" }, numbers) : null,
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
  let base = event.key.toLowerCase();
  if (["control", "shift", "alt", "meta"].includes(base)) return "";
  if (event.altKey && /^Key[A-Z]$/.test(event.code)) base = event.code[3].toLowerCase();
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

export function store(key, value) {
  if (value === undefined) {
    try { return JSON.parse(localStorage.getItem("xsgent:" + key)); } catch { return null; }
  }
  if (value === null || value === "") localStorage.removeItem("xsgent:" + key);
  else localStorage.setItem("xsgent:" + key, JSON.stringify(value));
  return value;
}
