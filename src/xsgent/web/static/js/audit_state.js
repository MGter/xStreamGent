// @ts-check
// 审计查询身份归属、单飞请求注册表与纯展示模型（0038 W2-B3：无 DOM/网络/计时器副作用）

/**
 * @typedef {"model" | "harness" | "user"} AuditPillar
 * @typedef {{
 *   panelInstance: number,
 *   requestSeq: number,
 *   pillar: string,
 *   scope: string,
 *   resolvedSessionId: string,
 *   redact: string,
 *   archetype: string,
 *   compareKey: string,
 *   queryKey: string,
 * }} AuditQueryIdentity
 * @typedef {{
 *   panelInstance: number,
 *   activeRequestSeq: number,
 *   disposed: boolean,
 *   activeQuery: AuditQueryIdentity | null,
 *   singleKey: string,
 *   multiKey: string,
 *   tracesKey: string,
 *   choicesKey: string,
 * }} AuditQueryTracker
 */

/**
 * 创建按 URL 键去重的单飞异步注册表：
 * - 相同键并发共享同一在途 Promise；
 * - 完成或失败均只清理同一 Promise 引用，支持失败后立即重试；
 * - 显式消费清理链，绝不产生未处理的 unhandledRejection。
 */
export function createInflightFetchRegistry() {
  /** @type {Map<string, Promise<unknown>>} */
  const inflight = new Map();
  return {
    /**
     * @template T
     * @param {string} key
     * @param {() => Promise<T>} factory
     * @returns {Promise<T>}
     */
    run(key, factory) {
      const existing = inflight.get(key);
      if (existing) return /** @type {Promise<T>} */ (existing);
      let promise;
      try {
        promise = Promise.resolve(factory());
      } catch (err) {
        promise = Promise.reject(err);
      }
      inflight.set(key, promise);
      const cleanup = () => {
        if (inflight.get(key) === promise) inflight.delete(key);
      };
      promise.then(cleanup, cleanup);
      return promise;
    },
    /** @param {string} key */
    has(key) {
      return inflight.has(key);
    },
    get size() {
      return inflight.size;
    },
  };
}

/**
 * 规范化查询键（不跨 session、脱敏档位、pillar、scope、archetype 或 compare 共享）。
 * @param {{
 *   pillar: string,
 *   scope: string,
 *   resolvedSessionId: string,
 *   redact: string,
 *   archetype: string,
 *   compareKey?: string,
 * }} params
 * @returns {string}
 */
export function buildAuditQueryKey(params) {
  return JSON.stringify([
    String(params.pillar || "model"),
    String(params.scope || "session"),
    String(params.resolvedSessionId || ""),
    String(params.redact || "standard"),
    String(params.archetype || ""),
    String(params.compareKey || ""),
  ]);
}

/**
 * 创建审计面板查询代次与归属追踪器。
 * @param {number} panelInstance
 * @returns {AuditQueryTracker}
 */
export function createAuditQueryTracker(panelInstance) {
  return {
    panelInstance,
    activeRequestSeq: 0,
    disposed: false,
    activeQuery: null,
    singleKey: "",
    multiKey: "",
    tracesKey: "",
    choicesKey: "",
  };
}

/**
 * 在发起刷新前捕获不可变查询身份，并使旧请求失效。
 * @param {AuditQueryTracker} tracker
 * @param {{
 *   pillar: string,
 *   scope: string,
 *   resolvedSessionId: string,
 *   redact: string,
 *   archetype: string,
 *   compareKey?: string,
 * }} params
 * @returns {{ tracker: AuditQueryTracker, identity: AuditQueryIdentity, invalidateSlots: { single: boolean, multi: boolean, traces: boolean, choices: boolean } }}
 */
