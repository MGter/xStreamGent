// 侧边面板：会话列表（按项目分组，类比反重力左侧栏）、目录（浏览、搜索、预览、编辑、上传下载）、Git、子代理。
// 这几个面板各只有一个，内容跟随“当前对话面板”（最近操作过的那个）的会话与工作区。
import { api, callHere, state } from "./api.js";
import { chooseFolder, confirmBox, promptText, scheduleDialog } from "./dialogs.js";
import { downloadPath } from "./download.js";
import { hintsOpen, isEditable } from "./hints.js";
import { disposeSubagents as disposeSubagentsInPanel, focusSubagent as focusSubagentInPanel, refreshSubagentTree as refreshSubagentTreeInPanel, showSubagents as renderSubagents } from "./subagents.js";
import { $, attempt, codeView, copyText, diffView, h, icon, iconButton, keyLabel, openMenu, pathBaseName, relativeTime, store, toast } from "./util.js";
import { renderFileBody } from "./viewer.js";

let hooks = {}; // app.js 提供：openSession(id)、newSession(cwd)、openSessions() → 各对话面板正看着的会话 id 集合
export function initPanels(options) {
  hooks = options;
}

const panel = (label) => h("section.panel", { tabIndex: -1, ariaLabel: label });
export const sessionsPanel = panel("会话");
export const filesPanel = panel("目录");
export const gitPanel = panel("Git");
export const agentsPanel = panel("子代理");

const button = (label, onclick, props = {}) => h("button", { type: "button", onclick, ...props }, label);

// ---- 会话 -----------------------------------------------------------------------

