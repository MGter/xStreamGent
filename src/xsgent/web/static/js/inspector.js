// 右侧检查器：极简顶栏（+ 新建面板 / 展开 / 收起），不再堆一排标签按钮。
// 点「+」默认合并进当前标签组并打开选择界面（launcher），选定后原地变成对应面板；
// 右侧内置独立 Layout（defaultAsTab=true, mergeOnCenter=true, folderTabs=true）：
// 拖到上下左右可拆分，拖到中间可合并为标签页，全程完全不影响中间对话窗口，
// 并按会话独立记忆打开/收起状态与面板布局（本地 localStorage + 服务端同步）。
import { api, callHere, state } from "./api.js";
import { hintsOpen, isEditable } from "./hints.js";
import { Layout } from "./layout.js";
import { buildMetricsKpiGrid, fmtRate, getMetricsState } from "./metrics.js";
import { attempt, formatElapsed, h, icon, iconButton, pathBaseName, relativeTime, store } from "./util.js";

const RIGHT_PANELS_KEY = "right-panels-v1";
const RECENT_TASKS_COLLAPSED_KEY = "recent-tasks-collapsed";
const RECENT_TASKS_EXPANDED_KEY = "recent-tasks-expanded";
const MAX_SAVED_SESSIONS = 200;
const SAVE_DEBOUNCE_MS = 300;

export const RECENT_TASKS_DEFAULT_LIMIT = 3;
export const RECENT_TASKS_EXPANDED_LIMIT = 20;

const IDLE_LIVE = Object.freeze({
  state: "idle",
  unread: false,
  phaseKind: "idle",
  label: "空闲",
  detail: "",
  elapsed: null,
  staged: 0,
  queued: 0,
  runningSubagents: 0,
  subagents: [],
});

/** 提取会话用于「最近任务」排序的最近运行时间戳：优先服务端 lastRun，缺失时退回 updated。 */
export function recentRunTimestamp(row) {
  if (!row || typeof row !== "object") return 0;
  if (typeof row.lastRun === "number" && Number.isFinite(row.lastRun)) {
    return row.lastRun > 0 ? row.lastRun : 0;
  }
  if (row.lastRun === null) return 0;
  return typeof row.updated === "number" && Number.isFinite(row.updated) && row.updated > 0 ? row.updated : 0;
}

/**
 * 维护「运行中 / 刚跑完待查看 / 正在当前查看尚未离开」的会话集合：
 * - 正在运行或刚跑完未查看的会话（activeIds）一律登记进集合；
 * - 正在打开中的目标会话（pendingOpenIds）与仍停留在当前/分屏会话（currentId / openIds）也保持在集合内；
 * - 仅当会话不再活跃、且所有对话面板均已切离该会话时移出集合，之后才进入「最近任务」。
 */
export function reconcileAwaitingLeave(
  prevSet,
  { activeIds = null, currentId = "", openIds = null, pendingOpenIds = null, knownIds = null } = {},
) {
  const next = new Set();
  if (activeIds) {
    for (const id of activeIds) {
      if (id) next.add(id);
    }
  }
  const hasFocusContext = Boolean(currentId) || Boolean(openIds?.size) || Boolean(pendingOpenIds?.size);
  if (prevSet) {
    for (const id of prevSet) {
      if (!id) continue;
      const protectedByView = Boolean(
        (currentId && id === currentId)
        || openIds?.has(id)
        || pendingOpenIds?.has(id)
      );
      if (knownIds && !knownIds.has(id) && !protectedByView) continue;
      if (!hasFocusContext || activeIds?.has(id) || protectedByView) {
        next.add(id);
      }
    }
  }
  return next;
}

function isLiveEntryActive(live, { isCurrent = false } = {}) {
  if (!live || typeof live !== "object") return false;
  if (live.state === "running" || live.state === "approval" || live.state === "question") return true;
  if (Boolean(live.unread) && !isCurrent) return true;
  if ((live.runningSubagents ?? 0) > 0) return true;
  if (Array.isArray(live.subagents) && live.subagents.some((sa) => !sa?.status || sa.status === "running")) {
    return true;
  }
  return false;
}

/**
 * 纯粹按最近运行顺序排列未归档的已运行会话：
 * - 排除仍在运行、刚跑完未查看、或看过但尚未切离的会话（excludeIds），避免双框重复闪烁；
 * - 已在「最近任务」里的会话不因再次点击高亮而被剔除或重排；
 * - 仅纳入实际运行过（recentRunTimestamp > 0）的会话，避免新建空白或异常零时间戳会话挤占；
 * - 严格按 lastRun 倒序排列，同时间戳时按 updated 倒序、id 字典序稳定兜底。
 */
export function sortRecentTasks(rows, { excludeIds = null } = {}) {
  return [...(rows ?? [])]
    .filter((row) => {
      if (!row || row.archived) return false;
      if (excludeIds?.has(row.id)) return false;
      if (!(recentRunTimestamp(row) > 0)) return false;
      return true;
    })
    .sort((a, b) => {
      const ra = recentRunTimestamp(a);
      const rb = recentRunTimestamp(b);
      if (rb !== ra) return rb - ra;
      const ua = typeof a.updated === "number" && Number.isFinite(a.updated) ? a.updated : 0;
      const ub = typeof b.updated === "number" && Number.isFinite(b.updated) ? b.updated : 0;
      if (ub !== ua) return ub - ua;
      return String(a.id ?? "").localeCompare(String(b.id ?? ""));
    });
}

/** 计算「最近任务」的折叠/展开切片与展示元信息（默认 3 条、展开最多 20 条、可折叠）。 */
export function selectRecentTasksView(candidates, { collapsed = false, expanded = false, searching = false } = {}) {
  const pool = (candidates ?? []).slice(0, RECENT_TASKS_EXPANDED_LIMIT);
  const canExpandMore = pool.length > RECENT_TASKS_DEFAULT_LIMIT;
  const isCollapsed = !searching && Boolean(collapsed);
  const isExpanded = Boolean(searching) || (Boolean(expanded) && canExpandMore);
  const limit = isExpanded ? RECENT_TASKS_EXPANDED_LIMIT : RECENT_TASKS_DEFAULT_LIMIT;
  const visible = isCollapsed ? [] : pool.slice(0, limit);
  const countText = isCollapsed
    ? String(pool.length)
    : searching
      ? String(visible.length)
      : canExpandMore
        ? `${visible.length}/${pool.length}`
        : `${visible.length}/${RECENT_TASKS_DEFAULT_LIMIT}`;
  return { pool, visible, canExpandMore, isCollapsed, isExpanded, countText };
}

function defaultRightLayout() {
  return {
    root: { pane: "home" },
    panes: [{ id: "home", type: "launcher", opts: {} }],
    active: "home",
  };
}

function toMs(ts) {
  if (typeof ts !== "number" || !Number.isFinite(ts)) return 0;
  return ts < 1e12 ? ts * 1000 : ts;
}

function sanitizeEntry(raw) {
  if (!raw || typeof raw !== "object") return null;
  const layout = raw.layout && typeof raw.layout === "object" && raw.layout.root && Array.isArray(raw.layout.panes)
    ? raw.layout
    : defaultRightLayout();
  return {
    open: Boolean(raw.open),
    layout,
    updatedAt: toMs(raw.updatedAt),
  };
}

const PICKER_ITEMS = [
  { group: "工作区", id: "files", label: "目录", glyph: "folder", desc: "浏览、搜索、编辑与预览文件" },
  { group: "工作区", id: "git", label: "Git", glyph: "git", desc: "审查未暂存、已暂存改动与提交历史" },
  { group: "工作区", id: "terminal", label: "终端", glyph: "terminal", desc: "本机或 SSH 终端（可开多个）" },
  { group: "运行", id: "agents", label: "子代理", glyph: "agents", desc: "查看子代理状态与内部调用" },
  { group: "会话统计", id: "metrics", label: "统计", glyph: "metrics", desc: "用量、tok/s 走势与缓存命中" },
  { group: "会话统计", id: "privacy", label: "脱敏统计", glyph: "shield", desc: "本会话实时隐私代理计数" },
  { group: "报告", id: "audit", label: "审计", glyph: "chart", desc: "会话行为审计与导出" },
];

