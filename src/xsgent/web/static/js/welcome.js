// 空白会话待机仪表盘：个人问候、跨会话用量 KPI、26 周 GitHub 风格贡献热力图、
// 世界级经典书目等价换算（Lv.1–Lv.8）、模型/项目排行与快捷起手提示。
import { api, state } from "./api.js";
import { $, h, icon, iconButton, pathBaseName, store } from "./util.js";

const FILTER_STORE_KEY = "welcome-filter";
const OVERVIEW_OPEN_KEY = "welcome-overview-open";
const CACHE_TTL_MS = 20_000;

function loadOverviewOpen() {
  const saved = store(OVERVIEW_OPEN_KEY);
  if (typeof saved === "boolean") return saved;
  return typeof matchMedia === "function"
    ? !matchMedia("(max-width: 900px)").matches
    : true;
}
const RANGE_OPTIONS = [
  { value: null, label: "全部" },
  { value: 30, label: "30 天" },
  { value: 7, label: "7 天" },
];
const TAB_OPTIONS = [
  { id: "overview", label: "概览" },
  { id: "models", label: "模型" },
  { id: "projects", label: "项目" },
];
const WEEKDAY_LABELS = ["一", "", "三", "", "五", "", ""];

const dataCache = new Map(); // filterKey -> { data, at }
const mountedRoots = new Set(); // 当前挂载着空白待机页的容器
const containerStates = new WeakMap(); // container -> { reqSeq, pinnedDay, tiersOpen, meta, onSuggest, starters, data, lastKey, lastUser }

export function formatFullInt(value) {
  const n = Math.max(0, Math.round(Number(value) || 0));
  return n.toLocaleString("en-US");
}

export function formatCompactTokens(value) {
  const n = Math.max(0, Number(value) || 0);
  if (n < 1000) return String(Math.round(n));
  let scaled = n;
  for (const unit of ["K", "M", "B", "T"]) {
    scaled /= 1000;
    const rounded = Math.round(scaled * 10) / 10;
    if (rounded < 1000 || unit === "T") return `${String(rounded).replace(/\.0$/, "")}${unit}`;
  }
  return String(Math.round(n));
}

export function formatPct(ratio, digits = 1) {
  if (ratio === null || ratio === undefined || Number.isNaN(Number(ratio))) return "—";
  return `${(Math.max(0, Number(ratio)) * 100).toFixed(digits)}%`;
}

export function formatGreeting(userName) {
  const cleaned = typeof userName === "string" ? userName.trim() : "";
  if (cleaned && cleaned !== "你") return `接下来做什么，${cleaned}？`;
  return "接下来做什么？";
}

function resolveUserName(data = null) {
  const fromData = typeof data?.userName === "string" ? data.userName.trim() : "";
  const fromHello = typeof state.hello?.userName === "string" ? state.hello.userName.trim() : "";
  const fromMeta = typeof state.meta?.userName === "string" ? state.meta.userName.trim() : "";
  // 优先取全局设置（hello / identity 广播），避免旧空会话缓存覆盖最新用户名
  return fromHello || fromData || fromMeta || "";
}

function loadFilters() {
  const saved = store(FILTER_STORE_KEY);
  const tab = TAB_OPTIONS.some((t) => t.id === saved?.tab) ? saved.tab : "overview";
  const days = saved?.days === 7 || saved?.days === 30 ? saved.days : null;
  const includeArchived = typeof saved?.includeArchived === "boolean" ? saved.includeArchived : true;
  const workspace = typeof saved?.workspace === "string" ? saved.workspace : "";
  return { tab, days, includeArchived, workspace };
}

function saveFilters(next) {
  store(FILTER_STORE_KEY, {
    tab: next.tab,
    days: next.days,
    includeArchived: next.includeArchived,
    workspace: next.workspace,
  });
}

function workspaceKeyOf(meta) {
  if (!meta) return "";
  if (typeof meta.workspace === "string" && meta.workspace) return meta.workspace;
  if (!meta.root) return "";
  return meta.remote ? `ssh://${meta.remote}${meta.root}` : meta.root;
}

