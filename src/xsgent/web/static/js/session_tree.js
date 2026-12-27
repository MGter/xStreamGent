import { api } from "./api.js";
import { h } from "./util.js";

const views = new WeakMap();
const pitch = 44;
const starts = new Set(["spawn", "decision", "resume"]);
const contexts = { clean: "全新", summary: "交接摘要", fork: "前缀快照" };
const statuses = { idle: "已完成·驻留", closed: "已关闭", starting: "已派发", queued: "排队中", running: "运行中", completed: "已完成", failed: "⚠ 失败",
  cancelled: "× 已取消", canceled: "× 已取消", paused: "Ⅱ 已暂停", blocked: "受阻", timeout: "超时" };

// 先按轮次关联接收记录。结束后仍有回线的轨道要保留到接收行。
export function layoutSessionTree(events) {
  const current = new Map(), batches = new Map(), nodes = [];
  for (const event of events) {
    const { branch, parent, kind, batch } = event;
    const node = { event, sources: [] };
    if (starts.has(kind)) {
      const previous = current.get(branch);
      const info = kind === "resume" ? { ...previous?.info, ...event } : event;
      const key = batch != null && batch !== "" && kind === "spawn"
        ? JSON.stringify([parent, batch]) : event;
      if (!batches.has(key)) batches.set(key, []);
      const group = batches.get(key);
      const type = kind === "decision" ? "decision" : info.worktree || info.worktreeOrigin ? "worktree" : "agent";
      const run = { info, type, group, parent: current.get(parent), index: nodes.length, receivers: new Set() };
      if (previous) {
        previous.next = run;
        run.previous = previous;
      }
      group.push(run);
      current.set(branch, run);
    }
    node.run = current.get(branch);
    if (kind === "end" && node.run) node.run.end = event;
    if (kind === "join") {
      for (const id of event.sources || []) {
        const run = current.get(id);
        if (!run || run.receivers.has(branch) || run === node.run) continue;
        run.receivers.add(branch);
        run.join ??= event;
        run.lastJoin = event;
        node.sources.push(run);
      }
      if (event.sources?.length && !node.sources.length && event.sources.every(id => current.has(id))) continue;
    }
    nodes.push(node);
  }

  const edges = [], occupied = new Set([0]);
  let width = 1;
  const point = (lane, row) => ({ lane, row });
  const edge = (run, from, to, kind) => edges.push({ run, from, to, kind });
  nodes.forEach((node, row) => {
    const { event, run, sources } = node;
    if (starts.has(event.kind)) {
      if (event.kind === "resume") {
        const prior = run.previous;
        if (prior && !prior.end && !prior.join) {
          prior.stop = point(prior.lane, row - 0.43);
          edge(prior, prior.start, prior.stop, "line");
          occupied.delete(prior.lane);
        }
      }
      let lane = (run.parent?.lane ?? 0) + 1;
      while (occupied.has(lane)) lane++;
      occupied.add(lane);
      width = Math.max(width, lane + 1);
      run.lane = lane;
      run.start = point(lane, row);
      if (event.parent === "trunk" || run.parent) {
        edge(run, point(run.parent?.lane ?? 0, run.group[0].index - 0.43), run.start, "fork");
      }
    }
    node.at = point(run?.lane ?? 0, row);
    if (event.kind === "end" && run) {
      run.stop = node.at;
      edge(run, run.start, node.at, "line");
      if (!run.join) occupied.delete(run.lane);
    }
    for (const source of sources) {
      source.receivedAt ??= row;
      const bend = point(source.lane, row - 0.48);
      edge(source, source.bend ?? source.stop ?? source.start, bend, "line");
      source.bend = bend;
      edge(source, bend, node.at, "return");
      if (source.lastJoin === event) occupied.delete(source.lane);
    }
  });
  for (const { run, event } of nodes) {
    if (starts.has(event.kind) && !run.stop && !run.join) {
      edge(run, run.start, point(run.lane, nodes.length - 0.6), "open");
    }
  }
  return { nodes, edges, width };
}

function svg(tag, attrs) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
  return el;
}

function isSelected(run, { selectedId, selectedRun }) {
  return selectedId && run?.info.childId === selectedId &&
    (selectedRun ? run.info.id === selectedRun : !run.next);
}

const failStatuses = new Set(["failed", "cancelled", "canceled", "timeout", "blocked"]);

