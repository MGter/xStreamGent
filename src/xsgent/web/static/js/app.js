// 入口：反重力 / DSH 风格三栏工作台。
// 左侧：项目与会话树（可展开/收起、调整宽度、按项目新建会话、底部设置与环境）。
// 中间：对话主画布（单对话去边框居中阅读；仍支持在中间分屏开多个对话面板）。
// 右侧：可展开/收起、可最大化的检查器（顶部搜索栏、总览、目录与内联预览、Git、终端、子代理、统计、审计）。
import { api, callHere, state } from "./api.js";
import { currentSkin, getSkins, initInitialSkin, isCurrentComicVariant, onCatalogChange, refreshCatalog, setSkin as applySkinSelection, setTheme as applyThemeTarget, toggleTheme as toggleAppearanceTheme } from "./appearance.js";
import { createAuditPanel } from "./audit.js";
import { createEvaluationPanel } from "./evaluation.js";
import { openAvatarDialog, setAvatars, syncIdentityNames } from "./avatars.js";
import { openPresetManagerDialog } from "./preset_manager.js";
import { ChatPane, invalidatePrefetch, markSessionDeleted, prefetchSession } from "./chat.js";
import { downloadPath } from "./download.js";
import { addApproval, addAsk, dropApprovals, dropAsks, helpDialog, openVersionDialog, pickRemote, promptText, remoteDialog, removeApproval, removeAsk, setApprovals, setAsks, setPromptDockResolver, settingsDialog, showProgress } from "./dialogs.js";
import { hintsOpen, isEditable, showHints } from "./hints.js";
import { bindSplitter, Inspector } from "./inspector.js";
import { Layout } from "./layout.js";
import { metricsPanel, onMetricsChange, refreshMetrics, setLiveRate, showMetrics } from "./metrics.js";
import { bindMobileSwipe } from "./mobile_swipe.js";
import { renderPrivacyStatsPanel } from "./privacy_panel.js";
import { createPrivacyStatsState, reducePrivacyEvent } from "./privacy_state.js";
import { agentsPanel, disposeSubagents, filesPanel, focusSessionSearch, focusSubagent, getSessionRows, gitPanel, hasUnsavedFile, initPanels, markActiveSessions, newSessionIn, openFile, openFolder, refreshGit, scheduleLiveGitRefresh, refreshSchedules, refreshSessions, refreshSubagentTree, revealSession, sessionsPanel, setPinnedSessions, setSchedules, setWorkspaceOrder, setWorkspacesState, showSubagents, syncNewSessionKeyHint } from "./panels.js";
import { TerminalPane } from "./terminal.js";
import { $, attempt, copyText, h, icon, iconButton, keyLabel, keyName, openMenu, pathBaseName, store, toast, worksInTerminal } from "./util.js";
import { invalidateWelcomeCache, syncWelcomeGreeting } from "./welcome.js";
import { DEFAULT_SIDE_WIDTH, dockedLayout, MIN_CHAT_WIDTH } from "./ui_layout_state.js";

const narrow = matchMedia("(max-width: 900px)");
const subagents = new Map(); // 会话 id → 子代理行
const metricsMap = new Map(); // 会话 id → 统计快照
const privacyBySession = new Map(); // 仅本页面存活期间，不存储原值或历史快照
const privacyStatsPanel = h("section.panel.privacy-panel", { tabIndex: -1, ariaLabel: "脱敏统计" });

function drawPrivacyStats() {
  const sid = state.meta?.id || "";
  const stats = privacyBySession.get(sid) ?? createPrivacyStatsState({ sessionId: sid });
  renderPrivacyStatsPanel(privacyStatsPanel, {
    ...stats,
    configuredEnabled: typeof state.meta?.privacyEnabled === "boolean" ? state.meta.privacyEnabled : stats.configuredEnabled,
  });
}

function hydratePrivacySnapshot(sessionId, snapshot) {
  if (!sessionId || !snapshot || (!Array.isArray(snapshot.privacyEvents)
      && typeof snapshot.privacyEnabled !== "boolean")) return;
  let next = privacyBySession.get(sessionId) ?? createPrivacyStatsState({ sessionId });
  if (Array.isArray(snapshot.privacyEvents)) {
    for (const event of snapshot.privacyEvents) {
      if (!event || typeof event !== "object"
          || (event.session && event.session !== sessionId)) continue;
      next = reducePrivacyEvent(next, { ...event, session: sessionId });
    }
  }
  if (typeof snapshot.privacyEnabled === "boolean") {
    next = { ...next, configuredEnabled: snapshot.privacyEnabled };
  }
  privacyBySession.set(sessionId, next);
  if (privacyBySession.size > 128) privacyBySession.delete(privacyBySession.keys().next().value);
  if (state.meta?.id === sessionId) drawPrivacyStats();
}

function receivePrivacyEvent(event) {
  const sessionId = event.session;
  if (typeof sessionId !== "string" || !sessionId || !chats().some(chat => chat.session === sessionId)) return;
  const previous = privacyBySession.get(sessionId) ?? createPrivacyStatsState({ sessionId });
  const next = reducePrivacyEvent(previous, event);
  if (next === previous) return;
  privacyBySession.delete(sessionId);
  privacyBySession.set(sessionId, next);
  if (privacyBySession.size > 128) privacyBySession.delete(privacyBySession.keys().next().value);
  if (state.meta?.id === sessionId) drawPrivacyStats();
}
const pendingOpens = new Map(); // ChatPane → 正在打开中的目标会话 id（防止飞行期间误入最近任务）
let activeChat = null;
let root = null; // 目录面板正在显示的工作区
let ready = false; // 已经从服务端取到 hello
let switchingSession = false; // 切会话期间抑制 onPanelChange / applyShellState 重复触发 RPC 与重绘
let lastSidebarSessionId = "";
let lastSidebarClickAt = 0;