function filterKeyOf(filters, currentWs) {
  return JSON.stringify([filters.workspace, filters.includeArchived, filters.days, currentWs]);
}

export function heatmapSummaryText(heatmap) {
  if (!heatmap || !heatmap.activeDays) return "近 26 周暂无活跃记录";
  const peak = heatmap.maxDailyTokens > 0
    ? ` · 单日峰值 ${formatCompactTokens(heatmap.maxDailyTokens)} tokens`
    : "";
  return `近 26 周活跃 ${heatmap.activeDays} 天${peak}`;
}

function dayDetailContent(cell) {
  if (!cell) return null;
  const tokText = `${formatCompactTokens(cell.tokens)} tokens`;
  const parts = [`${cell.sessions} 会话`, `${cell.messages} 消息`];
  if (cell.subagentTokens > 0) {
    parts.push(`主 ${formatCompactTokens(cell.mainTokens)} / 子 ${formatCompactTokens(cell.subagentTokens)}`);
  }
  return [
    h("b.welcome-hm-date", {}, cell.date),
    h("span.welcome-hm-sep", {}, "·"),
    h("span.welcome-hm-tok", { title: `${formatFullInt(cell.tokens)} tokens` }, tokText),
    h("span.welcome-hm-sep", {}, "·"),
    h("span.dim", {}, parts.join(" · ")),
  ];
}

/** 当对话面板离开空白态时摘除登记，避免后续回合结束误触发隐藏节点重拉。 */
export function unmountWelcome(root) {
  if (root) mountedRoots.delete(root);
}

/** 使待机页统计缓存失效；若当前有可见空白待机页且 refresh 为真，立刻静默重拉。 */
export function invalidateWelcomeCache({ refresh = false } = {}) {
  dataCache.clear();
  if (!refresh) return;
  for (const root of [...mountedRoots]) {
    if (!root.isConnected) {
      mountedRoots.delete(root);
      continue;
    }
    const chatEl = root.closest?.(".chat");
    if (chatEl && !chatEl.classList.contains("blank")) continue;
    const ctx = containerStates.get(root);
    if (ctx?.overviewOpen) fetchOverview(root, ctx, { force: true });
    else if (ctx) { ctx.data = null; ctx.lastKey = ""; }
  }
}

/** 仅刷新已挂载空白待机页的问候语（不重拉统计数据）。 */
export function syncWelcomeGreeting(userName = "") {
  const name = typeof userName === "string" && userName.trim() ? userName.trim() : resolveUserName();
  if (name && state.hello) state.hello.userName = name;
  for (const root of [...mountedRoots]) {
    if (!root.isConnected) {
      mountedRoots.delete(root);
      continue;
    }
    const heading = $(".welcome-greeting-text", root);
    if (heading) heading.textContent = formatGreeting(name);
  }
}

function renderBookSection(book) {
  if (!book) return null;
  const levelLabel = `Lv.${book.level}`;
  const authorPill = book.author && book.level > 0
    ? h("span.welcome-book-author", {}, book.author)
    : null;
  const next = book.nextTier;
  const pct = next ? Math.max(0, Math.min(100, (Number(next.progress) || 0) * 100)) : 100;
  const nextTip = next
    ? `距离 Lv.${next.level} ${next.title} 还有 ${formatCompactTokens(next.remainingTokens)} tokens`
    : "已抵达最高等级 · 世界书海";

  return h("section.welcome-book", { ariaLabel: "书籍量级换算" },
    h("div.welcome-book-top", {},
      h("span.welcome-book-badge" + (book.level === 0 ? ".is-empty" : ""), {
        tabIndex: 0,
        "data-tip": nextTip,
        ariaLabel: `${levelLabel}，${nextTip}`,
      }, levelLabel),
      h("div.welcome-book-text", {},
        h("span.welcome-book-summary", {}, book.summary),
        authorPill)),
    h("div.welcome-book-bar-row", {},
      h("div.welcome-book-progress", {
        role: "progressbar",
        title: nextTip,
        ariaLabel: nextTip,
        ariaValueMin: "0",
        ariaValueMax: "100",
        ariaValueNow: String(Math.round(pct)),
      },
        h("span.welcome-book-fill", { style: `width:${pct.toFixed(1)}%` }))));
}