const TASK_PHASE_LABELS = {
  thinking: "思考中",
  responding: "输出中",
  reading: "读取中",
  searching: "检索中",
  editing: "编辑中",
  executing: "执行中",
  verifying: "校验中",
  delegating: "委派中",
  compacting: "压缩中",
  waiting: "等待中",
  awaiting_approval: "待审批",
  awaiting_user: "待回答",
  done: "已完成",
  error: "出错",
  idle: "空闲",
};

/** 为任务卡顶部状态胶囊提取纯状态文案，避免把 detail 内容重复放进状态栏。 */
export function resolveTaskPhaseLabel(live, { hasChildren = false, isRunning = false, isUnread = false } = {}) {
  if (!isRunning && !isUnread && hasChildren) return "子代理运行中";
  if (!live || typeof live !== "object") return isRunning ? "运行中" : "空闲";
  if (live.state === "staged" || live.state === "cancelled" || live.fromBadge) {
    return live.label || TASK_PHASE_LABELS[live.phaseKind] || (isRunning ? "运行中" : "空闲");
  }
  if (live.label === "评估目标") return "评估目标";
  return TASK_PHASE_LABELS[live.phaseKind] || live.label || (isRunning ? "运行中" : isUnread ? "已完成" : "空闲");
}

/** 为子代理任务行顶部胶囊提取纯状态文案，与下方 detail 展示分离。 */
export function resolveChildPhaseLabel(node) {
  if (!node || typeof node !== "object") return "运行中";
  return TASK_PHASE_LABELS[node.phaseKind] || node.state || "运行中";
}

function taskStatusGlyph(stateKind) {
  if (stateKind === "running") return h("span.sa-pulse.running", { ariaHidden: "true" });
  if (stateKind === "approval") return h("span.ov-task-mark.approval", { ariaHidden: "true" }, "⏸");
  if (stateKind === "question") return h("span.ov-task-mark.question", { ariaHidden: "true" }, "❓");
  if (stateKind === "done" || stateKind === "completed") return h("span.sa-status-mark.completed", { ariaHidden: "true" }, "✓");
  if (stateKind === "failed" || stateKind === "timeout") return h("span.sa-status-mark.error", { ariaHidden: "true" }, "✕");
  if (stateKind === "cancelled") return h("span.sa-status-mark.cancelled", { ariaHidden: "true" }, "–");
  return h("span.sa-status-mark.idle", { ariaHidden: "true" }, "·");
}

function taskPhaseGlyph(phaseKind) {
  switch (phaseKind) {
    case "thinking":
    case "compacting":
      return h("span.sa-think-dots", { ariaHidden: "true" }, h("span"), h("span"), h("span"));
    case "responding":
      return h("span.sa-cursor", { ariaHidden: "true" });
    case "reading":
      return h("span.sa-mini-scan", { ariaHidden: "true" }, h("span"));
    case "searching":
      return h("span.sa-search-glyph", { ariaHidden: "true" }, icon("search"));
    case "editing":
      return h("span.sa-edit-glyph", { ariaHidden: "true" }, "✎");
    case "executing":
    case "verifying":
      return h("span.sa-spin", { ariaHidden: "true" });
    case "delegating":
      return h("span.sa-delegate-glyph", { ariaHidden: "true" }, "⇢");
    case "waiting":
      return h("span.sa-wait-glyph", { ariaHidden: "true" }, "◷");
    case "awaiting_approval":
      return h("span.sa-wait-glyph", { ariaHidden: "true" }, "⏸");
    case "awaiting_user":
      return h("span.sa-wait-glyph", { ariaHidden: "true" }, "❓");
    case "done":
      return h("span.sa-done-glyph", { ariaHidden: "true" }, "✓");
    case "error":
      return h("span.sa-err-glyph", { ariaHidden: "true" }, "✕");
    default:
      return null;
  }
}

function projectTail(row) {
  const place = String(row.place || row.workspace || "");
  const name = pathBaseName(place) || place;
  return row.remote ? `${row.remote}:${name}` : name;
}

function normalizeSubagentNode(raw, fallbackParentId) {
  const id = String(raw?.id ?? "");
  if (!id) return null;
  const parentId = String(raw?.parentId ?? "") || fallbackParentId;
  const rawDepth = Number(raw?.depth);
  const depth = Number.isFinite(rawDepth) && rawDepth >= 1 ? Math.floor(rawDepth) : 1;
  return {
    id,
    parentId,
    depth,
    label: String(raw?.displayName || raw?.label || "").trim() || id.slice(-8),
    description: String(raw?.description ?? ""),
    model: String(raw?.model ?? ""),
    role: String(raw?.role ?? ""),
    status: "running",
    state: String(raw?.state ?? "") || "运行中",
    phaseKind: String(raw?.phaseKind ?? "") || "executing",
    detail: String(raw?.detail ?? ""),
    elapsed: typeof raw?.elapsed === "number" && Number.isFinite(raw.elapsed) ? raw.elapsed : null,
    syncedAt: typeof raw?.syncedAt === "number" ? raw.syncedAt : performance.now(),
  };
}

/** 将同一主会话下的子代理列表按 parentId 做先序树遍历，附带嵌套深度与末项标记。 */
function flattenSubagentTree(sessionId, items) {
  const byId = new Map(items.map((item) => [item.id, item]));
  const childrenOf = new Map();
  const roots = [];
  for (const item of items) {
    const pid = item.parentId;
    if (!pid || pid === sessionId || pid === item.id || !byId.has(pid)) {
      roots.push(item);
    } else {
      if (!childrenOf.has(pid)) childrenOf.set(pid, []);
      childrenOf.get(pid).push(item);
    }
  }
  const result = [];
  const visited = new Set();
  const walk = (list, treeDepth, ancestorHasMore) => {
    list.forEach((node, idx) => {
      if (visited.has(node.id)) return;
      visited.add(node.id);
      const isLast = idx === list.length - 1;
      result.push({ node, treeDepth, isLast, ancestorHasMore });
      const kids = childrenOf.get(node.id);
      if (kids?.length) walk(kids, treeDepth + 1, [...ancestorHasMore, !isLast]);
    });
  };
  walk(roots, 1, []);
  for (const item of items) {
    if (!visited.has(item.id)) {
      result.push({ node: item, treeDepth: 1, isLast: true, ancestorHasMore: [] });
    }
  }
  return result;
}

export class Inspector {
  constructor(host, {
    types,
    onPanelChange,
    onOpenFile,
    onOpenSession,
    onOpenSubagent,
    onNewSession,
    onPrefetchSession,
    onCollapse,
    onToggleMaximize,
    getSessions,
    getOpenSessions,
    getSubagents,
  }) {
    this.host = host;
    this.baseTypes = types;
    this.onPanelChange = onPanelChange;
    this.onOpenFile = onOpenFile;
    this.onOpenSession = onOpenSession;
    this.onOpenSubagent = onOpenSubagent;
    this.onNewSession = onNewSession;
    this.onPrefetchSession = onPrefetchSession;
    this.onCollapse = onCollapse;
    this.onToggleMaximize = onToggleMaximize;
    this.getSessions = getSessions;
    this.getOpenSessions = getOpenSessions;
    this.getSubagents = getSubagents;
    this.maximized = false;
    this.isOpen = true;
    this.sessionId = "";
    this.sessionStates = new Map();
    this.#saveTimers = new Map();
    this.#loadLocalStates();
    this.launchers = new Set(); // 当前打开的 launcher 实例
    this.collapsedTaskGroups = new Set(); // 启动器里手动折叠了子代理子树的主会话 id
    this.recentTasksCollapsed = Boolean(store(RECENT_TASKS_COLLAPSED_KEY) ?? false);
    this.recentTasksExpanded = Boolean(store(RECENT_TASKS_EXPANDED_KEY) ?? false);
    this.recentScrollTop = 0;
    this.awaitingLeaveIds = new Set(); // 运行过或待查看、尚未切离的会话（切离后才进入「最近任务」）
    this.pendingOpenIds = new Set(); // 正在打开中的目标会话 id（防止切会话 RPC 飞行期间提前释放）
    this.knownLastRun = new Map(); // sessionId -> 上次同步到的 lastRun（捕获极短回合）
    this.taskLive = new Map(); // sessionId -> { live, syncedAt }
    this.taskTick = 0;
    this.gitChanges = [];
    this.gitBranch = "";
    this.gitCache = new Map(); // rootKey -> { branch, changes, at }
    this.gitTimer = 0;
    this.build();
  }

  #saveTimers;

