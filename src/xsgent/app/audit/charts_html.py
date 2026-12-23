"""离线单文件自包含 HTML 交互审计仪表盘（设计 0010 §7.1–§7.3）。

零外部 CDN、纯内联 SVG + 原生 JS，双击即可在浏览器离线查看全部图表（C1–C7 / T1–T3）。
"""
# ruff: noqa: E501

from __future__ import annotations

import html
import json
from typing import Any

from xsgent.app.audit.behavior import behavior_lines

_CSS = """
:root{--bg:#0f1117;--card:#171a23;--border:#262b38;--fg:#e6e8ee;--dim:#8e95a8;--accent:#6aa6ff;--ok:#3ecf8e;--warn:#f5a623;--err:#ff5c6c;--llm:#6aa6ff;--tool:#3ecf8e;--harn:#b57aff;--appr:#f5a623;--other:#64748b}
[data-theme=light]{--bg:#f6f7fa;--card:#ffffff;--border:#e2e6ef;--fg:#181c24;--dim:#5c6478;--accent:#2563eb;--ok:#059669;--warn:#d97706;--err:#dc2626}
*{box-sizing:border-box}body{margin:0;padding:24px;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--fg);line-height:1.45}
.wrap{max-width:1280px;margin:0 auto}
header{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:18px}
h1{font-size:20px;margin:0}h2{font-size:15px;margin:0 0 12px;color:var(--fg)}
.meta{color:var(--dim);font-size:12px}
.warn-banner{background:#4b1d24;color:#ffd0d6;border:1px solid #ff5c6c;padding:8px 12px;border-radius:8px;margin-bottom:14px;font-size:13px}
button{background:var(--card);color:var(--fg);border:1px solid var(--border);padding:6px 10px;border-radius:8px;cursor:pointer;font-size:12px}
button:hover{border-color:var(--accent)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px}
.kpi .label{font-size:11px;color:var(--dim)}.kpi .val{font-size:20px;font-weight:700;margin-top:4px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:14px;margin-bottom:14px}
.full{grid-column:1/-1}
.bar-row{display:flex;align-items:center;gap:8px;font-size:12px;margin:6px 0}
.bar-label{width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--dim)}
.bar-track{flex:1;height:14px;background:rgba(128,128,128,.16);border-radius:4px;overflow:hidden;display:flex}
.bar-val{width:80px;text-align:right;font-variant-numeric:tabular-nums}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--dim);margin-top:8px}
.dot{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:middle}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{padding:6px 8px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}
th{color:var(--dim);font-weight:600}
.badge{display:inline-block;padding:1px 6px;border-radius:999px;font-size:11px;font-weight:600}
.badge.high{background:rgba(255,92,108,.18);color:var(--err)}
.badge.medium{background:rgba(245,166,35,.18);color:var(--warn)}
.badge.low{background:rgba(106,166,255,.18);color:var(--accent)}
.badge.ok{background:rgba(62,207,142,.18);color:var(--ok)}
.wf-wrap{overflow-x:auto}
.tooltip{position:fixed;pointer-events:none;background:#11141c;color:#eef1f6;border:1px solid #394053;border-radius:8px;padding:6px 10px;font-size:11px;max-width:340px;z-index:99;display:none;box-shadow:0 6px 20px rgba(0,0,0,.4)}
.detail-box{margin-top:8px;font-size:12px;color:var(--dim);white-space:pre-wrap;background:rgba(128,128,128,.08);padding:8px;border-radius:6px;display:none}
.svg-box{width:100%;height:auto;display:block}
"""

