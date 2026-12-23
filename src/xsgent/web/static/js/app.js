// 入口：连接、面板布局、事件分发、全局快捷键与状态栏。
// 布局是一棵可自由拆分的树（layout.js）：对话、终端可以开多个，会话列表、目录、Git、子代理各一个。
// “当前对话面板”是最近操作过的那个：状态栏、目录、Git、子代理、跟随工作区的终端都跟着它走。
import { api, callHere, state } from "./api.js";
import { createAuditPanel } from "./audit.js";
import { ChatPane } from "./chat.js";
import { downloadPath } from "./download.js";
import { addApproval, dropApprovals, helpDialog, pickRemote, remoteDialog, removeApproval, setApprovals, settingsDialog, showProgress } from "./dialogs.js";
import { Layout } from "./layout.js";
import { fmtRate, metricsPanel, refreshMetrics, setLiveRate, showMetrics } from "./metrics.js";
import { agentsPanel, filesPanel, gitPanel, hasUnsavedFile, initPanels, openFolder, refreshGit, refreshSessions, sessionsPanel, showSubagents } from "./panels.js";
import { TerminalPane } from "./terminal.js";
import { hintsOpen, isEditable, showHints } from "./hints.js";
import { $, attempt, copyText, h, icon, iconButton, keyLabel, keyName, openMenu, store, toast, worksInTerminal } from "./util.js";

const narrow = matchMedia("(max-width: 900px)");
const subagents = new Map(); // 会话 id → 子代理行
const metricsMap = new Map(); // 会话 id → 统计快照
let activeChat = null;
let armed = null; // 第一次按键定位面板，第二次才关闭
let root = null; // 目录面板正在显示的工作区
let ready = false; // 已经从服务端取到 hello

const chats = () => layout.ofType("chat").map((pane) => pane.instance);
const terminals = () => layout.ofType("terminal").map((pane) => pane.instance);
state.titleOf = (id) => chats().find((chat) => chat.session === id)?.meta?.title ?? "新会话";

// ---- 面板类型 -------------------------------------------------------------------

const chatHooks = {
  shared: (chat) => chats().some((other) => other !== chat && other.session === chat.session),
  changed(chat, { snapshot, previous, finished }) {
    layout.refreshHead(chat.pane.id);
    if (snapshot) {
      setApprovals(chat.session, snapshot.approvals);
      subagents.set(chat.session, snapshot.subagents);
      if (snapshot.metrics) metricsMap.set(chat.session, snapshot.metrics);
      if (previous && previous !== chat.session && !chats().some((other) => other.session === previous)) {
        dropApprovals(previous);
        subagents.delete(previous);
        metricsMap.delete(previous);
      }
      refreshSessions();
    }
    activeChat ??= chat;
    if (chat === activeChat) applyActive(Boolean(snapshot));
    if (finished) {
      refreshGit(); // 回合可能改了文件
      if (auditView.el.isConnected) auditView.refresh();
    }
    layout.save();
  },
  liveRate(chat, rate) {
    if (chat === activeChat) setLiveRate(rate);
  },
  closed(chat) {
    if (!chats().some((other) => other.session === chat.session)) {
      dropApprovals(chat.session);
      subagents.delete(chat.session);
      metricsMap.delete(chat.session);
    }
    if (activeChat !== chat) return;
    const pane = layout.panes.get(layout.active);
    activeChat = pane?.type === "chat" ? pane.instance : chats()[0] ?? null;
    applyActive(true);
  },
  runUi,
  remote: (chat, extra) => remoteDialog(null, extra, chat.leaving()),
};

const auditView = createAuditPanel(() => state.meta?.id ?? activeChat?.session ?? "");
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
  audit: { label: "审计", single: true, create: sidePanel(auditView.el, () => auditView.refresh()) },
  metrics: { label: "统计", single: true, create: sidePanel(metricsPanel, () => refreshMetrics(true)) },
};

/** 默认布局：用户用“设为默认布局”存过的优先，否则是内置的（宽屏：会话 + 对话；窄屏：只有对话）。 */
function defaultLayout() {
  const saved = store("layout-default");
  if (saved?.root && Array.isArray(saved.panes) && saved.panes.some((pane) => pane.type === "chat")) return saved;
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
  onEmpty: () => targetChat(),
  onChange() {
    drawTopbar();
    for (const terminal of terminals()) terminal.sync();
    if (!filesPanel.isConnected) root = null;
    if (filesPanel.isConnected && root !== state.meta?.root) loadRoot();
    if (gitPanel.isConnected) refreshGit();
    if (metricsPanel.isConnected) refreshMetrics(true);
  },
});
layout.solo = narrow.matches;
narrow.addEventListener("change", () => { layout.solo = narrow.matches; layout.render(); });

