// Web 端会话审计与统计图表模块（设计 0010 §7.3）。
// 外部 ES 模块加载，严格遵守 _CSP（无内联脚本、零外部依赖）。

export async function fetchAuditData(sessionId, redact = "standard") {
  const res = await fetch(`/api/audit/data?session=${encodeURIComponent(sessionId)}&redact=${encodeURIComponent(redact)}`, {
    credentials: "same-origin",
  });
  if (!res.ok) throw new Error(`读取审计数据失败（HTTP ${res.status}）`);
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

export function renderAuditSummaryElement(audit) {
  const wrap = document.createElement("div");
  wrap.className = "audit-panel";

  const head = document.createElement("div");
  head.className = "audit-head";
  const title = document.createElement("h3");
  title.textContent = `会话审计 · 健康分 ${audit.diagnostics.health_score}/100`;
  head.append(title);

  const actions = document.createElement("div");
  actions.className = "audit-actions";
  for (const [fmt, label] of [["html", "HTML 图表"], ["json", "JSON"], ["md", "Markdown"], ["bundle", "证据包"]]) {
    const a = document.createElement("a");
    a.href = auditExportUrl(audit.session.id, fmt);
    a.textContent = `下载 ${label}`;
    a.className = "audit-btn";
    actions.append(a);
  }
  head.append(actions);
  wrap.append(head);

  const meta = document.createElement("p");
  meta.className = "dim";
  const tm = audit.timing;
  const hit = audit.context_and_cache.cache_hit_rate;
  meta.textContent = `主动 ${fmtMs(tm.active_ms)} · 审批 ${fmtMs(tm.approval_wait_ms)} · 命令 ${audit.commands.ok}/${audit.commands.total} 成功 · 缓存 ${hit != null ? Math.round(hit * 100) + "%" : "—"} · 完整度 ${audit.data_completeness}`;
  wrap.append(meta);

  const br = tm.exclusive_breakdown_ms || {};
  const llm = (br.llm_ttft || 0) + (br.llm_reasoning || 0) + (br.llm_generation || 0) + (br.llm_retry || 0);
  const tool = Object.entries(br).filter(([k]) => k.startsWith("tool_")).reduce((a, [, v]) => a + v, 0);
  const harn = Object.entries(br).filter(([k]) => k.startsWith("harness_")).reduce((a, [, v]) => a + v, 0);
  const total = llm + tool + harn + (br.overhead || 0);
  if (total > 0) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 600 28");
    svg.style.width = "100%";
    let x = 0;
    for (const [val, color] of [[llm, "#6aa6ff"], [tool, "#3ecf8e"], [harn, "#b57aff"], [br.overhead || 0, "#64748b"]]) {
      if (!val) continue;
      const w = Math.max(2, (val / total) * 600);
      const r = document.createElementNS("http://www.w3.org/2000/svg", "rect");
      r.setAttribute("x", String(x));
      r.setAttribute("y", "2");
      r.setAttribute("width", String(w));
      r.setAttribute("height", "24");
      r.setAttribute("fill", color);
      svg.append(r);
      x += w;
    }
    wrap.append(svg);
  }

  const list = document.createElement("ul");
  for (const fd of audit.diagnostics.findings || []) {
    const li = document.createElement("li");
    li.textContent = `[${fd.severity}] ${fd.rule_id}: ${fd.summary}`;
    list.append(li);
  }
  if ((audit.diagnostics.findings || []).length) wrap.append(list);

  return wrap;
}