_SINGLE_JS = r"""
const D = JSON.parse(document.getElementById('audit-data').textContent);
const tip = document.getElementById('tip');
const fmtMs = v => {
  if (v == null) return '—';
  const s = v / 1000;
  if (s < 1) return Math.round(v) + 'ms';
  if (s < 60) return s.toFixed(1) + 's';
  const m = Math.floor(s / 60), r = Math.round(s % 60);
  return m + 'm' + String(r).padStart(2,'0') + 's';
};
const el = (tag, attrs = {}, text = '') => {
  const n = document.createElement(tag);
  for (const [k,v] of Object.entries(attrs)) {
    if (k === 'class') n.className = v; else if (k === 'html') n.innerHTML = v; else n.setAttribute(k, v);
  }
  if (text !== '') n.textContent = text;
  return n;
};
const svgEl = (tag, attrs = {}) => {
  const n = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k,v] of Object.entries(attrs)) n.setAttribute(k, String(v));
  return n;
};
function bindTip(node, htmlText) {
  node.addEventListener('mousemove', e => { tip.style.display='block'; tip.innerHTML=htmlText; tip.style.left=(e.clientX+12)+'px'; tip.style.top=(e.clientY+12)+'px'; });
  node.addEventListener('mouseleave', () => { tip.style.display='none'; });
}
document.getElementById('theme-btn').onclick = () => {
  const cur = document.documentElement.getAttribute('data-theme');
  document.documentElement.setAttribute('data-theme', cur === 'light' ? 'dark' : 'light');
};

// C1 KPIs
const tm = D.timing, tc = D.tokens_and_cost, cmds = D.commands, tools = D.tools, ctx = D.context_and_cache;
const toolOkRate = tools.total ? Math.round(tools.ok / tools.total * 100) + '%' : '—';
const cmdOkRate = cmds.total ? Math.round(cmds.ok / cmds.total * 100) + '%' : '—';
const cacheRate = ctx.cache_hit_rate != null ? Math.round(ctx.cache_hit_rate * 100) + '%' : '—';
const costStr = tc.cost ? (tc.cost.currency + ' ' + tc.cost.total_cost.toFixed(4)) : '—';
const kpis = [
  ['主动总耗时', fmtMs(tm.active_ms)],
  ['审批等待', fmtMs(tm.approval_wait_ms)],
  ['合计 Token', (tc.combined.total_tokens || 0).toLocaleString()],
  ['估算费用', costStr],
  ['缓存命中率', cacheRate],
  ['工具成功率', `${toolOkRate} (${tools.ok}/${tools.total})`],
  ['命令成功率', `${cmdOkRate} (${cmds.ok}/${cmds.total})`],
  ['健康评分', `${D.diagnostics.health_score}/100`],
];
const kpiRoot = document.getElementById('kpis');
for (const [k,v] of kpis) {
  const c = el('div', {class:'card kpi'});
  c.append(el('div', {class:'label'}, k), el('div', {class:'val'}, v));
  kpiRoot.append(c);
}

// C2 Runtime breakdown
let includeApproval = false;
function drawBreakdown() {
  const box = document.getElementById('c2'); box.innerHTML = '';
  const br = tm.exclusive_breakdown_ms || {};
  const llm = (br.llm_ttft||0)+(br.llm_reasoning||0)+(br.llm_generation||0)+(br.llm_retry||0);
  const tool = Object.entries(br).filter(([k])=>k.startsWith('tool_')).reduce((a,[,v])=>a+v,0);
  const harn = Object.entries(br).filter(([k])=>k.startsWith('harness_')).reduce((a,[,v])=>a+v,0);
  const other = br.overhead || 0;
  const appr = includeApproval ? (tm.approval_wait_ms || 0) : 0;
  const segs = [
    ['LLM', llm, 'var(--llm)'],
    ['工具 (墙钟)', tool, 'var(--tool)'],
    ['Harness', harn, 'var(--harn)'],
    ['其他', other, 'var(--other)'],
  ];
  if (includeApproval) segs.push(['审批等待', appr, 'var(--appr)']);
  const total = segs.reduce((a,[,v])=>a+v,0);
  if (!total) { box.append(el('div',{class:'meta'},'当前会话无持久化耗时明细（legacy 会话）。')); return; }
  const svg = svgEl('svg', {viewBox:'0 0 800 44', class:'svg-box'});
  let x = 0;
  for (const [label, val, color] of segs) {
    if (!val) continue;
    const w = Math.max(2, val / total * 800);
    const r = svgEl('rect', {x, y:6, width:w, height:32, fill:color, rx:2});
    bindTip(r, `<b>${label}</b><br>${fmtMs(val)} (${(val/total*100).toFixed(1)}%)`);
    svg.append(r); x += w;
  }
  box.append(svg);
  const leg = el('div', {class:'legend'});
  for (const [label, val, color] of segs) {
    const it = el('span'); it.innerHTML = `<span class="dot" style="background:${color}"></span>${label} ${fmtMs(val)} (${(val/total*100).toFixed(1)}%)`;
    leg.append(it);
  }
  box.append(leg);
  // Tool activity sub-breakdown
  const sub = ['reading','searching','editing','executing','verifying','mcp','delegating','other']
    .map(k => [k, br['tool_'+k]||0]).filter(([,v])=>v>0);
  if (sub.length) {
    const sMax = Math.max(...sub.map(([,v])=>v), 1);
    for (const [k,v] of sub) {
      const row = el('div', {class:'bar-row'});
      row.append(el('div',{class:'bar-label'}, 'tool · '+k));
      const tr = el('div',{class:'bar-track'});
      tr.append(el('div',{style:`width:${v/sMax*100}%;background:var(--tool)`}));
      row.append(tr, el('div',{class:'bar-val'}, fmtMs(v)));
      box.append(row);
    }
  }
}
document.getElementById('toggle-appr').onclick = () => { includeApproval = !includeApproval; drawBreakdown(); };
drawBreakdown();

// C3 Waterfall
const wfBox = document.getElementById('c3');
const wfDetail = document.getElementById('c3-detail');
const spans = (D.timeline || []).slice(0, 180);
if (!spans.length) {
  wfBox.append(el('div',{class:'meta'},'无时间轴 Span（legacy 会话或未记录工具/LLM 耗时）。'));
} else {
  const maxT = Math.max(...spans.map(s => s.end_ms), 1);
  const rowH = 18, padL = 130, width = 900, height = Math.max(80, spans.length * rowH + 26);
  const svg = svgEl('svg', {viewBox:`0 0 ${width} ${height}`, class:'svg-box'});
  const colorMap = {llm:'var(--llm)',reading:'#38bdf8',searching:'#22d3ee',editing:'#a78bfa',executing:'#34d399',verifying:'#10b981',mcp:'#f472b6',delegating:'#fb923c',other:'var(--other)'};
  spans.forEach((s, i) => {
    const y = 18 + i * rowH;
    const tx = svgEl('text', {x:4, y:y+12, fill:'var(--dim)', 'font-size':10});
    tx.textContent = (s.label||'').slice(0, 18);
    svg.append(tx);
    const sx = padL + (s.start_ms / maxT) * (width - padL - 12);
    const sw = Math.max(3, ((s.end_ms - s.start_ms) / maxT) * (width - padL - 12));
    const isErr = !['ok','dedup_hit'].includes(s.status);
    const rect = svgEl('rect', {x:sx, y:y+2, width:sw, height:13, rx:3, fill:colorMap[s.activity]||'var(--other)', stroke:isErr?'var(--err)':'none', 'stroke-width':isErr?2:0, style:'cursor:pointer'});
    bindTip(rect, `<b>${s.label}</b> (${s.status})<br>耗时: ${fmtMs(s.duration_ms)}${s.reason_code?'<br>原因码: '+s.reason_code:''}`);
    rect.addEventListener('click', () => { wfDetail.style.display='block'; wfDetail.textContent = JSON.stringify(s, null, 2); });
    svg.append(rect);
  });
  wfBox.append(svg);
}

// C4 Pareto reason codes
const c4 = document.getElementById('c4');
const badReasons = Object.entries(tools.by_reason_code || {}).filter(([k])=>k!=='OK'&&k!=='READ_DEDUP_HIT').sort((a,b)=>b[1]-a[1]);
if (!badReasons.length) {
  c4.append(el('div',{class:'meta'},'无失败/超时/拦截原因码 🎉'));
} else {
  const maxC = badReasons[0][1];
  for (const [k,v] of badReasons.slice(0,12)) {
    const row = el('div',{class:'bar-row'});
    row.append(el('div',{class:'bar-label'}, k));
    const tr = el('div',{class:'bar-track'});
    tr.append(el('div',{style:`width:${v/maxC*100}%;background:var(--err)`}));
    row.append(tr, el('div',{class:'bar-val'}, v + ' 次'));
    c4.append(row);
  }
}

// C5 Subagents
const c5 = document.getElementById('c5');
if (!D.subagents.tree.length && !D.subagents.swarm) {
  c5.append(el('div',{class:'meta'},'本会话未派生子代理或蜂群。'));
} else {
  const tbl = el('table');
  tbl.append(el('thead',{html:'<tr><th>标签</th><th>角色</th><th>状态</th><th>耗时</th><th>Token</th></tr>'}));
  const tb = el('tbody');
  for (const n of D.subagents.tree) {
    const tr = el('tr');
    tr.innerHTML = `<td>${n.label}</td><td>${n.role}</td><td><span class="badge ${n.status==='completed'?'ok':'high'}">${n.status}</span></td><td>${fmtMs(n.wall_ms)}</td><td>${(n.usage.total_tokens||0).toLocaleString()}</td>`;
    tb.append(tr);
  }
  tbl.append(tb); c5.append(tbl);
}

// C6 Skill & MCP ROI
const c6 = document.getElementById('c6');
const pts = [];
for (const sk of D.skills.exposed) {
  const u = D.skills.used.find(x=>x.name===sk.name);
  pts.push({kind:'Skill', name:sk.name, x:sk.desc_tokens||0, y:u?u.calls:0, err:u?u.errors:0});
}
for (const sk of D.skills.used) {
  if (!pts.some(p=>p.kind==='Skill'&&p.name===sk.name)) pts.push({kind:'Skill', name:sk.name, x:0, y:sk.calls, err:sk.errors});
}
for (const m of D.mcp.servers) {
  pts.push({kind:'MCP', name:m.name, x:(m.schema_tokens||0)+(m.instructions_tokens||0), y:m.calls||0, err:m.errors||0});
}
if (!pts.length) {
  c6.append(el('div',{class:'meta'},'无 Skill / MCP 暴露或调用记录。'));
} else {
  const maxX = Math.max(...pts.map(p=>p.x), 100);
  const maxY = Math.max(...pts.map(p=>p.y), 2);
  const W=460, H=210, pL=42, pB=28, pT=14, pR=16;
  const svg = svgEl('svg', {viewBox:`0 0 ${W} ${H}`, class:'svg-box'});
  svg.append(svgEl('line',{x1:pL,y1:H-pB,x2:W-pR,y2:H-pB,stroke:'var(--border)'}));
  svg.append(svgEl('line',{x1:pL,y1:pT,x2:pL,y2:H-pB,stroke:'var(--border)'}));
  for (const p of pts) {
    const cx = pL + (p.x/maxX)*(W-pL-pR);
    const cy = (H-pB) - (p.y/maxY)*(H-pT-pB);
    const c = svgEl('circle',{cx,cy,r:5+Math.min(8,p.err*2),fill:p.kind==='MCP'?'#f472b6':'#38bdf8',opacity:.85});
    bindTip(c, `<b>[${p.kind}] ${p.name}</b><br>暴露税: ${p.x} tok<br>调用: ${p.y} 次 · 错误: ${p.err}`);
    svg.append(c);
  }
  const lx = svgEl('text',{x:W/2,y:H-6,fill:'var(--dim)','font-size':10,'text-anchor':'middle'}); lx.textContent='上下文暴露税 (tokens)'; svg.append(lx);
  const ly = svgEl('text',{x:10,y:H/2,fill:'var(--dim)','font-size':10,transform:`rotate(-90 10 ${H/2})`,'text-anchor':'middle'}); ly.textContent='调用次数'; svg.append(ly);
  c6.append(svg);
}

// C7 Context & Cache curve
const c7 = document.getElementById('c7');
const curve = ctx.step_curve || [];
if (!curve.length) {
  c7.append(el('div',{class:'meta'},'无逐步缓存曲线（legacy 会话或无主循环 LLM 调用）。'));
} else {
  const maxTok = Math.max(...curve.map(s=>(s.prompt_tokens||0)+(s.completion_tokens||0)), 1);
  const W=460, H=200, pL=48, pB=26, pT=14, pR=12;
  const svg = svgEl('svg',{viewBox:`0 0 ${W} ${H}`, class:'svg-box'});
  const bw = Math.max(4, (W-pL-pR)/curve.length - 2);
  curve.forEach((s, i) => {
    const x = pL + i*(W-pL-pR)/curve.length;
    const hC = (s.cached_tokens/maxTok)*(H-pT-pB);
    const hU = (Math.max(0,s.prompt_tokens-s.cached_tokens)/maxTok)*(H-pT-pB);
    const yC = H-pB-hC, yU = yC-hU;
    const rc = svgEl('rect',{x,y:yC,width:bw,height:hC,fill:'var(--ok)'});
    const ru = svgEl('rect',{x,y:yU,width:bw,height:hU,fill:'var(--warn)'});
    bindTip(rc, `Step ${s.step}<br>缓存命中: ${s.cached_tokens}<br>未命中: ${Math.max(0,s.prompt_tokens-s.cached_tokens)}`);
    bindTip(ru, `Step ${s.step}<br>缓存命中: ${s.cached_tokens}<br>未命中: ${Math.max(0,s.prompt_tokens-s.cached_tokens)}`);
    svg.append(rc, ru);
    if (s.prefix_changed) svg.append(svgEl('line',{x1:x,y1:pT,x2:x,y2:H-pB,stroke:'var(--err)','stroke-dasharray':'3,2'}));
  });
  c7.append(svg);
}

// Diagnostics table
const dtb = document.getElementById('diag-body');
for (const fd of D.diagnostics.findings || []) {
  const tr = el('tr');
  tr.innerHTML = `<td><span class="badge ${fd.severity}">${fd.severity}</span></td><td><code>${fd.rule_id}</code></td><td><code>${fd.rsi_class}</code></td><td>${fd.summary}</td><td>${fd.suggested_fix}</td>`;
  dtb.append(tr);
}
if (!(D.diagnostics.findings||[]).length) {
  dtb.innerHTML = '<tr><td colspan="5" class="meta">无确定性坏味道发现。</td></tr>';
}
"""


