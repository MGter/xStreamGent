// 面板布局：一棵分割树。叶子可以是单个面板（{pane}），也可以是合并后的标签组（{tabs, active}）。
// 面板可以随意增删；拖标题栏或标签页到另一个面板的上下左右可拆分停靠，
// 拖到正中间可合并为标签页（mergeOnCenter=true）或互换位置；拖分隔条改大小。
// 同一种面板可以开多个（对话、终端、新建面板），整棵树存在 localStorage。
import { h, iconButton, store } from "./util.js";

const MIN_FRACTION = 0.06;
const MIN_PIXELS = 90;
const SVG_NS = "http://www.w3.org/2000/svg";

function createTabFillet(side) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", `tab-fillet ${side === "left" ? "fillet-l" : "fillet-r"}`);
  svg.setAttribute("viewBox", "0 0 10 10");
  svg.setAttribute("width", "10");
  svg.setAttribute("height", "10");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute(
    "d",
    side === "left"
      ? "M0 10H10V0C10 5.523 5.523 10 0 10Z"
      : "M10 10H0V0C0 5.523 4.477 10 10 10Z"
  );
  path.setAttribute("fill", "var(--surface)");
  svg.append(path);
  return svg;
}

/**
 * 面板类型：{label, single, create(pane) → instance}。
 * instance：{el, focus(), destroy(), serialize() → opts, title() → 文本, tools() → 标题栏里的额外按钮}，
 * 除 el 外都可省略。single 的类型最多一个实例（会话列表、目录、Git、子代理、统计、审计）。
 */
export class Layout {
  #host;
  #types;
  #onActivate;
  #onChange;
  #onEmpty;
  #defaultSide;
  #emptyView;
  #mergeOnCenter;
  #defaultAsTab;
  #folderTabs;
  #onAddTab;
  #renderCornerActions;
  #persist;
  #onSave;
  #suppressSave = false;
  #animatingPane = null;
  #frames = new Map(); // 面板 id → 外框元素（单面板）
  #tabFrames = new Map(); // 标签组 key → 外框元素
  #dragging = null;
  #next = 1;

  constructor(host, {
    types,
    onActivate = () => {},
    onChange = () => {},
    onEmpty = () => {},
    defaultSide = null,
    emptyView = null,
    mergeOnCenter = false,
    defaultAsTab = false,
    folderTabs = false,
    onAddTab = null,
    renderCornerActions = null,
    persist = true,
    onSave = null,
    key = "layout2",
  }) {
    this.#host = host;
    this.#types = types;
    this.#onActivate = onActivate;
    this.#onChange = onChange;
    this.#onEmpty = onEmpty;
    this.#defaultSide = defaultSide;
    this.#emptyView = emptyView;
    this.#mergeOnCenter = mergeOnCenter;
    this.#defaultAsTab = defaultAsTab;
    this.#folderTabs = folderTabs;
    this.#onAddTab = onAddTab;
    this.#renderCornerActions = renderCornerActions;
    this.#persist = persist;
    this.#onSave = onSave;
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
    if (!this.#persist) {
      this.loadState(null, fallback);
      return;
    }
    const saved = store(this.key);
    this.loadState(saved, fallback);
  }

  /** 导出当前布局快照（深拷贝树结构，便于按会话独立持久化）。 */
  exportState() {
    const panes = [...this.panes.values()].map(({ id, type, opts, instance }) => ({
      id,
      type,
      opts: instance.serialize?.() ?? opts,
    }));
    return {
      root: this.root ? structuredClone(this.root) : null,
      panes,
      active: this.active,
    };
  }

  /** 恢复指定布局对象；恢复过程中抑制 onSave / 写盘，避免切换会话时产生多余保存。 */
  loadState(state, fallback = null) {
    this.#suppressSave = true;
    try {
      if (state?.root && Array.isArray(state.panes)) {
        this.#load(state);
        return;
      }
      if (fallback) {
        this.#load(fallback);
        return;
      }
      this.#load({ root: null, panes: [], active: null });
    } catch (error) {
      console.warn("布局损坏，已重置", error);
      if (fallback) this.#load(fallback);
    } finally {
      this.#suppressSave = false;
    }
  }

