// 右侧检查器：极简顶栏（+ 新建面板 / 展开 / 收起），不再堆一排标签按钮。
// 点「+」会在右侧新增一个选择界面（launcher），选定后原地变成对应面板；
// 右侧内置独立 Layout（mergeOnCenter=true）：拖到上下左右可拆分，拖到中间可合并为标签页，
// 也可把合并后的标签拖到边缘再拆开，全程完全不影响中间对话窗口。
import { callHere, state } from "./api.js";
import { hintsOpen, isEditable } from "./hints.js";
import { Layout } from "./layout.js";
import { attempt, h, icon, iconButton } from "./util.js";

const PICKER_ITEMS = [
  { id: "files", label: "目录", glyph: "folder", desc: "浏览、搜索、编辑与预览文件" },
  { id: "git", label: "Git", glyph: "git", desc: "审查未暂存、已暂存改动与提交历史" },
  { id: "terminal", label: "终端", glyph: "terminal", desc: "本机或 SSH 终端（可开多个）" },
  { id: "agents", label: "子代理", glyph: "agents", desc: "查看子代理状态与内部调用" },
  { id: "metrics", label: "统计", glyph: "metrics", desc: "用量、tok/s 走势与缓存命中" },
  { id: "audit", label: "审计", glyph: "chart", desc: "会话行为审计与导出" },
];

export class Inspector {
  constructor(host, { types, onPanelChange, onOpenFile, onOpenSession, onCollapse, onToggleMaximize, getSessions, getSubagents }) {
    this.host = host;
    this.baseTypes = types;
    this.onPanelChange = onPanelChange;
    this.onOpenFile = onOpenFile;
    this.onOpenSession = onOpenSession;
    this.onCollapse = onCollapse;
    this.onToggleMaximize = onToggleMaximize;
    this.getSessions = getSessions;
    this.getSubagents = getSubagents;
    this.maximized = false;
    this.launchers = new Set(); // 当前打开的 launcher 实例
    this.gitChanges = [];
    this.gitBranch = "";
    this.gitLoadedFor = "";
    this.build();
  }

  build() {
    this.addBtn = iconButton("plus", "新建右侧面板（打开选择界面）", () => this.addLauncher());
    this.addBtn.classList.add("inspector-add");
    this.maxBtn = iconButton("maximize", "展开右侧栏", () => this.onToggleMaximize());
    this.closeBtn = iconButton("close", "收起右侧栏", () => this.onCollapse());
    this.top = h("div.inspector-top", {},
      h("span.inspector-label", {}, "面板"),
      h("span.spacer"),
      this.addBtn,
      this.maxBtn,
      this.closeBtn);

    this.layoutHost = h("div.inspector-layout");
    this.body = h("div.inspector-body", {}, this.layoutHost);
    this.host.replaceChildren(this.top, this.body);

    const allTypes = {
      ...this.baseTypes,
      launcher: {
        label: "新建",
        duplicateHint: "再开一个选择面板",
        create: (pane) => this.#createLauncher(pane),
      },
    };

    // 右侧专属 Layout：仅在右侧内部拆分、调整比例、合并为标签页，与中间对话窗完全隔离
    let ensuring = false;
    this.layout = new Layout(this.layoutHost, {
      types: allTypes,
      key: "layout-right-v2",
      defaultSide: "bottom",
      mergeOnCenter: true,
      onChange: () => {
        if (!ensuring && !this.layout.panes.size) {
          ensuring = true;
          try {
            this.layout.add("launcher", {}, { side: "bottom" });
          } finally {
            ensuring = false;
          }
          return;
        }
        this.onPanelChange?.();
      },
    });
    this.layoutHost.addEventListener("drop", (event) => event.stopPropagation());
    this.layoutHost.addEventListener("keydown", (event) => this.#onKeydown(event));
  }

  #onKeydown(event) {
    if (event.key !== "Escape" || event.defaultPrevented || event.isComposing || event.repeat) return;
    if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    if (hintsOpen() || document.querySelector("dialog[open]")) return;
    const target = event.target;
    if (!(target instanceof Element)) return;
    if (target.dataset?.recording || target.closest?.(".term .screen, .menu")) return;
    if (isEditable(target)) return;
    const paneId = target.closest(".pane")?.dataset.pane;
    if (!paneId) return;
    const pane = this.layout.panes.get(paneId);
    if (!pane || pane.type === "launcher") return;
    event.preventDefault();
    event.stopPropagation();
    this.returnToLauncher(pane.id);
  }

