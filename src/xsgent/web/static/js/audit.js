// Web 端会话审计与统计图表模块（设计 0010 §7.1–§7.3）。
// 外部 ES 模块加载，严格遵守 _CSP（无内联脚本、零外部依赖）。
import { api } from "./api.js";
import { h, icon, iconButton } from "./util.js";

const _inflightAuditFetches = new Map();

function _dedupJsonFetch(url, errPrefix) {
  const existing = _inflightAuditFetches.get(url);
  if (existing) return existing;
  const promise = (async () => {
    const res = await fetch(url, { credentials: "same-origin" });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        if (body && body.error) detail = body.error;
      } catch { /* ignore */ }
      throw new Error(`${errPrefix}（${detail}）`);
    }
    return res.json();
  })();
  _inflightAuditFetches.set(url, promise);
  promise.finally(() => {
    if (_inflightAuditFetches.get(url) === promise) _inflightAuditFetches.delete(url);
  });
  return promise;
}

export async function fetchAuditData(sessionId, redact = "standard", { refresh = false } = {}) {
  const q = new URLSearchParams({ session_id: sessionId, redact });
  if (refresh) q.set("refresh", "1");
  return _dedupJsonFetch(`/api/audit/data?${q.toString()}`, "读取审计数据失败");
}

export async function submitAuditReview(payload) {
  const res = await fetch("/api/audit/review", {
    method: "POST",
    credentials: "same-origin",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  let body = null;
  try {
    body = await res.json();
  } catch {
    // 忽略非 JSON 错误体
  }
  if (!res.ok) {
    throw new Error(`提交审核失败：${body?.error || `HTTP ${res.status}`}`);
  }
  return body;
}

export async function submitAuditToEval(payload) {
  const res = await fetch("/api/audit/to-eval", {
    method: "POST",
    credentials: "same-origin",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  let body = null;
  try {
    body = await res.json();
  } catch {
    // 忽略非 JSON 错误体
  }
  if (!res.ok) {
    throw new Error(`转回归用例失败：${body?.error || `HTTP ${res.status}`}`);
  }
  return body;
}

export async function fetchMultiAuditData(since = "14d", archetype = "", { refresh = false } = {}) {
  const q = new URLSearchParams({ since });
  if (archetype) q.set("archetype", archetype);
  if (refresh) q.set("refresh", "1");
  return _dedupJsonFetch(`/api/audit/multi?${q.toString()}`, "读取跨会话统计失败");
}

export async function fetchChoicesAuditData(since = "30d", sessionId = "") {
  const q = new URLSearchParams({ since });
  if (sessionId) q.set("session", sessionId);
  return _dedupJsonFetch(`/api/audit/choices?${q.toString()}`, "读取用户指纹审计失败");
}

export async function fetchTracesAuditData(since = "30d", sessionId = "", sessionOnly = false) {
  const q = new URLSearchParams({ since });
  if (sessionId) q.set("session", sessionId);
  if (sessionId && sessionOnly) q.set("session_only", "1");
  return _dedupJsonFetch(`/api/audit/traces?${q.toString()}`, "读取内核健康审计失败");
}

export async function fetchAuditCompare(params = {}) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v != null && String(v).trim() !== "") q.set(k, String(v).trim());
  }
  return _dedupJsonFetch(`/api/audit/compare?${q.toString()}`, "Cohort 对比失败");
}

export function auditExportUrl(sessionId, format = "html", redact = "standard") {
  return `/api/audit/export?session=${encodeURIComponent(sessionId)}&format=${encodeURIComponent(format)}&redact=${encodeURIComponent(redact)}`;
}

const fmtMs = (v) => {
  if (v == null) return "—";
  const s = v / 1000;
  if (s < 1) return `${Math.round(v)}ms`;
  if (s < 60) return `${s.toFixed(1)}s`;
  return `${Math.floor(s / 60)}m${String(Math.round(s % 60)).padStart(2, "0")}s`;
};

const svgEl = (tag, attrs = {}) => {
  const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
  return n;
};

function makeBarRow(label, valueText, ratio, color, valClass = "") {
  const pct = ratio > 0 ? Math.max(2, Math.min(100, ratio * 100)) : 0;
  return h(
    "div.audit-bar-row",
    {},
    h("span.audit-bar-label", { title: label }, label),
    h("div.audit-bar-track", {}, h("div", { style: `width:${pct}%;background:${color}` })),
    h("span.audit-bar-val" + (valClass ? `.${valClass}` : ""), {}, valueText)
  );
}

function makeToolLabel(name) {
  if (name.startsWith("mcp__")) {
    const rest = name.slice(5);
    const sep = rest.indexOf("__");
    if (sep > 0) {
      const server = rest.slice(0, sep);
      const tool = rest.slice(sep + 2);
      return h(
        "span.audit-tool-name",
        { title: name },
        h("span.audit-tool-ns", {}, server),
        h("span.audit-tool-sep", {}, "/"),
        h("span.audit-tool-short", {}, tool)
      );
    }
  }
  return h("span.audit-tool-name", { title: name }, name);
}

function fmtPct(ratio) {
  return ratio != null && Number.isFinite(ratio) ? `${(ratio * 100).toFixed(1)}%` : "—";
}

// 跨会话 RSI 6 维调优诊断六边形：全部采用固定工程刻度，方便跨时间窗口纵向验收优化效果。
const RADAR_AXES = [
  { key: "call_accuracy", label: "调用精准度", kind: "pct", floor: 0.90, ceil: 1.00, desc: "剔除白名单探测非零与审批/沙箱拦截后的硬错率（刻度 90%–100%）", advice: "工具参数/路径/编辑或命令语法有硬错，建议优化工具描述与报错引导" },
  { key: "step_efficiency", label: "步骤有效率", kind: "pct", floor: 0.70, ceil: 1.00, desc: "非纯 todo_write/记账空转步占比（刻度 70%–100%）", advice: "纯记账/todo 空转步偏多，建议约束 todo_write 与业务工具同批发出" },
  { key: "batch", label: "批量吞吐", kind: "per_step", floor: 1.00, ceil: 3.00, desc: "单次决策平均发起工具数（刻度 1.0–3.0/步）", advice: "单步工具数偏低，可强化只读合批提示或放宽只读并发白名单" },
  { key: "thinking_restraint", label: "思考克制度", kind: "pct", floor: 0.00, ceil: 1.00, desc: "非思考输出 Token 占比（刻度 0%–100%，越低说明思考链越重）", advice: "思考 Token 占比偏高，可下调 reasoning_effort 或按场景开关思考" },
  { key: "read_restraint", label: "取证克制度", kind: "pct", floor: 0.00, ceil: 1.00, desc: "read_file 指定行号或区间的比例（刻度 0%–100%）", advice: "整文件读取偏多，可强化 read_file 分段读取约束并控制单次输出" },
  { key: "instruction_following", label: "指令遵循", kind: "pct", floor: 0.70, ceil: 1.00, desc: "不绕开内置专用工具与已暴露未加载 skill 的比例（刻度 70%–100%）", advice: "存在绕开专用工具或已暴露 skill 直接走 run_command 的情况，建议强化工具路由提示" },
];

function extractRadarRaw(detail) {
  const beh = detail?.behavior || detail || {};
  const validCalls = beh.valid_tool_calls || 0;
  const hardErr = beh.hard_call_errors || 0;
  const execN = beh.executed_tools || 0;
  const toolErr = beh.tool_errors || 0;
  const accDen = validCalls > 0 ? validCalls : execN;
  const accErr = validCalls > 0 ? hardErr : toolErr;

  const tr = beh.tool_requests || 0;
  const metaOnly = beh.meta_only_requests ?? beh.todo_only_requests ?? 0;
  const emitted = beh.emitted_tools || 0;
  const compTok = beh.completion_tokens || detail?.completion_tokens || 0;
  const reasTok = beh.reasoning_tokens || detail?.reasoning_tokens || 0;
  const reads = beh.read_calls || 0;
  const ranged = beh.read_ranged_calls || 0;
  const compChecks = beh.compliance_checks || 0;
  const bypassTotal = (beh.tool_bypass_count || 0) + (beh.skill_bypass_count || 0);

  return {
    call_accuracy: [Math.max(accDen - accErr, 0), accDen, accDen > 0 ? Math.max(accDen - accErr, 0) / accDen : null],
    step_efficiency: [Math.max(tr - metaOnly, 0), tr, tr > 0 ? Math.max(tr - metaOnly, 0) / tr : null],
    batch: [emitted, tr, tr > 0 ? emitted / tr : null],
    thinking_restraint: [Math.max(compTok - reasTok, 0), compTok, compTok > 0 ? Math.max(compTok - reasTok, 0) / compTok : null],
    read_restraint: [ranged, reads, reads > 0 ? ranged / reads : null],
    instruction_following: [Math.max(compChecks - bypassTotal, 0), compChecks, compChecks > 0 ? Math.max(compChecks - bypassTotal, 0) / compChecks : null],
  };
}

function sumBehaviorRows(rows) {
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
  const out = {};
  for (const k of keys) out[k] = 0;
  for (const r of rows) {
    if (!r) continue;
    for (const k of keys) out[k] += Number(r[k] || 0);
  }
  return out;
}

function packFixedRadarAxes(raw) {
  return RADAR_AXES.map((ax) => {
    const [num, den, val] = raw[ax.key];
    let norm = 0;
    if (val != null && Number.isFinite(val) && ax.ceil > ax.floor) {
      norm = Math.max(0, Math.min(1, (val - ax.floor) / (ax.ceil - ax.floor)));
    }
    const lowSample = (ax.key === "call_accuracy" || ax.key === "step_efficiency" || ax.key === "read_restraint" || ax.key === "instruction_following") && den > 0 && den < 3;
    return { ...ax, num, den, val, norm, lowSample };
  });
}

function buildRadarCohort(modelDetails) {
  const entries = Object.entries(modelDetails || {}).filter(
    ([name, d]) => name !== "unknown" && d && (d.calls || d.behavior)
  );
  const models = Object.fromEntries(entries.map(([name, d]) => [name, packFixedRadarAxes(extractRadarRaw(d))]));

  let baseline = null;
  if (entries.length >= 2) {
    const behSum = sumBehaviorRows(entries.map(([, d]) => d.behavior).filter(Boolean));
    const pSum = entries.reduce((s, [, d]) => s + (d.prompt_tokens || 0), 0);
    const cSum = entries.reduce((s, [, d]) => s + (d.cached_tokens || 0), 0);
    baseline = packFixedRadarAxes(extractRadarRaw({
      behavior: behSum,
      prompt_tokens: pSum,
      cached_tokens: cSum,
      cache_hit_rate: pSum > 0 ? cSum / pSum : null,
    }));
  }

  return { modelCount: entries.length, models, baseline };
}

function fmtRadarVal(v) {
  if (v.val == null) return "—";
  if (v.kind === "per_step") return `${v.val.toFixed(2)}/步`;
  return `${fmtPct(v.val)}${v.lowSample ? "*" : ""}`;
}

function fmtRadarRange(v) {
  if (v.kind === "per_step") return `${v.floor.toFixed(1)}–${v.ceil.toFixed(1)}/步`;
  return `${Math.round(v.floor * 100)}%–${Math.round(v.ceil * 100)}%`;
}

function fmtRadarDetail(item) {
  if (item.val == null) return "暂无样本";
  if (item.kind === "per_step") return `${item.val.toFixed(2)} 工具/步（${item.num} 工具 / ${item.den} 请求）`;
  if (item.key === "cache_hit" && item.den <= 1) return fmtPct(item.val);
  if (item.key === "thinking_restraint") {
    const thinkPct = fmtPct(1 - item.val);
    return `非思考 ${fmtPct(item.val)}（思考占 ${thinkPct}）`;
  }
  return `${item.num}/${item.den}（${fmtPct(item.val)}）`;
}

function fmtBypassList(bypassCounts) {
  const entries = Object.entries(bypassCounts || {}).sort((a, b) => b[1] - a[1]);
  return entries.length ? entries.slice(0, 5).map(([k, v]) => `${k} ${v} 次`).join("、") : "";
}

function makeBehaviorRadar(axes, opts = {}) {
  const { modelLabel = "当前模型", baseline = null, baselineLabel = "全模型均值", softNonzero = 0, bypassCounts = null } = opts;
  const cx = 220, cy = 140, radius = 84;
  const nAxes = axes.length;
  const pt = (idx, ratio) => {
    const angle = (-90 + idx * (360 / nAxes)) * (Math.PI / 180);
    return [cx + Math.cos(angle) * radius * ratio, cy + Math.sin(angle) * radius * ratio];
  };
  const polyPts = (ratios) => ratios.map((v, i) => pt(i, v).map((c) => c.toFixed(1)).join(",")).join(" ");

  const svg = svgEl("svg", { viewBox: "0 0 440 280", class: "audit-radar-svg", role: "img", "aria-label": `${modelLabel}调优诊断六边形雷达图` });

  // 同心六边形网格与轴线
  for (const level of [0.25, 0.5, 0.75, 1]) {
    svg.append(svgEl("polygon", {
      points: polyPts(axes.map(() => level)),
      class: level === 1 ? "audit-radar-grid outer" : "audit-radar-grid",
    }));
  }
  for (let i = 0; i < nAxes; i++) {
    const [x, y] = pt(i, 1);
    svg.append(svgEl("line", { x1: cx, y1: cy, x2: x.toFixed(1), y2: y.toFixed(1), class: "audit-radar-axis" }));
  }

  // 全模型均值虚线参考层
  if (baseline && baseline.some((v) => v.val != null)) {
    svg.append(svgEl("polygon", {
      points: polyPts(baseline.map((v) => v.norm)),
      class: "audit-radar-base",
    }));
  }

  // 当前模型多边形与顶点
  svg.append(svgEl("polygon", {
    points: polyPts(axes.map((v) => v.norm)),
    class: "audit-radar-area",
  }));

  axes.forEach((v, i) => {
    const [vx, vy] = pt(i, v.norm);
    const baseItem = baseline ? baseline[i] : null;
    const scoreTxt = v.val != null ? `（得分 ${Math.round(v.norm * 100)}/100）` : "";
    const tipParts = [
      `${v.label}：${v.desc}`,
      v.val != null ? `${modelLabel}：${fmtRadarDetail(v)}${scoreTxt}${v.lowSample ? " · 样本偏少" : ""}` : `${modelLabel}：暂无样本`,
    ];
    if (baseItem && baseItem.val != null) tipParts.push(`${baselineLabel}：${fmtRadarDetail(baseItem)}（${Math.round(baseItem.norm * 100)}）`);
    tipParts.push(`固定刻度：${fmtRadarRange(v)}`);
    if (v.key === "call_accuracy" && softNonzero > 0) {
      tipParts.push(`已剔除正常探测非零退出：${softNonzero} 次`);
    }
    if (v.key === "instruction_following") {
      const bpTxt = fmtBypassList(bypassCounts);
      if (bpTxt) tipParts.push(`绕开明细：${bpTxt}`);
    }
    const tipText = tipParts.join("\n");

    const dot = svgEl("circle", {
      cx: vx.toFixed(1),
      cy: vy.toFixed(1),
      r: v.val != null ? 3.8 : 2.8,
      class: v.val != null ? "audit-radar-dot" : "audit-radar-dot missing",
    });
    const dotTitle = svgEl("title");
    dotTitle.textContent = tipText;
    dot.append(dotTitle);
    svg.append(dot);

    // 6 方位标签布局
    const [ox, oy] = pt(i, 1);
    let lx = ox, ly = oy, anchor = "middle";
    if (i === 0) { ly = oy - 24; }
    else if (i === 3) { ly = oy + 19; }
    else if (i === 1 || i === 2) { lx = ox + 13; ly = oy - 4; anchor = "start"; }
    else { lx = ox - 13; ly = oy - 4; anchor = "end"; }

    const lbl = svgEl("text", { x: lx.toFixed(1), y: ly.toFixed(1), "text-anchor": anchor, class: "audit-radar-label" });
    lbl.textContent = v.label;
    const lt = svgEl("title");
    lt.textContent = tipText;
    lbl.append(lt);
    svg.append(lbl);

    const valNode = svgEl("text", {
      x: lx.toFixed(1),
      y: (ly + 14).toFixed(1),
      "text-anchor": anchor,
      class: v.val != null ? "audit-radar-val" : "audit-radar-val missing",
    });
    valNode.textContent = fmtRadarVal(v);
    if (v.val != null) {
      const scoreSpan = svgEl("tspan", { class: "audit-radar-cap" });
      scoreSpan.textContent = ` · ${Math.round(v.norm * 100)}`;
      valNode.append(scoreSpan);
    }
    const vt = svgEl("title");
    vt.textContent = tipText;
    valNode.append(vt);
    svg.append(valNode);
  });

  const wrap = h("div.audit-radar-wrap", {}, svg);
  if (baseline && baseline.some((v) => v.val != null)) {
    wrap.append(
      h(
        "div.audit-radar-legend",
        {},
        h("span", {}, h("span.audit-radar-swatch.cur"), modelLabel),
        h("span", {}, h("span.audit-radar-swatch.base"), baselineLabel)
      )
    );
  }
  const hasLow = axes.some((v) => v.lowSample);
  wrap.append(
    h(
      "div.dim.audit-radar-note",
      {},
      `固定工程刻度（可纵向对比优化前后）${hasLow ? " · * 样本<3仅供参考" : ""} · 悬停查看明细`
    )
  );

  // 自动诊断最明显短板（最多 2 项）
  const weak = axes
    .filter((v) => v.val != null && !v.lowSample && v.norm < 0.70)
    .sort((a, b) => a.norm - b.norm)
    .slice(0, 2);
  if (weak.length) {
    wrap.append(
      h(
        "div.audit-radar-diag",
        {},
        ...weak.map((w) => {
          const bpTxt = w.key === "instruction_following" ? fmtBypassList(bypassCounts) : "";
          const tip = bpTxt ? `绕开 ${bpTxt}` : w.advice;
          return h(
            "div.audit-radar-diag-item",
            {},
            h("strong", {}, `优先优化 · ${w.label}（${fmtRadarVal(w)}）`),
            `：${tip}`
          );
        })
      )
    );
  } else if (axes.some((v) => v.val != null && !v.lowSample)) {
    wrap.append(h("div.audit-radar-diag", {}, h("div.audit-radar-diag-ok", {}, "各可调优抓手均较健康（≥70 分）")));
  }
  return wrap;
}

function behMetrics(r) {
  const tr = r.tool_requests || 0;
  const execN = r.executed_tools || 0;
  const emitN = r.emitted_tools || 0;
  const llmMs = r.llm_ms || 0;
  const llmCalls = r.llm_ms_calls || 0;
  const ttftMs = r.ttft_ms || 0;
  const ttftCalls = r.ttft_calls || 0;
  const genMs = r.generation_ms || 0;
  const genTok = r.generation_tokens || 0;
  const reasMs = r.reasoning_ms || 0;
  const reasCalls = r.reasoning_ms_calls || 0;
  const compTok = r.completion_tokens || 0;
  const reasTok = r.reasoning_tokens || 0;
  const reads = r.read_calls || 0;
  const cmds = r.cmd_count || 0;
  const finals = r.final_requests || 0;
  const outCnt = r.tool_output_count || 0;
  const failSteps = r.failed_steps || 0;
  return {
    toolsPerStep: tr ? emitN / tr : null,
    avgLlmMs: llmCalls ? llmMs / llmCalls : null,
    llmMsPerTool: execN ? llmMs / execN : null,
    avgTtftMs: ttftCalls ? ttftMs / ttftCalls : null,
    tps: genMs >= 100 ? genTok / (genMs / 1000) : null,
    avgReasMs: reasCalls ? reasMs / reasCalls : null,
    reasTokShare: compTok ? reasTok / compTok : null,
    todoOnlyRate: tr ? (r.todo_only_requests || 0) / tr : null,
    dupRate: execN ? (r.dup_tool_calls || 0) / execN : null,
    retryRate: failSteps ? (r.retry_same_tool_steps || 0) / failSteps : null,
    readRangedRate: reads ? (r.read_ranged_calls || 0) / reads : null,
    avgCmdChars: cmds ? Math.round((r.cmd_chars_sum || 0) / cmds) : null,
    cmdMultiRate: cmds ? (r.cmd_multiline || 0) / cmds : null,
    cmdPyRate: cmds ? (r.cmd_python || 0) / cmds : null,
    avgOutChars: outCnt ? Math.round((r.tool_output_chars || 0) / outCnt) : null,
    narrationRate: tr ? (r.narration_requests || 0) / tr : null,
    avgFinalChars: finals ? Math.round((r.final_chars || 0) / finals) : null,
  };
}

function makeBehaviorStats(r) {
  const m = behMetrics(r);
  const items = [
    ["工具/步", m.toolsPerStep != null ? m.toolsPerStep.toFixed(2) : "—"],
    ["生成速率", m.tps != null ? `${Math.round(m.tps)} tok/s` : "—"],
    ["LLM/工具", fmtMs(m.llmMsPerTool)],
    ["主回合耗时", (r.main_turns || 0) > 0 ? `${fmtMs((r.main_llm_ms || 0) / r.main_turns)} (${r.main_turns}轮)` : "—"],
    ...(r.subagent_turns ? [["子代理回合", `${fmtMs((r.subagent_llm_ms || 0) / r.subagent_turns)} (${r.subagent_turns}轮)`]] : []),
    ...(r.plan_turns ? [["Plan回合", `${fmtMs((r.plan_llm_ms || 0) / r.plan_turns)} (${r.plan_turns}轮)`]] : []),
    ["均TTFT", fmtMs(m.avgTtftMs)],
    ["均思考 / 占比", `${fmtMs(m.avgReasMs)} · ${fmtPct(m.reasTokShare)}`],
    ["纯 todo 步", `${r.todo_only_requests ?? 0} · ${fmtPct(m.todoOnlyRate)}`],
    ["重复调用", `${r.dup_tool_calls ?? 0} · ${fmtPct(m.dupRate)}`],
    ["分段读", r.read_calls ? `${r.read_ranged_calls ?? 0}/${r.read_calls} · ${fmtPct(m.readRangedRate)}` : "—"],
    ["命令均长", m.avgCmdChars != null ? `${m.avgCmdChars}B · py ${fmtPct(m.cmdPyRate)}` : "—"],
    ["播报率", fmtPct(m.narrationRate)],
    ["答复均长", m.avgFinalChars != null ? `${m.avgFinalChars} 字` : "—"],
    ["请求子代理", String(r.subagent_calls ?? 0)],
    ["并行批次", String(r.parallel_batches ?? 0)],
  ];
  return h(
    "div.audit-beh-stats",
    {},
    ...items.map(([k, v]) =>
      h("div.audit-beh-stat", {}, h("span.dim", {}, k), h("strong", {}, String(v)))
    )
  );
}

function makeEffortTable(byEffort) {
  const entries = Object.entries(byEffort || {}).sort((a, b) => (b[1].requests || 0) - (a[1].requests || 0));
  if (!entries.length) return null;
  const wrap = h("div.audit-beh-block");
  wrap.append(h("div.audit-subhead", {}, `按推理档位（${entries.length} 档）`));
  const table = h(
    "table.audit-table",
    {},
    h(
      "thead",
      {},
      h(
        "tr",
        {},
        h("th", {}, "档位"),
        h("th.num", {}, "决策"),
        h("th.num", {}, "工具/步"),
        h("th.num", {}, "多工具"),
        h("th.num", {}, "LLM/工具"),
        h("th.num", {}, "思考占比"),
        h("th.num", {}, "纯todo")
      )
    ),
    h(
      "tbody",
      {},
      ...entries.map(([eff, er]) => {
        const em = behMetrics(er);
        const tr = er.tool_requests || 0;
        return h(
          "tr",
          {},
          h("td", {}, h("code", {}, eff)),
          h("td.num", {}, String(er.requests || 0)),
          h("td.num", {}, em.toolsPerStep != null ? em.toolsPerStep.toFixed(2) : "—"),
          h("td.num", {}, tr ? fmtPct((er.multi_requests || 0) / tr) : "—"),
          h("td.num", {}, fmtMs(em.llmMsPerTool)),
          h("td.num", {}, fmtPct(em.reasTokShare)),
          h("td.num", {}, `${er.todo_only_requests || 0} (${fmtPct(em.todoOnlyRate)})`)
        );
      })
    )
  );
  wrap.append(h("div.audit-table-wrap", {}, table));
  return wrap;
}

function makeBehaviorToolList(toolsCounts, limit = 8) {
  const entries = Object.entries(toolsCounts || {}).sort((a, b) => b[1] - a[1]);
  if (!entries.length) return null;
  const total = entries.reduce((sum, [, v]) => sum + v, 0) || 1;
  const maxVal = entries[0][1] || 1;
  const wrap = h("div.audit-beh-block");
  wrap.append(h("div.audit-subhead", {}, `工具分布（${entries.length} 种 · ${total} 次）`));
  const list = h("div.audit-tool-list");
  const addRows = (slice) =>
    slice.forEach(([name, count]) => {
      const barPct = count > 0 ? Math.max(2, (count / maxVal) * 100) : 0;
      const share = `${((100 * count) / total).toFixed(count / total >= 0.1 ? 0 : 1)}%`;
      list.append(
        h(
          "div.audit-tool-row",
          {},
          makeToolLabel(name),
          h("div.audit-tool-track", {}, h("div", { style: `width:${barPct}%` })),
          h(
            "span.audit-tool-val",
            {},
            String(count),
            h("span.audit-tool-pct", {}, share)
          )
        )
      );
    });
  addRows(entries.slice(0, limit));
  wrap.append(list);
  if (entries.length > limit) {
    const more = h(
      "button.audit-more",
      { type: "button", onclick: () => { addRows(entries.slice(limit)); more.remove(); } },
      `展开全部 ${entries.length} 种工具`
    );
    wrap.append(more);
  }
  return wrap;
}

function makeBehaviorCommandTable(commandsCounts, parallelCommands, limit = 8) {
  const commands = Object.entries(commandsCounts || {}).sort((a, b) => b[1] - a[1]);
  if (!commands.length) return null;
  const total = commands.reduce((sum, [, v]) => sum + v, 0);
  const parMap = parallelCommands || {};
  const wrap = h("div.audit-beh-block");
  wrap.append(h("div.audit-subhead", {}, `命令前缀（${commands.length} 种 · ${total} 次）`));
  const table = h(
    "table.audit-table.audit-cmd-table",
    {},
    h(
      "thead",
      {},
      h(
        "tr",
        {},
        h("th", {}, "命令前缀"),
        h("th.num", {}, "执行"),
        h("th.num", { title: "在并行批次内执行的次数" }, "并行批次")
      )
    )
  );
  const body = h("tbody");
  const addRows = (entries) =>
    entries.forEach(([name, count]) => {
      const par = parMap[name] ?? 0;
      body.append(
        h(
          "tr",
          {},
          h("td", {}, h("code", { title: name }, name)),
          h("td.num", {}, String(count)),
          h("td.num" + (par === 0 ? ".zero" : ""), {}, String(par))
        )
      );
    });
  addRows(commands.slice(0, limit));
  table.append(body);
  wrap.append(h("div.audit-table-wrap", {}, table));
  if (commands.length > limit) {
    const more = h(
      "button.audit-more",
      { type: "button", onclick: () => { addRows(commands.slice(limit)); more.remove(); } },
      `展开全部 ${commands.length} 种命令`
    );
    wrap.append(more);
  }
  return wrap;
}

function appendBehavior(root, models) {
  const rows = Object.entries(models || {}).sort((a, b) => b[1].tool_requests - a[1].tool_requests);
  if (!rows.length) return;
  const section = h(
    "section.audit-card",
    {},
    h("h4", {}, "模型行为对比"),
    h("div.dim.audit-meta", {}, "比例按发起工具调用的请求计算 · 含子代理 · 按首个有效命令前缀统计")
  );
  for (const [model, r] of rows) {
    const n = r.tool_requests || 0;
    const rate = (count) => (n ? `${count}/${n} · ${((100 * count) / n).toFixed(1)}%` : "—");
    const block = h(
      "div.audit-beh-model",
      {},
      h(
        "div.audit-beh-head",
        {},
        h("code.audit-beh-name", { title: model }, model),
        h("span.dim.audit-beh-meta", {}, `决策 ${r.requests} · 子代理 ${r.child_requests} · 工具请求 ${n}`)
      ),
      makeBarRow("发起委派", rate(r.subagent_requests), r.subagent_requests / (n || 1), "var(--blue)", "wide"),
      makeBarRow("单次多工具", rate(r.multi_requests), r.multi_requests / (n || 1), "var(--blue)", "wide"),
      makeBarRow("并行调度", rate(r.parallel_requests), r.parallel_requests / (n || 1), "var(--green)", "wide"),
      makeBehaviorStats(r)
    );
    const effTable = makeEffortTable(r.by_effort);
    if (effTable) block.append(effTable);
    const toolList = makeBehaviorToolList(r.tools, 8);
    if (toolList) block.append(toolList);
    const cmdTable = makeBehaviorCommandTable(r.commands, r.parallel_commands, 8);
    if (cmdTable) block.append(cmdTable);
    section.append(block);
  }
  root.append(section);
}

function appendModels(root, models) {
  const rows = Object.entries(models || {});
  if (!rows.length) return;
  root.append(h("section.audit-card", {}, h("h4", {}, "模型请求统计"),
    ...rows.map(([name, r]) => {
      const p = r.price;
      const rates = p ? [p.input_per_million, p.cached_input_per_million ?? p.input_per_million, p.output_per_million].map(n => +n.toPrecision(10)).join(" / ") : "";
      return h("div", {}, h("b", {}, `${name} · ${r.cost ? `${r.cost.currency} ${r.cost.total_cost.toFixed(6)}` : p ? '无用量' : '未定价'}`),
        h("div.dim", {}, `${r.calls} 次 · 失败 ${r.errors} · 工具调用 ${r.tool_calls} · ${fmtMs(r.duration_ms)} · 输入 ${r.prompt_tokens} · 缓存 ${r.cached_tokens} · 输出 ${r.completion_tokens}`),
        h("div.dim", {}, p ? `输入 / 缓存 / 输出（${p.currency} / 百万 Token） ${rates}` : ""));
    })));
}

function fmtRatioX(val) {
  return val != null && Number.isFinite(val) ? `${Number(val).toFixed(2)}×` : "—";
}

function makeMiniKpis(items) {
  return h(
    "div.audit-kpis.audit-mini-kpis",
    {},
    ...items.map(([k, v]) =>
      h("div.audit-card.audit-kpi", {}, h("div.dim.audit-kpi-label", {}, k), h("div.audit-kpi-val", {}, String(v)))
    )
  );
}

function appendOutcomeCard(root, audit) {
  const oc = audit.outcome_and_rework || {};
  const evl = oc.edit_verify_loop || {};
  const churn = oc.edit_churn || {};
  const fr = oc.user_friction || {};
  const hasAny =
    evl.turns_with_edits ||
    evl.verify_runs ||
    churn.total_edits ||
    fr.interjections ||
    fr.rewinds ||
    fr.model_escalations ||
    fr.cancellations_total ||
    fr.thumbs_up ||
    fr.thumbs_down;
  if (!hasAny) return;
  const card = h("section.audit-card", {}, h("h4", {}, "结果质量与返工"));
  const netTxt = churn.net_lines_changed != null ? String(churn.net_lines_changed) : "—";
  card.append(
    makeMiniKpis([
      ["验证覆盖率", fmtPct(evl.verify_coverage_rate)],
      ["首次验证通过", fmtPct(evl.first_pass_verify_rate)],
      ["终态绿灯", fmtPct(evl.final_verify_green_rate)],
      ["修错循环", `${evl.fix_cycles || 0} 次 (${evl.fix_cycle_steps || 0} 步)`],
      ["Churn", fmtRatioX(churn.churn_ratio)],
      ["毛改/净改行", `${churn.gross_lines_changed || 0}/${netTxt}`],
      ["插话/救场", `${fr.interjections || 0}/${fr.model_escalations || 0}`],
      ["取消(早/晚)", `${fr.cancellations_total || 0} (${fr.cancellations_early || 0}/${fr.cancellations_late || 0})`],
    ])
  );
  const repeats = churn.repeat_edited_files || [];
  if (repeats.length) {
    card.append(
      h(
        "div.audit-table-wrap",
        {},
        h(
          "table.audit-table",
          {},
          h("thead", {}, h("tr", {}, h("th", {}, "反复编辑文件"), h("th.num", {}, "编辑次数"))),
          h(
            "tbody",
            {},
            ...repeats.slice(0, 8).map((r) =>
              h("tr", {}, h("td", {}, h("code", {}, String(r.path || ""))), h("td.num", {}, String(r.edits || 0)))
            )
          )
        )
      )
    );
  }
  root.append(card);
}

function shortHash(val) {
  const s = String(val || "");
  return s ? s.slice(0, 8) : "—";
}

function shortIsoTime(val) {
  if (!val) return "—";
  const s = String(val);
  const t = s.indexOf("T");
  if (t >= 0) return s.slice(t + 1, t + 9);
  return s.slice(0, 16);
}

function renderContextDiffResult(box, res, kind, fromHash, toHash) {
  const clearBtn = h(
    "button",
    {
      type: "button",
      style: "margin-left:auto;min-height:22px;font-size:11px;padding:0 6px",
      onclick: () => box.replaceChildren(),
    },
    "收起"
  );
  if (!res || !res.available) {
    const missing = (res?.missing || []).filter(Boolean);
    box.replaceChildren(
      h(
        "div.audit-meta",
        { style: "display:flex;align-items:center;gap:8px;padding:8px;border:1px solid var(--border);border-radius:4px" },
        h(
          "span.dim",
          {},
          "本地缓存已清理或为旧版本会话，未留存原文快照" + (missing.length ? `（缺失：${missing.map(shortHash).join(", ")}）` : "")
        ),
        clearBtn
      )
    );
    return;
  }

  const header = h(
    "div.audit-meta",
    { style: "display:flex;align-items:center;gap:8px;margin-bottom:6px" },
    h("strong", {}, `${kind === "prompt" ? "Prompt" : "Tools"} 差异`),
    h("code", { title: `${fromHash} → ${toHash}` }, `${shortHash(fromHash)} → ${shortHash(toHash)}`),
    clearBtn
  );

  const summaryParts = [];
  if (kind === "prompt") {
    if (res.first_changed_section) {
      summaryParts.push(`首个变化段：${res.first_changed_section}`);
    }
    const secs = Array.isArray(res.changed_sections) ? res.changed_sections : [];
    if (secs.length) {
      const desc = secs
        .slice(0, 8)
        .map((s) => {
          const st = s.status === "added" ? "新增" : s.status === "removed" ? "移除" : "修改";
          const fTok = s.from_tokens != null ? s.from_tokens : "—";
          const tTok = s.to_tokens != null ? s.to_tokens : "—";
          return `${s.title}[${st} ${fTok}→${tTok}]`;
        })
        .join(" · ");
      summaryParts.push(desc);
    }
  } else {
    if ((res.added_tools || []).length) summaryParts.push(`新增：${res.added_tools.join(", ")}`);
    if ((res.removed_tools || []).length) summaryParts.push(`移除：${res.removed_tools.join(", ")}`);
    if ((res.modified_tools || []).length) summaryParts.push(`修改：${res.modified_tools.join(", ")}`);
  }

  const nodes = [header];
  if (summaryParts.length) {
    nodes.push(h("div.dim.audit-meta", { style: "margin-bottom:6px" }, summaryParts.join(" ｜ ")));
  }
  nodes.push(
    h(
      "pre",
      {
        style:
          "margin:0;padding:8px;overflow-x:auto;max-height:360px;font-size:12px;line-height:1.45;background:var(--bg);border:1px solid var(--border);border-radius:4px;white-space:pre",
      },
      res.unified_diff || "（无文本差异）"
    )
  );
  if (res.truncated) {
    nodes.push(h("div.dim.audit-meta", { style: "margin-top:4px" }, "差异内容较长，已截断显示。"));
  }
  box.replaceChildren(...nodes);
}

function appendContextRoiCard(root, audit) {
  const ctx = audit.context_and_cache || {};
  const pcr = ctx.post_compaction_reread || {};
  const res = ctx.residency_cost || {};
  const reD = ctx.read_efficiency || {};
  const ct = ctx.context_trimmed || {};
  const cal = ctx.token_estimator_calibration || {};
  const cmb = ctx.cache_miss_breakdown || {};
  const snapshots = Array.isArray(ctx.snapshots) ? ctx.snapshots : [];
  const ttlN = Number(ctx.ttl_cold_starts_count || 0);
  const unexpN = Number(ctx.unexpected_cold_starts_count || 0);
  const cmbTtl = Number(cmb.ttl_expiry_count || 0);
  const cmbPb = Number(cmb.prefix_break_count || 0);
  const cmbUnexp = Number(cmb.unexpected_miss_count || 0);
  const hasCmb = cmbTtl > 0 || cmbPb > 0 || cmbUnexp > 0;
  const hasAny =
    pcr.compactions_analyzed ||
    pcr.reread_files ||
    res.total_token_steps ||
    reD.files_read ||
    ct.calls_trimmed ||
    cal.samples ||
    ttlN ||
    unexpN ||
    hasCmb ||
    snapshots.length > 0;
  if (!hasAny) return;
  const bias = cal.mean_bias_pct != null ? `${cal.mean_bias_pct >= 0 ? "+" : ""}${Number(cal.mean_bias_pct).toFixed(1)}%` : "—";
  const card = h("section.audit-card", {}, h("h4", {}, "上下文 ROI 与估算校准"));
  card.append(
    makeMiniKpis([
      ["压缩后重读", fmtPct(pcr.reread_rate)],
      ["未消费读取", fmtPct(reD.wasted_read_rate)],
      ["静默裁剪", `${ct.calls_trimmed || 0} 次`],
      ["冷启动(异/TTL)", `${unexpN}/${ttlN}`],
      ["估算均偏", bias],
      ["P50 / P95", `${fmtRatioX(cal.ratio_p50)} / ${fmtRatioX(cal.ratio_p95)}`],
      ["Token-Steps", Number(res.total_token_steps || 0).toLocaleString()],
    ])
  );
  if (hasCmb) {
    card.append(
      h(
        "div.dim.audit-meta",
        { style: "margin-top:6px" },
        `缓存未命中归因：TTL 过期 ${cmbTtl} 次 · 前缀变动 ${cmbPb} 次 · 意外未命中 ${cmbUnexp} 次`
      )
    );
  }
  const byTool = res.by_tool || [];
  if (byTool.length) {
    card.append(h("div.audit-subhead", {}, "驻留成本 Top 工具（Token-Steps）"));
    const maxV = Number(byTool[0].token_steps || 1) || 1;
    for (const row of byTool.slice(0, 6)) {
      const ts = Number(row.token_steps || 0);
      card.append(makeBarRow(String(row.tool || ""), `${ts.toLocaleString()}`, ts / maxV, "var(--purple)", "wide"));
    }
  }
  if (snapshots.length) {
    card.append(h("div.audit-subhead", {}, `上下文快照轨迹（${snapshots.length}）`));
    const diffBox = h("div.audit-meta", { style: "margin-top:8px" });
    const loadDiff = async (kind, fromHash, toHash) => {
      diffBox.replaceChildren(h("div.dim", {}, "加载上下文差异中…"));
      try {
        const diffRes = await api.call("audit.context_diff", { kind, fromHash, toHash });
        renderContextDiffResult(diffBox, diffRes, kind, fromHash, toHash);
      } catch (err) {
        diffBox.replaceChildren(
          h("div.error.audit-meta", {}, `加载上下文差异失败：${err?.message || String(err)}`)
        );
      }
    };
    const tbl = h(
      "table.audit-table",
      {},
      h(
        "thead",
        {},
        h(
          "tr",
          {},
          h("th", {}, "时间/回合"),
          h("th", {}, "Prompt"),
          h("th", {}, "Tools"),
          h("th.num", {}, "System/Tools tok"),
          h("th", {}, "首个变化段"),
          h("th", {}, "操作")
        )
      ),
      h(
        "tbody",
        {},
        ...snapshots.map((snap) => {
          const timeText = shortIsoTime(snap.at);
          const turnText = snap.turn_id ? ` · ${String(snap.turn_id).slice(0, 8)}` : "";
          const sysTok = snap.system_prompt_tokens != null ? snap.system_prompt_tokens : "—";
          const toolTok = snap.tools_schema_tokens != null ? snap.tools_schema_tokens : "—";
          const firstSec = snap.first_changed_section || (snap.tools_changed ? "tools" : "—");
          const actions = [];
          if (snap.prompt_changed && snap.prev_prompt_hash && snap.prompt_hash) {
            actions.push(
              h(
                "button",
                {
                  type: "button",
                  style: "min-height:22px;font-size:11px;padding:0 6px;margin-right:4px",
                  title: snap.prompt_available ? "对比上一版 Prompt 原文差异" : "可能已清理本地快照缓存",
                  onclick: () => loadDiff("prompt", snap.prev_prompt_hash, snap.prompt_hash),
                },
                snap.prompt_available ? "对比 Prompt" : "对比 Prompt*"
              )
            );
          }
          if (snap.tools_changed && snap.prev_tools_hash && snap.tools_hash) {
            actions.push(
              h(
                "button",
                {
                  type: "button",
                  style: "min-height:22px;font-size:11px;padding:0 6px",
                  title: snap.tools_available ? "对比上一版 Tools 定义差异" : "可能已清理本地快照缓存",
                  onclick: () => loadDiff("tools", snap.prev_tools_hash, snap.tools_hash),
                },
                snap.tools_available ? "对比 Tools" : "对比 Tools*"
              )
            );
          }
          return h(
            "tr",
            {},
            h("td", { title: String(snap.at || "") }, `${timeText}${turnText}`),
            h("td", {}, h("code", { title: String(snap.prompt_hash || "") }, shortHash(snap.prompt_hash))),
            h("td", {}, h("code", { title: String(snap.tools_hash || "") }, shortHash(snap.tools_hash))),
            h("td.num", {}, `${sysTok} / ${toolTok}`),
            h("td", {}, firstSec),
            h("td", {}, ...(actions.length ? actions : [h("span.dim", {}, "—")]))
          );
        })
      )
    );
    card.append(h("div.audit-table-wrap", {}, tbl), diffBox);
  }
  root.append(card);
}

function appendDiscoveryFilterCard(root, audit) {
  const tools = audit.tools || {};
  const df = tools.discovery_funnel || {};
  const sn = tools.symbol_nav || {};
  const cs = (audit.commands || {}).compaction_stats || {};
  const hasAny =
    df.search_calls ||
    df.mcp_call_invocations ||
    df.deferred_builtin_calls ||
    df.deferred_builtin_bypasses ||
    cs.raw_chars_total ||
    cs.fallback_count ||
    cs.unrecalled_retry_suspects ||
    sn.symbol_calls ||
    sn.raw_explore_calls;
  if (!hasAny) return;
  const card = h("section.audit-card", {}, h("h4", {}, "工具发现、过滤漏斗与符号导航"));
  card.append(
    makeMiniKpis([
      ["搜索/空搜率", `${df.search_calls || 0}/${fmtPct(df.empty_search_rate)}`],
      ["搜索转化率", fmtPct(df.search_to_call_rate)],
      ["延迟内置/绕行", `${df.deferred_builtin_calls || 0}/${df.deferred_builtin_bypasses || 0}`],
      ["过滤净省 tok", Number(cs.est_saved_tokens || 0).toLocaleString()],
      ["压缩比", fmtPct(cs.compression_ratio)],
      ["回退/漏报嫌疑", `${cs.fallback_count || 0}/${cs.unrecalled_retry_suspects || 0}`],
      ["符号采纳率", fmtPct(sn.symbol_adoption_rate)],
    ])
  );
  const fbEntries = Object.entries(cs.by_fallback_reason || {});
  if (fbEntries.length) {
    card.append(h("div.dim.audit-meta", {}, `回退原因：${fbEntries.map(([k, v]) => `${k}:${v}`).join(" · ")}`));
  }
  root.append(card);
}

function appendLlmReliabilityCard(root, audit) {
  const lr = audit.llm_reliability || {};
  const fr = lr.finish_reasons || {};
  const rt = lr.retries || {};
  const bp = lr.by_protocol || {};
  const counts = Object.entries(fr.counts || {}).sort((a, b) => b[1] - a[1]);
  const protoEntries = Object.entries(bp);
  if (!rt.total_retry_count && !counts.length && !protoEntries.length) return;
  const card = h("section.audit-card", {}, h("h4", {}, "LLM 可靠性（重试 / 截断 / 协议）"));
  card.append(
    makeMiniKpis([
      ["总重试次数", String(rt.total_retry_count || 0)],
      ["重试调用数", String(rt.retried_calls || 0)],
      ["退避总耗时", fmtMs(rt.total_retry_backoff_ms || 0)],
      ["length 截断", String(fr.length_truncations || 0)],
    ])
  );
  if (counts.length) {
    card.append(h("div.audit-subhead", {}, "finish_reason 分布"));
    const maxV = counts[0][1] || 1;
    for (const [k, v] of counts) card.append(makeBarRow(k, `${v} 次`, v / maxV, "var(--blue)"));
  }
  if (protoEntries.length) {
    card.append(
      h(
        "div.audit-table-wrap",
        {},
        h(
          "table.audit-table",
          {},
          h("thead", {}, h("tr", {}, h("th", {}, "协议"), h("th.num", {}, "调用"), h("th.num", {}, "错"), h("th.num", {}, "重试"), h("th.num", {}, "退避"), h("th.num", {}, "TTFT"), h("th.num", {}, "缓存"))),
          h(
            "tbody",
            {},
            ...protoEntries.map(([proto, r]) =>
              h(
                "tr",
                {},
                h("td", {}, h("code", {}, proto)),
                h("td.num", {}, String(r.calls || 0)),
                h("td.num", {}, String(r.errors || 0)),
                h("td.num", {}, String(r.retries || 0)),
                h("td.num", {}, fmtMs(r.retry_backoff_ms || 0)),
                h("td.num", {}, fmtMs(r.avg_ttft_ms)),
                h("td.num", {}, fmtPct(r.cache_hit_rate))
              )
            )
          )
        )
      )
    );
  }
  root.append(card);
}

function fmtCohortVal(val, unit) {
  if (val == null) return "—";
  if (unit === "pct") return `${(val * 100).toFixed(1)}%`;
  if (unit === "ms") return fmtMs(val);
  if (unit === "tok") return Number(val).toLocaleString();
  if (unit === "ratio") return `${Number(val).toFixed(2)}×`;
  if (unit === "int") return String(Math.round(val));
  if (unit === "score") return Number(val).toFixed(1);
  return Number(val).toFixed(2);
}

function fmtCohortDelta(item) {
  if (item.delta == null) return "—";
  const d = Number(item.delta);
  const sign = d > 0 ? "+" : "";
  if (item.unit === "pct") return `${sign}${(d * 100).toFixed(1)}pp`;
  if (item.unit === "ms") return `${sign}${(d / 1000).toFixed(1)}s`;
  if (item.unit === "tok") return `${sign}${Math.round(d).toLocaleString()}`;
  if (item.unit === "ratio") return `${sign}${d.toFixed(2)}×`;
  if (item.unit === "int") return `${sign}${Math.round(d)}`;
  return `${sign}${d.toFixed(2)}`;
}

function renderCohortResult(report) {
  const wrap = h("div.audit-compare-result");
  wrap.append(
    h(
      "div.dim.audit-meta",
      {},
      `${report.before_label} (n=${report.before_count}) → ${report.after_label} (n=${report.after_count})`
    )
  );
  for (const w of report.warnings || []) {
    wrap.append(h("div.audit-compare-warn", {}, w));
  }
  const metrics = report.metrics || [];
  if (metrics.length) {
    wrap.append(
      h(
        "div.audit-table-wrap",
        {},
        h(
          "table.audit-table",
          {},
          h("thead", {}, h("tr", {}, h("th", {}, "指标"), h("th.num", {}, "Before"), h("th.num", {}, "After"), h("th.num", {}, "Delta"))),
          h(
            "tbody",
            {},
            ...metrics.map((m) => {
              const cls = m.direction === "improved" ? "audit-delta-good" : m.direction === "regressed" ? "audit-delta-bad" : "";
              return h(
                "tr",
                {},
                h("td", {}, m.label),
                h("td.num", {}, fmtCohortVal(m.before, m.unit)),
                h("td.num", {}, fmtCohortVal(m.after, m.unit)),
                h("td.num" + (cls ? `.${cls}` : ""), {}, fmtCohortDelta(m))
              );
            })
          )
        )
      )
    );
  }
  return wrap;
}

function _envVal(env) {
  return env && typeof env === "object" ? env.value : null;
}

function _fmtCostEnv(env) {
  const v = _envVal(env);
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  const cur = env?.currency || "USD";
  return `${cur} ${v.toFixed(4)}${env?.partial ? "（部分未计价）" : ""}`;
}

function appendViewModelSections(root, vm, isMulti = false) {
  if (!vm || typeof vm !== "object") return;

  // 任务成果卡片
  const ts = vm.tasks_summary || {};
  const ftr = _envVal(ts.first_time_resolution_rate);
  const cpst = _envVal(ts.cost_per_successful_task);
  const fcr = _envVal(ts.false_completion_rate);
  if (ts.total_tasks || ftr != null || cpst != null || fcr != null) {
    root.append(
      h(
        "section.audit-card",
        {},
        h("h4", {}, "任务成果与成本效率"),
        makeMiniKpis([
          ["任务 / 成功 / 验证", `${ts.total_tasks || 0} / ${ts.successful_tasks || 0} / ${ts.verified_successful_tasks || 0}`],
          ["一次解决率", fmtPct(ftr)],
          ["单位成功成本", _fmtCostEnv(ts.cost_per_successful_task)],
          ["虚报完成率", fmtPct(fcr)],
        ])
      )
    );
  }

  // 损耗排行榜（Top 5）
  const waste = vm.waste_leaderboard || [];
  if (waste.length) {
    root.append(
      makeExpandableTable(
        "损耗排行榜（Top 5）",
        ["损耗项", "次数", "回合", "耗时", "额外 tok", "口径"],
        waste.slice(0, 5),
        (w) =>
          h(
            "tr",
            { title: w.overlap_note || "" },
            h("td", {}, String(w.label || w.kind || "")),
            h("td.num", {}, String(w.occurrences ?? 0)),
            h("td.num", {}, String(w.affected_turns ?? 0)),
            h("td.num", {}, fmtMs(w.extra_ms)),
            h("td.num", {}, Number(w.extra_tokens || 0).toLocaleString()),
            h("td", {}, h("code", {}, String(w.basis || "")))
          ),
        "暂无损耗项。",
        5
      )
    );
  }

  // 上下文驻留与冷启动归因
  const ca = vm.context_attribution?.attribution || {};
  if (
    ca.system_prompt_token_steps ||
    ca.tools_schema_token_steps ||
    ca.prefix_change_events ||
    ca.cold_start_tokens_attributed
  ) {
    const card = h(
      "section.audit-card",
      {},
      h("h4", {}, "上下文驻留与冷启动归因"),
      makeMiniKpis([
        ["系统提示驻留", `${Number(ca.system_prompt_token_steps || 0).toLocaleString()} tok·step`],
        ["工具 Schema 驻留", `${Number(ca.tools_schema_token_steps || 0).toLocaleString()} tok·step`],
        ["前缀变更", `${Number(ca.prefix_change_events || 0)} 次`],
        ["冷启动归因", `${Number(ca.cold_start_tokens_attributed || 0).toLocaleString()} tok`],
      ])
    );
    const cs = ca.cold_start_by_section || [];
    if (cs.length) {
      const maxU = Math.max(...cs.map((r) => Number(r.uncached_tokens || 0)), 1);
      for (const r of cs.slice(0, 5)) {
        const u = Number(r.uncached_tokens || 0);
        card.append(makeBarRow(String(r.section || ""), `${u.toLocaleString()} (${r.count || 0}次)`, u / maxU, "var(--yellow)", "wide"));
      }
    }
    root.append(card);
  }

  // 失败分类学
  const ft = vm.failure_taxonomy || {};
  const ftLlm = ft.llm || {};
  const ftTrunc = ft.truncation || {};
  const ftTurns = ft.turns || {};
  const ftTools = ft.tools || {};
  const hasFt = Boolean(
    Object.keys(ftLlm.by_http_status || {}).length ||
      Object.keys(ftLlm.by_error_kind || {}).length ||
      Object.keys(ftLlm.by_retry_reason || {}).length ||
      ftLlm.param_fallback_count ||
      ftLlm.cancelled_calls ||
      ftTrunc.total ||
      Object.keys(ftTurns.by_error_code || {}).length ||
      Object.keys(ftTools.by_error_kind || {}).length ||
      (isMulti ? (ftTurns.unaccounted_ms_total || 0) > 0 : ftTurns.unaccounted_ms_total != null) ||
      (isMulti ? (ftTurns.context_assembly_ms_total || 0) > 0 : ftTurns.context_assembly_ms_total != null)
  );
  if (hasFt) {
    const card = h(
      "section.audit-card",
      {},
      h("h4", {}, "失败分类学"),
      makeMiniKpis([
        ["参数回退", String(ftLlm.param_fallback_count || 0)],
        ["取消调用", String(ftLlm.cancelled_calls || 0)],
        ["截断 / 恢复", `${ftTrunc.total || 0} / ${ftTrunc.recovered_count || 0}`],
        ["unaccounted", fmtMs(ftTurns.unaccounted_ms_total)],
        ["context_assembly", fmtMs(ftTurns.context_assembly_ms_total)],
      ])
    );
    const addMapLine = (label, map) => {
      const ents = Object.entries(map || {});
      if (!ents.length) return;
      card.append(
        h("div.dim.audit-meta", {}, `${label}：${ents.map(([k, v]) => `${k}×${v}`).join(" · ")}`)
      );
    };
    addMapLine("HTTP 状态", ftLlm.by_http_status);
    addMapLine("LLM 错误码", ftLlm.by_error_kind);
    addMapLine("重试原因", ftLlm.by_retry_reason);
    addMapLine("回合错误码", ftTurns.by_error_code);
    addMapLine("工具错误类", ftTools.by_error_kind);
    root.append(card);
  }

  // 多代理收益（ROI）
  const ma = vm.multi_agent_roi || {};
  if (isMulti) {
    const sw = ma.swarm || {};
    const wt = ma.worktree_outcomes || {};
    if (ma.subagent_total || sw.sessions || wt.used) {
      root.append(
        h(
          "section.audit-card",
          {},
          h("h4", {}, "多代理收益（ROI）"),
          makeMiniKpis([
            ["子代理 完/败/超", `${ma.subagent_completed || 0} / ${ma.subagent_failed || 0} / ${ma.subagent_timeout || 0}`],
            ["子代理 Token", Number(ma.subagent_tokens_total || 0).toLocaleString()],
            ["Worktree 合并率", fmtPct(wt.merge_rate)],
            ["蜂群 会话/任务", `${sw.sessions || 0} / ${sw.tasks_total || 0}`],
          ])
        )
      );
    }
  } else {
    const ss = ma.summary || {};
    const fcs = Object.entries(ma.failure_codes || {});
    if (ss.count || fcs.length) {
      const card = h(
        "section.audit-card",
        {},
        h("h4", {}, "多代理收益（ROI）"),
        makeMiniKpis([
          ["子代理总数", String(ss.count || 0)],
          ["完成 / 失败 / 超时", `${ss.completed || 0} / ${ss.failed || 0} / ${ss.timeout || 0}`],
          ["Worktree 使用", String(ss.worktree_used || 0)],
        ])
      );
      if (fcs.length) {
        card.append(h("div.dim.audit-meta", {}, `失败码：${fcs.map(([k, v]) => `${k}×${v}`).join(" · ")}`));
      }
      root.append(card);
    }
  }
}

function appendActionsCard(root, audit, state) {
  const sid = audit.session?.id;
  if (!sid) return;

  const card = h("section.audit-card.audit-actions", {}, h("h4", {}, "审核留痕 & 转回归用例"));

  // Review 表单
  const verdictSel = h(
    "select.audit-select",
    { title: "审核结论" },
    h("option", { value: "approved" }, "approved（通过）"),
    h("option", { value: "flagged" }, "flagged（问题标记）"),
    h("option", { value: "actionable" }, "actionable（待改进）"),
    h("option", { value: "resolved" }, "resolved（已解决）"),
    h("option", { value: "reopened" }, "reopened（重开）")
  );
  const noteInput = h("input.audit-compare-input", { type: "text", placeholder: "审核备注" });
  const tagsInput = h("input.audit-compare-input", { type: "text", placeholder: "标签（逗号分隔）" });
  const commitInput = h("input.audit-compare-input", { type: "text", placeholder: "关联 commit（可选）" });
  const evalTaskInput = h("input.audit-compare-input", { type: "text", placeholder: "关联 eval task（可选）" });
  const reviewStatus = h("div.dim.audit-meta", {}, `当前状态：${audit.review?.status || "unreviewed"}（共 ${(audit.review?.entries || []).length} 条）`);
  const reviewBtn = h(
    "button",
    {
      type: "button",
      onclick: async () => {
        reviewBtn.disabled = true;
        reviewStatus.textContent = "提交审核中…";
        try {
          const tags = tagsInput.value.split(",").map((s) => s.trim()).filter(Boolean);
          const res = await submitAuditReview({
            session_id: sid,
            verdict: verdictSel.value,
            note: noteInput.value.trim(),
            tags,
            linked_commit: commitInput.value.trim() || null,
            linked_eval_task: evalTaskInput.value.trim() || null,
          });
          audit.review = res.review;
          reviewStatus.textContent = `已保存：${res.review.status}（共 ${(res.review.entries || []).length} 条）`;
          noteInput.value = "";
        } catch (err) {
          reviewStatus.textContent = err.message || String(err);
        } finally {
          reviewBtn.disabled = false;
        }
      },
    },
    "提交审核"
  );
  card.append(
    h("div.audit-subhead", {}, "提交审核（Review）"),
    h("div.audit-compare-controls", {}, verdictSel, noteInput, tagsInput, commitInput, evalTaskInput, reviewBtn),
    reviewStatus
  );

  // to-eval 表单（默认 dry-run 预览）
  const evalNameInput = h("input.audit-compare-input", {
    type: "text",
    placeholder: "用例名称 slug",
    value: `audit-${sid.slice(0, 12)}`,
  });
  const turnInput = h("input.audit-compare-input", { type: "text", placeholder: "turn_id（可选）" });
  const dryRunChk = h("input", { type: "checkbox" });
  dryRunChk.checked = true;
  const dryRunLabel = h("label.audit-inline-check", {}, dryRunChk, "dry-run 预审");
  const evalStatus = h("div.dim.audit-meta", {});
  const evalBtn = h(
    "button",
    {
      type: "button",
      onclick: async () => {
        evalBtn.disabled = true;
        evalStatus.textContent = dryRunChk.checked ? "正在预审脱敏…" : "正在生成回归骨架…";
        try {
          const res = await submitAuditToEval({
            session_id: sid,
            name: evalNameInput.value.trim() || undefined,
            turn_id: turnInput.value.trim() || null,
            dry_run: dryRunChk.checked,
          });
          const red = res.redaction || {};
          evalStatus.textContent = `${res.dry_run ? "预审完成（未写盘）" : "已生成"}：${res.task_dir} · 脱敏 ${red.profile || "strict"}（命中 ${red.hits ?? 0} 处）`;
        } catch (err) {
          evalStatus.textContent = err.message || String(err);
        } finally {
          evalBtn.disabled = false;
        }
      },
    },
    "转回归用例"
  );
  card.append(
    h("div.audit-subhead", { style: "margin-top:8px" }, "转回归用例（to-eval）"),
    h("div.audit-compare-controls", {}, evalNameInput, turnInput, dryRunLabel, evalBtn),
    evalStatus
  );

  if (state?.overrideSessionId) {
    card.append(
      h(
        "div.audit-meta",
        { style: "margin-top:8px" },
        h(
          "button",
          {
            type: "button",
            onclick: () => state.exitDrilldown?.(),
          },
          "返回跨会话视图"
        )
      )
    );
  }
  root.append(card);
}

function renderSingle(audit, state) {
  const root = h("div.audit-body");
  const tm = audit.timing;
  const tc = audit.tokens_and_cost;
  const cmds = audit.commands;
  const tools = audit.tools;
  const ctx = audit.context_and_cache;
  const hit = ctx.cache_hit_rate;
  const cmdOkRate = cmds.total ? `${Math.round((cmds.ok / cmds.total) * 100)}%` : "—";
  const toolOkRate = tools.total ? `${Math.round((tools.ok / tools.total) * 100)}%` : "—";
  const cacheRate = hit != null ? `${Math.round(hit * 100)}%` : "—";

  if (state?.overrideSessionId) {
    root.append(
      h(
        "div.audit-drill-bar",
        {},
        h("span.dim.audit-meta", {}, `正在查看历史会话：${audit.session?.title || audit.session?.id} [${audit.session?.id}]`),
        h(
          "button",
          { type: "button", onclick: () => state.exitDrilldown?.() },
          "返回跨会话"
        )
      )
    );
  }

  // 导出下载条
  const downloads = h(
    "div.audit-downloads",
    {},
    ...[["html", "HTML 图表"], ["json", "JSON"], ["md", "Markdown"], ["bundle", "证据包"]].map(([fmt, label]) =>
      h("a.button.audit-dl", { href: auditExportUrl(audit.session.id, fmt, state.redact), download: "" }, icon("download"), label)
    )
  );
  root.append(downloads);

  // 元信息提示
  const metaParts = [
    `完整度：${audit.data_completeness}`,
    `审核：${audit.review.status}`,
    `并发加速：${tm.speedup?.tool_parallel ?? 1}×`,
  ];
  if (audit.session?.task_archetype) metaParts.push(`类型：${audit.session.task_archetype}`);
  const ver = audit.session?.xsgent_version;
  const sha = audit.session?.harness_git_sha;
  if ((ver && ver !== "unknown") || sha) {
    metaParts.push(`版本：${ver || "unknown"}${sha ? `@${sha}` : ""}`);
  }
  root.append(h("div.audit-meta.dim", {}, metaParts.join(" · ")));

  // C1 KPI 卡片
  const hs = audit.diagnostics?.health_score;
  const costCov = tc.cost_coverage || {};
  const costPartial = costCov.complete === false ? "（部分未计价）" : "";
  const costText = tc.cost ? `${tc.cost.currency} ${Number(tc.cost.total_cost).toFixed(4)}${costPartial}` : "—";
  const kpis = [
    ["主动总耗时", fmtMs(tm.active_ms)],
    ["审批等待", fmtMs(tm.approval_wait_ms)],
    ["合计 Token", (tc.combined?.total_tokens ?? 0).toLocaleString()],
    ["估算费用", costText],
    ["缓存命中", cacheRate],
    ["工具成功", `${toolOkRate} (${tools.ok}/${tools.total})`],
    ["命令成功", `${cmdOkRate} (${cmds.ok}/${cmds.total})`],
    ["健康评分", typeof hs === "number" ? `${hs}/100` : "—"],
    ["审核发现", `${audit.diagnostics.findings?.length ?? 0} 条`],
  ];
  root.append(
    h(
      "div.audit-kpis",
      {},
      ...kpis.map(([k, v]) => h("div.audit-card.audit-kpi", {}, h("div.dim.audit-kpi-label", {}, k), h("div.audit-kpi-val", {}, v)))
    )
  );

  appendBehavior(root, audit.model_behavior);
  appendModels(root, tc.by_model);

  // C2 整体运行时间分布
  const c2 = h("section.audit-card");
  const c2Head = h(
    "div.audit-sec-head",
    {},
    h("h4", {}, "整体运行时间分布"),
    h(
      "button",
      {
        type: "button",
        onclick: () => {
          state.includeApproval = !state.includeApproval;
          state.rerender();
        },
      },
      state.includeApproval ? "隐藏审批等待" : "包含审批等待"
    )
  );
  c2.append(c2Head);
  const br = tm.exclusive_breakdown_ms || {};
  const llm = (br.llm_ttft || 0) + (br.llm_reasoning || 0) + (br.llm_generation || 0) + (br.llm_retry || 0);
  const tool = Object.entries(br).filter(([k]) => k.startsWith("tool_")).reduce((a, [, v]) => a + v, 0);
  const harn = Object.entries(br).filter(([k]) => k.startsWith("harness_")).reduce((a, [, v]) => a + v, 0);
  const other = br.overhead || 0;
  const segs = [
    ["LLM", llm, "var(--blue)"],
    ["工具(墙钟)", tool, "var(--green)"],
    ["Harness", harn, "var(--purple)"],
    ["其他", other, "var(--dim)"],
  ];
  if (state.includeApproval) segs.push(["审批等待", tm.approval_wait_ms || 0, "var(--yellow)"]);
  const total = segs.reduce((a, [, v]) => a + v, 0);
  if (total > 0) {
    const svg = svgEl("svg", { viewBox: "0 0 600 28", class: "audit-svg" });
    let x = 0;
    for (const [label, val, color] of segs) {
      if (!val) continue;
      const w = Math.max(2, (val / total) * 600);
      const r = svgEl("rect", { x, y: 2, width: w, height: 24, fill: color, rx: 2 });
      const title = svgEl("title");
      title.textContent = `${label}: ${fmtMs(val)} (${((val / total) * 100).toFixed(1)}%)`;
      r.append(title);
      svg.append(r);
      x += w;
    }
    c2.append(svg);
    c2.append(
      h(
        "div.audit-legend",
        {},
        ...segs
          .filter(([, v]) => v > 0)
          .map(([label, val, color]) =>
            h("span", {}, h("i.audit-dot", { style: `background:${color}` }), `${label} ${fmtMs(val)} (${((val / total) * 100).toFixed(1)}%)`)
          )
      )
    );
    const sub = ["reading", "searching", "editing", "executing", "verifying", "mcp", "delegating", "other"]
      .map((k) => [k, br["tool_" + k] || 0])
      .filter(([, v]) => v > 0);
    if (sub.length) {
      const sMax = Math.max(...sub.map(([, v]) => v), 1);
      for (const [k, v] of sub) c2.append(makeBarRow(`tool · ${k}`, fmtMs(v), v / sMax, "var(--green)"));
    }
  } else {
    c2.append(h("div.dim", {}, "当前为旧会话或尚未产生持久化耗时明细（发送新消息后自动采集）。"));
  }
  root.append(c2);

  // C3 失败原因码帕累托
  const c4 = h("section.audit-card", {}, h("h4", {}, "命令与工具失败原因码"));
  const bad = Object.entries(tools.by_reason_code || {})
    .filter(([k]) => k !== "OK" && k !== "READ_DEDUP_HIT")
    .sort((a, b) => b[1] - a[1]);
  if (bad.length) {
    const maxC = bad[0][1];
    for (const [k, v] of bad.slice(0, 10)) c4.append(makeBarRow(k, `${v} 次`, v / maxC, "var(--red)"));
  } else {
    c4.append(h("div.dim", {}, "无失败/超时/拦截记录。"));
  }
  root.append(c4);

  // 命令前缀明细
  const cmdCard = h("section.audit-card", {}, h("h4", {}, "命令执行统计"));
  if ((cmds.by_prefix || []).length) {
    const tbl = h(
      "table.audit-table",
      {},
      h("thead", {}, h("tr", {}, h("th", {}, "前缀"), h("th", {}, "次"), h("th", {}, "成/败/超"), h("th", {}, "P50"))),
      h(
        "tbody",
        {},
        ...cmds.by_prefix.slice(0, 12).map((row) =>
          h(
            "tr",
            {},
            h("td", {}, h("code", {}, row.prefix)),
            h("td", {}, String(row.calls)),
            h("td", {}, `${row.ok}/${row.failed}/${row.timeout}`),
            h("td", {}, fmtMs(row.p50_ms))
          )
        )
      )
    );
    cmdCard.append(tbl);
  } else {
    cmdCard.append(h("div.dim", {}, "暂无命令执行记录。"));
  }
  root.append(cmdCard);

  // Skill & MCP
  const smCard = h(
    "section.audit-card",
    {},
    h("h4", {}, "Skill & MCP 使用与上下文税"),
    h(
      "div.dim.audit-meta",
      {},
      `暴露税：Skills ${audit.skills.exposed_prompt_tokens_avg || 0} tok · MCP Schema ${audit.mcp.total_schema_tokens_avg || 0} tok`
    )
  );
  const rows = [];
  for (const sk of audit.skills.used || []) {
    rows.push([`Skill`, sk.name, `${sk.calls} 次`, `错 ${sk.errors}`, Object.entries(sk.channels || {}).map(([k, v]) => `${k}:${v}`).join(", ")]);
  }
  for (const m of audit.mcp.servers || []) {
    rows.push([`MCP`, m.name, `${m.calls} 次`, `错 ${m.errors}`, `${fmtMs(m.avg_ms)} · ${m.schema_tokens + m.instructions_tokens} tok`]);
  }
  if (rows.length) {
    smCard.append(
      h(
        "table.audit-table",
        {},
        h("thead", {}, h("tr", {}, h("th", {}, "类"), h("th", {}, "名称"), h("th", {}, "调用"), h("th", {}, "错误"), h("th", {}, "详情"))),
        h("tbody", {}, ...rows.map((r) => h("tr", {}, ...r.map((c) => h("td", {}, c)))))
      )
    );
  } else {
    smCard.append(h("div.dim", {}, "暂无 Skill / MCP 记录。"));
  }
  if ((audit.skills.unused_exposed || []).length) {
    smCard.append(h("div.dim.audit-meta", {}, `未使用的暴露 Skill：${audit.skills.unused_exposed.join(", ")}`));
  }
  root.append(smCard);

  // 0013 新增卡片（有数据时展示）
  appendOutcomeCard(root, audit);
  appendContextRoiCard(root, audit);
  appendDiscoveryFilterCard(root, audit);
  appendLlmReliabilityCard(root, audit);

  // 子代理与 Worktree
  const dup = audit.subagents?.duplicate_exploration || {};
  const wt = audit.subagents?.worktree_outcomes || {};
  const sw = audit.subagents?.swarm || {};
  const hasDup = Boolean(dup.parent_reread_files || dup.sibling_overlap_files);
  const hasWt = Boolean(wt.used);
  const hasSwV2 =
    sw.queue_wait_ms_avg != null ||
    sw.tasks_rejected_once != null ||
    sw.worker_idle_ratio != null;
  if ((audit.subagents.tree || []).length || audit.subagents.swarm || hasDup || hasWt) {
    const subCard = h("section.audit-card", {}, h("h4", {}, "子代理、蜂群与 Worktree"));
    if (hasDup || hasWt || hasSwV2) {
      const items = [];
      if (hasDup) {
        items.push(["父重读子文件", `${dup.parent_reread_files || 0} (${fmtPct(dup.parent_reread_rate)})`]);
        items.push(["兄弟读重叠", `${dup.sibling_overlap_files || 0} (${fmtPct(dup.sibling_overlap_rate)})`]);
      }
      if (hasWt) {
        items.push(["Worktree merged", `${wt.merged || 0}/${wt.used || 0}`]);
        items.push(["空/冲突/弃", `${wt.empty_discarded || 0}/${wt.conflict || 0}/${wt.abandoned || 0}`]);
        items.push(["越界文件", String(wt.out_of_scope_count || 0)]);
      }
      if (hasSwV2) {
        items.push(["蜂群均排队", fmtMs(sw.queue_wait_ms_avg)]);
        items.push(["打回再通过", fmtPct(sw.reapproval_rate)]);
        items.push(["空闲率", fmtPct(sw.worker_idle_ratio)]);
      }
      subCard.append(makeMiniKpis(items));
    }
    if ((audit.subagents.tree || []).length) {
      subCard.append(
        h(
          "table.audit-table",
          {},
          h("thead", {}, h("tr", {}, h("th", {}, "标签"), h("th", {}, "角色"), h("th", {}, "状态"), h("th", {}, "耗时"), h("th", {}, "Token"))),
          h(
            "tbody",
            {},
            ...audit.subagents.tree.map((n) =>
              h(
                "tr",
                {},
                h("td", {}, n.label),
                h("td", {}, n.role),
                h("td", {}, h("span.audit-badge." + (n.status === "completed" ? "ok" : "high"), {}, n.status)),
                h("td", {}, fmtMs(n.wall_ms)),
                h("td", {}, (n.usage?.total_tokens || 0).toLocaleString())
              )
            )
          )
        )
      );
    }
    root.append(subCard);
  }

  const hm = audit.harness_metrics;
  if (hm && hm.available) {
    const vr = hm.verifier_review || {};
    const cc = hm.composition_check || {};
    const rep = hm.verification_reports || {};
    const dg = hm.delivery_gate || {};
    const gc = hm.guard_candidates || {};
    const hmCard = h("section.audit-card", {}, h("h4", {}, "Harness 验证与门禁指标（0028）"));
    hmCard.append(makeMiniKpis([
      ["验收轮次 / 通过", `${vr.approved || 0}/${vr.rounds || 0}`],
      ["验收打回 / 无效", `${fmtPct(vr.reject_rate)} / ${fmtPct(vr.invalid_rate)}`],
      ["合入组合验证", `${(cc.attempted || 0) - (cc.failed || 0)}/${cc.attempted || 0}（失败 ${cc.failed || 0}）`],
      ["验证报告通过", `${rep.passed || 0}/${rep.total || 0}`],
      ["交付门禁拦截", `${dg.blocked || 0}/${dg.claims || 0}`],
      ["重复候选率", fmtPct(gc.repeated_candidate_rate)],
    ]));
    root.append(hmCard);
  }

  appendViewModelSections(root, audit.view_model, false);
  appendActionsCard(root, audit, state);

  // 确定性审核发现（R01-R18）
  const diagCard = h("section.audit-card", {}, h("h4", {}, `日志审核发现（R01–R18 · ${audit.diagnostics.findings.length}）`));
  if (audit.diagnostics.findings.length) {
    diagCard.append(
      ...audit.diagnostics.findings.map((fd) =>
        h(
          "div.audit-finding",
          {},
          h("span.audit-badge." + fd.severity, {}, fd.severity),
          h("code", {}, fd.rule_id),
          h("span.dim", {}, ` (${fd.rsi_class}) `),
          fd.summary,
          h("div.dim.audit-fix", {}, `建议：${fd.suggested_fix}`)
        )
      )
    );
  } else {
    diagCard.append(h("div.dim", {}, "未检出明显 Harness 坏味道。"));
  }
  root.append(diagCard);

  return root;
}

function renderModelDetail(name, d, radarCohort = null) {
  const root = h("div.audit-body");
  const hit = d.cache_hit_rate != null ? `${Math.round(d.cache_hit_rate * 100)}%` : "—";
  const c = d.cost ? `${d.cost.currency} ${Number(d.cost.total_cost).toFixed(4)}` : "未定价";
  const cpt = d.cost && d.cost_per_tool != null ? `${d.cost.currency} ${Number(d.cost_per_tool).toFixed(4)}` : "—";
  const p = d.price;
  const rates = p
    ? `单价（${p.currency} / 百万 Token）：${[p.input_per_million, p.cached_input_per_million ?? p.input_per_million, p.output_per_million].map((n) => +n.toPrecision(10)).join(" / ")}`
    : "单价：未定价";

  const beh = d.behavior;
  const bm = beh ? behMetrics(beh) : null;
  const mainTurns = beh ? (beh.main_turns || 0) : 0;
  const mainLlmMs = beh ? (beh.main_llm_ms || 0) : 0;
  const mainTurnDur = mainTurns > 0 && mainLlmMs > 0 ? fmtMs(mainLlmMs / mainTurns) : "—";
  const mainTurnCost = d.cost && mainTurns > 0 ? `${d.cost.currency} ${(Number(d.cost.total_cost) / mainTurns).toFixed(4)}` : "—";
  const tpsText = bm && bm.tps != null ? `${Math.round(bm.tps)} tok/s` : "—";
  const upCnt = beh ? (beh.thumbs_up || 0) : 0;
  const downCnt = beh ? (beh.thumbs_down || 0) : 0;
  const fbTotal = upCnt + downCnt;
  const fbText = fbTotal > 0 ? `👍 ${upCnt} / 👎 ${downCnt} · ${Math.round((100 * upCnt) / fbTotal)}%` : "—";

  root.append(h("div.dim.audit-meta", {}, `${name} · ${rates}`));
  const kpis = [
    ["会话数", String(d.sessions ?? 0)],
    ["请求 / 失败", `${d.calls ?? 0} / ${d.errors ?? 0}`],
    ["工具调用", String(d.tool_calls ?? 0)],
    ["均耗时", fmtMs(d.avg_duration_ms)],
    ["主回合耗时", mainTurnDur],
    ["生成速率", tpsText],
    ["合计 Token", (d.total_tokens || 0).toLocaleString()],
    ["缓存命中", hit],
    ["估算费用", c],
    ["费用 / 主回合", mainTurnCost],
    ["费用 / 工具", cpt],
    ["用户评价", fbText],
  ];
  root.append(
    h(
      "div.audit-kpis",
      {},
      ...kpis.map(([k, v]) => h("div.audit-card.audit-kpi", {}, h("div.dim.audit-kpi-label", {}, k), h("div.audit-kpi-val", {}, v)))
    )
  );

  if (beh) {
    const modelAxes = radarCohort?.models?.[name] || null;
    const splitParts = [`主会话 ${beh.main_turns ?? beh.completed_turns ?? 0} 轮`];
    if (beh.subagent_turns) splitParts.push(`子代理 ${beh.subagent_turns} 轮`);
    if (beh.plan_turns) splitParts.push(`Plan ${beh.plan_turns} 轮`);
    root.append(
      h(
        "section.audit-card",
        {},
        h("h4", {}, "调优诊断"),
        h("div.dim.audit-meta", {}, `${splitParts.join(" · ")} · 决策 ${beh.requests} 次 · 会话 ${d.sessions ?? 0} 个${(d.sessions ?? 0) < 3 ? "（样本较少）" : ""}`),
        modelAxes
          ? makeBehaviorRadar(modelAxes, {
              modelLabel: name,
              baseline: radarCohort.baseline,
              baselineLabel: "全模型均值",
              softNonzero: beh.soft_nonzero_exits || 0,
              bypassCounts: beh.bypass_counts || null,
            })
          : null,
        makeBehaviorStats(beh)
      )
    );
    const effTable = makeEffortTable(beh.by_effort);
    if (effTable) root.append(h("section.audit-card", {}, h("h4", {}, "推理档位对比"), effTable));
    const toolList = makeBehaviorToolList(beh.tools, 8);
    if (toolList) root.append(h("section.audit-card", {}, h("h4", {}, "常用工具"), toolList));
    const cmdTable = makeBehaviorCommandTable(beh.commands, beh.parallel_commands, 8);
    if (cmdTable) root.append(h("section.audit-card", {}, h("h4", {}, "命令前缀分布"), cmdTable));
  }

  const rc = Object.entries(d.top_reason_codes || {});
  if (rc.length) {
    const rCard = h("section.audit-card", {}, h("h4", {}, "该模型关联的失败原因码"));
    const maxC = rc[0][1];
    for (const [k, v] of rc.slice(0, 10)) rCard.append(makeBarRow(k, `${v} 次`, v / maxC, "var(--red)"));
    root.append(rCard);
  }

  if ((d.trend || []).length) {
    root.append(
      h(
        "section.audit-card",
        {},
        h("h4", {}, "每日调用趋势"),
        h(
          "div.audit-table-wrap",
          {},
          h(
            "table.audit-table",
            {},
            h("thead", {}, h("tr", {}, h("th", {}, "日期"), h("th", {}, "请求"), h("th", {}, "失败"), h("th", {}, "Token"), h("th", {}, "缓存"), h("th", {}, "均耗时"))),
            h(
              "tbody",
              {},
              ...d.trend.slice(-14).map((r) =>
                h(
                  "tr",
                  {},
                  h("td", {}, r.day),
                  h("td", {}, String(r.calls)),
                  h("td", {}, String(r.errors)),
                  h("td", {}, (r.tokens_total || 0).toLocaleString()),
                  h("td", {}, r.cache_hit_rate != null ? `${Math.round(r.cache_hit_rate * 100)}%` : "—"),
                  h("td", {}, fmtMs(r.avg_duration_ms))
                )
              )
            )
          )
        )
      )
    );
  }
  return root;
}

function makeExpandableTable(title, headers, rows, mapRow, emptyText, initialCount = 8) {
  const card = h("section.audit-card", {}, h("h4", {}, title));
  if (!rows.length) {
    card.append(h("div.dim", {}, emptyText));
    return card;
  }
  const body = h("tbody");
  const add = (slice) => slice.forEach((r) => body.append(mapRow(r)));
  add(rows.slice(0, initialCount));
  card.append(
    h(
      "div.audit-table-wrap",
      {},
      h("table.audit-table", {}, h("thead", {}, h("tr", {}, ...headers.map((t) => h("th", {}, t)))), body)
    )
  );
  if (rows.length > initialCount) {
    const more = h(
      "button.audit-more",
      { type: "button", onclick: () => { add(rows.slice(initialCount)); more.remove(); } },
      `展开全部 ${rows.length} 条`
    );
    card.append(more);
  }
  return card;
}

function renderMulti(multi, state) {
  const root = h("div.audit-body");
  const details = multi.model_details || {};
  const modelNames = Object.keys(details);
  const view = state.multiView && (state.multiView === "overall" || details[state.multiView])
    ? state.multiView
    : "overall";
  state.multiView = view;

  // 二级视角切换：先「总体」，再按模型下钻
  if (modelNames.length) {
    const tabs = h(
      "div.audit-tabs",
      {},
      h(
        "button.audit-tab" + (view === "overall" ? ".active" : ""),
        { type: "button", onclick: () => { state.multiView = "overall"; state.rerender(); } },
        "总体"
      ),
      ...modelNames.map((m) =>
        h(
          "button.audit-tab" + (view === m ? ".active" : ""),
          { type: "button", title: m, onclick: () => { state.multiView = m; state.rerender(); } },
          m
        )
      )
    );
    root.append(tabs);
  }

  if (view !== "overall" && details[view]) {
    const radarCohort = buildRadarCohort(details);
    root.append(renderModelDetail(view, details[view], radarCohort));
    return root;
  }

  const O = multi.overall || {};
  const sw = multi.skill_window || {};
  const metaParts = [
    `扫描会话：${multi.scope.session_count}` + (O.full_sessions != null ? `（full ${O.full_sessions} / legacy ${O.legacy_sessions}）` : ""),
    `窗口：${multi.scope.since_days ? `近 ${multi.scope.since_days} 天` : "全部"}`,
  ];
  if (sw.required_sessions) metaParts.push(`Skill 窗口：${sw.valid_sessions || 0}/${sw.required_sessions}`);
  if (multi.scope?.archetype) metaParts.push(`类型：${multi.scope.archetype}`);
  root.append(h("div.dim.audit-meta", {}, metaParts.join(" · ")));

  const costsRaw = Object.entries(O.costs_by_currency || {}).map(([c, v]) => `${c} ${Number(v).toFixed(4)}`).join(", ") || "—";
  const hasUnpriced = Object.values(details).some((d) => d && d.cost == null);
  const costs = costsRaw !== "—" && (multi.cost_coverage?.complete === false || hasUnpriced) ? `${costsRaw}（部分未计价）` : costsRaw;
  const kpis = [
    ["均主动耗时", fmtMs(O.avg_active_ms)],
    ["合计 Token", (O.tokens_total || 0).toLocaleString()],
    ["缓存命中", O.cache_hit_rate != null ? `${Math.round(O.cache_hit_rate * 100)}%` : "—"],
    ["命令失败率", O.cmd_fail_rate != null ? `${Math.round(O.cmd_fail_rate * 100)}%` : "—"],
    ["估算总费用", costs],
    ["平均健康分", O.health_score_avg != null ? `${O.health_score_avg}/100` : "—"],
    ["审核发现", `${O.findings_total ?? 0} 条`],
    ["模型数", String(O.models_count ?? modelNames.length)],
  ];
  root.append(
    h(
      "div.audit-kpis",
      {},
      ...kpis.map(([k, v]) => h("div.audit-card.audit-kpi", {}, h("div.dim.audit-kpi-label", {}, k), h("div.audit-kpi-val", {}, v)))
    )
  );

  // 默认展示：全模型均值 6 维调优诊断六边形雷达图
  if (modelNames.length) {
    const radarCohort = buildRadarCohort(details);
    const avgAxes = radarCohort.baseline || radarCohort.models[modelNames[0]] || null;
    if (avgAxes) {
      const avgLabel = radarCohort.modelCount >= 2 ? "全模型均值" : `全模型均值（${modelNames[0]}）`;
      root.append(
        h(
          "section.audit-card",
          {},
          h("h4", {}, `六维调优诊断（${avgLabel}）`),
          h("div.dim.audit-meta", { style: "margin-bottom:6px" }, "点击上方模型标签或下方模型行，可将单模型叠加到全模型均值虚线基准上对照。"),
          makeBehaviorRadar(avgAxes, { modelLabel: avgLabel, baseline: null })
        )
      );
    }
  }

  // 模型横向对比（支持默认「全部 effort」、按 effort 拆分、或按具体 effort 档位筛选）
  if (modelNames.length) {
    const effortOrder = ["minimal", "low", "medium", "high", "xhigh", "default"];
    const effortSet = new Set();
    for (const name of modelNames) {
      const be = details[name]?.behavior?.by_effort || {};
      for (const eff of Object.keys(be)) {
        if ((be[eff]?.requests || 0) > 0) effortSet.add(eff);
      }
    }
    const efforts = Array.from(effortSet).sort((a, b) => {
      const ia = effortOrder.indexOf(a);
      const ib = effortOrder.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
    });
    const validFilter = state.effortFilter === "all"
      || state.effortFilter === "split"
      || efforts.includes(state.effortFilter);
    const effortMode = validFilter ? state.effortFilter : "all";
    state.effortFilter = effortMode;

    const effMetrics = (er) => {
      const bm = behMetrics(er);
      const tr = er.tool_requests || 0;
      const par = tr ? `${Math.round((100 * (er.parallel_requests || 0)) / tr)}%` : "—";
      const todoPct = bm.todoOnlyRate != null ? `${Math.round(bm.todoOnlyRate * 100)}%` : "—";
      const reasPct = bm.reasTokShare != null ? `${Math.round(bm.reasTokShare * 100)}%` : "—";
      const pTok = er.prompt_tokens || 0;
      const cachePct = pTok > 0 ? `${Math.round((100 * (er.cached_tokens || 0)) / pTok)}%` : "—";
      return { bm, par, todoPct, reasPct, cachePct };
    };

    let headers;
    let tableRows;
    let renderRow;
    if (effortMode === "all") {
      headers = ["模型", "Effort", "请求", "工具/步", "LLM/工具", "缓存", "并行", "纯todo", "思考", "费用", "$/工具"];
      tableRows = modelNames.map((name) => [name, details[name]]);
      renderRow = ([name, d]) => {
        const beh = d.behavior || {};
        const bm = behMetrics(beh);
        const tr = beh.tool_requests || 0;
        const par = tr ? `${Math.round((100 * (beh.parallel_requests || 0)) / tr)}%` : "—";
        const todoPct = bm.todoOnlyRate != null ? `${Math.round(bm.todoOnlyRate * 100)}%` : "—";
        const reasPct = bm.reasTokShare != null ? `${Math.round(bm.reasTokShare * 100)}%` : "—";
        const c = d.cost ? `${d.cost.currency} ${Number(d.cost.total_cost).toFixed(4)}` : "—";
        const cpt = d.cost && d.cost_per_tool != null ? `${d.cost.currency} ${Number(d.cost_per_tool).toFixed(4)}` : "—";
        const effKeys = Object.entries(beh.by_effort || {})
          .filter(([, er]) => (er?.requests || 0) > 0)
          .sort((a, b) => (b[1].requests || 0) - (a[1].requests || 0))
          .map(([k]) => k);
        const effSummary = effKeys.length ? effKeys.join("/") : "—";
        return h(
          "tr.audit-row-click",
          { onclick: () => { state.multiView = name; state.rerender(); } },
          h("td", {}, h("code", {}, name)),
          h("td.dim", {}, effSummary),
          h("td", {}, String(d.calls ?? 0)),
          h("td", {}, bm.toolsPerStep != null ? bm.toolsPerStep.toFixed(2) : "—"),
          h("td", {}, fmtMs(bm.llmMsPerTool)),
          h("td", {}, d.cache_hit_rate != null ? `${Math.round(d.cache_hit_rate * 100)}%` : "—"),
          h("td", {}, par),
          h("td", {}, todoPct),
          h("td", {}, reasPct),
          h("td", {}, c),
          h("td", {}, cpt)
        );
      };
    } else if (effortMode === "split") {
      headers = ["模型", "Effort", "请求", "工具/步", "LLM/工具", "缓存", "并行", "纯todo", "思考"];
      tableRows = [];
      for (const name of modelNames) {
        const be = details[name]?.behavior?.by_effort || {};
        for (const [eff, er] of Object.entries(be).sort((a, b) => (b[1]?.requests || 0) - (a[1]?.requests || 0))) {
          if ((er?.requests || 0) > 0) tableRows.push([name, eff, er]);
        }
      }
      renderRow = ([name, eff, er]) => {
        const { bm, par, todoPct, reasPct, cachePct } = effMetrics(er);
        return h(
          "tr.audit-row-click",
          { onclick: () => { state.multiView = name; state.rerender(); } },
          h("td", {}, h("code", {}, name)),
          h("td", {}, h("code", {}, eff)),
          h("td", {}, String(er.requests ?? 0)),
          h("td", {}, bm.toolsPerStep != null ? bm.toolsPerStep.toFixed(2) : "—"),
          h("td", {}, fmtMs(bm.llmMsPerTool)),
          h("td", {}, cachePct),
          h("td", {}, par),
          h("td", {}, todoPct),
          h("td", {}, reasPct)
        );
      };
    } else {
      headers = ["模型", "Effort", "请求", "工具/步", "LLM/工具", "缓存", "并行", "纯todo", "思考"];
      tableRows = modelNames
        .map((name) => [name, effortMode, details[name]?.behavior?.by_effort?.[effortMode]])
        .filter(([, , er]) => er && (er.requests || 0) > 0);
      renderRow = ([name, eff, er]) => {
        const { bm, par, todoPct, reasPct, cachePct } = effMetrics(er);
        return h(
          "tr.audit-row-click",
          { onclick: () => { state.multiView = name; state.rerender(); } },
          h("td", {}, h("code", {}, name)),
          h("td", {}, h("code", {}, eff)),
          h("td", {}, String(er.requests ?? 0)),
          h("td", {}, bm.toolsPerStep != null ? bm.toolsPerStep.toFixed(2) : "—"),
          h("td", {}, fmtMs(bm.llmMsPerTool)),
          h("td", {}, cachePct),
          h("td", {}, par),
          h("td", {}, todoPct),
          h("td", {}, reasPct)
        );
      };
    }

    const modelCard = makeExpandableTable(
      "模型横向对比（点击查看该模型详情）",
      headers,
      tableRows,
      renderRow,
      "该 effort 档位下暂无模型记录。",
      20
    );
    if (efforts.length > 0) {
      const effTabs = h(
        "div.audit-tabs",
        { style: "margin:4px 0 8px" },
        h(
          "button.audit-tab" + (effortMode === "all" ? ".active" : ""),
          { type: "button", onclick: () => { state.effortFilter = "all"; state.rerender(); } },
          "全部 effort"
        ),
        h(
          "button.audit-tab" + (effortMode === "split" ? ".active" : ""),
          { type: "button", onclick: () => { state.effortFilter = "split"; state.rerender(); } },
          "按 effort 拆分"
        ),
        ...efforts.map((eff) =>
          h(
            "button.audit-tab" + (effortMode === eff ? ".active" : ""),
            { type: "button", onclick: () => { state.effortFilter = eff; state.rerender(); } },
            `effort: ${eff}`
          )
        )
      );
      const heading = modelCard.querySelector("h4");
      if (heading) heading.after(effTabs);
      else modelCard.prepend(effTabs);
    }
    root.append(modelCard);
  }

  // 0013 结果质量与上下文 ROI 摘要
  const ocS = multi.outcome_summary || {};
  const cxS = multi.context_roi_summary || {};
  const dsS = multi.discovery_summary || {};
  const flS = multi.filter_roi_summary || {};
  const calS = multi.estimator_calibration || {};
  const lrS = multi.llm_reliability_summary || {};
  const truncTotal = lrS.finish_reasons?.length_truncations || 0;
  if (
    ocS.turns_with_edits ||
    cxS.pre_files ||
    cxS.files_read ||
    flS.raw_chars_total ||
    dsS.symbol_calls ||
    calS.samples ||
    lrS.total_retry_count ||
    truncTotal
  ) {
    const biasTxt = calS.mean_bias_pct != null ? `${calS.mean_bias_pct >= 0 ? "+" : ""}${Number(calS.mean_bias_pct).toFixed(1)}%` : "—";
    root.append(
      h(
        "section.audit-card",
        {},
        h("h4", {}, "LLM 结果质量与可靠性摘要"),
        makeMiniKpis([
          ["验证覆盖率", fmtPct(ocS.verify_coverage_rate)],
          ["首次验证通过", fmtPct(ocS.first_pass_verify_rate)],
          ["Churn", fmtRatioX(ocS.churn_ratio)],
          ["未消费读取", fmtPct(cxS.wasted_read_rate)],
          ["符号采纳率", fmtPct(dsS.symbol_adoption_rate)],
          ["估算均偏", biasTxt],
          ["重试 / length 截断", `${lrS.total_retry_count || 0} / ${truncTotal}`],
        ])
      )
    );
  }

  // 任务类型分桶（Archetype）
  const archEntries = Object.entries(multi.by_archetype || {});
  if (archEntries.length) {
    root.append(
      makeExpandableTable(
        "任务类型分桶（Archetype）",
        ["类型", "会话", "均耗", "验证覆盖", "首过率", "硬错率", "健康分"],
        archEntries,
        ([arch, r]) =>
          h(
            "tr",
            {},
            h("td", {}, h("code", {}, arch)),
            h("td", {}, String(r.sessions ?? 0)),
            h("td", {}, fmtMs(r.avg_active_ms)),
            h("td", {}, fmtPct(r.verify_coverage_rate)),
            h("td", {}, fmtPct(r.first_pass_verify_rate)),
            h("td", {}, fmtPct(r.hard_error_rate)),
            h("td", {}, r.health_score_avg != null ? String(r.health_score_avg) : "—")
          ),
        "暂无任务类型数据。",
        12
      )
    );
  }

  // Harness 版本切片
  const verEntries = Object.entries(multi.by_harness_version || {});
  if (verEntries.length) {
    root.append(
      makeExpandableTable(
        "Harness 版本切片",
        ["版本@SHA", "会话", "缓存", "验证覆盖", "首过率", "失败率", "重试", "健康分"],
        verEntries,
        ([vk, r]) =>
          h(
            "tr",
            {},
            h("td", {}, h("code", {}, vk)),
            h("td", {}, String(r.sessions ?? 0)),
            h("td", {}, fmtPct(r.cache_hit_rate)),
            h("td", {}, fmtPct(r.verify_coverage_rate)),
            h("td", {}, fmtPct(r.first_pass_verify_rate)),
            h("td", {}, fmtPct(r.cmd_fail_rate)),
            h("td", {}, String(r.retry_count ?? 0)),
            h("td", {}, r.health_score_avg != null ? String(r.health_score_avg) : "—")
          ),
        "暂无版本切片数据。",
        12
      )
    );
  }

  // 协议可靠性
  const protoEntries = Object.entries(multi.by_protocol || {});
  if (protoEntries.length) {
    root.append(
      makeExpandableTable(
        "协议可靠性",
        ["协议", "调用", "错误", "重试", "退避", "均TTFT", "缓存"],
        protoEntries,
        ([proto, r]) =>
          h(
            "tr",
            {},
            h("td", {}, h("code", {}, proto)),
            h("td", {}, String(r.calls ?? 0)),
            h("td", {}, String(r.errors ?? 0)),
            h("td", {}, String(r.retries ?? 0)),
            h("td", {}, fmtMs(r.retry_backoff_ms || 0)),
            h("td", {}, fmtMs(r.avg_ttft_ms)),
            h("td", {}, fmtPct(r.cache_hit_rate))
          ),
        "暂无协议调用数据。",
        10
      )
    );
  }

  // 轻量版本 / Commit / 日期 Cohort 对比折叠区
  const knownCohortEntries = Object.entries(multi.by_harness_version || {})
    .filter(([k]) => k && k !== "unknown")
    .map(([k, v]) => ({
      key: k,
      version: v.xsgent_version || "",
      sha: v.harness_git_sha || "",
    }));
  const cohortEntryMap = new Map(knownCohortEntries.map((item) => [item.key, item]));
  const cmpBox = h("details.audit-card.audit-compare-box");
  if (state.compareOpen) cmpBox.open = true;
  cmpBox.addEventListener("toggle", () => { state.compareOpen = cmpBox.open; });
  cmpBox.append(h("summary", {}, "版本 / Commit / 日期 Cohort 对比"));
  const dateInput = h("input.audit-compare-input", {
    type: "text",
    placeholder: "分割日期 YYYY-MM-DD",
    value: state.compareDate || "",
  });
  dateInput.addEventListener("input", () => { state.compareDate = dateInput.value; });
  const fromCommitInput = h("input.audit-compare-input", {
    type: "text",
    placeholder: "from_commit SHA",
    value: state.compareFromCommit || "",
  });
  fromCommitInput.addEventListener("input", () => { state.compareFromCommit = fromCommitInput.value; });
  const toCommitInput = h("input.audit-compare-input", {
    type: "text",
    placeholder: "to_commit SHA",
    value: state.compareToCommit || "",
  });
  toCommitInput.addEventListener("input", () => { state.compareToCommit = toCommitInput.value; });
  const modelInput = h("input.audit-compare-input", {
    type: "text",
    placeholder: "筛选 model（可选）",
    value: state.compareModel || "",
  });
  modelInput.addEventListener("input", () => { state.compareModel = modelInput.value; });
  const fromSel = h(
    "select.audit-select",
    { title: "Before 版本/SHA" },
    h("option", { value: "" }, "Before 版本/SHA"),
    ...knownCohortEntries.map((item) => h("option", { value: item.key }, item.key))
  );
  fromSel.value = state.compareFromVer || "";
  fromSel.addEventListener("change", () => { state.compareFromVer = fromSel.value; });
  const toSel = h(
    "select.audit-select",
    { title: "After 版本/SHA" },
    h("option", { value: "" }, "After 版本/SHA"),
    ...knownCohortEntries.map((item) => h("option", { value: item.key }, item.key))
  );
  toSel.value = state.compareToVer || "";
  toSel.addEventListener("change", () => { state.compareToVer = toSel.value; });
  const cmpOutput = h("div.audit-compare-body");
  if (state.compareResult) cmpOutput.append(renderCohortResult(state.compareResult));
  else if (state.compareError) cmpOutput.append(h("div.error.audit-meta", {}, state.compareError));
  const runBtn = h(
    "button",
    {
      type: "button",
      onclick: async () => {
        const params = {
          since: state.since || "all",
        };
        if (state.archetype) params.archetype = state.archetype;
        if (modelInput.value.trim()) params.model = modelInput.value.trim();
        if (dateInput.value.trim()) {
          params.split_date = dateInput.value.trim();
        } else if (fromCommitInput.value.trim() || toCommitInput.value.trim()) {
          if (fromCommitInput.value.trim()) params.from_commit = fromCommitInput.value.trim();
          if (toCommitInput.value.trim()) params.to_commit = toCommitInput.value.trim();
        } else {
          const fromItem = cohortEntryMap.get(fromSel.value);
          const toItem = cohortEntryMap.get(toSel.value);
          const useCommit = Boolean((fromItem && fromItem.sha) || (toItem && toItem.sha));
          if (useCommit) {
            if (fromItem && fromItem.sha) params.from_commit = fromItem.sha;
            if (toItem && toItem.sha) params.to_commit = toItem.sha;
          } else {
            if (fromItem && fromItem.version) params.from_version = fromItem.version;
            if (toItem && toItem.version) params.to_version = toItem.version;
          }
        }
        state.compareOpen = true;
        cmpOutput.replaceChildren(h("div.dim.audit-meta", {}, "正在对比 Cohort…"));
        try {
          state.compareResult = await fetchAuditCompare(params);
          state.compareError = "";
          cmpOutput.replaceChildren(renderCohortResult(state.compareResult));
        } catch (err) {
          state.compareResult = null;
          state.compareError = err.message || String(err);
          cmpOutput.replaceChildren(h("div.error.audit-meta", {}, state.compareError));
        }
      },
    },
    "对比"
  );
  cmpBox.append(
    h(
      "div.audit-compare-controls",
      {},
      dateInput,
      fromCommitInput,
      toCommitInput,
      modelInput,
      fromSel,
      toSel,
      runBtn
    ),
    cmpOutput
  );
  root.append(cmpBox);

  // 统一指标视图模型区块（任务成果 / 损耗 Top 5 / 上下文归因 / 失败分类学 / 多代理收益）
  appendViewModelSections(root, multi.view_model, true);

  // 每日趋势（补充验证覆盖 / Churn / 重试指标）
  root.append(
    makeExpandableTable(
      "每日趋势",
      ["日期", "会话", "均主动", "失败率", "缓存", "验证覆盖", "Churn", "重试", "发现"],
      (multi.trend || []).slice(-14),
      (r) =>
        h(
          "tr",
          {},
          h("td", {}, r.day),
          h("td", {}, String(r.sessions)),
          h("td", {}, fmtMs(r.avg_active_ms)),
          h("td", {}, r.cmd_fail_rate != null ? `${Math.round(r.cmd_fail_rate * 100)}%` : "—"),
          h("td", {}, r.cache_hit_rate != null ? `${Math.round(r.cache_hit_rate * 100)}%` : "—"),
          h("td", {}, fmtPct(r.verify_coverage_rate)),
          h("td", {}, fmtRatioX(r.churn_ratio)),
          h("td", {}, r.retry_count != null ? String(r.retry_count) : "—"),
          h("td", {}, String(r.findings_count))
        ),
      "窗口内暂无会话。",
      14
    )
  );

  // 会话明细（点击任意历史会话下钻查看审计抽屉）
  const sessionRows = multi.sessions || [];
  if (sessionRows.length) {
    root.append(
      makeExpandableTable(
        "会话明细（点击下钻查看）",
        ["会话", "类型", "均主动", "Token", "健康分", "审核"],
        sessionRows,
        (s) => {
          const sid = s.session_id || s.id;
          return h(
            "tr.audit-row-click",
            {
              title: `点击下钻查看 ${sid}`,
              onclick: () => state.drilldownSession?.(sid),
            },
            h("td", {}, String(s.title || sid).slice(0, 32)),
            h("td", {}, h("code", {}, String(s.task_archetype || "general"))),
            h("td.num", {}, fmtMs(s.active_ms)),
            h("td.num", {}, Number(s.tokens || 0).toLocaleString()),
            h("td.num", {}, typeof s.health_score === "number" ? String(s.health_score) : "—"),
            h("td", {}, String(s.review_status || "unreviewed"))
          );
        },
        "暂无会话记录。",
        15
      )
    );
  }

  // RSI 失败登记表
  const rsiItems = multi.failure_registry || [];
  const rsiCard = h("section.audit-card", {}, h("h4", {}, `RSI 失败登记表（${rsiItems.length}）`));
  if (rsiItems.length) {
    const addRsi = (slice) =>
      slice.forEach((item) =>
        rsiCard.append(
          h(
            "div.audit-finding",
            {},
            h("span.audit-badge." + item.severity, {}, String(item.priority_score)),
            h("code", {}, item.label || item.rule_id),
            h("span.dim", {}, ` (${item.rsi_class} · ${item.affected_sessions}会话/${item.occurrences}次 · ${item.review_status || "unreviewed"}) `),
            item.summary,
            h("div.dim.audit-fix", {}, `建议：${item.suggested_fix}`)
          )
        )
      );
    addRsi(rsiItems.slice(0, 8));
    if (rsiItems.length > 8) {
      const more = h("button.audit-more", { type: "button", onclick: () => { addRsi(rsiItems.slice(8)); more.remove(); } }, `展开全部 ${rsiItems.length} 项`);
      rsiCard.append(more);
    }
  } else {
    rsiCard.append(h("div.dim", {}, "暂未发现可聚类的问题。"));
  }
  root.append(rsiCard);

  const t2 = h("section.audit-card", {}, h("h4", {}, "高频失败原因码"));
  const rc = Object.entries(multi.top_reason_codes || {});
  if (rc.length) {
    const maxC = rc[0][1];
    for (const [k, v] of rc.slice(0, 10)) t2.append(makeBarRow(k, `${v} 次`, v / maxC, "var(--red)"));
  } else {
    t2.append(h("div.dim", {}, "暂无失败原因码。"));
  }
  root.append(t2);

  const t3 = h("section.audit-card", {}, h("h4", {}, "高频审核规则"));
  const rr = Object.entries(multi.top_rules || {});
  if (rr.length) {
    const maxR = rr[0][1];
    for (const [k, v] of rr.slice(0, 10)) t3.append(makeBarRow(k, `${v} 次`, v / maxR, "var(--yellow)"));
  } else {
    t3.append(h("div.dim", {}, "暂无审核规则命中。"));
  }
  root.append(t3);

  // Skill 与 MCP 拆分为两张独立卡片
  root.append(
    makeExpandableTable(
      "Skill 使用与暴露税",
      ["Skill", "暴露会话", "调用", "税 tok"],
      multi.skills || [],
      (s) => h("tr", {}, h("td", {}, h("code", {}, s.name)), h("td", {}, String(s.exposed_sessions)), h("td", {}, String(s.calls)), h("td", {}, String(s.tax_tokens))),
      "暂无 Skill 记录。"
    )
  );
  root.append(
    makeExpandableTable(
      "MCP 使用与暴露税",
      ["MCP", "暴露会话", "调用", "错", "税 tok"],
      multi.mcp || [],
      (m) => h("tr", {}, h("td", {}, h("code", {}, m.name)), h("td", {}, String(m.exposed_sessions)), h("td", {}, String(m.calls)), h("td", {}, String(m.errors ?? 0)), h("td", {}, String(m.tax_tokens))),
      "暂无 MCP 记录。"
    )
  );

  return root;
}

/** 创建可挂载进 Layout 的「审计」侧边面板。 */
function renderChoiceRadarSvg(directions) {
  const isP5 = document.documentElement.dataset.skin === "p5r";
  const keys = ["execute", "deepen", "verify", "pivot", "expand"];
  const byKey = new Map((directions || []).map((d) => [d.key, d]));
  const counts = keys.map((k) => Number(byKey.get(k)?.count || 0));
  const maxVal = Math.max(1, ...counts);
  const size = 236;
  const cx = size / 2;
  const cy = size / 2;
  const maxR = 76;
  const pt = (i, r) => {
    const angle = -Math.PI / 2 + (i * 2 * Math.PI) / keys.length;
    return [cx + Math.cos(angle) * r, cy + Math.sin(angle) * r];
  };
  const svg = svgEl("svg", {
    viewBox: `0 0 ${size} ${size}`,
    width: String(size),
    height: String(size),
    class: "audit-choice-radar",
    role: "img",
    "aria-label": isP5 ? "五维决策星盘" : "五视角分布雷达图",
  });
  for (const [idx, lv] of [0.33, 0.66, 1].entries()) {
    const pts = keys.map((_, i) => pt(i, maxR * lv).map((v) => v.toFixed(1)).join(",")).join(" ");
    svg.append(svgEl("polygon", {
      points: pts,
      fill: isP5 && idx === 2 ? "rgba(230,0,18,0.12)" : "none",
      stroke: isP5 ? (idx === 2 ? "#ffffff" : "rgba(230,0,18,0.55)") : "var(--line)",
      "stroke-width": isP5 && idx === 2 ? "2" : "1",
    }));
  }
  keys.forEach((k, i) => {
    const [x2, y2] = pt(i, maxR);
    const [lx, ly] = pt(i, maxR + 22);
    svg.append(svgEl("line", {
      x1: String(cx),
      y1: String(cy),
      x2: x2.toFixed(1),
      y2: y2.toFixed(1),
      stroke: isP5 ? "rgba(255,255,255,0.28)" : "var(--line-soft)",
      "stroke-width": "1",
    }));
    const lbl = svgEl("text", {
      x: lx.toFixed(1),
      y: (ly + 4).toFixed(1),
      "text-anchor": "middle",
      fill: isP5 ? "#ffd60a" : "var(--fg)",
      "font-size": "11.5",
      "font-weight": isP5 ? "800" : "600",
    });
    const item = byKey.get(k);
    const plain = item?.label || k;
    lbl.textContent = isP5 && item?.icon ? `${item.icon} ${plain}` : plain;
    svg.append(lbl);
  });
  const dataPts = counts.map((cnt, i) => pt(i, maxR * (cnt > 0 ? Math.max(0.2, cnt / maxVal) : 0.1)));
  svg.append(svgEl("polygon", {
    points: dataPts.map((p) => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" "),
    fill: isP5 ? "rgba(255,214,10,0.28)" : "color-mix(in srgb, var(--primary) 22%, transparent)",
    stroke: isP5 ? "#ffd60a" : "var(--primary)",
    "stroke-width": "2.2",
  }));
  dataPts.forEach((p) => {
    svg.append(svgEl("circle", {
      cx: p[0].toFixed(1),
      cy: p[1].toFixed(1),
      r: "4",
      fill: isP5 ? "#e60012" : "var(--primary)",
      stroke: isP5 ? "#ffffff" : "var(--surface)",
      "stroke-width": "1.5",
    }));
  });
  return svg;
}

function renderTraces(data, st) {
  const pct = (v) => (v == null ? "—" : `${(Number(v) * 100).toFixed(0)}%`);
  const ms = (v) => (v == null ? "—" : v >= 1000 ? `${(v / 1000).toFixed(1)}s` : `${Math.round(v)}ms`);
  const s = data?.suggestions || {};
  const c = data?.compaction || {};
  const t = data?.truncation || {};
  const e = data?.effort_policy || {};
  const m = data?.mcp_discovery || {};
  const r = data?.recovery || {};
  const sch = data?.schedules || {};
  const rem = data?.remote_and_sandbox || {};

  // 压缩后重读率由内核健康统一归属（若已加载同作用域的会话/跨会话数据则直接带出）
  const compReread = st?.scope === "session"
    ? st?.singleData?.context_roi?.post_compaction_reread_rate
    : st?.multiData?.context_roi_summary?.post_compaction_reread_rate;

  const kpis = h("div.audit-kpi-grid", {},
    h("div.audit-kpi-card", {}, h("div.audit-kpi-label", {}, "上下文压缩"), h("div.audit-kpi-val", {}, `${c.count ?? 0} 次`), compReread != null ? h("div.dim.audit-meta", {}, `压缩后重读 ${pct(compReread)}`) : null),
    h("div.audit-kpi-card", {}, h("div.audit-kpi-label", {}, "截断 / 输出过滤"), h("div.audit-kpi-val", {}, `${t.read_budget_capped_count ?? 0} / ${t.output_filtered_count ?? 0}`), h("div.dim.audit-meta", {}, `截断后回读 ${pct(t.reread_after_cap_rate)}`)),
    h("div.audit-kpi-card", {}, h("div.audit-kpi-label", {}, "推理升档策略"), h("div.audit-kpi-val", {}, `${e.escalations ?? 0} / ${e.total ?? 0}`)),
    h("div.audit-kpi-card", {}, h("div.audit-kpi-label", {}, "MCP 检索 / 解析"), h("div.audit-kpi-val", {}, `${m.searches ?? 0} / ${m.resolutions ?? 0}`)),
    h("div.audit-kpi-card", {}, h("div.audit-kpi-label", {}, "异常恢复"), h("div.audit-kpi-val", {}, `${r.attempts ?? 0} 次`)),
    h("div.audit-kpi-card", {}, h("div.audit-kpi-label", {}, "定时触发 / 远端连接"), h("div.audit-kpi-val", {}, `${sch.triggered ?? 0} / ${rem.remote_connects ?? 0}`)),
  );

  const compMetric = compReread != null
    ? `均耗时 ${ms(c.avg_duration_ms)} · 重读 ${pct(compReread)}`
    : `均耗时 ${ms(c.avg_duration_ms)}`;

  const rows = [
    ["上下文压缩", `共 ${c.count ?? 0} 次 · 压缩 ${c.summarized_messages ?? 0} 条 · 保留 ${c.kept_messages ?? 0} 条`, compMetric],
    ["截断与输出过滤", `输出过滤 ${t.output_filtered_count ?? 0} · 读取预算截断 ${t.read_budget_capped_count ?? 0} · 节省 ${t.chars_saved ?? 0} 字符`, `截断后回读 ${pct(t.reread_after_cap_rate)}`],
    ["推理档位策略", `评估 ${e.total ?? 0} · 升档 ${e.escalations ?? 0} · 实际生效 ${e.applied ?? 0}`, "—"],
    ["MCP 工具发现", `检索 ${m.searches ?? 0} · 发现工具 ${m.total_tools_found ?? 0} · 解析调用 ${m.resolutions ?? 0}`, `失败 ${m.failures ?? 0}`],
    ["建议器管道", `触发曝光 ${s.shown ?? 0} 次（用户采纳漏斗归属「用户指纹」）`, s.avg_similarity != null ? `均相似度 ${pct(s.avg_similarity)}` : "—"],
    ["异常恢复", `尝试 ${r.attempts ?? 0} · 修复悬挂调用 ${r.dangling_calls_repaired ?? 0} · 未知 ${r.unknown_calls ?? 0}`, "—"],
    ["定时任务", `触发 ${sch.triggered ?? 0} · 完成 ${sch.completed ?? 0} · 跳过 ${sch.skipped ?? 0} · 失败 ${sch.failed ?? 0}`, `均漂移 ${ms(sch.avg_drift_ms)}`],
    ["远端与沙箱", `远端连接 ${rem.remote_connects ?? 0}（失败 ${rem.remote_failures ?? 0}）· 沙箱初始化 ${rem.sandbox_inits ?? 0}`, `均连接 ${ms(rem.remote_avg_connect_ms)}`],
  ];

  const table = h("div.audit-table-wrap", {},
    h("table.audit-table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Harness 子系统"), h("th", {}, "处理链路摘要"), h("th", {}, "健康指标"))),
      h("tbody", {}, ...rows.map(([name, summary, metric]) =>
        h("tr", {}, h("td", {}, name), h("td", {}, summary), h("td", {}, metric))
      ))
    )
  );
  return h("div.audit-choices-root", {}, kpis, table);
}