def _behavior_section(doc: dict[str, Any]) -> str:
    lines = behavior_lines(doc.get("model_behavior", {}))
    if not lines:
        return ""
    return (
        '<section class="card full">'
        + "".join(f"<div>{html.escape(line)}</div>" for line in lines)
        + "</section>"
    )


def _model_table(models: dict[str, Any]) -> str:
    if not models:
        return ""
    rows = []
    for name, row in models.items():
        c, p = row.get("cost"), row.get("price")
        amount = f"{c['currency']} {c['total_cost']:.6f}" if c else "—"
        rates = "未定价"
        if p:
            cached = p["cached_input_per_million"]
            if cached is None:
                cached = p["input_per_million"]
            rates = f"{p['currency']} {p['input_per_million']:g} / {cached:g} / {p['output_per_million']:g}"
        values = [
            name,
            row["calls"],
            row.get("errors", 0),
            row.get("tool_calls", 0),
            row["total_tokens"],
            rates,
            amount,
        ]
        rows.append("<tr>" + "".join(f"<td>{html.escape(str(v))}</td>" for v in values) + "</tr>")
    return (
        '<section class="card full"><h2>模型请求统计</h2><table><tr><th>模型</th><th>请求</th><th>失败</th><th>工具调用</th><th>Token</th><th>每百万输入 / 缓存 / 输出</th><th>估算费用</th></tr>'
        + "".join(rows)
        + "</table></section>"
    )