function renderHeatmap(heatmap, ctx) {
  const defaultSummary = heatmapSummaryText(heatmap);
  const detail = h("div.welcome-hm-detail");
  const cellsByDate = new Map();

  const updateDetail = (cell = null) => {
    const target = cell ?? (ctx.pinnedDay ? cellsByDate.get(ctx.pinnedDay) ?? null : null);
    if (target) {
      detail.classList.add("is-inspecting");
      detail.replaceChildren(...dayDetailContent(target));
    } else {
      detail.classList.remove("is-inspecting");
      detail.textContent = defaultSummary;
    }
  };

  const weeks = Array.isArray(heatmap?.weeks) ? heatmap.weeks : [];
  const months = Array.isArray(heatmap?.months) ? heatmap.months : [];
  const monthByCol = new Map(months.map((m) => [m.col, m.label]));

  const monthRow = h("div.welcome-hm-months", { ariaHidden: "true" });
  const grid = h("div.welcome-hm-grid", { role: "grid", ariaLabel: "近 26 周每日 Token 活跃度" });

  for (let colIdx = 0; colIdx < weeks.length; colIdx += 1) {
    const label = monthByCol.get(colIdx) ?? "";
    monthRow.append(h("span.welcome-hm-month", {}, label));
    const col = weeks[colIdx];
    const colEl = h("div.welcome-hm-col", { role: "row" });
    for (let rowIdx = 0; rowIdx < 7; rowIdx += 1) {
      const cell = col?.[rowIdx];
      if (!cell) {
        colEl.append(h("span.hm-cell.is-empty", { ariaHidden: "true" }));
        continue;
      }
      cellsByDate.set(cell.date, cell);
      const isPinned = ctx.pinnedDay === cell.date;
      const ariaText = `${cell.date}：${formatCompactTokens(cell.tokens)} tokens，${cell.sessions} 会话，${cell.messages} 消息`;
      const titleText = `${cell.date}：${formatFullInt(cell.tokens)} tokens，${cell.sessions} 会话，${cell.messages} 消息`;
      const btn = h("button.hm-cell.lv-" + cell.level + (isPinned ? ".is-pinned" : ""), {
        type: "button",
        role: "gridcell",
        ariaLabel: ariaText,
        title: titleText,
        onpointerenter: () => updateDetail(cell),
        onfocus: () => updateDetail(cell),
        onblur: () => updateDetail(null),
        onclick: (event) => {
          event.stopPropagation();
          const nextPin = ctx.pinnedDay === cell.date ? null : cell.date;
          ctx.pinnedDay = nextPin;
          for (const el of grid.querySelectorAll(".hm-cell.is-pinned")) {
            el.classList.remove("is-pinned");
          }
          if (nextPin) btn.classList.add("is-pinned");
          updateDetail(nextPin ? cell : null);
        },
      });
      colEl.append(btn);
    }
    grid.append(colEl);
  }

  grid.addEventListener("pointerleave", () => updateDetail(null));
  const section = h("section.welcome-heatmap", {
    ariaLabel: "活跃热力图",
    onclick: () => {
      if (!ctx.pinnedDay) return;
      ctx.pinnedDay = null;
      for (const el of grid.querySelectorAll(".hm-cell.is-pinned")) {
        el.classList.remove("is-pinned");
      }
      updateDetail(null);
    },
    onkeydown: (event) => {
      if (event.key === "Escape" && ctx.pinnedDay) {
        event.stopPropagation();
        ctx.pinnedDay = null;
        for (const el of grid.querySelectorAll(".hm-cell.is-pinned")) {
          el.classList.remove("is-pinned");
        }
        updateDetail(null);
      }
    },
  },
  h("div.welcome-hm-head", {},
    h("span.welcome-hm-title", {}, "活跃热力图"),
    detail),
  h("div.welcome-hm-scroll", {},
    h("div.welcome-hm-inner", {},
      h("div.welcome-hm-spacer"),
      monthRow,
      h("div.welcome-hm-days", { ariaHidden: "true" },
        ...WEEKDAY_LABELS.map((txt) => h("span", {}, txt))),
      grid)),
  h("div.welcome-hm-legend", { ariaHidden: "true" },
    h("span.dim", {}, "少"),
    ...[0, 1, 2, 3, 4].map((lv) => h("span.hm-cell.lv-" + lv)),
    h("span.dim", {}, "多")));

  updateDetail(null);
  return section;
}

