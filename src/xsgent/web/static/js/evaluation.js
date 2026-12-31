import { h, icon } from "./util.js";
import { confirmBox } from "./dialogs.js";
import { activeEvaluation, evaluationBudgetValid, evaluationReason, evaluationStatus, evaluationUsage } from "./evaluation_state.js";

async function request(action = "", payload = null) {
  const response = await fetch("/api/evaluation" + (action ? "/" + action : ""), {
    credentials: "same-origin", cache: "no-store",
    ...(payload ? { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(payload) } : {}),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "评测请求失败");
  return result;
}

const MODES = { preflight: "免费严格预检（全部内置题目）", fake: "免费模拟配对（60 次）", live: "真实 E1 试点（12 次）" };
const button = (label, onclick, className = "") => h("button", { type: "button", onclick, className }, label);

export function createEvaluationPanel() {
  const root = h("section.panel.evaluation-panel", { tabIndex: -1, ariaLabel: "评测工作区" });
  const mode = h("select", { ariaLabel: "评测模式" }, ...Object.entries(MODES).map(([value, label]) => h("option", { value }, label)));
  const model = h("select", { ariaLabel: "评测模型" });
  const effort = h("select", { ariaLabel: "推理档位" }, ...["low", "medium", "high"].map(value => h("option", { value, selected: value === "high" }, value)));
  const fields = Object.fromEntries([
    ["attempt_usd", "单次预算（USD）", 0.5, 0.01],
    ["pilot_usd", "试点预算（USD）", 6, 0.01],
    ["pilot_tokens", "试点 Token 上限", 12000000, 1],
    ["total_usd", "完整计划预算（USD）", 30, 0.01],
    ["total_tokens", "完整计划 Token 上限", 60000000, 1],
  ].map(([key, label, value, step]) => {
    const input = h("input", { type: "number", min: step, step, value, ariaLabel: label });
    return [key, { input, label }];
  }));
  const priceText = h("p.eval-note");
  const costWarning = h("p.eval-warning", { role: "note" },
    "真实评测会消耗模型 API 余额或 Coding Plan 额度。USD 是按配置费率换算的估算，不能查询订阅剩余额度；本地预算仅在运行边界约束，可能超出，建议另设供应商限额。试点后需再次确认才继续。请在可信、隔离的评测主机运行，判题会执行候选代码。");
  const liveFields = h("div.eval-live-fields", {},
    h("label.eval-field", {}, "模型（已配置 USD 费率）", model),
    h("label.eval-field", {}, "推理档位", effort),
    ...Object.values(fields).map(({ label, input }) => h("label.eval-field", {}, label, input)),
    priceText, costWarning);
  const notice = h("p.eval-note", { role: "status" }, "载入评测状态…");
  const error = h("p.eval-error", { role: "alert", hidden: true });
  const history = h("div.eval-history");
  let snapshot = null, disposed = false, pending = false, fetching = false, timer = null;
  let retryPayload = null, generation = 0, lastJobs = "";
  const start = button("开始评测", startRun, "primary");
  const refresh = button("刷新", () => pull());
  root.append(
    h("header.eval-header", {}, h("h2", {}, icon("flask"), "评测"), refresh),
    notice,
    h("section.eval-card", {}, h("h3", {}, "新建评测"),
      h("label.eval-field", {}, "评测模式", mode), liveFields, error,
      h("div.eval-actions", {}, start)),
    h("section.eval-card", {}, h("h3", {}, "运行记录"), history));
  const budget = () => Object.fromEntries(Object.entries(fields).map(([key, field]) => [key, field.input.valueAsNumber]));
  function selectedPrice() {
    return snapshot?.prices.find(row => row.model === model.value);
  }
  function updateForm() {
    const live = mode.value === "live";
    liveFields.hidden = !live;
    const price = selectedPrice();
    priceText.textContent = price
      ? `每百万 Token：输入 $${price.input_per_million} / 输出 $${price.output_per_million} / 缓存 $${price.cached_input_per_million ?? price.input_per_million}`
      : "没有可验证的 USD 定价，请先在模型设置配置价格。";
    start.disabled = pending || !snapshot?.available || snapshot?.busy
      || (live && (!price || !evaluationBudgetValid(budget())));
    start.textContent = live ? "开始真实试点" : "开始免费评测";
  }
  mode.addEventListener("change", () => { retryPayload = null; updateForm(); });
  model.addEventListener("change", () => { retryPayload = null; updateForm(); });
  effort.addEventListener("change", () => { retryPayload = null; updateForm(); });
  for (const { input } of Object.values(fields)) input.addEventListener("input", () => { retryPayload = null; updateForm(); });
  function fail(exc) {
    error.hidden = false;
    error.textContent = exc.message || "评测操作失败";
  }
  async function mutation(action, payload) {
    generation += 1;
    pending = true; error.hidden = true; updateForm();
    try {
      await request(action, payload);
      retryPayload = null;
      await pull();
    } catch (exc) { fail(exc); await pull(); }
    finally { pending = false; updateForm(); }
  }
  async function startRun() {
    if (start.disabled) return;
    const data = retryPayload || {
      id: Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join(""), mode: mode.value,
      ...(mode.value === "live" ? { model: model.value, effort: effort.value, price: selectedPrice(), ...budget() } : {}),
    };
    if (data.mode === "live") {
      pending = true; updateForm();
      const ok = await confirmBox(
        `模型：${data.model}\n12 次试点 · 单次 $${data.attempt_usd} · 累计 $${data.pilot_usd} / ${data.pilot_tokens.toLocaleString()} Token。\n消耗 Coding Plan / API 额度，预算不是账单硬上限。完整计划不会自动开始。`,
        "确认消耗额度并开始", { danger: false, title: "确认真实模型评测" });
      pending = false; updateForm();
      if (!ok || disposed) return;
      data.acknowledge_cost = true;
    }
    retryPayload = data; // 请求超时重试同一操作 ID，禁止重复启动。
    await mutation("start", data);
  }
  async function resume(job) {
    if (pending) return;
    const full = job.mode === "live" && job.phase === "pilot" && job.completed >= 12;
    if (job.mode === "live") {
      pending = true; updateForm();
      const cap = job.phase === "full" || full ? job.budget.total_usd : job.budget.pilot_usd;
      const ok = await confirmBox(
        `继续 ${job.model} 真实评测，当前阶段累计费用门禁 $${cap}（含已运行部分）。仍将消耗 Coding Plan / API 额度。`,
        "确认继续", { danger: false, title: "确认继续真实评测" });
      pending = false; updateForm();
      if (!ok || disposed) return;
    }
    await mutation("resume", { id: job.id, acknowledge_cost: job.mode === "live", continue_full: full });
  }
  function drawJobs() {
    if (!snapshot.jobs.length) {
      history.replaceChildren(h("p.eval-note", {}, "暂无评测记录。"));
      return;
    }
    const opened = new Set([...history.querySelectorAll("details[open]")].map(el => el.dataset.key));
    const oldFocus = history.contains(document.activeElement) ? document.activeElement : null;
    const oldRow = oldFocus?.closest(".eval-run")?.dataset.jobId;
    const oldLabel = oldFocus?.textContent;
    history.replaceChildren(...snapshot.jobs.map(job => {
      const status = evaluationStatus(job.status);
      const target = job.mode === "live" && job.phase === "pilot" ? 12 : job.planned;
      const progress = h("progress", { max: Math.max(1, target), value: job.completed, ariaLabel: "评测结算进度" });
      const rows = Object.entries(job.summary || {}).map(([key, row]) =>
        h("div.eval-summary-row", {}, h("b", {}, key === "single" ? "单 Agent" : "分支 + 验证"),
          h("span", {}, `${row.runs ?? 0} 次 · 通过率 ${typeof row.pass_rate === "number" ? (row.pass_rate * 100).toFixed(1) + "%" : "—"}`),
          h("span", {}, `耗时 P50 ${typeof row.duration_p50_s === "number" ? row.duration_p50_s.toFixed(1) + "s" : "—"}`),
          job.mode === "live" ? h("span", {}, `每成功任务 ${typeof row.cost_per_successful_task === "number" ? "$" + row.cost_per_successful_task.toFixed(4) : "—"} · 计价覆盖 ${typeof row.cost_coverage === "number" ? (row.cost_coverage * 100).toFixed(0) + "%" : "—"}`) : null));
      const checks = job.checks?.length ? h("details", { "data-key": job.id + ":checks", open: opened.has(job.id + ":checks") }, h("summary", {}, "题目校验明细"),
        ...job.checks.map(row => h("div.eval-summary-row", {}, row.task, h("span", {}, row.status === "passed" ? "通过" : row.status === "draft" ? "草稿" : row.missing?.length ? "缺少 " + row.missing.join(", ") : "失败")))) : null;
      const attempts = job.attempts?.length ? h("details", { "data-key": job.id + ":attempts", open: opened.has(job.id + ":attempts") }, h("summary", {}, "逐次尝试"),
        ...job.attempts.map(row => h("div.eval-summary-row", {},
          h("span", {}, `${row.task} · ${row.strategy} · #${row.attempt}`),
          h("span", {}, row.passed === true ? "通过" : row.passed === false ? "未通过" : "未知"),
          job.mode === "live" ? h("span", {}, `Token ${row.tokens ?? "—"} · 费用 ${row.cost_usd == null ? "—" : "$" + row.cost_usd.toFixed(4)}`) : null))) : null;
      return h("article.eval-run", { "data-job-id": job.id, tabIndex: -1 },
        h("div.eval-run-heading", {}, h("b", {}, MODES[job.mode] || job.mode), h("span", {}, status)),
        h("p.eval-note", {}, `${new Date(job.created_at * 1000).toLocaleString()} · ${job.sha?.slice(0, 7) || (job.artifact_sha256 ? "安装产物 " + job.artifact_sha256.slice(0, 12) : "—")}${job.model ? " · " + job.model : ""}`),
        progress, h("p", {}, `已结算 ${job.completed} / ${target || "待发现"}`),
        job.preflight_planned && job.preflight_completed < job.preflight_planned ? h("p.eval-note", {}, `前置校验：${job.preflight_completed} / ${job.preflight_planned}`) : null,
        job.current ? h("p.eval-note", {}, `正在执行：${job.current.task} / ${job.current.strategy}`) : null,
        h("p.eval-note", {}, evaluationUsage(job)),
        job.budget ? h("p.eval-note", {}, `本阶段累计门禁：$${job.phase === "pilot" ? job.budget.pilot_usd : job.budget.total_usd} / ${(job.phase === "pilot" ? job.budget.pilot_tokens : job.budget.total_tokens).toLocaleString()} Token · 单次 $${job.budget.attempt_usd}`) : null,
        job.mode === "fake" ? h("p.eval-note", {}, "以下通过率为合成数据，仅验证评测器，不代表模型能力。") : null,
        h("p.eval-note", {}, evaluationReason(job.reason)),
        ...rows, checks, attempts,
        h("div.eval-actions", {},
          activeEvaluation(job.status) ? button(job.status === "pausing" ? "等待结算…" : "暂停评测", () => mutation("pause", { id: job.id })) : null,
          job.status === "interrupted" && !job.reviewed && !snapshot.busy ? button("核对中断", async () => {
            if (await confirmBox("请先在供应商账户确认实际扣费，并确认旧进程已经退出。核对后仅允许新建评测，不会重跑未知尝试。", "已人工核对", { danger: false })) {
              await mutation("review", { id: job.id, acknowledge_review: true });
            }
          }) : null,
          job.resumable && !snapshot.busy ? button(job.mode === "live" && job.phase === "pilot" && job.completed >= 12 ? "确认继续剩余 48 次" : "继续评测", () => resume(job)) : null));
    }));
    if (oldRow) {
      const row = [...history.querySelectorAll(".eval-run")].find(el => el.dataset.jobId === oldRow);
      const target = [...(row?.querySelectorAll("button, summary") || [])].find(el => el.textContent === oldLabel);
      (target || row)?.focus({ preventScroll: true });
    }
  }
  async function pull() {
    if (disposed || fetching) return;
    fetching = true;
    const ticket = generation;
    try {
      const next = await request();
      if (disposed || ticket !== generation) return;
      const oldModel = model.value;
      snapshot = next;
      if (JSON.stringify(next.prices.map(p => p.model)) !== JSON.stringify([...model.options].map(o => o.value))) {
        model.replaceChildren(...next.prices.map(p => h("option", { value: p.model }, p.model)));
        if (next.prices.some(p => p.model === oldModel)) model.value = oldModel;
      }
      notice.textContent = next.available
        ? "评测 Session 由当前 Web 服务持有；切换标签和刷新不等于暂停，服务关闭时停止，不会自动续跑。右栏仍关联最近普通会话，评测计量以本页为准。"
        : (next.unavailable_reason || "当前安装缺少可验证评测器，请更新完整安装包。");
      const jobsKey = JSON.stringify([next.jobs, next.busy]);
      if (jobsKey !== lastJobs) { lastJobs = jobsKey; drawJobs(); }
      updateForm();
    } catch (exc) { if (!disposed) { notice.textContent = "无法读取评测状态，请刷新重试。"; fail(exc); } }
    finally { fetching = false; }
  }
  updateForm();
  // 页面不可见时停止读取，后台 worker 仍继续；切回自动读取持久化结果。
  timer = setInterval(() => { if (root.isConnected && root.getClientRects().length) pull(); }, 2000);
  return { el: root, focus: () => { root.focus(); pull(); }, destroy: () => { disposed = true; clearInterval(timer); } };
}