const sessionView = { archived: false, sort: store("session-sort") ?? "workspace", filter: "" };
let sessionRows = [];
let lastSessionsSig = "";
let sessionsInflight = null;
let sessionsQueued = false;
let hoverPrefetchTimer = 0;
let collapsed = null;
let workspaceOrder = null;
let pinnedSessions = null;
let knownWorkspaces = [];
let hiddenWorkspaces = new Set();
let draggingWorkspace = null;
let draggingPinnedId = null;
let pendingReveal = null;
let locateTimer = 0;
export const getSessionRows = () => sessionRows;
export function setWorkspaceOrder(order) {
  workspaceOrder = Array.isArray(order) ? [...order] : [];
  if (sessionRows.length || knownWorkspaces.length) drawSessions();
}
export function setPinnedSessions(pinned) {
  pinnedSessions = Array.isArray(pinned)
    ? [...new Set(pinned.filter((id) => typeof id === "string" && id))]
    : [];
  drawPinned();
  if (sessionRows.length || knownWorkspaces.length) drawSessions();
}
export function setWorkspacesState({ known, hidden } = {}) {
  if (Array.isArray(known)) knownWorkspaces = known.filter((item) => item && typeof item.workspace === "string");
  if (Array.isArray(hidden)) hiddenWorkspaces = new Set(hidden.filter((item) => typeof item === "string" && item));
  drawSessions();
}
function sortWorkspaceKeys(keys, order) {
  const rank = new Map((order ?? []).map((key, index) => [key, index]));
  return [...keys].sort((a, b) => {
    const ra = rank.has(a) ? rank.get(a) : Infinity;
    const rb = rank.has(b) ? rank.get(b) : Infinity;
    return ra !== rb ? ra - rb : a.localeCompare(b);
  });
}
export function mergeOrderedIds(saved, visibleOrder) {
  const deduped = [...new Set((visibleOrder ?? []).filter(Boolean))];
  const visible = new Set(deduped);
  const base = [...new Set([...(saved ?? []), ...deduped])];
  let index = 0;
  return base.map((key) => (visible.has(key) ? deduped[index++] : key));
}
export function reorderIds(ids, source, target, after = false) {
  if (!source || !target || source === target) return null;
  const next = [...ids];
  const from = next.indexOf(source);
  if (from === -1) return null;
  next.splice(from, 1);
  let to = next.indexOf(target);
  if (to === -1) return null;
  if (after) to += 1;
  next.splice(to, 0, source);
  return next;
}
export function applyPinnedChange(current, sessionId, pinned) {
  const list = [...new Set((current ?? []).filter(Boolean))];
  if (!sessionId) return list;
  if (pinned) return list.includes(sessionId) ? list : [...list, sessionId];
  return list.filter((id) => id !== sessionId);
}
const sessionList = h("div.list");
const sessionFilter = h("input", {
  type: "search", placeholder: "搜索会话", ariaLabel: "搜索会话",
  oninput: () => {
    sessionView.filter = sessionFilter.value.trim().toLowerCase();
    if (sessionView.filter && !projectsOpen) projectsOpen = store("projects-open", true);
    drawSessions();
  },
  onkeydown: (event) => {
    if (event.key !== "Escape" || event.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    if (sessionFilter.value) {
      sessionFilter.value = "";
      sessionView.filter = "";
      drawSessions();
    } else {
      sessionsPanel.focus({ preventScroll: true });
    }
  },
});
export const focusSessionSearch = () => { sessionFilter.focus(); sessionFilter.select(); };
const setSort = (sort) => { sessionView.sort = store("session-sort", sort); drawSessions(); };
const setArchived = (archived) => {
  sessionView.archived = archived;
  if (archived && !projectsOpen) projectsOpen = store("projects-open", true);
  drawSessions();
};
const viewMenu = iconButton("sort", "排序、归档与隐藏项目", () => {
  const hiddenEntries = [...hiddenWorkspaces].map((key) => {
    const info = knownWorkspaces.find((item) => item.workspace === key)
      ?? sessionRows.find((row) => row.workspace === key);
    const place = info?.place || key;
    const remote = info?.remote || null;
    const name = (remote ? `${remote}:` : "") + (pathBaseName(place) || place);
    return { key, name };
  });
  const items = [
    { label: "按项目", checked: sessionView.sort === "workspace", onclick: () => setSort("workspace") },
    { label: "按时间", checked: sessionView.sort === "time", onclick: () => setSort("time") },
    null,
    { icon: "archive", label: "已归档的会话", checked: sessionView.archived, onclick: () => setArchived(!sessionView.archived) },
  ];
  if (hiddenEntries.length) {
    items.push(null, ...hiddenEntries.map(({ key, name }) => ({
      icon: "eye",
      label: `恢复隐藏项目：${name}`,
      onclick: () => toggleWorkspaceHidden(key, false, name),
    })));
  }
  openMenu(viewMenu, items);
});
const newSessionKeyHint = h("span.kbd-hint", {}, keyLabel(state.keys?.["session.new"] ?? "alt+n"));
const newSessionBtn = h("button.side-new", {
  type: "button",
  title: `在当前项目新建会话（${keyLabel(state.keys?.["session.new"] ?? "alt+n")}）`,
  onclick: () => hooks.newSession(""),
}, icon("plus"), h("span", {}, "新建会话"), newSessionKeyHint);
export function syncNewSessionKeyHint() {
  const label = keyLabel(state.keys?.["session.new"] ?? "alt+n");
  newSessionKeyHint.textContent = label;
  newSessionBtn.title = `在当前项目新建会话（${label}）`;
}
const newDirBtn = h("button.side-quick-btn", {
  type: "button",
  title: "在其他目录新建会话…",
  onclick: newSessionIn,
}, icon("folder"), h("span", {}, "打开项目"));
const archivedQuickBtn = h("button.side-quick-btn", {
  type: "button",
  title: "查看或恢复已归档的会话",
  onclick: () => setArchived(!sessionView.archived),
}, icon("archive"), h("span", {}, "已归档"));
// ---- 定时任务（位于 Projects 上方） --------------------------------------------

let scheduleRows = [];
let schedulesOpen = store("schedules-open") ?? true;
const scheduleCount = h("span.side-section-count");
const scheduleList = h("div.sched-list");
const scheduleChevron = h("span.side-section-chevron", { ariaHidden: "true" }, icon("chevron"));
const scheduleAddBtn = iconButton("plus", "新建定时任务", (event) => {
  event.stopPropagation();
  scheduleDialog(null, { workspace: state.meta?.remote ? "" : state.meta?.root ?? "", sessionId: state.meta?.id ?? "" });
}, "side-section-action");
const scheduleToggleHead = h("button.side-section-toggle", {
  type: "button",
  ariaExpanded: String(schedulesOpen),
  onclick: () => {
    schedulesOpen = store("schedules-open", !schedulesOpen);
    drawSchedules();
  },
}, h("span.side-section-icon", { ariaHidden: "true" }, icon("clock")), h("span.side-section-label", {}, "定时任务"), scheduleCount, scheduleChevron);
const scheduleBox = h("div.side-section.side-schedule", {},
  h("div.side-section-head", {}, scheduleToggleHead, scheduleAddBtn),
  scheduleList);

function formatNextRun(ts) {
  if (!ts) return "未排期";
  const diff = Math.round(ts - Date.now() / 1000);
  if (diff <= 0) return "即将执行";
  if (diff < 60) return `${diff}秒后`;
  if (diff < 3600) return `${Math.round(diff / 60)}分后`;
  const dt = new Date(ts * 1000);
  const now = new Date();
  const hh = String(dt.getHours()).padStart(2, "0");
  const mm = String(dt.getMinutes()).padStart(2, "0");
  if (dt.toDateString() === now.toDateString()) return `${hh}:${mm}`;
  return `${dt.getMonth() + 1}/${dt.getDate()} ${hh}:${mm}`;
}

export async function refreshSchedules() {
  const rows = await api.call("schedules.list").catch(() => null);
  if (rows) setSchedules(rows);
}

export function setSchedules(rows) {
  scheduleRows = Array.isArray(rows) ? rows : [];
  drawSchedules();
}

function drawSchedules() {
  const enabledCount = scheduleRows.filter((row) => row.enabled).length;
  scheduleCount.textContent = scheduleRows.length ? `${enabledCount}/${scheduleRows.length}` : "";
  scheduleBox.classList.toggle("collapsed", !schedulesOpen);
  scheduleToggleHead.setAttribute("aria-expanded", String(schedulesOpen));
  scheduleList.hidden = !schedulesOpen;
  if (!scheduleRows.length) {
    scheduleList.replaceChildren(
      h("button.sched-empty", {
        type: "button",
        onclick: () => scheduleDialog(null, { workspace: state.meta?.remote ? "" : state.meta?.root ?? "", sessionId: state.meta?.id ?? "" }),
      }, "暂无定时任务，点击新建"));
    return;
  }
  scheduleList.replaceChildren(...scheduleRows.map((row) => {
    const active = row.lastStatus === "running" || row.lastStatus === "queued";
    const statusClass = active ? "running"
      : ["failed", "interrupted"].includes(row.lastStatus) ? "failed"
      : row.lastStatus === "ok" ? "ok" : !row.enabled ? "paused" : "idle";
    const statusTitle = row.lastStatus === "running" ? "运行中"
      : row.lastStatus === "queued" ? "已排队，尚未执行"
      : row.lastStatus === "interrupted" ? "上次中断，执行结果未知"
      : row.lastStatus === "skipped" ? "上次已取消"
      : row.lastStatus === "failed" ? `上次失败：${row.lastError || ""}`
      : row.lastStatus === "ok" ? "上次成功" : !row.enabled ? "已停用" : "等待触发";
    const toggleBtn = iconButton("power", row.enabled ? "点击停用" : "点击启用", (event) => {
      event.stopPropagation();
      attempt(api.call("schedules.toggle", { id: row.id, enabled: !row.enabled }));
    }, "sched-toggle");
    toggleBtn.setAttribute("aria-pressed", String(Boolean(row.enabled)));
    const runBtn = iconButton("play", "立即执行一次", (event) => {
      event.stopPropagation();
      attempt(api.call("schedules.run", { id: row.id }));
    }, "sched-run");
    runBtn.disabled = active;
    const metaParts = [row.summary, statusTitle];
    if (row.enabled && row.nextRunAt) metaParts.push(formatNextRun(row.nextRunAt));
    else if (!row.enabled) metaParts.push("已停用");
    return h("div.sched-row" + (!row.enabled ? ".disabled" : ""), {},
      h("button.sched-main", {
        type: "button",
        title: `${row.name}\n${row.summary}\n${row.prompt.slice(0, 120)}${row.lastError ? `\n错误：${row.lastError}` : ""}`,
        onclick: () => scheduleDialog(row, { workspace: state.meta?.remote ? "" : state.meta?.root ?? "", sessionId: state.meta?.id ?? "" }),
      },
      h("span.sched-dot." + statusClass, { title: statusTitle }),
      h("span.sched-text", {},
        h("span.sched-name", {}, row.name),
        h("span.dim.sched-meta", {}, metaParts.join(" · ")))),
      h("span.sched-actions", {}, runBtn, toggleBtn));
  }));
}
drawSchedules();

// ---- 置顶任务（位于定时任务与项目中间，支持拖动排序，新加项排在末尾） -----------------

let pinnedOpen = store("pinned-open") ?? true;
const pinnedCount = h("span.side-section-count");
const pinnedList = h("div.pinned-list");
const pinnedChevron = h("span.side-section-chevron", { ariaHidden: "true" }, icon("chevron"));
const pinnedToggleHead = h("button.side-section-toggle", {
  type: "button",
  ariaExpanded: String(pinnedOpen),
  onclick: () => {
    pinnedOpen = store("pinned-open", !pinnedOpen);
    drawPinned();
  },
}, h("span.side-section-icon", { ariaHidden: "true" }, icon("pin")), h("span.side-section-label", {}, "置顶"), pinnedCount, pinnedChevron);
const pinnedBox = h("div.side-section.side-pinned", {},
  h("div.side-section-head", {}, pinnedToggleHead),
  pinnedList);

async function toggleSessionPin(sessionId, pinned) {
  const previous = [...(pinnedSessions ?? state.hello?.pinnedSessions ?? [])];
  const next = applyPinnedChange(previous, sessionId, pinned);
  if (next.length === previous.length && next.every((id, index) => id === previous[index])) return;
  pinnedSessions = next;
  drawPinned();
  drawSessions();
  const saved = await attempt(api.call("session.pin", { session: sessionId, pinned }));
  if (!saved) {
    pinnedSessions = previous;
    drawPinned();
    drawSessions();
    return;
  }
  pinnedSessions = saved;
  drawPinned();
  drawSessions();
}

async function commitPinnedOrder(nextVisible, currentVisible) {
  if (nextVisible.every((id, index) => id === currentVisible[index])) return;
  const previous = [...(pinnedSessions ?? state.hello?.pinnedSessions ?? [])];
  pinnedSessions = mergeOrderedIds(previous, nextVisible);
  drawPinned();
  const saved = await attempt(api.call("sessions.reorder_pinned", { order: nextVisible }));
  if (!saved) {
    pinnedSessions = previous;
    drawPinned();
    return;
  }
  pinnedSessions = saved;
}

function drawPinned() {
  pinnedSessions ??= [...(state.hello?.pinnedSessions ?? [])];
  const byId = new Map(sessionRows.map((row) => [row.id, row]));
  const allPinnedRows = pinnedSessions
    .map((id) => byId.get(id))
    .filter((row) => row && !row.archived);
  const visibleRows = sessionView.filter
    ? allPinnedRows.filter((row) => `${row.title} ${row.workspace}`.toLowerCase().includes(sessionView.filter))
    : allPinnedRows;
  if (sessionView.filter && visibleRows.length && !pinnedOpen) {
    pinnedOpen = store("pinned-open", true);
  }
  pinnedCount.textContent = allPinnedRows.length ? String(allPinnedRows.length) : "";
  pinnedBox.classList.toggle("collapsed", !pinnedOpen);
  pinnedToggleHead.setAttribute("aria-expanded", String(pinnedOpen));
  pinnedList.hidden = !pinnedOpen;
  if (!visibleRows.length) {
    const emptyText = allPinnedRows.length && sessionView.filter
      ? "没有匹配的置顶任务"
      : "暂无置顶任务，点击任务右侧 ↑ 置顶";
    pinnedList.replaceChildren(h("p.dim.pinned-empty", {}, emptyText));
    return;
  }
  const visibleIds = visibleRows.map((row) => row.id);
  const canDrag = visibleIds.length > 1;
  const clearDropMarks = () => {
    for (const el of pinnedList.querySelectorAll(".drop-before, .drop-after")) {
      el.classList.remove("drop-before", "drop-after");
    }
  };
  pinnedList.replaceChildren(...visibleRows.map((row) => {
    const el = sessionRow(row, { pinnedSection: true, draggable: canDrag });
    if (canDrag) {
      el.addEventListener("dragstart", (event) => {
        if (event.target.closest?.(".session-actions, button.icon-button")) {
          event.preventDefault();
          return;
        }
        draggingPinnedId = row.id;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", row.id);
        setTimeout(() => el.classList.add("dragging"), 0);
      });
      el.addEventListener("dragover", (event) => {
        if (!draggingPinnedId || draggingPinnedId === row.id) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        const rect = el.getBoundingClientRect();
        const after = event.clientY > rect.top + rect.height / 2;
        clearDropMarks();
        el.classList.toggle("drop-after", after);
        el.classList.toggle("drop-before", !after);
      });
      el.addEventListener("dragleave", (event) => {
        if (!el.contains(event.relatedTarget)) el.classList.remove("drop-before", "drop-after");
      });
      el.addEventListener("drop", (event) => {
        if (!draggingPinnedId || draggingPinnedId === row.id) return;
        event.preventDefault();
        const rect = el.getBoundingClientRect();
        const after = el.classList.contains("drop-after") || event.clientY > rect.top + rect.height / 2;
        const source = draggingPinnedId;
        draggingPinnedId = null;
        clearDropMarks();
        const nextVisible = reorderIds(visibleIds, source, row.id, after);
        if (nextVisible) commitPinnedOrder(nextVisible, visibleIds);
      });
      el.addEventListener("dragend", () => {
        draggingPinnedId = null;
        el.classList.remove("dragging");
        clearDropMarks();
      });
    }
    return el;
  }));
}
drawPinned();

let projectsOpen = store("projects-open") ?? true;
let visibleCollapsibleWorkspaces = [];
const projectsHeadLabel = h("span.side-section-label", {}, "项目");
const projectsCount = h("span.side-section-count");
const projectsChevron = h("span.side-section-chevron", { ariaHidden: "true" }, icon("chevron"));
const collapseAllProjectsBtn = iconButton("foldAll", "全部收起项目文件夹", (event) => {
  event.stopPropagation();
  if (sessionView.sort !== "workspace" || !visibleCollapsibleWorkspaces.length) return;
  if (!projectsOpen) {
    projectsOpen = store("projects-open", true);
    syncProjectsSection();
  }
  collapsed ??= new Set(state.hello?.collapsed ?? []);
  const allCollapsed = visibleCollapsibleWorkspaces.every((ws) => collapsed.has(ws));
  const nextCollapsed = !allCollapsed;
  for (const ws of visibleCollapsibleWorkspaces) {
    const isClosed = collapsed.has(ws);
    if (nextCollapsed && !isClosed) {
      collapsed.add(ws);
      attempt(api.call("workspaces.collapse", { workspace: ws, collapsed: true }));
    } else if (!nextCollapsed && isClosed) {
      collapsed.delete(ws);
      attempt(api.call("workspaces.collapse", { workspace: ws, collapsed: false }));
    }
  }
  drawSessions();
}, "side-section-action");
function syncCollapseAllBtn() {
  const show = sessionView.sort === "workspace" && visibleCollapsibleWorkspaces.length > 0;
  collapseAllProjectsBtn.hidden = !show;
  if (!show) return;
  collapsed ??= new Set(state.hello?.collapsed ?? []);
  const allCollapsed = visibleCollapsibleWorkspaces.every((ws) => collapsed.has(ws));
  collapseAllProjectsBtn.replaceChildren(icon(allCollapsed ? "unfoldAll" : "foldAll"));
  const tip = allCollapsed ? "全部展开项目文件夹" : "全部收起项目文件夹（仅看文件夹）";
  collapseAllProjectsBtn.title = tip;
  collapseAllProjectsBtn.setAttribute("aria-label", tip);
}
const projectsToggleHead = h("button.side-section-toggle", {
  type: "button",
  ariaExpanded: String(projectsOpen),
  onclick: () => {
    projectsOpen = store("projects-open", !projectsOpen);
    syncProjectsSection();
  },
}, h("span.side-section-icon", { ariaHidden: "true" }, icon("folder")), projectsHeadLabel, projectsCount, projectsChevron);
const projectsBox = h("div.side-section.side-projects" + (!projectsOpen ? ".collapsed" : ""), {},
  h("div.side-section-head", {}, projectsToggleHead, collapseAllProjectsBtn, viewMenu),
  sessionList);
function syncProjectsSection(countText = null) {
  projectsBox.classList.toggle("collapsed", !projectsOpen);
  projectsToggleHead.setAttribute("aria-expanded", String(projectsOpen));
  sessionList.hidden = !projectsOpen;
  if (countText !== null) projectsCount.textContent = countText;
}
syncProjectsSection("");
sessionsPanel.append(
  h("div.side-top", {}, newSessionBtn, h("div.side-quick", {}, newDirBtn, archivedQuickBtn)),
  h("div.search", {}, sessionFilter),
  scheduleBox,
  pinnedBox,
  projectsBox);
sessionsPanel.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.defaultPrevented || event.isComposing || event.repeat) return;
  if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
  if (hintsOpen() || document.querySelector("dialog[open]")) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.closest?.(".menu") || isEditable(target)) return;
  event.preventDefault();
  event.stopPropagation();
  if (sessionView.archived) {
    setArchived(false);
    sessionsPanel.focus({ preventScroll: true });
    return;
  }
  hooks.collapseLeft?.();
});

