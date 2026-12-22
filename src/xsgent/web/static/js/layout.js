// 面板布局：一棵分割树。叶子是面板实例，分割节点把子节点横排（row）或竖排（column）并记住各自比例。
// 面板可以随意增删；拖标题栏把它停靠到另一个面板的上下左右，拖到正中间则互换位置；拖分隔条改大小。
// 同一种面板可以开多个（对话、终端），几个对话面板也可以看同一个会话。整棵树存在 localStorage。
import { h, iconButton, store } from "./util.js";

const MIN_FRACTION = 0.06;
const MIN_PIXELS = 90;

/**
 * 面板类型：{label, single, create(pane) → instance}。
 * instance：{el, focus(), destroy(), serialize() → opts, title() → 文本, tools() → 标题栏里的额外按钮}，
 * 除 el 外都可省略。single 的类型最多一个实例（会话列表、目录、Git、子代理）。
 */
export class Layout {
  #host;
  #types;
  #onActivate;
  #onChange;
  #onEmpty;
  #frames = new Map(); // 面板 id → 外框元素（换布局时复用，面板里的状态不丢）
  #dragging = null;
  #next = 1;

  constructor(host, { types, onActivate = () => {}, onChange = () => {}, onEmpty = () => {}, key = "layout2" }) {
    this.#host = host;
    this.#types = types;
    this.#onActivate = onActivate;
    this.#onChange = onChange;
    this.#onEmpty = onEmpty;
    this.key = key;
    this.panes = new Map(); // id → {id, type, opts, instance}
    this.root = null;
    this.active = null;
    this.maximized = null;
    this.solo = false; // 窄屏：一次只显示一个面板
  }

  // ---- 读写 ----------------------------------------------------------------------

  /** 从保存的布局恢复；没有或损坏时用 fallback（同样格式）。 */
  restore(fallback) {
    const saved = store(this.key);
    try {
      if (saved?.root && Array.isArray(saved.panes)) return this.#load(saved);
    } catch (error) {
      console.warn("布局损坏，已重置", error);
    }
    this.#load(fallback);
  }

  #load({ root, panes, active }) {
    for (const id of [...this.panes.keys()]) this.#destroy(id);
    this.root = null;
    const known = new Set();
    for (const { id, type, opts } of panes) {
      if (!this.#types[type] || known.has(id)) continue;
      known.add(id);
      this.#make(type, opts ?? {}, id);
    }
    const prune = (node) => {
      if (!node) return null;
      if (node.pane !== undefined) return known.has(node.pane) ? { pane: node.pane } : null;
      const pairs = (node.children ?? []).map((child, index) => [prune(child), node.sizes?.[index] ?? 1]).filter(([child]) => child);
      if (!pairs.length) return null;
      if (pairs.length === 1) return pairs[0][0];
      return { dir: node.dir === "column" ? "column" : "row", children: pairs.map(([child]) => child), sizes: normalize(pairs.map(([, size]) => size)) };
    };
    this.root = prune(root);
    // 树里丢了的面板（旧数据）补到右边
    for (const id of this.panes.keys()) if (!this.#find(id)) this.#insert({ pane: id }, null, "right");
    this.active = this.panes.has(active) ? active : this.panes.keys().next().value ?? null;
    this.render();
  }

  save() {
    const panes = [...this.panes.values()].map(({ id, type, opts, instance }) => ({ id, type, opts: instance.serialize?.() ?? opts }));
    store(this.key, { root: this.root, panes, active: this.active });
  }

  // ---- 增删与移动 ------------------------------------------------------------------

  #make(type, opts, id = null) {
    id ??= `p${Date.now().toString(36)}${this.#next++}`;
    const pane = { id, type, opts, instance: null };
    this.panes.set(id, pane);
    pane.instance = this.#types[type].create(pane);
    return pane;
  }

