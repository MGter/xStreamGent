// 入口：连接、会话切换、面板布局、全局快捷键与状态栏。
import { api, callHere, state } from "./api.js";
import { appendDelta, initChat, interrupt, refreshBanner, refreshChat, showStatus, showTranscript, upsertItem } from "./chat.js";
import { addApproval, helpDialog, pickRemote, remoteDialog, removeApproval, setApprovals, settingsDialog, showProgress } from "./dialogs.js";
import { initPanels, openFolder, refreshGit, refreshSessions, showSubagents } from "./panels.js";
import { focusTerminal, openTerminal, setTerminalTheme, syncTerminal } from "./terminal.js";
import { $, attempt, h, keyLabel, keyName, store, toast } from "./util.js";

const PANELS = ["sessions", "chat", "files", "git", "agents", "terminal"];
const narrow = matchMedia("(max-width: 900px)");
const layout = { open: ["sessions", "chat"], sizes: {}, ...store("layout") };
if (narrow.matches) layout.open = ["chat"];
let maximized = null;
let armed = null; // 第一次按 F 键定位面板，第二次才关闭
let root = null; // 目录、Git 面板正在显示的工作区

// ---- 面板 -----------------------------------------------------------------------

function applyLayout() {
  const visible = maximized ? [maximized] : layout.open;
  for (const name of PANELS) $("#" + name).hidden = !visible.includes(name);
  $("#center").hidden = !visible.includes("chat") && !visible.includes("terminal");
  $("#right").hidden = !["files", "git", "agents"].some((name) => visible.includes(name));
  const shown = (id) => !$("#" + id).hidden;
  $('[data-resize="sessions"]').hidden = !(shown("sessions") && (shown("center") || shown("right")));
  $('[data-resize="right"]').hidden = !(shown("right") && shown("center"));
  $('[data-resize="terminal"]').hidden = !(shown("chat") && shown("terminal"));
  for (const [name, size] of Object.entries(layout.sizes)) document.body.style.setProperty(`--${name}`, `${size}px`);
  drawTopbar();
  if (!narrow.matches) store("layout", layout);
  syncTerminal();
}

function drawTopbar() {
  const items = state.hello.actions.filter(({ id }) => id.startsWith("panel.") || id === "settings" || id === "help");
  $("#topbar").replaceChildren(h("b.brand", {}, "✦ xSgent"),
    ...items.map(({ id, label }) => {
      const panel = id.replace("panel.", "");
      const active = layout.open.includes(panel);
      const onclick = () => (id.startsWith("panel.") ? (active && !narrow.matches ? closePanel(panel) : openPanel(panel)) : runAction(id));
      const node = h("button" + (active ? ".active" : ""), { type: "button", onclick }, h("kbd", {}, keyLabel(state.keys[id])), ` ${label}`);
      if (id.startsWith("panel.")) node.ariaPressed = String(active);
      return node;
    }),
    h("span.spacer"),
    h("button", { type: "button", title: "切换明暗主题", onclick: toggleTheme }, document.documentElement.dataset.theme === "dark" ? "☀ 浅色" : "☾ 深色"));
}

function openPanel(name) {
  if (maximized && maximized !== name) maximized = null;
  if (narrow.matches) layout.open = [name]; // 窄屏一次只放一个面板
  else if (!layout.open.includes(name)) layout.open.push(name);
  applyLayout();
  armed = name;
  if (name === "chat") $("#prompt").focus();
  else if (name === "terminal") focusTerminal();
  else $("#" + name).focus();
  if (name === "sessions") refreshSessions();
  if (name === "files" && root !== state.meta?.root) loadRoot();
  if (name === "git") refreshGit();
}

function closePanel(name) {
  if (maximized === name) maximized = null;
  layout.open = layout.open.filter((item) => item !== name);
  if (!layout.open.length) layout.open = ["chat"];
  armed = null;
  applyLayout();
  if (layout.open.includes("chat")) $("#prompt").focus();
}

const panelOf = (node) => PANELS.find((name) => $("#" + name).contains(node));

function runAction(id) {
  const dialog = document.querySelector("dialog[open]");
  if (id === "settings" || id === "help") {
    if (dialog?.dataset.action === id) return dialog.close();
    if (dialog) return;
    Promise.resolve(id === "help" ? helpDialog() : settingsDialog()).then((box) => { if (box) box.dataset.action = id; });
    return;
  }
  if (dialog) return;
  if (id === "maximize") {
    const current = panelOf(document.activeElement) ?? "chat";
    maximized = maximized ? null : current;
    applyLayout();
  } else if (id === "permission") {
    attempt(callHere("permission.cycle"));
  } else {
    const name = id.replace("panel.", "");
    const focused = panelOf(document.activeElement) === name;
    if (armed === name && focused && layout.open.includes(name)) closePanel(name);
    else openPanel(name);
  }
}

// 捕获阶段处理：F1、F3、F5 等要赶在浏览器默认行为之前
addEventListener("keydown", (event) => {
  if (!state.hello || event.isComposing || event.target.dataset?.recording) return;
  const key = keyName(event);
  const inTerminal = $("#terminal .screen").contains(event.target);
  const action = Object.keys(state.keys).find((id) => state.keys[id] === key);
  // Shift+Tab 只在输入框里切换权限，别处仍用于移动焦点
  const allowed = key === "shift+tab" ? event.target.id === "prompt" : true;
  if (action && allowed && (!inTerminal || /(^|\+)f\d+$/.test(key))) {
    event.preventDefault();
    if (!event.repeat) runAction(action);
  } else if (key === "ctrl+c" && !inTerminal && state.meta?.running && !document.querySelector("dialog[open]")) {
    const field = event.target;
    const selected = String(getSelection()) || (field.selectionStart ?? 0) !== (field.selectionEnd ?? 0);
    if (!selected) { event.preventDefault(); interrupt(); }
  }
}, true);

