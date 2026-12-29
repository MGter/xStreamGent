// 统计可视化面板：用量构成、tok/s 吞吐走势、缓存命中仪表、上下文占用与逐次请求明细。
// 全部使用零外链原生 SVG（createElementNS）与现有 CSS 变量，兼容深浅色主题与严格 CSP。
import { callHere, state } from "./api.js";
import { formatCachePrefixLabel, formatRequestCountLabel } from "./metrics_state.js";
import { attempt, h, iconButton } from "./util.js";

const SVG_NS = "http://www.w3.org/2000/svg";

export const metricsPanel = h("section.panel.metrics-panel", { tabIndex: -1, ariaLabel: "统计" });
const head = h("header.metrics-head");
const body = h("div.metrics-body");
metricsPanel.append(head, body);

let currentData = null;
let currentLiveRate = 0;
const metricsListeners = new Set();

function notifyMetricsListeners() {
  for (const fn of metricsListeners) {
    try {
      fn(currentData, currentLiveRate);
    } catch {
      // 单个监听者异常不影响其他视图刷新
    }
  }
}

export function onMetricsChange(listener) {
  metricsListeners.add(listener);
  return () => metricsListeners.delete(listener);
}

export function getMetricsState() {
  return { data: currentData, liveRate: currentLiveRate };
}

function svgEl(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  for (const child of children.flat()) {
    if (child !== null && child !== undefined && child !== false) node.append(child);
  }
  return node;
}

export function fmtCount(n) {
  const v = Math.max(0, Number(n) || 0);
  if (v < 1000) return String(Math.round(v));
  let scaled = v;
  for (const unit of ["K", "M", "B", "T"]) {
    scaled /= 1000;
    const rounded = Math.round(scaled * 10) / 10;
    if (rounded < 1000 || unit === "T") return `${String(rounded).replace(/\.0$/, "")}${unit}`;
  }
  return String(v);
}

export function fmtRate(rate) {
  const v = Number(rate) || 0;
  if (v <= 0) return "—";
  return v >= 100 ? `${Math.round(v)} tok/s` : `${v.toFixed(1)} tok/s`;
}

function fmtPct(ratio) {
  if (ratio === null || ratio === undefined) return "—";
  return `${(ratio * 100).toFixed(1)}%`;
}