function renderChoices(data, st) {
  const isP5 = document.documentElement.dataset.skin === "p5r";
  const root = h("div.audit-choices-root");
  const total = Number(data?.total || 0);
  const dirs = Array.isArray(data?.directions) ? data.directions : [];
  const top = data?.top_direction || null;
  const p50Raw = data?.median_latency_ms ?? data?.avg_latency_ms;
  const avgLat = p50Raw != null ? `${(p50Raw / 1000).toFixed(1)}s` : "—";
  const customRate = `${Number(data?.custom_rate || 0).toFixed(0)}%`;

  const kpi = (label, value, sub) =>
    h("div.audit-choice-kpi", {},
      h("div.audit-choice-kpi-label", {}, label),
      h("div.audit-choice-kpi-val", {}, value),
      h("div.audit-choice-kpi-sub", {}, sub));

  root.append(
    h("div.audit-choice-kpis", {},
      kpi("累计决策记录", String(total), `指纹画像：${data?.persona || "待观察"}`),
      kpi("主导视角", top ? (isP5 ? `${top.icon} ${top.label}` : top.label) : "待采样", top ? `占比 ${top.share}%` : "选择一次建议即可生成"),
      kpi("决策耗时（中位数 P50）", avgLat, "仅计可见时长 · 已剔除 >2m"),
      kpi("点选后补充 / 自主", `${data?.extended_count || 0} / ${data?.custom_count || 0}`, `自主输入率 ${customRate}`))
  );

  const funnelItems = [
    [isP5 ? "★ 直接采纳" : "直接采纳", data?.picked_count || 0],
    [isP5 ? "✦ 点选补充" : "点选补充", data?.extended_count || 0],
    [isP5 ? "✎ 手打改写" : "手打改写", data?.rewritten_count || 0],
    [isP5 ? "◆ 自主输入" : "自主输入", data?.custom_count || 0],
    [isP5 ? "× 忽略" : "忽略", data?.ignored_count || 0],
  ];
  root.append(
    h("div.audit-choice-funnel", {},
      ...funnelItems.map(([lbl, num]) =>
        h("div.audit-choice-funnel-item", {},
          h("div.audit-choice-funnel-num", {}, String(num)),
          h("div.audit-choice-funnel-lbl", {}, lbl))))
  );

  const radarCard = h("div.audit-card.audit-choice-card", {},
    h("div.audit-card-head", {},
      h("strong", {}, isP5 ? "五维决策星盘" : "五视角分布雷达图"),
      h("span.dim", {}, data?.persona || "待观察")),
    h("div.audit-choice-radar-wrap", {}, renderChoiceRadarSvg(dirs)));

  const sortedDirs = [...dirs].sort((a, b) => (b.count || 0) - (a.count || 0));
  const tableRows = sortedDirs.map((d) => {
    const pct = Math.max(0, Math.min(100, Number(d.share || 0)));
    const lat = d.avg_latency_ms != null ? `${(d.avg_latency_ms / 1000).toFixed(1)}s` : "—";
    const nameText = isP5 ? `${d.icon || ""} ${d.label}` : d.label;
    return h("tr", {},
      h("td", {}, h("span.audit-choice-dir", {}, nameText.trim())),
      h("td", {}, `${d.count || 0} 次`),
      h("td", {},
        h("div.audit-choice-bar", {},
          h("div.audit-choice-track", {}, h("div.audit-choice-fill", { style: `width:${pct}%` })),
          h("span", {}, `${pct}%`))),
      h("td.dim", {}, lat),
      h("td.dim", {}, d.tag || "未触发"));
  });

  const tableCard = h("div.audit-card.audit-choice-card", {},
    h("div.audit-card-head", {},
      h("strong", {}, "五视角统计表"),
      h("span.dim", {}, "按命中次数排序")),
    h("div.audit-table-wrap", {},
      h("table.audit-table", {},
        h("thead", {}, h("tr", {},
          h("th", {}, "视角"),
          h("th", {}, "命中"),
          h("th", {}, "占比"),
          h("th", {}, "平均耗时"),
          h("th", {}, "标签"))),
        h("tbody", {}, ...tableRows))));

  root.append(h("div.audit-choice-grid", {}, radarCard, tableCard));

  const recent = Array.isArray(data?.recent) ? data.recent : [];
  const activeFilter = st.choiceFilter || "all";
  const iconByDir = new Map(dirs.map((d) => [d.key, d.icon || ""]));
  const filterBtns = [
    { key: "all", label: `全部 (${total})` },
    ...dirs.map((d) => ({ key: d.key, label: `${isP5 && d.icon ? `${d.icon} ` : ""}${d.label} (${d.count || 0})` })),
  ].map((f) =>
    h("button.audit-choice-filter" + (activeFilter === f.key ? ".active" : ""), {
      type: "button",
      onclick: () => { st.choiceFilter = f.key; st.rerender(); },
    }, f.label)
  );

  const filtered = activeFilter === "all"
    ? recent
    : recent.filter((r) => r.direction === activeFilter);

  const logItems = filtered.length
    ? filtered.map((rec) => {
        const skipped = Array.isArray(rec.skipped_labels) && rec.skipped_labels.length
          ? `未选：${rec.skipped_labels.join(" / ")}`
          : "";
        const lat = rec.latency_ms != null ? `${(rec.latency_ms / 1000).toFixed(1)}s` : "";
        return h("div.audit-choice-log-row", {},
          h("div.audit-choice-log-top", {},
            h("span.audit-choice-dir", {}, (() => {
              const rawLbl = rec.direction_label || rec.direction || "自主";
              const ic = iconByDir.get(rec.direction) || "";
              return isP5 && ic ? `${ic} ${rawLbl}` : rawLbl;
            })()),
            h("span.dim", {}, [rec.session_title || rec.session_id || "会话", lat].filter(Boolean).join(" · "))),
          h("div.audit-choice-log-text", {}, rec.selected_text || "—"),
          skipped ? h("div.dim.audit-choice-log-skip", {}, skipped) : null);
      })
    : [h("div.dim.audit-empty", {}, "暂无选择记录——在对话中选择下一步建议后会自动出现在这里。")];

  root.append(
    h("div.audit-card.audit-choice-card", {},
      h("div.audit-card-head", {},
        h("strong", {}, "选择记录明细"),
        h("div.audit-choice-filters", {}, ...filterBtns)),
      h("div.audit-choice-logs", {}, ...logItems))
  );

  return root;
}