function renderOverviewTab(data, ctx) {
  const t = data.totals;
  const subRatioText = t.totalTokens <= 0
    ? "暂无用量"
    : t.subagentTokens > 0
      ? `主会话 ${formatPct(t.mainShare, 0)} · 子代理 ${formatPct(t.subagentShare, 0)}`
      : "全部来自主会话";
  const streakText = t.currentStreak > 0
    ? `连续 ${t.currentStreak} 天`
    : t.activeDays > 0
      ? "今日暂未活跃"
      : "暂无连续记录";
  const cacheSub = t.promptTokens > 0
    ? `命中 ${formatCompactTokens(t.cachedTokens)} / 输入 ${formatCompactTokens(t.promptTokens)}`
    : "暂无缓存统计";
  const topModel = t.mostUsedModel;
  const topModelName = topModel?.displayName ?? "—";
  const topModelSub = topModel
    ? `占比 ${formatPct(topModel.share)} · ${formatCompactTokens(topModel.totalTokens)}`
    : "暂无已知模型";

  const kpi = (label, value, sub, titleText = "") =>
    h("div.welcome-kpi", titleText ? { title: titleText } : {},
      h("span.welcome-kpi-label", {}, label),
      h("strong.welcome-kpi-value", titleText ? { title: titleText } : {}, value),
      h("span.welcome-kpi-sub", {}, sub));

  const kpis = h("div.welcome-kpis", {},
    kpi("会话", formatFullInt(t.sessions), `当前 ${t.activeSessions} · 归档 ${t.archivedSessions}`),
    kpi("消息", formatFullInt(t.messages), "已保存对话消息"),
    kpi("Token 用量", formatCompactTokens(t.totalTokens), subRatioText, `${formatFullInt(t.totalTokens)} tokens（主 ${formatFullInt(t.mainTokens)} / 子 ${formatFullInt(t.subagentTokens)}）`),
    kpi("活跃天数", `${t.activeDays} 天`, streakText),
    kpi("缓存命中率", formatPct(t.cacheHitRate), cacheSub),
    kpi("最常用模型", topModelName, topModelSub, topModel?.model ?? ""));

  return h("div.welcome-overview", {},
    kpis,
    renderHeatmap(data.heatmap, ctx),
    renderBookSection(data.book));
}

function renderModelsTab(data) {
  const models = Array.isArray(data?.models) ? data.models : [];
  if (!models.length) {
    return h("div.welcome-empty", {}, "当前筛选条件下暂无模型用量记录");
  }
  return h("div.welcome-rank-list", {}, ...models.map((item) => {
    const pct = Math.max(2, Math.min(100, (Number(item.share) || 0) * 100));
    return h("div.welcome-rank-row", {},
      h("div.welcome-rank-main", {},
        h("div.welcome-rank-title-row", {},
          h("span.welcome-rank-name", { title: item.model }, item.displayName || item.model),
          item.cost ? h("span.welcome-cost-badge", {}, item.cost) : null),
        h("div.welcome-rank-bar", {},
          h("span.welcome-rank-fill", { style: `width:${item.totalTokens > 0 ? pct.toFixed(1) : 0}%` }))),
      h("div.welcome-rank-metrics", {},
        h("strong", { title: `${formatFullInt(item.totalTokens)} tokens` }, formatCompactTokens(item.totalTokens)),
        h("span.dim", {}, formatPct(item.share)),
        h("span.dim", {}, `缓存 ${formatPct(item.cacheHitRate)}`),
        h("span.dim", {}, `${formatFullInt(item.requests)} 次`)));
  }));
}

