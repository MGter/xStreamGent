// 子代理实时可视化面板：融合（拓扑 + 卡片，默认）、卡片流（Swarm）、指挥台（DSH）。
// 支持就地增量更新、实时计时、工具轨迹、内联展开内部调用轮询及放大弹窗查看。
import { api, state } from "./api.js";
import { itemNode } from "./chat.js";
import { modal } from "./dialogs.js";
import { $, formatElapsed, h, icon, iconButton, store } from "./util.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const MODES = [
  ["hybrid", "融合"],
  ["swarm", "卡片"],
  ["dsh", "指挥台"],
];
const VALID_MODES = new Set(MODES.map(([id]) => id));
const STORE_MODE_KEY = "subagent-view-mode";
const TRACE_POLL_MS = 700;
const MODAL_POLL_MS = 500;
const MAX_RECENT_TOOLS = 6;

const STATUS_LABELS = {
  running: "运行中",
  completed: "已完成",
  failed: "失败",
  timeout: "超时",
  cancelled: "已取消",
};

const PHASE_LABELS = {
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
  awaiting_user: "等待回答",
  done: "已完成",
  error: "异常",
};

const KNOWN_PHASE_KINDS = new Set(Object.keys(PHASE_LABELS));

/** 每个容器实例独立维护状态，容器被回收时自动释放。 */
const controllers = new WeakMap();

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null) node.setAttribute(key, String(value));
  }
  return node;
}

/** token 数格式化成紧凑短文本：356 → 356，8200 → 8.2k（与 chat.js / status.py 一致）。 */
function formatTokens(count) {
  const value = Math.max(0, Number(count) || 0);
  if (value < 1000) return String(Math.round(value));
  let scaled = value;
  for (const unit of ["k", "m", "b", "t"]) {
    scaled /= 1000;
    const rounded = Math.round(scaled * 10) / 10;
    if (rounded < 1000 || unit === "t") return `${String(rounded).replace(/\.0$/, "")}${unit}`;
  }
  return String(value);
}

function finiteOrNull(value) {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) && num >= 0 ? num : null;
}

function countOrZero(value) {
  const num = Number(value);
  return Number.isFinite(num) && num > 0 ? Math.floor(num) : 0;
}

function inferPhaseKind(raw, status, phase, stateText, detail) {
  if (raw && KNOWN_PHASE_KINDS.has(raw)) return raw;
  if (status === "completed") return "done";
  if (status === "failed" || status === "timeout" || status === "cancelled") return "error";
  if (stateText.includes("审批")) return "awaiting_approval";
  if (stateText.includes("回答")) return "awaiting_user";
  if (phase === "thinking" || stateText.includes("思考")) return "thinking";
  if (phase === "responding" || stateText.includes("输出") || stateText.includes("回复")) return "responding";
  if (phase === "tool_running" || status === "running") {
    const probe = `${detail} ${stateText}`.toLowerCase();
    if (/\b(read_file|read|cat|view)\b/.test(probe)) return "reading";
    if (/\b(grep|glob|search|find|list|rg)\b/.test(probe)) return "searching";
    if (/\b(edit|write|patch|replace)\b/.test(probe)) return "editing";
    if (/\b(subagent|swarm|delegate)\b/.test(probe)) return "delegating";
    if (/\bsleep\b/.test(probe)) return "waiting";
    if (/\b(test|pytest|ruff|pyright|lint|check|verify)\b/.test(probe)) return "verifying";
    return "executing";
  }
  return "done";
}

function normalizeStatus(raw) {
  const val = String(raw ?? "").toLowerCase();
  return STATUS_LABELS[val] ? val : "";
}

function normalizeRecentTools(list) {
  if (!Array.isArray(list)) return [];
  const out = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const name = String(item.name ?? "").trim();
    if (!name) continue;
    const st = String(item.status ?? "success").toLowerCase();
    out.push({
      name,
      args: String(item.args ?? ""),
      status: st === "running" || st === "error" ? st : "success",
    });
  }
  return out.slice(-MAX_RECENT_TOOLS);
}

/** 防御性规整后端 _subagent_rows，兼容旧快照或缺省字段。 */
function normalizeRow(raw) {
  const id = String(raw?.id ?? "");
  const status = normalizeStatus(raw?.status);
  const stateText = String(raw?.state ?? "") || STATUS_LABELS[status] || "";
  const phase = String(raw?.phase ?? "");
  const detail = String(raw?.detail ?? "");
  const elapsed = finiteOrNull(raw?.elapsed);
  const duration = finiteOrNull(raw?.duration);
  const tokens = countOrZero(raw?.tokens);
  const label = String(raw?.label ?? "").trim() || (id ? id.slice(-8) : "subagent");
  return {
    id,
    parentId: String(raw?.parentId ?? ""),
    depth: countOrZero(raw?.depth),
    status,
    state: stateText,
    label,
    description: String(raw?.description ?? ""),
    role: String(raw?.role ?? ""),
    phase,
    phaseKind: inferPhaseKind(String(raw?.phaseKind ?? ""), status, phase, stateText, detail),
    detail,
    model: String(raw?.model ?? ""),
    effort: String(raw?.effort ?? ""),
    worktree_id: String(raw?.worktree_id ?? ""),
    worktree_state: String(raw?.worktree_state ?? ""),
    task_id: String(raw?.task_id ?? ""),
    stale: Boolean(raw?.stale),
    staleReason: String(raw?.stale_reason ?? ""),
    signalsEmitted: countOrZero(raw?.signals_emitted),
    signalsReceived: countOrZero(raw?.signals_received),
    contextMode: String(raw?.context_mode ?? ""),
    elapsed,
    duration,
    tokens,
    turnCount: countOrZero(raw?.turnCount),
    toolCount: countOrZero(raw?.toolCount),
    recentTools: normalizeRecentTools(raw?.recentTools),
    lastOutput: String(raw?.lastOutput ?? ""),
    isSwarm: Boolean(raw?.isSwarm),
    error: String(raw?.error ?? ""),
  };
}