  /** 加一个面板，放在 near（默认当前面板）的 side 一侧；single 类型已存在时只是定位过去。 */
  add(type, opts = {}, { near = this.active, side = null } = {}) {
    if (this.#types[type].single) {
      const existing = this.ofType(type)[0];
      if (existing) return this.focus(existing.id), existing;
    }
    const pane = this.#make(type, opts);
    this.#insert({ pane: pane.id }, near, side ?? this.#roomySide(near));
    this.maximized = null;
    this.render();
    this.focus(pane.id);
    return pane;
  }

  remove(id) {
    if (!this.panes.has(id)) return;
    this.#detach(id);
    this.#destroy(id);
    if (this.maximized === id) this.maximized = null;
    if (this.active === id) this.active = this.ofType("chat")[0]?.id ?? this.panes.keys().next().value ?? null;
    this.render();
    if (this.active) this.focus(this.active);
  }

  /** 把 id 停靠到 target 的 side（left/right/top/bottom）；center 表示两者互换位置。 */
  move(id, target, side) {
    if (id === target || !this.panes.has(id) || !this.panes.has(target)) return;
    if (side === "center") {
      const a = this.#find(id), b = this.#find(target);
      a.node.pane = target;
      b.node.pane = id;
    } else {
      this.#detach(id);
      this.#insert({ pane: id }, target, side);
    }
    this.render();
    this.focus(id);
  }

  ofType(type) {
    return [...this.panes.values()].filter((pane) => pane.type === type);
  }

  focus(id) {
    const pane = this.panes.get(id);
    if (!pane) return;
    this.setActive(id);
    if (this.maximized && this.maximized !== id) {
      this.maximized = null;
      this.render();
    } else if (this.solo) this.render();
    pane.instance.focus?.();
  }

  setActive(id) {
    if (this.active === id || !this.panes.has(id)) return;
    this.active = id;
    for (const [paneId, frame] of this.#frames) frame.classList.toggle("active", paneId === id);
    this.save();
    this.#onActivate(this.panes.get(id));
  }

  toggleMaximize(id = this.active) {
    this.maximized = this.maximized ? null : id;
    this.render();
  }

  #destroy(id) {
    const pane = this.panes.get(id);
    this.panes.delete(id);
    this.#frames.get(id)?.remove();
    this.#frames.delete(id);
    pane?.instance.destroy?.();
  }