const newSession = (cwd) => hooks.newSession(cwd);

async function toggleWorkspaceHidden(workspace, hidden, name) {
  const previous = new Set(hiddenWorkspaces);
  if (hidden) hiddenWorkspaces.add(workspace);
  else hiddenWorkspaces.delete(workspace);
  drawSessions();
  const res = await attempt(api.call("workspaces.hide", { workspace, hidden }));
  if (!res) {
    hiddenWorkspaces = previous;
    drawSessions();
    return;
  }
  setWorkspacesState(res);
  toast(hidden ? `已隐藏项目 ${name}（下次在此新建或继续聊会话时自动恢复）` : `已恢复项目 ${name}`);
}

export async function newSessionIn() {
  const start = state.meta?.remote ? state.hello.root : state.meta?.root ?? "";
  const path = await chooseFolder("在哪个目录新建会话（本机）", start, (folder) => api.call("folders", { path: folder }),
    (parent, name) => api.call("folders.create", { parent, name }));
  if (path) newSession(path);
}

/** O(1) 原地更新侧栏当前/已打开会话高亮状态（含所属项目 .has-current），不请求后端也不重建列表 DOM。 */
export function markActiveSessions() {
  const currentId = state.meta?.id ?? "";
  const openSet = hooks.openSessions ? hooks.openSessions() : new Set();
  const currentRow = currentId ? sessionRows.find((row) => row.id === currentId) : null;
  const currentWorkspace = sessionView.sort === "workspace" ? (currentRow?.workspace ?? "") : "";
  for (const container of [pinnedList, sessionList]) {
    for (const el of container.children) {
      const sid = el.dataset?.sessionId;
      if (sid) {
        const isCurrent = sid === currentId;
        el.classList.toggle("current", isCurrent);
        el.classList.toggle("open", !isCurrent && openSet.has(sid));
        continue;
      }
      const ws = el.dataset?.workspace;
      if (ws) {
        el.classList.toggle("has-current", Boolean(currentWorkspace) && ws === currentWorkspace);
      }
    }
  }
}

