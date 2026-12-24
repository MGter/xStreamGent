// Web 端会话审计与统计图表模块（设计 0010 §7.1–§7.3）。
// 外部 ES 模块加载，严格遵守 _CSP（无内联脚本、零外部依赖）。
import { h, icon, iconButton } from "./util.js";

export async function fetchAuditData(sessionId, redact = "standard") {
  const res = await fetch(
    `/api/audit/data?session=${encodeURIComponent(sessionId)}&redact=${encodeURIComponent(redact)}`,
    { credentials: "same-origin" }
  );
  if (!res.ok) throw new Error(`读取审计数据失败（HTTP ${res.status}）`);
  return res.json();
}

export async function fetchMultiAuditData(since = "14d") {
  const res = await fetch(`/api/audit/multi?since=${encodeURIComponent(since)}`, {
    credentials: "same-origin",
  });
  if (!res.ok) throw new Error(`读取跨会话统计失败（HTTP ${res.status}）`);
  return res.json();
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
    ["LLM/工具", fmtMs(m.llmMsPerTool)],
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
  root.append(
    h(
      "div.audit-meta.dim",
      {},
      `完整度：${audit.data_completeness} · 审核：${audit.review.status} · 并发加速：${tm.speedup?.tool_parallel ?? 1}×`
    )
  );

  // C1 KPI 卡片
  const kpis = [
    ["主动总耗时", fmtMs(tm.active_ms)],
    ["审批等待", fmtMs(tm.approval_wait_ms)],
    ["合计 Token", (tc.combined?.total_tokens ?? 0).toLocaleString()],
    ["缓存命中", cacheRate],
    ["工具成功", `${toolOkRate} (${tools.ok}/${tools.total})`],
    ["命令成功", `${cmdOkRate} (${cmds.ok}/${cmds.total})`],
    ["健康评分", `${audit.diagnostics.health_score}/100`],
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

  // 子代理
  if ((audit.subagents.tree || []).length || audit.subagents.swarm) {
    const subCard = h("section.audit-card", {}, h("h4", {}, "子代理与蜂群"));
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

  // 确定性审核发现（R01-R12）
  const diagCard = h("section.audit-card", {}, h("h4", {}, `日志审核发现（R01–R12 · ${audit.diagnostics.findings.length}）`));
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

function renderModelDetail(name, d) {
  const root = h("div.audit-body");
  const hit = d.cache_hit_rate != null ? `${Math.round(d.cache_hit_rate * 100)}%` : "—";
  const c = d.cost ? `${d.cost.currency} ${Number(d.cost.total_cost).toFixed(4)}` : "未定价";
  const cpt = d.cost && d.cost_per_tool != null ? `${d.cost.currency} ${Number(d.cost_per_tool).toFixed(4)}` : "—";
  const p = d.price;
  const rates = p
    ? `单价（${p.currency} / 百万 Token）：${[p.input_per_million, p.cached_input_per_million ?? p.input_per_million, p.output_per_million].map((n) => +n.toPrecision(10)).join(" / ")}`
    : "单价：未定价";

  root.append(h("div.dim.audit-meta", {}, `${name} · ${rates}`));
  const kpis = [
    ["会话数", String(d.sessions ?? 0)],
    ["请求 / 失败", `${d.calls ?? 0} / ${d.errors ?? 0}`],
    ["工具调用", String(d.tool_calls ?? 0)],
    ["均耗时", fmtMs(d.avg_duration_ms)],
    ["合计 Token", (d.total_tokens || 0).toLocaleString()],
    ["缓存命中", hit],
    ["估算费用", c],
    ["费用 / 工具", cpt],
  ];
  root.append(
    h(
      "div.audit-kpis",
      {},
      ...kpis.map(([k, v]) => h("div.audit-card.audit-kpi", {}, h("div.dim.audit-kpi-label", {}, k), h("div.audit-kpi-val", {}, v)))
    )
  );

  const beh = d.behavior;
  if (beh) {
    const n = beh.tool_requests || 0;
    const rate = (count) => (n ? `${count}/${n} · ${((100 * count) / n).toFixed(1)}%` : "—");
    root.append(
      h(
        "section.audit-card",
        {},
        h("h4", {}, "行为调度"),
        h("div.dim.audit-meta", {}, `决策 ${beh.requests} 次（子代理 ${beh.child_requests}） · 工具请求 ${n} 次`),
        makeBarRow("发起委派", rate(beh.subagent_requests), beh.subagent_requests / (n || 1), "var(--blue)", "wide"),
        makeBarRow("单次多工具", rate(beh.multi_requests), beh.multi_requests / (n || 1), "var(--blue)", "wide"),
        makeBarRow("并行调度", rate(beh.parallel_requests), beh.parallel_requests / (n || 1), "var(--green)", "wide"),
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
    root.append(renderModelDetail(view, details[view]));
    return root;
  }

  const O = multi.overall || {};
  const sw = multi.skill_window || {};
  const metaParts = [
    `扫描会话：${multi.scope.session_count}` + (O.full_sessions != null ? `（full ${O.full_sessions} / legacy ${O.legacy_sessions}）` : ""),
    `窗口：${multi.scope.since_days ? `近 ${multi.scope.since_days} 天` : "全部"}`,
  ];
  if (sw.required_sessions) metaParts.push(`Skill 窗口：${sw.valid_sessions || 0}/${sw.required_sessions}`);
  root.append(h("div.dim.audit-meta", {}, metaParts.join(" · ")));

  const costs = Object.entries(O.costs_by_currency || {}).map(([c, v]) => `${c} ${Number(v).toFixed(4)}`).join(", ") || "—";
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

  // 模型横向对比（每模型一行，点击行下钻）
  if (modelNames.length) {
    root.append(
      makeExpandableTable(
        "模型横向对比（点击查看该模型详情）",
        ["模型", "请求", "工具/步", "LLM/工具", "缓存", "并行", "纯todo", "思考", "费用", "$/工具"],
        modelNames.map((name) => [name, details[name]]),
        ([name, d]) => {
          const beh = d.behavior || {};
          const bm = behMetrics(beh);
          const tr = beh.tool_requests || 0;
          const par = tr ? `${Math.round((100 * (beh.parallel_requests || 0)) / tr)}%` : "—";
          const todoPct = bm.todoOnlyRate != null ? `${Math.round(bm.todoOnlyRate * 100)}%` : "—";
          const reasPct = bm.reasTokShare != null ? `${Math.round(bm.reasTokShare * 100)}%` : "—";
          const c = d.cost ? `${d.cost.currency} ${Number(d.cost.total_cost).toFixed(4)}` : "—";
          const cpt = d.cost && d.cost_per_tool != null ? `${d.cost.currency} ${Number(d.cost_per_tool).toFixed(4)}` : "—";
          return h(
            "tr.audit-row-click",
            { onclick: () => { state.multiView = name; state.rerender(); } },
            h("td", {}, h("code", {}, name)),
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
        },
        "暂无模型记录。",
        12
      )
    );
  }

  // 每日趋势
  root.append(
    makeExpandableTable(
      "每日趋势",
      ["日期", "会话", "均主动", "失败率", "缓存", "发现"],
      (multi.trend || []).slice(-14),
      (r) =>
        h(
          "tr",
          {},
          h("td", {}, r.day),
          h("td", {}, String(r.sessions)),
          h("td", {}, fmtMs(r.avg_active_ms)),
          h("td", {}, `${Math.round(r.cmd_fail_rate * 100)}%`),
          h("td", {}, r.cache_hit_rate != null ? `${Math.round(r.cache_hit_rate * 100)}%` : "—"),
          h("td", {}, String(r.findings_count))
        ),
      "窗口内暂无会话。",
      14
    )
  );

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
export function createAuditPanel(getSessionId) {
  const el = h("section.panel.audit-panel", { tabIndex: -1 });
  const content = h("div.audit-scroll");
  const st = {
    mode: "single",
    multiView: "overall",
    redact: "standard",
    since: "14d",
    includeApproval: false,
    singleData: null,
    multiData: null,
    rerender: draw,
  };

  function drawHeader() {
    const select =
      st.mode === "single"
        ? h(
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
          )
        : h(
            "select.audit-select",
            {
              title: "时间窗口",
              onchange: (e) => {
                st.since = e.target.value;
                refresh();
              },
            },
            h("option", { value: "7d" }, "近 7 天"),
            h("option", { value: "14d" }, "近 14 天"),
            h("option", { value: "30d" }, "近 30 天"),
            h("option", { value: "all" }, "全部")
          );
    select.value = st.mode === "single" ? st.redact : st.since;
    return h(
      "header",
      {},
      h(
        "div.segments",
        {},
        h("button" + (st.mode === "single" ? ".active" : ""), { type: "button", onclick: () => { st.mode = "single"; refresh(); } }, "本会话"),
        h("button" + (st.mode === "multi" ? ".active" : ""), { type: "button", onclick: () => { st.mode = "multi"; refresh(); } }, "跨会话 RSI")
      ),
      h("span.spacer"),
      select,
      iconButton("refresh", "刷新审计统计", () => refresh())
    );
  }

  function draw() {
    el.replaceChildren(drawHeader(), content);
    if (st.mode === "single") {
      if (!st.singleData) content.replaceChildren(h("div.dim.audit-empty", {}, "暂无可展示的会话审计数据。"));
      else content.replaceChildren(renderSingle(st.singleData, st));
    } else {
      if (!st.multiData) content.replaceChildren(h("div.dim.audit-empty", {}, "暂无跨会话数据。"));
      else content.replaceChildren(renderMulti(st.multiData, st));
    }
  }

  async function refresh() {
    content.replaceChildren(h("div.dim.audit-empty", {}, "加载审计统计中…"));
    try {
      if (st.mode === "single") {
        const sid = getSessionId();
        if (!sid) {
          st.singleData = null;
          return draw();
        }
        st.singleData = await fetchAuditData(sid, st.redact);
      } else {
        st.multiData = await fetchMultiAuditData(st.since);
      }
      draw();
    } catch (err) {
      content.replaceChildren(h("div.error.audit-empty", {}, err.message || String(err)));
    }
  }

  draw();
  return { el, refresh };
}