// 三栏：桌面开关/首选宽度与实际可停靠状态分开，窄屏抽屉是临时展示。
const ui = {
  leftOpen: !narrow.matches && (store("left-open") ?? true),
  rightOpen: !narrow.matches && (store("right-open") ?? true),
  leftWanted: store("left-open") ?? true,
  rightWanted: store("right-open") ?? true,
  rightMax: false,
  leftWidth: Number(store("left-width")) || DEFAULT_SIDE_WIDTH,
  rightWidth: Number(store("right-width")) || DEFAULT_SIDE_WIDTH,
  prefer: "left",
};

const leftSidebar = $("#left-sidebar");
const leftSplitter = $("#left-splitter");
const centerStage = $("#center-stage");
const rightSplitter = $("#right-splitter");
const rightSidebar = $("#right-sidebar");
const backdrop = $("#shell-backdrop");
const shell = $("#shell");
const topbar = $("#topbar");
let activeDrawer = null;
let drawerReturn = null;
const drawerHeader = (label, close) => h("header.drawer-header", {},
  h("b", {}, label), h("span.spacer"), iconButton("close", `关闭${label}`, close, "drawer-close"));


const chats = () => layout.ofType("chat").map((pane) => pane.instance);
state.titleOf = (id) => chats().find((chat) => chat.session === id)?.meta?.title ?? "新会话";

// ---- 审计面板 -------------------------------------------------------------------

const auditView = createAuditPanel(() => state.meta?.id ?? activeChat?.session ?? "");

// ---- 中间对话区（保留自由分屏多对话能力） ---------------------------------------

const chatHooks = {
  shared: (chat) => chats().some((other) => other !== chat && other.session === chat.session),
  openSettings(options = null) { runAction("settings", options); },
  opening(chat, id) {
    if (id) pendingOpens.set(chat, id);
    else pendingOpens.delete(chat);
    inspector.setPendingOpens(pendingOpens.values());
  },
  changed(chat, { snapshot, previous, finished, optimistic = false, unchanged = false, listDirty = false }) {
    layout.refreshHead(chat.pane.id);
    if (snapshot) {
      hydratePrivacySnapshot(chat.session, snapshot);
      if (snapshot.wasUnread && chat.session) inspector.markAwaitingLeave(chat.session);
      if (snapshot.approvals != null) setApprovals(chat.session, snapshot.approvals);
      if (snapshot.asks != null) setAsks(chat.session, snapshot.asks);
      if (snapshot.subagents != null) subagents.set(chat.session, snapshot.subagents);
      if (snapshot.metrics != null) metricsMap.set(chat.session, snapshot.metrics);
      if (previous && previous !== chat.session && !chats().some((other) => other.session === previous)) {
        dropApprovals(previous);
        dropAsks(previous);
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
        drawPrivacyStats();
        updateSidebarFooter();
        drawTopbar();
        showSubagents(subagents.get(chat.session) ?? [], chat.session);
        showMetrics(metricsMap.get(chat.session) ?? null);
        inspector.updateCounts();
      } else {
        applyActive(Boolean(snapshot));
      }
    }
    if (finished) {
      invalidatePrefetch(chat.session);
      invalidateWelcomeCache({ refresh: true });
      refreshGit();
      refreshSubagentTree(agentsPanel);
      inspector.refreshGitPreview(true);
      if (auditView.el.isConnected) auditView.refresh();
    }
    layout.save();
  },
  liveRate(chat, rate) {
    if (chat === activeChat) setLiveRate(rate);
  },
  diffDirty(chat) {
    if (chat !== activeChat) return;
    scheduleLiveGitRefresh();
    if (ui.rightOpen && inspector.hasLauncher()) inspector.refreshGitPreview(false);
  },
  closed(chat) {
    pendingOpens.delete(chat);
    inspector.setPendingOpens(pendingOpens.values());
    if (!chats().some((other) => other.session === chat.session)) {
      dropApprovals(chat.session);
      dropAsks(chat.session);
      subagents.delete(chat.session);
      metricsMap.delete(chat.session);
    }
    if (activeChat !== chat) {
      inspector.updateCounts();
      return;
    }
    const pane = layout.panes.get(layout.active);
    activeChat = pane?.type === "chat" ? pane.instance : chats()[0] ?? null;
    applyActive(true);
  },
  runUi,
  openViewer,
  openFolder: openFolderInRight,
  openMetrics: () => openRightTab("metrics", true),
  subagentByLabel: (chat, label) => subagents.get(chat.session)?.find(row => row.label === label),
  openSubagent(chat, target) {
    if (chat && chat !== activeChat) layout.focus(chat.pane.id);
    const sid = chat?.session || state.meta?.id || "";
    openRightTab("agents", false);
    showSubagents(subagents.get(sid) ?? [], sid);
    focusSubagent({ ...target, session: sid });
  },
  remote: (chat, extra) => remoteDialog(null, extra, chat.leaving()),
};