/** 快速定位并展开侧栏里目标会话所属的 Project，可选平滑滚动与高亮脉冲。 */
export function revealSession(sessionId, { scroll = true, pulse = false } = {}) {
  if (!sessionId) return;
  const row = sessionRows.find((item) => item.id === sessionId);
  if (!row) {
    pendingReveal = { sessionId, scroll, pulse };
    return;
  }
  pendingReveal = null;
  let needsRedraw = false;
  if (!projectsOpen) {
    projectsOpen = store("projects-open", true);
    needsRedraw = true;
  }
  if (sessionView.archived !== Boolean(row.archived)) {
    sessionView.archived = Boolean(row.archived);
    needsRedraw = true;
  }
  if (sessionView.filter && !`${row.title} ${row.workspace}`.toLowerCase().includes(sessionView.filter)) {
    sessionFilter.value = "";
    sessionView.filter = "";
    needsRedraw = true;
  }
  if (sessionView.sort === "workspace") {
    collapsed ??= new Set(state.hello?.collapsed ?? []);
    if (collapsed.has(row.workspace)) {
      collapsed.delete(row.workspace);
      attempt(api.call("workspaces.collapse", { workspace: row.workspace, collapsed: false }));
      needsRedraw = true;
    }
  }
  let el = [...sessionList.children].find((node) => node.dataset?.sessionId === sessionId);
  if (needsRedraw || (!el && !(!sessionView.archived && hiddenWorkspaces.has(row.workspace)))) {
    drawSessions();
    el = [...sessionList.children].find((node) => node.dataset?.sessionId === sessionId);
  } else {
    markActiveSessions();
  }
  if (!el) return;
  if (scroll) {
    const behavior = matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
    const prev = el.previousElementSibling;
    if (prev?.classList.contains("group-wrap")) {
      const listRect = sessionList.getBoundingClientRect();
      const prevRect = prev.getBoundingClientRect();
      if (prevRect.top < listRect.top) {
        prev.scrollIntoView({ block: "nearest", behavior });
      }
    }
    el.scrollIntoView({ block: "nearest", behavior });
  }
  if (pulse) {
    for (const active of sessionList.querySelectorAll(".just-located")) {
      active.classList.remove("just-located");
    }
    void el.offsetWidth;
    el.classList.add("just-located");
    clearTimeout(locateTimer);
    locateTimer = setTimeout(() => {
      el?.classList.remove("just-located");
      locateTimer = 0;
    }, 700);
  }
}

export async function refreshSessions() {
  if (sessionsInflight) {
    sessionsQueued = true;
    return sessionsInflight;
  }
  const run = (async () => {
    try {
      const rows = await api.call("sessions.list").catch(() => null);
      if (!rows) return;
      const sig = JSON.stringify(rows);
      sessionRows = rows;
      if (sig === lastSessionsSig && sessionList.childElementCount > 0) {
        markActiveSessions();
      } else {
        lastSessionsSig = sig;
        drawSessions();
      }
      if (pendingReveal && sessionRows.some((item) => item.id === pendingReveal.sessionId)) {
        const next = pendingReveal;
        pendingReveal = null;
        revealSession(next.sessionId, { scroll: next.scroll, pulse: next.pulse });
      }
      hooks.sessionsUpdated?.(rows);
    } finally {
      sessionsInflight = null;
      if (sessionsQueued) {
        sessionsQueued = false;
        refreshSessions();
      }
    }
  })();
  sessionsInflight = run;
  return run;
}

function scheduleHoverPrefetch(id) {
  if (!id || id === state.meta?.id) return;
  clearTimeout(hoverPrefetchTimer);
  hoverPrefetchTimer = setTimeout(() => {
    hoverPrefetchTimer = 0;
    if (id !== state.meta?.id) hooks.prefetchSession?.(id);
  }, 45);
}

function sessionRow(row, { pinnedSection = false, pinnedIds = new Set(), draggable = false } = {}) {
  const title = row.title === row.id.slice(-8) ? "新会话" : row.title; // 还没起名时服务端给的是 ID 尾巴
  const rename = async () => {
    const name = await promptText("重命名会话", title);
    if (name) await attempt(api.call("session.rename", { session: row.id, title: name }));
  };
  const archive = async () => {
    const done = await attempt(api.call("session.archive", { session: row.id, archived: !row.archived }).then(() => true));
    if (done) toast(row.archived ? "已恢复到会话列表" : "已归档；可在“已归档”里查看和恢复");
  };
  const remove = async () => {
    if (!await confirmBox(`永久删除会话「${title}」？聊天记录和封存记录将被删除，不可撤销。工作区文件、上传附件副本、工具留底和已导出的审计文件将保留。`, "永久删除")) return;
    const done = await attempt(api.call("session.delete", { session: row.id, confirmed: true }).then(() => true));
    if (done) {
      toast("会话已删除");
      refreshSessions();
    }
  };
  const more = iconButton("more", "更多操作", () => openMenu(more, [
    { icon: "edit", label: "重命名", onclick: rename },
    { icon: "layout", label: "在旁边打开", onclick: () => hooks.openBeside(row.id) },
    { icon: "copy", label: "复制会话 ID", hint: row.id, onclick: () => copyText(row.id) },
    { icon: "trash", label: "删除会话", danger: true, onclick: remove },
  ]));
  const isPinned = pinnedIds.has(row.id);
  const actions = [];
  if (pinnedSection) {
    actions.push(iconButton("down", "取消置顶", (event) => {
      event.stopPropagation();
      toggleSessionPin(row.id, false);
    }, "session-unpin"), more);
  } else {
    if (!row.archived) {
      actions.push(iconButton(
        isPinned ? "down" : "up",
        isPinned ? "取消置顶" : "置顶",
        (event) => {
          event.stopPropagation();
          toggleSessionPin(row.id, !isPinned);
        },
        isPinned ? "session-pin is-pinned" : "session-pin",
      ));
    }
    const archiveButton = row.archived
      ? iconButton("unarchive", "恢复", archive)
      : iconButton("archive", "归档", archive);
    actions.push(archiveButton, more);
  }
  const where = row.id === state.meta?.id ? ".current" : hooks.openSessions().has(row.id) ? ".open" : "";
  const rowCls = pinnedSection ? ".row.pinned-row" + where : ".row" + where;
  const indicator = row.badge?.kind === "running"
    ? h("span.session-ring", { title: row.badge.text })
    : row.badge
      ? h("span.session-dot." + row.badge.kind, { title: row.badge.text })
      : null;
  const projectLabel = pathBaseName(row.place) || row.place;
  const mainTitle = [
    title,
    new Date(row.updated * 1000).toLocaleString("zh-CN"),
    `${row.remote ? row.remote + ":" : ""}${row.workspace}`,
    pinnedSection && draggable ? "拖动调整置顶顺序" : "",
  ].filter(Boolean).join("\n");
  return h("div" + rowCls, { "data-session-id": row.id, draggable: pinnedSection ? draggable : undefined },
    h("button.main", {
      type: "button",
      title: mainTitle,
      onpointerenter: () => scheduleHoverPrefetch(row.id),
      onfocus: () => scheduleHoverPrefetch(row.id),
      onclick: () => hooks.openSession(row.id),
    },
      indicator,
      h("span.main-text", {},
        h("span.title", {}, title),
        (pinnedSection || sessionView.sort === "time") ? h("span.dim.sub", {}, row.remote ? h("span.blue", {}, `${row.remote}:`) : null, projectLabel) : null),
      h("span.dim.when", {}, row.badge?.kind === "approval" ? "审批" : row.badge?.kind === "question" ? "待答" : relativeTime(row.updated))),
    h("span.session-actions", {}, ...actions));
}

/** 时间分组：今天 / 昨天 / 近 7 天 / 更早。 */
function periodOf(seconds) {
  const midnight = new Date().setHours(0, 0, 0, 0) / 1000;
  return seconds >= midnight ? "今天" : seconds >= midnight - 86400 ? "昨天" : seconds >= midnight - 6 * 86400 ? "近 7 天" : "更早";
}

