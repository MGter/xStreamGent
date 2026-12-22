// 入口：连接、面板布局、事件分发、全局快捷键与状态栏。
// 布局是一棵可自由拆分的树（layout.js）：对话、终端可以开多个，会话列表、目录、Git、子代理各一个。
// “当前对话面板”是最近操作过的那个：状态栏、目录、Git、子代理、跟随工作区的终端都跟着它走。
import { api, callHere, state } from "./api.js";
import { ChatPane } from "./chat.js";
import { addApproval, dropApprovals, helpDialog, pickRemote, remoteDialog, removeApproval, setApprovals, settingsDialog, showProgress } from "./dialogs.js";
import { Layout } from "./layout.js";
import { agentsPanel, filesPanel, gitPanel, initPanels, openFolder, refreshGit, refreshSessions, sessionsPanel, showSubagents } from "./panels.js";
import { TerminalPane } from "./terminal.js";
import { $, attempt, h, keyLabel, keyName, store, toast } from "./util.js";

const narrow = matchMedia("(max-width: 900px)");
const subagents = new Map(); // 会话 id → 子代理行
let activeChat = null;
let armed = null; // 第一次按 F 键定位面板，第二次才关闭
let root = null; // 目录面板正在显示的工作区
let ready = false; // 已经从服务端取到 hello

const chats = () => layout.ofType("chat").map((pane) => pane.instance);
const terminals = () => layout.ofType("terminal").map((pane) => pane.instance);
state.titleOf = (id) => chats().find((chat) => chat.session === id)?.meta?.title ?? id?.slice(-8);

// ---- 面板类型 -------------------------------------------------------------------

const chatHooks = {
  shared: (chat) => chats().some((other) => other !== chat && other.session === chat.session),
  changed(chat, { snapshot, previous, finished }) {
    layout.refreshHead(chat.pane.id);
    if (snapshot) {
      setApprovals(chat.session, snapshot.approvals);
      subagents.set(chat.session, snapshot.subagents);
      if (previous && previous !== chat.session && !chats().some((other) => other.session === previous)) {
        dropApprovals(previous);
        subagents.delete(previous);
      }
      refreshSessions();
    }
    activeChat ??= chat;
    if (chat === activeChat) applyActive(Boolean(snapshot));
    if (finished) refreshGit(); // 回合可能改了文件
    layout.save();
  },
  closed(chat) {
    if (!chats().some((other) => other.session === chat.session)) {
      dropApprovals(chat.session);
      subagents.delete(chat.session);
    }
    if (activeChat !== chat) return;
    const pane = layout.panes.get(layout.active);
    activeChat = pane?.type === "chat" ? pane.instance : chats()[0] ?? null;
    applyActive(true);
  },
  runUi,
  remote: (chat, extra) => remoteDialog(null, extra, chat.leaving()),
};

const sidePanel = (el, onFocus) => () => ({ el, focus: () => { el.focus(); onFocus?.(); } });
const types = {
  chat: { label: "对话", duplicateHint: "再开一个面板看同一会话（输入、输出同步）", create: (pane) => new ChatPane(pane, chatHooks) },
  terminal: {
    label: "终端", duplicateHint: "复制：两处共用同一个 shell",
    create: (pane) => new TerminalPane(pane, { titled: (terminal) => layout.refreshHead(terminal.pane.id) }),
  },
  sessions: { label: "会话", single: true, create: sidePanel(sessionsPanel, refreshSessions) },
  files: { label: "目录", single: true, create: sidePanel(filesPanel, () => { if (root !== state.meta?.root) loadRoot(); }) },
  git: { label: "Git", single: true, create: sidePanel(gitPanel, refreshGit) },
  agents: { label: "子代理", single: true, create: sidePanel(agentsPanel) },
};

function defaultLayout() {
  const chat = { id: "chat", type: "chat", opts: {} };
  if (narrow.matches) return { root: { pane: "chat" }, panes: [chat], active: "chat" };
  return {
    root: { dir: "row", children: [{ pane: "sessions" }, { pane: "chat" }], sizes: [0.24, 0.76] },
    panes: [{ id: "sessions", type: "sessions" }, chat],
    active: "chat",
  };
}

const layout = new Layout($("#main"), {
  types,
  onActivate(pane) {
    if (pane.type === "chat" && pane.instance !== activeChat) {
      activeChat = pane.instance;
      applyActive(true);
    }
  },
  onChange() {
    drawTopbar();
    for (const terminal of terminals()) terminal.sync();
    if (!filesPanel.isConnected) root = null;
    if (filesPanel.isConnected && root !== state.meta?.root) loadRoot();
    if (gitPanel.isConnected) refreshGit();
  },
});
layout.solo = narrow.matches;
narrow.addEventListener("change", () => { layout.solo = narrow.matches; layout.render(); });

/** 新开一个对话面板；session 为空串时打开本目录上次的会话。 */
function addChat(session = "", options = {}) {
  const pane = layout.add("chat", { session }, options);
  if (ready) pane.instance.open(session);
  return pane.instance;
}