const types = {
  evaluation: { label: "评测", single: true, create: () => createEvaluationPanel() },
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
      // Focus can switch sessions without calling ChatPane.open (split/tab
      // layout). The previous pane must not keep an invisible microphone alive.
      if (activeChat?.speech?.run || activeChat?.session !== pane.instance.session) {
        activeChat?.speech?.cancel();
      }
      activeChat = pane.instance;
      applyActive(true);
    }
    drawTopbar();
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
  privacy: { label: "脱敏统计", single: true, create: sidePanel(privacyStatsPanel, drawPrivacyStats) },
  audit: { label: "审计", single: true, create: sidePanel(auditView.el, () => auditView.refresh()) },
};

const inspector = new Inspector(rightSidebar, {
  types: rightTypes,
  getSessions: getSessionRows,
  getOpenSessions: () => new Set(chats().map((chat) => chat.session).filter(Boolean)),
  getSubagents: () => subagents.get(state.meta?.id ?? "") ?? [],
  onPanelChange() {
    if (switchingSession) return;
    if (!filesPanel.isConnected) root = null;
    if (filesPanel.isConnected && root !== state.meta?.root) loadRoot();
    if (gitPanel.isConnected) refreshGit();
    if (metricsPanel.isConnected) refreshMetrics(true);
    if (privacyStatsPanel.isConnected) drawPrivacyStats();
    if (auditView.el.isConnected) auditView.refresh();
    if (agentsPanel.isConnected) showSubagents(subagents.get(state.meta?.id ?? "") ?? []);
    else disposeSubagents();
    inspector.syncTerminals();
    drawTopbar();
  },
  onOpenFile(path) {
    openViewer(path, state.meta?.id ?? "");
  },
  onOpenSession(id) {
    const chat = targetChat();
    layout.focus(chat.pane.id);
    revealSession(id, { scroll: true, pulse: true });
    if (id !== chat.session) chat.open(id);
    if (narrow.matches) setRightOpen(false);
  },
  async onOpenSubagent(sessionId, childId) {
    if (!sessionId || !childId) return;
    const chat = targetChat();
    layout.focus(chat.pane.id);
    if (sessionId !== chat.session) {
      revealSession(sessionId, { scroll: true, pulse: true });
      await chat.open(sessionId);
      if (chat.session !== sessionId) return;
    }
    openRightTab("agents", false);
    showSubagents(subagents.get(sessionId) ?? [], sessionId);
    focusSubagent({ id: childId, session: sessionId });
  },
  onNewSession: () => {
    const c = targetChat();
    layout.focus(c.pane.id);
    c.newSession();
  },
  onPrefetchSession: prefetchSession,
  onCollapse: ({ returnFocus } = {}) => {
    setRightOpen(false);
    if (returnFocus) targetChat().focus();
  },
  onToggleMaximize: () => setRightMax(!ui.rightMax),
});

onMetricsChange(() => inspector.updateMetrics());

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

function openFolderInRight(path, session = state.meta?.id ?? "") {
  if (!session || session !== state.meta?.id) return;
  if (hasUnsavedFile()) {
    toast("目录面板有未保存的修改，请先保存或取消", "warning");
    return;
  }
  root = state.meta?.root ?? null;
  openRightTab("files", false);
  openFolder(path ?? "");
}

// ---- 左侧栏（项目/会话 + 底部设置与环境） --------------------------------------

const footerEnvDot = h("span.env-dot");
const footerEnvText = h("span.env-text", {}, "正在连接…");
const footerVersion = h("button.env-version", {
  type: "button",
  title: "点击检查版本与在线更新",
  onclick: openVersionDialog,
});
const footerEnvBtn = h("button.side-footer-env", {
  type: "button",
  title: "当前工作区与运行环境",
  onclick: () => openRightTab("metrics", true),
}, footerEnvDot, footerEnvText);
const sideFooter = h("div.side-footer", {},
  h("div.side-footer-version-row", {}, footerEnvBtn, footerVersion));

const evaluationEntry = h("button.side-section-toggle.eval-nav", {
  type: "button", onclick: () => {
    if (ui.rightMax) setRightMax(false);
    layout.add("evaluation", {}, { asTab: true });
    if (narrow.matches) setLeftOpen(false);
  },
}, h("span.side-section-icon", { ariaHidden: "true" }, icon("flask")),
  h("span.side-section-label", {}, "评测"));
sessionsPanel.append(h("div.side-section.side-evaluation", {},
  h("div.side-section-head", {}, evaluationEntry)));
leftSidebar.replaceChildren(drawerHeader("项目与会话", () => setLeftOpen(false)), sessionsPanel, sideFooter);
rightSidebar.prepend(drawerHeader("工具面板", () => setRightOpen(false)));

function updateSidebarFooter() {
  const version = state.hello?.version ?? "";
  const gitSha = state.hello?.gitSha ?? "";
  footerVersion.textContent = version ? `v${version}` : "";
  const meta = state.meta;
  if (!meta) {
    footerEnvText.textContent = "未打开会话";
    footerEnvDot.className = "env-dot";
    footerEnvBtn.title = version ? `版本：v${version}${gitSha ? ` (${gitSha})` : ""}` : "当前工作区与运行环境";
    return;
  }
  const noSandbox = meta.sandbox.includes("不可用");
  footerEnvDot.className = "env-dot" + (meta.remote ? " remote" : noSandbox ? " warn" : "");
  const label = meta.remote ? `SSH: ${meta.remote}` : meta.place;
  footerEnvText.textContent = label;
  footerEnvBtn.title = `${meta.root}\n沙箱：${noSandbox ? "不可用" : meta.sandbox}\n版本：v${version}${gitSha ? ` (${gitSha})` : ""}`;
}

