// 评测计量：假评测数据不得显示为真实费用，部分观测不得显示为完整账单。
export const activeEvaluation = (status) => ["queued", "running", "pausing"].includes(status);
export const evaluationStatus = (status) => ({
  queued: "等待启动", running: "评测中", pausing: "等待当前尝试结算",
  paused: "已暂停", complete: "已完成", failed: "失败", interrupted: "中断·待核对",
})[status] || "未知";

export function evaluationUsage(job) {
  if (job.mode !== "live") return "不调用真实模型 · 实际 API 消耗 $0";
  const knownCost = typeof job.known_cost_usd === "number" && Number.isFinite(job.known_cost_usd);
  const knownTokens = typeof job.known_tokens === "number" && Number.isFinite(job.known_tokens);
  const complete = !job.current && job.completed > 0
    && job.cost_samples_known === job.completed && job.token_samples_known === job.completed;
  return `已知费用 ${knownCost ? "$" + job.known_cost_usd.toFixed(4) : "—"} · Token ${knownTokens ? job.known_tokens.toLocaleString() : "—"}${complete ? "" : "（计量未完整）"}；不代表 Coding Plan 实际扣减`;
}

export function evaluationBudgetValid(budget) {
  const { attempt_usd, pilot_usd, total_usd, pilot_tokens, total_tokens } = budget;
  return [attempt_usd, pilot_usd, total_usd].every(x => Number.isFinite(x) && x > 0)
    && attempt_usd <= pilot_usd && pilot_usd <= total_usd
    && [pilot_tokens, total_tokens].every(x => Number.isSafeInteger(x) && x > 0)
    && pilot_tokens <= total_tokens;
}

export function evaluationReason(reason) {
  return ({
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
  })[reason] || (reason ? "评测停止，请核对结果与计量" : "");
}
