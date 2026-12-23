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

function makeBarRow(label, valueText, ratio, color) {
  return h(
    "div.audit-bar-row",
    {},
    h("span.audit-bar-label", { title: label }, label),
    h("div.audit-bar-track", {}, h("div", { style: `width:${Math.max(0, Math.min(100, ratio * 100))}%;background:${color}` })),
    h("span.audit-bar-val", { style: "width:auto;min-width:58px" }, valueText)
  );
}

function appendBehavior(root, models) {
  const rows = Object.entries(models || {}).sort((a, b) => b[1].tool_requests - a[1].tool_requests);
  if (!rows.length) return;
  const section = h("section.audit-card", {}, h("h4", {}, "模型行为对比"),
    h("div.dim", {}, "比例按发起工具调用的请求计算。含子代理，命令按执行模型和首个命令前缀统计。"));
  const ranked = (counts) => Object.entries(counts).sort((a, b) => b[1] - a[1]);
  for (const [model, r] of rows) {
    const n = r.tool_requests;
    const rate = (count) => n ? `${count}/${n} · ${(100 * count / n).toFixed(1)}%` : "—";
    section.append(h("h4", {}, model),
      h("div.dim", {}, `决策 ${r.requests} 次（子代理 ${r.child_requests}） · 工具请求 ${n} 次`),
      makeBarRow("发起委派", rate(r.subagent_requests), r.subagent_requests / (n || 1), "var(--blue)"),
      makeBarRow("单次多工具", rate(r.multi_requests), r.multi_requests / (n || 1), "var(--blue)"),
      makeBarRow("并行调度", rate(r.parallel_requests), r.parallel_requests / (n || 1), "var(--green)"),
      h("div.dim", {}, `请求子代理 ${r.subagent_calls} 次 · 同批多个子代理 ${r.parallel_subagent_requests} 次 · 并行 ${r.parallel_batches} 批`));
    const tools = ranked(r.tools);
    if (tools.length) section.append(h("div", {}, tools.slice(0, 8).map(([k, v]) => `${k} ×${v}`).join(" · ")));
    const commands = ranked(r.commands);
    if (!commands.length) continue;
    const table = h("table.audit-table", {}, h("thead", {}, h("tr", {},
      ...["命令前缀", "执行", "并行批次内"].map(t => h("th", {}, t)))));
    const body = h("tbody");
    const addRows = entries => entries.forEach(([name, count]) => body.append(h("tr", {},
      h("td", {}, h("code", {}, name)), h("td", {}, String(count)), h("td", {}, String(r.parallel_commands[name] ?? 0)))));
    addRows(commands.slice(0, 8));
    table.append(body);
    section.append(table);
    if (commands.length > 8) {
      const more = h("button", { type: "button", onclick: () => { addRows(commands.slice(8)); more.remove(); } }, `展开全部 ${commands.length} 种命令`);
      section.append(more);
    }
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

function renderMulti(multi) {
  const root = h("div.audit-body");
  root.append(
    h("div.dim.audit-meta", {}, `扫描会话：${multi.scope.session_count} · 时间窗口：${multi.scope.since_days ? `近 ${multi.scope.since_days} 天` : "全部"}`)
  );
  appendBehavior(root, multi.model_behavior);
  appendModels(root, multi.by_model);
  const t1 = h("section.audit-card", {}, h("h4", {}, "每日趋势"));
  if ((multi.trend || []).length) {
    t1.append(
      h(
        "table.audit-table",
        {},
        h("thead", {}, h("tr", {}, h("th", {}, "日期"), h("th", {}, "会话"), h("th", {}, "均主动"), h("th", {}, "失败率"), h("th", {}, "缓存"), h("th", {}, "发现"))),
        h(
          "tbody",
          {},
          ...multi.trend.slice(-14).map((r) =>
            h(
              "tr",
              {},
              h("td", {}, r.day),
              h("td", {}, String(r.sessions)),
              h("td", {}, fmtMs(r.avg_active_ms)),
              h("td", {}, `${Math.round(r.cmd_fail_rate * 100)}%`),
              h("td", {}, r.cache_hit_rate != null ? `${Math.round(r.cache_hit_rate * 100)}%` : "—"),
              h("td", {}, String(r.findings_count))
            )
          )
        )
      )
    );
  } else {
    t1.append(h("div.dim", {}, "窗口内暂无会话。"));
  }
  root.append(t1);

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

  return root;
}

/** 创建可挂载进 Layout 的「审计」侧边面板。 */
export function createAuditPanel(getSessionId) {
  const el = h("section.panel.audit-panel", { tabIndex: -1 });
  const content = h("div.audit-scroll");
  const st = {
    mode: "single",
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
      else content.replaceChildren(renderMulti(st.multiData));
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