export function createAuditPanel(getSessionId) {
  const el = h("section.panel.audit-panel", { tabIndex: -1 });
  const content = h("div.audit-scroll");
  const st = {
    pillar: "model", // "model" (模型审计) | "harness" (内核健康) | "user" (用户指纹)
    scope: "session", // 全局作用域："session" | "7d" | "14d" | "30d" | "all"
    lastMultiScope: "14d",
    multiView: "overall",
    redact: "standard",
    since: "14d",
    archetype: "",
    knownArchetypes: new Set(),
    overrideSessionId: "",
    includeApproval: false,
    compareOpen: false,
    compareDate: "",
    compareFromCommit: "",
    compareToCommit: "",
    compareModel: "",
    compareFromVer: "",
    compareToVer: "",
    compareResult: null,
    compareError: "",
    singleData: null,
    multiData: null,
    choicesData: null,
    tracesData: null,
    choiceFilter: "all",
    rerender: draw,
    drilldownSession: (sid) => {
      if (!sid) return;
      st.overrideSessionId = sid;
      st.pillar = "model";
      st.scope = "session";
      refresh();
    },
    exitDrilldown: () => {
      st.overrideSessionId = "";
      st.pillar = "model";
      st.scope = st.lastMultiScope || "14d";
      st.since = st.scope;
      refresh();
    },
  };

  function drawHeader() {
    const scopeSelect = h(
      "select.audit-select",
      {
        title: "全局作用域（同时作用于模型审计、内核健康与用户指纹）",
        onchange: (e) => {
          st.overrideSessionId = "";
          st.scope = e.target.value;
          if (st.scope !== "session") {
            st.lastMultiScope = st.scope;
            st.since = st.scope;
          }
          refresh();
        },
      },
      h("option", { value: "session" }, "本会话"),
      h("option", { value: "7d" }, "近 7 天"),
      h("option", { value: "14d" }, "近 14 天"),
      h("option", { value: "30d" }, "近 30 天"),
      h("option", { value: "all" }, "全部")
    );
    scopeSelect.value = st.scope;

    const redactSelect =
      st.pillar === "model" && st.scope === "session"
        ? (() => {
            const sel = h(
              "select.audit-select",
              {
                title: "脱敏档位",
                onchange: (e) => {
                  st.redact = e.target.value;
                  refresh();
                },
              },
              h("option", { value: "standard" }, "标准脱敏"),
              h("option", { value: "strict" }, "严格脱敏")
            );
            sel.value = st.redact;
            return sel;
          })()
        : null;

    const archSelect =
      st.pillar === "model" && st.scope !== "session"
        ? (() => {
            const knownArch = new Set(st.knownArchetypes);
            for (const a of Object.keys(st.multiData?.by_archetype || {})) {
              knownArch.add(a);
            }
            if (st.archetype) knownArch.add(st.archetype);
            const sel = h(
              "select.audit-select",
              {
                title: "任务类型筛选",
                onchange: (e) => {
                  st.archetype = e.target.value;
                  refresh();
                },
              },
              h("option", { value: "" }, "全部类型"),
              ...[...knownArch].sort().map((a) => h("option", { value: a }, a))
            );
            sel.value = st.archetype || "";
            return sel;
          })()
        : null;

    return h(
      "header",
      {},
      h(
        "div.segments",
        {},
        h("button" + (st.pillar === "model" ? ".active" : ""), { type: "button", onclick: () => { st.pillar = "model"; refresh(); } }, "模型审计"),
        h("button" + (st.pillar === "harness" ? ".active" : ""), { type: "button", onclick: () => { st.overrideSessionId = ""; st.pillar = "harness"; refresh(); } }, "内核健康"),
        h("button" + (st.pillar === "user" ? ".active" : ""), { type: "button", onclick: () => { st.overrideSessionId = ""; st.pillar = "user"; refresh(); } }, "用户指纹")
      ),
      h("span.spacer"),
      ...(archSelect ? [archSelect] : []),
      ...(redactSelect ? [redactSelect] : []),
      scopeSelect,
      iconButton("refresh", "刷新审计统计", () => refresh())
    );
  }

  function draw() {
    el.replaceChildren(drawHeader(), content);
    if (st.pillar === "model") {
      if (st.scope === "session") {
        if (!st.singleData) content.replaceChildren(h("div.dim.audit-empty", {}, "暂无可展示的本会话模型审计数据。"));
        else content.replaceChildren(renderSingle(st.singleData, st));
      } else {
        if (!st.multiData) content.replaceChildren(h("div.dim.audit-empty", {}, "暂无跨会话模型审计数据。"));
        else content.replaceChildren(renderMulti(st.multiData, st));
      }
    } else if (st.pillar === "harness") {
      if (!st.tracesData) content.replaceChildren(h("div.dim.audit-empty", {}, "暂无内核健康数据。"));
      else content.replaceChildren(renderTraces(st.tracesData, st));
    } else {
      if (!st.choicesData) content.replaceChildren(h("div.dim.audit-empty", {}, "暂无用户指纹数据。"));
      else content.replaceChildren(renderChoices(st.choicesData, st));
    }
  }

  async function refresh() {
    content.replaceChildren(h("div.dim.audit-empty", {}, "加载审计统计中…"));
    try {
      const sid = st.overrideSessionId || getSessionId();
      if (st.pillar === "model") {
        if (st.scope === "session") {
          if (!sid) {
            st.singleData = null;
            return draw();
          }
          st.singleData = await fetchAuditData(sid, st.redact);
        } else {
          st.since = st.scope;
          st.multiData = await fetchMultiAuditData(st.scope, st.archetype);
          for (const a of Object.keys(st.multiData?.by_archetype || {})) {
            st.knownArchetypes.add(a);
          }
        }
      } else if (st.pillar === "harness") {
        if (st.scope === "session") {
          st.tracesData = sid ? await fetchTracesAuditData("all", sid, true) : null;
        } else {
          st.tracesData = await fetchTracesAuditData(st.scope, "", false);
        }
      } else {
        if (st.scope === "session") {
          st.choicesData = sid ? await fetchChoicesAuditData("all", sid) : null;
        } else {
          st.choicesData = await fetchChoicesAuditData(st.scope, "");
        }
      }
      draw();
    } catch (err) {
      content.replaceChildren(h("div.error.audit-empty", {}, err.message || String(err)));
    }
  }

  draw();
  return { el, refresh };
}
