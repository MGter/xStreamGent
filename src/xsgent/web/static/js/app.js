// 入口：反重力 / DSH 风格三栏工作台。
// 左侧：项目与会话树（可展开/收起、调整宽度、按项目新建会话、底部设置与环境）。
// 中间：对话主画布（单对话去边框居中阅读；仍支持在中间分屏开多个对话面板）。
// 右侧：可展开/收起、可最大化的检查器（顶部搜索栏、总览、目录与内联预览、Git、终端、子代理、统计、审计）。
import { api, callHere, state } from "./api.js";
import { createAuditPanel } from "./audit.js";
import { openAvatarDialog, setAvatars } from "./avatars.js";
import { ChatPane, invalidatePrefetch, prefetchSession } from "./chat.js";
import { downloadPath } from "./download.js";
import { addApproval, dropApprovals, helpDialog, pickRemote, promptText, remoteDialog, removeApproval, setApprovals, settingsDialog, showProgress } from "./dialogs.js";
import { hintsOpen, isEditable, showHints } from "./hints.js";
import { bindSplitter, Inspector } from "./inspector.js";
import { Layout } from "./layout.js";
import { metricsPanel, refreshMetrics, setLiveRate, showMetrics } from "./metrics.js";
import { agentsPanel, filesPanel, focusSessionSearch, getSessionRows, gitPanel, hasUnsavedFile, initPanels, markActiveSessions, newSessionIn, openFile, openFolder, refreshGit, refreshSchedules, refreshSessions, sessionsPanel, setSchedules, setWorkspaceOrder, showSubagents } from "./panels.js";
import { TerminalPane } from "./terminal.js";
import { $, attempt, copyText, h, icon, iconButton, keyLabel, keyName, openMenu, store, toast, worksInTerminal } from "./util.js";

const narrow = matchMedia("(max-width: 900px)");
const subagents = new Map(); // 会话 id → 子代理行
const metricsMap = new Map(); // 会话 id → 统计快照
let activeChat = null;
let root = null; // 目录面板正在显示的工作区
let ready = false; // 已经从服务端取到 hello
let switchingSession = false; // 切会话期间抑制 onPanelChange / applyShellState 重复触发 RPC 与重绘

// 三栏折叠/展开与宽度状态（记住用户偏好）
const ui = {
  leftOpen: store("left-open") ?? !narrow.matches,
  rightOpen: store("right-open") ?? !narrow.matches,
  rightMax: false,
  leftWidth: store("left-width") ?? 268,
  rightWidth: store("right-width") ?? 380,
};

const leftSidebar = $("#left-sidebar");
const leftSplitter = $("#left-splitter");
const centerStage = $("#center-stage");
const rightSplitter = $("#right-splitter");
const rightSidebar = $("#right-sidebar");
const backdrop = $("#shell-backdrop");
const shell = $("#shell");

const chats = () => layout.ofType("chat").map((pane) => pane.instance);
state.titleOf = (id) => chats().find((chat) => chat.session === id)?.meta?.title ?? "新会话";

// ---- 审计面板 -------------------------------------------------------------------

const auditView = createAuditPanel(() => state.meta?.id ?? activeChat?.session ?? "");

// ---- 中间对话区（保留自由分屏多对话能力） ---------------------------------------