function arrowPoly(x, y, dir, cls) {
  const pts = dir === "right"
    ? `${x},${y} ${x - 5.5},${y - 3.2} ${x - 5.5},${y + 3.2}`
    : dir === "left"
    ? `${x},${y} ${x + 5.5},${y - 3.2} ${x + 5.5},${y + 3.2}`
    : `${x},${y} ${x - 3.2},${y - 5.5} ${x + 3.2},${y - 5.5}`;
  return svg("polygon", { class: `st-arrow ${cls}`, points: pts });
}

function graph({ nodes, edges, width }, options) {
  const x = p => 16 + p.lane * 22, y = p => (p.row + 0.5) * pitch;
  const root = svg("svg", { width: width * 22 + 12, height: nodes.length * pitch, "aria-hidden": true });
  const active = run => isSelected(run, options) ? " active" : "";
  root.append(svg("path", { d: `M16 3 V${nodes.length * pitch - 6}`, class: "trunk" }));
  const dots = new Set();
  for (const { run, from, to, kind } of edges) {
    const a = x(from), b = y(from), c = x(to), d = y(to);
    const curve = kind === "fork"
      ? `C${(a + c) / 2} ${b} ${c} ${b} ${c} ${d - 5}`
      : kind === "return"
      ? `C${a} ${d} ${(a + c) / 2} ${d} ${c + 7} ${d}`
      : `V${d}`;
    const queued = run.info.status === "queued" && !run.end ? " queued" : "";
    const openCls = kind === "open" ? " open" : "";
    const edgeCls = run.type + active(run) + queued + openCls;
    root.append(svg("path", { class: edgeCls, d: `M${a} ${b} ${curve}` }));
    if (kind === "fork") {
      if (!dots.has(from.row)) {
        dots.add(from.row);
        root.append(svg("circle", { class: run.parent?.type || "trunk", cx: a, cy: b, r: 2.5 }));
      }
      root.append(arrowPoly(c, d - 4, "down", run.type + active(run)));
    } else if (kind === "return") {
      root.append(arrowPoly(c + 5, d, "left", run.type + active(run)));
    }
  }
  for (const { at, event, run } of nodes) {
    const cx = x(at), cy = y(at), type = run?.type || "trunk";
    const cls = type + active(run) + (event.kind === "end" ? " hollow" : "");
    if (event.kind === "join") {
      root.append(svg("circle", { class: type + " hollow", cx, cy, r: 6.5 }),
        svg("circle", { class: type, cx, cy, r: 2.5 }));
    } else if (event.kind === "signal") {
      const srcX = at.lane > 0 ? x({ lane: run?.parent?.lane ?? 0 }) + 3 : 2;
      root.append(
        svg("path", { class: "signal-line", d: `M${srcX} ${cy} H${cx - 7}` }),
        arrowPoly(cx - 5, cy, "right", "signal"),
        svg("circle", { class: "signal hollow", cx, cy, r: 5 }),
        svg("circle", { class: "signal", cx, cy, r: 2 })
      );
    } else if (event.kind === "end") {
      const isFail = failStatuses.has(String(event.status || ""));
      const endCls = isFail ? "end-fail" : (type + active(run));
      root.append(svg("circle", { class: `${endCls} hollow`, cx, cy, r: 6.2 }));
      if (isFail) {
        root.append(svg("path", { class: "end-fail-mark",
          d: `M${cx - 2.6} ${cy - 2.6} L${cx + 2.6} ${cy + 2.6} M${cx + 2.6} ${cy - 2.6} L${cx - 2.6} ${cy + 2.6}` }));
      } else {
        root.append(svg("path", { class: `${endCls} end-ok-mark`,
          d: `M${cx - 3} ${cy + 0.2} L${cx - 0.8} ${cy + 2.5} L${cx + 3.2} ${cy - 2.2}` }));
      }
    } else if (event.kind === "choice") {
      root.append(
        svg("circle", { class: "choice hollow", cx, cy, r: 6.5 }),
        svg("rect", { class: "choice", x: cx-3, y: cy-3, width: 6, height: 6, transform: `rotate(45 ${cx} ${cy})` })
      );
    } else if (event.kind === "apply") {
      root.append(svg("rect", { class: "apply", x: cx-3.5, y: cy-3.5, width: 7, height: 7 }));
    } else if (type === "decision" || type === "worktree") {
      root.append(svg("rect", { class: cls, x: cx-4, y: cy-4, width: 8, height: 8,
        transform: `rotate(${type === "decision" ? 45 : 0} ${cx} ${cy})` }));
    } else root.append(svg("circle", { class: cls, cx, cy, r: 4 }));
  }
  return root;
}