function renderProjectsTab(data, onSelectProject) {
  const projects = Array.isArray(data?.projects) ? data.projects : [];
  if (!projects.length) {
    return h("div.welcome-empty", {}, "当前筛选条件下暂无项目用量记录");
  }
  return h("div.welcome-rank-list", {}, ...projects.map((proj) => {
    const pct = Math.max(2, Math.min(100, (Number(proj.share) || 0) * 100));
    const cls = "button.welcome-rank-row.welcome-proj-row"
      + (proj.isSelected ? ".is-selected" : "");
    return h(cls, {
      type: "button",
      title: `点击查看「${proj.name}」的概览、热力图与书籍等级\n${proj.place}`,
      onclick: () => onSelectProject(proj.workspace),
    },
    h("div.welcome-rank-main", {},
      h("div.welcome-rank-title-row", {},
        proj.remote ? h("span.welcome-proj-remote", {}, proj.remote) : null,
        h("span.welcome-rank-name", {}, proj.name),
        proj.isCurrent ? h("span.welcome-proj-tag", {}, "当前") : null,
        proj.isSelected ? h("span.welcome-proj-tag.is-active", {}, "筛选中") : null),
      h("div.welcome-rank-bar", {},
        h("span.welcome-rank-fill", { style: `width:${proj.totalTokens > 0 ? pct.toFixed(1) : 0}%` }))),
    h("div.welcome-rank-metrics", {},
      h("strong", { title: `${formatFullInt(proj.totalTokens)} tokens` }, formatCompactTokens(proj.totalTokens)),
      h("span.dim", {}, `${formatFullInt(proj.sessions)} 会话`),
      h("span.dim", {}, `${formatFullInt(proj.messages)} 消息`)));
  }));
}