export function beginAuditQuery(tracker, params) {
  const requestSeq = tracker.activeRequestSeq + 1;
  const queryKey = buildAuditQueryKey(params);
  /** @type {AuditQueryIdentity} */
  const identity = Object.freeze({
    panelInstance: tracker.panelInstance,
    requestSeq,
    pillar: String(params.pillar || "model"),
    scope: String(params.scope || "session"),
    resolvedSessionId: String(params.resolvedSessionId || ""),
    redact: String(params.redact || "standard"),
    archetype: String(params.archetype || ""),
    compareKey: String(params.compareKey || ""),
    queryKey,
  });

  const invalidateSlots = {
    single: identity.pillar === "model" && identity.scope === "session" && tracker.singleKey !== queryKey,
    multi: identity.pillar === "model" && identity.scope !== "session" && tracker.multiKey !== queryKey,
    traces: identity.pillar === "harness" && tracker.tracesKey !== queryKey,
    choices: identity.pillar === "user" && tracker.choicesKey !== queryKey,
  };

  /** @type {AuditQueryTracker} */
  const nextTracker = {
    ...tracker,
    activeRequestSeq: requestSeq,
    activeQuery: identity,
    singleKey: invalidateSlots.single ? "" : tracker.singleKey,
    multiKey: invalidateSlots.multi ? "" : tracker.multiKey,
    tracesKey: invalidateSlots.traces ? "" : tracker.tracesKey,
    choicesKey: invalidateSlots.choices ? "" : tracker.choicesKey,
  };

  return { tracker: nextTracker, identity, invalidateSlots };
}

/**
 * 校验异步返回（成功或错误）是否仍属于当前活跃查询身份。
 * @param {AuditQueryTracker} tracker
 * @param {AuditQueryIdentity | null | undefined} identity
 * @returns {boolean}
 */
export function shouldAcceptAuditResult(tracker, identity) {
  if (!identity || tracker.disposed) return false;
  if (tracker.panelInstance !== identity.panelInstance) return false;
  if (tracker.activeRequestSeq !== identity.requestSeq) return false;
  return tracker.activeQuery?.queryKey === identity.queryKey;
}

/**
 * 记录已验证归属的数据槽位键，防止严格脱敏复用标准缓存。
 * @param {AuditQueryTracker} tracker
 * @param {AuditQueryIdentity} identity
 * @returns {AuditQueryTracker}
 */
export function commitAuditSlotKey(tracker, identity) {
  if (identity.pillar === "model") {
    if (identity.scope === "session") return { ...tracker, singleKey: identity.queryKey };
    return { ...tracker, multiKey: identity.queryKey };
  }
  if (identity.pillar === "harness") return { ...tracker, tracesKey: identity.queryKey };
  return { ...tracker, choicesKey: identity.queryKey };
}

/**
 * 面板卸载/切换时使全部在途请求失效。
 * @param {AuditQueryTracker} tracker
 * @returns {AuditQueryTracker}
 */
export function disposeAuditQueryTracker(tracker) {
  return {
    ...tracker,
    disposed: true,
    activeRequestSeq: tracker.activeRequestSeq + 1,
    activeQuery: null,
  };
}

/**
 * 安全判断有限数值（有效 0 返回 true；null/undefined/NaN/Infinity 返回 false）。
 * @param {unknown} v
 * @returns {v is number}
 */
function isFiniteNum(v) {
  return typeof v === "number" && Number.isFinite(v);
}

/**
 * 格式化毫秒耗时：有效 0 返回 "0ms"，null/undefined/NaN/Infinity 返回 "—"。
 * @param {unknown} v
 * @returns {string}
 */
export function fmtMs(v) {
  if (!isFiniteNum(v)) return "—";
  const s = v / 1000;
  if (s < 1) return `${Math.round(v)}ms`;
  if (s < 60) return `${s.toFixed(1)}s`;
  return `${Math.floor(s / 60)}m${String(Math.round(s % 60)).padStart(2, "0")}s`;
}

/**
 * 格式化百分比比率：有效 0 返回 "0.0%"，非有限值返回 "—"。
 * @param {unknown} ratio
 * @returns {string}
 */
export function fmtPct(ratio) {
  return isFiniteNum(ratio) ? `${(ratio * 100).toFixed(1)}%` : "—";
}