function fmtMs(ms) {
  if (ms === null || ms === undefined) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`;
}

function cacheTone(rate) {
  if (rate === null || rate === undefined) return "dim";
  if (rate >= 0.7) return "good";
  if (rate >= 0.4) return "warn";
  return "bad";
}

function cacheColorVar(rate) {
  if (rate === null || rate === undefined) return "var(--dim)";
  if (rate >= 0.7) return "var(--green)";
  if (rate >= 0.4) return "var(--yellow)";
  return "var(--red)";
}

/** 环形缓存命中仪表 SVG（64×64） */
function cacheGauge(rate) {
  const size = 64, r = 24, cx = 32, cy = 32;
  const circ = 2 * Math.PI * r;
  const clamped = rate === null || rate === undefined ? 0 : Math.max(0, Math.min(1, rate));
  const offset = circ * (1 - clamped);
  const color = cacheColorVar(rate);
  const label = rate === null || rate === undefined ? "—" : `${Math.round(clamped * 100)}%`;
  const svg = svgEl("svg", { viewBox: `0 0 ${size} ${size}`, class: "gauge-svg", "aria-hidden": "true" },
    svgEl("circle", { cx, cy, r, fill: "none", stroke: "var(--boost)", "stroke-width": 6 }),
    svgEl("circle", {
      cx, cy, r, fill: "none", stroke: color, "stroke-width": 6,
      "stroke-linecap": "round", "stroke-dasharray": circ.toFixed(2),
      "stroke-dashoffset": offset.toFixed(2),
      transform: `rotate(-90 ${cx} ${cy})`,
    }),
    svgEl("text", {
      x: cx, y: cy + 4, "text-anchor": "middle", fill: "var(--fg)",
      "font-size": "13", "font-weight": "650",
    }, label),
  );
  return svg;
}

/** 交互 SVG 折线面积图：tok/s 生成速率走势 */
function speedChartCard(series, speed) {
  const points = series.filter((row) => row.tokPerSec !== null && row.tokPerSec > 0);
  const readout = h("div.chart-readout.dim", {}, points.length
    ? `悬停数据点查看单次详情 · 加权均值 ${fmtRate(speed.avgTokPerSec)} · 峰值 ${fmtRate(speed.peakTokPerSec)}`
    : "发送对话后将在此绘制每次请求的 tok/s 趋势曲线");
  if (!points.length) {
    return h("section.chart-card", {}, h("div.chart-head", {}, h("b", {}, "生成速率走势 (tok/s)")), readout);
  }
  const W = 440, H = 136, padL = 38, padR = 12, padT = 12, padB = 22;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const maxVal = Math.max(...points.map((p) => p.tokPerSec), speed.avgTokPerSec || 0, 10) * 1.15;
  const xAt = (i) => (points.length === 1 ? padL + plotW / 2 : padL + (i / (points.length - 1)) * plotW);
  const yAt = (v) => padT + plotH - (Math.max(0, v) / maxVal) * plotH;

  const gridNodes = [];
  for (let step = 0; step <= 3; step += 1) {
    const val = (maxVal * step) / 3;
    const y = yAt(val);
    gridNodes.push(
      svgEl("line", { x1: padL, x2: W - padR, y1: y.toFixed(1), y2: y.toFixed(1), stroke: "var(--line-soft)", "stroke-width": 1 }),
      svgEl("text", { x: padL - 5, y: (y + 3.5).toFixed(1), "text-anchor": "end", fill: "var(--dim)", "font-size": 9.5 }, Math.round(val)),
    );
  }
  const coords = points.map((p, i) => [xAt(i), yAt(p.tokPerSec)]);
  const linePath = coords.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaPath = points.length > 1
    ? `${linePath} L${coords[coords.length - 1][0].toFixed(1)},${(padT + plotH).toFixed(1)} L${coords[0][0].toFixed(1)},${(padT + plotH).toFixed(1)} Z`
    : "";

  const avgNodes = [];
  if (speed.avgTokPerSec) {
    const ay = yAt(speed.avgTokPerSec);
    avgNodes.push(svgEl("line", {
      x1: padL, x2: W - padR, y1: ay.toFixed(1), y2: ay.toFixed(1),
      stroke: "var(--accent)", "stroke-width": 1, "stroke-dasharray": "4 3", opacity: 0.85,
    }));
  }

  const xLabels = [];
  const labelSteps = points.length <= 6 ? points.map((_, i) => i) : [0, Math.floor((points.length - 1) / 2), points.length - 1];
  for (const idx of new Set(labelSteps)) {
    xLabels.push(svgEl("text", {
      x: xAt(idx).toFixed(1), y: H - 5, "text-anchor": "middle", fill: "var(--dim)", "font-size": 9.5,
    }, `#${points[idx].index}`));
  }

  const dots = points.map((p, i) => {
    const [x, y] = coords[i];
    const detail = `#${p.index} · ${fmtRate(p.tokPerSec)} · 首字 ${fmtMs(p.ttftMs)} · 输出 ${fmtCount(p.completion)} · 耗时 ${fmtMs(p.durationMs)}${p.model ? ` · ${p.model}` : ""}`;
    const dot = svgEl("circle", { cx: x.toFixed(1), cy: y.toFixed(1), r: 3.6, fill: "var(--primary)", stroke: "var(--surface)", "stroke-width": 1.4, class: "chart-dot" });
    const hit = svgEl("circle", { cx: x.toFixed(1), cy: y.toFixed(1), r: 10, fill: "transparent", class: "chart-hit", tabindex: 0 });
    const show = () => { readout.textContent = detail; dot.setAttribute("r", "5.2"); };
    const hide = () => { dot.setAttribute("r", "3.6"); };
    hit.addEventListener("pointerenter", show);
    hit.addEventListener("focus", show);
    hit.addEventListener("pointerleave", hide);
    hit.addEventListener("blur", hide);
    return svgEl("g", {}, dot, hit);
  });

  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart-svg", role: "img", "aria-label": "生成速率走势图" },
    ...gridNodes,
    areaPath ? svgEl("path", { d: areaPath, fill: "var(--primary)", opacity: 0.14 }) : null,
    ...avgNodes,
    points.length > 1 ? svgEl("path", { d: linePath, fill: "none", stroke: "var(--primary)", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }) : null,
    ...xLabels,
    ...dots,
  );
  return h("section.chart-card", {},
    h("div.chart-head", {}, h("b", {}, "生成速率走势 (tok/s)"), h("span.dim.small", {}, `${points.length} 次采样`)),
    readout,
    svg,
  );
}