  #loadLocalStates() {
    const saved = store(RIGHT_PANELS_KEY);
    if (!saved || typeof saved !== "object") return;
    for (const [sid, raw] of Object.entries(saved)) {
      if (!sid) continue;
      const entry = sanitizeEntry(raw);
      if (entry) this.sessionStates.set(sid, entry);
    }
  }

  #pruneStates() {
    if (this.sessionStates.size <= MAX_SAVED_SESSIONS) return;
    const sorted = [...this.sessionStates.entries()].sort((a, b) => (a[1].updatedAt ?? 0) - (b[1].updatedAt ?? 0));
    const drop = sorted.length - MAX_SAVED_SESSIONS;
    for (let i = 0; i < drop; i++) this.sessionStates.delete(sorted[i][0]);
  }

  #writeLocalStates() {
    this.#pruneStates();
    const out = {};
    for (const [sid, entry] of this.sessionStates) out[sid] = entry;
    store(RIGHT_PANELS_KEY, out);
  }

  #scheduleRemoteSave(sid, open, layout) {
    if (!sid) return;
    const prev = this.#saveTimers.get(sid);
    if (prev) clearTimeout(prev);
    const timer = setTimeout(() => {
      this.#saveTimers.delete(sid);
      api.call("panels.save", { session: sid, open, layout }).catch(() => {});
    }, SAVE_DEBOUNCE_MS);
    this.#saveTimers.set(sid, timer);
  }

  #persistCurrent() {
    if (!this.sessionId) return;
    const layout = this.layout.exportState();
    const entry = {
      open: Boolean(this.isOpen),
      layout,
      updatedAt: Date.now(),
    };
    this.sessionStates.set(this.sessionId, entry);
    this.#writeLocalStates();
    this.#scheduleRemoteSave(this.sessionId, entry.open, entry.layout);
  }

  /** 合并服务端 hello.sessionPanels 与本地 localStorage，保留 updatedAt 较新的记录。 */
  hydrateSessionPanels(serverMap) {
    if (!this.sessionStates.size) this.#loadLocalStates();
    if (!serverMap || typeof serverMap !== "object") return;
    let changed = false;
    for (const [sid, raw] of Object.entries(serverMap)) {
      if (!sid) continue;
      const incoming = sanitizeEntry(raw);
      if (!incoming) continue;
      const existing = this.sessionStates.get(sid);
      if (!existing || incoming.updatedAt > existing.updatedAt) {
        this.sessionStates.set(sid, incoming);
        changed = true;
      }
    }
    if (changed) this.#writeLocalStates();
  }

  setOpenState(open) {
    this.isOpen = Boolean(open);
  }

  recordOpenState(open) {
    this.isOpen = Boolean(open);
    if (!this.sessionId) return;
    this.#persistCurrent();
  }

  /** 切换到指定会话的右侧面板状态与布局；布局相同时复用现有面板 DOM，避免无谓销毁重建。 */
  switchSession(sessionId, { defaultOpen = true } = {}) {
    if (this.sessionId && this.sessionId !== sessionId && this.sessionStates.has(this.sessionId)) {
      // 保留离开前会话的最新布局快照（若已建档）
      const prevEntry = this.sessionStates.get(this.sessionId);
      const nextLayout = this.layout.exportState();
      this.sessionStates.set(this.sessionId, {
        open: prevEntry.open,
        layout: nextLayout,
        updatedAt: Date.now(),
      });
      this.#writeLocalStates();
    }
    this.sessionId = sessionId || "";
    this.#syncAwaitingLeave(this.sessionId);
    const saved = this.sessionId ? this.sessionStates.get(this.sessionId) : null;
    const entry = saved
      ? { open: Boolean(saved.open), layout: saved.layout }
      : { open: Boolean(defaultOpen), layout: defaultRightLayout() };
    this.isOpen = entry.open;
    const currentSig = JSON.stringify(this.layout.exportState());
    const targetSig = JSON.stringify(entry.layout);
    if (currentSig !== targetSig) {
      this.layout.loadState(entry.layout, defaultRightLayout());
    }
    return { open: entry.open, layoutChanged: currentSig !== targetSig };
  }

  #createFullscreenBtn() {
    const label = this.maximized ? "退出全屏（Esc）" : "全屏显示面板";
    const btn = iconButton(this.maximized ? "restore" : "maximize", label, (event) => {
      event.stopPropagation();
      this.onToggleMaximize?.();
    }, "inspector-fullscreen-btn");
    return btn;
  }

  build() {
    this.layoutHost = h("div.inspector-layout");
    this.body = h("div.inspector-body", {}, this.layoutHost);
    this.host.replaceChildren(this.body);

    const allTypes = {
      ...this.baseTypes,
      launcher: {
        label: "总览",
        duplicateHint: "再开一个总览面板",
        create: (pane) => this.#createLauncher(pane),
      },
    };

    // 右侧专属 Layout：默认以标签页合并、Option A 凹角文件夹风格、按会话独立持久化
    let ensuring = false;
    this.layout = new Layout(this.layoutHost, {
      types: allTypes,
      key: "layout-right-v2",
      defaultSide: "bottom",
      mergeOnCenter: true,
      defaultAsTab: true,
      folderTabs: true,
      onAddTab: () => this.addLauncher(),
      renderCornerActions: (_activeId, _groupNode, { isTopRight } = {}) => (isTopRight ? [this.#createFullscreenBtn()] : []),
      persist: false,
      onSave: () => this.#persistCurrent(),
      onChange: () => {
        if (!ensuring && !this.layout.panes.size) {
          ensuring = true;
          try {
            this.layout.add("launcher", {}, { asTab: true, focus: false });
          } finally {
            ensuring = false;
          }
          return;
        }
        this.onPanelChange?.();
      },
    });
    this.layoutHost.addEventListener("drop", (event) => event.stopPropagation());
    this.host.addEventListener("keydown", (event) => this.#onKeydown(event));
  }

  #focusPaneContainer(pane) {
    if (!pane?.instance?.el) return;
    const el = pane.instance.el;
    const target = el.matches(".panel, .launcher-panel")
      ? el
      : el.querySelector(".panel, .launcher-panel") ?? el;
    if (target.tabIndex < 0 && !target.hasAttribute("tabindex")) target.tabIndex = -1;
    target.focus({ preventScroll: true });
  }

  #onKeydown(event) {
    if (event.key !== "Escape" || event.defaultPrevented || event.isComposing || event.repeat) return;
    if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    if (hintsOpen() || document.querySelector("dialog[open]")) return;
    const target = event.target;
    if (!(target instanceof Element)) return;
    if (target.dataset?.recording || target.closest?.(".menu")) return;
    if (this.maximized) {
      event.preventDefault();
      event.stopPropagation();
      this.onToggleMaximize?.();
      return;
    }
    if (target.closest?.(".term .screen")) return;
    if (isEditable(target)) return;
    const paneId = target.closest(".pane")?.dataset.pane || this.layout.active;
    const pane = paneId ? this.layout.panes.get(paneId) : null;
    event.preventDefault();
    event.stopPropagation();
    if (this.layout.panes.size > 1 && pane) {
      this.layout.remove(pane.id, { focusContent: false });
      const next = this.layout.panes.get(this.layout.active);
      if (next) this.#focusPaneContainer(next);
      return;
    }
    if (pane && pane.type !== "launcher") {
      this.returnToLauncher(pane.id, { focusInput: false });
      return;
    }
    this.onCollapse?.({ returnFocus: true });
  }

  #createLauncher(pane) {
    const view = h("div.inspector-overview.launcher-panel", { tabIndex: -1 });
    let query = "";
    let fileHits = [];
    let searchRound = 0;
    let searchTimer = 0;

    const search = h("input.inspector-search", {
      type: "search",
      placeholder: "搜索面板、文件与操作…",
      ariaLabel: "搜索面板、文件与操作",
      oninput: () => {
        query = search.value.trim();
        scheduleSearch();
        render();
      },
      onkeydown: (event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          if (search.value) {
            search.value = "";
            query = "";
            fileHits = [];
            render();
          } else {
            search.blur();
            view.focus({ preventScroll: true });
          }
        } else if (event.key === "Enter") {
          const first = list.querySelector("button.ov-item");
          if (first) {
            event.preventDefault();
            first.click();
          }
        }
      },
    });
    const list = h("div.launcher-list");
    view.append(h("div.inspector-search-wrap.launcher-search", {}, icon("search"), search), list);

    const scheduleSearch = () => {
      clearTimeout(searchTimer);
      if (!query || !state.meta?.id) {
        fileHits = [];
        return;
      }
      searchTimer = setTimeout(async () => {
        const q = query;
        const round = ++searchRound;
        const found = await attempt(callHere("files.search", { query: q, path: "", text: false }));
        if (!found || round !== searchRound) return;
        fileHits = (found.results ?? []).slice(0, 14);
        render();
      }, 180);
    };

    const pick = (type) => {
      this.layout.replace(pane.id, type, {});
    };

    let metricsGroup = null;
    const METRICS_KEYWORDS = "统计 用量 速率 tok 缓存 命中 上下文 窗口 费用 metrics cache speed context";
    const buildMetricsSection = (needle) => {
      const { data, liveRate } = getMetricsState();
      if (!data) return null;
      if (needle && !METRICS_KEYWORDS.includes(needle)) return null;
      return h("div.ov-group.ov-metrics-group", {},
        h("div.ov-heading", {},
          h("span.ov-metrics-title", {},
            h("span.ov-heading-icon", { ariaHidden: "true" }, icon("metrics")),
            h("span", {}, "会话统计"),
            liveRate > 0 ? h("span.live-pill", {}, `⚡ ${fmtRate(liveRate)}`) : null),
          h("button.ov-heading-link", {
            type: "button",
            title: "打开完整统计面板（含走势图与逐次明细）",
            onclick: () => pick("metrics"),
          }, "详情 →")),
        buildMetricsKpiGrid(data, liveRate, { compact: true, onOpen: () => pick("metrics") }));
    };

    const render = () => {
      const prevViewScroll = view.scrollTop;
      const existingRecentList = list.querySelector(".ov-recent-items");
      const prevRecentScroll = existingRecentList ? existingRecentList.scrollTop : this.recentScrollTop;
      this.recentScrollTop = prevRecentScroll;
      const activeEl = document.activeElement;
      const recentFocusControl = activeEl && list.contains(activeEl)
        ? activeEl.dataset?.recentControl || ""
        : "";
      const needle = query.toLowerCase();
      const sections = [];

      const quickItems = PICKER_ITEMS.filter(
        (item) => !needle || `${item.label} ${item.desc} ${item.id}`.toLowerCase().includes(needle)
      );
      for (const group of [...new Set(quickItems.map(item => item.group))]) {
        const groupItems = quickItems.filter(item => item.group === group);
        sections.push(h("div.ov-group.ov-quick-group", {},
          h("div.ov-heading", {}, h("span.ov-heading-title", {}, h("span.ov-heading-icon", { ariaHidden: "true" }, icon("overview")), h("span", {}, group)), h("span.ov-count", {}, String(groupItems.length))),
          h("div.ov-box.ov-quick-grid", {}, ...groupItems.map((item) => {
            let meta = "";
            if (this.hasOpen(item.id)) meta = "已打开";
            else if (item.id === "git" && this.gitChanges.length) meta = `${this.gitChanges.length}`;
            else if (item.id === "agents") {
              const count = (this.getSubagents() ?? []).length;
              if (count) meta = String(count);
            }
            return h("button.ov-quick-tile", { type: "button", title: item.desc, onclick: () => pick(item.id) },
              icon(item.glyph),
              h("span.ov-label", {}, item.label),
              meta ? h("span.ov-meta", {}, meta) : null);
          }))));
      }

      if (needle && fileHits.length) {
        sections.push(h("div.ov-group", {},
          h("div.ov-heading", {}, h("span.ov-heading-title", {}, h("span.ov-heading-icon", { ariaHidden: "true" }, icon("file")), h("span", {}, "文件")), h("span.ov-count", {}, String(fileHits.length))),
          h("div.ov-box", {}, ...fileHits.map((hit) =>
            h("button.ov-box-row.ov-file-row", {
              type: "button",
              title: hit.path,
              onclick: () => this.onOpenFile(hit.path),
            },
            icon(hit.folder ? "folder" : "file"),
            h("span.ov-label", {}, hit.path))))));
      }

      metricsGroup = buildMetricsSection(needle);
      if (metricsGroup) sections.push(metricsGroup);

      const allSessions = (this.getSessions() ?? []).filter((row) => !row.archived);
      const currentId = state.meta?.id ?? "";
      const currentAllSubs = this.getSubagents() ?? [];
      const currentRunningSubs = currentAllSubs.filter((sa) => sa.status === "running");
      const currentFinishedSubIds = new Set(
        currentAllSubs.filter((sa) => sa.status && sa.status !== "running").map((sa) => sa.id)
      );

      const resolveLive = (row) => {
        const pushed = this.taskLive.get(row.id);
        if (pushed?.live) return pushed;
        if (row.live) return { live: row.live, syncedAt: this.lastSessionsSyncAt || performance.now() };
        if (row.badge) {
          const k = row.badge.kind;
          return {
            live: {
              state: k,
              unread: k === "done" || k === "failed",
              phaseKind: k === "approval" ? "awaiting_approval" : k === "question" ? "awaiting_user" : k === "running" ? "thinking" : k === "failed" ? "error" : k === "done" ? "done" : "idle",
              label: row.badge.text,
              detail: k === "done" || k === "failed" ? "待查看结果" : "",
              fromBadge: true,
              elapsed: null,
              staged: 0,
              queued: 0,
              runningSubagents: 0,
              subagents: [],
            },
            syncedAt: performance.now(),
          };
        }
        return {
          live: { state: "idle", unread: false, phaseKind: "idle", label: "空闲", detail: "", elapsed: null, staged: 0, queued: 0, runningSubagents: 0, subagents: [] },
          syncedAt: performance.now(),
        };
      };

      const activeGroups = [];
      const activeIds = new Set();
      let hasRunning = false;
      let hasUnread = false;

      const activePriority = (st, unread, hasKids) => {
        if (st === "approval") return 0;
        if (st === "question") return 0.5;
        if (st === "running") return 1;
        if (hasKids) return 1.5;
        if (unread && st === "failed") return 2;
        if (unread) return 3;
        return 4;
      };

      // 若当前主会话正在运行或有运行中子代理但不在列表中（如刚新建），自动补入作为父节点
      const sessionCandidates = [...allSessions];
      if ((currentRunningSubs.length || state.meta?.running) && currentId && !allSessions.some((row) => row.id === currentId)) {
        sessionCandidates.unshift({
          id: currentId,
          title: state.meta?.title || "新会话",
          place: state.meta?.place || state.meta?.root || "",
          workspace: state.meta?.root || "",
          remote: state.meta?.remote || null,
          updated: Date.now() / 1000,
          live: null,
          badge: null,
        });
      }

      for (const row of sessionCandidates) {
        const entry = resolveLive(row);
        const rawLive = entry.live;
        const isCurrent = row.id === currentId;
        const metaRunning = isCurrent && Boolean(state.meta?.running);
        const live = metaRunning && rawLive.state !== "running" && rawLive.state !== "approval" && rawLive.state !== "question"
          ? {
            ...rawLive,
            state: "running",
            unread: false,
            phaseKind: rawLive.phaseKind && rawLive.phaseKind !== "idle" ? rawLive.phaseKind : "thinking",
            label: "运行中",
          }
          : rawLive;
        const isRunning = live.state === "running" || live.state === "approval" || live.state === "question";
        const isUnread = Boolean(live.unread) && !isCurrent;

        // 合并后端 live.subagents 与当前会话实时 getSubagents()（按 id 去重，过滤已结束的残影）
        const mergedMap = new Map();
        if (Array.isArray(live.subagents)) {
          for (const raw of live.subagents) {
            if (raw?.status && raw.status !== "running") continue;
            if (isCurrent && raw?.id && currentFinishedSubIds.has(raw.id)) continue;
            const norm = normalizeSubagentNode({ ...raw, syncedAt: entry.syncedAt }, row.id);
            if (norm) mergedMap.set(norm.id, norm);
          }
        }
        if (isCurrent && currentRunningSubs.length) {
          const subSyncedAt = performance.now();
          for (const raw of currentRunningSubs) {
            const norm = normalizeSubagentNode({ ...raw, syncedAt: subSyncedAt }, row.id);
            if (!norm) continue;
            const prev = mergedMap.get(norm.id);
            if (prev) {
              mergedMap.set(norm.id, {
                ...prev,
                ...norm,
                parentId: norm.parentId && norm.parentId !== row.id ? norm.parentId : prev.parentId,
                depth: Math.max(prev.depth, norm.depth),
                description: norm.description || prev.description,
                model: norm.model || prev.model,
                role: norm.role || prev.role,
                detail: norm.detail || prev.detail,
                elapsed: norm.elapsed !== null ? norm.elapsed : prev.elapsed,
                syncedAt: norm.elapsed !== null ? norm.syncedAt : prev.syncedAt,
              });
            } else {
              mergedMap.set(norm.id, norm);
            }
          }
        }
        const children = [...mergedMap.values()];
        const hasChildren = children.length > 0;
        if (!isRunning && !isUnread && !hasChildren) continue;
        if (isRunning || hasChildren) hasRunning = true;
        if (isUnread) hasUnread = true;
        activeIds.add(row.id);

        const title = row.title === row.id.slice(-8) ? "新会话" : row.title;
        const proj = projectTail(row);
        const displayState = !isRunning && !isUnread && hasChildren ? "running" : live.state;
        const displayPhaseKind = !isRunning && !isUnread && hasChildren ? "delegating" : live.phaseKind;
        const label = resolveTaskPhaseLabel(live, { hasChildren, isRunning, isUnread });
        const detail = live.detail || (isUnread ? "待查看结果" : "");
        const extras = [];
        if (live.staged > 0) extras.push(`暂存 ${live.staged}`);
        if (live.queued > 0) extras.push(`排队 ${live.queued}`);
        activeGroups.push({
          id: row.id,
          priority: activePriority(live.state, isUnread, hasChildren),
          updated: row.updated,
          title,
          proj,
          state: displayState,
          phaseKind: displayPhaseKind,
          label,
          detail,
          extras,
          elapsed: isRunning ? live.elapsed : null,
          syncedAt: entry.syncedAt,
          isUnread,
          isCurrent,
          children,
          onclick: () => this.onOpenSession(row.id),
          onhover: () => this.onPrefetchSession?.(row.id),
        });
      }

      activeGroups.sort((a, b) => a.priority - b.priority || b.updated - a.updated);
      const filteredActive = needle
        ? activeGroups.map((group) => {
          const masterMatch = `${group.title} ${group.proj} ${group.label} ${group.detail} 主`.toLowerCase().includes(needle);
          const matchedChildren = masterMatch
            ? group.children
            : group.children.filter((ch) => `${ch.label} ${ch.description} ${ch.model} ${ch.role} ${resolveChildPhaseLabel(ch)} ${ch.state} ${ch.detail} 子`.toLowerCase().includes(needle));
          if (!masterMatch && !matchedChildren.length) return null;
          return { ...group, children: matchedChildren, forceExpanded: !masterMatch && matchedChildren.length > 0 };
        }).filter(Boolean)
        : activeGroups;

      const statePillCls = (st) => (
        st === "approval" ? "approval"
          : st === "question" ? "question"
          : st === "running" ? "running"
          : st === "failed" ? "error"
          : st === "done" ? "done"
          : st === "cancelled" ? "cancelled"
          : "idle"
      );

      const renderElapsedNode = (elapsed, syncedAt, { fallback = null } = {}) => {
        if (elapsed !== null && elapsed !== undefined) {
          const text = formatElapsed(Math.max(0, elapsed + (performance.now() - syncedAt) / 1000));
          return h("span.ov-task-time", {
            "data-elapsed-base": String(elapsed),
            "data-elapsed-sync": String(syncedAt),
          }, text);
        }
        return fallback;
      };

      const buildChildRow = (group, entry) => {
        const { node, treeDepth, isLast, ancestorHasMore } = entry;
        const guides = ancestorHasMore
          .map((hasMore, idx) => (hasMore ? h("span.ov-tree-guide", { style: `--guide-col:${idx + 1}`, ariaHidden: "true" }) : null))
          .filter(Boolean);
        const childTitle = node.description && node.description !== node.label ? `${node.label} · ${node.description}` : node.label;
        const childStatusLabel = resolveChildPhaseLabel(node);
        const footParts = [];
        if (node.model) footParts.push(h("span.ov-task-child-model", {}, node.model));
        if (node.detail) footParts.push(h("span.ov-task-detail", {}, `› ${node.detail}`));
        const timeEl = renderElapsedNode(node.elapsed, node.syncedAt);
        const tip = [
          `子代理 ${node.label}`,
          node.description,
          [node.model, childStatusLabel].filter(Boolean).join(" · "),
          node.detail,
        ].filter(Boolean).join("\n");
        return h("button.ov-box-row.ov-task-child-row" + (isLast ? ".is-last" : ""), {
          type: "button",
          style: `--depth:${treeDepth}`,
          title: tip,
          onclick: () => (this.onOpenSubagent ? this.onOpenSubagent(group.id, node.id) : this.onOpenSession(group.id)),
        },
        ...guides,
        h("div.ov-task-child-head", {},
          h("span.ov-sub-dot", { ariaHidden: "true" }),
          h("span.ov-role-tag.is-sub", {}, "子"),
          h("span.ov-task-child-title", {}, childTitle),
          h("span.ov-task-pill.is-compact.running", {},
            taskPhaseGlyph(node.phaseKind),
            h("span", {}, childStatusLabel))),
        (footParts.length || timeEl)
          ? h("div.ov-task-child-foot", {},
            h("span.ov-task-sub", {}, ...footParts),
            timeEl)
          : null);
      };

      const buildActiveGroup = (group) => {
        const pillCls = statePillCls(group.state);
        const hasKids = group.children.length > 0;
        const collapsed = hasKids && !group.forceExpanded && this.collapsedTaskGroups.has(group.id);
        const rightMeta = renderElapsedNode(group.elapsed, group.syncedAt, {
          fallback: group.isUnread
            ? h("span.ov-task-check", {}, "待查看")
            : h("span.ov-task-time", {}, relativeTime(group.updated)),
        });
        const subParts = [];
        if (group.detail) subParts.push(h("span.ov-task-detail", {}, `› ${group.detail}`));
        subParts.push(h("span.ov-task-proj", {}, group.proj));
        if (group.extras?.length) subParts.push(h("span.ov-task-extra", {}, group.extras.join(" · ")));

        const toggleBtn = hasKids
          ? h("button.ov-task-child-toggle", {
            type: "button",
            ariaExpanded: String(!collapsed),
            title: collapsed ? "展开运行中子代理" : "折叠运行中子代理",
            onclick: (event) => {
              event.stopPropagation();
              if (this.collapsedTaskGroups.has(group.id)) this.collapsedTaskGroups.delete(group.id);
              else this.collapsedTaskGroups.add(group.id);
              render();
            },
          }, h("span.fold-chevron", { ariaHidden: "true" }), h("span", {}, `${group.children.length} 子代理`))
          : null;

        const mainProps = {
          type: "button",
          className: "ov-task-master-main",
          title: `${group.title}\n${group.proj} · ${group.label}${group.detail ? `\n${group.detail}` : ""}`,
          onclick: group.onclick,
          onpointerenter: group.onhover,
          onfocus: group.onhover,
        };

        const masterEl = h(
          "div.ov-task-master.state-" + pillCls + (group.isUnread ? ".is-unread" : "") + (group.isCurrent ? ".is-current" : ""),
          {
            onclick: (event) => {
              if (event.target.closest?.("button")) return;
              group.onclick();
            },
          },
          h("button", mainProps,
            taskStatusGlyph(group.state),
            h("span.ov-role-tag.is-master", {}, "主"),
            h("span.ov-task-title", {}, group.title),
            group.isCurrent ? h("span.ov-current-tag", {}, "当前") : null,
            h("span.ov-task-pill." + pillCls, {},
              taskPhaseGlyph(group.phaseKind),
              h("span", {}, group.label))),
          h("div.ov-task-foot.ov-task-master-foot", {},
            h("span.ov-task-sub", {}, ...subParts),
            toggleBtn,
            rightMeta));

        const treeRows = hasKids && !collapsed ? flattenSubagentTree(group.id, group.children) : [];
        const childrenEl = treeRows.length
          ? h("div.ov-task-children", {}, ...treeRows.map((entry) => buildChildRow(group, entry)))
          : null;

        return h("div.ov-task-group", {}, masterEl, childrenEl);
      };

      const buildTaskCard = (item, { recent = false } = {}) => {
        const pillCls = statePillCls(item.state);
        const recentTime = item.lastRun || item.updated;
        const rightMeta = recent
          ? renderElapsedNode(item.elapsed, item.syncedAt, {
            fallback: h("span.ov-task-time", {}, relativeTime(recentTime)),
          })
          : renderElapsedNode(item.elapsed, item.syncedAt, {
            fallback: item.isUnread
              ? h("span.ov-task-check", {}, "待查看")
              : h("span.ov-task-time", {}, relativeTime(item.updated)),
          });
        const subParts = [];
        if (!recent && item.detail) {
          subParts.push(h("span.ov-task-detail", {}, `› ${item.detail}`));
        }
        subParts.push(h("span.ov-task-proj", {}, item.proj));
        if (item.extras?.length) {
          subParts.push(h("span.ov-task-extra", {}, item.extras.join(" · ")));
        }
        const props = {
          type: "button",
          "data-session-id": item.id,
          title: `${item.title}\n${item.proj} · ${item.label}${item.detail ? `\n${item.detail}` : ""}`,
          onclick: item.onclick,
        };
        if (item.isCurrent) props.ariaCurrent = "true";
        if (item.onhover) {
          props.onpointerenter = item.onhover;
          props.onfocus = item.onhover;
        }
        return h("button.ov-box-row.ov-task-row.state-" + pillCls + (item.isUnread ? ".is-unread" : "") + (item.isCurrent ? ".is-current" : ""), props,
          h("div.ov-task-head", {},
            taskStatusGlyph(item.state),
            h("span.ov-task-title", {}, item.title),
            item.isCurrent ? h("span.ov-current-tag", {}, "当前") : null,
            h("span.ov-task-pill." + pillCls, {},
              taskPhaseGlyph(item.phaseKind),
              h("span", {}, item.label))),
          h("div.ov-task-foot", {},
            h("span.ov-task-sub", {}, ...subParts),
            rightMeta));
      };

      // 无运行且无待查看任务时自动隐藏该区块；最多展示 6 个主会话组（每组自带其运行中子树）
      if (filteredActive.length) {
        const masterCount = filteredActive.length;
        const childCount = filteredActive.reduce((sum, g) => sum + g.children.length, 0);
        const countLabel = childCount > 0 ? `${masterCount} 主 · ${childCount} 子` : String(masterCount);
        const headingText = hasRunning && hasUnread ? "正在运行 · 待查看" : hasRunning ? "正在运行" : "待查看";
        sections.push(h("div.ov-group.ov-tasks-active", {},
          h("div.ov-heading", {}, h("span", {}, headingText), h("span.ov-count", {}, countLabel)),
          h("div.ov-box.ov-task-box.is-active", {}, ...filteredActive.slice(0, 6).map((group) => buildActiveGroup(group)))));
      }

      // 最近任务：仅纳入已看过且已切离的非运行/非待查看会话，纯粹按最近运行时间倒序排列；
      // 已在列表内的会话点击切换仅移动「当前」高亮，绝不剔除或重排；默认 3 条、可展开 20 条、可折叠。
      const knownSessionIds = new Set(allSessions.map((row) => row.id));
      const openIds = this.getOpenSessions?.() ?? null;
      this.awaitingLeaveIds = reconcileAwaitingLeave(this.awaitingLeaveIds, {
        activeIds,
        currentId,
        openIds,
        pendingOpenIds: this.pendingOpenIds,
        knownIds: knownSessionIds.size ? knownSessionIds : null,
      });
      const excludedRecentIds = new Set([...activeIds, ...this.awaitingLeaveIds]);
      const recentCandidates = sortRecentTasks(allSessions, { excludeIds: excludedRecentIds })
        .map((row) => {
          const entry = resolveLive(row);
          const live = entry.live;
          const isCurrent = row.id === currentId;
          const title = row.title === row.id.slice(-8) ? "新会话" : row.title;
          const proj = projectTail(row);
          const extras = [];
          if (live.staged > 0 && live.state !== "staged") extras.push(`暂存 ${live.staged}`);
          if (live.queued > 0) extras.push(`排队 ${live.queued}`);
          return {
            kind: "session",
            id: row.id,
            updated: row.updated,
            lastRun: recentRunTimestamp(row),
            title,
            proj,
            state: live.state,
            phaseKind: live.phaseKind,
            label: resolveTaskPhaseLabel(live),
            detail: "",
            extras,
            elapsed: null,
            syncedAt: entry.syncedAt,
            isUnread: false,
            isCurrent,
            onclick: () => this.onOpenSession(row.id),
            onhover: () => this.onPrefetchSession?.(row.id),
          };
        })
        .filter((item) => !needle || `${item.title} ${item.proj} ${item.label}`.toLowerCase().includes(needle));

      const recentState = selectRecentTasksView(recentCandidates, {
        collapsed: this.recentTasksCollapsed,
        expanded: this.recentTasksExpanded,
        searching: Boolean(needle),
      });
      if (recentState.pool.length || !needle) {
        const toggleRecentExpanded = () => {
          this.recentTasksExpanded = store(RECENT_TASKS_EXPANDED_KEY, !this.recentTasksExpanded);
          this.renderLaunchers();
        };
        const expandActionLabel = recentCandidates.length > RECENT_TASKS_EXPANDED_LIMIT
          ? `展开最近 ${recentState.pool.length} 条`
          : `展开全部 ${recentState.pool.length} 条`;
        const headingToggle = h("button.ov-heading-toggle", {
          type: "button",
          "data-recent-control": "collapse",
          ariaExpanded: String(!recentState.isCollapsed),
          title: recentState.isCollapsed ? "展开最近任务" : "折叠最近任务",
          onclick: () => {
            this.recentTasksCollapsed = store(RECENT_TASKS_COLLAPSED_KEY, !this.recentTasksCollapsed);
            this.renderLaunchers();
          },
        },
        h("span.ov-heading-chevron", { ariaHidden: "true" }, icon("chevron")),
        h("span.ov-heading-icon", { ariaHidden: "true" }, icon("clock")),
        h("span", {}, "最近任务"));

        const expandMoreLink = !recentState.isCollapsed && !needle && recentState.canExpandMore
          ? h("button.ov-heading-link", {
            type: "button",
            "data-recent-control": "expand-head",
            ariaExpanded: String(recentState.isExpanded),
            title: recentState.isExpanded
              ? `收起至默认 ${RECENT_TASKS_DEFAULT_LIMIT} 条`
              : `${expandActionLabel}`,
            onclick: toggleRecentExpanded,
          }, recentState.isExpanded ? `收起至 ${RECENT_TASKS_DEFAULT_LIMIT} 条` : expandActionLabel)
          : null;

        let recentBox = null;
        if (!recentState.isCollapsed) {
          const slots = recentState.visible.map((item) => buildTaskCard(item, { recent: true }));
          if (!needle && !recentState.isExpanded) {
            while (slots.length < RECENT_TASKS_DEFAULT_LIMIT) {
              slots.push(h("button.ov-task-slot-empty", {
                type: "button",
                title: "新建会话",
                onclick: () => this.onNewSession?.(),
              }, icon("plus"), h("span", {}, "空闲槽位 · 点击新建会话")));
            }
          }
          const moreLabel = recentState.isExpanded
            ? `收起至 ${RECENT_TASKS_DEFAULT_LIMIT} 条`
            : `${expandActionLabel} →`;
          const footerToggle = !needle && recentState.canExpandMore
            ? h("button.ov-box-row.ov-recent-more", {
              type: "button",
              "data-recent-control": "expand-foot",
              ariaExpanded: String(recentState.isExpanded),
              onclick: toggleRecentExpanded,
            }, h("span", {}, moreLabel))
            : null;
          const itemsWrap = h("div.ov-recent-items", {
            onscroll: () => { this.recentScrollTop = itemsWrap.scrollTop; },
          }, ...slots);
          recentBox = h("div.ov-box.ov-task-box.ov-recent-box" + (recentState.isExpanded && recentState.visible.length > RECENT_TASKS_DEFAULT_LIMIT ? ".is-expanded" : ""), {},
            itemsWrap,
            footerToggle);
        }

        sections.push(h("div.ov-group.ov-tasks-recent" + (recentState.isCollapsed ? ".is-collapsed" : ""), {},
          h("div.ov-heading.ov-heading-collapsible", {},
            headingToggle,
            h("span.ov-heading-actions", {}, expandMoreLink, h("span.ov-count", {}, recentState.countText))),
          recentBox));
      }
      this.#syncTaskTicker(hasRunning);

      const goal = state.meta?.goal;
      if (goal && (!needle || `${goal.text} 目标 goal`.toLowerCase().includes(needle))) {
        sections.push(h("div.ov-group", {},
          h("div.ov-heading", {}, h("span.ov-heading-title", {}, h("span.ov-heading-icon", { ariaHidden: "true" }, icon("target")), h("span", {}, "目标")), h("span.ov-count", {}, "1")),
          h("div.ov-goal", {},
            h("div.ov-goal-head", {}, icon("target"), h("span", {}, goal.status), goal.detail ? h("span.dim", {}, `· ${goal.detail}`) : null),
            h("div", {}, goal.text))));
      }

      if (this.gitChanges.length && (!needle || "git 改动 审查 diff".includes(needle) || this.gitChanges.some((c) => c.path.toLowerCase().includes(needle)))) {
        const rows = needle ? this.gitChanges.filter((c) => c.path.toLowerCase().includes(needle)) : this.gitChanges;
        const statusCounts = new Map();
        for (const change of rows) {
          const st = change.status || "M";
          statusCounts.set(st, (statusCounts.get(st) ?? 0) + 1);
        }
        const statusChips = ["M", "A", "D", "?", "R"]
          .filter((st) => statusCounts.has(st))
          .concat([...statusCounts.keys()].filter((st) => !["M", "A", "D", "?", "R"].includes(st)))
          .map((st) => h("span.ov-change-chip", { "data-status": st }, `${st} ${statusCounts.get(st)}`));
        const splitPath = (fullPath) => {
          const idx = fullPath.lastIndexOf("/");
          if (idx === -1) return { file: fullPath, dir: "" };
          return { file: fullPath.slice(idx + 1), dir: fullPath.slice(0, idx) };
        };
        const boxChildren = [];
        if (statusCounts.size > 1) {
          boxChildren.push(h("button.ov-box-row.ov-changes-summary", {
            type: "button",
            title: "打开 Git 面板查看改动",
            onclick: () => pick("git"),
          },
          h("span.ov-change-chips", {}, ...statusChips),
          h("span.ov-count", {}, `共 ${rows.length} 项`)));
        }
        for (const change of rows.slice(0, 5)) {
          const { file, dir } = splitPath(change.path);
          boxChildren.push(h("button.ov-box-row.ov-change-row", {
            type: "button",
            title: change.path,
            onclick: () => pick("git"),
          },
          h("span.git-status.ov-change-badge", { "data-status": change.status }, change.status),
          h("span.ov-change-name", {}, file),
          dir ? h("span.ov-change-dir", {}, dir) : null));
        }
        if (rows.length > 5) {
          boxChildren.push(h("button.ov-box-row.ov-changes-more", {
            type: "button",
            onclick: () => pick("git"),
          }, h("span", {}, `查看全部 ${rows.length} 项改动 →`)));
        }
        sections.push(h("div.ov-group.ov-changes-group", {},
          h("div.ov-heading", {},
            h("span", {}, `改动${this.gitBranch ? ` · ${this.gitBranch}` : ""}`),
            statusCounts.size <= 1 ? h("span.ov-change-chips", {}, ...statusChips) : h("span.ov-count", {}, String(rows.length))),
          h("div.ov-box.ov-changes-box", {}, ...boxChildren)));
      }

      if (!sections.length) sections.push(h("p.ov-empty", {}, "没有匹配的结果"));
      list.replaceChildren(...sections);
      const nextRecentList = list.querySelector(".ov-recent-items");
      if (nextRecentList && prevRecentScroll > 0) nextRecentList.scrollTop = prevRecentScroll;
      if (prevViewScroll > 0) view.scrollTop = prevViewScroll;
      if (recentFocusControl) {
        list.querySelector(`[data-recent-control="${recentFocusControl}"]`)?.focus({ preventScroll: true });
      }
    };

    const updateMetrics = () => {
      const next = buildMetricsSection(query.toLowerCase());
      if (metricsGroup?.isConnected && next) {
        metricsGroup.replaceWith(next);
        metricsGroup = next;
      } else if (Boolean(metricsGroup) !== Boolean(next)) {
        render();
      }
    };

    const instance = {
      el: view,
      render,
      updateMetrics,
      focus: () => search.focus(),
      destroy: () => {
        clearTimeout(searchTimer);
        this.launchers.delete(instance);
        if (!this.launchers.size) this.#syncTaskTicker(false);
      },
    };
    this.launchers.add(instance);
    render();
    return instance;
  }

  /** 启动时恢复右侧默认面板布局（随后由 switchSession 加载对应会话布局）。 */
  restore() {
    this.layout.loadState(defaultRightLayout(), defaultRightLayout());
  }

  /** 把右侧已打开的功能面板切回功能选择面板（保留在分割树或标签组里的位置）。 */
  returnToLauncher(paneId, { focusInput = false } = {}) {
    const pane = this.layout.panes.get(paneId);
    if (!pane || pane.type === "launcher") return null;
    const next = this.layout.replace(paneId, "launcher", {}, { focus: focusInput });
    if (next && !focusInput) this.#focusPaneContainer(next);
    this.refreshGitPreview();
    return next;
  }

  /** 点「+」号：默认合并进当前标签组并打开选择界面（可拖拽到边缘拆分）。 */
  addLauncher() {
    const pane = this.layout.add("launcher", {}, { asTab: true, focus: true });
    this.refreshGitPreview();
    return pane;
  }

  hasOpen(type) {
    return this.layout.ofType(type).length > 0;
  }

  hasLauncher() {
    return this.launchers.size > 0;
  }

  setMaximized(value) {
    this.maximized = Boolean(value);
    this.host.classList.toggle("maximized", this.maximized);
    const label = this.maximized ? "退出全屏（Esc）" : "全屏显示面板";
    for (const btn of this.host.querySelectorAll(".inspector-fullscreen-btn")) {
      btn.replaceChildren(icon(this.maximized ? "restore" : "maximize"));
      btn.title = btn.ariaLabel = label;
    }
  }

  /** 在右侧内部添加或定位某个面板（不会影响中间对话窗）。 */
  openPanel(type, { focus = true } = {}) {
    if (!this.baseTypes[type]) return null;
    const existing = this.layout.ofType(type);
    if (existing.length) {
      const target = existing[0];
      if (focus) this.layout.focus(target.id);
      else this.layout.setActive(target.id);
      return target;
    }
    const activePane = this.layout.active ? this.layout.panes.get(this.layout.active) : null;
    if (activePane?.type === "launcher") {
      return this.layout.replace(activePane.id, type, {}, { focus });
    }
    return this.layout.add(type, {}, { asTab: true, focus });
  }

  /** 若某类型面板已打开且获得焦点则关闭它；否则打开/定位它。 */
  focusOrToggle(type) {
    const existing = this.layout.ofType(type);
    if (existing.length === 1 && existing[0].id === this.layout.active && existing[0].instance.el.contains(document.activeElement)) {
      this.layout.remove(existing[0].id);
      return false;
    }
    this.openPanel(type, { focus: true });
    return true;
  }

  syncTerminals() {
    for (const pane of this.layout.ofType("terminal")) pane.instance.sync?.();
  }

  setTerminalTheme() {
    for (const pane of this.layout.ofType("terminal")) pane.instance.setTheme?.();
  }

  focusSearch() {
    const existing = [...this.launchers].at(-1);
    if (existing) {
      const pane = this.layout.ofType("launcher").at(-1);
      if (pane) this.layout.focus(pane.id);
      existing.focus();
      return;
    }
    this.addLauncher();
  }

  #syncTaskTicker(active) {
    const shouldRun = Boolean(active) && this.launchers.size > 0;
    if (shouldRun && !this.taskTick) {
      this.taskTick = setInterval(() => {
        if (!this.launchers.size) {
          this.#syncTaskTicker(false);
          return;
        }
        if (typeof document !== "undefined" && document.hidden) return;
        const now = performance.now();
        for (const launcher of this.launchers) {
          for (const el of launcher.el.querySelectorAll("[data-elapsed-base]")) {
            const base = Number(el.dataset.elapsedBase);
            const sync = Number(el.dataset.elapsedSync);
            if (Number.isFinite(base) && Number.isFinite(sync)) {
              el.textContent = formatElapsed(Math.max(0, base + (now - sync) / 1000));
            }
          }
        }
      }, 1000);
    } else if (!shouldRun && this.taskTick) {
      clearInterval(this.taskTick);
      this.taskTick = 0;
    }
  }

  /** 标记某会话正在打开中（如从待查看点击或刷新打开），防止 RPC 飞行期间提前从 awaitingLeaveIds 释放。 */
  setPendingOpens(ids) {
    this.pendingOpenIds = new Set([...(ids ?? [])].filter(Boolean));
    this.#syncAwaitingLeave();
  }

  /** 将刚刚打开且原本未读的会话登记进 awaitingLeaveIds（覆盖首屏刷新竞态）。 */
  markAwaitingLeave(sessionId) {
    if (!sessionId) return;
    this.awaitingLeaveIds.add(sessionId);
    this.renderLaunchers();
  }

  /** 根据当前内存实时态收敛 awaitingLeaveIds（右侧栏关闭或切换面板时也能保持准确）。 */
  #syncAwaitingLeave(currentId = state.meta?.id || this.sessionId || "", knownIds = null) {
    const activeIds = new Set();
    if (currentId && state.meta?.id === currentId && Boolean(state.meta?.running)) {
      activeIds.add(currentId);
    }
    for (const [id, entry] of this.taskLive.entries()) {
      if (isLiveEntryActive(entry?.live, { isCurrent: id === currentId })) {
        activeIds.add(id);
      }
    }
    this.awaitingLeaveIds = reconcileAwaitingLeave(this.awaitingLeaveIds, {
      activeIds,
      currentId,
      openIds: this.getOpenSessions?.() ?? null,
      pendingOpenIds: this.pendingOpenIds,
      knownIds,
    });
  }

  /** 收到 sessions.list 更新时同步各会话的内存实时状态并重绘新建面板。 */
  syncSessionsLive(rows) {
    const now = performance.now();
    this.lastSessionsSyncAt = now;
    const currentId = state.meta?.id || this.sessionId || "";
    const hadBaseline = this.knownLastRun.size > 0;
    const seen = new Set();
    const activeIds = new Set();
    if (currentId && state.meta?.id === currentId && Boolean(state.meta?.running)) {
      activeIds.add(currentId);
    }
    for (const row of rows ?? []) {
      seen.add(row.id);
      if (row.live) this.taskLive.set(row.id, { live: row.live, syncedAt: now });
      else this.taskLive.delete(row.id);

      const isCurrent = row.id === currentId;
      const liveActive = isLiveEntryActive(row.live, { isCurrent })
        || Boolean(
          !row.live
          && row.badge
          && (
            row.badge.kind === "running"
            || row.badge.kind === "approval"
            || row.badge.kind === "question"
            || ((row.badge.kind === "done" || row.badge.kind === "failed") && !isCurrent)
          )
        );
      if (liveActive) activeIds.add(row.id);

      const prevLastRun = this.knownLastRun.get(row.id);
      const nextLastRun = typeof row.lastRun === "number" && Number.isFinite(row.lastRun) ? row.lastRun : null;
      if (
        hadBaseline
        && isCurrent
        && nextLastRun !== null
        && prevLastRun !== undefined
        && (prevLastRun === null || nextLastRun > prevLastRun)
      ) {
        this.awaitingLeaveIds.add(row.id);
      }
      this.knownLastRun.set(row.id, nextLastRun);
    }
    for (const id of [...this.taskLive.keys()]) {
      if (!seen.has(id)) this.taskLive.delete(id);
    }
    for (const id of [...this.knownLastRun.keys()]) {
      if (!seen.has(id)) this.knownLastRun.delete(id);
    }
    this.awaitingLeaveIds = reconcileAwaitingLeave(this.awaitingLeaveIds, {
      activeIds,
      currentId,
      openIds: this.getOpenSessions?.() ?? null,
      pendingOpenIds: this.pendingOpenIds,
      knownIds: seen,
    });
    this.renderLaunchers();
  }

  /** 收到后端轻量 taskStatus 广播时实时刷新后台运行中/待查看会话卡片。 */
  updateTaskStatus(tasks) {
    const now = performance.now();
    const currentId = state.meta?.id || this.sessionId || "";
    const incoming = tasks && typeof tasks === "object" ? tasks : {};
    for (const [id, live] of Object.entries(incoming)) {
      this.taskLive.set(id, { live, syncedAt: now });
      if (isLiveEntryActive(live, { isCurrent: id === currentId })) {
        this.awaitingLeaveIds.add(id);
      }
    }
    for (const [id, entry] of [...this.taskLive.entries()]) {
      if (!incoming[id] && isLiveEntryActive(entry?.live)) {
        // 写入显式空闲快照，避免回退读到旧 sessions.list 里残留的 unread/running
        this.taskLive.set(id, { live: IDLE_LIVE, syncedAt: now });
      }
    }
    this.#syncAwaitingLeave(currentId);
    this.renderLaunchers();
  }

  renderLaunchers() {
    for (const launcher of this.launchers) launcher.render();
  }

  updateMetrics() {
    for (const launcher of this.launchers) launcher.updateMetrics();
  }

  updateCounts() {
    this.#syncAwaitingLeave();
    this.renderLaunchers();
  }

  async refreshGitPreview(force = false) {
    const meta = state.meta;
    const session = meta?.id ?? "";
    if (!session) {
      this.gitChanges = [];
      this.gitBranch = "";
      this.renderLaunchers();
      return;
    }
    if (!this.isOpen || !this.launchers.size) return;
    const rootKey = `${meta.remote ?? ""}\0${meta.root ?? ""}`;
    const cached = this.gitCache.get(rootKey);
    if (!force && cached && performance.now() - cached.at < 15_000) {
      this.gitBranch = cached.branch;
      this.gitChanges = cached.changes;
      this.renderLaunchers();
      return;
    }
    if (cached) {
      // 先立即展示上次缓存值，避免切项目时总览闪烁
      this.gitBranch = cached.branch;
      this.gitChanges = cached.changes;
      this.renderLaunchers();
    }
    clearTimeout(this.gitTimer);
    this.gitTimer = setTimeout(async () => {
      this.gitTimer = 0;
      if (session !== state.meta?.id || !this.isOpen || !this.launchers.size) return;
      try {
        const { branch, changes } = await callHere("git.status", { staged: false });
        if (session !== state.meta?.id) return;
        const entry = { branch: branch ?? "", changes: changes ?? [], at: performance.now() };
        this.gitCache.set(rootKey, entry);
        if (this.gitCache.size > 32) {
          const oldest = this.gitCache.keys().next().value;
          if (oldest !== undefined) this.gitCache.delete(oldest);
        }
        this.gitBranch = entry.branch;
        this.gitChanges = entry.changes;
        this.renderLaunchers();
      } catch {
        if (session !== state.meta?.id) return;
        this.gitChanges = [];
        this.gitBranch = "";
        this.renderLaunchers();
      }
    }, force ? 60 : 100);
  }
}