// ---- 三栏状态同步与拖动调整 -----------------------------------------------------

function applyShellState({ resizeOnly = false } = {}) {
  const beforeLeft = ui.leftOpen, beforeRight = ui.rightOpen;
  const isNarrow = narrow.matches;
  if (isNarrow && ui.leftOpen && ui.rightOpen) ui.leftOpen = false;
  const dock = isNarrow ? null : dockedLayout(shell.clientWidth || innerWidth, {
    leftOpen: ui.leftWanted, rightOpen: ui.rightWanted,
    leftWidth: ui.leftWidth, rightWidth: ui.rightWidth, prefer: ui.prefer,
  });
  if (dock) {
    ui.leftOpen = dock.leftOpen;
    ui.rightOpen = dock.rightOpen || ui.rightMax;
  }
  leftSidebar.style.width = `${dock?.leftWidth || ui.leftWidth}px`;
  rightSidebar.style.width = `${dock?.rightWidth || ui.rightWidth}px`;
  const previousDrawer = activeDrawer;
  activeDrawer = isNarrow ? (ui.leftOpen ? leftSidebar : ui.rightOpen ? rightSidebar : null) : null;
  if (!previousDrawer && activeDrawer) {
    const focused = document.activeElement;
    drawerReturn = {
      element: focused instanceof HTMLElement ? focused : null,
      toggle: activeDrawer === leftSidebar ? "left-drawer-toggle" : "right-drawer-toggle",
    };
  }
  for (const [panel, open] of [[leftSidebar, ui.leftOpen], [rightSidebar, ui.rightOpen]]) {
    panel.hidden = false;
    panel.classList.toggle("drawer-open", isNarrow && open);
    panel.classList.toggle("is-collapsed", !isNarrow && !open);
    panel.inert = !open;
    panel.setAttribute("aria-hidden", String(!open));
    if (activeDrawer === panel) {
      panel.setAttribute("role", "dialog");
      panel.setAttribute("aria-modal", "true");
    } else {
      panel.removeAttribute("role");
      panel.removeAttribute("aria-modal");
    }
  }
  // 窄屏抽屉是模态交互区；桌面停靠面板仍为非模态。
  topbar.inert = !!activeDrawer;
  centerStage.inert = !!activeDrawer || (!isNarrow && ui.rightMax);
  backdrop.hidden = !isNarrow;
  backdrop.classList.toggle("drawer-open", !!activeDrawer);
  leftSplitter.hidden = isNarrow || !ui.leftOpen || ui.rightMax;
  rightSplitter.hidden = isNarrow || !ui.rightOpen || ui.rightMax;
  const maxActive = ui.rightOpen && ui.rightMax && !isNarrow;
  shell.classList.toggle("right-max", maxActive);
  inspector.setMaximized(maxActive);
  if (!switchingSession) {
    if (ui.rightOpen) inspector.syncTerminals();
    if (!resizeOnly || beforeLeft !== ui.leftOpen || beforeRight !== ui.rightOpen) {
      if (ui.rightOpen && filesPanel.isConnected && root !== state.meta?.root) loadRoot();
      if (ui.rightOpen && gitPanel.isConnected) refreshGit();
      drawTopbar();
    }
  }
  if (activeDrawer && activeDrawer !== previousDrawer) {
    const target = activeDrawer;
    requestAnimationFrame(() => {
      if (activeDrawer === target && !document.querySelector("dialog[open]") &&
          !target.contains(document.activeElement)) {
        target.querySelector(".drawer-close")?.focus({ preventScroll: true });
      }
    });
  } else if (previousDrawer && !activeDrawer) {
    const returnTo = drawerReturn;
    drawerReturn = null;
    // 顶栏会重新绘制，优先解析新控件；如果业务已把焦点移到输入框则不抢回。
    if (!document.querySelector("dialog[open]") &&
        (previousDrawer.contains(document.activeElement) || document.activeElement === document.body)) {
      const target = returnTo?.element?.isConnected && !returnTo.element.closest("[inert]")
        ? returnTo.element : document.getElementById(returnTo?.toggle ?? "");
      target?.focus({ preventScroll: true });
    }
  }
}

function dismissDrawer() {
  if (activeDrawer === leftSidebar) setLeftOpen(false);
  else if (activeDrawer === rightSidebar) setRightOpen(false);
}

// 捕获阶段处理抽屉退出及 Tab 循环；独立原生模态/菜单的键盘行为由其自身负责。
document.addEventListener("keydown", (event) => {
  if (!activeDrawer || event.isComposing || document.querySelector("dialog[open], :popover-open") ||
      event.ctrlKey || event.altKey || event.metaKey) return;
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopImmediatePropagation();
    dismissDrawer();
  } else if (event.key === "Tab") {
    const items = [...activeDrawer.querySelectorAll("button, a[href], input, select, textarea, [tabindex]")]
      .filter(el => el.tabIndex >= 0 && !el.disabled && el.getClientRects().length &&
        !el.closest("[hidden], [inert]") && getComputedStyle(el).visibility === "visible");
    if (!items.length) return;
    const first = items[0], last = items.at(-1), focused = document.activeElement;
    if (!activeDrawer.contains(focused) || (event.shiftKey ? focused === first : focused === last)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus({ preventScroll: true });
    }
  }
}, true);

rightSidebar.addEventListener("transitionend", (event) => {
  if (event.target === rightSidebar && event.propertyName === "width" && ui.rightOpen) {
    inspector.syncTerminals();
  }
});
requestAnimationFrame(() => requestAnimationFrame(() => shell.classList.add("shell-ready")));