  #createLauncher(pane) {
    const view = h("div.inspector-overview.launcher-panel", { tabIndex: -1 });
    let query = "";
    let fileHits = [];
    let searchRound = 0;
    let searchTimer = 0;

    const search = h("input.inspector-search", {
      type: "search",
      placeholder: "搜索面板、文件与操作…",
      ariaLabel: "搜索面板、文件与操作",
      oninput: () => {
        query = search.value.trim();
        scheduleSearch();
        render();
      },
      onkeydown: (event) => {
        if (event.key === "Escape") {
          if (search.value) {
            event.preventDefault();
            event.stopPropagation();
            search.value = "";
            query = "";
            fileHits = [];
            render();
          } else {
            search.blur();
          }
        } else if (event.key === "Enter") {
          const first = list.querySelector("button.ov-item");
          if (first) {
            event.preventDefault();
            first.click();
          }
        }
      },
    });
    const list = h("div.launcher-list");
    view.append(h("div.inspector-search-wrap.launcher-search", {}, icon("search"), search), list);

    const scheduleSearch = () => {
      clearTimeout(searchTimer);
      if (!query || !state.meta?.id) {
        fileHits = [];
        return;
      }
      searchTimer = setTimeout(async () => {
        const q = query;
        const round = ++searchRound;
        const found = await attempt(callHere("files.search", { query: q, path: "", text: false }));
        if (!found || round !== searchRound) return;
        fileHits = (found.results ?? []).slice(0, 14);
        render();
      }, 180);
    };

    const pick = (type) => {
      this.layout.replace(pane.id, type, {});
    };