const chatHooks = {
  shared: (chat) => chats().some((other) => other !== chat && other.session === chat.session),
  changed(chat, { snapshot, previous, finished, optimistic = false, unchanged = false, listDirty = false }) {
    layout.refreshHead(chat.pane.id);
    if (snapshot) {
      if (snapshot.approvals != null) setApprovals(chat.session, snapshot.approvals);
      if (snapshot.subagents != null) subagents.set(chat.session, snapshot.subagents);
      if (snapshot.metrics != null) metricsMap.set(chat.session, snapshot.metrics);
      if (previous && previous !== chat.session && !chats().some((other) => other.session === previous)) {
        dropApprovals(previous);
        subagents.delete(previous);
        metricsMap.delete(previous);
      }
      const known = getSessionRows().some((row) => row.id === chat.session);
      if (listDirty || (!optimistic && !known && getSessionRows().length > 0)) {
        refreshSessions();
      } else {
        markActiveSessions();
      }
    }
    activeChat ??= chat;
    if (chat === activeChat) {
      if (unchanged) {
        // 后台版本校验确认 unchanged：仅轻量同步最新 meta/subagents/metrics，不再重跑整套切换链路
        state.meta = chat.meta;
        updateSidebarFooter();
        drawTopbar();
        showSubagents(subagents.get(chat.session) ?? []);
        showMetrics(metricsMap.get(chat.session) ?? null);
        inspector.updateCounts();
      } else {
        applyActive(Boolean(snapshot));
      }
    }
    if (finished) {
      invalidatePrefetch(chat.session);
      refreshGit();
      inspector.refreshGitPreview(true);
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
  openViewer,
  openMetrics: () => openRightTab("metrics", true),
  remote: (chat, extra) => remoteDialog(null, extra, chat.leaving()),
};

const types = {
  chat: { label: "对话", duplicateHint: "再开一个面板看同一会话（输入、输出同步）", create: (pane) => new ChatPane(pane, chatHooks) },
};

function defaultCenterLayout() {
  return { root: { pane: "chat" }, panes: [{ id: "chat", type: "chat", opts: {} }], active: "chat" };
}

const layout = new Layout(centerStage, {
  types,
  key: "layout-center",
  onActivate(pane) {
    if (pane.type === "chat" && pane.instance !== activeChat) {
      activeChat = pane.instance;
      applyActive(true);
    }
  },
  onEmpty: () => targetChat(),
  onChange: () => drawTopbar(),
});

function addChat(session = "", options = {}) {
  const near = chats().includes(activeChat) ? activeChat.pane.id : layout.active;
  const pane = layout.add("chat", { session }, { near, ...options });
  if (ready) pane.instance.open(session);
  return pane.instance;
}

function targetChat() {
  if (activeChat && chats().includes(activeChat)) return activeChat;
  activeChat = chats()[0] ?? null;
  return activeChat ?? addChat(state.meta?.id ?? "");
}

// ---- 右侧检查器（内嵌独立 Layout，仅在右侧内部自由上下/左右拖动） --------------

const sidePanel = (el, onFocus) => () => ({ el, focus: () => { el.focus(); onFocus?.(); } });
const rightTypes = {
  files: { label: "目录", single: true, create: sidePanel(filesPanel, () => { if (root !== state.meta?.root) loadRoot(); }) },
  git: { label: "Git", single: true, create: sidePanel(gitPanel, refreshGit) },
  terminal: {
    label: "终端",
    duplicateHint: "在右侧再开一个共用 shell",
    create: (pane) => new TerminalPane(pane, { titled: (t) => inspector.layout.refreshHead(t.pane.id) }),
  },
  agents: { label: "子代理", single: true, create: sidePanel(agentsPanel, () => showSubagents(subagents.get(state.meta?.id ?? "") ?? [])) },
  metrics: { label: "统计", single: true, create: sidePanel(metricsPanel, () => refreshMetrics(true)) },
  audit: { label: "审计", single: true, create: sidePanel(auditView.el, () => auditView.refresh()) },
};

const inspector = new Inspector(rightSidebar, {
  types: rightTypes,
  getSessions: getSessionRows,
  getSubagents: () => subagents.get(state.meta?.id ?? "") ?? [],
  onPanelChange() {
    if (switchingSession) return;
    if (!filesPanel.isConnected) root = null;
    if (filesPanel.isConnected && root !== state.meta?.root) loadRoot();
    if (gitPanel.isConnected) refreshGit();
    if (metricsPanel.isConnected) refreshMetrics(true);
    if (auditView.el.isConnected) auditView.refresh();
    if (agentsPanel.isConnected) showSubagents(subagents.get(state.meta?.id ?? "") ?? []);
    inspector.syncTerminals();
    drawTopbar();
  },
  onOpenFile(path) {
    openViewer(path, state.meta?.id ?? "");
  },
  onOpenSession(id) {
    const chat = targetChat();
    layout.focus(chat.pane.id);
    if (id !== chat.session) chat.open(id);
    if (narrow.matches) setRightOpen(false);
  },
  onCollapse: ({ returnFocus } = {}) => {
    setRightOpen(false);
    if (returnFocus) targetChat().focus();
  },
  onToggleMaximize: () => setRightMax(!ui.rightMax),
});

function openRightTab(tab, focusPanel = false) {
  if (!ui.rightOpen) setRightOpen(true);
  if (tab === "overview") inspector.addLauncher();
  else inspector.openPanel(tab, { focus: focusPanel });
}

function openViewer(path, session = state.meta?.id ?? "") {
  if (!path || !session || session !== state.meta?.id) return;
  if (hasUnsavedFile()) {
    toast("目录面板有未保存的修改，请先保存或取消", "warning");
    return;
  }
  root = state.meta?.root ?? null;
  openRightTab("files", false);
  openFile(path);
}

// ---- 左侧栏（项目/会话 + 底部设置与环境） --------------------------------------

const footerEnvDot = h("span.env-dot");
const footerEnvText = h("span.env-text", {}, "正在连接…");
const footerEnvBtn = h("button.side-footer-env", {
  type: "button",
  title: "当前工作区与运行环境",
  onclick: () => openRightTab("metrics", true),
}, footerEnvDot, footerEnvText);
const sideFooter = h("div.side-footer", {},
  h("button.side-footer-btn", { type: "button", onclick: () => runAction("settings", true) }, icon("settings"), h("span", {}, "设置")),
  h("button.side-footer-btn", { type: "button", onclick: () => runAction("help", true) }, icon("help"), h("span", {}, "快捷键与命令")),
  footerEnvBtn);

leftSidebar.replaceChildren(sessionsPanel, sideFooter);

function updateSidebarFooter() {
  const meta = state.meta;
  if (!meta) {
    footerEnvText.textContent = "未打开会话";
    footerEnvDot.className = "env-dot";
    return;
  }
  const noSandbox = meta.sandbox.includes("不可用");
  footerEnvDot.className = "env-dot" + (meta.remote ? " remote" : noSandbox ? " warn" : "");
  const label = meta.remote ? `SSH: ${meta.remote}` : meta.place;
  footerEnvText.textContent = label;
  footerEnvBtn.title = `${meta.root}\n沙箱：${noSandbox ? "不可用" : meta.sandbox}\n版本：v${state.hello?.version ?? ""}`;
}

// ---- 三栏状态同步与拖动调整 -----------------------------------------------------

function applyShellState() {
  if (narrow.matches && ui.leftOpen && ui.rightOpen) {
    ui.leftOpen = false;
  }
  leftSidebar.style.width = `${ui.leftWidth}px`;
  rightSidebar.style.width = `${ui.rightWidth}px`;
  leftSidebar.hidden = !ui.leftOpen;
  leftSplitter.hidden = !ui.leftOpen;
  rightSidebar.hidden = !ui.rightOpen;
  rightSplitter.hidden = !ui.rightOpen || ui.rightMax;
  const maxActive = ui.rightOpen && ui.rightMax && !narrow.matches;
  shell.classList.toggle("right-max", maxActive);
  inspector.setMaximized(maxActive);
  backdrop.hidden = !(narrow.matches && (ui.leftOpen || ui.rightOpen));
  if (!switchingSession) {
    if (ui.rightOpen) inspector.syncTerminals();
    if (ui.rightOpen && filesPanel.isConnected && root !== state.meta?.root) loadRoot();
    if (ui.rightOpen && gitPanel.isConnected) refreshGit();
    drawTopbar();
  }
}

function setLeftOpen(open) {
  ui.leftOpen = store("left-open", Boolean(open));
  if (narrow.matches && ui.leftOpen) ui.rightOpen = false;
  applyShellState();
}

function setRightOpen(open) {
  ui.rightOpen = store("right-open", Boolean(open));
  if (!ui.rightOpen) ui.rightMax = false;
  if (narrow.matches && ui.rightOpen) ui.leftOpen = false;
  if (ready && state.meta?.id) inspector.recordOpenState(ui.rightOpen);
  applyShellState();
}

function setRightMax(max) {
  if (max && !ui.rightOpen) ui.rightOpen = true;
  ui.rightMax = Boolean(max);
  applyShellState();
  if (ui.rightOpen) inspector.syncTerminals();
}

backdrop.addEventListener("click", () => {
  ui.leftOpen = false;
  ui.rightOpen = false;
  applyShellState();
});

bindSplitter(leftSplitter, leftSidebar, {
  side: "left",
  min: 210,
  max: 480,
  storageKey: "left-width",
  onResize: (w) => { ui.leftWidth = w; },
});
bindSplitter(rightSplitter, rightSidebar, {
  side: "right",
  min: 280,
  max: Math.max(420, Math.floor(innerWidth * 0.72)),
  storageKey: "right-width",
  onResize: (w) => { ui.rightWidth = w; inspector.syncTerminals(); },
});

narrow.addEventListener("change", () => {
  if (narrow.matches) {
    ui.leftOpen = false;
    ui.rightOpen = false;
    ui.rightMax = false;
  } else {
    ui.leftOpen = store("left-open") ?? true;
    ui.rightOpen = store("right-open") ?? true;
  }
  applyShellState();
});

// ---- 顶栏（反重力极简风格） -----------------------------------------------------

function projectNameOf(meta) {
  if (!meta) return "xSgent";
  const parts = (meta.place || meta.root || "").split("/").filter(Boolean);
  return parts.pop() || "xSgent";
}

function drawTopbar() {
  if (!state.hello) return;
  const meta = state.meta;
  const labelled = (id, text) => (state.keys[id] ? `${text}（${keyLabel(state.keys[id])}）` : text);
  const dark = document.documentElement.dataset.theme === "dark";
  const titleText = meta?.title ?? "新会话";
  const renameCurrent = async () => {
    if (!meta) return;
    const name = await promptText("重命名会话", titleText);
    if (name) await attempt(api.call("session.rename", { session: meta.id, title: name }));
  };
  const chat = activeChat;
  const leftToggle = iconButton(
    "sidebarLeft",
    labelled("panel.sessions", ui.leftOpen ? "收起左侧栏" : "展开左侧栏"),
    () => setLeftOpen(!ui.leftOpen),
    ui.leftOpen ? "active" : "",
    "panel.sessions"
  );
  const rightToggle = iconButton(
    "sidebarRight",
    ui.rightOpen ? "收起右侧栏" : "展开右侧栏",
    () => setRightOpen(!ui.rightOpen),
    ui.rightOpen ? "active" : ""
  );
  const splitMenu = iconButton("layout", "分屏与布局", (event) => openMenu(event.currentTarget, [
    { icon: "plus", label: "新会话", onclick: () => { const c = targetChat(); layout.focus(c.pane.id); c.newSession(); } },
    { icon: "folder", label: "在其他目录新建会话…", onclick: () => newSessionIn() },
    null,
    { icon: "chat", label: "中间分屏：新对话", hint: "旁边再开一个对话面板", onclick: () => addChat(state.meta?.id ?? "").newSession() },
    { icon: "copy", label: "中间分屏：当前会话", hint: "两处看同一会话，输入输出同步", onclick: () => { if (state.meta) addChat(state.meta.id); } },
    null,
    { icon: "sidebarLeft", label: ui.leftOpen ? "收起左侧栏" : "展开左侧栏", onclick: () => setLeftOpen(!ui.leftOpen) },
    { icon: "sidebarRight", label: ui.rightOpen ? "收起右侧栏" : "展开右侧栏", onclick: () => setRightOpen(!ui.rightOpen) },
    { icon: "terminal", label: "打开右侧终端", onclick: () => openRightTab("terminal", true) },
  ]), "top-hide-sm");
  const searchBtn = iconButton("search", "搜索会话或文件", () => {
    if (ui.rightOpen) {
      inspector.focusSearch();
    } else {
      setLeftOpen(true);
      focusSessionSearch();
    }
  }, "top-hide-sm");
  const hideProcess = Boolean(chat?.hideProcess);
  const processToggle = h("button.top-pill" + (hideProcess ? ".active" : ""), {
    type: "button",
    title: hideProcess
      ? "当前仅看对话（保留最终总结耗时与用量）；点击显示运行过程"
      : "隐藏运行过程，只看对话（保留最终总结耗时与用量）",
    ariaLabel: hideProcess ? "显示运行过程" : "只看对话",
    ariaPressed: String(hideProcess),
    onclick: () => {
      if (!chat) return;
      chat.setProcessHidden(!chat.hideProcess);
    },
  }, icon(hideProcess ? "chat" : "layers"), h("span", {}, "只看对话"));
  const suggestState = chat?.suggestState?.() ?? { enabled: true, global: true, override: null, hasBatch: false, dismissed: false };
  const suggestActive = suggestState.enabled && !suggestState.dismissed;
  const suggestTitle = !suggestState.enabled
    ? (suggestState.override === false ? "下一问建议：本会话已关闭（点击开启或调整）" : "下一问建议：已永久关闭（点击开启或调整）")
    : suggestState.dismissed
      ? "下一问建议：本次已隐藏（点击重新显示或调整）"
      : "下一问建议：已开启（点击关闭或调整）";
  const suggestToggle = h("button.top-pill" + (suggestActive ? ".active" : ".is-off"), {
    type: "button",
    title: suggestTitle,
    ariaLabel: suggestTitle,
    ariaPressed: String(suggestActive),
    onclick: (event) => chat?.openSuggestMenu(event.currentTarget),
  }, icon("sparkles"), h("span", {}, "预测"));
  const moreChat = iconButton("more", "当前对话操作", (event) => {
    const anchor = event.currentTarget;
    openMenu(anchor, [
      { icon: "edit", label: "重命名会话", onclick: renameCurrent },
      { icon: "camera", label: "设置对话头像…", onclick: () => openAvatarDialog("user") },
      { icon: chat?.hideProcess ? "layers" : "chat", label: chat?.hideProcess ? "显示运行过程" : "只看对话（隐藏运行过程）", onclick: () => chat?.setProcessHidden(!chat.hideProcess) },
      { icon: chat?.hideThinking ? "eye" : "eyeOff", label: chat?.hideThinking ? "显示思考过程" : "折叠思考过程", onclick: () => chat?.setThinkingHidden(!chat.hideThinking) },
      { icon: "sparkles", label: suggestActive ? "管理下一问建议（已开启）" : "打开/管理下一问建议", onclick: () => chat?.openSuggestMenu(anchor) },
      { icon: "copy", label: "复制会话 ID", hint: meta?.id ?? "", onclick: () => meta && copyText(meta.id) },
      null,
      { icon: "refresh", label: "展开/收起工具详情", hint: keyLabel(state.keys.expand ?? "ctrl+o"), onclick: () => runAction("expand", true) },
    ]);
  });

  $("#topbar").replaceChildren(
    h("div.top-cluster", {}, searchBtn, leftToggle, splitMenu),
    h("div.breadcrumb", {},
      h("span.bc-project", { title: meta?.root ?? "" }, projectNameOf(meta)),
      h("span.bc-sep", {}, "/"),
      meta?.running ? h("span.bc-dot", { title: "正在运行" }) : null,
      h("button.bc-title", { type: "button", title: `${titleText}（点击重命名）`, onclick: renameCurrent }, titleText),
      meta?.remote ? h("span.bc-remote", {}, meta.remote) : null),
    h("div.top-cluster", {},
      processToggle,
      suggestToggle,
      moreChat,
      rightToggle,
      iconButton(dark ? "sun" : "moon", dark ? "切换到浅色" : "切换到深色", toggleTheme, "top-hide-sm", "theme"),
      iconButton("settings", labelled("settings", "设置"), () => runAction("settings", true), "", "settings")));
}

function setTheme(theme) {
  if (document.documentElement.dataset.theme === theme) return;
  document.documentElement.dataset.theme = store("theme", theme);
  inspector.setTerminalTheme();
  drawTopbar();
}

function toggleTheme() {
  setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
}

// ---- 动作与快捷键 ---------------------------------------------------------------

let opening = false;

function runAction(id) {
  const dialog = document.querySelector("dialog[open]");
  if (id === "settings" || id === "help") {
    if (dialog?.dataset.action === id) return void dialog.leave();
    if (dialog || opening) return;
    opening = true;
    Promise.resolve(id === "help" ? helpDialog() : settingsDialog())
      .then((box) => { if (box) box.dataset.action = id; })
      .catch((error) => toast(`打开失败：${error?.message || error}`, "error"))
      .finally(() => { opening = false; });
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
  if (id === "permission") return void attempt(callHere("permission.cycle"));
  if (id === "maximize") {
    if (rightSidebar.contains(document.activeElement) || ui.rightMax) setRightMax(!ui.rightMax);
    else layout.toggleMaximize();
    return;
  }
  const type = id.replace("panel.", "");
  if (type === "sessions") {
    if (!ui.leftOpen) { setLeftOpen(true); focusSessionSearch(); }
    else if (leftSidebar.contains(document.activeElement)) { setLeftOpen(false); targetChat().focus(); }
    else focusSessionSearch();
    return;
  }
  if (type === "chat") {
    if (ui.rightMax) setRightMax(false);
    const chat = targetChat();
    layout.focus(chat.pane.id);
    return;
  }
  if (["files", "git", "agents", "metrics", "terminal", "audit"].includes(type)) {
    if (!ui.rightOpen) setRightOpen(true);
    inspector.focusOrToggle(type);
  }
}

addEventListener("keydown", (event) => {
  if (!state.hello || event.isComposing || event.target.dataset?.recording) return;
  const key = keyName(event);
  const inTerminal = Boolean(event.target.closest?.(".term .screen"));
  const action = Object.keys(state.keys).find((id) => state.keys[id] === key);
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
    return target.blur();
  }
  if (event.key === "Escape" && !dialog && leftSidebar.contains(target)) {
    event.preventDefault();
    setLeftOpen(false);
    targetChat().focus();
    return;
  }
  if (event.key === "f") {
    event.preventDefault();
    showHints({
      letterOf: (el) => { const key = state.keys[el.dataset.hint] ?? ""; return /^alt\+[a-z]$/.test(key) ? key[4] : null; },
      activate: (el) => {
        const { hint } = el.dataset;
        if (hint?.startsWith("panel.") && !isEditable(el)) runAction(hint);
        else if (el.matches(".screen")) {
          const paneId = el.closest(".pane")?.dataset.pane;
          if (paneId) inspector.layout.focus(paneId);
        } else return false;
        return true;
      },
    });
  } else if (dialog) return;
  else if (event.key === "i") { event.preventDefault(); if (ui.rightMax) setRightMax(false); const chat = targetChat(); layout.focus(chat.pane.id); }
  else if (event.key === "?") { event.preventDefault(); runAction("help"); }
});

// ---- 当前会话 -------------------------------------------------------------------

function loadRoot() {
  if (!state.meta || hasUnsavedFile()) return;
  root = state.meta.root;
  openFolder("");
}

function applyActive(sessionChanged) {
  const meta = activeChat?.meta ?? null;
  const previous = state.meta;
  state.meta = meta;
  updateSidebarFooter();
  if (!meta) {
    drawTopbar();
    showSubagents([]);
    showMetrics(null);
    inspector.updateCounts();
    return;
  }
  document.title = `${meta.running ? "⟳ " : ""}${meta.title ?? "新会话"} · xSgent`;
  if (!sessionChanged && previous?.id === meta.id) {
    drawTopbar();
    if (inspector.hasLauncher()) inspector.renderLaunchers();
    return;
  }
  if (location.hash.slice(1) !== meta.id) history.replaceState(null, "", `#${meta.id}`);
  const rootChanged = !previous || previous.root !== meta.root || previous.remote !== meta.remote;
  let layoutChanged = false;
  switchingSession = true;
  try {
    if (ready && previous?.id !== meta.id) {
      const nextState = inspector.switchSession(meta.id, { defaultOpen: store("right-open") ?? !narrow.matches });
      layoutChanged = Boolean(nextState.layoutChanged);
      ui.rightOpen = narrow.matches ? false : Boolean(nextState.open);
      ui.rightMax = false;
      applyShellState();
    }
  } finally {
    switchingSession = false;
  }
  drawTopbar();
  showSubagents(subagents.get(meta.id) ?? []);
  showMetrics(metricsMap.get(meta.id) ?? null);
  inspector.updateCounts();
  if (ui.rightOpen && metricsPanel.isConnected) refreshMetrics(true);
  if (rootChanged) root = null;
  if (ui.rightOpen && filesPanel.isConnected && root !== meta.root) loadRoot();
  if (ui.rightOpen && gitPanel.isConnected && (rootChanged || layoutChanged)) refreshGit();
  if (ui.rightOpen && inspector.hasLauncher()) inspector.refreshGitPreview(false);
  if (ui.rightOpen && auditView.el.isConnected) auditView.refresh();
  if (ui.rightOpen) inspector.syncTerminals();
  markActiveSessions();
}

async function runUi(chat, request) {
  if (request.ui === "download") return downloadPath(chat.session, request.path);
  if (request.ui === "config") return runAction("settings");
  if (request.ui === "theme") {
    const name = request.name === "深色" ? "dark" : request.name === "浅色" ? "light" : request.name;
    return name ? setTheme(name) : toggleTheme();
  }
  if (request.ui === "copy") return copyText(request.text);
  if (request.ui === "ssh") {
    if (!ui.rightOpen) setRightOpen(true);
    const pane = inspector.openPanel("terminal", { focus: true });
    if (request.target && pane) pane.instance.openTarget(request.target === "local" ? "" : request.target);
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
    if (ui.rightMax) setRightMax(false);
    layout.focus(chat.pane.id);
    if (id !== chat.session) chat.open(id);
    if (narrow.matches) setLeftOpen(false);
  },
  newSession(cwd) {
    const chat = targetChat();
    if (ui.rightMax) setRightMax(false);
    layout.focus(chat.pane.id);
    chat.newSession(cwd);
    if (narrow.matches) setLeftOpen(false);
  },
  openBeside: (id) => {
    if (ui.rightMax) setRightMax(false);
    addChat(id);
    if (narrow.matches) setLeftOpen(false);
  },
  prefetchSession: (id) => prefetchSession(id),
  openSessions: () => new Set(chats().map((chat) => chat.session)),
  sessionsUpdated: () => inspector.updateCounts(),
  collapseLeft: () => {
    setLeftOpen(false);
    targetChat().focus();
  },
});

// ---- 服务端事件 -----------------------------------------------------------------

let sessionsTimer = 0;
const global = {
  sessions: () => {
    clearTimeout(sessionsTimer);
    sessionsTimer = setTimeout(refreshSessions, 250);
  },
  toast: ({ text, level }) => toast(text, level),
  progress: ({ text }) => showProgress(text),
  keys: ({ keys }) => { state.keys = keys; drawTopbar(); },
  approval: ({ session, approval }) => addApproval(session, approval),
  "approval.done": ({ id }) => removeApproval(id),
  subagents: ({ session, rows }) => {
    subagents.set(session, rows);
    if (session === state.meta?.id) {
      showSubagents(rows);
      inspector.updateCounts();
    }
  },
  metrics: ({ session, metrics }) => {
    metricsMap.set(session, metrics);
    if (session === state.meta?.id) showMetrics(metrics);
  },
  schedules: ({ rows }) => setSchedules(rows),
  workspaceOrder: ({ order }) => setWorkspaceOrder(order),
  avatars: ({ avatars }) => setAvatars(avatars),
};

api.addEventListener("event", ({ detail }) => {
  if (global[detail.type]) return global[detail.type](detail);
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
  setWorkspaceOrder(state.hello.workspaceOrder ?? []);
  setAvatars(state.hello.avatars ?? {});
  inspector.hydrateSessionPanels(state.hello.sessionPanels ?? {});
  if (!ready) {
    layout.restore(defaultCenterLayout());
    inspector.restore();
    applyShellState();
    ready = true;
  }
  drawTopbar();
  const wanted = location.hash.slice(1);
  const list = chats();
  const first = list.find((chat) => chat.pane.id === layout.active) ?? list[0];
  // 侧栏列表、定时任务与首个会话并发拉取，缩短首屏总耗时
  refreshSessions();
  refreshSchedules();
  for (const chat of list) {
    const useHash = chat === first && wanted && !list.some((other) => other.session === wanted);
    await chat.open(useHash ? wanted : chat.session, chat.session);
  }
  if (!list.length) drawTopbar();
});

for (const type of ["dragover", "drop"]) addEventListener(type, (event) => { if (event.dataTransfer?.types.includes("Files")) event.preventDefault(); });
addEventListener("beforeunload", (event) => { if (hasUnsavedFile()) event.preventDefault(); });

addEventListener("hashchange", () => {
  const id = location.hash.slice(1);
  if (id && id !== state.meta?.id) targetChat().open(id);
});

document.documentElement.dataset.theme = store("theme") ?? (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
api.connect();