function setLeftOpen(open) {
  if (narrow.matches) {
    ui.leftOpen = Boolean(open);
    if (ui.leftOpen) ui.rightOpen = false;
  } else {
    // 显式关闭结束本次临时调宽；响应式隐藏不改变 Wanted 或首选宽度。
    // 从旧版本已关闭状态重新打开时也清除残留宽度。
    if (!open || !ui.leftWanted) {
      ui.leftWidth = DEFAULT_SIDE_WIDTH;
      store("left-width", null);
    }
    ui.leftWanted = store("left-open", Boolean(open));
    if (open) ui.prefer = "left";
  }
  applyShellState();
}

/** 右侧栏从隐藏恢复可见时，通知子代理面板（分支树模式会据此防抖刷新，其他模式仅保持同步）。 */
function noteRightVisible(wasOpen) {
  if (!wasOpen && ui.rightOpen && !switchingSession && agentsPanel.isConnected) {
    showSubagents(subagents.get(state.meta?.id ?? "") ?? []);
  }
}

function setRightOpen(open) {
  const wasOpen = ui.rightOpen;
  if (narrow.matches) {
    ui.rightOpen = Boolean(open);
    if (ui.rightOpen) ui.leftOpen = false;
  } else {
    if (!open || !ui.rightWanted) {
      ui.rightWidth = DEFAULT_SIDE_WIDTH;
      store("right-width", null);
    }
    ui.rightWanted = store("right-open", Boolean(open));
    if (open) ui.prefer = "right";
  }
  if (!open) ui.rightMax = false;
  if (!narrow.matches && ready && state.meta?.id) inspector.recordOpenState(Boolean(open));
  applyShellState();
  noteRightVisible(wasOpen);
}

function setRightMax(max) {
  const wasOpen = ui.rightOpen;
  if (narrow.matches) return;
  if (max) { ui.rightWanted = true; ui.prefer = "right"; }
  ui.rightMax = Boolean(max);
  applyShellState();
  if (ui.rightOpen) inspector.syncTerminals();
  noteRightVisible(wasOpen);
}

backdrop.addEventListener("click", dismissDrawer);

bindMobileSwipe({
  narrow,
  leftSidebar,
  rightSidebar,
  getState: () => ({ leftOpen: ui.leftOpen, rightOpen: ui.rightOpen }),
  onAction: (action) => {
    if (action === "left-open") setLeftOpen(true);
    else if (action === "left-close") setLeftOpen(false);
    else if (action === "right-open") setRightOpen(true);
    else if (action === "right-close") setRightOpen(false);
  },
});

bindSplitter(leftSplitter, leftSidebar, {
  side: "left",
  min: 210,
  max: () => Math.min(480, shell.clientWidth - MIN_CHAT_WIDTH - 8 - (ui.rightOpen ? rightSidebar.offsetWidth : 0)),
  storageKey: "left-width",
  onResize: (w) => { ui.leftWidth = w; },
});
bindSplitter(rightSplitter, rightSidebar, {
  side: "right",
  min: 280,
  max: () => shell.clientWidth - MIN_CHAT_WIDTH - 8 - (ui.leftOpen ? leftSidebar.offsetWidth : 0),
  storageKey: "right-width",
  onResize: (w) => { ui.rightWidth = w; inspector.syncTerminals(); },
});

narrow.addEventListener("change", () => {
  if (narrow.matches) {
    ui.leftOpen = false;
    ui.rightOpen = false;
    ui.rightMax = false;
  }
  applyShellState();
});
let resizeFrame = 0;
addEventListener("resize", () => {
  if (resizeFrame) return;
  resizeFrame = requestAnimationFrame(() => {
    resizeFrame = 0;
    if (!narrow.matches) applyShellState({ resizeOnly: true });
  });
});

// ---- 顶栏（反重力极简风格） -----------------------------------------------------

function projectNameOf(meta) {
  if (!meta) return "xSgent";
  return pathBaseName(meta.place || meta.root || "") || "xSgent";
}

function setSkin(id) {
  return applySkinSelection(id, { persist: true }).skin;
}

window.addEventListener("xsgent:skin-change", () => {
  inspector?.setTerminalTheme();
  if (state.hello) drawTopbar();
  if (auditView?.el?.isConnected) auditView.refresh();
});

onCatalogChange(() => {
  if (state.hello) drawTopbar();
});