/**
 * 格式化 Cohort 指标值：保留 0 的真实展示，非有限或空值返回 "—"。
 * @param {unknown} val
 * @param {string} unit
 * @returns {string}
 */
export function fmtCohortVal(val, unit) {
  if (!isFiniteNum(val)) return "—";
  if (unit === "pct") return `${(val * 100).toFixed(1)}%`;
  if (unit === "ms") return fmtMs(val);
  if (unit === "tok") return Number(val).toLocaleString("en-US");
  if (unit === "ratio") return `${Number(val).toFixed(2)}×`;
  if (unit === "int") return String(Math.round(val));
  if (unit === "score") return Number(val).toFixed(1);
  return Number(val).toFixed(2);
}

/**
 * 格式化 Cohort 变化量：有效 0 不加正号，非有限或空值返回 "—"。
 * @param {{ delta?: unknown, unit?: string } | null | undefined} item
 * @returns {string}
 */
export function fmtCohortDelta(item) {
  if (!item || !isFiniteNum(item.delta)) return "—";
  const d = item.delta;
  const sign = d > 0 ? "+" : "";
  if (item.unit === "pct") return `${sign}${(d * 100).toFixed(1)}pp`;
  if (item.unit === "ms") return `${sign}${(d / 1000).toFixed(1)}s`;
  if (item.unit === "tok") return `${sign}${Math.round(d).toLocaleString("en-US")}`;
  if (item.unit === "ratio") return `${sign}${d.toFixed(2)}×`;
  if (item.unit === "int") return `${sign}${Math.round(d)}`;
  return `${sign}${d.toFixed(2)}`;
}

// 跨会话 RSI 6 维调优诊断六边形：全部采用固定工程刻度，方便跨时间窗口纵向验收优化效果。
export const RADAR_AXES = Object.freeze([
  { key: "call_accuracy", label: "调用精准度", kind: "pct", floor: 0.90, ceil: 1.00, desc: "剔除白名单探测非零与审批/沙箱拦截后的硬错率（刻度 90%–100%）", advice: "工具参数/路径/编辑或命令语法有硬错，建议优化工具描述与报错引导" },
  { key: "step_efficiency", label: "步骤有效率", kind: "pct", floor: 0.70, ceil: 1.00, desc: "非纯 todo_write/记账空转步占比（刻度 70%–100%）", advice: "纯记账/todo 空转步偏多，建议约束 todo_write 与业务工具同批发出" },
  { key: "batch", label: "批量吞吐", kind: "per_step", floor: 1.00, ceil: 3.00, desc: "单次决策平均发起工具数（刻度 1.0–3.0/步）", advice: "单步工具数偏低，可强化只读合批提示或放宽只读并发白名单" },
  { key: "thinking_restraint", label: "思考克制度", kind: "pct", floor: 0.00, ceil: 1.00, desc: "非思考输出 Token 占比（刻度 0%–100%，越低说明思考链越重）", advice: "思考 Token 占比偏高，可下调 reasoning_effort 或按场景开关思考" },
  { key: "read_restraint", label: "取证克制度", kind: "pct", floor: 0.00, ceil: 1.00, desc: "read_file 指定行号或区间的比例（刻度 0%–100%）", advice: "整文件读取偏多，可强化 read_file 分段读取约束并控制单次输出" },
  { key: "instruction_following", label: "指令遵循", kind: "pct", floor: 0.70, ceil: 1.00, desc: "不绕开内置专用工具与已暴露未加载 skill 的比例（刻度 70%–100%）", advice: "存在绕开专用工具或已暴露 skill 直接走 run_command 的情况，建议强化工具路由提示" },
]);

/**
 * 提取 6 维雷达原始分子/分母/比率（零分母返回 null，绝不伪装为 0 或 1）。
 * @param {Record<string, any> | null | undefined} detail
 * @returns {Record<string, [number, number, number | null]>}
 */