/** 新开一个对话面板；session 为空串时打开本目录上次的会话。 */
function addChat(session = "", options = {}) {
  // 默认分在当前对话旁边：焦点可能正停在窄窄的会话列表上
  const near = chats().includes(activeChat) ? activeChat.pane.id : layout.active;
  const pane = layout.add("chat", { session }, { near, ...options });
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

const PANEL_BUTTONS = [["sessions", "sessions"], ["files", "folder"], ["git", "git"], ["agents", "agents"], ["metrics", "metrics"], ["audit", "chart"], ["terminal", "terminal"]];

function drawTopbar() {
  if (!state.hello) return;
  const labelled = (id, text) => (state.keys[id] ? `${text}（${keyLabel(state.keys[id])}）` : text);
  const toggle = ([type, glyph]) => {
    const id = `panel.${type}`, active = layout.ofType(type).some((pane) => pane.instance.el.isConnected), { label } = types[type];
    return h("button.toggle" + (active ? ".active" : ""), {
      type: "button", "data-hint": id, title: labelled(id, `${label}面板`), ariaLabel: `${label}面板`, ariaPressed: String(active), onclick: () => runAction(id, true),
    }, icon(glyph), h("span", {}, label));
  };
  const dark = document.documentElement.dataset.theme === "dark";
  $("#topbar").replaceChildren(h("span.brand", {}, "xSgent"),
    h("button.primary", { type: "button", title: "新对话", ariaLabel: "新对话", onclick: () => { const chat = targetChat(); layout.focus(chat.pane.id); chat.newSession(); } }, icon("plus"), h("span", {}, "新对话")),
    ...PANEL_BUTTONS.map(toggle),
    h("span.spacer"),
    iconButton("layout", "分屏与布局", (event) => openMenu(event.currentTarget, [
      { icon: "chat", label: "分屏：新对话", hint: "旁边再开一个对话面板", onclick: () => addChat(state.meta?.id ?? "").newSession() },
      { icon: "copy", label: "分屏：当前会话", hint: "两处看同一会话，输入输出同步", onclick: () => { if (state.meta) addChat(state.meta.id); } },
      { icon: "terminal", label: "分屏：新终端", hint: "独立的 shell", onclick: () => layout.add("terminal", {}) },
      null,
      { icon: "check", label: "设为默认布局", hint: "记住现在的面板、方向和大小", onclick: saveDefaultLayout },
      { icon: "refresh", label: "恢复默认布局", hint: store("layout-default") ? "回到你设的默认布局" : "", onclick: resetLayout },
      ...(store("layout-default") ? [{ icon: "close", label: "清除自定义默认布局", hint: "之后恢复的是最初的布局", onclick: clearDefaultLayout }] : []),
    ])),
    iconButton(dark ? "sun" : "moon", dark ? "切换到浅色" : "切换到深色", toggleTheme, "", "theme"),
    iconButton("help", labelled("help", "快捷键与命令"), () => runAction("help", true), "", "help"),
    iconButton("settings", labelled("settings", "设置"), () => runAction("settings", true), "", "settings"));
}

/** 把现在的面板、方向和大小记为默认；对话面板不绑定具体会话，恢复时沿用当时正在看的那个。 */
function saveDefaultLayout() {
  layout.save();
  const { root, panes, active } = store(layout.key);
  store("layout-default", { root, active, panes: panes.map((pane) => (pane.type === "chat" ? { ...pane, opts: {} } : pane)) });
  toast("已把当前布局设为默认，“恢复默认布局”会回到它");
}

function clearDefaultLayout() {
  store("layout-default", null);
  toast("已清除自定义的默认布局，“恢复默认布局”会回到最初的样子");
}

async function resetLayout() {
  store(layout.key, null);
  activeChat = null;
  layout.restore(defaultLayout());
  for (const chat of chats()) await chat.open(state.meta?.id ?? "");
}

function setTheme(theme) {
  if (document.documentElement.dataset.theme === theme) return;
  document.documentElement.dataset.theme = store("theme", theme);
  for (const terminal of terminals()) terminal.setTheme();
  drawTopbar();
}

function toggleTheme() {
  setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
}

// ---- 动作与快捷键 ---------------------------------------------------------------

let opening = false;

function runAction(id, clicked = false) {
  const dialog = document.querySelector("dialog[open]");
  if (id === "settings" || id === "help") {
    if (dialog?.dataset.action === id) return void dialog.leave();
    if (dialog || opening) return;
    opening = true; // 设置要先取数据：连点时只开一个
    Promise.resolve(id === "help" ? helpDialog() : settingsDialog()).then((box) => { if (box) box.dataset.action = id; }).finally(() => { opening = false; });
    return;
  }
  if (dialog) return;
  if (id === "expand") {
    const panes = chats();
    const expand = panes.some((chat) => chat.hasCollapsed());
    for (const chat of panes) chat.setExpanded(expand);
    return;
  }
  if (id === "theme") return toggleTheme();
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
  if (panes.length === 1 && (clicked ? panes[0].instance.el.isConnected : at >= 0 && armed === type)) {
    armed = null;
    // 窄屏一次只显示一个面板：收起就是回到对话
    if (narrow.matches) return type === "chat" ? undefined : layout.focus(targetChat().pane.id);
    return layout.remove(panes[0].id);
  }
  layout.focus(panes[(at + 1) % panes.length].id);
  armed = type;
}

// 捕获阶段处理：Alt+E 等要赶在浏览器菜单之前
addEventListener("keydown", (event) => {
  if (!state.hello || event.isComposing || event.target.dataset?.recording) return;
  const key = keyName(event);
  const inTerminal = Boolean(event.target.closest?.(".term .screen"));
  const action = Object.keys(state.keys).find((id) => state.keys[id] === key);
  // Shift+Tab 只在输入框里切换权限，别处仍用于移动焦点
  const allowed = key === "shift+tab" ? event.target.classList?.contains("prompt") : true;
  if (action && allowed && (!inTerminal || worksInTerminal(action, key))) {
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

// Vimium 式：Esc 离开输入框，之后 f 贴字母标签、i 回到输入框、? 看帮助
addEventListener("keydown", (event) => {
  if (!state.hello || event.isComposing || event.defaultPrevented || event.repeat || hintsOpen()) return;
  if (event.ctrlKey || event.altKey || event.metaKey) return;
  const { target } = event, dialog = document.querySelector("dialog[open]");
  if (target.dataset?.recording || target.closest?.(".term .screen, .menu") || dialog?.classList.contains("approval")) return;
  if (isEditable(target)) {
    if (event.key !== "Escape" || dialog || (target.type === "search" && target.value)) return;
    armed = null; // 接着按对话的定位键是回到输入框，不是关掉面板
    return target.blur();
  }
  if (event.key === "f") {
    event.preventDefault();
    showHints({
      letterOf: (el) => { const key = state.keys[el.dataset.hint] ?? ""; return /^alt\+[a-z]$/.test(key) ? key[4] : null; },
      activate: (el) => {
        const { hint } = el.dataset;
        if (hint?.startsWith("panel.") && !isEditable(el)) armed = null, runAction(hint); // 只负责跳过去，不会把已打开的面板关掉
        else if (el.matches(".screen")) layout.focus(el.closest(".pane").dataset.pane);
        else return false;
        return true;
      },
    });
  } else if (dialog) return;
  else if (event.key === "i") { event.preventDefault(); const chat = targetChat(); layout.focus(chat.pane.id); }
  else if (event.key === "?") { event.preventDefault(); runAction("help"); }
});

document.addEventListener("pointerdown", (event) => {
  const frame = event.target.closest?.(".pane");
  if (frame) armed = layout.panes.get(frame.dataset.pane)?.type ?? armed;
});

// ---- 当前会话 -------------------------------------------------------------------

function loadRoot() {
  if (!state.meta || hasUnsavedFile()) return; // 编辑到一半：留着，保存或取消后再跟上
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
    showMetrics(null);
    return;
  }
  document.title = `${meta.running ? "⟳ " : ""}${meta.title ?? "新会话"} · xSgent`;
  // 标题、模型、权限各在对话面板自己的标题栏和输入区里；这里只放工作区与运行环境
  const part = (content, { glyph, className = "", title = "" } = {}) => h("span", { className, title }, glyph ? icon(glyph) : null, content);
  const noSandbox = meta.sandbox.includes("不可用");
  const m = meta.metrics ?? {};
  const cacheRate = m.cacheRate;
  const cacheCls = cacheRate === null || cacheRate === undefined ? "" : cacheRate >= 0.7 ? "add" : cacheRate >= 0.4 ? "warning" : "error";
  const metricPills = [
    h("span", {}, `${meta.usage} tok`),
    m.tokPerSec ? h("span.primary-text", {}, `⚡ ${fmtRate(m.tokPerSec)}`) : null,
    cacheRate !== null && cacheRate !== undefined ? h("span." + cacheCls, {}, `缓存 ${Math.round(cacheRate * 100)}%`) : null,
  ].filter(Boolean);
  const metricsButton = h("button.status-metrics", {
    type: "button",
    title: `打开统计可视化面板（${keyLabel(state.keys["panel.metrics"] ?? "alt+m")}）`,
    onclick: () => runAction("panel.metrics", true),
  }, icon("metrics"), ...metricPills);
  $("#status").replaceChildren(
    part(meta.place, { glyph: "folder", title: meta.root }),
    meta.remote ? part(`远程 ${meta.remote}`, { glyph: "terminal", className: "blue" }) : "",
    part(noSandbox ? "沙箱不可用" : `沙箱 ${meta.sandbox}`, { glyph: "shield", className: noSandbox ? "warning" : "", title: noSandbox ? "受限模式下的命令会被拒绝执行，可在单次调用中申请升权" : "" }),
    h("span.spacer"),
    meta.queued ? part(`排队 ${meta.queued}`, { className: "warning" }) : "",
    metricsButton,
    part(`v${state.hello.version}`));
  if (!sessionChanged && previous?.id === meta.id) return;
  if (location.hash.slice(1) !== meta.id) history.replaceState(null, "", `#${meta.id}`);
  showSubagents(subagents.get(meta.id) ?? []);
  showMetrics(metricsMap.get(meta.id) ?? null);
  if (metricsPanel.isConnected) refreshMetrics(true);
  if (previous?.root !== meta.root || previous?.remote !== meta.remote) {
    root = null;
    if (filesPanel.isConnected) loadRoot();
  }
  refreshGit();
  if (auditView.el.isConnected) auditView.refresh();
  for (const terminal of terminals()) terminal.sync();
  refreshSessions();
}

/** 需要界面配合的命令：/remote、/ssh、/download、/config、/theme 与 /copy。 */
async function runUi(chat, request) {
  if (request.ui === "download") return downloadPath(chat.session, request.path);
  if (request.ui === "config") return runAction("settings");
  if (request.ui === "theme") {
    const name = request.name === "深色" ? "dark" : request.name === "浅色" ? "light" : request.name;
    return name ? setTheme(name) : toggleTheme();
  }
  if (request.ui === "copy") return copyText(request.text);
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
  openBeside: (id) => addChat(id),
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
  metrics: ({ session, metrics }) => {
    metricsMap.set(session, metrics);
    if (session === state.meta?.id) showMetrics(metrics);
  },
};

api.addEventListener("event", ({ detail }) => {
  if (global[detail.type]) return global[detail.type](detail);
  // 会话事件：交给所有看着这个会话的对话面板（/clear 换新会话时用 from 找原来的面板）
  const session = detail.from ?? detail.session;
  for (const chat of chats()) if (chat.session === session) chat.handle(detail);
});

api.addEventListener("open", async () => {
  const previousAsset = state.assetVersion;
  state.hello = await attempt(api.call("hello"));
  if (!state.hello) return;
  const nextAsset = state.hello.assetVersion ?? "";
  if (previousAsset && nextAsset && previousAsset !== nextAsset) {
    if (!hasUnsavedFile() && !chats().some((chat) => chat.meta?.running)) {
      location.reload();
      return;
    }
    toast("界面已更新，请按 Ctrl+Shift+R 刷新页面以加载新功能。", "warning");
  }
  state.assetVersion = nextAsset;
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

// 文件拖偏了没落在目录面板上：浏览器默认会离开本页去打开它
for (const type of ["dragover", "drop"]) addEventListener(type, (event) => { if (event.dataTransfer?.types.includes("Files")) event.preventDefault(); });
addEventListener("beforeunload", (event) => { if (hasUnsavedFile()) event.preventDefault(); });

addEventListener("hashchange", () => {
  const id = location.hash.slice(1);
  if (id && id !== state.meta?.id) targetChat().open(id);
});

// 没有手动选过主题时跟随系统
document.documentElement.dataset.theme = store("theme") ?? (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
api.connect();