def render_audit_html(audit: dict[str, Any]) -> str:
    """渲染单会话自包含 HTML 审计仪表盘。"""
    sess = audit["session"]
    title = html.escape(str(sess.get("title") or sess["id"]))
    data_json = json.dumps(audit, ensure_ascii=False).replace("</", "<\\/")
    unredacted = bool((audit.get("redaction") or {}).get("unredacted"))
    banner = (
        '<div class="warn-banner">⚠ UNREDACTED：本次导出关闭了脱敏，请勿直接外发。</div>'
        if unredacted
        else ""
    )
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>xSgent 审计报告 · {title}</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>xSgent 会话审计：{title}</h1>
      <div class="meta">ID: {html.escape(str(sess["id"]))} · 完整度: {html.escape(str(audit["data_completeness"]))} · 导出时间: {html.escape(str(audit["exported_at"]))} · 脱敏档位: {html.escape(str((audit.get("redaction") or {}).get("profile", "standard")))}</div>
    </div>
    <div>
      <button id="theme-btn" type="button">切换亮/暗</button>
    </div>
  </header>
  {banner}
  <section id="kpis" class="kpis"></section>
  <div class="grid">
    <section class="card full">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <h2>C2 整体运行时间分布</h2>
        <button id="toggle-appr" type="button">显示/隐藏审批等待</button>
      </div>
      <div id="c2"></div>
    </section>
    <section class="card full">
      <h2>C3 全链路瀑布泳道图（点击块查看详情）</h2>
      <div id="c3" class="wf-wrap"></div>
      <pre id="c3-detail" class="detail-box"></pre>
    </section>
    <section class="card">
      <h2>C4 失败原因码帕累托</h2>
      <div id="c4"></div>
    </section>
    <section class="card">
      <h2>C5 子代理拓扑</h2>
      <div id="c5"></div>
    </section>
    <section class="card">
      <h2>C6 Skill & MCP ROI 象限</h2>
      <div id="c6"></div>
    </section>
    <section class="card">
      <h2>C7 上下文与前缀缓存曲线</h2>
      <div id="c7"></div>
    </section>
    {_behavior_section(audit)}
    {_model_table(audit["tokens_and_cost"].get("by_model", {}))}
    <section class="card full">
      <h2>确定性日志审核发现（R01–R12）</h2>
      <table>
        <thead><tr><th>严重度</th><th>规则</th><th>RSI 类别</th><th>问题摘要</th><th>建议动作</th></tr></thead>
        <tbody id="diag-body"></tbody>
      </table>
    </section>
  </div>
