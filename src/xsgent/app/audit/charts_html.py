"""离线单文件自包含 HTML 交互审计仪表盘（设计 0010 §7.1–§7.3）。

零外部 CDN、纯内联 SVG + 原生 JS，双击即可在浏览器离线查看全部图表（C1–C7 / T1–T3）。
"""
# ruff: noqa: E501

from __future__ import annotations

import html
import json
import math
from typing import Any

from xsgent.app.audit.behavior import behavior_lines, build_radar_cohort
from xsgent.app.audit.view_model import (
    build_audit_view_model,
    build_multi_audit_view_model,
)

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
.radar-wrap{display:flex;flex-direction:column;align-items:center;gap:4px;margin:8px 0}
.radar-svg{width:100%;max-width:440px;height:auto;display:block;overflow:visible}
.radar-grid{fill:none;stroke:var(--border);stroke-width:1}
.radar-grid.outer{stroke-width:1.25}
.radar-axis{stroke:var(--border);stroke-width:1;opacity:.65}
.radar-base{fill:rgba(142,149,168,.10);stroke:var(--dim);stroke-width:1.3;stroke-dasharray:4 3}
.radar-area{fill:color-mix(in srgb, var(--accent) 22%, transparent);stroke:var(--accent);stroke-width:2;stroke-linejoin:round}
.radar-dot{fill:var(--accent);stroke:var(--card);stroke-width:1.5;cursor:help}
.radar-dot.missing{fill:var(--card);stroke:var(--dim);stroke-width:1.2}
.radar-label{fill:var(--fg);font-size:11.5px;font-weight:600;cursor:help}
.radar-val{fill:var(--accent);font-size:11px;font-weight:600;font-variant-numeric:tabular-nums;cursor:help}
.radar-val.missing{fill:var(--dim);font-weight:400}
.radar-cap{fill:var(--dim);font-size:10px;font-weight:400}
.radar-legend{display:flex;gap:12px;flex-wrap:wrap;justify-content:center;font-size:11px;color:var(--dim)}
.radar-swatch{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
.radar-swatch.cur{background:color-mix(in srgb, var(--accent) 35%, transparent);border:1.5px solid var(--accent)}
.radar-swatch.base{background:transparent;border:1.5px dashed var(--dim)}
.radar-diag{width:100%;margin-top:4px;padding:6px 8px;border-radius:6px;background:rgba(128,128,128,.08);font-size:12px;display:grid;gap:3px}
.radar-diag strong{color:var(--warn)}
.radar-diag-ok{color:var(--ok)}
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
const costPartial = tc.cost_coverage && tc.cost_coverage.complete === false ? '（部分未计价）' : '';
const costStr = tc.cost ? (tc.cost.currency + ' ' + tc.cost.total_cost.toFixed(4) + costPartial) : '—';
const kpis = [
  ['主动总耗时', fmtMs(tm.active_ms)],
  ['审批等待', fmtMs(tm.approval_wait_ms)],
  ['合计 Token', (tc.combined.total_tokens || 0).toLocaleString()],
  ['估算费用', costStr],
  ['缓存命中率', cacheRate],
  ['工具成功率', `${toolOkRate} (${tools.ok}/${tools.total})`],
  ['命令成功率', `${cmdOkRate} (${cmds.ok}/${cmds.total})`],
  ['健康评分', D.diagnostics.health_score != null ? `${D.diagnostics.health_score}/100` : '—'],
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


def _pct_text(val: Any, digits: int = 0) -> str:
    if not isinstance(val, int | float):
        return "—"
    return f"{float(val) * 100:.{digits}f}%"


def _ms_text(val: Any) -> str:
    if not isinstance(val, int | float):
        return "—"
    ms = float(val)
    if ms < 1000:
        return f"{round(ms)}ms"
    s = ms / 1000.0
    if s < 60:
        return f"{s:.1f}s"
    m = int(s // 60)
    r = round(s % 60)
    return f"{m}m{r:02d}s"


def _ratio_text(val: Any) -> str:
    if not isinstance(val, int | float):
        return "—"
    return f"{float(val):.2f}×"


def _mini_kpis(items: list[tuple[str, str]]) -> str:
    return (
        '<div class="kpis" style="margin-bottom:8px">'
        + "".join(
            f'<div class="card kpi" style="padding:10px">'
            f'<div class="label">{html.escape(k)}</div>'
            f'<div class="val" style="font-size:16px">{html.escape(v)}</div></div>'
            for k, v in items
        )
        + "</div>"
    )


def _svg_bars_html(rows: list[tuple[str, float, str]], color: str = "var(--accent)") -> str:
    if not rows:
        return ""
    max_v = max(v for _, v, _ in rows) or 1.0
    row_h = 22
    height = len(rows) * row_h + 8
    svg_parts = [
        f'<svg class="svg-box" viewBox="0 0 560 {height}" role="img" aria-label="条形分布图">'
    ]
    for i, (label, val, val_txt) in enumerate(rows):
        y = 4 + i * row_h
        bw = max(2.0, (val / max_v) * 300.0) if val > 0 else 0.0
        lbl = html.escape(label[:22])
        vt = html.escape(val_txt)
        svg_parts.append(
            f'<text x="4" y="{y + 14}" fill="var(--dim)" font-size="11">{lbl}</text>'
            f'<rect x="155" y="{y + 4}" width="300" height="12" rx="3" fill="rgba(128,128,128,.16)"/>'
            f'<rect x="155" y="{y + 4}" width="{bw:.1f}" height="12" rx="3" fill="{color}"/>'
            f'<text x="464" y="{y + 14}" fill="var(--fg)" font-size="11">{vt}</text>'
        )
    svg_parts.append("</svg>")
    return "".join(svg_parts)


def _outcome_section_html(audit: dict[str, Any]) -> str:
    oc = audit.get("outcome_and_rework") or {}
    evl = oc.get("edit_verify_loop") or {}
    churn = oc.get("edit_churn") or {}
    fr = oc.get("user_friction") or {}
    has_any = any(
        [
            evl.get("turns_with_edits"),
            evl.get("verify_runs"),
            churn.get("total_edits"),
            fr.get("interjections"),
            fr.get("rewinds"),
            fr.get("model_escalations"),
            fr.get("cancellations_total"),
            fr.get("thumbs_up"),
            fr.get("thumbs_down"),
        ]
    )
    if not has_any:
        return ""
    net = churn.get("net_lines_changed")
    items = [
        ("验证覆盖率", _pct_text(evl.get("verify_coverage_rate"))),
        ("首次验证通过", _pct_text(evl.get("first_pass_verify_rate"))),
        ("终态绿灯率", _pct_text(evl.get("final_verify_green_rate"))),
        ("修错循环", f"{evl.get('fix_cycles', 0)} 次 ({evl.get('fix_cycle_steps', 0)} 步)"),
        ("返工比 Churn", _ratio_text(churn.get("churn_ratio"))),
        ("毛改 / 净改行", f"{churn.get('gross_lines_changed', 0)} / {'—' if net is None else net}"),
        ("插话 / 换模型救场", f"{fr.get('interjections', 0)} / {fr.get('model_escalations', 0)}"),
        ("取消 (早/晚)", f"{fr.get('cancellations_total', 0)} ({fr.get('cancellations_early', 0)}/{fr.get('cancellations_late', 0)})"),
    ]
    repeats = churn.get("repeat_edited_files") or []
    rep_html = ""
    if repeats:
        rep_html = (
            "<table><thead><tr><th>反复编辑文件</th><th>编辑次数</th></tr></thead><tbody>"
            + "".join(
                f"<tr><td><code>{html.escape(str(r.get('path', '')))}</code></td><td>{int(r.get('edits', 0))}</td></tr>"
                for r in repeats[:8]
            )
            + "</tbody></table>"
        )
    return (
        '<section class="card full"><h2>结果质量与返工</h2>'
        + _mini_kpis(items)
        + rep_html
        + "</section>"
    )


def _context_roi_section_html(audit: dict[str, Any]) -> str:
    ctx = audit.get("context_and_cache") or {}
    pcr = ctx.get("post_compaction_reread") or {}
    res = ctx.get("residency_cost") or {}
    re_d = ctx.get("read_efficiency") or {}
    ct = ctx.get("context_trimmed") or {}
    cal = ctx.get("token_estimator_calibration") or {}
    ttl_n = int(ctx.get("ttl_cold_starts_count", 0) or 0)
    unexp_n = int(ctx.get("unexpected_cold_starts_count", 0) or 0)
    has_any = any(
        [
            pcr.get("compactions_analyzed"),
            pcr.get("reread_files"),
            res.get("total_token_steps"),
            re_d.get("files_read"),
            ct.get("calls_trimmed"),
            cal.get("samples"),
            ttl_n,
            unexp_n,
        ]
    )
    if not has_any:
        return ""
    bias = cal.get("mean_bias_pct")
    items = [
        ("压缩后重读率", _pct_text(pcr.get("reread_rate"))),
        ("未消费读取率", _pct_text(re_d.get("wasted_read_rate"))),
        ("上下文裁剪/折叠", f"{ct.get('calls_trimmed', 0)} 次"),
        ("硬裁剪调用", f"{ct.get('hard_trim_calls', 0)} 次"),
        ("滚动折叠调用", f"{ct.get('rolling_fold_calls', 0)} 次"),
        ("历史未区分", f"{ct.get('unknown_trim_calls', 0)} 次"),
        ("冷启动 (异常/TTL)", f"{unexp_n} / {ttl_n}"),
        ("估算偏差均偏", f"{bias:+.1f}%" if isinstance(bias, int | float) else "—"),
        ("估算比 P50 / P95", f"{_ratio_text(cal.get('ratio_p50'))} / {_ratio_text(cal.get('ratio_p95'))}"),
        ("Token-Steps 总计", f"{int(res.get('total_token_steps', 0)):,}"),
    ]
    bars = [
        (str(r.get("tool", "")), float(r.get("token_steps", 0) or 0), f"{int(r.get('token_steps', 0)):,} ({r.get('avg_surviving_steps', 0):.1f}步)")
        for r in (res.get("by_tool") or [])[:8]
    ]
    bar_html = (
        '<div class="meta" style="margin:6px 0 4px">驻留成本 Top 工具（Token-Steps）</div>'
        + _svg_bars_html(bars, "var(--harn)")
        if bars
        else ""
    )
    return (
        '<section class="card full"><h2>上下文 ROI 与 Token-Steps</h2>'
        + _mini_kpis(items)
        + bar_html
        + "</section>"
    )


def _discovery_filter_section_html(audit: dict[str, Any]) -> str:
    tools = audit.get("tools") or {}
    df = tools.get("discovery_funnel") or {}
    sn = tools.get("symbol_nav") or {}
    cs = (audit.get("commands") or {}).get("compaction_stats") or {}
    has_any = any(
        [
            df.get("search_calls"),
            df.get("mcp_call_invocations"),
            df.get("deferred_builtin_calls"),
            df.get("deferred_builtin_bypasses"),
            cs.get("raw_chars_total"),
            cs.get("fallback_count"),
            cs.get("unrecalled_retry_suspects"),
            sn.get("symbol_calls"),
            sn.get("raw_explore_calls"),
        ]
    )
    if not has_any:
        return ""
    items = [
        ("工具搜索 / 空搜率", f"{df.get('search_calls', 0)} / {_pct_text(df.get('empty_search_rate'))}"),
        ("搜索转化调用率", _pct_text(df.get("search_to_call_rate"))),
        ("延迟内置调用/绕行", f"{df.get('deferred_builtin_calls', 0)} / {df.get('deferred_builtin_bypasses', 0)}"),
        ("过滤净省 Token", f"{int(cs.get('est_saved_tokens', 0)):,}"),
        ("压缩比", _pct_text(cs.get("compression_ratio"))),
        ("过滤回退 / 漏报嫌疑", f"{cs.get('fallback_count', 0)} / {cs.get('unrecalled_retry_suspects', 0)}"),
        ("符号导航采纳率", _pct_text(sn.get("symbol_adoption_rate"))),
    ]
    fb_reasons = cs.get("by_fallback_reason") or {}
    fb_html = ""
    if fb_reasons:
        fb_html = (
            '<div class="meta">回退原因：'
            + html.escape(" · ".join(f"{k}: {v}" for k, v in fb_reasons.items()))
            + "</div>"
        )
    return (
        '<section class="card full"><h2>工具发现与输出过滤漏斗</h2>'
        + _mini_kpis(items)
        + fb_html
        + "</section>"
    )


def _llm_reliability_section_html(audit: dict[str, Any]) -> str:
    lr = audit.get("llm_reliability") or {}
    fr = lr.get("finish_reasons") or {}
    rt = lr.get("retries") or {}
    bp = lr.get("by_protocol") or {}
    counts = fr.get("counts") or {}
    if not (rt.get("total_retry_count") or counts or bp):
        return ""
    items = [
        ("总重试次数", str(rt.get("total_retry_count", 0))),
        ("涉及重试调用", str(rt.get("retried_calls", 0))),
        ("退避总耗时", _ms_text(rt.get("total_retry_backoff_ms", 0))),
        ("length 截断", str(fr.get("length_truncations", 0))),
    ]
    bar_rows = [
        (str(k), float(v), f"{int(v)} 次")
        for k, v in sorted(counts.items(), key=lambda kv: -int(kv[1] or 0))
    ]
    bars_html = (
        '<div class="meta" style="margin:6px 0 4px">finish_reason 分布</div>'
        + _svg_bars_html(bar_rows, "var(--accent)")
        if bar_rows
        else ""
    )
    proto_html = ""
    if bp:
        proto_html = (
            '<table style="margin-top:8px"><thead><tr><th>协议</th><th>调用</th><th>错误</th><th>重试</th><th>退避耗时</th><th>均TTFT</th><th>均耗时</th><th>缓存命中</th></tr></thead><tbody>'
            + "".join(
                f"<tr><td><code>{html.escape(str(p))}</code></td><td>{r.get('calls', 0)}</td>"
                f"<td>{r.get('errors', 0)}</td><td>{r.get('retries', 0)}</td>"
                f"<td>{_ms_text(r.get('retry_backoff_ms', 0))}</td>"
                f"<td>{_ms_text(r.get('avg_ttft_ms'))}</td>"
                f"<td>{_ms_text(r.get('avg_duration_ms'))}</td>"
                f"<td>{_pct_text(r.get('cache_hit_rate'))}</td></tr>"
                for p, r in bp.items()
            )
            + "</tbody></table>"
        )
    return (
        '<section class="card full"><h2>LLM 可靠性（重试 / 截断 / 协议）</h2>'
        + _mini_kpis(items)
        + bars_html
        + proto_html
        + "</section>"
    )


def _collab_section_html(audit: dict[str, Any]) -> str:
    subs = audit.get("subagents") or {}
    dup = subs.get("duplicate_exploration") or {}
    wt = subs.get("worktree_outcomes") or {}
    sw = subs.get("swarm") or {}
    has_dup = bool(dup.get("parent_reread_files") or dup.get("sibling_overlap_files"))
    has_wt = bool(wt.get("used"))
    has_sw_v2 = any(
        sw.get(k) is not None
        for k in (
            "queue_wait_ms_avg",
            "tasks_rejected_once",
            "tasks_reapproved",
            "worker_idle_ratio",
            "avg_attempts_per_task",
        )
    )
    bm = subs.get("branch_metrics") or {}
    has_bm = any(
        int(bm.get(k) or 0) > 0
        for k in (
            "signals_emitted",
            "router_calls",
            "signals_injected",
            "branches_marked_stale",
            "branches_pruned",
            "review_approvals",
            "review_rejections",
        )
    )
    if not (has_dup or has_wt or has_sw_v2 or has_bm):
        return ""
    items: list[tuple[str, str]] = []
    if has_bm:
        items.append(("信号 / 投递 / 注入", f"{bm.get('signals_emitted', 0)} / {bm.get('signals_delivered', 0)} / {bm.get('signals_injected', 0)}"))
        items.append(("路由调用 / Token", f"{bm.get('router_calls', 0)} / {int(bm.get('router_tokens', 0) or 0):,}"))
        items.append(("stale / 止损", f"{bm.get('branches_marked_stale', 0)} / {bm.get('branches_pruned', 0)}"))
        items.append(("验收 通过/退回", f"{bm.get('review_approvals', 0)} / {bm.get('review_rejections', 0)}"))
    if has_dup:
        items.append(("父重读子文件", f"{dup.get('parent_reread_files', 0)} ({_pct_text(dup.get('parent_reread_rate'))})"))
        items.append(("兄弟读重叠", f"{dup.get('sibling_overlap_files', 0)} ({_pct_text(dup.get('sibling_overlap_rate'))})"))
    if has_wt:
        items.append(("Worktree merged", f"{wt.get('merged', 0)}/{wt.get('used', 0)}"))
        items.append(("空丢弃/冲突/放弃", f"{wt.get('empty_discarded', 0)}/{wt.get('conflict', 0)}/{wt.get('abandoned', 0)}"))
        items.append(("越界文件数", str(wt.get("out_of_scope_count", 0))))
    if has_sw_v2:
        items.append(("蜂群均排队", _ms_text(sw.get("queue_wait_ms_avg"))))
        items.append(("打回再通过率", _pct_text(sw.get("reapproval_rate"))))
        items.append(("Worker 空闲率", _pct_text(sw.get("worker_idle_ratio"))))
    return (
        '<section class="card full"><h2>协作与 Worktree</h2>'
        + _mini_kpis(items)
        + "</section>"
    )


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


def _is_num(val: Any) -> bool:
    return isinstance(val, int | float) and not isinstance(val, bool)


def _env_val(env: Any) -> Any:
    return env.get("value") if isinstance(env, dict) else None


def _cost_env_html_text(env: Any) -> str:
    val = _env_val(env)
    if not _is_num(val):
        return "—"
    cur = str(env.get("currency") or "USD") if isinstance(env, dict) else "USD"
    suffix = "（部分未计价）" if isinstance(env, dict) and env.get("partial") else ""
    return f"{cur} {float(val):.4f}{suffix}"


def _vm_sections_html(vm: dict[str, Any], *, is_multi: bool = False) -> str:
    """基于统一指标视图树渲染任务成果、损耗 Top 5、上下文归因、失败分类学与多代理收益卡片。"""
    parts: list[str] = []

    # 1. 任务成果卡片
    ts = vm.get("tasks_summary") or {}
    ftr = _env_val(ts.get("first_time_resolution_rate"))
    cpst = _env_val(ts.get("cost_per_successful_task"))
    fcr = _env_val(ts.get("false_completion_rate"))
    if ts.get("total_tasks") or ftr is not None or cpst is not None or fcr is not None:
        items = [
            ("任务数 / 成功 / 已验证", f"{ts.get('total_tasks', 0)} / {ts.get('successful_tasks', 0)} / {ts.get('verified_successful_tasks', 0)}"),
            ("一次解决率", _pct_text(ftr, 1)),
            ("单位成功成本", _cost_env_html_text(ts.get("cost_per_successful_task"))),
            ("虚报完成率", _pct_text(fcr, 1)),
        ]
        parts.append('<section class="card full"><h2>任务成果与成本效率</h2>' + _mini_kpis(items) + "</section>")

    # 2. 损耗排行榜（Top 5）
    waste = list(vm.get("waste_leaderboard") or ())
    if waste:
        rows = "".join(
            f"<tr><td>{idx}</td><td>{html.escape(str(w.get('label') or w.get('kind') or ''))}</td>"
            f"<td>{int(w.get('occurrences', 0) or 0)}</td>"
            f"<td>{int(w.get('affected_turns', 0) or 0)}</td>"
            f"<td>{_ms_text(w.get('extra_ms'))}</td>"
            f"<td>{int(w.get('extra_tokens', 0) or 0):,}</td>"
            f"<td><code>{html.escape(str(w.get('basis') or ''))}</code></td>"
            f"<td class=\"meta\">{html.escape(str(w.get('overlap_note') or ''))}</td></tr>"
            for idx, w in enumerate(waste[:5], start=1)
        )
        parts.append(
            '<section class="card full"><h2>损耗排行榜（Top 5）</h2>'
            "<table><thead><tr><th>#</th><th>损耗项</th><th>次数</th><th>回合</th><th>耗时</th><th>额外 Token</th><th>口径</th><th>说明</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></section>"
        )

    # 3. 上下文归因
    ca = (vm.get("context_attribution") or {}).get("attribution") or {}
    if ca and any(
        ca.get(k)
        for k in (
            "system_prompt_token_steps",
            "tools_schema_token_steps",
            "prefix_change_events",
            "cold_start_tokens_attributed",
        )
    ):
        items = [
            ("系统提示驻留", f"{int(ca.get('system_prompt_token_steps', 0) or 0):,} tok·step"),
            ("工具 Schema 驻留", f"{int(ca.get('tools_schema_token_steps', 0) or 0):,} tok·step"),
            ("前缀变更次数", str(int(ca.get("prefix_change_events", 0) or 0))),
            ("冷启动归因 Token", f"{int(ca.get('cold_start_tokens_attributed', 0) or 0):,}"),
        ]
        cs_rows = [
            (str(r.get("section") or ""), float(r.get("uncached_tokens", 0) or 0), f"{int(r.get('uncached_tokens', 0) or 0):,} tok ({int(r.get('count', 0) or 0)}次)")
            for r in (ca.get("cold_start_by_section") or [])[:6]
            if isinstance(r, dict) and r.get("section")
        ]
        bars = _svg_bars_html(cs_rows, "var(--warn)") if cs_rows else ""
        parts.append('<section class="card full"><h2>上下文驻留与冷启动归因</h2>' + _mini_kpis(items) + bars + "</section>")

    # 4. 失败分类学
    ft = vm.get("failure_taxonomy") or {}
    ft_llm = ft.get("llm") or {}
    ft_trunc = ft.get("truncation") or {}
    ft_turns = ft.get("turns") or {}
    ft_tools = ft.get("tools") or {}
    if any(
        [
            ft_llm.get("by_http_status"),
            ft_llm.get("by_error_kind"),
            ft_llm.get("by_retry_reason"),
            ft_llm.get("param_fallback_count"),
            ft_llm.get("cancelled_calls"),
            ft_trunc.get("total"),
            ft_turns.get("by_error_code"),
            ft_tools.get("by_error_kind"),
            ft_turns.get("unaccounted_ms_total") if not is_multi else (ft_turns.get("unaccounted_ms_total") or 0) > 0,
            ft_turns.get("context_assembly_ms_total") if not is_multi else (ft_turns.get("context_assembly_ms_total") or 0) > 0,
        ]
    ):
        items = [
            ("参数回退", str(ft_llm.get("param_fallback_count", 0) or 0)),
            ("取消调用", str(ft_llm.get("cancelled_calls", 0) or 0)),
            ("截断 / 恢复", f"{ft_trunc.get('total', 0) or 0} / {ft_trunc.get('recovered_count', 0) or 0}"),
            ("unaccounted 耗时", _ms_text(ft_turns.get("unaccounted_ms_total"))),
            ("context_assembly", _ms_text(ft_turns.get("context_assembly_ms_total"))),
        ]
        detail_lines: list[str] = []
        for label, mapping in (
            ("HTTP 状态", ft_llm.get("by_http_status")),
            ("LLM 错误码", ft_llm.get("by_error_kind")),
            ("重试原因", ft_llm.get("by_retry_reason")),
            ("回合错误码", ft_turns.get("by_error_code")),
            ("工具错误类", ft_tools.get("by_error_kind")),
        ):
            if mapping:
                joined = ", ".join(f"{k}×{v}" for k, v in sorted(mapping.items()))
                detail_lines.append(f"<div><strong>{html.escape(label)}：</strong>{html.escape(joined)}</div>")
        parts.append(
            '<section class="card full"><h2>失败分类学</h2>'
            + _mini_kpis(items)
            + ('<div class="meta">' + "".join(detail_lines) + "</div>" if detail_lines else "")
            + "</section>"
        )

    # 5. 目标验收与压缩决策
    gc = vm.get("goal_and_compaction") or {}
    ge = gc.get("goal_evaluations") or {}
    cd = gc.get("compaction_decisions") or {}
    if ge.get("total") or cd.get("total"):
        items = [
            ("目标评估 / 超预算", f"{ge.get('total', 0)} / {ge.get('budget_overrun_count', 0)}"),
            ("压缩决策 (做/跳/败)", f"{cd.get('done', 0)} / {cd.get('skipped', 0)} / {cd.get('failed', 0)}"),
            ("压缩节省 Token", f"{int(cd.get('tokens_saved_total', 0) or 0):,}"),
        ]
        parts.append('<section class="card full"><h2>目标验收与压缩决策</h2>' + _mini_kpis(items) + "</section>")

    # 6. 审批与安全
    asec = vm.get("approval_and_security") or {}
    ap = asec.get("approval_summary") or {}
    has_ap = bool(ap.get("total") or ap.get("approvals_remembered_hits") or ap.get("escalated_count"))
    has_sec = not is_multi and any(
        asec.get(k)
        for k in (
            "sandbox_denials_count",
            "hook_blocks_count",
            "rewinds_count",
            "permission_changes_count",
            "mcp_external_calls",
        )
    )
    if has_ap or has_sec:
        items = []
        if has_ap:
            items.extend([
                ("审批总数", str(ap.get("total", 0))),
                ("拒绝 / 取消", f"{ap.get('denied_count', 0)} / {ap.get('cancelled_count', 0)}"),
                ("记忆命中", str(ap.get("approvals_remembered_hits", 0))),
                ("升权成功率", _pct_text(ap.get("escalated_success_rate"))),
            ])
        if has_sec:
            items.extend([
                ("沙箱拒绝", str(asec.get("sandbox_denials_count", 0))),
                ("Hook 拦截", str(asec.get("hook_blocks_count", 0))),
                ("回滚 / 权限变更", f"{asec.get('rewinds_count', 0)} / {asec.get('permission_changes_count', 0)}"),
                ("MCP 外部调用", str(asec.get("mcp_external_calls", 0))),
            ])
        parts.append('<section class="card full"><h2>审批与安全合规</h2>' + _mini_kpis(items) + "</section>")

    # 7. 多代理收益
    ma = vm.get("multi_agent_roi") or {}
    if is_multi:
        sub_tot = int(ma.get("subagent_total", 0) or 0)
        sw = ma.get("swarm") or {}
        wt = ma.get("worktree_outcomes") or {}
        if sub_tot or sw.get("sessions") or wt.get("used"):
            items = [
                ("子代理 (完/败/超)", f"{ma.get('subagent_completed', 0)} / {ma.get('subagent_failed', 0)} / {ma.get('subagent_timeout', 0)}"),
                ("子代理 Token", f"{int(ma.get('subagent_tokens_total', 0) or 0):,}"),
                ("Worktree 合并率", _pct_text(wt.get("merge_rate"))),
                ("蜂群会话 / 任务", f"{sw.get('sessions', 0)} / {sw.get('tasks_total', 0)}"),
            ]
            parts.append('<section class="card full"><h2>多代理收益（ROI）</h2>' + _mini_kpis(items) + "</section>")
    else:
        ss = ma.get("summary") or {}
        fc = ma.get("failure_codes") or {}
        if ss.get("count") or fc:
            items = [
                ("子代理总数", str(ss.get("count", 0))),
                ("完成 / 失败 / 超时", f"{ss.get('completed', 0)} / {ss.get('failed', 0)} / {ss.get('timeout', 0)}"),
                ("Worktree 使用", str(ss.get("worktree_used", 0))),
            ]
            parts.append('<section class="card full"><h2>多代理收益（ROI）</h2>' + _mini_kpis(items) + "</section>")

    return "".join(parts)


def render_audit_html(audit: dict[str, Any]) -> str:
    """渲染单会话自包含 HTML 审计仪表盘。"""
    sess = audit["session"]
    vm = build_audit_view_model(audit)
    title = html.escape(str(sess.get("title") or sess["id"]))
    data_json = json.dumps(audit, ensure_ascii=False).replace("</", "<\\/")
    unredacted = bool((audit.get("redaction") or {}).get("unredacted"))
    banner = (
        '<div class="warn-banner">⚠ UNREDACTED：本次导出关闭了脱敏，请勿直接外发。</div>'
        if unredacted
        else ""
    )
    meta_parts = [
        f"ID: {html.escape(str(sess['id']))}",
        f"完整度: {html.escape(str(audit['data_completeness']))}",
    ]
    if sess.get("task_archetype"):
        meta_parts.append(f"类型: {html.escape(str(sess['task_archetype']))}")
    ver = sess.get("xsgent_version")
    sha = sess.get("harness_git_sha")
    if (ver and str(ver) != "unknown") or sha:
        meta_parts.append(
            f"版本: {html.escape(str(ver or 'unknown'))}"
            + (f"@{html.escape(str(sha))}" if sha else "")
        )
    meta_parts.append(f"导出时间: {html.escape(str(audit['exported_at']))}")
    meta_parts.append(
        f"脱敏档位: {html.escape(str((audit.get('redaction') or {}).get('profile', 'standard')))}"
    )
    meta_line = " · ".join(meta_parts)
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
      <div class="meta">{meta_line}</div>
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
    {_outcome_section_html(audit)}
    {_context_roi_section_html(audit)}
    {_discovery_filter_section_html(audit)}
    {_llm_reliability_section_html(audit)}
    {_collab_section_html(audit)}
    {_vm_sections_html(vm, is_multi=False)}
    {_behavior_section(audit)}
    {_model_table(audit["tokens_and_cost"].get("by_model", {}))}
    <section class="card full">
      <h2>确定性日志审核发现（R01–R18）</h2>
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


def _fmt_bypass_list(bypass_counts: dict[str, Any] | None) -> str:
    if not isinstance(bypass_counts, dict):
        return ""
    items = sorted(bypass_counts.items(), key=lambda kv: -int(kv[1] or 0))
    return "、".join(f"{k} {v} 次" for k, v in items[:5] if int(v or 0) > 0)


def _radar_svg_html(
    axes: list[dict[str, Any]],
    model_label: str,
    baseline: list[dict[str, Any]] | None = None,
    baseline_label: str = "全模型均值",
    soft_nonzero: int = 0,
    bypass_counts: dict[str, Any] | None = None,
) -> str:
    """渲染跨会话 RSI 6 维调优诊断六边形雷达图（固定工程刻度，零外部依赖）。"""
    cx, cy, radius = 220.0, 140.0, 84.0
    n_axes = len(axes)

    def pt(idx: int, ratio: float) -> tuple[float, float]:
        angle = math.radians(-90 + idx * (360.0 / n_axes))
        return cx + math.cos(angle) * radius * ratio, cy + math.sin(angle) * radius * ratio

    def poly(ratios: list[float]) -> str:
        return " ".join(f"{x:.1f},{y:.1f}" for i, r in enumerate(ratios) for x, y in (pt(i, r),))

    def fmt_val(item: dict[str, Any], low_sample: bool) -> str:
        val = item["value"]
        if not isinstance(val, int | float):
            return "—"
        if item["kind"] == "per_step":
            return f"{val:.2f}/步"
        return f"{val * 100:.1f}%" + ("*" if low_sample else "")

    def fmt_range(item: dict[str, Any]) -> str:
        if item["kind"] == "per_step":
            return f"{item['floor']:.1f}–{item['ceil']:.1f}/步"
        return f"{round(item['floor'] * 100)}%–{round(item['ceil'] * 100)}%"

    def fmt_detail(item: dict[str, Any]) -> str:
        val = item["value"]
        if not isinstance(val, int | float):
            return "暂无样本"
        if item["kind"] == "per_step":
            return f"{val:.2f} 工具/步（{item['num']} 工具 / {item['den']} 请求）"
        if item["key"] == "thinking_restraint":
            return f"非思考 {val * 100:.1f}%（思考占 {(1 - val) * 100:.1f}%）"
        return f"{item['num']}/{item['den']}（{val * 100:.1f}%）"

    has_base = bool(baseline and any(isinstance(a["value"], int | float) for a in baseline))
    has_low = False

    parts = [
        f'<svg class="radar-svg" viewBox="0 0 440 280" role="img" aria-label="{html.escape(model_label)}调优诊断六边形雷达图">'
    ]
    for level in (0.25, 0.5, 0.75, 1.0):
        cls = "radar-grid outer" if level == 1.0 else "radar-grid"
        parts.append(f'<polygon class="{cls}" points="{poly([level] * n_axes)}"/>')
    for i in range(n_axes):
        ox, oy = pt(i, 1.0)
        parts.append(
            f'<line class="radar-axis" x1="{cx:.0f}" y1="{cy:.0f}" x2="{ox:.1f}" y2="{oy:.1f}"/>'
        )
    if has_base and baseline is not None:
        parts.append(
            f'<polygon class="radar-base" points="{poly([a["norm"] for a in baseline])}"/>'
        )
    parts.append(f'<polygon class="radar-area" points="{poly([a["norm"] for a in axes])}"/>')

    weak: list[tuple[float, dict[str, Any], str]] = []
    has_valid = False
    for i, ax in enumerate(axes):
        vx, vy = pt(i, ax["norm"])
        raw_val = ax["value"]
        has_val = isinstance(raw_val, int | float)
        low_sample = (
            ax["key"] in ("call_accuracy", "step_efficiency", "read_restraint", "instruction_following")
            and 0 < ax["den"] < 3
        )
        has_low = has_low or low_sample
        val_txt = fmt_val(ax, low_sample)
        if has_val and not low_sample:
            has_valid = True
            if ax["norm"] < 0.70:
                weak.append((ax["norm"], ax, val_txt))
        score_txt = f"（得分 {round(ax['norm'] * 100)}/100）" if has_val else ""
        tips = [
            f"{ax['label']}：{ax['desc']}",
            f"{model_label}：{fmt_detail(ax)}{score_txt}" + (" · 样本偏少" if low_sample else ""),
        ]
        if has_base and baseline is not None and isinstance(baseline[i]["value"], int | float):
            b = baseline[i]
            tips.append(f"{baseline_label}：{fmt_detail(b)}（{round(b['norm'] * 100)}）")
        tips.append(f"固定刻度：{fmt_range(ax)}")
        if ax["key"] == "call_accuracy" and soft_nonzero > 0:
            tips.append(f"已剔除正常探测非零退出：{soft_nonzero} 次")
        if ax["key"] == "instruction_following":
            bp_txt = _fmt_bypass_list(bypass_counts)
            if bp_txt:
                tips.append(f"绕开明细：{bp_txt}")
        tip_esc = html.escape("\n".join(tips))
        r_dot = 3.8 if has_val else 2.8
        dot_cls = "radar-dot" if has_val else "radar-dot missing"
        parts.append(
            f'<circle class="{dot_cls}" cx="{vx:.1f}" cy="{vy:.1f}" r="{r_dot}"><title>{tip_esc}</title></circle>'
        )

        ox, oy = pt(i, 1.0)
        if i == 0:
            lx, ly, anchor = ox, oy - 24, "middle"
        elif i == 3:
            lx, ly, anchor = ox, oy + 19, "middle"
        elif i in (1, 2):
            lx, ly, anchor = ox + 13, oy - 4, "start"
        else:
            lx, ly, anchor = ox - 13, oy - 4, "end"
        val_cls = "radar-val" if has_val else "radar-val missing"
        pct_span = f'<tspan class="radar-cap"> · {round(ax["norm"] * 100)}</tspan>' if has_val else ""
        parts.append(
            f'<text class="radar-label" x="{lx:.1f}" y="{ly:.1f}" text-anchor="{anchor}"><title>{tip_esc}</title>{html.escape(ax["label"])}</text>'
            f'<text class="{val_cls}" x="{lx:.1f}" y="{ly + 14:.1f}" text-anchor="{anchor}"><title>{tip_esc}</title>{val_txt}{pct_span}</text>'
        )
    parts.append("</svg>")
    legend = ""
    if has_base:
        legend = (
            '<div class="radar-legend">'
            f'<span><span class="radar-swatch cur"></span>{html.escape(model_label)}</span>'
            f'<span><span class="radar-swatch base"></span>{html.escape(baseline_label)}</span>'
            "</div>"
        )
    low_note = " · * 样本&lt;3仅供参考" if has_low else ""
    note = (
        f'<div class="meta" style="text-align:center">'
        f"固定工程刻度（可纵向对比优化前后）{low_note} · 悬停查看明细</div>"
    )
    diag = ""
    if weak:
        weak.sort(key=lambda x: x[0])
        diag = (
            '<div class="radar-diag">'
            + "".join(
                f"<div><strong>优先优化 · {html.escape(ax['label'])}（{html.escape(vtxt)}）</strong>："
                f"{html.escape(('绕开 ' + _fmt_bypass_list(bypass_counts)) if (ax['key'] == 'instruction_following' and _fmt_bypass_list(bypass_counts)) else ax['advice'])}</div>"
                for _, ax, vtxt in weak[:2]
            )
            + "</div>"
        )
    elif has_valid:
        diag = '<div class="radar-diag"><div class="radar-diag-ok">各可调优抓手均较健康（≥70 分）</div></div>'
    return f'<div class="radar-wrap">{"".join(parts)}{legend}{note}{diag}</div>'


def _model_detail_panels(multi: dict[str, Any]) -> str:
    """为每个模型预渲染独立的视图面板（默认 hidden，由顶部标签切换展示）。"""
    details: dict[str, dict[str, Any]] = multi.get("model_details") or {}
    if not details:
        return ""
    cohort = build_radar_cohort(details)
    panels: list[str] = []
    for name, row in details.items():
        esc_name = html.escape(name)
        hit = row.get("cache_hit_rate")
        hit_text = f"{hit:.0%}" if isinstance(hit, int | float) else "—"
        cost = row.get("cost")
        cost_text = f"{cost['currency']} {cost['total_cost']:.6f}" if cost else "—"
        p = row.get("price")
        rates = "未定价"
        if p:
            cached = p["cached_input_per_million"]
            if cached is None:
                cached = p["input_per_million"]
            rates = f"{p['currency']} {p['input_per_million']:g} / {cached:g} / {p['output_per_million']:g}"
        avg_ms = row.get("avg_duration_ms")
        avg_text = f"{avg_ms / 1000:.1f}s" if isinstance(avg_ms, int | float) else "—"
        cpt = row.get("cost_per_tool")
        cpt_text = f"{cost['currency']} {cpt:.4f}" if cost and isinstance(cpt, int | float) else "—"
        beh = row.get("behavior") or {}
        main_turns = int(beh.get("main_turns") or 0)
        main_llm_ms = int(beh.get("main_llm_ms") or 0)
        main_dur_text = (
            f"{main_llm_ms / main_turns / 1000:.1f}s" if main_turns and main_llm_ms else "—"
        )
        main_cost_text = (
            f"{cost['currency']} {cost['total_cost'] / main_turns:.4f}"
            if cost and main_turns
            else "—"
        )
        gen_ms = int(beh.get("generation_ms") or 0)
        gen_tok = int(beh.get("generation_tokens") or 0)
        tps_text = f"{round(gen_tok / (gen_ms / 1000))} tok/s" if gen_ms >= 100 else "—"
        up_cnt = int(beh.get("thumbs_up") or 0)
        down_cnt = int(beh.get("thumbs_down") or 0)
        fb_total = up_cnt + down_cnt
        fb_text = (
            f"👍 {up_cnt} / 👎 {down_cnt} · {round(100 * up_cnt / fb_total)}%"
            if fb_total > 0
            else "—"
        )
        kpis = "".join(
            f'<div class="card kpi"><div class="label">{html.escape(k)}</div><div class="val">{html.escape(str(v))}</div></div>'
            for k, v in [
                ("会话", row.get("sessions", 0)),
                ("请求", row.get("calls", 0)),
                ("失败", row.get("errors", 0)),
                ("工具调用", row.get("tool_calls", 0)),
                ("均耗时", avg_text),
                ("主回合耗时", main_dur_text),
                ("生成速率", tps_text),
                ("Token", f"{int(row.get('total_tokens', 0) or 0):,}"),
                ("缓存命中", hit_text),
                ("估算费用", cost_text),
                ("费用/主回合", main_cost_text),
                ("费用/工具", cpt_text),
                ("用户评价", fb_text),
            ]
        )
        beh_html = ""
        if beh:
            lines = behavior_lines({name: beh})[1:]
            model_axes = cohort["models"].get(name)
            radar_html = (
                _radar_svg_html(
                    model_axes,
                    name,
                    cohort["baseline"],
                    soft_nonzero=int(beh.get("soft_nonzero_exits") or 0),
                    bypass_counts=beh.get("bypass_counts")
                    if isinstance(beh.get("bypass_counts"), dict)
                    else None,
                )
                if model_axes
                else ""
            )
            cmd_rows = ""
            cmds = sorted((beh.get("commands") or {}).items(), key=lambda x: -x[1])
            if cmds:
                par_cmds = beh.get("parallel_commands") or {}
                cmd_rows = (
                    '<section class="card"><h2>命令前缀分布</h2><table>'
                    "<thead><tr><th>命令前缀</th><th>执行</th><th>并行批次内</th></tr></thead><tbody>"
                    + "".join(
                        f"<tr><td><code>{html.escape(k)}</code></td><td>{v}</td><td>{par_cmds.get(k, 0)}</td></tr>"
                        for k, v in cmds[:20]
                    )
                    + "</tbody></table></section>"
                )
            beh_html = (
                '<section class="card"><h2>调优诊断</h2>'
                + radar_html
                + '<div class="meta" style="margin-top:8px">'
                + "<br>".join(html.escape(line) for line in lines)
                + "</div></section>"
                + cmd_rows
            )
        reasons = row.get("top_reason_codes") or {}
        if reasons:
            rmax = max(reasons.values()) or 1
            reason_html = (
                '<section class="card"><h2>该模型失败原因码</h2>'
                + "".join(
                    f'<div class="bar-row"><div class="bar-label">{html.escape(k)}</div>'
                    f'<div class="bar-track"><div style="width:{v / rmax * 100:.1f}%;background:var(--err)"></div></div>'
                    f'<div class="bar-val">{v}</div></div>'
                    for k, v in reasons.items()
                )
                + "</section>"
            )
        else:
            reason_html = ""
        m_trend = row.get("trend") or []
        trend_html = ""
        if m_trend:
            trend_html = (
                '<section class="card full"><h2>每日调用趋势</h2><table>'
                "<thead><tr><th>日期</th><th>请求</th><th>失败</th><th>Token</th><th>缓存命中</th><th>均耗时</th></tr></thead><tbody>"
                + "".join(
                    f"<tr><td>{html.escape(str(r['day']))}</td><td>{r['calls']}</td><td>{r['errors']}</td>"
                    f"<td>{r['tokens_total']:,}</td>"
                    f"<td>{f'{r['cache_hit_rate']:.0%}' if r['cache_hit_rate'] is not None else '—'}</td>"
                    f"<td>{f'{r['avg_duration_ms']/1000:.1f}s' if r['avg_duration_ms'] is not None else '—'}</td></tr>"
                    for r in m_trend[-14:]
                )
                + "</tbody></table></section>"
            )
        panels.append(
            f'<div class="view-panel" data-view-panel="model:{esc_name}" hidden>'
            f'<div class="meta" style="margin-bottom:10px">单价（每百万输入 / 缓存 / 输出）：{html.escape(rates)}</div>'
            f'<section class="kpis">{kpis}</section>'
            f'<div class="grid">{beh_html}{reason_html}{trend_html}</div>'
            f"</div>"
        )
    return "".join(panels)


def _multi_v2_sections_html(multi: dict[str, Any]) -> str:
    parts: list[str] = []

    oc_s = multi.get("outcome_summary") or {}
    cx_s = multi.get("context_roi_summary") or {}
    ds_s = multi.get("discovery_summary") or {}
    fl_s = multi.get("filter_roi_summary") or {}
    cal_s = multi.get("estimator_calibration") or {}
    lr_s = multi.get("llm_reliability_summary") or {}
    trunc = int((lr_s.get("finish_reasons") or {}).get("length_truncations", 0) or 0)
    bias = cal_s.get("mean_bias_pct")
    if any([oc_s, cx_s, ds_s, fl_s, cal_s.get("samples"), lr_s.get("total_retry_count"), trunc]):
        items = [
            ("验证覆盖率", _pct_text(oc_s.get("verify_coverage_rate"))),
            ("首次验证通过", _pct_text(oc_s.get("first_pass_verify_rate"))),
            ("返工比 Churn", _ratio_text(oc_s.get("churn_ratio"))),
            ("压缩后重读率", _pct_text(cx_s.get("post_compaction_reread_rate"))),
            ("未消费读取率", _pct_text(cx_s.get("wasted_read_rate"))),
            ("过滤净省 Token", f"{int(fl_s.get('est_saved_tokens', 0)):,}"),
            ("符号采纳率", _pct_text(ds_s.get("symbol_adoption_rate"))),
            ("估算偏差均偏", f"{bias:+.1f}%" if isinstance(bias, int | float) else "—"),
            ("LLM 重试 / 截断", f"{lr_s.get('total_retry_count', 0)} / {trunc}"),
        ]
        parts.append(
            '<section class="card full"><h2>结果质量 &amp; 上下文 ROI 总览</h2>'
            + _mini_kpis(items)
            + "</section>"
        )

    by_arch = multi.get("by_archetype") or {}
    if by_arch:
        rows = "".join(
            f"<tr><td><code>{html.escape(str(a))}</code></td><td>{r.get('sessions', 0)}</td>"
            f"<td>{_ms_text(r.get('avg_active_ms'))}</td>"
            f"<td>{int(r.get('avg_tokens') or 0):,}</td>"
            f"<td>{_pct_text(r.get('verify_coverage_rate'))}</td>"
            f"<td>{_pct_text(r.get('first_pass_verify_rate'))}</td>"
            f"<td>{_pct_text(r.get('hard_error_rate'))}</td>"
            f"<td>{html.escape(str(r.get('health_score_avg') if r.get('health_score_avg') is not None else '—'))}</td></tr>"
            for a, r in by_arch.items()
        )
        parts.append(
            '<section class="card full"><h2>任务类型（Archetype）分布</h2>'
            "<table><thead><tr><th>任务类型</th><th>会话</th><th>均耗时</th><th>均 Token</th><th>验证覆盖</th><th>首过率</th><th>硬错率</th><th>健康分</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></section>"
        )

    by_ver = multi.get("by_harness_version") or {}
    if by_ver:
        rows = "".join(
            f"<tr><td><code>{html.escape(str(k))}</code></td><td>{r.get('sessions', 0)}</td>"
            f"<td>{_pct_text(r.get('cache_hit_rate'))}</td>"
            f"<td>{_pct_text(r.get('verify_coverage_rate'))}</td>"
            f"<td>{_pct_text(r.get('first_pass_verify_rate'))}</td>"
            f"<td>{_pct_text(r.get('cmd_fail_rate'))}</td>"
            f"<td>{r.get('retry_count', 0)}</td>"
            f"<td>{html.escape(str(r.get('health_score_avg') if r.get('health_score_avg') is not None else '—'))}</td></tr>"
            for k, r in by_ver.items()
        )
        parts.append(
            '<section class="card full"><h2>Harness 版本切片</h2>'
            "<table><thead><tr><th>版本@SHA</th><th>会话</th><th>缓存命中</th><th>验证覆盖</th><th>首过率</th><th>命令失败率</th><th>重试</th><th>健康分</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></section>"
        )

    by_proto = multi.get("by_protocol") or {}
    if by_proto:
        rows = "".join(
            f"<tr><td><code>{html.escape(str(p))}</code></td><td>{r.get('calls', 0)}</td>"
            f"<td>{r.get('errors', 0)}</td><td>{r.get('retries', 0)}</td>"
            f"<td>{_ms_text(r.get('retry_backoff_ms', 0))}</td>"
            f"<td>{_ms_text(r.get('avg_ttft_ms'))}</td>"
            f"<td>{_ms_text(r.get('avg_duration_ms'))}</td>"
            f"<td>{_pct_text(r.get('cache_hit_rate'))}</td></tr>"
            for p, r in by_proto.items()
        )
        parts.append(
            '<section class="card full"><h2>协议可靠性</h2>'
            "<table><thead><tr><th>协议</th><th>调用</th><th>错误</th><th>重试</th><th>退避耗时</th><th>均TTFT</th><th>均耗时</th><th>缓存命中</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></section>"
        )

    return "".join(parts)


def render_multi_html(multi: dict[str, Any]) -> str:
    """渲染跨会话 RSI 趋势 HTML 看板：先总体统计，再按 model 分标签下钻。"""
    vm = build_multi_audit_view_model(multi)
    data_json = json.dumps(multi, ensure_ascii=False).replace("</", "<\\/")
    details: dict[str, dict[str, Any]] = multi.get("model_details") or {}
    tab_buttons = ['<button type="button" class="tab-btn active" data-view="overall">总体统计</button>']
    for mname in details:
        esc = html.escape(mname)
        tab_buttons.append(
            f'<button type="button" class="tab-btn" data-view="model:{esc}">{esc}</button>'
        )
    tabs_html = f'<nav class="tabs">{"".join(tab_buttons)}</nav>'
    overall = multi.get("overall") or {}
    comp_meta = ""
    if overall:
        comp_meta = (
            f" · full: {overall.get('full_sessions', 0)} / legacy: {overall.get('legacy_sessions', 0)}"
        )
    sw = multi.get("skill_window") or {}
    sw_meta = (
        f" · Skill 窗口: {sw.get('valid_sessions', 0)}/{sw.get('required_sessions', 30)}"
        if sw
        else ""
    )
    red = multi.get("redaction") or {}
    red_meta = f" · 脱敏: {html.escape(str(red.get('profile', 'none')))}" if red else ""
    arch = multi["scope"].get("archetype")
    arch_meta = f" · 类型: {html.escape(str(arch))}" if arch else ""
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<title>xSgent 跨会话审计与 RSI 趋势</title>
<style>{_CSS}
.tabs{{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:14px}}
.tab-btn.active{{background:var(--accent);color:#0b1020;border-color:var(--accent);font-weight:600}}
.click-row{{cursor:pointer}}
.click-row:hover td{{background:rgba(106,166,255,.08)}}
[hidden]{{display:none!important}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>xSgent 跨会话审计与 RSI 趋势</h1>
      <div class="meta">会话数: {multi["scope"]["session_count"]}{comp_meta} · 窗口: {multi["scope"]["since_days"] or "全部"} 天{arch_meta}{sw_meta}{red_meta}</div>
    </div>
    <div><button id="theme-btn" type="button">切换亮/暗</button></div>
  </header>
  {tabs_html}
  <div class="view-panel" data-view-panel="overall">
    <section id="overall-kpis" class="kpis"></section>
    <div class="grid">
      <section class="card full"><h2>模型横向对比（点击行切换至该模型）</h2><div id="model-cmp"></div></section>
      {_multi_v2_sections_html(multi)}
      {_vm_sections_html(vm, is_multi=True)}
      <section class="card full"><h2>T1 每日趋势</h2><div id="t1"></div></section>
      <section class="card full"><h2>RSI 失败登记表（Failure Registry）</h2><div id="rsi-reg"></div></section>
      <section class="card"><h2>T2 高频失败原因码</h2><div id="t2"></div></section>
      <section class="card"><h2>高频审核规则</h2><div id="t-rules"></div></section>
      <section class="card"><h2>T3 Skill 使用率与暴露税</h2><div id="t3-skill"></div></section>
      <section class="card"><h2>MCP 使用率与暴露税</h2><div id="t3-mcp"></div></section>
    </div>
  </div>
  {_model_detail_panels(multi)}
</div>
<script id="multi-data" type="application/json">{data_json}</script>
<script>
const M = JSON.parse(document.getElementById('multi-data').textContent);
const fmtMs = v => v == null ? '—' : (v < 1000 ? Math.round(v) + 'ms' : (v < 60000 ? (v/1000).toFixed(1) + 's' : Math.floor(v/60000) + 'm' + String(Math.round((v%60000)/1000)).padStart(2,'0') + 's'));
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
document.getElementById('theme-btn').onclick = () => {{
  const cur = document.documentElement.getAttribute('data-theme');
  document.documentElement.setAttribute('data-theme', cur === 'light' ? 'dark' : 'light');
}};
function selectView(view) {{
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.view === view));
  document.querySelectorAll('.view-panel').forEach(p => {{ p.hidden = p.dataset.viewPanel !== view; }});
}}
document.querySelectorAll('.tab-btn').forEach(b => b.addEventListener('click', () => selectView(b.dataset.view)));

// Overall KPIs
const O = M.overall || {{}};
const costsRaw = Object.entries(O.costs_by_currency || {{}}).map(([c,v]) => c + ' ' + Number(v).toFixed(4)).join(', ') || '—';
const hasUnpricedModel = Object.values(M.model_details || {{}}).some(d => d && d.cost == null);
const costs = costsRaw !== '—' && ((M.cost_coverage && M.cost_coverage.complete === false) || hasUnpricedModel) ? costsRaw + '（部分未计价）' : costsRaw;
const okpis = [
  ['会话数', M.scope.session_count],
  ['均主动耗时', fmtMs(O.avg_active_ms)],
  ['合计 Token', (O.tokens_total || 0).toLocaleString()],
  ['缓存命中率', O.cache_hit_rate != null ? Math.round(O.cache_hit_rate * 100) + '%' : '—'],
  ['命令失败率', O.cmd_fail_rate != null ? Math.round(O.cmd_fail_rate * 100) + '%' : '—'],
  ['估算总费用', costs],
  ['平均健康分', O.health_score_avg != null ? O.health_score_avg + '/100' : '—'],
  ['审核发现', (O.findings_total ?? 0) + ' 条'],
];
document.getElementById('overall-kpis').innerHTML = okpis.map(([k,v]) => `<div class="card kpi"><div class="label">${{esc(k)}}</div><div class="val">${{esc(v)}}</div></div>`).join('');

// Model comparison table (with unified effort filter: 全部 effort / 按 effort 拆分 / 单档 effort)
const cmp = document.getElementById('model-cmp');
const mEntries = Object.entries(M.model_details || {{}});
if (mEntries.length) {{
  const effOrder = ['minimal', 'low', 'medium', 'high', 'xhigh', 'default'];
  const effSet = new Set();
  mEntries.forEach(([, d]) => {{
    const be = (d.behavior || {{}}).by_effort || {{}};
    Object.entries(be).forEach(([k, er]) => {{ if ((er && er.requests) > 0) effSet.add(k); }});
  }});
  const efforts = Array.from(effSet).sort((a, b) => {{
    const ia = effOrder.indexOf(a), ib = effOrder.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
  }});
  let activeEffort = 'all';
  const renderModelCmp = () => {{
    const tabsHtml = efforts.length
      ? '<div class="tabs" style="margin:4px 0 8px">'
        + `<button class="tab${{activeEffort==='all'?' active':''}}" data-eff="all">全部 effort</button>`
        + `<button class="tab${{activeEffort==='split'?' active':''}}" data-eff="split">按 effort 拆分</button>`
        + efforts.map(e => `<button class="tab${{activeEffort===e?' active':''}}" data-eff="${{esc(e)}}">effort: ${{esc(e)}}</button>`).join('')
        + '</div>'
      : '';
    let tableHtml = '';
    if (activeEffort === 'all') {{
      tableHtml = '<table><thead><tr><th>模型</th><th>Effort</th><th>会话</th><th>请求</th><th>失败</th><th>Token</th><th>缓存命中</th><th>委派率</th><th>并行率</th><th>费用</th></tr></thead><tbody>'
        + mEntries.map(([name, d]) => {{
          const beh = d.behavior || {{}};
          const tr = beh.tool_requests || 0;
          const del = tr ? (100 * (beh.subagent_requests || 0) / tr).toFixed(1) + '%' : '—';
          const par = tr ? (100 * (beh.parallel_requests || 0) / tr).toFixed(1) + '%' : '—';
          const c = d.cost ? (d.cost.currency + ' ' + Number(d.cost.total_cost).toFixed(4)) : '—';
          const eKeys = Object.entries(beh.by_effort || {{}}).filter(([, r]) => (r && r.requests) > 0).sort((a, b) => (b[1].requests||0)-(a[1].requests||0)).map(([k]) => k);
          return `<tr class="click-row" data-jump="${{esc(name)}}"><td><code>${{esc(name)}}</code></td><td class="meta">${{esc(eKeys.join('/') || '—')}}</td><td>${{d.sessions ?? 0}}</td><td>${{d.calls ?? 0}}</td><td>${{d.errors ?? 0}}</td><td>${{(d.total_tokens || 0).toLocaleString()}}</td><td>${{d.cache_hit_rate != null ? Math.round(d.cache_hit_rate * 100) + '%' : '—'}}</td><td>${{del}}</td><td>${{par}}</td><td>${{esc(c)}}</td></tr>`;
        }}).join('') + '</tbody></table>';
    }} else {{
      const rows = [];
      mEntries.forEach(([name, d]) => {{
        const be = (d.behavior || {{}}).by_effort || {{}};
        const list = activeEffort === 'split'
          ? Object.entries(be).filter(([, r]) => (r && r.requests) > 0).sort((a, b) => (b[1].requests||0)-(a[1].requests||0))
          : (be[activeEffort] && be[activeEffort].requests > 0 ? [[activeEffort, be[activeEffort]]] : []);
        list.forEach(([eff, er]) => rows.push([name, eff, er]));
      }});
      tableHtml = rows.length
        ? '<table><thead><tr><th>模型</th><th>Effort</th><th>请求</th><th>工具/步</th><th>缓存命中</th><th>并行率</th><th>思考占比</th></tr></thead><tbody>'
          + rows.map(([name, eff, er]) => {{
            const tr = er.tool_requests || 0;
            const tps = tr ? ((er.emitted_tools || 0) / tr).toFixed(2) : '—';
            const par = tr ? Math.round(100 * (er.parallel_requests || 0) / tr) + '%' : '—';
            const pTok = er.prompt_tokens || 0;
            const cache = pTok > 0 ? Math.round(100 * (er.cached_tokens || 0) / pTok) + '%' : '—';
            const cTok = er.completion_tokens || 0;
            const reas = cTok > 0 ? Math.round(100 * (er.reasoning_tokens || 0) / cTok) + '%' : '—';
            return `<tr class="click-row" data-jump="${{esc(name)}}"><td><code>${{esc(name)}}</code></td><td><code>${{esc(eff)}}</code></td><td>${{er.requests ?? 0}}</td><td>${{tps}}</td><td>${{cache}}</td><td>${{par}}</td><td>${{reas}}</td></tr>`;
          }}).join('') + '</tbody></table>'
        : '<div class="meta">该 effort 档位下暂无模型记录。</div>';
    }}
    cmp.innerHTML = tabsHtml + tableHtml;
    cmp.querySelectorAll('[data-eff]').forEach(btn => btn.addEventListener('click', () => {{ activeEffort = btn.dataset.eff; renderModelCmp(); }}));
    cmp.querySelectorAll('[data-jump]').forEach(tr => tr.addEventListener('click', () => selectView('model:' + tr.dataset.jump)));
  }};
  renderModelCmp();
}} else {{
  cmp.innerHTML = '<div class="meta">暂无模型维度统计数据。</div>';
}}

// T1 daily trend
document.getElementById('t1').innerHTML = M.trend.length
  ? '<table><thead><tr><th>日期</th><th>会话</th><th>均主动耗时</th><th>命令失败率</th><th>缓存命中</th><th>Token</th><th>发现</th></tr></thead><tbody>'
    + M.trend.map(r => `<tr><td>${{esc(r.day)}}</td><td>${{r.sessions}}</td><td>${{fmtMs(r.avg_active_ms)}}</td><td>${{r.cmd_fail_rate!=null?Math.round(r.cmd_fail_rate*100)+'%':'—'}}</td><td>${{r.cache_hit_rate!=null?Math.round(r.cache_hit_rate*100)+'%':'—'}}</td><td>${{r.tokens_total.toLocaleString()}}</td><td>${{r.findings_count}}</td></tr>`).join('')
    + '</tbody></table>'
  : '<div class="meta">窗口内暂无会话。</div>';

// RSI Failure Registry
const rsi = M.failure_registry || [];
document.getElementById('rsi-reg').innerHTML = rsi.length
  ? '<table><thead><tr><th>优先级</th><th>类别</th><th>规则/前缀</th><th>状态</th><th>影响会话</th><th>次数</th><th>摘要与建议</th></tr></thead><tbody>'
    + rsi.slice(0, 20).map(item => `<tr><td>${{item.priority_score}}</td><td><code>${{esc(item.rsi_class)}}</code></td><td><code>${{esc(item.label || item.rule_id)}}</code></td><td><span class="badge ${{esc(item.severity)}}">${{esc(item.review_status || 'unreviewed')}}</span></td><td>${{item.affected_sessions}}</td><td>${{item.occurrences}}</td><td>${{esc(item.summary)}}<div class="meta">建议：${{esc(item.suggested_fix)}}</div></td></tr>`).join('')
    + '</tbody></table>'
  : '<div class="meta">暂未发现可聚类的问题。</div>';

// T2 reason codes
const renderBars = (elId, obj, color, emptyText) => {{
  const entries = Object.entries(obj || {{}});
  const maxV = entries.length ? entries[0][1] : 1;
  document.getElementById(elId).innerHTML = entries.slice(0, 12).map(([k,v]) => `<div class="bar-row"><div class="bar-label" title="${{esc(k)}}">${{esc(k)}}</div><div class="bar-track"><div style="width:${{v/maxV*100}}%;background:${{color}}"></div></div><div class="bar-val">${{v}}</div></div>`).join('') || `<div class="meta">${{emptyText}}</div>`;
}};
renderBars('t2', M.top_reason_codes, 'var(--err)', '暂无失败原因码。');
renderBars('t-rules', M.top_rules, 'var(--warn)', '暂无审核规则命中。');

// T3 Skill & MCP separated
document.getElementById('t3-skill').innerHTML = (M.skills || []).length
  ? '<table><thead><tr><th>Skill</th><th>暴露会话</th><th>调用</th><th>累计税 tok</th></tr></thead><tbody>'
    + M.skills.map(s => `<tr><td><code>${{esc(s.name)}}</code></td><td>${{s.exposed_sessions}}</td><td>${{s.calls}}</td><td>${{s.tax_tokens}}</td></tr>`).join('')
    + '</tbody></table>'
  : '<div class="meta">暂无 Skill 记录。</div>';
document.getElementById('t3-mcp').innerHTML = (M.mcp || []).length
  ? '<table><thead><tr><th>MCP</th><th>暴露会话</th><th>调用</th><th>错误</th><th>累计税 tok</th></tr></thead><tbody>'
    + M.mcp.map(m => `<tr><td><code>${{esc(m.name)}}</code></td><td>${{m.exposed_sessions}}</td><td>${{m.calls}}</td><td>${{m.errors ?? 0}}</td><td>${{m.tax_tokens}}</td></tr>`).join('')
    + '</tbody></table>'
  : '<div class="meta">暂无 MCP 记录。</div>';
</script>
</body>
</html>
"""