function workspace(info) {
  if (info.worktreeOrigin === "new") return "新建工作树";
  if (info.worktreeOrigin === "reuse") return "复用工作树";
  return info.worktree ? "独立工作树" : "";
}

function caption({ event: e, run }) {
  const parts = [];
  if (e.kind === "resume") parts.push(`第 ${e.run || e.turn} 次执行`);
  if (e.step > 0) parts.push(`第 ${e.step} 步`);
  else if (starts.has(e.kind) && e.kind !== "resume") parts.push("位置未知");
  if (starts.has(e.kind)) parts.push(contexts[e.context], workspace(run.info));
  if (e.kind === "signal" && e.sources?.length) parts.push(`来自 ${e.sources.join("、")}`);
  if (e.kind === "end" && !run?.join) parts.push("回传未记录");
  if (e.kind === "choice") {
    const count = e.options?.length || 0;
    if (e.outcome === "custom") parts.push("自定义输入");
    else if (count) parts.push(`${count} 选 1`);
    if (e.latencyMs > 0) parts.push(`${(e.latencyMs / 1000).toFixed(1)}s`);
    parts.push("点击查看选项");
  }
  if (e.kind === "answer") parts.push(e.summary);
  if (e.kind === "join") parts.push(e.method);
  const status = statuses[e.status] || e.status;
  if (starts.has(e.kind) && !run?.end) {
    parts.push(e.status === "starting" ? "结束未记录" : status);
  } else if (!starts.has(e.kind) || !run?.end) parts.push(status);
  return parts.filter(Boolean).join(" · ");
}

function select(view, childId, origin = null, run = null) {
  view.origin = origin;
  view.open = null;
  const history = run?.next ? {
    ...run.info, receivedStep: run.join?.step, receivedLaterRun: false, runCount: run.info.run,
    status: run.end?.status || "",
    summary: run.join?.summaries?.[run.join.sources.indexOf(run.info.branch)] || run.end?.summary,
    worktreeState: appliedBy(view, run, run.next.index) ? "applied" : "",
  } : null;
  const key = selectionKey(childId, history?.id ?? null);
  view.originKey = origin == null ? null : key;
  view.options.onSelect(childId, history);
  if (view.originKey === key) view.originKey = key;
}

function toggle(view, id) {
  const next = view.open === id ? null : id;
  if (next != null) view.options.onClear(); // 可能同步重入 renderSessionTree
  if (views.get(view.container) !== view) return;
  view.origin = null;
  view.originKey = null;
  view.open = next;
  paint(view);
}

function appliedBy(view, run, row) {
  return run.info.worktree && view.layout.nodes.some(n => n.at.row <= row &&
    n.at.row >= run.index && n.event.kind === "apply" && n.event.worktree === run.info.worktree);
}

