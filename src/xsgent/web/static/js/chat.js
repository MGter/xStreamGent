// 对话面板：消息流、工具行、活动状态、斜杠菜单与输入框。
import { api, callHere, state } from "./api.js";
import { $, attempt, codeView, copyText, diffView, formatElapsed, h, markdown, store, toast } from "./util.js";

const transcript = $("#transcript");
const prompt = $("#prompt");
const nodes = new Map(); // 条目 id → {item, node}
const dirty = new Set(); // 正在流式输出、等待重新排版的条目
let hooks = {}; // app.js 提供：showSnapshot、runUi

export function initChat(options) {
  hooks = options;
}

// ---- 消息流 -------------------------------------------------------------------

const atBottom = () => transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 60;

function keepBottom(change) {
  const stick = atBottom();
  change();
  if (stick) transcript.scrollTop = transcript.scrollHeight;
}

/** 工具行的展开内容；load 返回服务端给的完整参数与结果。 */
function toolDetails(details) {
  const { format, text, header, path, start } = details;
  const body = format === "diff" ? diffView(text)
    : format === "code" ? codeView(text, path, start)
    : h("pre", {}, text || "（空输出）");
  return h("div.tool-details", {},
    details.arguments ? h("details", {}, h("summary", {}, "调用参数"), h("pre", {}, details.arguments)) : null,
    header ? h("div.dim", {}, header) : null, body);
}

function toolNode(item, load) {
  const open = async () => {
    const existing = $(".tool-details", node);
    if (existing) return existing.remove();
    if (item.status === "running") return;
    const details = await attempt(load(item.id));
    if (details && !$(".tool-details", node)) node.append(toolDetails(details));
  };
  const node = h("div.tool." + (item.status || "idle"), {},
    h("button.tool-line", { type: "button", onclick: open, title: "点击展开或收起" },
      h("span.dot", {}, item.status === "running" ? "◐" : "●"),
      h("b", {}, item.name),
      item.elapsed ? h("span.dim", {}, item.elapsed) : null,
      h("span.dim.args", {}, item.args),
      item.summary ? h("span.summary", {}, "· " + item.summary) : null));
  return node;
}

function messageNode(item, actions) {
  const user = item.kind === "user";
  const tools = actions && h("span.actions", {},
    h("button", { type: "button", onclick: () => copyText(item.text) }, "复制"),
    h("button", { type: "button", onclick: () => insertText(user ? item.text : quote(item.text)) }, user ? "填回输入框" : "引用"),
    h("button", { type: "button", onclick: () => fork(item.id) }, user ? "从这里重新提问" : "从这里分支"));
  const body = user ? h("div.body.plain", {}, item.text) : h("div.body.markdown", { innerHTML: markdown(item.text) });
  return h("article." + item.kind, {}, h("header", {}, user ? "● " : "✦ ", h("b", {}, item.name), tools), body);
}

function systemNode(item) {
  const icon = { info: "◈", notice: "!", warning: "⚠", error: "✗" }[item.level] ?? "◈";
  const [first, ...rest] = item.text.split("\n");
  if (!rest.length) return h("div.system." + item.level, {}, `${icon} ${first}`);
  // 短的命令输出直接展开；系统提示词、思考过程等长文折叠
  const open = rest.length <= 14 && !first.includes("点击展开");
  return h("details.system." + item.level, { open }, h("summary", {}, `${icon} ${first}`), h("pre", {}, rest.join("\n")));
}

export function itemNode(item, { load, actions = true } = {}) {
  if (item.kind === "tool") return toolNode(item, load ?? ((id) => callHere("item", { item: id })));
  if (item.kind === "usage") return h("div.usage", {}, "✻ " + item.text);
  if (item.kind === "system") return systemNode(item);
  return messageNode(item, actions);
}

function banner() {
  const { meta, hello } = state;
  const row = (label, ...content) => h("div", {}, h("span.dim", {}, label), ...content);
  return h("section.banner", {},
    h("h2", {}, `✦ xSgent v${hello.version}`),
    row("模型", h("b", {}, meta.model)),
    row("权限", h("span.perm." + meta.permission.level, {}, meta.permission.label), h("span.dim", {}, ` · 沙箱 ${meta.sandbox}`)),
    row("目录", h("span.blue", {}, (meta.remote ? `⇄ ${meta.remote}:` : "") + meta.place)),
    row("会话", meta.id + (meta.title ? ` · ${meta.title}` : "")));
}