</div>
<div id="tip" class="tooltip"></div>
<script id="audit-data" type="application/json">{data_json}</script>
<script>{_SINGLE_JS}</script>
</body>
</html>
"""


def render_multi_html(multi: dict[str, Any]) -> str:
    """渲染跨会话 RSI 趋势 HTML 看板。"""
    data_json = json.dumps(multi, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<title>xSgent 跨会话审计与 RSI 趋势</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>xSgent 跨会话审计与 RSI 趋势</h1>
      <div class="meta">会话数: {multi["scope"]["session_count"]} · 窗口: {multi["scope"]["since_days"] or "全部"} 天</div>
    </div>
  </header>
  <div class="grid">
    {_behavior_section(multi)}
    {_model_table(multi.get("by_model", {}))}
    <section class="card full"><h2>T1 每日趋势</h2><div id="t1"></div></section>
    <section class="card"><h2>T2 高频失败原因码</h2><div id="t2"></div></section>
    <section class="card"><h2>T3 Skill & MCP 使用率</h2><div id="t3"></div></section>
  </div>
</div>
<script id="multi-data" type="application/json">{data_json}</script>
<script>
const M = JSON.parse(document.getElementById('multi-data').textContent);
const t1 = document.getElementById('t1');
t1.innerHTML = '<table><thead><tr><th>日期</th><th>会话</th><th>均主动耗时</th><th>命令失败率</th><th>缓存命中</th><th>Token</th><th>发现</th></tr></thead><tbody>'
  + M.trend.map(r=>`<tr><td>${{r.day}}</td><td>${{r.sessions}}</td><td>${{r.avg_active_ms!=null?(r.avg_active_ms/1000).toFixed(1)+'s':'—'}}</td><td>${{Math.round(r.cmd_fail_rate*100)}}%</td><td>${{r.cache_hit_rate!=null?Math.round(r.cache_hit_rate*100)+'%':'—'}}</td><td>${{r.tokens_total.toLocaleString()}}</td><td>${{r.findings_count}}</td></tr>`).join('')
  + '</tbody></table>';
const t2 = document.getElementById('t2');
const entries = Object.entries(M.top_reason_codes);
const maxR = entries.length ? entries[0][1] : 1;
t2.innerHTML = entries.map(([k,v])=>`<div class="bar-row"><div class="bar-label">${{k}}</div><div class="bar-track"><div style="width:${{v/maxR*100}}%;background:var(--err)"></div></div><div class="bar-val">${{v}}</div></div>`).join('') || '<div class="meta">暂无失败原因码。</div>';
const t3 = document.getElementById('t3');
t3.innerHTML = '<table><thead><tr><th>类型</th><th>名称</th><th>暴露会话</th><th>调用</th><th>累计税 tok</th></tr></thead><tbody>'
  + M.skills.map(s=>`<tr><td>Skill</td><td>${{s.name}}</td><td>${{s.exposed_sessions}}</td><td>${{s.calls}}</td><td>${{s.tax_tokens}}</td></tr>`).join('')
  + M.mcp.map(m=>`<tr><td>MCP</td><td>${{m.name}}</td><td>${{m.exposed_sessions}}</td><td>${{m.calls}}</td><td>${{m.tax_tokens}}</td></tr>`).join('')
  + '</tbody></table>';
</script>
</body>
</html>
"""