    const render = () => {
      const needle = query.toLowerCase();
      const sections = [];

      const quickItems = PICKER_ITEMS.filter(
        (item) => !needle || `${item.label} ${item.desc} ${item.id}`.toLowerCase().includes(needle)
      );
      if (quickItems.length) {
        sections.push(h("div.ov-group", {},
          ...quickItems.map((item) => {
            let meta = "";
            if (this.hasOpen(item.id)) meta = "已打开";
            else if (item.id === "git" && this.gitChanges.length) meta = `${this.gitChanges.length} 改动`;
            else if (item.id === "agents") {
              const count = (this.getSubagents() ?? []).length;
              if (count) meta = String(count);
            }
            return h("button.ov-item", { type: "button", title: item.desc, onclick: () => pick(item.id) },
              icon(item.glyph),
              h("span.ov-label", {}, item.label),
              meta ? h("span.ov-meta", {}, meta) : null);
          })));
      }

      if (needle && fileHits.length) {
        sections.push(h("div.ov-group", {},
          h("div.ov-heading", {}, h("span", {}, "文件"), h("span.ov-count", {}, String(fileHits.length))),
          ...fileHits.map((hit) =>
            h("button.ov-item", {
              type: "button",
              title: hit.path,
              onclick: () => this.onOpenFile(hit.path),
            },
            icon(hit.folder ? "folder" : "file"),
            h("span.ov-label", {}, hit.path)))));
      }

      const sessions = (this.getSessions() ?? []).filter((row) => row.badge);
      const subagents = this.getSubagents() ?? [];
      const bgRows = [
        ...sessions.map((row) => ({
          kind: "session",
          label: row.title === row.id.slice(-8) ? "新会话" : row.title,
          status: row.badge.kind,
          meta: row.badge.text,
          onclick: () => this.onOpenSession(row.id),
        })),
        ...subagents.map((row) => ({
          kind: "agent",
          label: `${row.label} · ${row.description}`,
          status: row.status,
          meta: row.state,
          onclick: () => pick("agents"),
        })),
      ].filter((item) => !needle || `${item.label} ${item.meta}`.toLowerCase().includes(needle));

      if (bgRows.length || !needle) {
        sections.push(h("div.ov-group", {},
          h("div.ov-heading", {}, h("span", {}, "后台任务"), h("span.ov-count", {}, String(bgRows.length))),
          ...(bgRows.length
            ? bgRows.slice(0, 8).map((row) =>
                h("button.ov-item", { type: "button", title: row.label, onclick: row.onclick },
                  h("span.ov-badge." + row.status),
                  h("span.ov-label", {}, row.label),
                  h("span.ov-meta", {}, row.meta)))
            : [h("p.ov-empty", {}, "暂无运行中的任务或子代理")])));
      }

      const goal = state.meta?.goal;
      if (goal && (!needle || `${goal.text} 目标 goal`.toLowerCase().includes(needle))) {
        sections.push(h("div.ov-group", {},
          h("div.ov-heading", {}, h("span", {}, "目标"), h("span.ov-count", {}, "1")),
          h("div.ov-goal", {},
            h("div.ov-goal-head", {}, icon("target"), h("span", {}, goal.status), goal.detail ? h("span.dim", {}, `· ${goal.detail}`) : null),
            h("div", {}, goal.text))));
      }

      if (this.gitChanges.length && (!needle || "git 改动 审查 diff".includes(needle) || this.gitChanges.some((c) => c.path.toLowerCase().includes(needle)))) {
        const rows = needle ? this.gitChanges.filter((c) => c.path.toLowerCase().includes(needle)) : this.gitChanges;
        sections.push(h("div.ov-group", {},
          h("div.ov-heading", {},
            h("span", {}, `改动${this.gitBranch ? ` · ${this.gitBranch}` : ""}`),
            h("span.ov-count", {}, String(rows.length))),
          ...rows.slice(0, 8).map((change) =>
            h("button.ov-item", { type: "button", title: change.path, onclick: () => pick("git") },
              h("span.git-status", { "data-status": change.status }, change.status),
              h("span.ov-label", {}, change.path)))));
      }

      if (!sections.length) sections.push(h("p.ov-empty", {}, "没有匹配的结果"));
      list.replaceChildren(...sections);
    };

