import { h, icon, saveFile, toast } from "./util.js";
import { confirmBox } from "./dialogs.js";
import {
  activeEvaluation,
  evaluationBudgetIssue,
  evaluationReason,
  evaluationStatus,
  evaluationStatusTone,
  evaluationUsage,
  formatEvalDate,
  formatEvalVersion,
  formatTokenCount,
} from "./evaluation_state.js";

async function request(action = "", payload = null) {
  const response = await fetch("/api/evaluation" + (action ? "/" + action : ""), {
    credentials: "same-origin", cache: "no-store",
    ...(payload ? { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(payload) } : {}),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "评测请求失败");
  return result;
}

const MODES = {
  preflight: "免费严格预检（全部内置题目）",
  fake: "免费模拟配对（60 次）",
  live: "真实模型试点（12 次）",
};

const SUITES = { e1: "通用 E1", cpp: "C++ 工程专项", triage: "日志与系统排障", all: "全部内置题目" };

const MODE_HINTS = {
  preflight: "不调用模型。逐题校验本机依赖与判题夹具，修改题目或环境后建议先跑一次。",
  fake: "不调用模型。用合成数据跑完整 60 次配对，支持暂停与续跑，仅验证评测器本身。",
  live: "调用真实模型，先执行 12 次试点并在边界自动暂停，人工复核后再决定是否续跑剩余 48 次。",
};

const button = (label, onclick, className = "", attrs = {}) =>
  h("button", { type: "button", onclick, className, ...attrs }, label);

export function createEvaluationPanel() {
  const root = h("section.panel.evaluation-panel", { tabIndex: -1, ariaLabel: "评测工作区" });
  const mode = h("select", { ariaLabel: "评测模式" }, ...Object.entries(MODES).map(([value, label]) => h("option", { value }, label)));
  const modeHint = h("p.eval-mode-hint");
  const suite = h("select", { ariaLabel: "评测题库" },
    ...["e1", "cpp", "triage"].map(value => h("option", { value }, SUITES[value])));
  const suiteField = h("label.eval-field", {}, "评测题库", suite);

  const model = h("select", { ariaLabel: "评测模型" });
  const effort = h("select", { ariaLabel: "推理档位" }, ...["low", "medium", "high"].map(value => h("option", { value, selected: value === "high" }, value)));

  const fields = Object.fromEntries([
    ["attempt_usd", "单次预算（USD）", 0.5, 0.01, false],
    ["pilot_usd", "试点预算（USD）", 6, 0.01, false],
    ["pilot_tokens", "试点 Token 上限", 12000000, 1, true],
    ["total_usd", "完整计划预算（USD）", 30, 0.01, false],
    ["total_tokens", "完整计划 Token 上限", 60000000, 1, true],
  ].map(([key, label, value, step, isTokens]) => {
    const input = h("input", { type: "number", min: step, step, value, ariaLabel: label });
    const hint = isTokens ? h("span.eval-unit-hint") : null;
    return [key, { input, label, hint }];
  }));

  const makeField = (key) => {
    const { label, input, hint } = fields[key];
    return h("label.eval-field", {},
      h("span.eval-field-head", {}, label, hint),
      input);
  };

  const priceText = h("p.eval-note");
  const costWarning = h("div.eval-warning", { role: "note" },
    h("p.eval-warning-title", {}, "真实评测会消耗模型 API 余额或 Coding Plan 额度"),
    h("ul.eval-warning-list", {},
      h("li", {}, "USD 按配置费率估算，无法查询订阅剩余额度；本地门禁仅在运行边界生效，实际消耗可能超出预算，建议另设供应商限额。"),
      h("li", {}, "12 次试点结束后自动暂停，须再次确认才会继续剩余 48 次。"),
      h("li", {}, "判题会执行候选代码，请在可信、隔离的评测主机运行。")));

  const liveFields = h("div.eval-live-fields", {},
    h("div.eval-live-row", {},
      h("label.eval-field", {}, "模型（已配置 USD 费率）", model),
      h("label.eval-field", {}, "推理档位", effort),
      makeField("attempt_usd")),
    h("div.eval-budget-groups", {},
      h("fieldset.eval-budget-group", {},
        h("legend", {}, "试点阶段（12 次）"),
        makeField("pilot_usd"),
        makeField("pilot_tokens")),
      h("fieldset.eval-budget-group", {},
        h("legend", {}, "完整计划（60 次）"),
        makeField("total_usd"),
        makeField("total_tokens"))),
    priceText,
    costWarning);

  const notice = h("p.eval-note", { role: "status" }, "载入评测状态…");
  const error = h("p.eval-error", { role: "alert", hidden: true });
  const formHint = h("span.eval-form-hint", { role: "status" });
  const history = h("div.eval-history");
  let snapshot = null, disposed = false, pending = false, fetching = false, timer = null;
  let retryPayload = null, generation = 0, lastJobs = "";
  const start = button("开始评测", startRun, "primary");
  const refresh = button("刷新", () => pull());

  root.append(
    h("header.eval-header", {}, h("h2", {}, icon("flask"), "评测"), refresh),
    notice,
    h("section.eval-card", {}, h("h3", {}, "新建评测"),
      h("label.eval-field", {}, "评测模式", mode),
      suiteField,
      modeHint,
      liveFields,
      error,
      h("div.eval-actions", {}, formHint, start)),
    h("section.eval-card", {}, h("h3", {}, "运行记录"), history));

  const budget = () => Object.fromEntries(Object.entries(fields).map(([key, field]) => [key, field.input.valueAsNumber]));
  function selectedPrice() {
    return snapshot?.prices.find(row => row.model === model.value);
  }
  function updateForm() {
    const live = mode.value === "live";
    suiteField.hidden = mode.value === "preflight";
    suite.disabled = mode.value === "preflight" || pending;
    modeHint.textContent = (mode.value !== "preflight" ? SUITES[suite.value] + " · 10 题。 " + (suite.value === "triage" ? "单 Agent 对照只读子代理，不修改项目。 " : "") : "") + (MODE_HINTS[mode.value] || "");
    liveFields.hidden = !live;
    for (const key of ["pilot_tokens", "total_tokens"]) {
      const f = fields[key];
      if (f.hint) {
        const short = formatTokenCount(f.input.valueAsNumber);
        f.hint.textContent = short ? `≈ ${short}` : "";
      }
    }
    const price = selectedPrice();
    priceText.textContent = price
      ? `配置费率（每百万 Token）：输入 $${price.input_per_million} / 输出 $${price.output_per_million} / 缓存 $${price.cached_input_per_million ?? price.input_per_million}`
      : "没有可验证的 USD 定价，请先在模型设置配置价格。";

    let disabledReason = "";
    if (!snapshot) disabledReason = "正在载入评测状态…";
    else if (!snapshot.available) disabledReason = "评测器不可用，请查看上方原因";
    else if (snapshot.busy) disabledReason = "当前已有评测正在运行";
    else if (live && snapshot.jobs.some(job => job.mode === "live" && job.status === "interrupted" && !job.reviewed)) disabledReason = "请先核对中断的真实评测";
    else if (live && !price) disabledReason = "请先为所选模型配置 USD 定价";
    else if (live) disabledReason = evaluationBudgetIssue(budget());

    start.disabled = pending || Boolean(disabledReason);
    start.textContent = live ? "开始真实试点" : "开始免费评测";
    formHint.textContent = pending ? "提交中…" : disabledReason;
    formHint.hidden = !formHint.textContent;
    for (const link of history.querySelectorAll(".eval-link-btn")) {
      link.setAttribute("aria-disabled", String(pending));
    }
    for (const control of history.querySelectorAll("button[data-eval-action]")) {
      control.disabled = pending || control.dataset.locked === "true";
    }
  }

  mode.addEventListener("change", () => { retryPayload = null; updateForm(); });
  suite.addEventListener("change", () => { retryPayload = null; updateForm(); });
  model.addEventListener("change", () => { retryPayload = null; updateForm(); });
  effort.addEventListener("change", () => { retryPayload = null; updateForm(); });
  for (const { input } of Object.values(fields)) input.addEventListener("input", () => { retryPayload = null; updateForm(); });

  function fail(exc) {
    error.hidden = false;
    error.textContent = exc.message || "评测操作失败";
  }
  async function mutation(action, payload) {
    if (pending || disposed) return;
    generation += 1;
    pending = true; error.hidden = true; updateForm();
    try {
      const response = await request(action, payload);
      if (response.cleanup_pending) fail(new Error("评测记录已删除，过程文件待自动清理。"));
      retryPayload = null;
      await pull();
    } catch (exc) { fail(exc); await pull(); }
    finally { pending = false; updateForm(); }
  }
  async function startRun() {
    if (start.disabled) return;
    const data = retryPayload || {
      id: Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join(""), mode: mode.value,
      suite: mode.value === "preflight" ? "all" : suite.value,
      ...(mode.value === "live" ? { model: model.value, effort: effort.value, price: selectedPrice(), ...budget() } : {}),
    };
    if (data.mode === "live") {
      pending = true; updateForm();
      const ok = await confirmBox(
        `题库：${SUITES[data.suite]} · 模型：${data.model}\n12 次试点 · 单次 $${data.attempt_usd} · 累计 $${data.pilot_usd} / ${data.pilot_tokens.toLocaleString()} Token。\n消耗 Coding Plan / API 额度，预算不是账单硬上限。完整计划不会自动开始。`,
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
        `继续 ${job.model} 真实评测，当前阶段累计费用门禁 $${cap}（含已运行部分）。仍将消耗 Coding Plan / API 额度，实际消耗可能超出门禁。`,
        "确认继续", { danger: false, title: "确认继续真实评测" });
      pending = false; updateForm();
      if (!ok || disposed) return;
    }
    await mutation("resume", { id: job.id, acknowledge_cost: job.mode === "live", continue_full: full });
  }

  async function downloadReport(event, job) {
    event.preventDefault();
    if (disposed || pending) return;
    pending = true; updateForm();
    try {
      const response = await fetch(`/api/evaluation/${encodeURIComponent(job.id)}/export`, {
        credentials: "same-origin", cache: "no-store",
      });
      if (!response.ok) {
        const result = await response.json().catch(() => ({}));
        throw new Error(result.error || "导出评测结果失败");
      }
      const body = await response.text();
      const filename = response.headers.get("content-disposition")?.match(/filename="([A-Za-z0-9_.+-]+\.json)"/)?.[1]
        || "xsgent-evaluation.json";
      if (!disposed) saveFile(filename, body, "application/json;charset=utf-8");
    } catch (exc) { if (!disposed) toast(exc.message || "导出评测结果失败", "error"); }
    finally { pending = false; updateForm(); }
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
      const tone = evaluationStatusTone(job.status);
      const target = job.mode === "live" && job.phase === "pilot" ? 12 : job.planned;
      const progress = h("progress", { max: Math.max(1, target), value: job.completed, ariaLabel: "评测结算进度" });
      const summaryEntries = Object.entries(job.summary || {});
      const summaryBlock = summaryEntries.length ? h("div.eval-summary-grid", {},
        ...summaryEntries.map(([key, row]) =>
          h("div.eval-summary-row.is-strategy", {},
            h("b", {}, ({ single: "单 Agent", subagent_readonly: "只读子代理", swarm_verified: "分支 + 验证" }[key] || key)),
            h("span", {}, `${row.runs ?? 0} 次 · 通过率 ${typeof row.pass_rate === "number" ? (row.pass_rate * 100).toFixed(1) + "%" : "—"}`),
            h("span", {}, `耗时 P50 ${typeof row.duration_p50_s === "number" ? row.duration_p50_s.toFixed(1) + "s" : "—"}`),
            job.mode === "live" ? h("span", {}, `每成功任务 ${typeof row.cost_per_successful_task === "number" ? "$" + row.cost_per_successful_task.toFixed(4) : "—"} · 计价覆盖 ${typeof row.cost_coverage === "number" ? (row.cost_coverage * 100).toFixed(0) + "%" : "—"}`) : null)))
        : null;
      const checks = job.checks?.length ? h("details", { "data-key": job.id + ":checks", open: opened.has(job.id + ":checks") }, h("summary", {}, `题目校验明细（${job.checks.length}）`),
        ...job.checks.map(row => h("div.eval-summary-row.is-check", {}, h("span", {}, row.task), h("span", {}, row.status === "passed" ? "通过" : row.status === "draft" ? "草稿" : row.missing?.length ? "缺少 " + row.missing.join(", ") : "失败")))) : null;
      const attempts = job.attempts?.length ? h("details", { "data-key": job.id + ":attempts", open: opened.has(job.id + ":attempts") }, h("summary", {}, `逐次尝试（${job.attempts.length}）`),
        ...job.attempts.map(row => h("div.eval-summary-row.is-attempt", {},
          h("span.eval-attempt-name", {}, `${row.task} · ${row.strategy} · #${row.attempt}`),
          h("span.eval-attempt-status", {}, row.passed === true ? "通过" : row.passed === false ? "未通过" : "未知"),
          job.mode === "live" ? h("span.eval-attempt-cost", {}, `Token ${row.tokens ?? "—"} · 费用 ${row.cost_usd == null ? "—" : "$" + row.cost_usd.toFixed(4)}`) : null))) : null;
      const reasonText = evaluationReason(job.reason);
      const dateLabel = formatEvalDate(job.created_at);
      const versionLabel = formatEvalVersion(job);
      const artifactRef = job.sha?.slice(0, 7) || (job.artifact_sha256 ? "安装产物 " + job.artifact_sha256.slice(0, 12) : "—");
      const exportLink = !activeEvaluation(job.status) ? h("a.eval-link-btn", {
        href: `/api/evaluation/${encodeURIComponent(job.id)}/export`,
        download: "", onclick: event => downloadReport(event, job),
        ariaLabel: `导出 ${MODES[job.mode] || job.mode}（${versionLabel} · ${dateLabel}）JSON`,
      }, "导出 JSON") : null;
      const deleteBtn = job.deletable && !snapshot.busy ? button("删除", async () => {
        if (pending || disposed) return;
        pending = true; updateForm();
        const desc = [MODES[job.mode] || job.mode, versionLabel, dateLabel, job.model].filter(Boolean).join(" · ");
        const ok = await confirmBox(
          `将永久删除本地评测记录及账本文件（${desc}），删除后无法恢复。`,
          "确认删除",
          { danger: true, title: "确认删除评测记录" },
        );
        pending = false; updateForm();
        if (ok && !disposed) await mutation("delete", { id: job.id, acknowledge_delete: true });
      }, "danger", { disabled: pending, "data-eval-action": "delete" }) : null;
      return h("article.eval-run", { "data-job-id": job.id, tabIndex: -1 },
        h("div.eval-run-heading", {},
          h("b", {}, MODES[job.mode] || job.mode),
          h("span.eval-tag.eval-tag-version", { title: "产出版本" }, versionLabel),
          h("span.eval-tag.eval-tag-date", { title: "创建日期" }, dateLabel),
          h("span.eval-status-badge", { "data-tone": tone },
            h("span.eval-status-dot", { ariaHidden: "true" }),
            status)),
        h("p.eval-meta", {}, `${SUITES[job.suite || (job.mode === "preflight" ? "all" : "e1")] || "未知题库"} · ${artifactRef}${job.model ? " · " + job.model : ""}`),
        h("div.eval-progress-row", {},
          h("span", {}, `已结算 ${job.completed} / ${target || "待发现"}`),
          job.current ? h("span.eval-note", {}, `${activeEvaluation(job.status) ? "正在执行" : "待核对"}：${job.current.task} / ${job.current.strategy}`) : null),
        progress,
        job.preflight_planned && job.preflight_completed < job.preflight_planned ? h("p.eval-note", {}, `前置校验：${job.preflight_completed} / ${job.preflight_planned}`) : null,
        summaryBlock,
        h("p.eval-note", {}, evaluationUsage(job)),
        job.budget ? h("p.eval-note", {}, `本阶段累计门禁：$${job.phase === "pilot" ? job.budget.pilot_usd : job.budget.total_usd} / ${(job.phase === "pilot" ? job.budget.pilot_tokens : job.budget.total_tokens).toLocaleString()} Token · 单次 $${job.budget.attempt_usd}`) : null,
        job.mode === "fake" ? h("p.eval-note", {}, "以下通过率为合成数据，仅验证评测器，不代表模型能力。") : null,
        reasonText ? h("p.eval-note", {}, reasonText) : null,
        job.error ? h("p.eval-note", {}, String(job.error)) : null,
        checks, attempts,
        h("div.eval-actions", {},
          exportLink,
          deleteBtn,
          activeEvaluation(job.status) ? button(
            job.status === "pausing" ? "等待结算…" : "暂停评测",
            () => mutation("pause", { id: job.id }),
            "",
            { disabled: job.status === "pausing" || pending, "data-eval-action": "pause", "data-locked": String(job.status === "pausing") },
          ) : null,
          job.status === "interrupted" && !job.reviewed && !snapshot.busy ? button("核对中断", async () => {
            if (pending || disposed) return;
            pending = true; updateForm();
            const ok = await confirmBox("请先在供应商账户确认实际扣费，并确认旧进程已经退出。核对后仅允许新建评测，不会重跑未知尝试。", "已人工核对", { danger: false });
            pending = false; updateForm();
            if (ok && !disposed) await mutation("review", { id: job.id, acknowledge_review: true });
          }, "", { disabled: pending, "data-eval-action": "review" }) : null,
          job.resumable && !snapshot.busy ? button(job.mode === "live" && job.phase === "pilot" && job.completed >= 12 ? "确认继续剩余 48 次" : "继续评测", () => resume(job), "primary", { disabled: pending, "data-eval-action": "resume" }) : null));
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