/** 交互 SVG 堆叠柱状图 + 缓存命中率折线：每次请求用量与缓存 */
function usageCacheChartCard(series) {
  const readout = h("div.chart-readout.dim", {}, series.length
    ? "悬停柱子查看单次用量与缓存命中率（绿=缓存命中 · 蓝=新输入 · 橙=输出 · 黄线=命中率）"
    : "暂无逐次请求记录");
  if (!series.length) {
    return h("section.chart-card", {}, h("div.chart-head", {}, h("b", {}, "每次请求用量 & 缓存命中")), readout);
  }
  const W = 440, H = 148, padL = 40, padR = 32, padT = 12, padB = 22;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const maxTok = Math.max(...series.map((r) => r.prompt + r.completion), 1) * 1.1;
  const slotW = plotW / series.length;
  const barW = Math.max(4, Math.min(22, slotW * 0.68));
  const yPct = (r) => padT + plotH - Math.max(0, Math.min(1, r)) * plotH;

  const gridNodes = [];
  for (let s = 0; s <= 2; s += 1) {
    const ratio = s / 2;
    const y = padT + plotH - ratio * plotH;
    gridNodes.push(
      svgEl("line", { x1: padL, x2: W - padR, y1: y.toFixed(1), y2: y.toFixed(1), stroke: "var(--line-soft)", "stroke-width": 1 }),
      svgEl("text", { x: padL - 5, y: (y + 3.5).toFixed(1), "text-anchor": "end", fill: "var(--dim)", "font-size": 9 }, fmtCount(maxTok * ratio)),
      svgEl("text", { x: W - padR + 5, y: (y + 3.5).toFixed(1), "text-anchor": "start", fill: "var(--yellow)", "font-size": 9 }, `${Math.round(ratio * 100)}%`),
    );
  }

  const barGroups = [];
  const rateCoords = [];
  series.forEach((row, i) => {
    const cx = padL + slotW * (i + 0.5);
    const x = cx - barW / 2;
    const cachedH = (row.cached / maxTok) * plotH;
    const uncachedH = (row.uncached / maxTok) * plotH;
    const compH = (row.completion / maxTok) * plotH;
    const yCached = padT + plotH - cachedH;
    const yUncached = yCached - uncachedH;
    const yComp = yUncached - compH;
    if (row.cacheRate !== null && row.cacheRate !== undefined) {
      rateCoords.push([cx, yPct(row.cacheRate), row]);
    }
    const detail = `#${row.index} · ${row.model || '未知'} · ${row.cost || '未定价'} · 输入 ${fmtCount(row.prompt)}（缓存 ${fmtCount(row.cached)}，${fmtPct(row.cacheRate)}）· 输出 ${fmtCount(row.completion)}${row.reasoning ? `（思考 ${fmtCount(row.reasoning)}）` : ""}${row.tokPerSec ? ` · ${fmtRate(row.tokPerSec)}` : ""}`;
    const hit = svgEl("rect", { x: (cx - slotW / 2).toFixed(1), y: padT, width: slotW.toFixed(1), height: plotH, fill: "transparent", class: "chart-hit", tabindex: 0 });
    const grp = svgEl("g", { class: "bar-col" },
      cachedH > 0.3 ? svgEl("rect", { x: x.toFixed(1), y: yCached.toFixed(1), width: barW.toFixed(1), height: cachedH.toFixed(1), fill: "var(--green)", rx: 1.5 }) : null,
      uncachedH > 0.3 ? svgEl("rect", { x: x.toFixed(1), y: yUncached.toFixed(1), width: barW.toFixed(1), height: uncachedH.toFixed(1), fill: "var(--blue)", rx: 1.5 }) : null,
      compH > 0.3 ? svgEl("rect", { x: x.toFixed(1), y: yComp.toFixed(1), width: barW.toFixed(1), height: compH.toFixed(1), fill: "var(--primary)", rx: 1.5 }) : null,
      hit,
    );
    const show = () => { readout.textContent = detail; grp.classList.add("hover"); };
    const hide = () => { grp.classList.remove("hover"); };
    hit.addEventListener("pointerenter", show);
    hit.addEventListener("focus", show);
    hit.addEventListener("pointerleave", hide);
    hit.addEventListener("blur", hide);
    barGroups.push(grp);
  });

  const ratePath = rateCoords.length > 1
    ? rateCoords.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ")
    : "";
  const rateDots = rateCoords.map(([x, y]) =>
    svgEl("circle", { cx: x.toFixed(1), cy: y.toFixed(1), r: 2.3, fill: "var(--yellow)", stroke: "var(--surface)", "stroke-width": 1 })
  );

  const xLabels = [];
  const idxs = series.length <= 6 ? series.map((_, i) => i) : [0, Math.floor((series.length - 1) / 2), series.length - 1];
  for (const idx of new Set(idxs)) {
    xLabels.push(svgEl("text", {
      x: (padL + slotW * (idx + 0.5)).toFixed(1), y: H - 5, "text-anchor": "middle", fill: "var(--dim)", "font-size": 9.5,
    }, `#${series[idx].index}`));
  }

  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart-svg", role: "img", "aria-label": "每次请求用量与缓存堆叠图" },
    ...gridNodes,
    ...barGroups,
    ratePath ? svgEl("path", { d: ratePath, fill: "none", stroke: "var(--yellow)", "stroke-width": 1.6, "stroke-linejoin": "round" }) : null,
    ...rateDots,
    ...xLabels,
  );
  return h("section.chart-card", {},
    h("div.chart-head", {}, h("b", {}, "每次请求用量 & 缓存命中"), h("span.dim.small", {}, `最近 ${series.length} 次`)),
    readout,
    svg,
  );
}