/** 当前对话面板；一个都没有时新开一个。 */
function targetChat() {
  if (activeChat && chats().includes(activeChat)) return activeChat;
  activeChat = chats()[0] ?? null;
  return activeChat ?? addChat(state.meta?.id ?? "");
}

// ---- 顶栏 -----------------------------------------------------------------------

function drawTopbar() {
  if (!state.hello) return;
  const items = state.hello.actions.filter(({ id }) => id.startsWith("panel.") || id === "settings" || id === "help");
  const button = (label, title, onclick, active = false) => h("button" + (active ? ".active" : ""), { type: "button", title, onclick }, label);
  $("#topbar").replaceChildren(h("b.brand", {}, "✦ xSgent"),
    ...items.map(({ id, label }) => {
      const type = id.replace("panel.", "");
      const active = id.startsWith("panel.") && layout.ofType(type).length > 0;
      const node = button([h("kbd", {}, keyLabel(state.keys[id])), ` ${label}`], "", () => runAction(id, true), active);
      if (id.startsWith("panel.")) node.ariaPressed = String(active);
      return node;
    }),
    h("span.sep"),
    button("＋ 对话", "新开一个对话面板，并新建会话", () => { const chat = addChat(state.meta?.id ?? ""); chat.newSession(); }),
    button("⧉ 同会话", "再开一个面板看当前会话：两处输入都进同一个会话，输出同步", () => { if (state.meta) addChat(state.meta.id); }),
    button("＋ 终端", "新开一个终端面板（独立的 shell）", () => layout.add("terminal", {})),
    button("↺ 布局", "恢复默认布局", resetLayout),
    h("span.spacer"),
    button(document.documentElement.dataset.theme === "dark" ? "☀ 浅色" : "☾ 深色", "切换明暗主题", toggleTheme));
}

async function resetLayout() {
  store(layout.key, null);
  activeChat = null;
  layout.restore(defaultLayout());
  for (const chat of chats()) await chat.open(state.meta?.id ?? "");
}

function toggleTheme() {
  const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = store("theme", theme);
  for (const terminal of terminals()) terminal.setTheme();
  drawTopbar();
}

// ---- 动作与快捷键 ---------------------------------------------------------------

function runAction(id, clicked = false) {
  const dialog = document.querySelector("dialog[open]");
  if (id === "settings" || id === "help") {
    if (dialog?.dataset.action === id) return dialog.close();
    if (dialog) return;
    Promise.resolve(id === "help" ? helpDialog() : settingsDialog()).then((box) => { if (box) box.dataset.action = id; });
    return;
  }
  if (dialog) return;
  if (id === "maximize") return layout.toggleMaximize();
  if (id === "permission") return void attempt(callHere("permission.cycle"));
  const type = id.replace("panel.", "");
  if (!types[type]) return;
  const panes = layout.ofType(type);
  if (!panes.length) {
    if (type === "chat") addChat(state.meta?.id ?? "");
    else layout.add(type, {});
    armed = type;
    return;
  }
  // 同类有多个面板（多个对话 / 终端）：依次切换；已定位在唯一的那个上时再按一次就关掉
  const at = panes.findIndex((pane) => pane.id === layout.active);
  if (at >= 0 && (armed === type || clicked) && panes.length === 1 && !narrow.matches) {
    armed = null;
    return layout.remove(panes[0].id);
  }
  layout.focus(panes[(at + 1) % panes.length].id);
  armed = type;
}

// 捕获阶段处理：F1、F3、F5 等要赶在浏览器默认行为之前
addEventListener("keydown", (event) => {
  if (!state.hello || event.isComposing || event.target.dataset?.recording) return;
  const key = keyName(event);
  const inTerminal = Boolean(event.target.closest?.(".term .screen"));
  const action = Object.keys(state.keys).find((id) => state.keys[id] === key);
  // Shift+Tab 只在输入框里切换权限，别处仍用于移动焦点
  const allowed = key === "shift+tab" ? event.target.classList?.contains("prompt") : true;
  if (action && allowed && (!inTerminal || /(^|\+)f\d+$/.test(key))) {
    event.preventDefault();
    if (!event.repeat) runAction(action);
  } else if (key === "ctrl+c" && !inTerminal && !document.querySelector("dialog[open]")) {
    const chat = chats().find((item) => item.el.contains(event.target)) ?? activeChat;
    if (!chat?.meta?.running) return;
    const field = event.target;
    const selected = String(getSelection()) || (field.selectionStart ?? 0) !== (field.selectionEnd ?? 0);
    if (!selected) { event.preventDefault(); chat.interrupt(); }
  }
}, true);

document.addEventListener("pointerdown", (event) => {
  const frame = event.target.closest?.(".pane");
  if (frame) armed = layout.panes.get(frame.dataset.pane)?.type ?? armed;
});

// ---- 当前会话 -------------------------------------------------------------------