function getSavedMode() {
  const saved = store(STORE_MODE_KEY);
  return VALID_MODES.has(saved) ? saved : "hybrid";
}

function shortWorktree(wtId) {
  if (!wtId) return "";
  const clean = wtId.replace(/^wt[-:]/i, "");
  return clean.length > 8 ? clean.slice(0, 8) : clean;
}

function statusGroup(status) {
  if (status === "running") return "running";
  if (status === "completed") return "completed";
  if (status === "failed" || status === "timeout" || status === "cancelled") return "error";
  return "idle";
}

function statusGlyph(status) {
  const grp = statusGroup(status);
  if (grp === "running") return h("span.sa-pulse.running", { ariaHidden: "true" });
  if (grp === "completed") return h("span.sa-status-mark.completed", { ariaHidden: "true" }, "✓");
  if (status === "cancelled") return h("span.sa-status-mark.cancelled", { ariaHidden: "true" }, "–");
  if (grp === "error") return h("span.sa-status-mark.error", { ariaHidden: "true" }, "✕");
  return h("span.sa-status-mark.idle", { ariaHidden: "true" }, "·");
}

export function phaseTextOf(row) {
  if (row.status === "running") {
    return PHASE_LABELS[row.phaseKind] ?? (row.state || STATUS_LABELS.running);
  }
  return row.state || PHASE_LABELS[row.phaseKind] || STATUS_LABELS[row.status] || "";
}

function phaseGlyph(kind) {
  switch (kind) {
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
      return h("span.sa-spin", { ariaHidden: "true" });
  }
}

function liveLineInfo(row) {
  if (row.error && statusGroup(row.status) === "error") {
    return { text: row.error, isError: true, prefix: "!" };
  }
  if (row.status === "running") {
    if (row.detail) return { text: row.detail, isError: false, prefix: "›" };
    if (row.lastOutput) return { text: row.lastOutput, isError: false, prefix: "·" };
    return { text: row.state || "运行中…", isError: false, prefix: "·" };
  }
  if (row.lastOutput) return { text: row.lastOutput, isError: false, prefix: "·" };
  if (row.detail) return { text: row.detail, isError: false, prefix: "›" };
  if (row.error) return { text: row.error, isError: true, prefix: "!" };
  return { text: row.state || STATUS_LABELS[row.status] || "—", isError: false, prefix: "·" };
}

function computeDisplayElapsed(ctrl, row) {
  if (row.status === "running") {
    const base = ctrl.elapsedBase.get(row.id);
    if (base) {
      return Math.max(0, base.serverElapsed + (performance.now() - base.syncedAt) / 1000);
    }
    return row.elapsed;
  }
  return row.duration ?? row.elapsed;
}

function ensureController(container) {
  let ctrl = controllers.get(container);
  if (ctrl) return ctrl;
  ctrl = {
    container,
    session: "",
    rows: [],
    mode: getSavedMode(),
    expandedIds: new Set(),
    selectedId: "",
    pendingFocus: null, // { id, label, session } — 支持数据到达前登记待定位目标
    traces: new Map(), // childId -> TraceRunner
    cardRefs: new Map(), // childId -> card/lane DOM refs
    elapsedBase: new Map(), // childId -> { serverElapsed, syncedAt }
    elapsedTimer: 0,
    rootEl: null,
    headerEl: null,
    topoEl: null,
    topoSvg: null,
    topoMaster: null,
    topoNodesEl: null,
    topoObserver: null,
    topoRaf: 0,
    progressEl: null,
    bodyEl: null,
    emptyEl: null,
    renderedMode: "",
    renderedEmpty: null,
  };
  controllers.set(container, ctrl);
  return ctrl;
}

function stopElapsedTimer(ctrl) {
  if (ctrl.elapsedTimer) {
    clearInterval(ctrl.elapsedTimer);
    ctrl.elapsedTimer = 0;
  }
}

function syncElapsedTimer(ctrl) {
  const hasRunning = ctrl.rows.some((r) => r.status === "running");
  if (!hasRunning || !ctrl.container.isConnected) {
    stopElapsedTimer(ctrl);
    return;
  }
  if (ctrl.elapsedTimer) return;
  ctrl.elapsedTimer = setInterval(() => {
    if (!ctrl.container.isConnected || !ctrl.rows.some((r) => r.status === "running")) {
      stopElapsedTimer(ctrl);
      return;
    }
    const now = performance.now();
    for (const node of ctrl.container.querySelectorAll("[data-sa-elapsed]")) {
      const id = node.dataset.saId;
      const base = ctrl.elapsedBase.get(id);
      if (!base) continue;
      const sec = Math.max(0, base.serverElapsed + (now - base.syncedAt) / 1000);
      node.textContent = formatElapsed(sec);
    }
  }, 1000);
}

/** 内联调用追踪器：展开期间每 700ms 串行轮询一次，收起/卸载/切会话/完成后自动停。 */
function stopTrace(ctrl, childId, { remove = false } = {}) {
  const runner = ctrl.traces.get(childId);
  if (!runner) return;
  runner.active = false;
  if (runner.timer) {
    clearTimeout(runner.timer);
    runner.timer = 0;
  }
  if (remove) {
    runner.el.remove();
    ctrl.traces.delete(childId);
  }
}

function stopAllTraces(ctrl, { remove = true } = {}) {
  for (const id of [...ctrl.traces.keys()]) {
    stopTrace(ctrl, id, { remove });
  }
}

function stopTopoObserver(ctrl) {
  if (ctrl.topoObserver) {
    ctrl.topoObserver.disconnect();
    ctrl.topoObserver = null;
  }
  if (ctrl.topoRaf) {
    cancelAnimationFrame(ctrl.topoRaf);
    ctrl.topoRaf = 0;
  }
}