function detail(view, node) {
  const { event: e, run, sources } = node;
  const card = h("section.st-detail", {},
    h("button.st-close", { type: "button", "data-key": `close-${e.id}`, "aria-label": "收起详情", onclick: () => toggle(view, e.id) }, "×"),
    h("strong", {}, e.title), h("small", {}, caption(node)));
  if (run?.type === "decision" && e.kind !== "join") {
    const model = run.end?.model || run.info.model;
    card.append(h("div", {}, run.end?.modelLabel || run.info.modelLabel || (model ? `执行模型 · ${model}` : "模型未记录")),
      h("div", {}, `发起者 · ${run.parent?.info.title || run.info.parent || "未知"}`),
      h("div", {}, `接收方 · ${run.join?.branch || "回传未记录"}`),
      h("div", {}, statuses[run.end?.status] || run.end?.status || ""));
    if (run.end?.attempts) card.append(h("small", {}, `${run.end.durationMs ?? 0} ms · 尝试 ${run.end.attempts} 次`));
  }
  if (e.kind === "choice" && Array.isArray(e.options) && e.options.length) {
    const list = h("div.st-choice-list");
    if (e.outcome === "custom" && e.selectedText) {
      list.append(
        h("div.st-choice-opt.picked", {},
          h("span", {}, h("strong", {}, "自定义："), e.selectedText),
          h("span.st-choice-tag", {}, "已选"))
      );
    }
    e.options.forEach((opt, idx) => {
      const picked = idx === e.selectedIndex;
      list.append(
        h("div.st-choice-opt" + (picked ? ".picked" : ""), {},
          h("span", {}, h("strong", {}, `${opt.label || opt.direction || "方向"}：`), opt.text),
          h("span.st-choice-tag", {}, picked ? "已选" : "未选"))
      );
    });
    card.append(list);
  } else {
    const summary = e.summary || (e.kind === "decision" && run.end?.summary);
    if (summary) card.append(h("div", {}, summary));
  }
  if (e.kind === "decision" && e.sources?.length) card.append(h("div", {}, `来源 · ${e.sources.join("、")}`));
  const groups = new Set();
  for (const source of sources) {
    groups.add(source.group);
    const { childId, title } = source.info;
    const applied = appliedBy(view, source, node.at.row);
    const wt = workspace(source.info);
    const summary = e.summaries?.[e.sources.indexOf(source.info.branch)] ?? source.end?.summary ?? "";
    card.append(h("button.st-source", { type: "button", "data-key": `source-${source.info.id}`, onclick: () => childId
      ? select(view, childId, e.id, source) : toggle(view, source.info.id) },
      h("strong", {}, title, " ›"), h("small", {}, wt && `${wt} · ${applied ? "已应用" : "改动尚未应用"}`), summary));
  }
  for (const group of groups) {
    if (group.length < 2) continue;
    const pending = group.filter(item => item.receivedAt == null || item.receivedAt > node.at.row);
    card.append(h("small", {}, `本批已回传 ${group.length-pending.length}/${group.length}`,
      pending.length ? ` · 待回传 ${pending.map(item => item.info.title).join("、")}` : ""));
  }
  return card;
}

function legendEl(view, layout) {
  const key = (glyph, cls, text, title) =>
    h("span.st-key", { title }, h(`i.st-glyph.${cls}`, {}, glyph), text);
  const missing = layout.nodes.filter(n => n.event.kind === "end" && n.run && !n.run.join).length;
  const legend = h("details.st-legend", {
    ontoggle: event => { view.legendOpen = Boolean((event.currentTarget || event.target)?.open); },
  },
  h("summary", {}, "图例 · 节点与连线"),
  h("div.st-keys", {},
    key("●", "trunk", "主线", "当前主代理所在主线，跨轮延续"),
    key("↘", "agent", "派发子代理", "带向下箭头：从主干/父轨道派发出的共享工作区子代理"),
    key("■", "worktree", "独立工作树", "使用独立工作树的子代理"),
    key("◆", "decision", "独立判断", "微路由/快照路由、自动审批评审、目标验收"),
    key("╌▸", "signal", "信号/指令注入", "横向虚线箭头：其他分支或主代理注入的控制消息"),
    key("↙", "join", "回传汇流", "向左箭头 + 汇合点：有明确接收证据时回传并入主线"),
    key("✓", "end", "正常结束封口", "本轮已完成或驻留封口（无显式回传时不误画回线）"),
    key("×", "fail", "失败/取消终止", "异常终止封口，结果未合入主线"),
    key("◈", "choice", "决策记录", "记录你在选项分岔处的最终选择与未选方向")),
  h("small.st-legend-note", {},
    "「已完成·驻留」= 本轮已完成，保留上下文待复用，当前不在运行；"
    + "「结束未记录」= 日志缺少结束事件，不代表仍在运行。"
    + (missing ? ` 当前视图有 ${missing} 个结束节点缺少回传证据，因此未画回主线。` : "")));
  legend.open = view.legendOpen !== false;
  return legend;
}