export function extractRadarRaw(detail) {
  const beh = detail?.behavior || detail || {};
  const validCalls = Number(beh.valid_tool_calls || 0);
  const hardErr = Number(beh.hard_call_errors || 0);
  const execN = Number(beh.executed_tools || 0);
  const toolErr = Number(beh.tool_errors || 0);
  const accDen = validCalls > 0 ? validCalls : execN;
  const accErr = validCalls > 0 ? hardErr : toolErr;

  const tr = Number(beh.tool_requests || 0);
  const metaOnly = Number(beh.meta_only_requests ?? beh.todo_only_requests ?? 0);
  const emitted = Number(beh.emitted_tools || 0);
  const compTok = Number(beh.completion_tokens || detail?.completion_tokens || 0);
  const reasTok = Number(beh.reasoning_tokens || detail?.reasoning_tokens || 0);
  const reads = Number(beh.read_calls || 0);
  const ranged = Number(beh.read_ranged_calls || 0);
  const compChecks = Number(beh.compliance_checks || 0);
  const bypassTotal = Number(beh.tool_bypass_count || 0) + Number(beh.skill_bypass_count || 0);

  return {
    call_accuracy: [Math.max(accDen - accErr, 0), accDen, accDen > 0 ? Math.max(accDen - accErr, 0) / accDen : null],
    step_efficiency: [Math.max(tr - metaOnly, 0), tr, tr > 0 ? Math.max(tr - metaOnly, 0) / tr : null],
    batch: [emitted, tr, tr > 0 ? emitted / tr : null],
    thinking_restraint: [Math.max(compTok - reasTok, 0), compTok, compTok > 0 ? Math.max(compTok - reasTok, 0) / compTok : null],
    read_restraint: [ranged, reads, reads > 0 ? ranged / reads : null],
    instruction_following: [Math.max(compChecks - bypassTotal, 0), compChecks, compChecks > 0 ? Math.max(compChecks - bypassTotal, 0) / compChecks : null],
  };
}

/**
 * 合并多模型行为计数行（忽略非有限值，不修改输入）。
 * @param {Array<Record<string, any> | null | undefined>} rows
 * @returns {Record<string, number>}
 */
export function sumBehaviorRows(rows) {
  const keys = [
    "valid_tool_calls", "hard_call_errors", "soft_nonzero_exits",
    "completed_turns", "turn_steps_sum",
    "main_turns", "main_llm_ms", "main_turn_steps",
    "subagent_turns", "subagent_llm_ms", "subagent_turn_steps",
    "plan_turns", "plan_llm_ms", "plan_turn_steps",
    "executed_tools", "tool_errors",
    "tool_requests", "meta_only_requests", "todo_only_requests", "emitted_tools",
    "completion_tokens", "reasoning_tokens", "read_calls", "read_ranged_calls",
    "generation_ms", "generation_tokens", "llm_ms",
    "compliance_checks", "tool_bypass_count", "skill_bypass_count",
  ];
  /** @type {Record<string, number>} */
  const out = {};
  for (const k of keys) out[k] = 0;
  for (const r of rows || []) {
    if (!r) continue;
    for (const k of keys) {
      const n = Number(r[k]);
      if (Number.isFinite(n)) out[k] += n;
    }
  }
  return out;
}

/**
 * 将原始雷达指标打包到固定刻度 [0, 1]，保留原始值与样本数。
 * @param {Record<string, [number, number, number | null]>} raw
 */
export function packFixedRadarAxes(raw) {
  return RADAR_AXES.map((ax) => {
    const tuple = raw[ax.key] || [0, 0, null];
    const [num, den, val] = tuple;
    let norm = 0;
    if (isFiniteNum(val) && ax.ceil > ax.floor) {
      norm = Math.max(0, Math.min(1, (val - ax.floor) / (ax.ceil - ax.floor)));
    }
    const lowSample =
      (ax.key === "call_accuracy" || ax.key === "step_efficiency" || ax.key === "read_restraint" || ax.key === "instruction_following") &&
      den > 0 &&
      den < 3;
    return { ...ax, num, den, val, norm, lowSample };
  });
}