document.addEventListener("pointerdown", (event) => { armed = panelOf(event.target) ?? armed; });

for (const handle of document.querySelectorAll(".handle")) {
  handle.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    handle.setPointerCapture(event.pointerId);
    const name = handle.dataset.resize;
    const box = (name === "terminal" ? $("#center") : $("#main")).getBoundingClientRect();
    handle.onpointermove = (move) => {
      const size = name === "sessions" ? move.clientX - box.left : name === "right" ? box.right - move.clientX : box.bottom - move.clientY;
      layout.sizes[name] = Math.round(Math.max(120, Math.min(size, (name === "terminal" ? box.height : box.width) * 0.75)));
      document.body.style.setProperty(`--${name}`, `${layout.sizes[name]}px`);
    };
    handle.onpointerup = () => { handle.onpointermove = handle.onpointerup = null; store("layout", layout); };
  });
}

function toggleTheme() {
  const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = store("theme", theme);
  setTerminalTheme();
  drawTopbar();
}

// ---- 会话 -----------------------------------------------------------------------

function loadRoot() {
  root = state.meta.root;
  openFolder("");
}

function applyMeta(meta) {
  const previous = state.meta;
  state.meta = meta;
  document.title = `${meta.running ? "⟳ " : ""}${meta.title ?? "新会话"} · xSgent`;
  const part = (content, className = "") => h("span", { className }, content);
  $("#status").replaceChildren(
    part(meta.title ?? "新会话", "title"), part(meta.model, "blue"),
    h("button.perm." + meta.permission.level, { type: "button", title: `切换权限（${keyLabel(state.keys.permission)}）`, onclick: () => runAction("permission") }, meta.permission.label),
    meta.remote ? part(`⇄ ${meta.remote}`, "blue") : "", part(`用量 ${meta.usage}`), part(meta.place), part(`沙箱 ${meta.sandbox}`),
    meta.queued ? part(`排队 ${meta.queued}`, "warning") : "");
  refreshChat();
  if (previous?.id === meta.id) refreshBanner();
  if (previous?.running && !meta.running) refreshGit(); // 回合可能改了文件
}

function showSnapshot(snapshot) {
  const rootChanged = state.meta?.root !== snapshot.meta.root || state.meta?.remote !== snapshot.meta.remote;
  applyMeta(snapshot.meta);
  history.replaceState(null, "", `#${snapshot.meta.id}`);
  showTranscript(snapshot.items);
  showStatus(snapshot.status);
  showSubagents(snapshot.subagents);
  setApprovals(snapshot.approvals);
  if (rootChanged) {
    root = null;
    if (!$("#files").hidden) loadRoot();
  }
  refreshGit();
  syncTerminal();
  refreshSessions();
}

async function openSession(id) {
  if (narrow.matches && layout.open[0] === "sessions") openPanel("chat");
  try {
    showSnapshot(await api.call("session.open", { session: id }));
  } catch (error) {
    if (error.extra?.remote) { // 远端会话：先连上它所在的机器
      const snapshot = await remoteDialog(null, error.extra);
      if (snapshot) showSnapshot(snapshot);
      else if (!state.meta) openSession("");
      return;
    }
    toast(error.message, "error");
    if (id && !state.meta) openSession(""); // 地址里的会话已不存在：退回默认会话
  }
}

/** 需要界面配合的命令：/remote 与 /ssh。 */
async function runUi(request) {
  if (request.ui === "ssh") {
    openPanel("terminal");
    if (request.target) openTerminal(request.target === "local" ? "" : request.target);
    return;
  }
  const snapshot = request.ui === "remote.connect" ? await remoteDialog(request.form)
    : request.ui === "remote.off" ? await attempt(api.call("remote.off"))
    : request.path ? await attempt(api.call("remote.choose", { path: request.path }))
    : await pickRemote("");
  if (snapshot) showSnapshot(snapshot);
}

let sessionsTimer = 0;
const handlers = {
  item: ({ item }) => upsertItem(item),
  delta: ({ id, text }) => appendDelta(id, text),
  status: ({ status }) => showStatus(status),
  meta: ({ meta }) => applyMeta(meta),
  subagents: ({ rows }) => showSubagents(rows),
  approval: ({ approval }) => addApproval(approval),
  "approval.done": ({ id }) => removeApproval(id),
  sessions: () => {
    if ($("#sessions").hidden) return;
    clearTimeout(sessionsTimer); // 状态变化常成批到来：合并成一次刷新
    sessionsTimer = setTimeout(refreshSessions, 250);
  },
  switch: ({ snapshot }) => showSnapshot(snapshot),
  closed: ({ text }) => { toast(text, "warning"); state.meta = null; openSession(""); },
  toast: ({ text, level }) => toast(text, level),
  progress: ({ text }) => showProgress(text),
  keys: ({ keys }) => { state.keys = keys; drawTopbar(); },
};

api.addEventListener("event", ({ detail }) => {
  if (detail.session && detail.session !== state.meta?.id) return; // 刚切走的会话的尾巴
  handlers[detail.type]?.(detail);
});

api.addEventListener("open", async () => {
  state.hello = await attempt(api.call("hello"));
  if (!state.hello) return;
  state.keys = state.hello.keys;
  applyLayout();
  await openSession(state.meta?.id ?? location.hash.slice(1));
});

addEventListener("hashchange", () => {
  const id = location.hash.slice(1);
  if (id && id !== state.meta?.id) openSession(id);
});

document.documentElement.dataset.theme = store("theme") ?? "dark";
initChat({ showSnapshot, runUi });
initPanels({ openSession, showSnapshot });
api.connect();