let skinMenuRequest = 0;
async function openSkinMenu(anchor) {
  const request = ++skinMenuRequest;
  await refreshCatalog();
  if (request !== skinMenuRequest) return;
  if (!anchor.isConnected) anchor = document.querySelector('#topbar [data-hint="theme"]');
  if (!anchor?.isConnected) return;
  const activeId = currentSkin().id;
  const renderOption = (skin) => {
    const active = skin.id === activeId;
    return h("button.skin-option" + (active ? ".is-active" : ""), {
      type: "button",
      role: "menuitemradio",
      ariaChecked: String(active),
      onclick: () => {
        box.hidePopover();
        setSkin(skin.id);
      },
    },
    h("span.skin-swatches", { ariaHidden: "true" }, ...skin.swatches.map((hex) => h("span.skin-swatch", { style: `background:${hex}` }))),
    h("span.skin-meta", {},
      h("span.skin-title-row", {},
        h("span.skin-name", {}, skin.name),
        h("span.skin-badge", {}, skin.mode === "dark" ? "深色" : "浅色")),
      h("small", {}, skin.description || "")),
    active ? icon("check") : null);
  };
  const skins = getSkins();
  const darkSkins = skins.filter((s) => s.mode === "dark");
  const lightSkins = skins.filter((s) => s.mode === "light");
  const box = h("div.menu.skin-menu", { popover: "auto", role: "menu", ariaLabel: "切换皮肤" },
    h("div.skin-menu-section", {}, "深色皮肤"),
    ...darkSkins.map(renderOption),
    h("hr"),
    h("div.skin-menu-section", {}, "浅色皮肤"),
    ...lightSkins.map(renderOption),
    h("hr"),
    h("button.skin-manage-btn", {
      type: "button",
      role: "menuitem",
      onclick: () => {
        box.hidePopover();
        openPresetManagerDialog({ initialTab: "skins" });
      },
    }, icon("layout"), h("span", {}, "管理外观预设…")),
    h("button.skin-manage-btn", {
      type: "button", role: "menuitem",
      onclick: () => { box.hidePopover(); openAvatarDialog("user"); },
    }, icon("camera"), h("span", {}, "设置头像与角色身份…")));
  const entries = [...box.querySelectorAll("button")];
  box.addEventListener("keydown", (event) => {
    const at = entries.indexOf(document.activeElement);
    const next = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: entries.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    entries[(next + entries.length) % entries.length].focus();
  });
  const collapse = (event) => { event.preventDefault(); event.stopImmediatePropagation(); box.hidePopover(); };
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
  box.addEventListener("toggle", (event) => {
    if (event.newState !== "closed") return;
    if (box.contains(document.activeElement) || document.activeElement === document.body) {
      const target = anchor.isConnected ? anchor : document.querySelector('#topbar [data-hint="theme"]');
      target?.focus();
    }
    box.remove();
  });
  document.body.append(box);
  box.showPopover();
  const at = anchor.getBoundingClientRect();
  const { offsetWidth: width, offsetHeight: height } = box;
  const below = at.bottom + 4 + height <= innerHeight || at.top < height + 4;
  box.style.left = `${Math.max(8, Math.min(at.right - width, innerWidth - width - 8))}px`;
  box.style.top = `${Math.max(8, below ? Math.min(at.bottom + 4, innerHeight - height - 8) : at.top - height - 4)}px`;
  const currentBtn = box.querySelector(".skin-option.is-active") ?? entries[0];
  currentBtn?.focus();
}

function drawTopbar() {
  if (!state.hello) return;
  const meta = state.meta;
  const labelled = (id, text) => (state.keys[id] ? `${text}（${keyLabel(state.keys[id])}）` : text);
  const skin = currentSkin();
  const evaluationActive = layout.panes.get(layout.active)?.type === "evaluation";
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
  leftToggle.id = "left-drawer-toggle";
  leftToggle.setAttribute("aria-controls", "left-sidebar");
  leftToggle.setAttribute("aria-expanded", String(ui.leftOpen));
  rightToggle.id = "right-drawer-toggle";
  rightToggle.setAttribute("aria-controls", "right-sidebar");
  rightToggle.setAttribute("aria-expanded", String(ui.rightOpen));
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
  splitMenu.setAttribute("aria-haspopup", "menu");
  splitMenu.setAttribute("aria-expanded", "false");
  const suggestState = chat?.suggestState?.() ?? { enabled: true, global: true, override: null, hasBatch: false, dismissed: false };
  const suggestActive = suggestState.enabled && !suggestState.dismissed;
  const moreChat = iconButton("more", "当前对话操作", (event) => {
    const anchor = event.currentTarget;
    openMenu(anchor, [
      { icon: "edit", label: "重命名会话", onclick: renameCurrent },
      { icon: chat?.hideProcess ? "layers" : "chat", label: chat?.hideProcess ? "显示运行过程" : "只看对话（隐藏运行过程）", onclick: () => chat?.setProcessHidden(!chat.hideProcess) },
      { icon: chat?.hideThinking ? "eye" : "eyeOff", label: chat?.hideThinking ? "显示思考过程" : "折叠思考过程", onclick: () => chat?.setThinkingHidden(!chat.hideThinking) },
      { icon: "sparkles", label: suggestActive ? "管理下一问建议（已开启）" : "打开/管理下一问建议", onclick: () => chat?.openSuggestMenu(anchor) },
      { icon: "copy", label: "复制会话 ID", hint: meta?.id ?? "", onclick: () => meta && copyText(meta.id) },
      null,
      { icon: "refresh", label: "展开/收起工具详情", hint: keyLabel(state.keys.expand ?? "ctrl+o"), onclick: () => runAction("expand", true) },
    ]);
  });

  moreChat.setAttribute("aria-haspopup", "menu");
  moreChat.setAttribute("aria-expanded", "false");
  const oldFocus = topbar.contains(document.activeElement) ? document.activeElement : null;
  const oldFocusId = oldFocus?.id;
  const oldFocusHint = oldFocus?.dataset.hint;
  topbar.replaceChildren(
    h("div.top-cluster", {}, leftToggle, splitMenu),
    evaluationActive ? h("div.breadcrumb", {}, h("span.bc-title", {}, "评测工作区")) : h("div.breadcrumb", {},
      h("span.bc-project", { title: meta?.root ?? "" }, projectNameOf(meta)),
      h("span.bc-sep", {}, "/"),
      meta?.running ? h("span.bc-dot", { title: "正在运行" }) : null,
      h("button.bc-title", { type: "button", title: `${titleText}（点击重命名）`, onclick: renameCurrent }, titleText),
      meta?.remote ? h("span.bc-remote", {}, meta.remote) : null),
    h("div.top-cluster", {},
      evaluationActive ? null : moreChat,
      iconButton("help", labelled("help", "快捷键与命令"), () => runAction("help", true), "", "help"),
      iconButton("palette", labelled("theme", `切换皮肤（当前：${skin.name}）`), (event) => openSkinMenu(event.currentTarget), "", "theme"),
      iconButton("settings", labelled("settings", "设置"), () => runAction("settings", true), "", "settings"),
      rightToggle));
  if (oldFocus && !topbar.inert) {
    const replacement = oldFocusId ? document.getElementById(oldFocusId)
      : oldFocusHint ? [...topbar.querySelectorAll("[data-hint]")].find(el => el.dataset.hint === oldFocusHint) : null;
    replacement?.focus({ preventScroll: true });
  }
}