/**
 * 构造多模型雷达基线与各模型视图数据（不修改输入）。
 * @param {Record<string, any> | null | undefined} modelDetails
 */
export function buildRadarCohort(modelDetails) {
  const entries = Object.entries(modelDetails || {}).filter(
    ([name, d]) => name !== "unknown" && d && (d.calls || d.behavior)
  );
  const models = Object.fromEntries(entries.map(([name, d]) => [name, packFixedRadarAxes(extractRadarRaw(d))]));

  let baseline = null;
  if (entries.length >= 2) {
    const behSum = sumBehaviorRows(entries.map(([, d]) => d.behavior).filter(Boolean));
    const pSum = entries.reduce((s, [, d]) => s + (isFiniteNum(d.prompt_tokens) ? d.prompt_tokens : 0), 0);
    const cSum = entries.reduce((s, [, d]) => s + (isFiniteNum(d.cached_tokens) ? d.cached_tokens : 0), 0);
    baseline = packFixedRadarAxes(extractRadarRaw({
      behavior: behSum,
      prompt_tokens: pSum,
      cached_tokens: cSum,
      cache_hit_rate: pSum > 0 ? cSum / pSum : null,
    }));
  }

  return { modelCount: entries.length, models, baseline };
}

/**
 * @param {{ val: unknown, kind: string, lowSample?: boolean }} v
 * @returns {string}
 */
export function fmtRadarVal(v) {
  if (!isFiniteNum(v.val)) return "—";
  if (v.kind === "per_step") return `${v.val.toFixed(2)}/步`;
  return `${fmtPct(v.val)}${v.lowSample ? "*" : ""}`;
}

/**
 * @param {{ kind: string, floor: number, ceil: number }} v
 * @returns {string}
 */
export function fmtRadarRange(v) {
  if (v.kind === "per_step") return `${v.floor.toFixed(1)}–${v.ceil.toFixed(1)}/步`;
  return `${Math.round(v.floor * 100)}%–${Math.round(v.ceil * 100)}%`;
}

/**
 * @param {{ val: unknown, kind: string, key: string, num: number, den: number }} item
 * @returns {string}
 */
export function fmtRadarDetail(item) {
  if (!isFiniteNum(item.val)) return "暂无样本";
  if (item.kind === "per_step") return `${item.val.toFixed(2)} 工具/步（${item.num} 工具 / ${item.den} 请求）`;
  if (item.key === "cache_hit" && item.den <= 1) return fmtPct(item.val);
  if (item.key === "thinking_restraint") {
    const thinkPct = fmtPct(1 - item.val);
    return `非思考 ${fmtPct(item.val)}（思考占 ${thinkPct}）`;
  }
  return `${item.num}/${item.den}（${fmtPct(item.val)}）`;
}

/**
 * 格式化绕行计数列表（稳定排序：次数降序、名称字典序升序）。
 * @param {Record<string, number> | null | undefined} bypassCounts
 * @returns {string}
 */
export function fmtBypassList(bypassCounts) {
  const entries = Object.entries(bypassCounts || {})
    .filter(([, v]) => isFiniteNum(v))
    .sort((a, b) => (b[1] - a[1]) || a[0].localeCompare(b[0]));
  return entries.length ? entries.slice(0, 5).map(([k, v]) => `${k} ${v} 次`).join("、") : "";
}

/**
 * 从单条行为记录计算衍生展示指标（零分母返回 null，保留 0 分子为 0）。
 * @param {Record<string, any> | null | undefined} r
 */