  #load({ root, panes, active }) {
    for (const id of [...this.panes.keys()]) this.#destroy(id);
    this.#tabFrames.clear();
    this.root = null;
    this.maximized = null;
    this.#animatingPane = null;
    const known = new Set();
    for (const { id, type, opts } of panes) {
      if (!this.#types[type] || known.has(id)) continue;
      known.add(id);
      this.#make(type, opts ?? {}, id);
    }
    const prune = (node) => {
      if (!node) return null;
      if (node.pane !== undefined) return known.has(node.pane) ? { pane: node.pane } : null;
      if (Array.isArray(node.tabs)) {
        const tabs = node.tabs.filter((id) => known.has(id));
        if (!tabs.length) return null;
        if (tabs.length === 1) return { pane: tabs[0] };
        const act = tabs.includes(node.active) ? node.active : tabs[0];
        return { tabs, active: act };
      }
      const pairs = (node.children ?? []).map((child, index) => [prune(child), node.sizes?.[index] ?? 1]).filter(([child]) => child);
      if (!pairs.length) return null;
      if (pairs.length === 1) return pairs[0][0];
      return { dir: node.dir === "column" ? "column" : "row", children: pairs.map(([child]) => child), sizes: normalize(pairs.map(([, size]) => size)) };
    };
    this.root = prune(root);
    // 树里丢了的面板（旧数据）补进来
    for (const id of this.panes.keys()) if (!this.#find(id)) this.#insert({ pane: id }, null, this.#defaultSide ?? "right");
    this.active = this.panes.has(active) ? active : this.panes.keys().next().value ?? null;
    this.render();
  }

  save() {
    if (this.#suppressSave) return;
    const snapshot = this.exportState();
    if (this.#persist) store(this.key, snapshot);
    this.#onSave?.(snapshot);
  }

  // ---- 增删与移动 ------------------------------------------------------------------

  #make(type, opts, id = null) {
    id ??= `p${Date.now().toString(36)}${this.#next++}`;
    const pane = { id, type, opts, instance: null };
    this.panes.set(id, pane);
    pane.instance = this.#types[type].create(pane);
    return pane;
  }

  /** 加一个面板；asTab=true 且未指定 side 时合并进当前标签组，否则按 side 分屏插入。 */
  add(type, opts = {}, { near = this.active, side = null, asTab = this.#defaultAsTab, focus = true } = {}) {
    if (this.#types[type].single) {
      const existing = this.ofType(type)[0];
      if (existing) {
        if (focus) this.focus(existing.id);
        else this.setActive(existing.id);
        return existing;
      }
    }
    const pane = this.#make(type, opts);
    let merged = false;
    if (asTab && this.root && side == null) {
      const targetId = (near && this.#find(near)) ? near
        : (this.active && this.#find(this.active)) ? this.active
          : this.#order()[0];
      const found = targetId ? this.#find(targetId) : null;
      if (found) {
        if (Array.isArray(found.node.tabs)) {
          found.node.tabs.push(pane.id);
          found.node.active = pane.id;
        } else {
          found.node.tabs = [found.node.pane, pane.id];
          found.node.active = pane.id;
          delete found.node.pane;
        }
        merged = true;
      }
    }
    if (!merged) {
      this.#insert({ pane: pane.id }, near, side ?? this.#roomySide(near));
    }
    const prevActive = this.active;
    this.active = pane.id;
    this.maximized = null;
    if (merged && this.#folderTabs) this.#animatingPane = pane.id;
    this.render();
    if (prevActive !== pane.id) this.#onActivate(pane);
    if (focus) pane.instance.focus?.();
    return pane;
  }

  /** 把 id 所在面板原地替换成 newType（保留它在分割树或标签组里的位置）。 */
  replace(id, newType, opts = {}, { focus = true } = {}) {
    const pane = this.panes.get(id);
    if (!pane || !this.#types[newType]) return null;
    if (this.#types[newType].single) {
      const existing = this.ofType(newType).find((p) => p.id !== id);
      if (existing) {
        this.remove(id, { focusContent: false });
        if (focus) this.focus(existing.id);
        else this.setActive(existing.id);
        return existing;
      }
    }
    pane.instance.destroy?.();
    this.#frames.get(id)?.remove();
    this.#frames.delete(id);
    pane.type = newType;
    pane.opts = opts;
    pane.instance = this.#types[newType].create(pane);
    if (this.#folderTabs) this.#animatingPane = id;
    this.render();
    if (focus) this.focus(id);
    return pane;
  }

  remove(id, { focusContent = true } = {}) {
    if (!this.panes.has(id)) return;
    const prevFound = this.#find(id);
    const sameGroupAfter = prevFound?.node.tabs?.filter((tid) => tid !== id) ?? [];
    this.#detach(id);
    this.#destroy(id);
    if (this.maximized === id) this.maximized = null;
    if (this.active === id) {
      const preferredTab = prevFound?.node.active && this.panes.has(prevFound.node.active)
        ? prevFound.node.active
        : sameGroupAfter.find((tid) => this.panes.has(tid));
      this.active = preferredTab ?? this.ofType("chat")[0]?.id ?? this.panes.keys().next().value ?? null;
    }
    this.render();
    if (this.active && focusContent) this.focus(this.active);
  }

  /** 把 id 停靠到 target 的 side（left/right/top/bottom）；center 在 mergeOnCenter 时合并为标签页，否则互换位置。 */
  move(id, target, side) {
    if (id === target || !this.panes.has(id) || !this.panes.has(target)) return;
    if (side === "center") {
      if (this.#mergeOnCenter) {
        const dest = this.#find(target);
        if (!dest) return;
        const src = this.#find(id);
        // 已经在同一个标签组里：直接切到它
        if (dest.node.tabs && src?.node === dest.node) {
          dest.node.active = id;
          this.render();
          this.focus(id);
          return;
        }
        this.#detach(id);
        const destAfter = this.#find(target);
        if (!destAfter) return;
        if (destAfter.node.tabs) {
          destAfter.node.tabs.push(id);
          destAfter.node.active = id;
        } else {
          destAfter.node.tabs = [destAfter.node.pane, id];
          destAfter.node.active = id;
          delete destAfter.node.pane;
        }
      } else {
        const a = this.#find(id), b = this.#find(target);
        if (!a || !b) return;
        if (a.node.pane !== undefined && b.node.pane !== undefined) {
          a.node.pane = target;
          b.node.pane = id;
        }
      }
    } else {
      // 允许从标签组里拖出一个标签，拆到本组或别的面板的上下左右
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
    const found = this.#find(id);
    let needRender = false;
    if (found?.node.tabs && found.node.active !== id) {
      found.node.active = id;
      needRender = true;
    }
    this.setActive(id);
    if (this.maximized && this.maximized !== id) {
      this.maximized = null;
      needRender = true;
    } else if (this.solo) {
      needRender = true;
    }
    if (needRender) this.render();
    pane.instance.focus?.();
  }

  setActive(id) {
    if (this.active === id || !this.panes.has(id)) return;
    this.active = id;
    for (const [paneId, frame] of this.#frames) frame.classList.toggle("active", paneId === id);
    for (const frame of this.#tabFrames.values()) {
      const ids = (frame.dataset.tabs ?? "").split(",");
      frame.classList.toggle("active", ids.includes(id));
    }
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

  /** 找到叶子：{node, parent, index, tabIndex}。 */
  #find(id, node = this.root, parent = null, index = 0) {
    if (!node) return null;
    if (node.pane === id) return { node, parent, index, tabIndex: -1 };
    if (Array.isArray(node.tabs)) {
      const tabIndex = node.tabs.indexOf(id);
      if (tabIndex >= 0) return { node, parent, index, tabIndex };
      return null;
    }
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

  /** 从树里摘下叶子；标签组剩 1 个时退回单面板；分割节点剩 1 个孩子时并入上一层。 */
  #detach(id) {
    const found = this.#find(id);
    if (!found) return;
    const { node, parent, index, tabIndex } = found;
    if (tabIndex >= 0) {
      node.tabs.splice(tabIndex, 1);
      if (node.tabs.length === 1) {
        node.pane = node.tabs[0];
        delete node.tabs;
        delete node.active;
      } else if (node.active === id) {
        node.active = node.tabs[Math.max(0, tabIndex - 1)];
      }
      return;
    }
    if (!parent) { this.root = null; return; }
    parent.children.splice(index, 1);
    parent.sizes.splice(index, 1);
    parent.sizes = normalize(parent.sizes);
    if (parent.children.length === 1) {
      const only = parent.children[0];
      const grand = this.#parentOf(parent);
      if (!grand) this.root = only;
      else grand.children[grand.children.indexOf(parent)] = only;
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
    if (!found) {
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
    const split = { dir, children: after ? [node, leaf] : [leaf, node], sizes: [0.5, 0.5] };
    if (!parent) this.root = split;
    else parent.children[index] = split;
  }

  /** 新面板放在哪边：指定了 defaultSide 就用它，否则当前面板宽往右分、高往下分。 */
  #roomySide(near) {
    if (this.#defaultSide) return this.#defaultSide;
    const frame = this.#frames.get(near);
    if (!frame?.isConnected) return "right";
    const { width, height } = frame.getBoundingClientRect();
    return width >= height * 1.3 ? "right" : "bottom";
  }

  // ---- 绘制 ----------------------------------------------------------------------

  #renderedTree() {
    const solo = this.maximized ?? (this.solo ? this.active : null);
    return solo && this.panes.has(solo) ? { pane: solo } : this.root;
  }

  /** 找到当前渲染树中位于最右上角的窗格（或标签组激活窗格），供整栏级角标动作使用。 */
  #topRightActiveId(node) {
    if (!node) return null;
    if (node.pane !== undefined) return node.pane;
    if (Array.isArray(node.tabs)) {
      return node.tabs.includes(node.active) ? node.active : node.tabs[0];
    }
    if (!node.children?.length) return null;
    const next = node.dir === "row" ? node.children[node.children.length - 1] : node.children[0];
    return this.#topRightActiveId(next);
  }

  render() {
    const tree = this.#renderedTree();
    this.#tabFrames.clear();
    this.#host.replaceChildren(tree ? this.#build(tree) : this.#empty());
    for (const [id, frame] of this.#frames) frame.classList.toggle("active", id === this.active);
    this.#animatingPane = null;
    this.save();
    this.#onChange();
  }

  #empty() {
    if (this.#emptyView) return this.#emptyView();
    return h("div.empty-layout", {}, h("p.dim", {}, "没有打开的面板"),
      h("button.primary", { type: "button", onclick: () => this.#onEmpty() }, "打开对话"));
  }

  /** 面板标题或按钮变了：只重画它的标题栏。 */
  refreshHead(id) {
    const pane = this.panes.get(id);
    if (!pane) return;
    if (this.#folderTabs) {
      const found = this.#find(id);
      if (!found) return;
      const ids = Array.isArray(found.node.tabs) ? found.node.tabs : [found.node.pane];
      const key = ids.join(",");
      const frame = this.#tabFrames.get(key);
      if (frame?.isConnected) {
        const activeId = Array.isArray(found.node.tabs)
          ? (ids.includes(found.node.active) ? found.node.active : ids[0])
          : found.node.pane;
        frame.firstChild.replaceWith(this.#folderHead(ids, activeId, found.node));
        return;
      }
      this.render();
      return;
    }
    const frame = this.#frames.get(id);
    if (frame?.isConnected) {
      frame.firstChild.replaceWith(this.#head(pane));
      return;
    }
    const found = this.#find(id);
    if (found?.node.tabs) this.render();
  }

  #build(node) {
    if (node.pane !== undefined) {
      if (this.#folderTabs) return this.#folderFrame([node.pane], node.pane, null);
      return this.#frame(this.panes.get(node.pane));
    }
    if (Array.isArray(node.tabs)) {
      const activeId = node.tabs.includes(node.active) ? node.active : node.tabs[0];
      node.active = activeId;
      if (this.#folderTabs) return this.#folderFrame(node.tabs, activeId, node);
      return this.#tabFrame(node);
    }
    const box = h("div.split.dir-" + node.dir);
    node.children.forEach((child, index) => {
      if (index) box.append(this.#gutter(node, index - 1, box));
      const part = this.#build(child);
      part.style.flex = `${node.sizes[index]} 1 0`;
      box.append(part);
    });
    return box;
  }

  #bindDrag(el, paneId) {
    el.addEventListener("dragstart", (event) => {
      event.stopPropagation();
      this.#dragging = paneId;
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/x-xsgent-pane", paneId);
      document.body.classList.add("dragging-pane");
    });
    el.addEventListener("dragend", () => {
      this.#dragging = null;
      document.body.classList.remove("dragging-pane");
      for (const zone of document.querySelectorAll(".drop-zone")) zone.remove();
    });
  }

  #folderHead(ids, activeId, groupNode) {
    const activePane = this.panes.get(activeId);
    const activeType = this.#types[activePane.type];
    const many = this.panes.size > 1;
    const isSingle = ids.length === 1;

    const tabs = ids.map((id, idx) => {
      const p = this.panes.get(id);
      const t = this.#types[p.type];
      const title = p.instance.title?.() || t.label;
      const isActive = id === activeId;
      const isFirst = idx === 0;
      const canDrag = many && !this.solo;
      const closeBtn = iconButton("close", `关闭 ${title}`, (event) => {
        event.stopPropagation();
        this.remove(id);
      }, "pane-tab-close");
      const tab = h(
        "div.pane-tab" + (isActive ? ".active" : "") + (isFirst ? ".is-first" : ""),
        {
          draggable: canDrag,
          title: canDrag
            ? (isSingle ? "拖动到边缘可拆分，拖到其他面板中间可合并为标签页" : "拖动标签页可拆出到上下左右，或合并到其他面板")
            : title,
          onclick: (event) => {
            event.stopPropagation();
            if (isSingle || isActive) {
              this.setActive(id);
              p.instance.focus?.();
              return;
            }
            groupNode.active = id;
            this.active = id;
            this.#animatingPane = id;
            this.render();
            p.instance.focus?.();
          },
        },
        isActive ? createTabFillet("left") : null,
        isActive ? createTabFillet("right") : null,
        h("span.pane-tab-dot", { "data-type": p.type, ariaHidden: "true" }),
        h("span.pane-tab-label", {}, title),
        closeBtn
      );
      if (canDrag) this.#bindDrag(tab, id);
      return tab;
    });

    const dupBtn = !activeType.single && activePane.type !== "launcher"
      ? iconButton("copy", activeType.duplicateHint ?? "复制此面板", (event) => {
        event.stopPropagation();
        this.add(activePane.type, activePane.instance.serialize?.() ?? activePane.opts, { near: activeId });
      })
      : null;

    const maxBtn = iconButton(
      this.maximized === activeId ? "shrink" : "expand",
      this.maximized === activeId ? "还原分屏" : "独占此区域",
      (event) => { event.stopPropagation(); this.toggleMaximize(activeId); }
    );

    const addTabBtn = this.#onAddTab
      ? iconButton("plus", "新增标签页", (event) => {
        event.stopPropagation();
        this.#onAddTab(activeId, groupNode);
      }, "inspector-add pane-tab-add")
      : null;

    const isTopRight = this.#topRightActiveId(this.#renderedTree()) === activeId;
    const cornerActions = this.#renderCornerActions?.(activeId, groupNode, { isTopRight }) ?? [];

    const head = h("div.pane-head.pane-head-tabs.pane-head-folder", {
      draggable: isSingle && many && !this.solo,
      title: isSingle && many && !this.solo ? "拖动到边缘可拆分，拖到其他面板中间可合并为标签页" : "",
    },
      h("div.pane-tab-strip", {}, ...tabs, addTabBtn),
      h("span.spacer"),
      ...(activePane.instance.tools?.() ?? []),
      dupBtn,
      this.panes.size > ids.length && !this.solo ? maxBtn : null,
      ...cornerActions);

    if (isSingle && many && !this.solo) this.#bindDrag(head, activeId);
    return head;
  }

  /** Option A 凹角文件夹外框：单面板与多标签组共用同一套圆角融合视觉结构。 */
  #folderFrame(ids, activeId, groupNode) {
    const activePane = this.panes.get(activeId);
    const key = ids.join(",");
    const isFirstActive = ids[0] === activeId;
    const isActiveFrame = ids.includes(this.active);
    const frame = h("div.pane.folder-pane" + (ids.length > 1 ? ".tabbed" : "") + (isActiveFrame ? ".active" : ""));
    frame.dataset.tabs = key;
    frame.dataset.pane = activeId;
    frame.dataset.type = activePane.type;

    const head = this.#folderHead(ids, activeId, groupNode);
    const bodyCard = h(
      "div.pane-body-card" + (isFirstActive ? ".first-active" : "") + (this.#animatingPane === activeId ? ".pane-body-enter" : ""),
      {},
      activePane.instance.el
    );

    frame.append(head, bodyCard);
    frame.addEventListener("focusin", () => this.setActive(activeId));
    frame.addEventListener("pointerdown", () => this.setActive(activeId));
    this.#dropTarget(frame, () => activeId, () => ids);
    this.#tabFrames.set(key, frame);
    frame.style.flex = "";
    return frame;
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
      this.#dropTarget(frame, () => pane.id);
      this.#frames.set(pane.id, frame);
    } else {
      frame.firstChild.replaceWith(this.#head(pane));
      if (frame.lastChild !== pane.instance.el) frame.append(pane.instance.el);
    }
    frame.style.flex = "";
    return frame;
  }

  /** 合并后的标签组外框：顶部一排可拖动的标签页，下方展示当前激活标签的面板内容。 */
  #tabFrame(node) {
    const activeId = node.tabs.includes(node.active) ? node.active : node.tabs[0];
    node.active = activeId;
    const activePane = this.panes.get(activeId);
    const key = node.tabs.join(",");
    const frame = h("div.pane.tabbed" + (node.tabs.includes(this.active) ? ".active" : ""));
    frame.dataset.tabs = key;
    frame.dataset.pane = activeId;
    frame.dataset.type = activePane.type;

    const tabs = node.tabs.map((id) => {
      const p = this.panes.get(id);
      const t = this.#types[p.type];
      const title = p.instance.title?.() || t.label;
      const closeBtn = iconButton("close", `关闭 ${title}`, (event) => {
        event.stopPropagation();
        this.remove(id);
      }, "pane-tab-close");
      const tab = h("div.pane-tab" + (id === activeId ? ".active" : ""), {
        draggable: true,
        title: "拖动标签页可拆出到上下左右，或合并到其他面板",
        onclick: (event) => {
          event.stopPropagation();
          node.active = id;
          this.active = id;
          this.render();
          p.instance.focus?.();
        },
      }, h("span.pane-tab-label", {}, title), closeBtn);
      this.#bindDrag(tab, id);
      return tab;
    });

    const maxBtn = iconButton(
      this.maximized === activeId ? "shrink" : "expand",
      this.maximized === activeId ? "还原分屏" : "独占此区域",
      (event) => { event.stopPropagation(); this.toggleMaximize(activeId); }
    );
    const head = h("div.pane-head.pane-head-tabs", {},
      h("div.pane-tab-strip", {}, ...tabs),
      h("span.spacer"),
      ...(activePane.instance.tools?.() ?? []),
      this.panes.size > node.tabs.length && !this.solo ? maxBtn : null);

    frame.append(head, activePane.instance.el);
    frame.addEventListener("focusin", () => this.setActive(activeId));
    frame.addEventListener("pointerdown", () => this.setActive(activeId));
    this.#dropTarget(frame, () => activeId, () => node.tabs);
    this.#tabFrames.set(key, frame);
    frame.style.flex = "";
    return frame;
  }

  #head(pane) {
    const type = this.#types[pane.type];
    const button = (name, label, onclick) => iconButton(name, label, (event) => { event.stopPropagation(); onclick(); });
    const many = this.panes.size > 1;
    const head = h("div.pane-head", { draggable: many && !this.solo, title: many ? "拖到边缘可拆分，拖到中间可合并为标签页" : "" },
      h("span.pane-title", {}, pane.instance.title?.() || type.label),
      ...(pane.instance.tools?.() ?? []),
      h("span.spacer"),
      this.solo && many ? button("swap", "切换到下一个面板", () => this.#cycle()) : null,
      type.single ? null : button("copy", type.duplicateHint ?? "复制此面板", () => this.add(pane.type, pane.instance.serialize?.() ?? pane.opts, { near: pane.id })),
      many && !this.solo ? button(this.maximized === pane.id ? "shrink" : "expand", this.maximized === pane.id ? "还原分屏" : "独占此区域", () => this.toggleMaximize(pane.id)) : null,
      button("close", "关闭此面板", () => this.remove(pane.id)));
    if (many && !this.solo) this.#bindDrag(head, pane.id);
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
    else if (Array.isArray(node.tabs)) out.push(...node.tabs);
    for (const child of node.children ?? []) this.#order(child, out);
    return out;
  }

  #dropTarget(frame, getId, getGroupIds = () => []) {
    let zone = null;
    const sideAt = (event, sameGroup) => {
      const box = frame.getBoundingClientRect();
      const x = (event.clientX - box.left) / box.width, y = (event.clientY - box.top) / box.height;
      const edge = Math.min(x, 1 - x, y, 1 - y);
      const threshold = sameGroup ? 0.34 : 0.28;
      if (edge > threshold) return "center";
      return edge === x ? "left" : edge === 1 - x ? "right" : edge === y ? "top" : "bottom";
    };
    const labelOf = (side) => {
      if (side === "center") return this.#mergeOnCenter ? "合并为标签页" : "互换位置";
      if (!this.#mergeOnCenter) return "";
      return {
        bottom: "拖到下方分屏",
        top: "拖到上方分屏",
        left: "拖到左侧分屏",
        right: "拖到右侧分屏",
      }[side] ?? "";
    };
    frame.addEventListener("dragover", (event) => {
      const targetId = getId();
      const groupIds = getGroupIds();
      if (!this.#dragging) return;
      const sameGroup = groupIds.includes(this.#dragging);
      const side = sideAt(event, sameGroup);
      // 同一单面板拖给自己无效；同一标签组拖到中间无效，但允许把标签拖到上下左右拆出来
      if (!sameGroup && this.#dragging === targetId) return;
      if (sameGroup && (side === "center" || groupIds.length < 2)) return;
      event.preventDefault();
      event.stopPropagation();
      zone ??= h("div.drop-zone");
      zone.dataset.side = side;
      zone.textContent = labelOf(side);
      if (!zone.isConnected) frame.append(zone);
    });
    frame.addEventListener("dragleave", (event) => {
      if (!frame.contains(event.relatedTarget)) zone?.remove();
    });
    frame.addEventListener("drop", (event) => {
      const groupIds = getGroupIds();
      if (!this.#dragging) return;
      const sameGroup = groupIds.includes(this.#dragging);
      const side = sideAt(event, sameGroup);
      let targetId = getId();
      if (!sameGroup && this.#dragging === targetId) return;
      if (sameGroup) {
        if (side === "center" || groupIds.length < 2) return;
        targetId = groupIds.find((x) => x !== this.#dragging);
      }
      event.preventDefault();
      event.stopPropagation();
      zone?.remove();
      this.move(this.#dragging, targetId, side);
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
    gutter.addEventListener("dblclick", () => {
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