    const instance = {
      el: view,
      render,
      focus: () => search.focus(),
      destroy: () => {
        clearTimeout(searchTimer);
        this.launchers.delete(instance);
      },
    };
    this.launchers.add(instance);
    render();
    return instance;
  }

  /** 启动时恢复右侧保存过的面板布局（默认放一个选择界面）。 */
  restore() {
    this.layout.restore({
      root: { pane: "home" },
      panes: [{ id: "home", type: "launcher", opts: {} }],
      active: "home",
    });
    this.refreshGitPreview();
  }

  /** 把右侧已打开的功能面板切回功能选择面板（保留在分割树或标签组里的位置）。 */
  returnToLauncher(paneId) {
    const pane = this.layout.panes.get(paneId);
    if (!pane || pane.type === "launcher") return null;
    const next = this.layout.replace(paneId, "launcher", {});
    this.refreshGitPreview();
    return next;
  }

  /** 点「+」号：在右侧新增一个选择界面（可以和已有面板上下排列，也可以拖到中间合并成标签页）。 */
  addLauncher() {
    const pane = this.layout.add("launcher", {}, { side: "bottom" });
    this.refreshGitPreview();
    return pane;
  }

  hasOpen(type) {
    return this.layout.ofType(type).length > 0;
  }

  hasLauncher() {
    return this.launchers.size > 0;
  }

  setMaximized(value) {
    this.maximized = Boolean(value);
    this.host.classList.toggle("maximized", this.maximized);
    this.maxBtn.replaceChildren(icon(this.maximized ? "restore" : "maximize"));
    this.maxBtn.title = this.maxBtn.ariaLabel = this.maximized ? "还原右侧栏" : "展开右侧栏";
  }

  /** 在右侧内部添加或定位某个面板（不会影响中间对话窗）。 */
  openPanel(type, { focus = true } = {}) {
    if (!this.baseTypes[type]) return null;
    const existing = this.layout.ofType(type);
    if (existing.length) {
      const target = existing[0];
      if (focus) this.layout.focus(target.id);
      else this.layout.setActive(target.id);
      return target;
    }
    return this.layout.add(type, {}, { side: "bottom" });
  }

  /** 若某类型面板已打开且获得焦点则关闭它；否则打开/定位它。 */
  focusOrToggle(type) {
    const existing = this.layout.ofType(type);
    if (existing.length === 1 && existing[0].id === this.layout.active && existing[0].instance.el.contains(document.activeElement)) {
      this.layout.remove(existing[0].id);
      return false;
    }
    this.openPanel(type, { focus: true });
    return true;
  }

  syncTerminals() {
    for (const pane of this.layout.ofType("terminal")) pane.instance.sync?.();
  }

  setTerminalTheme() {
    for (const pane of this.layout.ofType("terminal")) pane.instance.setTheme?.();
  }

  focusSearch() {
    const existing = [...this.launchers].at(-1);
    if (existing) {
      const pane = this.layout.ofType("launcher").at(-1);
      if (pane) this.layout.focus(pane.id);
      existing.focus();
      return;
    }
    this.addLauncher();
  }

  renderLaunchers() {
    for (const launcher of this.launchers) launcher.render();
  }

  updateCounts() {
    this.renderLaunchers();
  }

  async refreshGitPreview(force = false) {
    const session = state.meta?.id ?? "";
    if (!session) {
      this.gitChanges = [];
      this.gitBranch = "";
      this.gitLoadedFor = "";
      this.renderLaunchers();
      return;
    }
    if (!force && this.gitLoadedFor === session && !this.launchers.size) return;
    try {
      const { branch, changes } = await callHere("git.status", { staged: false });
      if (session !== state.meta?.id) return;
      this.gitBranch = branch ?? "";
      this.gitChanges = changes ?? [];
      this.gitLoadedFor = session;
      this.renderLaunchers();
    } catch {
      if (session !== state.meta?.id) return;
      this.gitChanges = [];
      this.gitBranch = "";
      this.gitLoadedFor = session;
      this.renderLaunchers();
    }
  }
}

/** 可拖动的竖向分隔条：改变 target 宽度并写入 storageKey。 */
export function bindSplitter(splitter, target, { side, min = 200, max = 560, storageKey, onResize }) {
  const apply = (width) => {
    const clamped = Math.round(Math.max(min, Math.min(max, width)));
    target.style.width = `${clamped}px`;
    return clamped;
  };
  splitter.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    splitter.setPointerCapture(event.pointerId);
    const startX = event.clientX;
    const startW = target.getBoundingClientRect().width;
    let last = startW;
    splitter.onpointermove = (move) => {
      const delta = side === "left" ? move.clientX - startX : startX - move.clientX;
      last = apply(startW + delta);
      onResize?.(last);
    };
    splitter.onpointerup = () => {
      splitter.onpointermove = splitter.onpointerup = null;
      localStorage.setItem("xsgent:" + storageKey, JSON.stringify(last));
    };
  });
  splitter.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const current = target.getBoundingClientRect().width;
    const step = event.key === "ArrowRight" ? 20 : -20;
    const next = apply(side === "left" ? current + step : current - step);
    localStorage.setItem("xsgent:" + storageKey, JSON.stringify(next));
    onResize?.(next);
  });
}