function renderCardContent(root, ctx) {
  const filters = ctx.filters;
  const meta = ctx.meta;
  const currentWs = workspaceKeyOf(meta);
  const data = ctx.data;

  const projectSelect = h("select.welcome-select", {
    ariaLabel: "按项目筛选",
    onchange: () => {
      filters.workspace = projectSelect.value;
      ctx.pinnedDay = null;
      saveFilters(filters);
      fetchOverview(root, ctx);
    },
  });
  const opts = Array.isArray(data?.projectOptions) ? data.projectOptions : [];
  projectSelect.append(h("option", { value: "" }, "全部项目"));
  const seenOpts = new Set([""]);
  const optionLabel = (opt) => (opt.remote ? `${opt.remote}:${opt.name}` : opt.name);
  if (currentWs) {
    const curOpt = opts.find((o) => o.workspace === currentWs);
    const curName = curOpt
      ? optionLabel(curOpt)
      : ((meta.remote ? `${meta.remote}:` : "") + (pathBaseName(meta.place || meta.root) || meta.place));
    projectSelect.append(h("option", { value: currentWs }, `当前 · ${curName}`));
    seenOpts.add(currentWs);
  }
  for (const opt of opts) {
    if (seenOpts.has(opt.workspace)) continue;
    seenOpts.add(opt.workspace);
    projectSelect.append(h("option", { value: opt.workspace }, optionLabel(opt)));
  }
  if (filters.workspace && !seenOpts.has(filters.workspace)) {
    // 已删/暂不可见的历史项目，退回到全部项目避免下拉空白
    const fallbackName = pathBaseName(filters.workspace) || filters.workspace;
    projectSelect.append(h("option", { value: filters.workspace }, fallbackName));
  }
  projectSelect.value = filters.workspace;

  const archiveToggle = h("button.welcome-pill" + (filters.includeArchived ? ".is-active" : ""), {
    type: "button",
    ariaPressed: String(Boolean(filters.includeArchived)),
    title: "统计时是否包含已归档的会话",
    onclick: () => {
      filters.includeArchived = !filters.includeArchived;
      ctx.pinnedDay = null;
      saveFilters(filters);
      fetchOverview(root, ctx);
    },
  }, "含归档");

  const rangeSwitch = h("div.welcome-range", { role: "group", ariaLabel: "时间范围" },
    ...RANGE_OPTIONS.map((opt) => h("button" + (filters.days === opt.value ? ".is-active" : ""), {
      type: "button",
      ariaPressed: String(filters.days === opt.value),
      onclick: () => {
        if (filters.days === opt.value) return;
        filters.days = opt.value;
        ctx.pinnedDay = null;
        saveFilters(filters);
        fetchOverview(root, ctx);
      },
    }, opt.label)));

  const refreshBtn = iconButton("refresh", "重新统计本机用量", () => {
    invalidateWelcomeCache({ refresh: false });
    fetchOverview(root, ctx, { force: true });
  }, "welcome-refresh");

  const tabBar = h("div.welcome-tabs", { role: "tablist", ariaLabel: "用量视图" },
    ...TAB_OPTIONS.map((tab) => h("button" + (filters.tab === tab.id ? ".is-active" : ""), {
      type: "button",
      role: "tab",
      ariaSelected: String(filters.tab === tab.id),
      onclick: () => {
        if (filters.tab === tab.id) return;
        filters.tab = tab.id;
        saveFilters(filters);
        renderWelcomeShell(root, ctx);
      },
    }, tab.label)));

  let bodyNode;
  if (ctx.error) {
    bodyNode = h("div.welcome-empty.is-error", {},
      h("span", {}, `读取本机统计失败：${ctx.error}`),
      h("button", { type: "button", onclick: () => fetchOverview(root, ctx, { force: true }) }, "重试"));
  } else if (!data) {
    bodyNode = h("div.welcome-skeleton", { ariaBusy: "true" },
      h("div.welcome-skel-kpis", {}, ...Array.from({ length: 6 }, () => h("div.welcome-skel-box"))),
      h("div.welcome-skel-hm"),
      h("div.welcome-skel-book"));
  } else if (filters.tab === "models") {
    bodyNode = renderModelsTab(data);
  } else if (filters.tab === "projects") {
    bodyNode = renderProjectsTab(data, (wsKey) => {
      filters.workspace = wsKey;
      filters.tab = "overview";
      ctx.pinnedDay = null;
      saveFilters(filters);
      fetchOverview(root, ctx);
    });
  } else {
    bodyNode = renderOverviewTab(data, ctx);
  }

  const scopeParts = [];
  if (filters.days) scopeParts.push(`近 ${filters.days} 天`);
  scopeParts.push(filters.includeArchived ? "含归档" : "仅当前");

  const cardBody = h("div.welcome-card-body" + (ctx.loading ? ".is-loading" : ""), {}, bodyNode);
  return h("div.welcome-card", {},
    h("div.welcome-card-head", {},
      h("div.welcome-card-top", {}, tabBar, refreshBtn),
      h("div.welcome-filters", {}, projectSelect, archiveToggle, rangeSwitch)),
    cardBody,
    h("div.welcome-card-foot", {},
      h("span", {}, "仅统计本机已保存会话（不含云端）"),
      h("span.welcome-card-scope", {}, scopeParts.join(" · "))));
}

let markSeq = 0;