function setTheme(theme) {
  return applyThemeTarget(theme)?.skin ?? currentSkin();
}

function toggleTheme() {
  return toggleAppearanceTheme()?.skin ?? currentSkin();
}

// ---- 动作与快捷键 ---------------------------------------------------------------

let opening = false;

function runAction(id, options = null) {
  const dialog = document.querySelector("dialog[open]");
  if (id === "settings" || id === "help") {
    if (dialog?.dataset.action === id) return void dialog.leave();
    if (dialog || opening) return;
    opening = true;
    const settingsOptions = options && typeof options === "object" ? options : null;
    Promise.resolve(id === "help" ? helpDialog() : settingsDialog(settingsOptions))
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
  if (id === "session.new") {
    if (ui.rightMax) setRightMax(false);
    const chat = targetChat();
    layout.focus(chat.pane.id);
    chat.newSession();
    if (narrow.matches) setLeftOpen(false);
    return;
  }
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
  if (
    event.key === "Escape"
    && ui.rightMax
    && !event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey
    && !event.repeat
    && !hintsOpen()
    && !document.querySelector("dialog[open]")
    && !event.target.closest?.(".menu")
  ) {
    event.preventDefault();
    event.stopPropagation();
    setRightMax(false);
    return;
  }
  const key = keyName(event);
  if (!key) return;
  const inTerminal = Boolean(event.target.closest?.(".term .screen"));
  const action = Object.keys(state.keys).find((id) => state.keys[id] === key);
  const evalFocused = layout.panes.get(layout.active)?.type === "evaluation";
  if (evalFocused && (key === "ctrl+c" || action === "permission" || action === "expand")) return;
  const allowed = key === "shift+tab" ? event.target.classList?.contains("prompt") : true;
  if (action && allowed && (!inTerminal || worksInTerminal(action, key))) {
    event.preventDefault();
    if (!event.repeat) runAction(action);
  } else if (
    (key === "ctrl+n" || key === "meta+n")
    && !inTerminal
    && !document.querySelector("dialog[open]")
    && !Object.values(state.keys).includes(key)
  ) {
    event.preventDefault();
    if (!event.repeat) runAction("session.new");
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
  if (target.dataset?.recording || target.closest?.(".term .screen, .menu") || dialog?.classList.contains("approval") || dialog?.classList.contains("ask")) return;
  if (isEditable(target)) {
    if (event.key !== "Escape" || dialog || (target.type === "search" && target.value)) return;
    return target.blur();
  }
  if (event.key === "Escape" && !dialog && ui.rightMax) {
    event.preventDefault();
    setRightMax(false);
    return;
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
    drawPrivacyStats();
    inspector.updateCounts();
    return;
  }
  document.title = `${meta.running ? "⟳ " : ""}${meta.title ?? "新会话"} · xSgent`;
  if (!sessionChanged && previous?.id === meta.id) {
    drawPrivacyStats();
    drawTopbar();
    inspector.updateCounts();
    return;
  }
  if (location.hash.slice(1) !== meta.id) history.replaceState(null, "", `#${meta.id}`);
  const rootChanged = !previous || previous.root !== meta.root || previous.remote !== meta.remote;
  let layoutChanged = false;
  switchingSession = true;
  try {
    if (ready && previous?.id !== meta.id) {
      const nextState = inspector.switchSession(meta.id, { defaultOpen: store("right-open") ?? true });
      layoutChanged = Boolean(nextState.layoutChanged);
      ui.rightWanted = Boolean(nextState.open);
      if (narrow.matches) ui.rightOpen = false;
      ui.rightMax = false;
      applyShellState();
    }
  } finally {
    switchingSession = false;
  }
  drawTopbar();
  showSubagents(subagents.get(meta.id) ?? [], meta.id);
  showMetrics(metricsMap.get(meta.id) ?? null);
  drawPrivacyStats();
  inspector.updateCounts();
  if (ui.rightOpen && metricsPanel.isConnected) refreshMetrics(true);
  if (rootChanged) root = null;
  if (ui.rightOpen && filesPanel.isConnected && root !== meta.root) loadRoot();
  if (ui.rightOpen && gitPanel.isConnected && (rootChanged || layoutChanged)) refreshGit();
  if (ui.rightOpen && inspector.hasLauncher()) inspector.refreshGitPreview(false);
  if (ui.rightOpen && auditView.el.isConnected) auditView.refresh();
  if (ui.rightOpen) inspector.syncTerminals();
  const fromSidebar = lastSidebarSessionId === meta.id && performance.now() - lastSidebarClickAt < 2000;
  if (sessionChanged) {
    revealSession(meta.id, { scroll: !fromSidebar, pulse: false });
  } else {
    markActiveSessions();
  }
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
    lastSidebarSessionId = id;
    lastSidebarClickAt = performance.now();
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
  sessionsUpdated: (rows) => inspector.syncSessionsLive(rows),
  collapseLeft: () => {
    setLeftOpen(false);
    targetChat().focus();
  },
  quoteToInput(path) {
    const chat = targetChat();
    if (ui.rightMax) setRightMax(false);
    chat.insertAtCursor(`@[${String(path).replaceAll("]", "\\]")}]`);
  },
});

// ---- 服务端事件 -----------------------------------------------------------------

let sessionsTimer = 0;
setPromptDockResolver((session) => chats().find((c) => c.session === session)?.promptDock ?? null);

const global = {
  sessions: () => {
    invalidateWelcomeCache({ refresh: false });
    clearTimeout(sessionsTimer);
    sessionsTimer = setTimeout(refreshSessions, 250);
  },
  toast: ({ text, level }) => toast(text, level),
  choice_recorded: ({ choice }) => {
    if (!choice) return;
    const isP5 = isCurrentComicVariant();
    const name = choice.agentName || "xsgent";
    const label = choice.label || "";
    const tagline = choice.tagline || "";
    if (isP5) {
      const detail = choice.outcome === "custom"
        ? "你走出了预设之外的新路线"
        : `偏向「${label}${tagline ? ` · ${tagline}` : ""}」`;
      toast(`★ ${name} 记住了你的选择…… ${detail}`);
    } else {
      toast(`${name} 记住了你的选择${label ? `（${label}）` : ""}`);
    }
    if (auditView?.el?.isConnected) auditView.refresh();
  },
  progress: ({ text }) => showProgress(text),
  keys: ({ keys }) => { state.keys = keys; syncNewSessionKeyHint(); drawTopbar(); },
  approval: ({ session, approval }) => addApproval(session, approval),
  "approval.done": ({ session, id }) => {
    if (removeApproval(id, session)) {
      for (const chat of chats()) void chat.resyncStream();
    }
  },
  ask: ({ session, ask }) => addAsk(session, ask),
  "ask.done": ({ session, id }) => {
    if (removeAsk(id, session)) {
      for (const chat of chats()) void chat.resyncStream();
    }
  },
  subagents: ({ session, rows }) => {
    subagents.set(session, rows);
    if (session === state.meta?.id) {
      showSubagents(rows, session);
      inspector.updateCounts();
    }
  },
  worktrees: ({ session }) => {
    if (!session || session === state.meta?.id) {
      const host = inspector.subagentHost?.() || document.querySelector(".sa-root")?.parentElement;
      if (host) refreshWorktreesPanel(host);
    }
  },
  metrics: ({ session, metrics }) => {
    metricsMap.set(session, metrics);
    if (session === state.meta?.id) showMetrics(metrics);
  },
  schedules: ({ rows }) => setSchedules(rows),
  workspaceOrder: ({ order }) => setWorkspaceOrder(order),
  pinnedSessions: ({ pinned }) => setPinnedSessions(pinned),
  workspaces: (payload) => setWorkspacesState(payload),
  taskStatus: ({ tasks }) => inspector.updateTaskStatus(tasks),
  avatars: ({ avatars }) => setAvatars(avatars),
  identity: (payload) => { syncIdentityNames(payload); syncWelcomeGreeting(payload?.userName); },
};

api.addEventListener("prompt-resync", ({ detail }) => {
  for (const chat of chats()) if (chat.session === detail.session) void chat.resyncStream();
});

api.addEventListener("event", ({ detail }) => {
  if (typeof detail?.type === "string" && detail.type.startsWith("privacy/")) {
    receivePrivacyEvent(detail);
    return;
  }
  if (detail.type === "closed" && detail.deleted === true) {
    markSessionDeleted(detail.session);
    privacyBySession.delete(detail.session);
    for (const chat of chats()) {
      if (pendingOpens.get(chat) === detail.session && chat.session !== detail.session) {
        chat.openSeq++;
        chat.hooks.opening?.(chat, "");
      }
      chat.sessionCache.get(detail.session)?.el?.remove();
      chat.sessionCache.delete(detail.session);
    }
  }
  if (Object.hasOwn(global, detail.type)) return global[detail.type](detail);
  const session = detail.from ?? detail.session;
  for (const chat of chats()) if (chat.session === session) chat.handle(detail);
});

api.addEventListener("open", async (event) => {
  const epoch = event.detail.epoch;
  const previousAsset = state.assetVersion;
  const hello = await attempt(api.call("hello"));
  if (!hello || epoch !== api.epoch) return;
  state.hello = hello;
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
  syncNewSessionKeyHint();
  updateSidebarFooter();
  setWorkspaceOrder(state.hello.workspaceOrder ?? []);
  setPinnedSessions(state.hello.pinnedSessions ?? []);
  setWorkspacesState({ known: state.hello.knownWorkspaces ?? [], hidden: state.hello.hiddenWorkspaces ?? [] });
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
  // 侧栏列表、定时任务、外观预设目录与首个会话并发拉取，缩短首屏总耗时
  void refreshCatalog();
  refreshSessions();
  refreshSchedules();
  for (const chat of list) {
    if (epoch !== api.epoch) return;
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

initInitialSkin();
api.connect();