function drawSessions() {
  collapsed ??= new Set(state.hello?.collapsed ?? []);
  workspaceOrder ??= [...(state.hello?.workspaceOrder ?? [])];
  pinnedSessions ??= [...(state.hello?.pinnedSessions ?? [])];
  drawPinned();
  const pinnedSet = new Set(pinnedSessions);
  viewMenu.classList.toggle("active", sessionView.archived);
  archivedQuickBtn.classList.toggle("active", sessionView.archived);
  projectsHeadLabel.textContent = sessionView.archived ? "已归档" : sessionView.sort === "workspace" ? "项目" : "最近会话";
  sessionList.dataset.mode = sessionView.sort;
  sessionFilter.placeholder = sessionView.archived ? "搜索已归档的会话" : "搜索会话";
  const rows = sessionRows.filter((row) => row.archived === sessionView.archived &&
    `${row.title} ${row.workspace}`.toLowerCase().includes(sessionView.filter));
  let renderedGroups = 0;
  if (sessionView.sort === "time") {
    visibleCollapsibleWorkspaces = [];
    syncCollapseAllBtn();
    let last = "";
    sessionList.replaceChildren(...rows.flatMap((row) => {
      const period = periodOf(row.updated);
      const title = period === last ? [] : [h("h4.group", {}, period)];
      last = period;
      return [...title, sessionRow(row, { pinnedIds: pinnedSet })];
    }));
  } else {
    const groups = new Map();
    const metaByWorkspace = new Map();
    for (const row of rows) {
      if (!sessionView.archived && !sessionView.filter && hiddenWorkspaces.has(row.workspace)) continue;
      if (!groups.has(row.workspace)) groups.set(row.workspace, []);
      groups.get(row.workspace).push(row);
      if (!metaByWorkspace.has(row.workspace)) {
        metaByWorkspace.set(row.workspace, { remote: row.remote, place: row.place });
      }
    }
    // 非归档模式下：保留所有曾经创建过的未隐藏项目，即使当前 0 个会话也不消失
    if (!sessionView.archived) {
      for (const known of knownWorkspaces) {
        const ws = known.workspace;
        if (hiddenWorkspaces.has(ws)) continue;
        if (sessionView.filter && !`${known.place || ""} ${ws}`.toLowerCase().includes(sessionView.filter)) continue;
        if (!groups.has(ws)) groups.set(ws, []);
        if (!metaByWorkspace.has(ws)) {
          metaByWorkspace.set(ws, { remote: known.remote ?? null, place: known.place || ws });
        }
      }
    }
    const orderedKeys = sortWorkspaceKeys(groups.keys(), workspaceOrder);
    renderedGroups = orderedKeys.length;
    const clearDropMarks = () => {
      for (const el of sessionList.querySelectorAll(".drop-before, .drop-after")) {
        el.classList.remove("drop-before", "drop-after");
      }
    };
    const commitOrder = async (nextVisible) => {
      if (nextVisible.every((key, index) => key === orderedKeys[index])) return;
      const previous = workspaceOrder;
      workspaceOrder = mergeOrderedIds(workspaceOrder, nextVisible);
      drawSessions();
      const saved = await attempt(api.call("workspaces.reorder", { order: nextVisible }));
      if (!saved) {
        workspaceOrder = previous;
        drawSessions();
      } else {
        workspaceOrder = saved;
      }
    };
    visibleCollapsibleWorkspaces = orderedKeys.filter((ws) => (groups.get(ws)?.length ?? 0) > 0);
    syncCollapseAllBtn();
    sessionList.replaceChildren(...orderedKeys.flatMap((workspace) => {
      const members = groups.get(workspace) ?? [];
      const closed = collapsed.has(workspace);
      const toggle = () => {
        if (!members.length) return;
        closed ? collapsed.delete(workspace) : collapsed.add(workspace);
        attempt(api.call("workspaces.collapse", { workspace, collapsed: !closed }));
        drawSessions();
      };
      const info = metaByWorkspace.get(workspace) ?? { remote: null, place: workspace };
      const { remote, place } = info;
      const name = (remote ? `${remote}:` : "") + (pathBaseName(place) || place);
      const hideProject = !sessionView.archived
        ? iconButton(
          "eyeOff",
          `隐藏项目 ${name}（下次在此新建或继续聊会话时自动恢复）`,
          (event) => { event.stopPropagation(); toggleWorkspaceHidden(workspace, true, name); },
          "group-hide"
        )
        : null;
      const addInProject = !remote
        ? iconButton("plus", `在 ${name} 新建会话`, (event) => { event.stopPropagation(); newSession(workspace); }, "group-add")
        : null;
      const currentId = state.meta?.id ?? "";
      const hasCurrent = members.some((member) => member.id === currentId);
      const wrap = h(
        "div.group-wrap"
        + (!members.length ? ".empty-project" : "")
        + (closed && members.length ? ".collapsed" : "")
        + (hasCurrent ? ".has-current" : ""),
        {
          draggable: orderedKeys.length > 1,
          "data-workspace": workspace,
        },
        h("button.group", {
          type: "button",
          ariaExpanded: members.length ? String(!closed) : undefined,
          onclick: toggle,
          title: orderedKeys.length > 1 ? `${workspace}\n${members.length ? "点击折叠/展开 · " : ""}拖动调整顺序` : workspace,
        },
        h("span.group-chevron" + (!members.length ? ".is-empty" : ""), { ariaHidden: "true" }, members.length ? icon("chevron") : null),
        h("span.group-icon", {}, icon("folder")),
        h("span.group-name", {}, name),
        h("span.group-count", {}, closed && members.length ? `${members.length}` : "")),
        hideProject,
        addInProject
      );
      wrap.addEventListener("dragstart", (event) => {
        if (event.target.closest?.(".group-add, .group-hide") || orderedKeys.length <= 1) {
          event.preventDefault();
          return;
        }
        draggingWorkspace = workspace;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", workspace);
        setTimeout(() => wrap.classList.add("dragging"), 0);
      });
      wrap.addEventListener("dragover", (event) => {
        if (!draggingWorkspace || draggingWorkspace === workspace) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        const rect = wrap.getBoundingClientRect();
        const after = event.clientY > rect.top + rect.height / 2;
        clearDropMarks();
        wrap.classList.toggle("drop-after", after);
        wrap.classList.toggle("drop-before", !after);
      });
      wrap.addEventListener("dragleave", (event) => {
        if (!wrap.contains(event.relatedTarget)) wrap.classList.remove("drop-before", "drop-after");
      });
      wrap.addEventListener("drop", (event) => {
        if (!draggingWorkspace || draggingWorkspace === workspace) return;
        event.preventDefault();
        const rect = wrap.getBoundingClientRect();
        const after = wrap.classList.contains("drop-after") || event.clientY > rect.top + rect.height / 2;
        const source = draggingWorkspace;
        draggingWorkspace = null;
        clearDropMarks();
        const nextVisible = reorderIds(orderedKeys, source, workspace, after);
        if (nextVisible) commitOrder(nextVisible);
      });
      wrap.addEventListener("dragend", () => {
        draggingWorkspace = null;
        wrap.classList.remove("dragging");
        clearDropMarks();
      });
      return [wrap, ...(closed ? [] : members.map((member) => sessionRow(member, { pinnedIds: pinnedSet })))];
    }));
  }
  const countNum = sessionView.sort === "time" || sessionView.archived ? rows.length : renderedGroups;
  syncProjectsSection(countNum > 0 ? String(countNum) : "");
  const hasVisibleContent = sessionView.sort === "time" ? rows.length > 0 : renderedGroups > 0;
  if (!hasVisibleContent) sessionList.append(h("p.dim.empty", {}, sessionView.filter ? "没有匹配的会话" : sessionView.archived ? "没有已归档的会话" : "还没有会话"),
    sessionView.archived && !sessionView.filter ? button("返回会话列表", () => setArchived(false)) : "");
}

// ---- 目录 -----------------------------------------------------------------------

const files = { path: "", preview: null, editing: false };
const filesHead = h("header");
const filesBody = h("div.list");
const fileSearch = h("input", {
  type: "search", ariaLabel: "搜索文件", title: "空格分隔多个条件，!词 表示排除",
  oninput: () => scheduleSearch(),
  onkeydown: (event) => {
    if (event.key !== "Escape" || event.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    if (fileSearch.value) {
      fileSearch.value = "";
      scheduleSearch();
    } else {
      filesPanel.focus({ preventScroll: true });
    }
  },
});
const fullText = h("input", { type: "checkbox", onchange: () => scheduleSearch() });
const searchBar = h("div.search", {}, fileSearch, h("label", {}, fullText, "全文"));
const uploader = h("input", { type: "file", multiple: true, hidden: true, onchange: () => { upload([...uploader.files]); uploader.value = ""; } });
filesPanel.append(filesHead, searchBar, filesBody, uploader);
filesPanel.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
  if (document.querySelector("dialog[open]")) return;
  if (files.editing) {
    // 编辑态下按 Esc 只失焦输入框，不直接退出到功能选择面板，避免误丢修改
    if (!isEditable(event.target)) event.stopPropagation();
    return;
  }
  if (!files.preview) return;
  if (event.target.type === "search" && event.target.value) return;
  event.preventDefault();
  event.stopPropagation();
  leaveFile(files.preview);
});

const join = (folder, name) => (folder ? `${folder}/${name}` : name);
const parentOf = (path) => path.split("/").slice(0, -1).join("/");