function renderWelcomeLogo() {
  const ns = "http://www.w3.org/2000/svg";
  const id1 = `wm-s1-${++markSeq}`;
  const id2 = `wm-s2-${markSeq}`;
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", "welcome-logo");
  svg.setAttribute("viewBox", "9 9 46 46");
  svg.setAttribute("width", "24");
  svg.setAttribute("height", "24");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML =
    `<defs>` +
      `<linearGradient id="${id1}" x1="0" y1="1" x2="1" y2="0">` +
        `<stop offset="0%" stop-color="#6366f1"/>` +
        `<stop offset="55%" stop-color="#38bdf8"/>` +
        `<stop offset="100%" stop-color="#34d399"/>` +
      `</linearGradient>` +
      `<linearGradient id="${id2}" x1="0" y1="0" x2="1" y2="1">` +
        `<stop offset="0%" stop-color="#818cf8"/>` +
        `<stop offset="55%" stop-color="#c084fc"/>` +
        `<stop offset="100%" stop-color="#e879f9"/>` +
      `</linearGradient>` +
    `</defs>` +
    `<path d="M16 17 C24 17 28 24 32 32 C36 40 40 47 48 47" fill="none" stroke="url(#${id2})" stroke-width="5" stroke-linecap="round"/>` +
    `<path d="M16 47 C24 47 28 40 32 32 C36 24 40 17 48 17" fill="none" stroke="url(#${id1})" stroke-width="5.4" stroke-linecap="round"/>` +
    `<circle cx="16" cy="17" r="4.6" fill="var(--bg)" stroke="#818cf8" stroke-width="2.4"/>` +
    `<circle cx="16" cy="47" r="4.6" fill="var(--bg)" stroke="#6366f1" stroke-width="2.4"/>` +
    `<circle cx="48" cy="47" r="4.6" fill="var(--bg)" stroke="#e879f9" stroke-width="2.4"/>` +
    `<circle cx="48" cy="17" r="5.2" fill="#34d399"/>` +
    `<circle cx="32" cy="32" r="4.2" fill="var(--fg)"/>`;
  return svg;
}

function renderWelcomeShell(root, ctx) {
  const { meta, starters } = ctx;
  const greetingText = formatGreeting(resolveUserName(ctx.data));
  const wsLabel = meta
    ? (meta.remote ? `SSH: ${meta.remote}:${pathBaseName(meta.place || meta.root)}` : (pathBaseName(meta.place || meta.root) || meta.place))
    : "";
  const wsTitle = meta?.root ?? "";
  const startersKey = JSON.stringify(starters || []);

  let shell = ctx.shell;
  const mounted = shell && shell.header.isConnected && shell.overview.isConnected
    && root.contains(shell.header) && root.contains(shell.overview);

  if (!mounted) {
    const greetingEl = h("h2.welcome-greeting-text", {}, greetingText);
    const header = h("div.welcome-head", {},
      h("div.welcome-greeting", {}, renderWelcomeLogo(), greetingEl));
    const wsBadgeEl = wsLabel
      ? h("span.welcome-ws-badge", { title: wsTitle }, icon("folder"), h("span", {}, wsLabel))
      : null;
    if (wsBadgeEl) header.append(wsBadgeEl);

    const starterGrid = h("div.starters.welcome-starters");
    const summary = h("summary", {}, "使用概览（本机统计）");
    const overview = h("details.welcome-overview-disclosure", { open: Boolean(ctx.overviewOpen) }, summary);
    overview.addEventListener("toggle", () => {
      if (!overview.isConnected || ctx.overviewOpen === overview.open) return;
      ctx.overviewOpen = overview.open;
      store(OVERVIEW_OPEN_KEY, ctx.overviewOpen);
      if (overview.open) {
        if (ctx.data && ctx.lastKey === filterKeyOf(ctx.filters, workspaceKeyOf(ctx.meta))) {
          renderWelcomeShell(root, ctx);
        } else fetchOverview(root, ctx);
      } else {
        ctx.reqSeq += 1;
        ctx.loading = false;
        renderWelcomeShell(root, ctx);
      }
    });

    shell = {
      header,
      greetingEl,
      greetingText,
      wsBadgeEl,
      wsLabel,
      wsTitle,
      starterGrid,
      startersKey: "",
      summary,
      overview,
      cardEl: null,
    };
    ctx.shell = shell;
    root.replaceChildren(header, starterGrid, overview);
  } else {
    if (shell.greetingText !== greetingText) {
      shell.greetingEl.textContent = greetingText;
      shell.greetingText = greetingText;
    }
    if (shell.wsLabel !== wsLabel || shell.wsTitle !== wsTitle) {
      if (shell.wsBadgeEl) shell.wsBadgeEl.remove();
      shell.wsBadgeEl = wsLabel
        ? h("span.welcome-ws-badge", { title: wsTitle }, icon("folder"), h("span", {}, wsLabel))
        : null;
      if (shell.wsBadgeEl) shell.header.append(shell.wsBadgeEl);
      shell.wsLabel = wsLabel;
      shell.wsTitle = wsTitle;
    }
  }

  if (shell.startersKey !== startersKey) {
    shell.starterGrid.replaceChildren(
      ...(starters || []).map((text) => h("button", {
        type: "button",
        onclick: () => ctx.onSuggest(text, ctx.starters),
      }, text)));
    shell.startersKey = startersKey;
  }

  if (shell.overview.open !== Boolean(ctx.overviewOpen)) {
    shell.overview.open = Boolean(ctx.overviewOpen);
  }

  if (ctx.overviewOpen) {
    const activeTabFocused = Boolean(
      shell.cardEl && shell.cardEl.contains(document.activeElement)
      && document.activeElement?.getAttribute?.("role") === "tab"
    );
    const nextCard = renderCardContent(root, ctx);
    if (shell.cardEl && shell.cardEl.parentElement === shell.overview) {
      // 复用已有 .welcome-card 节点仅替换内部内容，避免切 tab/筛选时重播进场动画。
      shell.cardEl.replaceChildren(...nextCard.childNodes);
    } else {
      shell.cardEl = nextCard;
      shell.overview.replaceChildren(shell.summary, nextCard);
    }
    if (activeTabFocused) {
      shell.cardEl.querySelector(".welcome-tabs button.is-active")?.focus({ preventScroll: true });
    }
  } else if (shell.cardEl) {
    shell.cardEl.remove();
    shell.cardEl = null;
  }
}