function createTraceRunner(ctrl, row) {
  const titleEl = h("span.sa-trace-title", {}, row.status === "running" ? "正在同步内部调用…" : "内部调用记录");
  const liveDot = h("span.sa-pulse.running.sa-trace-dot", { hidden: row.status !== "running", ariaHidden: "true" });
  const errorEl = h("div.sa-trace-error", { hidden: true });
  const logEl = h("div.sa-trace-log", {}, h("p.dim.sa-trace-empty", {}, "加载中…"));
  const zoomBtn = iconButton("maximize", "放大查看内部调用", (event) => {
    event.stopPropagation();
    openSubagentModal(row.id, ctrl.session);
  }, "sa-trace-btn");
  const closeBtn = iconButton("close", "收起详情", (event) => {
    event.stopPropagation();
    toggleExpand(ctrl, row.id, false);
  }, "sa-trace-btn");
  const el = h("div.sa-trace", { onclick: (event) => event.stopPropagation() },
    h("div.sa-trace-head", {}, liveDot, titleEl, h("span.spacer"), zoomBtn, closeBtn),
    errorEl,
    logEl);

  const runner = {
    child: row.id,
    session: ctrl.session,
    active: true,
    polling: false,
    timer: 0,
    seen: "",
    loadedOnce: false,
    running: row.status === "running",
    el,
    liveDot,
    titleEl,
    errorEl,
    logEl,
  };
  ctrl.traces.set(row.id, runner);
  pollTrace(ctrl, runner);
  return runner;
}

function ensureTracePolling(ctrl, row) {
  let runner = ctrl.traces.get(row.id);
  if (!runner || runner.session !== ctrl.session) {
    if (runner) stopTrace(ctrl, row.id, { remove: true });
    runner = createTraceRunner(ctrl, row);
    return runner;
  }
  runner.running = row.status === "running";
  runner.liveDot.hidden = !runner.running;
  if (!runner.active) {
    runner.active = true;
    pollTrace(ctrl, runner);
  } else if (runner.running && !runner.polling && !runner.timer) {
    pollTrace(ctrl, runner);
  }
  return runner;
}

async function pollTrace(ctrl, runner) {
  if (!runner.active || runner.polling) return;
  if (runner.session !== ctrl.session || runner.session !== (state.meta?.id ?? "")) {
    stopTrace(ctrl, runner.child);
    return;
  }
  if (!ctrl.container.isConnected) {
    stopTrace(ctrl, runner.child);
    return;
  }
  runner.polling = true;
  let keepPolling = runner.running;
  try {
    const result = await api.call("subagent", {
      session: runner.session,
      child: runner.child,
      seen: runner.seen,
    });
    if (!runner.active || runner.session !== ctrl.session || !ctrl.container.isConnected) return;
    runner.errorEl.hidden = true;
    runner.errorEl.textContent = "";
    if (result?.items) {
      const log = runner.logEl;
      const stick = !runner.seen || log.scrollHeight - log.scrollTop - log.clientHeight < 60;
      runner.seen = result.version ?? runner.seen;
      runner.loadedOnce = true;
      runner.titleEl.textContent = result.header || result.title || "内部调用";
      const load = (itemId) => api.call("item", { session: runner.session, child: runner.child, item: itemId });
      const opened = new Map(
        [...log.children]
          .filter((node) => $(".tool-details", node) && node.dataset?.item)
          .map((node) => [node.dataset.item, $(".tool-details", node)]),
      );
      if (result.items.length) {
        log.replaceChildren(...result.items.map((item) => {
          const node = itemNode(item, { load });
          node.dataset.item = item.id;
          if (opened.has(item.id) && !$(".tool-details", node)) node.append(opened.get(item.id));
          return node;
        }));
      } else {
        log.replaceChildren(h("p.dim.sa-trace-empty", {}, "暂无内部调用记录"));
      }
      if (stick) log.scrollTop = log.scrollHeight;
    } else if (!runner.loadedOnce) {
      runner.loadedOnce = true;
    }
    const serverRunning = Boolean(result?.running);
    runner.running = serverRunning || Boolean(ctrl.rows.find((r) => r.id === runner.child)?.status === "running");
    runner.liveDot.hidden = !runner.running;
    keepPolling = runner.running || !runner.loadedOnce;
  } catch (error) {
    if (!runner.active) return;
    runner.errorEl.hidden = false;
    runner.errorEl.textContent = error?.message || "读取内部调用失败";
    if (!runner.loadedOnce) {
      runner.logEl.replaceChildren(h("p.dim.sa-trace-empty", {}, "无法加载内部调用"));
    }
    keepPolling = runner.running;
  } finally {
    runner.polling = false;
  }
  if (runner.active && keepPolling && ctrl.container.isConnected && runner.session === ctrl.session) {
    runner.timer = setTimeout(() => {
      runner.timer = 0;
      pollTrace(ctrl, runner);
    }, TRACE_POLL_MS);
  }
}

/** 放大弹窗：宽屏查看完整子代理内部调用。 */
async function openSubagentModal(child, sessionOverride = "") {
  const session = sessionOverride || state.meta?.id || "";
  if (!session || !child) return;
  const header = h("p.dim.sa-modal-head", {}, "加载中…");
  const log = h("div.child-log");
  const box = modal("子代理内部调用", [header, log], { className: "wide", dismiss: true });
  let seen = "";
  let loadedOnce = false;
  while (box.open) {
    const result = await api.call("subagent", { session, child, seen }).catch((error) => ({ failed: error.message }));
    if (!box.open) break;
    if (result.failed) {
      header.textContent = result.failed;
    } else if (result.items) {
      const stick = !seen || log.scrollHeight - log.scrollTop - log.clientHeight < 60;
      seen = result.version ?? seen;
      loadedOnce = true;
      header.textContent = [result.title, result.header].filter(Boolean).join(" · ");
      const load = (item) => api.call("item", { session, child, item });
      const opened = new Map(
        [...log.children]
          .filter((node) => $(".tool-details", node) && node.dataset?.item)
          .map((node) => [node.dataset.item, $(".tool-details", node)]),
      );
      log.replaceChildren(...result.items.map((item) => {
        const node = itemNode(item, { load });
        node.dataset.item = item.id;
        if (opened.has(item.id) && !$(".tool-details", node)) node.append(opened.get(item.id));
        return node;
      }));
      if (stick) log.scrollTop = log.scrollHeight;
    }
    if (loadedOnce && !result.running && !result.failed) break;
    await new Promise((resolve) => setTimeout(resolve, MODAL_POLL_MS));
  }
}

