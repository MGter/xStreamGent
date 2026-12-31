// @ts-check
// 评测计量：假评测数据不得显示为真实费用，部分观测不得显示为完整账单。

/**
 * @typedef {{
 *   attempt_usd: number,
 *   pilot_usd: number,
 *   total_usd: number,
 *   pilot_tokens: number,
 *   total_tokens: number,
 * }} EvaluationBudget
 */

/**
 * @typedef {{
 *   mode?: string,
 *   status?: string,
 *   version?: string | null,
 *   created_at?: number | null,
 *   current?: unknown,
 *   completed?: number,
 *   known_cost_usd?: number | null,
 *   known_tokens?: number | null,
 *   cost_samples_known?: number | null,
 *   token_samples_known?: number | null,
 * }} EvaluationJob
 */

/** @param {string | undefined} status */
export const activeEvaluation = (status) =>
  status === "queued" || status === "running" || status === "pausing";

/** @param {string | undefined} status */
export const evaluationStatus = (status) => {
  /** @type {Record<string, string>} */
  const map = {
    queued: "等待启动",
    running: "评测中",
    pausing: "等待当前尝试结算",
    paused: "已暂停",
    complete: "已完成",
    failed: "失败",
    interrupted: "中断·待核对",
  };
  return status && Object.hasOwn(map, status) ? map[status] : "未知";
};

/**
 * 状态视觉语义档位（搭配徽章与文字使用，不单靠颜色区分）。
 * @param {string | undefined} status
 * @returns {"running" | "warn" | "ok" | "danger" | "muted"}
 */
export function evaluationStatusTone(status) {
  if (status === "running" || status === "queued") return "running";
  if (status === "pausing" || status === "paused") return "warn";
  if (status === "complete") return "ok";
  if (status === "failed" || status === "interrupted") return "danger";
  return "muted";
}

/**
 * 将大额 Token 上限格式化为易读简称（如 12000000 → "12M"），无效值返回 ""。
 * @param {number} value
 * @returns {string}
 */
export function formatTokenCount(value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return "";
  if (value >= 1_000_000) {
    const m = value / 1_000_000;
    return `${Number.isInteger(m) ? m : Number(m.toFixed(2))}M`;
  }
  if (value >= 1_000) {
    const k = value / 1_000;
    return `${Number.isInteger(k) ? k : Number(k.toFixed(1))}K`;
  }
  return String(Math.round(value));
}

/** @param {EvaluationJob} job */
export function evaluationUsage(job) {
  if (job.mode !== "live") return "不调用真实模型 · 实际 API 消耗 $0";
  const knownCost = typeof job.known_cost_usd === "number" && Number.isFinite(job.known_cost_usd) && job.known_cost_usd >= 0;
  const knownTokens = typeof job.known_tokens === "number" && Number.isSafeInteger(job.known_tokens) && job.known_tokens >= 0;
  const completed = typeof job.completed === "number" ? job.completed : 0;
  const complete = knownCost && knownTokens && !job.current && completed > 0
    && job.cost_samples_known === completed && job.token_samples_known === completed;
  const costText = knownCost && typeof job.known_cost_usd === "number"
    ? "$" + job.known_cost_usd.toFixed(4) : "—";
  const tokenText = knownTokens && typeof job.known_tokens === "number"
    ? job.known_tokens.toLocaleString() : "—";
  return `已知费用 ${costText} · Token ${tokenText}${complete ? "" : "（计量未完整）"}；不代表 Coding Plan 实际扣减`;
}

/**
 * 返回预算层级校验失败原因；合法时返回空字符串。
 * @param {EvaluationBudget} budget
 * @returns {string}
 */
export function evaluationBudgetIssue(budget) {
  const { attempt_usd, pilot_usd, total_usd, pilot_tokens, total_tokens } = budget;
  if (![attempt_usd, pilot_usd, total_usd].every((x) => Number.isFinite(x) && x > 0)) {
    return "USD 预算必须为正数";
  }
  if (![pilot_tokens, total_tokens].every((x) => Number.isSafeInteger(x) && x > 0)) {
    return "Token 上限必须为正整数";
  }
  if (attempt_usd > pilot_usd) return "单次预算不能高于试点预算";
  if (pilot_usd > total_usd) return "试点预算不能高于完整计划预算";
  if (pilot_tokens > total_tokens) return "试点 Token 上限不能高于完整计划 Token 上限";
  return "";
}

/** @param {EvaluationBudget} budget */
export function evaluationBudgetValid(budget) {
  return evaluationBudgetIssue(budget) === "";
}

/** @param {string | null | undefined} reason */
export function evaluationReason(reason) {
  /** @type {Record<string, string>} */
  const map = {
    operator_paused: "操作者请求在尝试结算边界暂停",
    stop_after_settled_reached: "12 次试点完成；剩余 48 次需重新确认",
    stage_max_tokens_reached: "达到试点 Token 门禁",
    stage_max_cost_usd_reached: "达到试点费用门禁",
    max_cost_usd_reached: "达到完整评测费用门禁",
    max_tokens_reached: "达到完整评测 Token 门禁",
    preflight_finished: "判题夹具校验结束",
    preflight_failed: "任务夹具或外部依赖未通过严格预检",
    preflight_paused: "预检已暂停，可重新开始",
    worker_failed: "评测未完成，请核查源码、模型配置、定价及本机依赖",
    worker_interrupted: "进程已结束但结算状态不明，禁止自动重跑",
    worker_conflict: "另一个评测进程持有锁",
    worker_start_failed: "无法启动本机评测进程",
    unknown_cost_under_budget_limit: "费用未知，已停止后续调用",
    unknown_usage_under_token_limit: "Token 用量未知，已停止后续调用",
    unverified_attempt_outcome: "尝试结果不明，必须核对账单",
    task_set_changed: "评测题目或判题器变化，停止后续调用",
    harness_changed: "源码版本变化，停止后续调用",
    provider_config_changed: "模型提供方配置变化，停止后续调用",
    price_changed: "定价变化，停止后续调用",
  };
  return reason && Object.hasOwn(map, reason) ? map[reason] : (reason ? "评测停止，请核对结果与计量" : "");
}

/**
 * 格式化评测记录日期时间（YYYY-MM-DD HH:mm），便于区分新旧历史记录。
 * @param {number | null | undefined} tsSeconds
 * @returns {string}
 */
export function formatEvalDate(tsSeconds) {
  if (typeof tsSeconds !== "number" || !Number.isFinite(tsSeconds) || tsSeconds <= 0) {
    return "未知日期";
  }
  const d = new Date(tsSeconds * 1000);
  if (Number.isNaN(d.getTime())) return "未知日期";
  const pad = (/** @type {number} */ n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/**
 * 格式化评测产出版本号（如 "0.39.2" -> "v0.39.2"，缺失时返回 "历史版本"）。
 * @param {EvaluationJob} job
 * @returns {string}
 */
export function formatEvalVersion(job) {
  const raw = typeof job.version === "string" ? job.version.trim() : "";
  if (!raw) return "历史版本";
  return raw.startsWith("v") ? raw : `v${raw}`;
}
