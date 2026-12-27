// 指挥台和会话分支树共用一张代理详情卡。
import { renderSessionTree } from "./session_tree.js";
// 支持就地增量更新、实时计时、工具轨迹、内联展开内部调用轮询及放大弹窗查看。
import { api, state } from "./api.js";
import { itemNode } from "./chat.js";
import { modal } from "./dialogs.js";
import { $, formatElapsed, h, icon, iconButton, store, toast } from "./util.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const MODES = [
  ["dsh", "指挥台"],
  ["tree", "分支树"],
  ["worktrees", "工作树"],
];
const VALID_MODES = new Set(MODES.map(([id]) => id));
const STORE_MODE_KEY = "subagent-view-mode";
const TRACE_POLL_MS = 700;
const MODAL_POLL_MS = 500;
const MAX_RECENT_TOOLS = 6;
const STATUS_LABELS = {
  queued: "排队中", starting: "已派发", idle: "已完成·驻留", paused: "已暂停",
  blocked: "受阻", closed: "已关闭", pruned: "已止损", awaiting_review: "等待验收",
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
    displayName: String(raw?.displayName ?? "").trim(),
    modelLabel: String(raw?.modelLabel ?? "").trim(),
    spawnStep: countOrZero(raw?.spawnStep),
    receivedStep: countOrZero(raw?.receivedStep),
    runCount: countOrZero(raw?.runCount),
    receivedLaterRun: Boolean(raw?.receivedLaterRun),
    reviewerOf: String(raw?.reviewerOf ?? ""),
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
    dependsOn: Array.isArray(raw?.depends_on) ? raw.depends_on.map(String).filter(Boolean) : [],
    handoffId: String(raw?.handoff_id ?? ""),
    recentSignals: Array.isArray(raw?.recent_signals) ? raw.recent_signals : [],
    compositionCheck: raw?.composition_check && typeof raw.composition_check === "object" ? raw.composition_check : null,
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

function taskName(row) {
  return row.displayName || row.description || row.label;
}

function getSavedMode() {
  const saved = store(STORE_MODE_KEY);
  return VALID_MODES.has(saved) ? saved : "dsh";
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
    detail: null,
    selectedId: "",
    history: null,
    pendingFocus: null, // { id, label, session } — 支持数据到达前登记待定位目标
    traces: new Map(), // childId -> TraceRunner
    lanes: new Map(),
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
    treeEl: null,
    bodyEl: null,
    emptyEl: null,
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

  const el = h("div.sa-trace", { onclick: (event) => event.stopPropagation() },
    h("div.sa-trace-head", {}, liveDot, titleEl, h("span.spacer"), zoomBtn),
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
  while (box.open && state.meta?.id === session) {
    const result = await api.call("subagent", { session, child, seen }).catch((error) => ({ failed: error.message }));
    if (!box.open || state.meta?.id !== session) break;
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
  const trail = h("div.sa-steps-trail");
  const meta = h("div.sa-meta");
  const steps = { trail, meta, el: h("div.sa-steps", {}, trail, meta) };
  const modelEl = h("div.sa-model");
  const identityEl = h("div.sa-identity");
  const close = iconButton("close", "收起详情", () => selectAgent(ctrl, ""));
  const hit = h("button.sa-toggle-trace", { type: "button", onclick: () => {
    const current = ctrl.rows.find((r) => r.id === row.id);
    if (!current) return;
    if (ctrl.traces.has(row.id)) stopTrace(ctrl, row.id, { remove: true });
    else ensureTracePolling(ctrl, current);
    updateCard(ctrl, refs, current);
  }});
  const depsEl = h("span.sa-deps", { hidden: true });
  const compEl = h("span.sa-comp-badge", { hidden: true });
  const takeoverBtn = h("button.sa-takeover-btn", {
    type: "button",
    hidden: true,
    onclick: () => triggerBranchTakeover(ctrl, row),
  }, "一键接管");
  const signalsListEl = h("div.sa-signals", { hidden: true });
  const root = h("div.sa-card", { "data-sa-id": row.id },
    h("div.sa-card-content", {},
      h("div.sa-card-top", {}, h("div.sa-card-id", {}, statusEl, labelEl), close),
      modelEl, identityEl,
      h("div.sa-card-top", {}, roleEl, swarmEl, wtEl, depsEl, compEl, staleEl, sigEl, takeoverBtn,
        h("div.sa-card-metrics", {}, phaseEl, elapsedEl, tokensEl)),
      descEl, liveBar, signalsListEl, steps.el, hit));

  const refs = {
    id: row.id,
    identityEl,
    modelEl,
    root,
    hit,
    statusEl,
    labelEl,
    roleEl,
    wtEl,
    depsEl,
    compEl,
    takeoverBtn,
    signalsListEl,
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
  refs.root.classList.toggle("is-selected", ctrl.selectedId === row.id);

  const statusKey = row.status || "idle";
  if (refs.statusKey !== statusKey) {
    refs.statusKey = statusKey;
    refs.statusEl.replaceChildren(statusGlyph(row.status));
  }
  refs.labelEl.textContent = taskName(row);
  const model = row.modelLabel || "模型未记录";
  if (refs.modelEl.textContent !== model) refs.modelEl.textContent = model;
  refs.identityEl.textContent = [row.label, row.contextMode,
    row.reviewerOf && `验收 ${row.reviewerOf}`,
    row.historyRun && `第 ${row.historyRun} 次执行`,
    row.spawnStep ? `派发于第 ${row.spawnStep} 步` : "",
    row.receivedStep
      ? row.receivedLaterRun && row.runCount > 1 && !row.historyRun
        ? `第 ${row.runCount} 次执行回传于第 ${row.receivedStep} 步`
        : `回传于第 ${row.receivedStep} 步`
      : "回传未记录",
  ].filter(Boolean).join(" · ");
  refs.roleEl.textContent = row.role;
  refs.roleEl.hidden = !row.role;
  refs.swarmEl.hidden = !(row.isSwarm && !row.label.startsWith("@"));
  if (row.worktree_id) {
    const state = row.worktree_state === "applied" ? "已应用"
      : ["", "active", "committed", "creating"].includes(row.worktree_state) ? "改动尚未应用"
      : row.worktree_state === "discarded" ? "已丢弃"
      : row.worktree_state === "broken" ? "已损坏" : row.worktree_state;
    refs.wtEl.textContent = ["工作树", row.worktree_id, state].join(" · ");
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
  if (refs.depsEl) {
    refs.depsEl.hidden = !row.dependsOn.length;
    if (row.dependsOn.length) {
      refs.depsEl.textContent = `依赖：${row.dependsOn.join("、")}`;
    }
  }
  if (refs.compEl) {
    const cc = row.compositionCheck;
    if (cc && cc.status) {
      const ok = cc.status === "passed" || cc.ok === true;
      const skipped = cc.status === "skipped";
      refs.compEl.hidden = false;
      refs.compEl.className = `sa-comp-badge ${ok ? "is-ok" : skipped ? "is-skip" : "is-fail"}`;
      refs.compEl.textContent = ok ? "组合验证通过" : skipped ? "组合验证未配置" : "组合验证失败";
      refs.compEl.title = String(cc.summary || cc.reminder || cc.command || "");
    } else {
      refs.compEl.hidden = true;
    }
  }
  if (refs.takeoverBtn) {
    const canTakeover = Boolean(row.handoffId) && row.status !== "running";
    refs.takeoverBtn.hidden = !canTakeover;
    refs.takeoverBtn.title = row.handoffId ? `从交接清单 ${row.handoffId} 原子接管该分支` : "";
    refs.takeoverBtn.onclick = () => triggerBranchTakeover(ctrl, row);
  }
  if (refs.signalsListEl) {
    const sigs = row.recentSignals || [];
    refs.signalsListEl.hidden = !sigs.length;
    if (sigs.length) {
      refs.signalsListEl.replaceChildren(
        h("div.sa-signals-title", {}, `信号流明细（最近 ${sigs.length} 条）`),
        ...sigs.map((s) =>
          h("div.sa-signal-item", { className: `sa-signal-item is-${s.kind || s.type || "info"}` },
            h("span.sa-signal-kind", {}, s.kind || s.type || "signal"),
            h("span.sa-signal-text", {}, s.summary || (s.to ? `→ ${s.to}` : "已记录")),
          )
        )
      );
    } else {
      refs.signalsListEl.replaceChildren();
    }
  }

  const phaseText = phaseTextOf(row);
  const phaseKey = `${row.phaseKind}|${phaseText}`;
  if (refs.phaseKey !== phaseKey) {
    refs.phaseKey = phaseKey;
    refs.phaseEl.className = `sa-phase is-${grp} kind-${row.phaseKind}`;
    refs.phaseEl.replaceChildren(phaseGlyph(row.phaseKind), h("span.sa-phase-text", {}, phaseText));
  }
  refs.phaseEl.title = statusHint(row);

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

  if (row.description && row.description !== taskName(row)) {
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
  const expanded = ctrl.traces.has(row.id);
  refs.hit.setAttribute("aria-expanded", String(expanded));
  refs.hit.textContent = expanded ? "收起内部调用" : "展开内部调用";
  if (expanded) {
    const runner = ensureTracePolling(ctrl, row);
    if (runner.el.parentElement !== refs.root) refs.root.append(runner.el);
  }
}

function statusHint(row) {
  if (row.status === "idle") return "本轮已完成，保留上下文待复用；当前不在运行";
  if (row.status === "starting") return "已派发；尚未记录结束事件，不代表仍在运行";
  if (!row.status) return "日志未记录状态";
  return "";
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
    onclick: () => toggleAgent(ctrl, row.id),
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
  refs.root.classList.toggle("is-selected", ctrl.selectedId === row.id);

  const statusKey = row.status || "idle";
  if (refs.statusKey !== statusKey) {
    refs.statusKey = statusKey;
    refs.statusEl.replaceChildren(statusGlyph(row.status));
  }
  refs.nameEl.textContent = taskName(row);
  refs.nameEl.title = taskName(row);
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
  refs.phaseEl.title = statusHint(row);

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

  refs.hit.setAttribute("aria-expanded", String(ctrl.selectedId === row.id));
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

  ctrl.summary.replaceChildren(summaryPill, tokenBadge ?? "");
  ctrl.tabs.forEach((tab, index) => {
    const active = MODES[index][0] === ctrl.mode;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
  });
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
      class: cls + (pill.dataset.saId === ctrl.selectedId ? " is-selected" : ""),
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

function renderTopo(ctrl) {
  const showTopo = ctrl.mode === "dsh" && ctrl.rows.length > 0;
  ctrl.topoEl.hidden = !showTopo;
  if (!showTopo) {
    stopTopoObserver(ctrl);
    return;
  }
  const hasRunning = ctrl.rows.some((r) => r.status === "running");
  ctrl.topoMaster.classList.toggle("is-running", hasRunning);
  const countNode = $(".sa-topo-master-count", ctrl.topoMaster);
  if (countNode) countNode.textContent = String(ctrl.rows.length);

  if (!ctrl.topoObserver && typeof ResizeObserver === "function") {
    ctrl.topoObserver = new ResizeObserver(() => scheduleTopoLines(ctrl));
    ctrl.topoObserver.observe(ctrl.topoEl);
  }
  scheduleTopoLines(ctrl);
}

function buildShell(ctrl) {
  ctrl.summary = h("div.sa-summary");
  ctrl.tabs = MODES.map(([id, label]) => h("button.sa-mode-btn", {
    type: "button", role: "tab", onclick: () => switchMode(ctrl, id),
  }, label));
  ctrl.headerEl = h("div.sa-header", {}, ctrl.summary,
    h("div.sa-mode-switch", { role: "tablist", ariaLabel: "子代理视图模式" }, ...ctrl.tabs));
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
  ctrl.alertBar = h("div.sa-alerts", { hidden: true });
  ctrl.treeEl = h("div.sa-tree", { hidden: true });
  ctrl.wtEl = h("div.sa-wt-panel", { hidden: true });
  ctrl.emptyEl = h("div.sa-empty", { hidden: true },
    h("div.sa-empty-icon", { ariaHidden: "true" }, icon("agents")),
    h("div.sa-empty-title", {}, "还没有子代理"),
    h("p.sa-empty-hint", {}, "主代理委派子任务或使用 /swarm 时，实时进度与内部调用会显示在这里。"));
  ctrl.list = h("div.sa-lanes");
  ctrl.bodyEl = h("div.sa-table", {},
    h("div.sa-table-head", {},
      h("span.sa-col-name", {}, "代理"), h("span.sa-col-phase", {}, "阶段"),
      h("span.sa-col-action", {}, "实时动作"), h("span.sa-col-metrics", {}, "耗时 / Tok")),
    ctrl.list);
  ctrl.detailEl = h("div.sa-detail", { hidden: true });
  ctrl.rootEl = h("div.sa-root", { onkeydown: (event) => {
    if (event.key !== "Escape" || !ctrl.selectedId) return;
    event.stopPropagation();
    event.preventDefault();
    selectAgent(ctrl, "");
  }}, ctrl.headerEl, ctrl.alertBar,
  h("div.sa-scroll", {}, ctrl.topoEl, ctrl.bodyEl, ctrl.emptyEl, ctrl.treeEl, ctrl.wtEl), ctrl.detailEl);
  ctrl.container.replaceChildren(ctrl.rootEl);
}

function syncDesk(ctrl) {
  const hideDesk = ctrl.mode === "tree" || ctrl.mode === "worktrees";
  ctrl.bodyEl.hidden = hideDesk || !ctrl.rows.length;
  ctrl.emptyEl.hidden = hideDesk || !!ctrl.rows.length;
  const ids = new Set(ctrl.rows.map((row) => row.id));
  for (const [id, refs] of ctrl.lanes) {
    if (ids.has(id)) continue;
    refs.root.remove();
    refs.pill.remove();
    ctrl.lanes.delete(id);
  }
  if (hideDesk) return;
  ctrl.rows.forEach((row, index) => {
    let refs = ctrl.lanes.get(row.id);
    if (!refs) {
      refs = createLane(ctrl, row);
      refs.pill = h("button.sa-topo-node", {
        type: "button", onclick: () => toggleAgent(ctrl, row.id),
      });
      refs.pill.dataset.saId = row.id;
      ctrl.lanes.set(row.id, refs);
    } else {
      updateLane(ctrl, refs, row);
    }
    const pill = refs.pill;
    const selected = row.id === ctrl.selectedId;
    const name = taskName(row);
    if (pill.dataset.status !== row.status || pill.title !== name) {
      pill.title = name;
      pill.dataset.status = row.status;
      pill.className = `sa-topo-node is-${row.status || "idle"}`;
      pill.replaceChildren(statusGlyph(row.status), h("span.sa-topo-label", {}, name));
    }
    pill.classList.toggle("is-selected", selected);
    pill.setAttribute("aria-expanded", String(selected));
    for (const [host, node] of [[ctrl.topoNodesEl, pill], [ctrl.list, refs.root]]) {
      if (host.children[index] !== node) host.insertBefore(node, host.children[index] ?? null);
    }
  });
}

function syncDetail(ctrl) {
  const current = ctrl.rows.find((item) => item.id === ctrl.selectedId);
  if (!current) {
    ctrl.selectedId = "";
    ctrl.history = null;
  }
  const past = ctrl.history;
  const row = past ? {
    ...normalizeRow({ ...current, modelLabel: past.modelLabel, receivedStep: past.receivedStep,
      status: past.status, state: "", phase: "", phaseKind: "", lastOutput: past.summary,
      detail: "", error: "", elapsed: null, duration: null, tokens: 0, recentTools: [],
      turnCount: 0, toolCount: 0, worktree_state: past.worktreeState }),
    historyRun: past.run,
  } : current;
  if (ctrl.detail && (ctrl.detail.id !== ctrl.selectedId || ctrl.detail.history !== past)) {
    stopAllTraces(ctrl);
    ctrl.detailEl.replaceChildren();
    ctrl.detail = null;
  }
  ctrl.detailEl.hidden = !row;
  if (!row) return;
  if (!ctrl.detail) {
    ctrl.detail = createCard(ctrl, row);
    ctrl.detail.history = past;
    ctrl.detailEl.replaceChildren(ctrl.detail.root);
    ctrl.detailEl.scrollTop = 0;
  } else {
    updateCard(ctrl, ctrl.detail, row);
  }
}

export function refreshSubagentTree(container) {
  const ctrl = controllers.get(container);
  if (!ctrl?.treeEl || ctrl.mode !== "tree" || container.offsetParent === null ||
      !ctrl.session || ctrl.session !== state.meta?.id) return;
  return renderSessionTree(ctrl.treeEl, {
    session: ctrl.session,
    rows: ctrl.rows.map((row) => ({ ...row, title: taskName(row) })),
    selectedId: ctrl.selectedId,
    selectedRun: ctrl.history?.id,
    onSelect: (childId, history) => toggleAgent(ctrl, childId, history),
    onClear: () => selectAgent(ctrl, ""),
  });
}

async function triggerBranchTakeover(ctrl, row) {
  if (!ctrl.session) return;
  try {
    const res = await api.call("branch.takeover", {
      session: ctrl.session,
      handoffId: row.handoffId || "",
      worktreeId: row.worktree_id || "",
      childId: row.id || "",
    });
    if (res?.ok) {
      const note = res.deduplicated ? "（已去重，沿用既有接管记录）" : "";
      toast(`已接管 ${res.handoff_id} rev-${res.revision}，新运行 ${res.new_run_id}${note}`);
    } else {
      const reasons = Array.isArray(res?.reasons) ? res.reasons.join(", ") : (res?.message || "无法接管");
      toast(`接管未通过：${reasons}`, "warning");
    }
  } catch (err) {
    toast(err?.message || "分支接管失败", "error");
  }
}

async function unfreezeCurrentSession(ctrl) {
  if (!ctrl.session) return;
  try {
    const resp = await fetch(`/api/sessions/${encodeURIComponent(ctrl.session)}/unfreeze`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (resp.ok) toast("会话已恢复执行");
  } catch (err) {
    toast(err?.message || "恢复失败", "error");
  }
}

function renderAlerts(ctrl) {
  if (!ctrl.alertBar) return;
  const items = [];
  if (state.meta?.id === ctrl.session && state.meta?.frozen) {
    items.push(h("div.sa-alert-item.is-frozen", {},
      h("span", {}, "会话已暂停（主代理与子代理循环已挂起）"),
      h("button.small", { type: "button", onclick: () => unfreezeCurrentSession(ctrl) }, "恢复执行"),
    ));
  }
  for (const row of ctrl.rows) {
    if (row.handoffId && row.status !== "running") {
      items.push(h("div.sa-alert-item.is-handoff", {},
        h("span", {}, `${taskName(row)} 已生成交接清单 ${row.handoffId}`),
        h("button.small", { type: "button", onclick: () => triggerBranchTakeover(ctrl, row) }, "一键接管"),
      ));
    }
    if (row.compositionCheck && row.compositionCheck.ok === false) {
      items.push(h("div.sa-alert-item.is-fail", {},
        h("span", {}, `${taskName(row)} 合入后组合验证失败`),
        h("button.small", { type: "button", onclick: () => selectAgent(ctrl, row.id) }, "查看详情"),
      ));
    }
    const blockerSig = (row.recentSignals || []).find((s) => s.kind === "blocker" || s.kind === "falsified");
    if (blockerSig) {
      items.push(h("div.sa-alert-item.is-warn", {},
        h("span", {}, `${taskName(row)} 发出 ${blockerSig.kind} 信号：${blockerSig.summary || ""}`),
        h("button.small", { type: "button", onclick: () => selectAgent(ctrl, row.id) }, "查看信号"),
      ));
    }
  }
  ctrl.alertBar.hidden = !items.length;
  ctrl.alertBar.replaceChildren(...items);
}

export async function refreshWorktreesPanel(container) {
  const ctrl = controllers.get(container);
  if (!ctrl?.wtEl || ctrl.mode !== "worktrees" || !ctrl.session) return;
  const session = ctrl.session;
  ctrl.wtEl.replaceChildren(h("div.sa-wt-loading", {}, "正在读取工作树状态…"));
  try {
    const tree = await api.call("worktree.tree", { session, includeAll: true });
    if (ctrl.session !== session || ctrl.mode !== "worktrees") return;
    if (!tree?.available) {
      ctrl.wtEl.replaceChildren(
        h("div.sa-empty", {},
          h("div.sa-empty-title", {}, "工作树视图不可用"),
          h("p.sa-empty-hint", {}, tree?.message || "当前工作区不是本地 Git 仓库或暂不支持 worktree。"),
        )
      );
      return;
    }
    const branches = Array.isArray(tree.branches) ? tree.branches : [];
    const pruneCount = Number(tree.pruneCandidates || 0);
    const pruneBtn = h("button.sa-wt-prune-btn", {
      type: "button",
      disabled: pruneCount === 0,
      onclick: async () => {
        try {
          const res = await api.call("worktree", { session, action: "prune", dryRun: false });
          const actions = Array.isArray(res?.data?.actions) ? res.data.actions.length : 0;
          toast(actions > 0 ? `已清理 ${actions} 项冗余工作树与失联记录` : "工作区已干净，没有需要清理的工作树");
          refreshWorktreesPanel(container);
        } catch (err) {
          toast(err?.message || "清理工作树失败", "error");
        }
      },
    }, pruneCount > 0 ? `一键清理冗余 (${pruneCount})` : "工作区已干净");
    const refreshBtn = h("button.small", {
      type: "button",
      onclick: () => refreshWorktreesPanel(container),
    }, "刷新");
    const toolbar = h("div.sa-wt-toolbar", {},
      h("span.sa-wt-meta", {}, `共 ${branches.length} 个工作树 · 主分支 ${tree.main?.ref || "HEAD"}`),
      h("span.spacer"),
      refreshBtn,
      pruneBtn,
    );
    if (!branches.length) {
      ctrl.wtEl.replaceChildren(
        toolbar,
        h("div.sa-empty", {},
          h("div.sa-empty-title", {}, "没有残留工作树"),
          h("p.sa-empty-hint", {}, "子代理创建独立 worktree 后会显示在这里，支持查看合入验证状态与一键清理。"),
        )
      );
      return;
    }
    const list = h("div.sa-wt-list", {}, ...branches.map((b) => {
      const cc = b.compositionCheck;
      const compBadge = cc && cc.status
        ? h("span", {
            className: `sa-comp-badge ${cc.status === "passed" || cc.ok === true ? "is-ok" : cc.status === "skipped" ? "is-skip" : "is-fail"}`,
            title: String(cc.summary || cc.reminder || cc.command || ""),
          }, cc.status === "passed" || cc.ok === true ? "组合验证通过" : cc.status === "skipped" ? "未配置组合验证" : "组合验证失败")
        : null;
      const canRm = b.state !== "active";
      const rmBtn = canRm
        ? h("button.small.danger", {
            type: "button",
            onclick: async () => {
              try {
                await api.call("worktree", {
                  session,
                  action: "rm",
                  worktreeId: b.worktreeId,
                  force: b.state === "broken" || b.state === "discarded",
                });
                toast(`已删除工作树 ${b.worktreeId}`);
                refreshWorktreesPanel(container);
              } catch (err) {
                toast(err?.message || "删除工作树失败", "error");
              }
            },
          }, "删除")
        : null;
      return h("div.sa-wt-card", { className: `sa-wt-card is-${b.state}` },
        h("div.sa-wt-card-head", {},
          h("strong", {}, b.label || b.worktreeId),
          h("span.sa-wt-state", {}, b.state),
          compBadge,
          h("span.spacer"),
          rmBtn,
        ),
        h("div.sa-wt-card-sub", {},
          `${b.worktreeId} · ${b.branch || ""}${b.changedFiles ? ` · ${b.changedFiles} 文件 (+${b.linesAdded}/-${b.linesDeleted})` : ""}${b.dirty ? " · 有未提交改动" : ""}`
        ),
      );
    }));
    ctrl.wtEl.replaceChildren(toolbar, list);
  } catch (err) {
    ctrl.wtEl.replaceChildren(h("div.sa-empty", {}, h("p.sa-empty-hint", {}, err?.message || "读取工作树失败")));
  }
}

function render(ctrl) {
  ctrl.rootEl.dataset.mode = ctrl.mode;
  ctrl.treeEl.hidden = ctrl.mode !== "tree";
  ctrl.wtEl.hidden = ctrl.mode !== "worktrees";
  syncDetail(ctrl);
  renderHeader(ctrl);
  renderAlerts(ctrl);
  syncDesk(ctrl);
  renderTopo(ctrl);
  refreshSubagentTree(ctrl.container);
  if (ctrl.mode === "worktrees") refreshWorktreesPanel(ctrl.container);
  syncElapsedTimer(ctrl);
}

function selectAgent(ctrl, id, history = null) {
  ctrl.pendingFocus = null;
  if (ctrl.selectedId === id && ctrl.history?.id === history?.id) return;
  ctrl.selectedId = id;
  ctrl.history = history;
  render(ctrl);
}

function toggleAgent(ctrl, id, history = null) {
  if (ctrl.selectedId === id && ctrl.history?.id === history?.id) selectAgent(ctrl, "");
  else selectAgent(ctrl, id, history);
}

function switchMode(ctrl, mode) {
  if (ctrl.mode === mode) return;
  if (ctrl.mode === "tree") {
    renderSessionTree(ctrl.treeEl, null);
    ctrl.history = null;
  }
  ctrl.mode = store(STORE_MODE_KEY, mode);
  render(ctrl);
  if (mode === "dsh") ctrl.lanes.get(ctrl.selectedId)?.root.scrollIntoView({ block: "nearest" });
}

function syncSession(ctrl, session) {
  if (ctrl.session === session) return;
  if (ctrl.treeEl) renderSessionTree(ctrl.treeEl, null);
  stopAllTraces(ctrl);
  stopElapsedTimer(ctrl);
  stopTopoObserver(ctrl);
  ctrl.elapsedBase.clear();
  ctrl.lanes.clear();
  ctrl.detail = null;
  ctrl.history = null;
  ctrl.selectedId = "";
  ctrl.rows = [];
  ctrl.session = session;
  if (ctrl.pendingFocus?.session !== session) ctrl.pendingFocus = null;
  if (ctrl.rootEl) buildShell(ctrl);
}

function findFocusRow(rows, target) {
  if (!target) return null;
  if (target.id) {
    return rows.find((r) => r.id === target.id);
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
  selectAgent(ctrl, row.id);
  if (ctrl.mode === "dsh") ctrl.lanes.get(row.id)?.root.scrollIntoView({ block: "nearest" });
  ctrl.detailEl.scrollTop = 0;
  return true;
}

/** 按 id 或 label 选中、展开并滚动到对应子代理；数据未到达时先登记待定位目标。 */
export function focusSubagent(target, container) {
  if (!container || !target || (!target.id && !target.label)) return false;
  const ctrl = ensureController(container);
  const activeSession = state.meta?.id ?? "";
  const targetSession = String(target.session ?? activeSession);
  syncSession(ctrl, activeSession);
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

  syncSession(ctrl, activeSession);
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