/** 环形饼图 + 折线引出标注（带左右分侧防重叠错位与中心悬停读数） */
function donutCalloutCard(title, rawItems, subtitle = "", { maxSlices = 6, minShare = 0.02 } = {}) {
  const raw = (rawItems || [])
    .filter((it) => Number(it.value || 0) > 0)
    .sort((a, b) => Number(b.value || 0) - Number(a.value || 0));
  if (!raw.length) {
    return h("section.chart-card", {},
      h("div.chart-head", {}, h("b", {}, title), subtitle ? h("span.dim.small", {}, subtitle) : null),
      h("div.dim.small", { style: "padding:10px 0" }, "暂无统计数据"),
    );
  }
  const total = raw.reduce((sum, it) => sum + Number(it.value || 0), 0) || 1;
  // 占比过小（<2%）或超出上限的尾部项自动归入「其他」，防止引出线拉爆卡片
  const kept = [];
  const folded = [];
  for (const it of raw) {
    const share = Number(it.value || 0) / total;
    if (kept.length < maxSlices - 1 && (share >= minShare || raw.length <= 4)) {
      kept.push(it);
    } else {
      folded.push(it);
    }
  }
  const items = [...kept];
  if (folded.length === 1 && items.length < maxSlices) {
    items.push(folded[0]);
  } else if (folded.length >= 1) {
    const otherVal = folded.reduce((s, it) => s + Number(it.value || 0), 0);
    const detailLines = folded
      .slice(0, 12)
      .map((it) => `${it.label} ${fmtCount(it.value)} (${((it.value / total) * 100).toFixed(1)}%)`);
    if (folded.length > 12) detailLines.push(`…共 ${folded.length} 项`);
    items.push({
      label: `其他 (${folded.length}项)`,
      value: otherVal,
      color: "var(--dim)",
      tooltipExtra: detailLines.join("\n"),
    });
  }
  const W = 380, H = 212;
  const cx = W / 2, cy = H / 2 + 2;
  const R = 62, rIn = 37;
  const ns = "http://www.w3.org/2000/svg";
  const mk = (tag, attrs = {}) => {
    const el = document.createElementNS(ns, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    return el;
  };
  const svg = mk("svg", { viewBox: `0 0 ${W} ${H}`, class: "donut-callout-svg", role: "img", "aria-label": title });

  let angle = -Math.PI / 2;
  const slices = items.map((it, idx) => {
    const frac = it.value / total;
    const sweep = frac * Math.PI * 2;
    const start = angle;
    const end = angle + sweep;
    const mid = (start + end) / 2;
    angle = end;
    return { ...it, idx, frac, start, end, mid };
  });

  const left = [], right = [];
  const rOuter = R + 11;
  slices.forEach((s) => {
    const cos = Math.cos(s.mid), sin = Math.sin(s.mid);
    const side = cos >= 0 ? "right" : "left";
    const entry = {
      ...s,
      side,
      x0: cx + cos * R,
      y0: cy + sin * R,
      x1: cx + cos * rOuter,
      y1: cy + sin * rOuter,
      ly: cy + sin * (R + 17),
    };
    (side === "right" ? right : left).push(entry);
  });

  const minGap = 24, topBound = 18, botBound = H - 14;
  const relax = (list) => {
    list.sort((a, b) => a.ly - b.ly);
    for (let i = 1; i < list.length; i++) {
      if (list[i].ly - list[i - 1].ly < minGap) list[i].ly = list[i - 1].ly + minGap;
    }
    if (list.length && list[list.length - 1].ly > botBound) {
      list[list.length - 1].ly = botBound;
      for (let i = list.length - 2; i >= 0; i--) {
        if (list[i + 1].ly - list[i].ly < minGap) list[i].ly = list[i + 1].ly - minGap;
      }
    }
    if (list.length && list[0].ly < topBound) {
      list[0].ly = topBound;
      for (let i = 1; i < list.length; i++) {
        if (list[i].ly - list[i - 1].ly < minGap) list[i].ly = list[i - 1].ly + minGap;
      }
    }
  };
  relax(left);
  relax(right);

  const arcPath = (start, end) => {
    const span = end - start;
    if (span >= Math.PI * 2 - 0.002) {
      const m1 = start + Math.PI;
      return `${arcPath(start, m1 - 0.001)} ${arcPath(m1, end - 0.001)}`;
    }
    const gap = slices.length > 1 ? Math.min(0.014, span * 0.25) : 0;
    const s0 = start, e0 = end - gap;
    const large = e0 - s0 > Math.PI ? 1 : 0;
    const sx1 = cx + Math.cos(s0) * R, sy1 = cy + Math.sin(s0) * R;
    const ex1 = cx + Math.cos(e0) * R, ey1 = cy + Math.sin(e0) * R;
    const sx2 = cx + Math.cos(e0) * rIn, sy2 = cy + Math.sin(e0) * rIn;
    const ex2 = cx + Math.cos(s0) * rIn, ey2 = cy + Math.sin(s0) * rIn;
    return `M ${sx1.toFixed(2)} ${sy1.toFixed(2)} A ${R} ${R} 0 ${large} 1 ${ex1.toFixed(2)} ${ey1.toFixed(2)} L ${sx2.toFixed(2)} ${sy2.toFixed(2)} A ${rIn} ${rIn} 0 ${large} 0 ${ex2.toFixed(2)} ${ey2.toFixed(2)} Z`;
  };

  const centerVal = mk("text", { x: cx, y: cy - 3, "text-anchor": "middle", class: "donut-center-val" });
  centerVal.textContent = fmtCount(total);
  const centerSub = mk("text", { x: cx, y: cy + 13, "text-anchor": "middle", class: "donut-center-sub" });
  centerSub.textContent = "总计";

  const sliceEls = new Map();
  const leaderEls = new Map();
  const setHover = (idx) => {
    svg.classList.toggle("has-hover", idx != null);
    sliceEls.forEach((el, k) => el.classList.toggle("hot", k === idx));
    leaderEls.forEach((el, k) => el.classList.toggle("hot", k === idx));
    if (idx == null) {
      centerVal.textContent = fmtCount(total);
      centerSub.textContent = "总计";
    } else {
      const s = slices[idx];
      centerVal.textContent = `${(s.frac * 100).toFixed(1)}%`;
      centerSub.textContent = `${s.label} · ${fmtCount(s.value)}`;
    }
  };

  slices.forEach((s) => {
    const p = mk("path", { d: arcPath(s.start, s.end), fill: s.color, class: "donut-slice" });
    const tip = mk("title");
    tip.textContent = `${s.label}：${s.value.toLocaleString()} tokens（${(s.frac * 100).toFixed(1)}%）${s.tooltipExtra ? `\n${s.tooltipExtra}` : ""}`;
    p.appendChild(tip);
    p.addEventListener("mouseenter", () => setHover(s.idx));
    p.addEventListener("mouseleave", () => setHover(null));
    svg.appendChild(p);
    sliceEls.set(s.idx, p);
  });

  [...left, ...right].forEach((e) => {
    const g = mk("g", { class: "donut-leader" });
    const elbowX = e.side === "right" ? Math.max(e.x1 + 8, cx + R + 20) : Math.min(e.x1 - 8, cx - R - 20);
    const endX = e.side === "right" ? elbowX + 14 : elbowX - 14;
    g.appendChild(mk("polyline", {
      points: `${e.x0.toFixed(1)},${e.y0.toFixed(1)} ${elbowX.toFixed(1)},${e.ly.toFixed(1)} ${endX.toFixed(1)},${e.ly.toFixed(1)}`,
      fill: "none",
      stroke: e.color,
      "stroke-width": "1.3",
      opacity: "0.85",
    }));
    g.appendChild(mk("circle", { cx: e.x0.toFixed(1), cy: e.y0.toFixed(1), r: "2.2", fill: e.color }));
    const tx = e.side === "right" ? endX + 5 : endX - 5;
    const anchor = e.side === "right" ? "start" : "end";
    const shortLabel = e.label.length > 7 ? `${e.label.slice(0, 6)}…` : e.label;
    const lbl = mk("text", { x: tx.toFixed(1), y: (e.ly - 1).toFixed(1), "text-anchor": anchor, class: "donut-lbl" });
    lbl.textContent = shortLabel;
    const sub = mk("text", { x: tx.toFixed(1), y: (e.ly + 11).toFixed(1), "text-anchor": anchor, class: "donut-sub" });
    sub.textContent = `${(e.frac * 100).toFixed(1)}% · ${fmtCount(e.value)}`;
    g.appendChild(lbl);
    g.appendChild(sub);
    g.addEventListener("mouseenter", () => setHover(e.idx));
    g.addEventListener("mouseleave", () => setHover(null));
    svg.appendChild(g);
    leaderEls.set(e.idx, g);
  });

  svg.appendChild(centerVal);
  svg.appendChild(centerSub);
  return h("section.chart-card", {},
    h("div.chart-head", {}, h("b", {}, title), subtitle ? h("span.dim.small", {}, subtitle) : null),
    svg,
  );
}

/** Token 用量构成（环形饼图 + 折线引出） */
function compositionCard(usage) {
  const segments = [
    { key: "cached", label: "缓存命中", value: usage.cached, color: "var(--green)" },
    { key: "uncached", label: "新输入", value: usage.uncached, color: "var(--blue)" },
    { key: "reasoning", label: "推理思考", value: usage.reasoning, color: "var(--purple)" },
    { key: "visible", label: "正文输出", value: usage.visible, color: "var(--primary)" },
  ];
  const sub = usage.subagentTotal > 0 ? `含子代理总计 ${fmtCount(usage.grandTotal)}` : "";
  return donutCalloutCard("Token 用量构成", segments, sub);
}

/** 水平条列表（上下文构成 / 工具输出） */
function barListCard(title, rows, subtitle = "") {
  if (!rows.length) return null;
  const maxVal = Math.max(...rows.map((r) => r.value), 1);
  return h("section.chart-card", {},
    h("div.chart-head", {}, h("b", {}, title), subtitle ? h("span.dim.small", {}, subtitle) : null),
    h("div.bar-list", {}, ...rows.map((row) =>
      h("div.bar-row", {},
        h("div.bar-meta", {}, h("span.bar-name", { title: row.label }, row.label), h("span.dim.mono", {}, row.meta)),
        h("div.bar-track", {}, h("div.bar-fill", { style: `width:${Math.max(2, (row.value / maxVal) * 100).toFixed(1)}%;background:${row.color || "var(--blue)"}` }))))),
  );
}

/** 逐次请求明细表（默认折叠，点开可逐行核对） */
function requestTable(series) {
  if (!series.length) return null;
  const rows = [...series].reverse().slice(0, 20);
  return h("details.chart-card.metrics-details", {},
    h("summary", {}, `逐次请求明细（最近 ${rows.length} 条）`),
    h("div.table-wrap", {},
      h("table.metrics-table", {},
        h("thead", {}, h("tr", {},
          h("th", {}, "#"), h("th", {}, "模型"), h("th", {}, "费用"), h("th", {}, "输入"), h("th", {}, "缓存"),
          h("th", {}, "输出"), h("th", {}, "TTFT"), h("th", {}, "tok/s"))),
        h("tbody", {}, ...rows.map((r) => h("tr", {},
          h("td", {}, `#${r.index}`),
          h("td", {}, r.model || "未知"), h("td", {}, r.cost || "未定价"),
          h("td", {}, fmtCount(r.prompt)),
          h("td", { className: `tone-${cacheTone(r.cacheRate)}` }, fmtPct(r.cacheRate)),
          h("td", {}, fmtCount(r.completion)),
          h("td", {}, fmtMs(r.ttftMs)),
          h("td", {}, fmtRate(r.tokPerSec))))))),
  );
}

/** 构建 4 张核心 KPI 卡片（总用量 / 速率 / 缓存命中 / 上下文窗口），供统计面板与右侧新建面板共用。 */
export function buildMetricsKpiGrid(data, liveRate = 0, { compact = false, onOpen = null } = {}) {
  const { usage, cache, speed, context, cost } = data;
  const shownRate = liveRate > 0 ? liveRate : speed.latestTokPerSec;
  const ctxPct = context.ratio !== null && context.ratio !== undefined ? Math.min(1, Math.max(0, context.ratio)) : null;
  const ctxColor = ctxPct === null ? "var(--blue)" : ctxPct >= 0.8 ? "var(--red)" : ctxPct >= 0.6 ? "var(--yellow)" : "var(--blue)";

  const cardTag = onOpen ? "button" : "div";
  const baseCls = compact ? "ov-metrics-card" : "metric-card";
  const makeCard = (extraCls, title, ...children) => {
    const props = onOpen
      ? { type: "button", title: `${title} · 点击打开统计详情`, onclick: onOpen }
      : {};
    return h(`${cardTag}.${baseCls}${extraCls ? `.${extraCls}` : ""}`, props, ...children);
  };

  const gridCls = compact ? "div.ov-box.ov-metrics-grid" : "div.metrics-grid";
  return h(gridCls, {},
    makeCard("", "总用量",
      h("span.metric-label", {}, "总用量"),
      h("b.metric-value", {}, fmtCount(usage.total)),
      h("div.metric-sub.dim", {}, `↑ ${fmtCount(usage.prompt)} · ↓ ${fmtCount(usage.completion)}`),
      usage.subagentTotal > 0 ? h("div.metric-sub.dim", {}, `子代理 +${fmtCount(usage.subagentTotal)}`) : null,
      cost ? h("div.metric-sub.accent", {}, cost.saved > 0 ? `${cost.formatted}（省 ${cost.currency} ${cost.saved.toFixed(4)}）` : cost.formatted) : null,
    ),
    makeCard("", liveRate > 0 ? "实时速率" : "生成速率",
      h("span.metric-label", {}, liveRate > 0 ? "实时速率" : "生成速率"),
      h("b.metric-value.primary", {}, fmtRate(shownRate)),
      h("div.metric-sub.dim", {}, `均值 ${fmtRate(speed.avgTokPerSec)} · 峰值 ${fmtRate(speed.peakTokPerSec)}`),
      h("div.metric-sub.dim", {}, `首字 ${fmtMs(speed.avgTtftMs)}${speed.p95TtftMs !== null ? ` · P95 ${fmtMs(speed.p95TtftMs)}` : ""}`),
    ),
    makeCard("metric-gauge-card", "缓存命中",
      cacheGauge(cache.hitRate),
      h("div.metric-gauge-meta", {},
        h("span.metric-label", {}, "缓存命中"),
        h("div.metric-sub", {}, `命中 ${fmtCount(cache.cachedTokens)}`),
        h("div.metric-sub.dim", {}, `新输入 ${fmtCount(cache.uncachedTokens)}`),
        (() => {
          const st = formatCachePrefixLabel(cache, speed);
          return h(st.warning ? "div.metric-sub.warning" : "div.metric-sub.dim", {}, st.text);
        })(),
      ),
    ),
    makeCard("", "上下文窗口",
      h("span.metric-label", {}, "上下文窗口"),
      h("b.metric-value", {}, ctxPct !== null ? `${(ctxPct * 100).toFixed(1)}%` : fmtCount(context.current)),
      ctxPct !== null ? h("div.bar-track.ctx-track", {}, h("div.bar-fill", { style: `width:${(ctxPct * 100).toFixed(1)}%;background:${ctxColor}` })) : null,
      h("div.metric-sub.dim", {}, context.max ? `${fmtCount(context.current)} / ${fmtCount(context.max)}` : `估算 ${fmtCount(context.estimated)}`),
      h("div.metric-sub.dim", {}, formatRequestCountLabel(speed, context.compactions)),
    ),
  );
}

function draw() {
  const data = currentData;
  head.replaceChildren(
    h("b", {}, "用量 · tok/s · 缓存"),
    currentLiveRate > 0 ? h("span.live-pill", {}, `⚡ ${fmtRate(currentLiveRate)}`) : null,
    h("span.spacer"),
    iconButton("refresh", "刷新统计（含完整上下文构成）", () => refreshMetrics(true)),
  );
  if (!data) {
    body.replaceChildren(h("p.dim.empty", {}, "打开会话后自动展示用量、速率与缓存可视化统计。"));
    return;
  }
  const { usage, cache, speed, context, tools, series } = data;
  const kpis = buildMetricsKpiGrid(data, currentLiveRate);

  const contextCard = (() => {
    const parts = context.parts || [];
    if (!parts.length) return null;
    // 先把多个「系统提示词·xxx」子段归并为单一「系统提示词」大类，明细保留在悬停提示中
    let sysTokens = 0;
    const sysSubs = [];
    const grouped = [];
    for (const p of parts) {
      const tok = Number(p.tokens || 0);
      if (tok <= 0) continue;
      if (String(p.name || "").startsWith("系统提示词")) {
        sysTokens += tok;
        sysSubs.push(`${p.name} ${fmtCount(tok)}`);
      } else {
        grouped.push({
          label: p.name,
          value: tok,
          color: p.name === "工具定义" ? "var(--accent)"
            : p.name === "工具结果" ? "var(--primary)"
            : p.name.includes("用户") ? "var(--green)"
            : "var(--blue)",
        });
      }
    }
    if (sysTokens > 0) {
      grouped.push({
        label: "系统提示词",
        value: sysTokens,
        color: "var(--purple)",
        tooltipExtra: sysSubs.length > 1 ? sysSubs.slice(0, 12).join("\n") : "",
      });
    }
    return donutCalloutCard(
      "上下文构成（估算 tokens）",
      grouped,
      `合计 ${fmtCount(context.estimated)}`,
    );
  })();

  const toolsCard = barListCard(
    "工具输出与耗时（本进程 Top 6）",
    (tools || []).slice(0, 6).map((t) => ({
      label: `${t.name}${t.errors ? ` (${t.errors} 错)` : ""}`,
      value: Math.max(t.estTokens, 1),
      meta: `${t.calls}次 · ≈${fmtCount(t.estTokens)} tok · ${t.avgSeconds}s`,
      color: t.errors ? "var(--red)" : "var(--green)",
    })),
    data.deduplicatedReads ? `重复读取去重 ${data.deduplicatedReads} 次` : "",
  );

  const breaksCard = cache.breaks?.length
    ? h("section.chart-card", {},
      h("div.chart-head", {}, h("b", {}, "前缀缓存诊断"), h("span.warning.small", {}, `${cache.breakCount} 次变动`)),
      h("ul.breaks-list", {}, ...cache.breaks.map((note) => h("li.dim", {}, note))),
    )
    : null;

  body.replaceChildren(
    ...[
      kpis,
      data.models?.length ? h("section.chart-card", {},
        h("div.chart-head", {}, h("b", {}, "按模型估算费用")),
        h("div.dim.small", {}, "每百万 Token 单价（输入 / 缓存读取 / 输出）"),
        ...data.models.map(({ model, price: p, formatted, tokens }) => h("div", {},
          h("b", {}, `${model} · ${formatted || '未定价'}`),
          h("div.dim.small", {}, `${fmtCount(tokens)} tok${p ? ` · ${p.currency} ${[p.input_per_million, p.cached_input_per_million ?? p.input_per_million, p.output_per_million].map(n => +n.toPrecision(10)).join(' / ')}` : ''}`)))) : null,
      compositionCard(usage),
      speedChartCard(series || [], speed),
      usageCacheChartCard(series || []),
      contextCard,
      toolsCard,
      breaksCard,
      requestTable(series || []),
    ].filter(Boolean),
  );
}

export function showMetrics(data) {
  currentData = data ?? null;
  draw();
  notifyMetricsListeners();
}

export function setLiveRate(rate) {
  const next = Number(rate) || 0;
  if (next === currentLiveRate) return;
  currentLiveRate = next;
  if (metricsPanel.isConnected) draw();
  notifyMetricsListeners();
}

export async function refreshMetrics(includeContext = true) {
  if (!state.meta) return;
  const session = state.meta.id;
  const data = await attempt(callHere("metrics", { includeContext }));
  if (data && state.meta?.id === session) {
    currentData = data;
    draw();
    notifyMetricsListeners();
  }
}