export function showTranscript(items) {
  nodes.clear();
  dirty.clear();
  transcript.replaceChildren(banner());
  for (const item of items) upsertItem(item);
  transcript.scrollTop = transcript.scrollHeight;
  resetInput();
}

export function refreshBanner() {
  $(".banner", transcript)?.replaceWith(banner());
}

export function upsertItem(item) {
  keepBottom(() => {
    const node = itemNode(item);
    const existing = nodes.get(item.id);
    if (existing) existing.node.replaceWith(node);
    else transcript.append(node);
    nodes.set(item.id, { item, node });
  });
}

let flushTimer = 0;
export function appendDelta(id, text) {
  const entry = nodes.get(id);
  if (!entry) return;
  entry.item.text += text;
  dirty.add(id);
  // 流式输出按固定节奏整体重排，不跟着每个字刷新
  flushTimer ||= setTimeout(() => {
    flushTimer = 0;
    keepBottom(() => {
      for (const key of dirty) {
        const { item, node } = nodes.get(key);
        $(".body", node).innerHTML = markdown(item.text);
      }
      dirty.clear();
    });
  }, 90);
}

const quote = (text) => text.trim().split("\n").map((line) => "> " + line).join("\n") + "\n\n";

async function fork(item) {
  const snapshot = await attempt(callHere("session.fork", { item }));
  if (!snapshot) return;
  hooks.showSnapshot(snapshot);
  if (snapshot.draft) setPrompt(snapshot.draft);
  toast("已分支为新会话，原会话不受影响");
}

// ---- 活动状态、目标与建议 --------------------------------------------------------

let status = null;
let statusAt = 0;
const SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏";

export function showStatus(next) {
  status = next;
  statusAt = performance.now();
  drawStatus();
}

function drawStatus() {
  const bar = $("#activity");
  bar.hidden = !status?.active;
  if (bar.hidden) return;
  const passed = status.waiting ? 0 : (performance.now() - statusAt) / 1000;
  const glyph = status.waiting ? "⏸" : SPINNER[Math.floor(performance.now() / 100) % SPINNER.length];
  bar.classList.toggle("waiting", status.waiting);
  bar.replaceChildren(h("b", {}, `${glyph} ${status.label}`),
    h("span.dim", {}, status.waiting ? ` · 本轮 ${formatElapsed(status.turn)} · 等待确认（计时已暂停）`
      : ` ${formatElapsed(status.phase + passed)} · 本轮 ${formatElapsed(status.turn + passed)}`));
}
setInterval(() => status?.active && drawStatus(), 100);

export function refreshChat() {
  const { goal, running, suggesting } = state.meta;
  const bar = $("#goal");
  bar.hidden = !goal;
  if (goal) bar.replaceChildren(h("b", {}, `⊙ 目标（${goal.status}）`), h("span.dim", {}, ` ${goal.detail} · `), goal.text);
  $("#stop").hidden = !running;
  $("#prefix").textContent = running ? "…" : "❯";
  const box = $("#suggestions");
  const items = state.meta.suggestions;
  box.hidden = !suggesting && !items.length;
  box.replaceChildren(...(suggesting ? [h("span.dim", {}, "✦ 正在生成下一问建议…")]
    : items.map((text) => h("button", { type: "button", onclick: () => setPrompt(text) }, text))));
}

// ---- 输入框 ---------------------------------------------------------------------

let menu = []; // 斜杠候选
let picked = -1; // 当前选中的候选
let cycled = null; // Tab 循环时最近一次填入的值
let history = [];
let historyIndex = null;
let draft = "";

function resize() {
  prompt.style.height = "auto";
  prompt.style.height = `${Math.min(prompt.scrollHeight, innerHeight * 0.4)}px`;
}

export function setPrompt(text) {
  prompt.value = text;
  prompt.focus();
  prompt.setSelectionRange(text.length, text.length);
  onEdited();
}

export function insertText(text) {
  setPrompt(prompt.value ? `${prompt.value.trimEnd()}\n${text}` : text);
}