function crumbs(path) {
  const parts = path ? path.split("/") : [];
  return h("span.crumbs", {}, button(pathBaseName(state.meta.root) || state.meta.root, () => openFolder(""), { title: state.meta.root }),
    ...parts.map((part, index) => button(part, () => openFolder(parts.slice(0, index + 1).join("/")))));
}

export async function openFolder(path) {
  if (!state.meta) return;
  const session = state.meta.id;
  const result = await attempt(callHere("files.list", { path }));
  if (!result || session !== state.meta.id) return;
  const hadFocus = filesPanel.contains(document.activeElement);
  Object.assign(files, { path: result.path, preview: null, editing: false });
  fileSearch.value = "";
  fileSearch.placeholder = "搜索文件";
  searchBar.hidden = false;
  // 远程工作区只能下载单个文件：整目录打包与上传都不提供
  filesHead.replaceChildren(crumbs(result.path), h("span.spacer"),
    state.meta.remote ? "" : iconButton("download", "打包下载此目录（zip，不含 .git）", () => downloadPath(session, result.path)),
    state.meta.remote ? "" : iconButton("upload", "上传到此目录（也可以拖进来）", () => uploader.click()), iconButton("refresh", "刷新", () => openFolder(files.path)));
  const rows = result.entries.map((entry) => fileRow(entry.path, entry.name + (entry.folder ? "/" : ""), entry.folder));
  if (result.path) rows.unshift(fileRow(parentOf(result.path), "../", true));
  filesBody.replaceChildren(...(rows.length ? rows : [h("p.dim.empty", {}, "空目录")]));
  if (hadFocus && !filesPanel.contains(document.activeElement)) {
    filesPanel.focus({ preventScroll: true });
  }
}

/** 目录里的一行：点开进入或预览；悬停（触屏上常显）时右侧有下载按钮，目录打成 zip。 */
function fileRow(path, label, folder, note = "") {
  const session = state.meta.id;
  const open = h("button.open", { type: "button", onclick: () => (folder ? openFolder(path) : openFile(path)) },
    icon(folder ? "folder" : "file"), h("span", {}, note ? h("span.dim", {}, note + " ") : null, label));
  const actions = [];
  if (label !== "../") {
    actions.push(iconButton("at", `引用 ${label} 到输入框`, () => hooks.quoteToInput?.(path)));
  }
  const downloadable = label !== "../" && !(folder && state.meta.remote);
  if (downloadable) {
    actions.push(iconButton("download", folder ? `打包下载 ${label}（zip）` : `下载 ${label}`, () => downloadPath(session, path)));
  }
  return h("div.row.file" + (folder ? ".folder" : ""), {}, open,
    actions.length ? h("span.actions", {}, ...actions) : null);
}

let searchTimer = 0;
let searchRound = 0;
function scheduleSearch() {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(async () => {
    const query = fileSearch.value.trim();
    const round = ++searchRound;
    if (!query) return openFolder(files.path);
    const found = await attempt(callHere("files.search", { query, path: files.path, text: fullText.checked }));
    if (!found || round !== searchRound) return; // 结果已过时
    filesBody.replaceChildren(found.problem ? h("p.warning", {}, found.problem) : "",
      ...found.results.map((hit) => fileRow(hit.path, hit.path, hit.folder, `[${hit.kind}]`)),
      found.results.length || found.problem ? "" : h("p.dim.empty", {}, "没有找到"));
  }, 200);
}

export async function openFile(path) {
  const session = state.meta?.id ?? "";
  if (!session) return;
  const file = await attempt(callHere("files.read", { path }));
  if (!file || session !== state.meta?.id) return;
  showFile(file);
}

/** 从预览返回：是从搜索结果点进来的就回到那次搜索。 */
async function leaveFile(path) {
  const query = fileSearch.value;
  if (!query.trim()) return openFolder(parentOf(path));
  await openFolder(files.path);
  fileSearch.value = query;
  scheduleSearch();
}

let unsaved = () => false;
export const hasUnsavedFile = () => unsaved();

function showFile(file, raw = false) {
  unsaved = () => false;
  files.editing = false;
  const { path, kind } = file;
  const session = state.meta.id;
  files.preview = path;
  searchBar.hidden = true;
  const toggleLabel = kind === "markdown" ? (raw ? "排版" : "源码")
    : kind === "csv" ? (raw ? "表格" : "源码")
    : (kind === "svg" || kind === "html") ? (raw ? "预览" : "源码")
    : "";
  filesHead.replaceChildren(
    iconButton("back", fileSearch.value.trim() ? "返回搜索结果（Esc）" : "返回目录（Esc）", () => leaveFile(path)),
    h("b.path", { title: path }, path),
    h("span.spacer"),
    toggleLabel ? button(toggleLabel, () => showFile(file, !raw)) : "",
    file.editable ? button("编辑", () => editFile(file)) : "",
    iconButton("download", "下载", () => downloadPath(session, path)),
    iconButton("refresh", "刷新", () => openFile(path)));
  const host = h("div.inline-viewer");
  renderFileBody(host, file, session, { raw, onOpenFile: (target) => openFile(target) });
  filesBody.replaceChildren(host);
  if (filesPanel.isConnected && !filesPanel.contains(document.activeElement)) {
    filesPanel.focus({ preventScroll: true });
  }
}

function editFile(file) {
  const session = state.meta.id; // 编辑期间可能切到别的会话：始终存回原来的工作区
  files.editing = true;
  const finish = (result) => {
    files.editing = false;
    showFile(result);
    if (state.meta?.id !== session) openFolder("");
  };
  const area = h("textarea.editor", { value: file.text, spellcheck: false, ariaLabel: `编辑 ${file.path}` });
  const save = async () => {
    const saved = await attempt(api.call("files.write", { session, path: file.path, text: area.value, stamp: file.stamp }));
    if (!saved) return;
    toast("已保存");
    finish(saved);
    refreshGit();
  };
  const cancel = async () => {
    if (area.value === file.text || await confirmBox("放弃未保存的修改？", "放弃")) finish(file);
  };
  area.onkeydown = (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "s") { event.preventDefault(); save(); }
    if (event.key === "Tab" && !event.shiftKey) { event.preventDefault(); area.setRangeText("\t", area.selectionStart, area.selectionEnd, "end"); }
  };
  filesHead.replaceChildren(h("b.path", {}, `编辑 ${file.path}`), h("span.spacer"), button("取消", cancel), button("保存", save, { className: "primary", title: "Ctrl+S" }));
  filesBody.replaceChildren(area);
  unsaved = () => area.value !== file.text;
  area.focus();
  area.setSelectionRange(0, 0);
}

async function upload(list) {
  const folder = files.path;
  for (const file of list) {
    const send = (overwrite) => fetch(`/api/upload?${new URLSearchParams({ session: state.meta.id, path: folder, name: file.name, overwrite })}`, { method: "POST", body: file });
    try {
      let response = await send("");
      if (response.status === 409) {
        if (!await confirmBox(`${join(folder, file.name)} 已存在，要覆盖吗？`, "覆盖")) continue;
        response = await send("1");
      }
      if (!response.ok) throw new Error((await response.json()).error);
      toast(`已上传 ${file.name}`);
    } catch (error) {
      toast(`上传 ${file.name} 失败：${error.message}`, "error");
    }
  }
  openFolder(folder);
}
filesPanel.addEventListener("dragover", (event) => { if (event.dataTransfer.types.includes("Files")) event.preventDefault(); });
filesPanel.addEventListener("drop", (event) => {
  if (!event.dataTransfer.files.length) return;
  event.preventDefault();
  if (state.meta.remote) toast("远程工作区暂不支持上传，请用 scp", "warning");
  else upload([...event.dataTransfer.files]);
});

// ---- Git ------------------------------------------------------------------------

const GIT_SCOPES = [
  ["clean", "业务分支"],
  ["head", "当前分支"],
  ["all", "全部（含快照）"],
];
const GIT_SVG_NS = "http://www.w3.org/2000/svg";
const GIT_ROW_H = 44;
const GIT_LANE_W = 14;
const GIT_PAD_X = 10;

const git = {
  tab: "changes",
  scope: GIT_SCOPES.some(([id]) => id === store("git-history-scope")) ? store("git-history-scope") : "clean",
  limit: 100,
  preview: false,
  activeDiff: null,
  liveTimer: null,
  liveSeq: 0,
  viewMode: store("git-view-mode") === "flat" ? "flat" : "tree",
  collapsedDirs: new Set(),
  lastChanges: null,
};