async function fetchOverview(root, ctx, { force = false } = {}) {
  const currentWs = workspaceKeyOf(ctx.meta);
  const key = filterKeyOf(ctx.filters, currentWs);
  if (!force) {
    const cached = dataCache.get(key);
    if (cached && performance.now() - cached.at < CACHE_TTL_MS) {
      ctx.data = cached.data;
      ctx.error = "";
      ctx.loading = false;
      ctx.lastKey = key;
      renderWelcomeShell(root, ctx);
      return;
    }
  }
  const seq = ++ctx.reqSeq;
  ctx.loading = true;
  ctx.error = "";
  const bodyEl = $(".welcome-card-body", root);
  if (bodyEl) bodyEl.classList.add("is-loading");
  else renderWelcomeShell(root, ctx);

  try {
    const data = await api.call("usage.overview", {
      workspace: ctx.filters.workspace,
      includeArchived: ctx.filters.includeArchived,
      days: ctx.filters.days,
      currentWorkspace: currentWs,
    });
    dataCache.set(key, { data, at: performance.now() });
    if (seq !== ctx.reqSeq || !root.isConnected) return;
    ctx.data = data;
    ctx.loading = false;
    ctx.error = "";
    ctx.lastKey = key;
    renderWelcomeShell(root, ctx);
  } catch (error) {
    if (seq !== ctx.reqSeq || !root.isConnected) return;
    ctx.loading = false;
    ctx.error = error?.message || String(error);
    renderWelcomeShell(root, ctx);
  }
}

/** 在指定 .welcome 容器中渲染或更新空白会话待机仪表盘。 */
export function renderWelcome(root, { meta, starters, onSuggest }) {
  if (!root || !meta) return;
  mountedRoots.add(root);
  let ctx = containerStates.get(root);
  if (!ctx) {
    ctx = {
      reqSeq: 0,
      overviewOpen: loadOverviewOpen(),
      pinnedDay: null,
      tiersOpen: false,
      loading: false,
      error: "",
      data: null,
      lastKey: "",
      filters: loadFilters(),
      meta,
      starters,
      onSuggest,
    };
    containerStates.set(root, ctx);
  } else {
    ctx.meta = meta;
    ctx.starters = starters;
    ctx.onSuggest = onSuggest;
  }
  const currentWs = workspaceKeyOf(meta);
  const key = filterKeyOf(ctx.filters, currentWs);
  renderWelcomeShell(root, ctx);
  if (ctx.overviewOpen && (!ctx.data || ctx.lastKey !== key)) {
    fetchOverview(root, ctx);
  }
}