function resetInput() {
  history = [...nodes.values()].filter(({ item }) => item.kind === "user").map(({ item }) => item.text);
  historyIndex = null;
  prompt.value = store("draft:" + state.meta.id) ?? "";
  onEdited();
}

function onEdited() {
  resize();
  cycled = null;
  if (state.meta) store("draft:" + state.meta.id, prompt.value);
  refreshMenu();
}

async function refreshMenu() {
  const line = prompt.value;
  if (!line.startsWith("/") || line.includes("\n")) return showMenu([]);
  const items = await callHere("complete", { line }).catch(() => []);
  if (prompt.value !== line) return; // 等结果时又输入了内容：以新的为准
  showMenu(items.length === 1 && items[0].value === line ? [] : items);
}

function showMenu(items) {
  menu = items;
  picked = items.length ? 0 : -1;
  drawMenu();
}

function drawMenu() {
  const box = $("#slash-menu");
  box.hidden = !menu.length;
  box.replaceChildren(...menu.map((item, index) =>
    h("div" + (index === picked ? ".active" : ""), {
      role: "option",
      ariaSelected: String(index === picked),
      onmousedown: (event) => { event.preventDefault(); accept(index); },
    }, h("b", {}, item.label), h("span.dim", {}, item.text))));
  $(".active", box)?.scrollIntoView({ block: "nearest" });
}

/** 填入一个候选；保留菜单，继续按 Tab 切到下一个。 */
function accept(index) {
  picked = index;
  prompt.value = cycled = menu[index].value;
  resize();
  store("draft:" + state.meta.id, prompt.value);
  drawMenu();
}

function complete() {
  if (!prompt.value || (cycled !== null && state.meta.suggestions.includes(cycled))) {
    const items = state.meta.suggestions;
    if (!items.length) return;
    prompt.value = cycled = items[(items.indexOf(cycled) + 1) % items.length];
    resize();
  } else if (menu.length) {
    accept(cycled === null ? picked : (picked + 1) % menu.length);
  }
}

function browseHistory(step) {
  if (historyIndex === null) {
    if (step > 0 || !history.length) return false;
    draft = prompt.value;
    historyIndex = history.length;
  }
  const next = historyIndex + step;
  if (next < 0) return true;
  historyIndex = next >= history.length ? null : next;
  prompt.value = historyIndex === null ? draft : history[historyIndex];
  resize();
  return true;
}

async function submit() {
  const text = prompt.value.trim();
  if (!text) return;
  const session = state.meta.id;
  let result;
  try {
    result = await api.call("input", { session, text });
  } catch (error) {
    return toast(error.message, "error"); // 没发出去：原文留在输入框
  }
  if (state.meta.id === session && prompt.value.trim() === text) {
    prompt.value = "";
    onEdited();
  }
  store("draft:" + session, null);
  if (history.at(-1) !== text) history.push(text);
  historyIndex = null;
  transcript.scrollTop = transcript.scrollHeight;
  if (result.ui) hooks.runUi(result);
}

export const interrupt = () => attempt(callHere("interrupt"));

prompt.addEventListener("input", () => { historyIndex = null; onEdited(); });
prompt.addEventListener("keydown", (event) => {
  if (event.isComposing || event.keyCode === 229) return; // 输入法选词中
  const plain = !event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey;
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    submit();
  } else if (event.key === "Tab" && plain) {
    event.preventDefault();
    complete();
  } else if (event.key === "Escape" && menu.length) {
    showMenu([]);
  } else if (plain && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
    const step = event.key === "ArrowUp" ? -1 : 1;
    if (menu.length) {
      event.preventDefault();
      accept((picked + (cycled === null && step > 0 ? 0 : step) + menu.length) % menu.length);
      return;
    }
    // 多行输入里先移动光标，到了首/末行再翻历史
    const { selectionStart: at, value } = prompt;
    const edge = step < 0 ? !value.slice(0, at).includes("\n") : !value.slice(at).includes("\n");
    if (edge && browseHistory(step)) event.preventDefault();
  }
});
$("#composer").addEventListener("submit", (event) => { event.preventDefault(); submit(); });
$("#stop").addEventListener("click", interrupt);