/** 把 git 改动路径列表构建成紧凑目录树（单子目录自动折叠成 a/b/c，类似 VS Code）。 */
function buildGitTree(changes) {
  const root = { name: "", path: "", dirs: new Map(), files: [], count: 0 };
  for (const item of changes) {
    const rawPath = String(item.path || "");
    const parts = rawPath.split("/").filter(Boolean);
    if (!parts.length) continue;
    const fileName = parts.pop();
    let node = root;
    let prefix = "";
    for (const seg of parts) {
      prefix = prefix ? `${prefix}/${seg}` : seg;
      let child = node.dirs.get(seg);
      if (!child) {
        child = { name: seg, path: prefix, dirs: new Map(), files: [], count: 0 };
        node.dirs.set(seg, child);
      }
      node = child;
    }
    node.files.push({ name: fileName, path: rawPath, status: item.status });
  }
  const compact = (node, isRoot = false) => {
    const compactedDirs = new Map();
    let total = node.files.length;
    for (const child of node.dirs.values()) {
      let cur = compact(child, false);
      if (!isRoot && node.files.length === 0 && node.dirs.size === 1) {
        node.name = node.name ? `${node.name}/${cur.name}` : cur.name;
        node.path = cur.path;
        node.dirs = cur.dirs;
        node.files = cur.files;
        node.count = cur.count;
        return node;
      }
      compactedDirs.set(cur.path, cur);
      total += cur.count;
    }
    node.dirs = compactedDirs;
    node.files.sort((a, b) => a.name.localeCompare(b.name));
    node.count = total;
    return node;
  };
  compact(root, true);
  return root;
}

function renderGitTree(node, { tab, staged, depth = 0, rerender }) {
  const out = [];
  const sortedDirs = [...node.dirs.values()].sort((a, b) => a.name.localeCompare(b.name));
  for (const dir of sortedDirs) {
    const key = `${tab}:${dir.path}`;
    const closed = git.collapsedDirs.has(key);
    const dirRow = h("button.row.git-tree-dir" + (closed ? ".is-collapsed" : ""), {
      type: "button",
      title: dir.path,
      style: `--depth:${depth}`,
      ariaExpanded: String(!closed),
      onclick: () => {
        if (git.collapsedDirs.has(key)) git.collapsedDirs.delete(key);
        else git.collapsedDirs.add(key);
        rerender();
      },
    },
    h("span.git-tree-chevron", { ariaHidden: "true" }, "▸"),
    icon("folder"),
    h("span.git-tree-name", {}, dir.name),
    h("span.git-tree-count", {}, String(dir.count)));
    out.push(dirRow);
    if (!closed) {
      out.push(...renderGitTree(dir, { tab, staged, depth: depth + 1, rerender }));
    }
  }
  for (const file of node.files) {
    out.push(h("button.row.git-tree-file", {
      type: "button",
      title: file.path,
      style: `--depth:${depth}`,
      onclick: () => (file.status === "?" ? previewUntracked(file.path) : showDiff({ path: file.path, staged }, file.path)),
    },
    icon("file"),
    h("span.git-tree-name", {}, file.name),
    h("span.git-status", { "data-status": file.status }, file.status)));
  }
  return out;
}
const gitHead = h("header.git-head");
const gitFilter = h("div.git-filter", { hidden: true });
const gitBody = h("div.list.git-list");
gitPanel.append(gitHead, gitFilter, gitBody);
gitPanel.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
  if (!git.preview || document.querySelector("dialog[open]")) return;
  event.preventDefault();
  event.stopPropagation();
  refreshGit({ keepScroll: true });
});

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS(GIT_SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null) node.setAttribute(key, String(value));
  }
  return node;
}

function laneColor(index) {
  const safe = Number.isFinite(index) ? Math.abs(index) % 8 : 0;
  return `var(--git-lane-${safe})`;
}

/** 根据后端提供的泳道几何信息绘制单行 SVG DAG 节点与贝塞尔连线（无过渡空行）。 */
function commitGraphSvg(row, maxWidth) {
  const lanes = Math.max(1, maxWidth || 1, row.width || 1);
  const width = lanes * GIT_LANE_W + GIT_PAD_X;
  const cx = GIT_PAD_X + row.col * GIT_LANE_W;
  const cy = GIT_ROW_H / 2;
  const svg = svgEl("svg", {
    class: "git-graph-svg",
    width,
    height: GIT_ROW_H,
    viewBox: `0 0 ${width} ${GIT_ROW_H}`,
    "aria-hidden": "true",
  });
  // 1) 贯穿本行的垂直泳道
  for (const [lane, colorIdx] of row.rails ?? []) {
    const x = GIT_PAD_X + lane * GIT_LANE_W;
    svg.append(svgEl("line", {
      x1: x, y1: 0, x2: x, y2: GIT_ROW_H,
      stroke: laneColor(colorIdx), "stroke-width": 1.8,
    }));
  }
  // 2) 入边：从上边界连向当前节点
  for (const [fromLane, colorIdx] of row.incoming ?? []) {
    const fx = GIT_PAD_X + fromLane * GIT_LANE_W;
    const stroke = laneColor(colorIdx);
    if (fromLane === row.col) {
      svg.append(svgEl("line", { x1: fx, y1: 0, x2: fx, y2: cy, stroke, "stroke-width": 1.8 }));
    } else {
      svg.append(svgEl("path", {
        d: `M ${fx} 0 C ${fx} ${cy * 0.6}, ${cx} ${cy * 0.4}, ${cx} ${cy}`,
        fill: "none", stroke, "stroke-width": 1.8, "stroke-linecap": "round",
      }));
    }
  }
  // 3) 出边：从当前节点连向下边界
  for (const [toLane, colorIdx] of row.outgoing ?? []) {
    const tx = GIT_PAD_X + toLane * GIT_LANE_W;
    const stroke = laneColor(colorIdx);
    if (toLane === row.col) {
      svg.append(svgEl("line", { x1: cx, y1: cy, x2: cx, y2: GIT_ROW_H, stroke, "stroke-width": 1.8 }));
    } else {
      svg.append(svgEl("path", {
        d: `M ${cx} ${cy} C ${cx} ${cy + (GIT_ROW_H - cy) * 0.6}, ${tx} ${cy + (GIT_ROW_H - cy) * 0.4}, ${tx} ${GIT_ROW_H}`,
        fill: "none", stroke, "stroke-width": 1.8, "stroke-linecap": "round",
      }));
    }
  }
  // 4) 节点圆点：HEAD 带外环，merge 空心环，普通实心圆
  const nodeColor = laneColor(row.color);
  const isHead = (row.refs ?? []).some((ref) => ref.kind === "head");
  if (isHead) {
    svg.append(svgEl("circle", {
      cx, cy, r: 6.2, fill: "none", stroke: nodeColor, "stroke-width": 1.4, opacity: 0.45,
    }));
    svg.append(svgEl("circle", {
      cx, cy, r: 3.6, fill: nodeColor, stroke: "var(--sidebar)", "stroke-width": 1.2,
    }));
  } else if (row.isMerge) {
    svg.append(svgEl("circle", {
      cx, cy, r: 4, fill: "var(--sidebar)", stroke: nodeColor, "stroke-width": 2,
    }));
  } else {
    svg.append(svgEl("circle", {
      cx, cy, r: 3.4, fill: nodeColor, stroke: "var(--sidebar)", "stroke-width": 1.4,
    }));
  }
  return svg;
}

function refBadge(ref) {
  const text = ref.kind === "head" && ref.name !== "HEAD" ? `HEAD→${ref.name}` : ref.name;
  return h(`span.git-ref.${ref.kind}`, { title: text }, text);
}

function commitRow(row, maxWidth) {
  const refs = row.refs ?? [];
  const timeText = row.timestamp ? relativeTime(row.timestamp) : "";
  const refSummary = refs.map((ref) => (ref.kind === "head" && ref.name !== "HEAD" ? `HEAD→${ref.name}` : ref.name)).join(", ");
  const tip = [
    `${row.sha}${refSummary ? ` (${refSummary})` : ""}`,
    row.subject,
    [row.author, timeText].filter(Boolean).join(" · "),
  ].filter(Boolean).join("\n");
  return h("button.row.commit-row", {
    type: "button",
    title: tip,
    onclick: () => showDiff({ commit: row.sha }, `${row.sha} · ${row.subject}`),
  },
  commitGraphSvg(row, maxWidth),
  h("span.commit-body", {},
    h("span.commit-subject", {}, row.subject || "(无提交说明)"),
    h("span.commit-meta", {},
      h("span.sha", {}, row.sha),
      refs.length ? h("span.commit-refs", {}, ...refs.map(refBadge)) : null,
      h("span.spacer"),
      row.author ? h("span.commit-author", {}, row.author) : null,
      timeText ? h("span.commit-time", {}, timeText) : null)));
}