export function behMetrics(r) {
  const src = r && typeof r === "object" ? r : {};
  const tr = Number(src.tool_requests || 0);
  const execN = Number(src.executed_tools || 0);
  const emitN = Number(src.emitted_tools || 0);
  const llmMs = Number(src.llm_ms || 0);
  const llmCalls = Number(src.llm_ms_calls || 0);
  const ttftMs = Number(src.ttft_ms || 0);
  const ttftCalls = Number(src.ttft_calls || 0);
  const genMs = Number(src.generation_ms || 0);
  const genTok = Number(src.generation_tokens || 0);
  const reasMs = Number(src.reasoning_ms || 0);
  const reasCalls = Number(src.reasoning_ms_calls || 0);
  const compTok = Number(src.completion_tokens || 0);
  const reasTok = Number(src.reasoning_tokens || 0);
  const reads = Number(src.read_calls || 0);
  const cmds = Number(src.cmd_count || 0);
  const finals = Number(src.final_requests || 0);
  const outCnt = Number(src.tool_output_count || 0);
  const failSteps = Number(src.failed_steps || 0);
  return {
    toolsPerStep: tr > 0 ? emitN / tr : null,
    avgLlmMs: llmCalls > 0 ? llmMs / llmCalls : null,
    llmMsPerTool: execN > 0 ? llmMs / execN : null,
    avgTtftMs: ttftCalls > 0 ? ttftMs / ttftCalls : null,
    tps: genMs >= 100 ? genTok / (genMs / 1000) : null,
    avgReasMs: reasCalls > 0 ? reasMs / reasCalls : null,
    reasTokShare: compTok > 0 ? reasTok / compTok : null,
    todoOnlyRate: tr > 0 ? Number(src.todo_only_requests || 0) / tr : null,
    dupRate: execN > 0 ? Number(src.dup_tool_calls || 0) / execN : null,
    retryRate: failSteps > 0 ? Number(src.retry_same_tool_steps || 0) / failSteps : null,
    readRangedRate: reads > 0 ? Number(src.read_ranged_calls || 0) / reads : null,
    avgCmdChars: cmds > 0 ? Math.round(Number(src.cmd_chars_sum || 0) / cmds) : null,
    cmdMultiRate: cmds > 0 ? Number(src.cmd_multiline || 0) / cmds : null,
    cmdPyRate: cmds > 0 ? Number(src.cmd_python || 0) / cmds : null,
    avgOutChars: outCnt > 0 ? Math.round(Number(src.tool_output_chars || 0) / outCnt) : null,
    narrationRate: tr > 0 ? Number(src.narration_requests || 0) / tr : null,
    avgFinalChars: finals > 0 ? Math.round(Number(src.final_chars || 0) / finals) : null,
  };
}

// 部分统计仍可浏览，但不能被当成全量结论。
/**
 * @param {{status?: string, skipped_sessions?: number, invalid_lines?: number,
 *   unknown_timestamp_events?: number, sources_changed?: number,
 *   sources_added?: number, sources_removed?: number, omitted_by_limit?: number,
 *   incomplete_tail?: boolean, read_error?: boolean} | null | undefined} coverage
 * @returns {string|null}
 */
export function auditCoverageWarning(coverage) {
  if (!coverage || coverage.status === "complete") return null;
  if (coverage.status === "unknown") return "日志覆盖范围未知；当前统计不能作为完整结论。";
  if (coverage.status !== "partial") return null;
  const reasons = [];
  if (coverage.skipped_sessions) reasons.push(`跳过 ${coverage.skipped_sessions} 个会话`);
  if (coverage.invalid_lines) reasons.push(`${coverage.invalid_lines} 条损坏记录`);
  if (coverage.unknown_timestamp_events) reasons.push(`${coverage.unknown_timestamp_events} 条时间未知记录`);
  if (coverage.omitted_by_limit) reasons.push(`超过统计数量上限 ${coverage.omitted_by_limit} 条`);
  const changed = (coverage.sources_added || 0) + (coverage.sources_removed || 0) + (coverage.sources_changed || 0);
  if (changed) reasons.push(`${changed} 个日志在扫描期间变化`);
  if (coverage.incomplete_tail) reasons.push("末尾记录尚不完整");
  if (coverage.read_error) reasons.push("日志读取失败");
  return `仅部分统计${reasons.length ? "（" + reasons.join("；") + "）" : ""}。可刷新或缩小统计范围后再比较。`;
}