  /** 找到叶子：{node, parent, index}。 */
  #find(id, node = this.root, parent = null, index = 0) {
    if (!node) return null;
    if (node.pane === id) return { node, parent, index };
    for (const [i, child] of (node.children ?? []).entries()) {
      const found = this.#find(id, child, node, i);
      if (found) return found;
    }
    return null;
  }

  #parentOf(target, node = this.root) {
    for (const child of node?.children ?? []) {
      if (child === target) return node;
      const found = this.#parentOf(target, child);
      if (found) return found;
    }
    return null;
  }

  /** 从树里摘下叶子；只剩一个孩子的分割节点并入上一层。 */
  #detach(id) {
    const found = this.#find(id);
    if (!found) return;
    const { parent, index } = found;
    if (!parent) { this.root = null; return; }
    parent.children.splice(index, 1);
    parent.sizes.splice(index, 1);
    parent.sizes = normalize(parent.sizes);
    if (parent.children.length === 1) {
      const only = parent.children[0];
      const grand = this.#parentOf(parent);
      if (!grand) this.root = only;
      else grand.children[grand.children.indexOf(parent)] = only;
      // 同方向的嵌套展平：row 里套 row 没有意义
      if (grand && only.dir === grand.dir) this.#flatten(grand);
    }
  }

  #flatten(node) {
    const children = [], sizes = [];
    node.children.forEach((child, i) => {
      if (child.dir === node.dir) {
        child.children.forEach((inner, j) => { children.push(inner); sizes.push(node.sizes[i] * child.sizes[j]); });
      } else { children.push(child); sizes.push(node.sizes[i]); }
    });
    node.children = children;
    node.sizes = normalize(sizes);
  }

  #insert(leaf, target, side) {
    const found = target ? this.#find(target) : null;
    if (!this.root) { this.root = leaf; return; }
    const dir = side === "left" || side === "right" ? "row" : "column";
    const after = side === "right" || side === "bottom";
    if (!found) { // 没有目标：贴着整棵树的一边
      const node = this.root.dir === dir ? this.root : { dir, children: [this.root], sizes: [1] };
      const share = 1 / (node.children.length + 1);
      node.sizes = normalize([...node.sizes.map((size) => size * (1 - share))]);
      node.sizes.splice(after ? node.sizes.length : 0, 0, share);
      node.sizes = normalize(node.sizes);
      node.children.splice(after ? node.children.length : 0, 0, leaf);
      this.root = node;
      return;
    }
    const { node, parent, index } = found;
    if (parent && parent.dir === dir) {
      const half = parent.sizes[index] / 2;
      parent.sizes[index] = half;
      parent.children.splice(index + (after ? 1 : 0), 0, leaf);
      parent.sizes.splice(index + (after ? 1 : 0), 0, half);
      return;
    }
    const split = { dir, children: after ? [{ pane: node.pane }, leaf] : [leaf, { pane: node.pane }], sizes: [0.5, 0.5] };
    if (!parent) this.root = split;
    else parent.children[index] = split;
  }

  /** 新面板放在哪边：当前面板宽就往右分，高就往下分。 */
  #roomySide(near) {
    const frame = this.#frames.get(near);
    if (!frame?.isConnected) return "right";
    const { width, height } = frame.getBoundingClientRect();
    return width >= height * 1.3 ? "right" : "bottom";
  }

  // ---- 绘制 ----------------------------------------------------------------------

  render() {
    const solo = this.maximized ?? (this.solo ? this.active : null);
    const tree = solo && this.panes.has(solo) ? { pane: solo } : this.root;
    // 先把面板从旧位置摘下来，避免重新挂载时被浏览器多次重排
    this.#host.replaceChildren(tree ? this.#build(tree) : this.#empty());
    for (const [id, frame] of this.#frames) frame.classList.toggle("active", id === this.active);
    this.save();
    this.#onChange();
  }

  #empty() {
    return h("div.empty-layout", {}, h("p.dim", {}, "没有打开的面板"),
      h("button.primary", { type: "button", onclick: () => this.#onEmpty() }, "打开对话"));
  }

  /** 面板标题或按钮变了：只重画它的标题栏。 */
  refreshHead(id) {
    const pane = this.panes.get(id);
    const frame = this.#frames.get(id);
    if (pane && frame) frame.firstChild.replaceWith(this.#head(pane));
  }

  #build(node) {
    if (node.pane !== undefined) return this.#frame(this.panes.get(node.pane));
    const box = h("div.split.dir-" + node.dir);
    node.children.forEach((child, index) => {
      if (index) box.append(this.#gutter(node, index - 1, box));
      const part = this.#build(child);
      part.style.flex = `${node.sizes[index]} 1 0`;
      box.append(part);
    });
    return box;
  }

  #frame(pane) {
    let frame = this.#frames.get(pane.id);
    if (!frame) {
      frame = h("div.pane");
      frame.dataset.pane = pane.id;
      frame.dataset.type = pane.type;
      frame.append(this.#head(pane), pane.instance.el);
      frame.addEventListener("focusin", () => this.setActive(pane.id));
      frame.addEventListener("pointerdown", () => this.setActive(pane.id));
      this.#dropTarget(frame, pane.id);
      this.#frames.set(pane.id, frame);
    } else {
      frame.firstChild.replaceWith(this.#head(pane));
    }
    frame.style.flex = "";
    return frame;
  }

  #head(pane) {
    const type = this.#types[pane.type];
    const button = (name, label, onclick) => iconButton(name, label, (event) => { event.stopPropagation(); onclick(); });
    const many = this.panes.size > 1;
    const head = h("div.pane-head", { draggable: many && !this.solo, title: many ? "拖动标题栏移动面板" : "" },
      h("span.pane-title", {}, pane.instance.title?.() || type.label),
      ...(pane.instance.tools?.() ?? []),
      h("span.spacer"),
      this.solo && many ? button("swap", "切换到下一个面板", () => this.#cycle()) : null,
      type.single ? null : button("copy", type.duplicateHint ?? "复制此面板", () => this.add(pane.type, pane.instance.serialize?.() ?? pane.opts, { near: pane.id })),
      many && !this.solo ? button(this.maximized === pane.id ? "restore" : "maximize", this.maximized === pane.id ? "还原" : "最大化", () => this.toggleMaximize(pane.id)) : null,
      button("close", "关闭此面板", () => this.remove(pane.id)));
    head.addEventListener("dragstart", (event) => {
      this.#dragging = pane.id;
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/x-xsgent-pane", pane.id);
      document.body.classList.add("dragging-pane");
    });
    head.addEventListener("dragend", () => {
      this.#dragging = null;
      document.body.classList.remove("dragging-pane");
      for (const zone of document.querySelectorAll(".drop-zone")) zone.remove();
    });
    return head;
  }

  #cycle() {
    const ids = this.#order();
    const next = ids[(ids.indexOf(this.active) + 1) % ids.length];
    this.focus(next);
  }

  /** 面板在树里从左上到右下的顺序。 */
  #order(node = this.root, out = []) {
    if (!node) return out;
    if (node.pane !== undefined) out.push(node.pane);
    for (const child of node.children ?? []) this.#order(child, out);
    return out;
  }

  #dropTarget(frame, id) {
    let zone = null;
    const sideAt = (event) => {
      const box = frame.getBoundingClientRect();
      const x = (event.clientX - box.left) / box.width, y = (event.clientY - box.top) / box.height;
      const edge = Math.min(x, 1 - x, y, 1 - y);
      if (edge > 0.25) return "center";
      return edge === x ? "left" : edge === 1 - x ? "right" : edge === y ? "top" : "bottom";
    };
    frame.addEventListener("dragover", (event) => {
      if (!this.#dragging || this.#dragging === id) return;
      event.preventDefault();
      event.stopPropagation();
      const side = sideAt(event);
      zone ??= h("div.drop-zone");
      zone.dataset.side = side;
      zone.textContent = side === "center" ? "互换位置" : "";
      if (!zone.isConnected) frame.append(zone);
    });
    frame.addEventListener("dragleave", (event) => {
      if (!frame.contains(event.relatedTarget)) zone?.remove();
    });
    frame.addEventListener("drop", (event) => {
      if (!this.#dragging) return;
      event.preventDefault();
      event.stopPropagation();
      zone?.remove();
      this.move(this.#dragging, id, sideAt(event));
    });
  }

  #gutter(node, index, box) {
    const gutter = h("div.splitter.dir-" + node.dir);
    gutter.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      gutter.setPointerCapture(event.pointerId);
      const horizontal = node.dir === "row";
      const rect = box.getBoundingClientRect();
      const total = horizontal ? rect.width : rect.height;
      const pair = node.sizes[index] + node.sizes[index + 1];
      const before = node.sizes.slice(0, index).reduce((sum, size) => sum + size, 0);
      const minimum = Math.max(MIN_FRACTION, MIN_PIXELS / total);
      const parts = [...box.children].filter((child) => !child.classList.contains("splitter"));
      gutter.onpointermove = (move) => {
        const at = ((horizontal ? move.clientX - rect.left : move.clientY - rect.top) / total) - before;
        const first = Math.min(Math.max(at, minimum), pair - minimum);
        node.sizes[index] = first;
        node.sizes[index + 1] = pair - first;
        parts[index].style.flex = `${first} 1 0`;
        parts[index + 1].style.flex = `${pair - first} 1 0`;
      };
      gutter.onpointerup = () => { gutter.onpointermove = gutter.onpointerup = null; this.save(); };
    });
    gutter.addEventListener("dblclick", () => { // 双击分隔条：两边等分
      const pair = node.sizes[index] + node.sizes[index + 1];
      node.sizes[index] = node.sizes[index + 1] = pair / 2;
      this.render();
    });
    return gutter;
  }
}

function normalize(sizes) {
  const total = sizes.reduce((sum, size) => sum + (size > 0 ? size : 0), 0);
  return total > 0 ? sizes.map((size) => (size > 0 ? size : 0) / total) : sizes.map(() => 1 / sizes.length);
}
