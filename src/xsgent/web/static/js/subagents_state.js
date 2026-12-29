// @ts-check
// 子代理行规范化、拓扑关系安全投影、选择保持、计时冻结与轮询代次守卫（0038 W2-B4：无 DOM/网络/计时器副作用）

export const MAX_RECENT_TOOLS = 6;

/** @type {Readonly<Record<string, string>>} */
export const STATUS_LABELS = Object.freeze({
  queued: "排队中",
  starting: "已派发",
  idle: "已完成·驻留",
  paused: "已暂停",
  blocked: "受阻",
  closed: "已关闭",
  pruned: "已止损",
  awaiting_review: "等待验收",
  pending_settlement: "待结算",
  running: "运行中",
  completed: "已完成",
  failed: "失败",
  timeout: "超时",
  cancelled: "已取消",
  unknown: "未知状态",
});

/** @type {Readonly<Record<string, string>>} */
export const PHASE_LABELS = Object.freeze({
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
});

export const KNOWN_PHASE_KINDS = new Set(Object.keys(PHASE_LABELS));

/**
 * @param {unknown} value
 * @returns {number | null}
 */
export function finiteOrNull(value) {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) && num >= 0 ? num : null;
}

/**
 * @param {unknown} value
 * @returns {number}
 */
export function countOrZero(value) {
  const num = Number(value);
  return Number.isFinite(num) && num > 0 ? Math.floor(num) : 0;
}

/**
 * 映射后端状态：已知状态原样保留；未知非空状态映射为 "unknown"（绝不因 running 消失推断为 completed/delivered）。
 * @param {unknown} raw
 * @returns {string}
 */
export function normalizeStatus(raw) {
  const val = String(raw ?? "").trim().toLowerCase();
  if (!val) return "";
  return Object.prototype.hasOwnProperty.call(STATUS_LABELS, val) ? val : "unknown";
}

/**
 * @param {string} status
 * @returns {"running" | "completed" | "error" | "idle"}
 */
export function statusGroup(status) {
  if (status === "running") return "running";
  if (status === "completed") return "completed";
  if (status === "failed" || status === "timeout" || status === "cancelled") return "error";
  return "idle";
}

/**
 * @param {string} raw
 * @param {string} status
 * @param {string} phase
 * @param {string} stateText
 * @param {string} detail
 * @returns {string}
 */
export function inferPhaseKind(raw, status, phase, stateText, detail) {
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
  return status === "unknown" ? "waiting" : "done";
}

/**
 * @param {unknown} list
 * @returns {Array<{ name: string, args: string, status: "running" | "error" | "success" }>}
 */