function toggleExpand(ctrl, childId, force = null, { scroll = false } = {}) {
  const next = force === null ? !ctrl.expandedIds.has(childId) : Boolean(force);
  ctrl.selectedId = childId;
  if (next) {
    ctrl.expandedIds.add(childId);
  } else {
    ctrl.expandedIds.delete(childId);
    stopTrace(ctrl, childId, { remove: true });
  }
  const refs = ctrl.cardRefs.get(childId);
  const row = ctrl.rows.find((r) => r.id === childId);
  if (refs && row) {
    applyExpandState(ctrl, refs, row);
    if (scroll) {
      refs.root.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }
  updateTopoSelection(ctrl);
}

function applyExpandState(ctrl, refs, row) {
  const expanded = ctrl.expandedIds.has(row.id);
  const selected = ctrl.selectedId === row.id;
  refs.root.classList.toggle("is-expanded", expanded);
  refs.root.classList.toggle("is-selected", selected);
  refs.hit.setAttribute("aria-expanded", String(expanded));
  if (expanded) {
    const runner = ensureTracePolling(ctrl, row);
    if (runner.el.parentElement !== refs.root) {
      refs.root.append(runner.el);
    }
  } else {
    const runner = ctrl.traces.get(row.id);
    if (runner && runner.el.parentElement === refs.root) {
      runner.el.remove();
    }
  }
}

function buildStepsRow(row) {
  const trail = h("div.sa-steps-trail");
  if (row.recentTools.length) {
    row.recentTools.forEach((tool, idx) => {
      if (idx > 0) trail.append(h("span.sa-step-arrow", { ariaHidden: "true" }, "→"));
      const mark = tool.status === "running"
        ? h("span.sa-step-spin", { ariaHidden: "true" }, "⟳")
        : tool.status === "error" ? "✕" : "✓";
      const tip = tool.args ? `${tool.name} ${tool.args}` : tool.name;
      trail.append(h("span.sa-step." + tool.status, { title: tip }, mark, h("span.sa-step-name", {}, tool.name)));
    });
  }
  const metaParts = [];
  if (row.turnCount > 0) metaParts.push(`${row.turnCount} 轮`);
  if (row.toolCount > 0) metaParts.push(`${row.toolCount} 次工具`);
  if (row.model) metaParts.push(row.model);
  if (row.effort) metaParts.push(row.effort);
  const meta = h("div.sa-meta", {}, metaParts.join(" · "));
  const show = row.recentTools.length > 0 || metaParts.length > 0;
  return { el: h("div.sa-steps", { hidden: !show }, trail, meta), trail, meta };
}

function updateStepsRow(steps, row) {
  steps.trail.replaceChildren();
  if (row.recentTools.length) {
    row.recentTools.forEach((tool, idx) => {
      if (idx > 0) steps.trail.append(h("span.sa-step-arrow", { ariaHidden: "true" }, "→"));
      const mark = tool.status === "running"
        ? h("span.sa-step-spin", { ariaHidden: "true" }, "⟳")
        : tool.status === "error" ? "✕" : "✓";
      const tip = tool.args ? `${tool.name} ${tool.args}` : tool.name;
      steps.trail.append(h("span.sa-step." + tool.status, { title: tip }, mark, h("span.sa-step-name", {}, tool.name)));
    });
  }
  const metaParts = [];
  if (row.turnCount > 0) metaParts.push(`${row.turnCount} 轮`);
  if (row.toolCount > 0) metaParts.push(`${row.toolCount} 次工具`);
  if (row.model) metaParts.push(row.model);
  if (row.effort) metaParts.push(row.effort);
  steps.meta.textContent = metaParts.join(" · ");
  steps.el.hidden = row.recentTools.length === 0 && metaParts.length === 0;
}

function createCard(ctrl, row) {
  const statusEl = h("span.sa-card-status");
  const labelEl = h("span.sa-label");
  const roleEl = h("span.sa-pill.sa-role", { hidden: true });
  const wtEl = h("span.sa-pill.sa-wt", { hidden: true });
  const staleEl = h("span.sa-pill.sa-stale", { hidden: true }, "stale");
  const sigEl = h("span.sa-pill.sa-sig", { hidden: true });
  const swarmEl = h("span.sa-pill.sa-swarm-tag", { hidden: true }, "蜂群");
  const phaseEl = h("span.sa-phase");
  const elapsedEl = h("span.sa-elapsed");
  const tokensEl = h("span.sa-tokens", { hidden: true });
  const descEl = h("div.sa-desc", { hidden: true });
  const livePrefix = h("span.sa-live-prefix", { ariaHidden: "true" });
  const liveText = h("span.sa-live-text");
  const scanTrack = h("div.sa-scan-track", { hidden: true, ariaHidden: "true" }, h("span.sa-scan-beam"));
  const liveBar = h("div.sa-live-bar", {}, h("div.sa-live-line", {}, livePrefix, liveText), scanTrack);
  const steps = buildStepsRow(row);

  const hit = h("button.sa-card-hit", {
    type: "button",
    ariaExpanded: "false",
    onclick: () => toggleExpand(ctrl, row.id),
  },
  h("div.sa-card-top", {},
    h("div.sa-card-id", {}, statusEl, labelEl, roleEl, swarmEl, wtEl, staleEl, sigEl),
    h("div.sa-card-metrics", {}, phaseEl, elapsedEl, tokensEl)),
  descEl,
  liveBar,
  steps.el);

  const root = h("div.sa-card", { "data-sa-id": row.id }, hit);
  const refs = {
    kind: "card",
    root,
    hit,
    statusEl,
    labelEl,
    roleEl,
    wtEl,
    staleEl,
    sigEl,
    swarmEl,
    phaseEl,
    phaseKey: "",
    statusKey: "",
    elapsedEl,
    tokensEl,
    descEl,
    liveBar,
    livePrefix,
    liveText,
    scanTrack,
    steps,
  };
  updateCard(ctrl, refs, row);
  return refs;
}

function updateCard(ctrl, refs, row) {
  const grp = statusGroup(row.status);
  refs.root.className = `sa-card is-${row.status || "idle"}`;
  if (ctrl.expandedIds.has(row.id)) refs.root.classList.add("is-expanded");
  if (ctrl.selectedId === row.id) refs.root.classList.add("is-selected");

  const statusKey = row.status || "idle";
  if (refs.statusKey !== statusKey) {
    refs.statusKey = statusKey;
    refs.statusEl.replaceChildren(statusGlyph(row.status));
  }
  refs.labelEl.textContent = row.label;
  refs.roleEl.textContent = row.role;
  refs.roleEl.hidden = !row.role;
  refs.swarmEl.hidden = !(row.isSwarm && !row.label.startsWith("@"));
  if (row.worktree_id) {
    refs.wtEl.textContent = `wt:${shortWorktree(row.worktree_id)}`;
    refs.wtEl.title = row.worktree_state ? `Worktree ${row.worktree_id} (${row.worktree_state})` : `Worktree ${row.worktree_id}`;
    refs.wtEl.hidden = false;
  } else {
    refs.wtEl.hidden = true;
  }
  refs.staleEl.hidden = !row.stale;
  if (row.stale) {
    refs.staleEl.title = row.staleReason ? `假设可能已证伪：${row.staleReason}` : "假设可能已证伪";
  }
  if (row.signalsEmitted > 0 || row.signalsReceived > 0) {
    refs.sigEl.textContent = `↑${row.signalsEmitted} ↓${row.signalsReceived}`;
    refs.sigEl.title = `发射 ${row.signalsEmitted} 条信号，接收 ${row.signalsReceived} 条注入`;
    refs.sigEl.hidden = false;
  } else {
    refs.sigEl.hidden = true;
  }

  const phaseText = phaseTextOf(row);
  const phaseKey = `${row.phaseKind}|${phaseText}`;
  if (refs.phaseKey !== phaseKey) {
    refs.phaseKey = phaseKey;
    refs.phaseEl.className = `sa-phase is-${grp} kind-${row.phaseKind}`;
    refs.phaseEl.replaceChildren(phaseGlyph(row.phaseKind), h("span.sa-phase-text", {}, phaseText));
  }

  const sec = computeDisplayElapsed(ctrl, row);
  if (sec !== null) {
    refs.elapsedEl.hidden = false;
    refs.elapsedEl.textContent = formatElapsed(sec);
    if (row.status === "running") {
      refs.elapsedEl.dataset.saElapsed = "1";
      refs.elapsedEl.dataset.saId = row.id;
    } else {
      delete refs.elapsedEl.dataset.saElapsed;
      delete refs.elapsedEl.dataset.saId;
    }
  } else {
    refs.elapsedEl.hidden = true;
    delete refs.elapsedEl.dataset.saElapsed;
    delete refs.elapsedEl.dataset.saId;
  }

  if (row.tokens > 0) {
    refs.tokensEl.hidden = false;
    refs.tokensEl.textContent = formatTokens(row.tokens);
    refs.tokensEl.title = `${row.tokens} tokens`;
  } else {
    refs.tokensEl.hidden = true;
  }

  if (row.description) {
    refs.descEl.hidden = false;
    refs.descEl.textContent = row.description;
    refs.descEl.title = row.description;
  } else {
    refs.descEl.hidden = true;
  }

  const live = liveLineInfo(row);
  refs.liveBar.classList.toggle("is-error", live.isError);
  refs.liveBar.classList.toggle("is-running", row.status === "running");
  refs.livePrefix.textContent = live.prefix;
  refs.liveText.textContent = live.text;
  refs.liveText.title = live.text;
  refs.scanTrack.hidden = row.status !== "running";

  updateStepsRow(refs.steps, row);
  applyExpandState(ctrl, refs, row);
}

function createLane(ctrl, row) {
  const statusEl = h("span.sa-lane-status");
  const nameEl = h("span.sa-lane-name");
  const tagEl = h("span.sa-lane-tag", { hidden: true });
  const phaseEl = h("span.sa-phase.sa-lane-phase");
  const actionEl = h("span.sa-lane-action");
  const elapsedEl = h("span.sa-elapsed");
  const tokensEl = h("span.sa-tokens", { hidden: true });

  const hit = h("button.sa-lane-btn", {
    type: "button",
    ariaExpanded: "false",
    onclick: () => toggleExpand(ctrl, row.id),
  },
  h("div.sa-lane-cell.sa-col-name", {}, statusEl, nameEl, tagEl),
  h("div.sa-lane-cell.sa-col-phase", {}, phaseEl),
  h("div.sa-lane-cell.sa-col-action", {}, actionEl),
  h("div.sa-lane-cell.sa-col-metrics", {}, elapsedEl, tokensEl));

  const root = h("div.sa-lane", { "data-sa-id": row.id }, hit);
  const refs = {
    kind: "lane",
    root,
    hit,
    statusEl,
    statusKey: "",
    nameEl,
    tagEl,
    phaseEl,
    phaseKey: "",
    actionEl,
    elapsedEl,
    tokensEl,
  };
  updateLane(ctrl, refs, row);
  return refs;
}

function updateLane(ctrl, refs, row) {
  const grp = statusGroup(row.status);
  refs.root.className = `sa-lane is-${row.status || "idle"}`;
  if (ctrl.expandedIds.has(row.id)) refs.root.classList.add("is-expanded");
  if (ctrl.selectedId === row.id) refs.root.classList.add("is-selected");

  const statusKey = row.status || "idle";
  if (refs.statusKey !== statusKey) {
    refs.statusKey = statusKey;
    refs.statusEl.replaceChildren(statusGlyph(row.status));
  }
  refs.nameEl.textContent = row.label;
  refs.nameEl.title = row.description ? `${row.label} — ${row.description}` : row.label;
  const rawTag = row.role && row.role !== row.label ? row.role : (row.worktree_id ? `wt:${shortWorktree(row.worktree_id)}` : "");
  refs.tagEl.textContent = rawTag;
  refs.tagEl.hidden = !rawTag;

  const phaseText = phaseTextOf(row);
  const phaseKey = `${row.phaseKind}|${phaseText}`;
  if (refs.phaseKey !== phaseKey) {
    refs.phaseKey = phaseKey;
    refs.phaseEl.className = `sa-phase sa-lane-phase is-${grp} kind-${row.phaseKind}`;
    refs.phaseEl.replaceChildren(phaseGlyph(row.phaseKind), h("span.sa-phase-text", {}, phaseText));
  }

  const live = liveLineInfo(row);
  refs.actionEl.textContent = live.text;
  refs.actionEl.title = live.text;
  refs.actionEl.classList.toggle("is-error", live.isError);

  const sec = computeDisplayElapsed(ctrl, row);
  if (sec !== null) {
    refs.elapsedEl.hidden = false;
    refs.elapsedEl.textContent = formatElapsed(sec);
    if (row.status === "running") {
      refs.elapsedEl.dataset.saElapsed = "1";
      refs.elapsedEl.dataset.saId = row.id;
    } else {
      delete refs.elapsedEl.dataset.saElapsed;
      delete refs.elapsedEl.dataset.saId;
    }
  } else {
    refs.elapsedEl.hidden = true;
    delete refs.elapsedEl.dataset.saElapsed;
    delete refs.elapsedEl.dataset.saId;
  }

  if (row.tokens > 0) {
    refs.tokensEl.hidden = false;
    refs.tokensEl.textContent = formatTokens(row.tokens);
    refs.tokensEl.title = `${row.tokens} tokens`;
  } else {
    refs.tokensEl.hidden = true;
  }

  applyExpandState(ctrl, refs, row);
}

function renderHeader(ctrl) {
  const rows = ctrl.rows;
  const total = rows.length;
  const running = rows.filter((r) => r.status === "running").length;
  const completed = rows.filter((r) => r.status === "completed").length;
  const failed = rows.filter((r) => r.status === "failed" || r.status === "timeout" || r.status === "cancelled").length;
  const totalTokens = rows.reduce((sum, r) => sum + r.tokens, 0);

  const pillCls = running > 0 ? "is-running" : completed === total && total > 0 ? "is-done" : failed > 0 ? "is-error" : "";
  const summaryText = total === 0
    ? "0 个子代理"
    : running > 0
      ? `${running} 运行中 · 共 ${total}`
      : completed === total
        ? `共 ${total} 个已完成`
        : failed > 0
          ? `共 ${total} · ${failed} 异常`
          : `共 ${total} 个`;

  const summaryPill = h("span.sa-summary-pill" + (pillCls ? "." + pillCls : ""), {},
    running > 0 ? h("span.sa-pulse.running", { ariaHidden: "true" }) : null,
    h("span", {}, summaryText));
  const tokenBadge = totalTokens > 0
    ? h("span.sa-total-tokens", { title: `累计 ${totalTokens} tokens` }, `${formatTokens(totalTokens)} tok`)
    : null;

  const switcher = h("div.sa-mode-switch", { role: "tablist", ariaLabel: "子代理视图模式" },
    ...MODES.map(([id, label]) =>
      h("button.sa-mode-btn" + (ctrl.mode === id ? ".active" : ""), {
        type: "button",
        role: "tab",
        ariaSelected: String(ctrl.mode === id),
        onclick: () => switchMode(ctrl, id),
      }, label)));

  ctrl.headerEl.replaceChildren(
    h("div.sa-summary", {}, summaryPill, tokenBadge),
    switcher);
}

function renderProgress(ctrl) {
  const rows = ctrl.rows;
  const total = rows.length;
  if (!total) {
    ctrl.progressEl.hidden = true;
    return;
  }
  const completed = rows.filter((r) => r.status === "completed").length;
  const running = rows.filter((r) => r.status === "running").length;
  const errored = rows.filter((r) => r.status === "failed" || r.status === "timeout" || r.status === "cancelled").length;
  const pct = Math.round((completed / total) * 100);
  ctrl.progressEl.hidden = false;
  ctrl.progressEl.replaceChildren(
    h("div.sa-progress-head", {},
      h("span.sa-progress-label", {}, `完成进度 ${completed}/${total}`),
      h("span.sa-progress-pct", {}, `${pct}%`)),
    h("div.sa-progress-track", { role: "progressbar", ariaValueNow: String(completed), ariaValueMax: String(total) },
      completed > 0 ? h("span.sa-progress-seg.done", { style: `width:${(completed / total) * 100}%` }) : null,
      running > 0 ? h("span.sa-progress-seg.running", { style: `width:${(running / total) * 100}%` }) : null,
      errored > 0 ? h("span.sa-progress-seg.error", { style: `width:${(errored / total) * 100}%` }) : null));
}

function drawTopoLines(ctrl) {
  const topo = ctrl.topoEl;
  const svg = ctrl.topoSvg;
  const master = ctrl.topoMaster;
  const nodesEl = ctrl.topoNodesEl;
  if (!topo || !svg || !master || !nodesEl || topo.hidden || !topo.isConnected) return;
  const baseRect = topo.getBoundingClientRect();
  if (!baseRect.width || !baseRect.height) return;
  const masterRect = master.getBoundingClientRect();
  const x1 = masterRect.left + masterRect.width / 2 - baseRect.left;
  const y1 = masterRect.bottom - baseRect.top;

  svg.setAttribute("width", String(Math.ceil(baseRect.width)));
  svg.setAttribute("height", String(Math.ceil(baseRect.height)));
  svg.setAttribute("viewBox", `0 0 ${baseRect.width} ${baseRect.height}`);

  const paths = [];
  for (const pill of nodesEl.querySelectorAll(".sa-topo-node")) {
    const pRect = pill.getBoundingClientRect();
    const x2 = pRect.left + pRect.width / 2 - baseRect.left;
    const y2 = pRect.top - baseRect.top;
    if (y2 <= y1 + 2) continue;
    const midY = y1 + (y2 - y1) * 0.55;
    const st = pill.dataset.status || "";
    const cls = st === "running" ? "sa-flow-line active"
      : st === "completed" ? "sa-flow-line done"
      : (st === "failed" || st === "timeout" || st === "cancelled") ? "sa-flow-line error"
      : "sa-flow-line";
    paths.push(svgEl("path", {
      class: cls,
      d: `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${x1.toFixed(1)} ${midY.toFixed(1)}, ${x2.toFixed(1)} ${midY.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`,
    }));
  }
  svg.replaceChildren(...paths);
}

function scheduleTopoLines(ctrl) {
  if (ctrl.topoRaf) cancelAnimationFrame(ctrl.topoRaf);
  ctrl.topoRaf = requestAnimationFrame(() => {
    ctrl.topoRaf = 0;
    drawTopoLines(ctrl);
  });
}

function updateTopoSelection(ctrl) {
  if (!ctrl.topoNodesEl) return;
  for (const pill of ctrl.topoNodesEl.querySelectorAll(".sa-topo-node")) {
    const id = pill.dataset.saId;
    pill.classList.toggle("is-expanded", ctrl.expandedIds.has(id));
    pill.classList.toggle("is-selected", ctrl.selectedId === id);
  }
}

function renderTopo(ctrl) {
  const showTopo = (ctrl.mode === "hybrid" || ctrl.mode === "dsh") && ctrl.rows.length > 0;
  ctrl.topoEl.hidden = !showTopo;
  if (!showTopo) {
    stopTopoObserver(ctrl);
    return;
  }
  const hasRunning = ctrl.rows.some((r) => r.status === "running");
  ctrl.topoMaster.classList.toggle("is-running", hasRunning);
  const countNode = $(".sa-topo-master-count", ctrl.topoMaster);
  if (countNode) countNode.textContent = String(ctrl.rows.length);

  ctrl.topoNodesEl.replaceChildren(...ctrl.rows.map((row) => {
    const pill = h("button.sa-topo-node.is-" + (row.status || "idle"), {
      type: "button",
      "data-sa-id": row.id,
      "data-status": row.status || "",
      title: `${row.label}${row.description ? " · " + row.description : ""}\n点击定位并展开详情`,
      onclick: () => toggleExpand(ctrl, row.id, true, { scroll: true }),
    },
    statusGlyph(row.status),
    h("span.sa-topo-label", {}, row.label));
    if (ctrl.expandedIds.has(row.id)) pill.classList.add("is-expanded");
    if (ctrl.selectedId === row.id) pill.classList.add("is-selected");
    return pill;
  }));

  if (!ctrl.topoObserver && typeof ResizeObserver === "function") {
    ctrl.topoObserver = new ResizeObserver(() => scheduleTopoLines(ctrl));
    ctrl.topoObserver.observe(ctrl.topoEl);
  }
  scheduleTopoLines(ctrl);
}

function buildShell(ctrl) {
  ctrl.headerEl = h("div.sa-header");
  ctrl.topoSvg = svgEl("svg", { class: "sa-topo-svg", "aria-hidden": "true" });
  ctrl.topoMaster = h("div.sa-topo-master", {},
    h("span.sa-topo-master-dot", { ariaHidden: "true" }),
    h("span", {}, "主代理"),
    h("span.sa-topo-master-count", {}, "0"));
  ctrl.topoNodesEl = h("div.sa-topo-nodes");
  ctrl.topoEl = h("div.sa-topo", { hidden: true },
    ctrl.topoSvg,
    h("div.sa-topo-master-row", {}, ctrl.topoMaster),
    ctrl.topoNodesEl);
  ctrl.progressEl = h("div.sa-progress", { hidden: true });
  ctrl.bodyEl = h("div.sa-body");
  ctrl.emptyEl = h("div.sa-empty", { hidden: true },
    h("div.sa-empty-icon", { ariaHidden: "true" }, icon("agents")),
    h("div.sa-empty-title", {}, "还没有子代理"),
    h("p.sa-empty-hint", {}, "主代理委派子任务或使用 /swarm 时，实时进度与内部调用会显示在这里。"));
  ctrl.rootEl = h("div.sa-root", {},
    ctrl.headerEl,
    h("div.sa-scroll", {}, ctrl.topoEl, ctrl.progressEl, ctrl.bodyEl, ctrl.emptyEl));
  ctrl.container.replaceChildren(ctrl.rootEl);
}

function syncBody(ctrl) {
  const modeChanged = ctrl.renderedMode !== ctrl.mode;
  const isEmpty = ctrl.rows.length === 0;
  if (isEmpty) {
    ctrl.bodyEl.hidden = true;
    ctrl.emptyEl.hidden = false;
    ctrl.progressEl.hidden = true;
    ctrl.topoEl.hidden = true;
    stopTopoObserver(ctrl);
    ctrl.cardRefs.clear();
    ctrl.bodyEl.replaceChildren();
    ctrl.renderedMode = ctrl.mode;
    ctrl.renderedEmpty = true;
    return;
  }
  ctrl.bodyEl.hidden = false;
  ctrl.emptyEl.hidden = true;

  const targetKind = ctrl.mode === "dsh" ? "lane" : "card";
  if (modeChanged || ctrl.renderedEmpty === true) {
    // 切换模式时重建卡片/泳道外壳，但保留已展开的 runner.el 与轮询状态
    ctrl.cardRefs.clear();
    if (ctrl.mode === "dsh") {
      const table = h("div.sa-table", {},
        h("div.sa-table-head", {},
          h("span.sa-col-name", {}, "代理"),
          h("span.sa-col-phase", {}, "阶段"),
          h("span.sa-col-action", {}, "实时动作"),
          h("span.sa-col-metrics", {}, "耗时 / Tok")));
      const list = h("div.sa-lanes");
      table.append(list);
      ctrl.bodyEl.replaceChildren(table);
    } else {
      ctrl.bodyEl.replaceChildren(h("div.sa-cards"));
    }
    ctrl.renderedMode = ctrl.mode;
    ctrl.renderedEmpty = false;
  }

  const host = ctrl.mode === "dsh" ? $(".sa-lanes", ctrl.bodyEl) : $(".sa-cards", ctrl.bodyEl);
  if (!host) return;

  const nextIds = new Set(ctrl.rows.map((r) => r.id));
  for (const [id, refs] of [...ctrl.cardRefs.entries()]) {
    if (!nextIds.has(id)) {
      refs.root.remove();
      ctrl.cardRefs.delete(id);
    }
  }
  for (const [id] of [...ctrl.traces.entries()]) {
    if (!nextIds.has(id)) {
      stopTrace(ctrl, id, { remove: true });
      ctrl.expandedIds.delete(id);
    }
  }

  const orderedNodes = [];
  for (const row of ctrl.rows) {
    let refs = ctrl.cardRefs.get(row.id);
    if (!refs || refs.kind !== targetKind) {
      refs = targetKind === "lane" ? createLane(ctrl, row) : createCard(ctrl, row);
      ctrl.cardRefs.set(row.id, refs);
    } else if (targetKind === "lane") {
      updateLane(ctrl, refs, row);
    } else {
      updateCard(ctrl, refs, row);
    }
    orderedNodes.push(refs.root);
  }

  // 仅在顺序变化时重排 DOM，最大限度保留动画相位与焦点
  let needsReorder = host.children.length !== orderedNodes.length;
  if (!needsReorder) {
    for (let i = 0; i < orderedNodes.length; i++) {
      if (host.children[i] !== orderedNodes[i]) {
        needsReorder = true;
        break;
      }
    }
  }
  if (needsReorder) {
    orderedNodes.forEach((node, idx) => {
      if (host.children[idx] !== node) host.insertBefore(node, host.children[idx] ?? null);
    });
  }
}

function render(ctrl) {
  ctrl.rootEl.dataset.mode = ctrl.mode;
  renderHeader(ctrl);
  renderTopo(ctrl);
  if (ctrl.mode === "swarm") renderProgress(ctrl);
  else ctrl.progressEl.hidden = true;
  syncBody(ctrl);
  syncElapsedTimer(ctrl);
}

function switchMode(ctrl, nextMode) {
  if (!VALID_MODES.has(nextMode) || ctrl.mode === nextMode) return;
  ctrl.mode = store(STORE_MODE_KEY, nextMode);
  render(ctrl);
}

function findFocusRow(rows, target) {
  if (!target) return null;
  if (target.id) {
    const exact = rows.find((r) => r.id === target.id);
    if (exact) return exact;
  }
  if (target.label) {
    const matches = rows.filter((r) => r.label === target.label);
    return matches.find((r) => r.status === "running") ?? matches[0] ?? null;
  }
  return null;
}

function consumePendingFocus(ctrl) {
  const target = ctrl.pendingFocus;
  if (!target) return false;
  if (target.session && target.session !== ctrl.session) return false;
  const row = findFocusRow(ctrl.rows, target);
  if (!row) return false;
  ctrl.pendingFocus = null;
  toggleExpand(ctrl, row.id, true, { scroll: true });
  return true;
}

/** 按 id 或 label 选中、展开并滚动到对应子代理；数据未到达时先登记待定位目标。 */
export function focusSubagent(target, container) {
  if (!container || !target || (!target.id && !target.label)) return false;
  const ctrl = ensureController(container);
  const activeSession = state.meta?.id ?? "";
  const targetSession = String(target.session ?? activeSession);
  if (ctrl.session !== activeSession) {
    stopAllTraces(ctrl, { remove: true });
    ctrl.expandedIds.clear();
    ctrl.selectedId = "";
    ctrl.elapsedBase.clear();
    ctrl.cardRefs.clear();
    ctrl.rows = [];
    ctrl.session = activeSession;
  }
  ctrl.pendingFocus = {
    id: String(target.id ?? ""),
    label: String(target.label ?? ""),
    session: targetSession,
  };
  return consumePendingFocus(ctrl);
}

/**
 * 渲染重设计后的子代理实时可视化面板。
 * 保持键盘焦点、已展开的内部调用轮询、滚动位置与平滑计时。
 */
export function showSubagents(rows, container) {
  if (!container) return;
  const ctrl = ensureController(container);
  const hadFocus = container.contains(document.activeElement);
  const activeSession = state.meta?.id ?? "";

  if (ctrl.session !== activeSession) {
    stopAllTraces(ctrl, { remove: true });
    ctrl.expandedIds.clear();
    ctrl.selectedId = "";
    if (ctrl.pendingFocus?.session && ctrl.pendingFocus.session !== activeSession) {
      ctrl.pendingFocus = null;
    }
    ctrl.elapsedBase.clear();
    ctrl.cardRefs.clear();
    ctrl.session = activeSession;
  }

  const list = Array.isArray(rows) ? rows.map(normalizeRow) : [];
  ctrl.rows = list;

  const now = performance.now();
  const runningIds = new Set();
  for (const row of list) {
    if (row.status === "running" && row.elapsed !== null) {
      runningIds.add(row.id);
      ctrl.elapsedBase.set(row.id, { serverElapsed: row.elapsed, syncedAt: now });
    }
  }
  for (const id of [...ctrl.elapsedBase.keys()]) {
    if (!runningIds.has(id)) ctrl.elapsedBase.delete(id);
  }

  if (!ctrl.rootEl || ctrl.rootEl.parentElement !== container) {
    buildShell(ctrl);
  }

  render(ctrl);
  consumePendingFocus(ctrl);

  if (hadFocus && !container.contains(document.activeElement)) {
    container.focus({ preventScroll: true });
  }
}