/** 可拖动的竖向分隔条：改变 target 宽度并写入 storageKey。 */
export function bindSplitter(splitter, target, { side, min = 200, max = 560, storageKey, onResize }) {
  const apply = (width) => {
    const limit = typeof max === "function" ? max() : max;
    const clamped = Math.round(Math.max(min, Math.min(limit, width)));
    target.style.width = `${clamped}px`;
    return clamped;
  };
  splitter.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    splitter.setPointerCapture(event.pointerId);
    const shellEl = splitter.parentElement;
    shellEl?.classList.add("is-resizing");
    const startX = event.clientX;
    const startW = target.getBoundingClientRect().width;
    let last = startW;
    const finish = () => {
      shellEl?.classList.remove("is-resizing");
      splitter.onpointermove = splitter.onpointerup = splitter.onpointercancel = null;
      localStorage.setItem("xsgent:" + storageKey, JSON.stringify(last));
    };
    splitter.onpointermove = (move) => {
      const delta = side === "left" ? move.clientX - startX : startX - move.clientX;
      last = apply(startW + delta);
      onResize?.(last);
    };
    splitter.onpointerup = finish;
    splitter.onpointercancel = finish;
  });
  splitter.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const current = target.getBoundingClientRect().width;
    const step = event.key === "ArrowRight" ? 20 : -20;
    const next = apply(side === "left" ? current + step : current - step);
    localStorage.setItem("xsgent:" + storageKey, JSON.stringify(next));
    onResize?.(next);
  });
}