export function normalizeRecentTools(list) {
  if (!Array.isArray(list)) return [];
  /** @type {Array<{ name: string, args: string, status: "running" | "error" | "success" }>} */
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

/**
 * 防御性规整后端 _subagent_rows，忠实保留后端状态/工作树/pending_settlement/stale 事实。
 * @param {Record<string, any> | null | undefined} raw
 */
export function normalizeRow(raw) {
  const id = String(raw?.id ?? "");
  const rawStatus = String(raw?.status ?? "").trim();
  const status = normalizeStatus(rawStatus);
  const stateText =
    String(raw?.state ?? "") ||
    (status === "unknown" && rawStatus ? rawStatus : STATUS_LABELS[status]) ||
    "";
  const phase = String(raw?.phase ?? "");
  const detail = String(raw?.detail ?? "");
  const elapsed = finiteOrNull(raw?.elapsed);
  const duration = finiteOrNull(raw?.duration);
  const tokens = countOrZero(raw?.tokens);
  const label = String(raw?.label ?? "").trim() || (id ? id.slice(-8) : "subagent");
  return {
    id,
    parentId: String(raw?.parentId ?? raw?.parent_id ?? ""),
    depth: countOrZero(raw?.depth),
    status,
    rawStatus,
    state: stateText,
    label,
    displayName: String(raw?.displayName ?? "").trim(),
    modelLabel: String(raw?.modelLabel ?? "").trim(),
    spawnStep: countOrZero(raw?.spawnStep),
    receivedStep: countOrZero(raw?.receivedStep),
    runCount: countOrZero(raw?.runCount),
    receivedLaterRun: Boolean(raw?.receivedLaterRun),
    reviewerOf: String(raw?.reviewerOf ?? raw?.reviewer_of ?? ""),
    description: String(raw?.description ?? ""),
    role: String(raw?.role ?? ""),
    phase,
    phaseKind: inferPhaseKind(String(raw?.phaseKind ?? ""), status, phase, stateText, detail),
    detail,
    model: String(raw?.model ?? ""),
    effort: String(raw?.effort ?? ""),
    worktree_id: String(raw?.worktree_id ?? ""),
    worktree_state: String(raw?.worktree_state ?? ""),
    pendingSettlement: Boolean(raw?.pending_settlement ?? raw?.pendingSettlement ?? status === "pending_settlement"),
    task_id: String(raw?.task_id ?? ""),
    stale: Boolean(raw?.stale),
    staleReason: String(raw?.stale_reason ?? ""),
    signalsEmitted: countOrZero(raw?.signals_emitted),
    signalsReceived: countOrZero(raw?.signals_received),
    dependsOn: Array.isArray(raw?.depends_on)
      ? raw.depends_on.map(String).filter(Boolean)
      : (Array.isArray(raw?.dependsOn) ? raw.dependsOn.map(String).filter(Boolean) : []),
    handoffId: String(raw?.handoff_id ?? ""),
    recentSignals: Array.isArray(raw?.recent_signals) ? raw.recent_signals.slice() : [],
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

/**
 * 构造安全的拓扑关系投影：不修改原始依赖，标记孤儿父节点、缺失依赖与环，永不递归爆栈。
 * @param {Array<{ id: string, parentId?: string, reviewerOf?: string, dependsOn?: string[] }>} rows
 */
export function buildSubagentTopology(rows) {
  const list = Array.isArray(rows) ? rows : [];
  /** @type {Map<string, { id: string, parentId: string, reviewerOf: string, dependsOn: string[] }>} */
  const byId = new Map();
  for (const row of list) {
    if (!row || !row.id) continue;
    byId.set(row.id, {
      id: row.id,
      parentId: String(row.parentId || ""),
      reviewerOf: String(row.reviewerOf || ""),
      dependsOn: Array.isArray(row.dependsOn) ? row.dependsOn.map(String).filter(Boolean) : [],
    });
  }

  /** @type {Array<{ from: string, to: string, kind: "parent" | "reviewer" | "depends" }>} */
  const edges = [];
  /** @type {string[]} */
  const orphanIds = [];
  /** @type {Array<{ id: string, missingTarget: string, kind: "parent" | "reviewer" | "depends" }>} */
  const unknownLinks = [];
  /** @type {Set<string>} */
  const cycleNodeIds = new Set();

  for (const node of byId.values()) {
    if (node.parentId) {
      if (node.parentId === node.id) {
        cycleNodeIds.add(node.id);
      } else if (byId.has(node.parentId)) {
        edges.push({ from: node.parentId, to: node.id, kind: "parent" });
      } else {
        orphanIds.push(node.id);
        unknownLinks.push({ id: node.id, missingTarget: node.parentId, kind: "parent" });
      }
    }
    if (node.reviewerOf) {
      if (node.reviewerOf === node.id) {
        cycleNodeIds.add(node.id);
      } else if (byId.has(node.reviewerOf)) {
        edges.push({ from: node.reviewerOf, to: node.id, kind: "reviewer" });
      } else {
        unknownLinks.push({ id: node.id, missingTarget: node.reviewerOf, kind: "reviewer" });
      }
    }
    for (const dep of node.dependsOn) {
      if (dep === node.id) {
        cycleNodeIds.add(node.id);
      } else if (byId.has(dep)) {
        edges.push({ from: dep, to: node.id, kind: "depends" });
      } else {
        unknownLinks.push({ id: node.id, missingTarget: dep, kind: "depends" });
      }
    }
  }

  // 迭代式父链检测（防止任意长度环导致递归溢出）
  /** @type {Map<string, number>} */
  const depthById = new Map();
  for (const id of byId.keys()) {
    /** @type {Map<string, number>} */
    const visited = new Map();
    let cur = id;
    let depth = 0;
    while (cur && byId.has(cur)) {
      if (visited.has(cur)) {
        const start = visited.get(cur);
        for (const [v, pos] of visited) if (start !== undefined && pos >= start) cycleNodeIds.add(v);
        break;
      }
      visited.set(cur, depth);
      const parent = byId.get(cur)?.parentId || "";
      if (!parent || !byId.has(parent)) break;
      cur = parent;
      depth += 1;
    }
    depthById.set(id, depth);
  }

  return {
    nodeCount: byId.size,
    edges,
    orphanIds,
    unknownLinks,
    hasCycle: cycleNodeIds.size > 0,
    cycleNodeIds: [...cycleNodeIds],
    depthById,
  };
}

/**
 * 按 id 或 label 查找待定位行：id 精确命中；同 label 多行优先 running 再首个。
 * @template {{ id: string, label: string, status: string }} T
 * @param {T[]} rows
 * @param {{ id?: string, label?: string } | null | undefined} target
 * @returns {T | null}
 */
export function findFocusRow(rows, target) {
  if (!target || !Array.isArray(rows)) return null;
  if (target.id) {
    return rows.find((r) => r.id === target.id) ?? null;
  }
  if (target.label) {
    const matches = rows.filter((r) => r.label === target.label);
    return matches.find((r) => r.status === "running") ?? matches[0] ?? null;
  }
  return null;
}

/**
 * 根据当前会话与新行列表协调 selectedId 与 pendingFocus：
 * - 切换 session 后不匹配目标立即清除；
 * - 目标尚不存在时允许保留 pendingFocus；
 * - 已选 id 消失时自动清空 selectedId。
 * @param {Array<{ id: string, label: string, status: string }>} rows
 * @param {{ session: string, selectedId: string, pendingFocus: { id?: string, label?: string, session?: string } | null }} state
 * @returns {{ selectedId: string, pendingFocus: { id?: string, label?: string, session?: string } | null, focusedRowId: string | null }}
 */
export function reconcileSelection(rows, state) {
  let selectedId = state.selectedId || "";
  if (selectedId && !rows.some((r) => r.id === selectedId)) {
    selectedId = "";
  }
  let pendingFocus = state.pendingFocus;
  if (pendingFocus && pendingFocus.session && pendingFocus.session !== state.session) {
    pendingFocus = null;
  }
  /** @type {string | null} */
  let focusedRowId = null;
  if (pendingFocus) {
    const match = findFocusRow(rows, pendingFocus);
    if (match) {
      selectedId = match.id;
      focusedRowId = match.id;
      pendingFocus = null;
    }
  }
  return { selectedId, pendingFocus, focusedRowId };
}

/**
 * 同步运行中子代理的计时基点表；已完成/停止的条目立即移除，防止继续跳秒。
 * @param {Map<string, { serverElapsed: number, syncedAt: number }>} prevBase
 * @param {Array<{ id: string, status: string, elapsed: number | null }>} rows
 * @param {number} now
 * @returns {Map<string, { serverElapsed: number, syncedAt: number }>}
 */
export function syncElapsedBase(prevBase, rows, now) {
  /** @type {Map<string, { serverElapsed: number, syncedAt: number }>} */
  const next = new Map();
  for (const row of rows || []) {
    if (row.status === "running" && row.elapsed !== null) {
      next.set(row.id, { serverElapsed: row.elapsed, syncedAt: now });
    }
  }
  return next;
}

/**
 * 计算展示耗时（秒）：运行中用服务器基点 + 单调时钟增量；终态立即冻结在 duration ?? elapsed。
 * @param {Map<string, { serverElapsed: number, syncedAt: number }>} elapsedBase
 * @param {{ id: string, status: string, elapsed: number | null, duration: number | null }} row
 * @param {number} now
 * @returns {number | null}
 */
export function computeDisplayElapsed(elapsedBase, row, now) {
  if (row.status === "running") {
    const base = elapsedBase.get(row.id);
    if (base) {
      return Math.max(0, base.serverElapsed + (now - base.syncedAt) / 1000);
    }
    return row.elapsed;
  }
  return row.duration ?? row.elapsed;
}

/**
 * 轮询结果归属守卫：同时校验 active、session、controller epoch 与容器连接态，
 * 拦截 A->B->A 迟到 trace 或已卸载容器的更新。
 * @param {{
 *   active: boolean,
 *   runnerSession: string,
 *   runnerEpoch: number,
 *   ctrlSession: string,
 *   ctrlEpoch: number,
 *   isConnected: boolean,
 * }} ctx
 * @returns {boolean}
 */
export function shouldAcceptSubagentPoll(ctx) {
  if (!ctx.active || !ctx.isConnected) return false;
  if (!ctx.runnerSession || ctx.runnerSession !== ctx.ctrlSession) return false;
  if (ctx.runnerEpoch !== ctx.ctrlEpoch) return false;
  return true;
}