function loadRoot() {
  if (!state.meta) return;
  root = state.meta.root;
  openFolder("");
}

/** 当前对话面板换了（或它的会话、状态变了）：状态栏与侧边面板跟上。 */
function applyActive(sessionChanged) {
  const meta = activeChat?.meta ?? null;
  const previous = state.meta;
  state.meta = meta;
  if (!meta) {
    $("#status").replaceChildren();
    showSubagents([]);
    return;
  }
  document.title = `${meta.running ? "⟳ " : ""}${meta.title ?? "新会话"} · xSgent`;
  const part = (content, className = "") => h("span", { className }, content);
  $("#status").replaceChildren(
    part(meta.title ?? "新会话", "title"), part(meta.model, "blue"),
    h("button.perm." + meta.permission.level, { type: "button", title: `切换权限（${keyLabel(state.keys.permission)}）`, onclick: () => runAction("permission") }, meta.permission.label),
    meta.remote ? part(`⇄ ${meta.remote}`, "blue") : "", part(`用量 ${meta.usage}`), part(meta.place), part(`沙箱 ${meta.sandbox}`),
    meta.queued ? part(`排队 ${meta.queued}`, "warning") : "",
    chats().length > 1 ? part(`${chats().length} 个对话面板`, "dim") : "");
  if (!sessionChanged && previous?.id === meta.id) return;
  if (location.hash.slice(1) !== meta.id) history.replaceState(null, "", `#${meta.id}`);
  showSubagents(subagents.get(meta.id) ?? []);
  if (previous?.root !== meta.root || previous?.remote !== meta.remote) {
    root = null;
    if (filesPanel.isConnected) loadRoot();
  }
  refreshGit();
  for (const terminal of terminals()) terminal.sync();
  refreshSessions();
}

/** 需要界面配合的命令：/remote 与 /ssh。 */
async function runUi(chat, request) {
  if (request.ui === "ssh") {
    const pane = layout.ofType("terminal")[0] ?? layout.add("terminal", {});
    layout.focus(pane.id);
    if (request.target) pane.instance.openTarget(request.target === "local" ? "" : request.target);
    return;
  }
  const extra = chat.leaving();
  const snapshot = request.ui === "remote.connect" ? await remoteDialog(request.form, null, extra)
    : request.ui === "remote.off" ? await attempt(chat.call("remote.off"))
    : request.path ? await attempt(chat.call("remote.choose", { path: request.path, ...extra }))
    : await pickRemote("", extra);
  if (snapshot) chat.showSnapshot(snapshot);
}

initPanels({
  openSession(id) {
    const chat = targetChat();
    layout.focus(chat.pane.id);
    if (id !== chat.session) chat.open(id);
  },
  newSession(cwd) {
    const chat = targetChat();
    layout.focus(chat.pane.id);
    chat.newSession(cwd);
  },
  openSessions: () => new Set(chats().map((chat) => chat.session)),
});

// ---- 服务端事件 -----------------------------------------------------------------

let sessionsTimer = 0;
const global = {
  sessions: () => {
    if (!sessionsPanel.isConnected) return;
    clearTimeout(sessionsTimer); // 状态变化常成批到来：合并成一次刷新
    sessionsTimer = setTimeout(refreshSessions, 250);
  },
  toast: ({ text, level }) => toast(text, level),
  progress: ({ text }) => showProgress(text),
  keys: ({ keys }) => { state.keys = keys; drawTopbar(); },
  approval: ({ session, approval }) => addApproval(session, approval),
  "approval.done": ({ id }) => removeApproval(id),
  subagents: ({ session, rows }) => {
    subagents.set(session, rows);
    if (session === state.meta?.id) showSubagents(rows);
  },
};

api.addEventListener("event", ({ detail }) => {
  if (global[detail.type]) return global[detail.type](detail);
  // 会话事件：交给所有看着这个会话的对话面板（/clear 换新会话时用 from 找原来的面板）
  const session = detail.from ?? detail.session;
  for (const chat of chats()) if (chat.session === session) chat.handle(detail);
});

api.addEventListener("open", async () => {
  state.hello = await attempt(api.call("hello"));
  if (!state.hello) return;
  state.keys = state.hello.keys;
  if (!ready) {
    layout.restore(defaultLayout());
    ready = true;
  }
  drawTopbar();
  // （重新）连上后服务端不记得这个页面看着哪些会话：逐个重新打开，先打开地址里指定的
  const wanted = location.hash.slice(1);
  const list = chats();
  const first = list.find((chat) => chat.pane.id === layout.active) ?? list[0];
  for (const chat of list) {
    const useHash = chat === first && wanted && !list.some((other) => other.session === wanted);
    await chat.open(useHash ? wanted : chat.session, chat.session);
  }
  if (!list.length) drawTopbar();
});

addEventListener("hashchange", () => {
  const id = location.hash.slice(1);
  if (id && id !== state.meta?.id) targetChat().open(id);
});

document.documentElement.dataset.theme = store("theme") ?? "dark";
api.connect();