function paint(view) {
  const { layout, options, root } = view;
  const { selectedId, rows } = options;
  const old = view.scrollEl;
  const card = root.querySelector(".st-detail");
  const top = old?.scrollTop || 0, left = old?.scrollLeft || 0, detailTop = card?.scrollTop || 0;
  const focus = root.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  const legend = legendEl(view, layout);
  const scroll = h("div.st-scroll");
  view.scrollEl = scroll;
  const labels = h("div.st-labels");
  let opened;
  if (!layout.nodes.length) {
    labels.append(h("div.st-empty", {}, view.error || (!view.loaded ? "正在加载会话树…" : rows?.length
      ? "历史会话未记录分叉和回传位置" : "当前会话暂无分支事件")));
    for (const row of rows || []) labels.append(h("button.st-row", { type: "button", "data-key": row.id,
      "aria-pressed": String(selectedId === row.id), onclick: () => select(view, row.id) },
      row.title || row.description || row.label || "子任务"));
  } else {
    const drawing = graph(layout, options);
    drawing.onclick = event => {
      const row = Math.floor((event.clientY - drawing.getBoundingClientRect().top) / pitch);
      labels.children[row]?.click();
    };
    scroll.append(drawing);
    for (const node of layout.nodes) {
      const { event, run } = node;
      const child = !["join", "signal"].includes(event.kind) && run?.type !== "decision" && run?.info.childId;
      if (event.id === view.open) opened = node;
      const title = event.title || run?.info.title;
      labels.append(h(`button.st-row.${event.kind}`, { type: "button", "data-key": event.id,
        title: [title, caption(node)].filter(Boolean).join(" · "),
        "aria-pressed": String(child ? starts.has(event.kind) && !!isSelected(run, options) : view.open === event.id),
        onclick: () => child ? select(view, child, null, run) : toggle(view, event.id) },
        h("span", {}, title), h("small", {}, caption(node))));
    }
  }
  scroll.append(labels);
  root.replaceChildren(legend, scroll);
  if (opened) {
    const next = detail(view, opened);
    root.append(next);
    next.scrollTop = detailTop;
  }
  scroll.scrollTop = top;
  scroll.scrollLeft = left;
  if (selectedId && view.origin != null) {
    root.append(h("button.st-back", { type: "button", "data-key": "back",
      onclick: () => toggle(view, view.origin) }, "‹ 返回汇总"));
  }
  if (focus != null) {
    const buttons = Array.from(root.querySelectorAll("button"));
    const target = buttons.find(el => el.dataset.key === focus)
      || buttons.find(el => el.getAttribute("aria-pressed") === "true" || `close-${el.dataset.key}` === focus);
    target?.focus({ preventScroll: true });
  }
}

function selectionKey(id, run) {
  return [id || null, run ?? null];
}

function schedule(view, delay) {
  clearTimeout(view.timer);
  view.timer = setTimeout(async () => {
    view.pending = false;
    if (view.container.isConnected === false) return;
    if (document.hidden || view.container.offsetParent === null) {
      schedule(view, 2000);
      return;
    }
    view.busy = true;
    try {
      const { events } = await api.call("session.tree", { session: view.options.session });
      if (views.get(view.container) !== view) return;
      const signature = JSON.stringify(events);
      if (signature !== view.signature || view.error) {
        view.layout = layoutSessionTree(events);
        view.loaded = true;
        view.error = null;
        view.signature = signature;
        paint(view);
      }
    } catch {
      if (views.get(view.container) === view && !view.loaded) {
        view.error = "会话树加载失败，正在重试…";
        paint(view);
      }
    } finally {
      view.busy = false;
      if (views.get(view.container) === view) schedule(view, 2000);
    }
  }, delay);
}

export function renderSessionTree(container, options) {
  let view = views.get(container);
  if (view && (!options || view.options.session !== options.session)) {
    clearTimeout(view.timer);
    views.delete(container);
    view.root.remove();
    view = null;
  }
  if (!options) return;
  if (!view) {
    const root = h("div.st-tree");
    view = { container, root, layout: layoutSessionTree([]), open: null };
    views.set(container, view);
    container.replaceChildren(root);
    root.onkeydown = event => {
      if (event.key === "Escape" && view.open != null) {
        event.stopPropagation();
        toggle(view, view.open);
      }
    };
  }
  const changed = !view.options || view.options.selectedId !== options.selectedId ||
    view.options.selectedRun !== options.selectedRun || !view.layout.nodes.length;
  const key = selectionKey(options.selectedId, options.selectedRun);
  if (view.originKey && (view.originKey[0] !== key[0] || view.originKey[1] !== key[1])) {
    view.origin = null;
    view.originKey = null;
  }
  if (!options.selectedId) {
    view.origin = null;
    view.originKey = null;
  }
  view.options = options;
  if (options.selectedId) view.open = null;
  if (changed) paint(view);
  if (!view.busy && !view.pending) {
    view.pending = true;
    schedule(view, 180);
  }
}