export function scheduleLiveGitRefresh() {
  if (!gitPanel.offsetParent || !state.meta) return;
  if (git.liveTimer) clearTimeout(git.liveTimer);
  git.liveTimer = setTimeout(async () => {
    git.liveTimer = null;
    if (!gitPanel.offsetParent || !state.meta) return;
    const seq = ++git.liveSeq;
    if (git.preview && git.activeDiff) {
      const { args, title } = git.activeDiff;
      const savedScroll = gitBody.scrollTop;
      const diff = await attempt(callHere("git.diff", args));
      if (seq !== git.liveSeq || !git.preview || git.activeDiff?.title !== title || !diff) return;
      gitPreview(title, diffView(diff.text), diff.truncated ? "内容较长，已截断" : "", { keepScroll: true, savedScroll });
      return;
    }
    if (!git.preview && (git.tab === "changes" || git.tab === "staged")) {
      await refreshGit({ keepScroll: true });
    }
  }, 400);
}

export async function refreshGit({ keepScroll = false } = {}) {
  if (!gitPanel.offsetParent || !state.meta) return;
  git.activeDiff = null;
  const tab = git.tab;
  const scope = git.scope;
  const session = state.meta.id;
  const prevScroll = keepScroll ? gitBody.scrollTop : 0;
  const tabs = [["changes", "未暂存"], ["staged", "已暂存"], ["history", "历史"]].map(([id, label]) =>
    button(label, () => { git.tab = id; git.limit = 100; refreshGit(); }, { className: id === tab ? "active" : "" }));
  const draw = (branch, ...rows) => {
    const hadFocus = gitPanel.contains(document.activeElement);
    git.preview = false;
    const isChangesTab = tab === "changes" || tab === "staged";
    const modeToggle = isChangesTab
      ? iconButton(
        git.viewMode === "tree" ? "sessions" : "folder",
        git.viewMode === "tree" ? "切换到平铺路径显示" : "切换到目录树显示",
        () => {
          git.viewMode = store("git-view-mode", git.viewMode === "tree" ? "flat" : "tree");
          if (git.lastChanges && git.lastChanges.tab === git.tab) {
            renderChanges(git.lastChanges.branch, git.lastChanges.changes, { keepScroll: true });
          } else {
            refreshGit({ keepScroll: true });
          }
        },
      )
      : null;
    gitHead.replaceChildren(
      ...[
        h("span.segments", {}, ...tabs),
        branch ? h("span.dim.git-branch", { title: branch }, branch) : null,
        h("span.spacer"),
        modeToggle,
        iconButton("refresh", "刷新", () => refreshGit({ keepScroll: true })),
      ].filter(Boolean),
    );
    gitBody.replaceChildren(...rows);
    if (keepScroll) gitBody.scrollTop = prevScroll;
    if (hadFocus && !gitPanel.contains(document.activeElement)) {
      gitPanel.focus({ preventScroll: true });
    }
  };
  const renderChanges = (branch, changes, { keepScroll: keep = false } = {}) => {
    const staged = tab === "staged";
    const savedScroll = keep ? gitBody.scrollTop : 0;
    let nodes;
    if (!changes.length) {
      nodes = [h("p.dim.empty", {}, staged ? "没有已暂存的改动" : "工作区是干净的")];
    } else if (git.viewMode === "tree") {
      const tree = buildGitTree(changes);
      nodes = renderGitTree(tree, {
        tab,
        staged,
        depth: 0,
        rerender: () => renderChanges(branch, changes, { keepScroll: true }),
      });
    } else {
      nodes = changes.map(({ path, status }) =>
        h("button.row.file", { type: "button", onclick: () => (status === "?" ? previewUntracked(path) : showDiff({ path, staged }, path)) },
          h("span.git-status", { "data-status": status }, status), h("span", {}, path)));
    }
    draw(branch, ...nodes);
    if (keep) gitBody.scrollTop = savedScroll;
  };
  if (tab === "history") {
    gitFilter.hidden = false;
    gitFilter.replaceChildren(
      h("span.git-scopes", {}, ...GIT_SCOPES.map(([id, label]) =>
        button(label, () => {
          git.scope = store("git-history-scope", id);
          git.limit = 100;
          refreshGit();
        }, { className: id === scope ? "active" : "" }))),
      h("span.spacer"),
      h("span.dim.git-count", {}, ""));
  } else {
    gitFilter.hidden = true;
  }
  try {
    if (tab === "history") {
      const page = await callHere("git.log", { scope, limit: git.limit });
      if (git.tab !== tab || git.scope !== scope || session !== state.meta.id) return;
      const rows = page?.rows ?? [];
      const countEl = gitFilter.querySelector(".git-count");
      if (countEl) countEl.textContent = page?.hasMore ? `${rows.length}+ 条` : `${rows.length} 条`;
      const nodes = rows.length
        ? rows.map((row) => commitRow(row, page.maxWidth))
        : [h("p.dim.empty", {}, scope === "clean" ? "没有业务分支提交，可切换「全部（含快照）」查看" : "暂无提交记录")];
      if (page?.hasMore && git.limit < 500) {
        nodes.push(h("button.git-load-more", {
          type: "button",
          onclick: () => { git.limit = Math.min(git.limit + 100, 500); refreshGit({ keepScroll: true }); },
        }, "加载更多提交"));
      }
      draw(page?.branch ?? "", ...nodes);
    } else {
      const staged = tab === "staged";
      const { branch, changes } = await callHere("git.status", { staged });
      if (git.tab !== tab || session !== state.meta.id) return;
      git.lastChanges = { tab, branch, changes };
      renderChanges(branch, changes, { keepScroll });
    }
  } catch (error) {
    if (session === state.meta.id) draw("", h("p.dim.empty", {}, error.message));
  }
}

function gitPreview(title, node, note, { keepScroll = false, savedScroll = 0 } = {}) {
  const hadFocus = gitPanel.contains(document.activeElement);
  const prevTop = keepScroll ? (savedScroll || gitBody.scrollTop) : 0;
  git.preview = true;
  gitFilter.hidden = true;
  gitHead.replaceChildren(
    iconButton("back", "返回（Esc）", () => refreshGit({ keepScroll: true })),
    h("b.path", { title }, title),
    git.activeDiff
      ? iconButton("refresh", "刷新当前 Diff", () => showDiff(git.activeDiff.args, git.activeDiff.title, { keepScroll: true }))
      : "",
  );
  gitBody.replaceChildren(note ? h("p.warning", {}, note) : "", node);
  if (keepScroll) gitBody.scrollTop = prevTop;
  if (hadFocus && !gitPanel.contains(document.activeElement)) {
    gitPanel.focus({ preventScroll: true });
  }
}

async function showDiff(args, title, { keepScroll = false } = {}) {
  const savedScroll = keepScroll ? gitBody.scrollTop : 0;
  const diff = await attempt(callHere("git.diff", args));
  if (diff) {
    git.activeDiff = { args, title };
    gitPreview(title, diffView(diff.text), diff.truncated ? "内容较长，已截断" : "", { keepScroll, savedScroll });
  }
}

async function previewUntracked(path) {
  const file = await attempt(callHere("files.read", { path }));
  if (file) gitPreview(`${path}（未跟踪）`, file.kind === "message" ? h("p.dim", {}, file.text) : codeView(file.text, path));
}

// ---- 子代理 ---------------------------------------------------------------------

export function disposeSubagents() {
  disposeSubagentsInPanel(agentsPanel);
}

export function showSubagents(rows, session = "") {
  renderSubagents(rows, agentsPanel, session);
}

export function focusSubagent(target) {
  return focusSubagentInPanel(target, agentsPanel);
}

export function refreshSubagentTree(container = agentsPanel) {
  return refreshSubagentTreeInPanel(container, { force: true });
}

