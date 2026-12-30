// Dedicated audit export workspace (two-stage dry-run -> download, plus single-session quick export).
import { auditExportReducer, buildExportPayload, createInitialAuditExportState, describeExportProgress } from "./audit_export_state.js";
import { h, icon, makeDialogDraggable } from "./util.js";
import { mountRedactPreview } from "./redact_preview.js";
import { confirmBox } from "./dialogs.js";

const EXPORT_SECTIONS = [
  { key: "model", label: "模型审计", desc: "Token、耗时、工具与模型对比" },
  { key: "harness", label: "内核健康", desc: "运行轨迹与阶段耗时" },
  { key: "user", label: "用户指纹", desc: "建议选择与偏好统计" },
  { key: "rsi", label: "RSI 失败登记", desc: "高频问题聚类与优先级" },
  { key: "execution_trace", label: "执行时间轴（Perfetto）", desc: "可选脱敏离线轨迹，不自动上传" },
];

async function auditRequest(path, payload, method = "POST") {
  const res = await fetch(path, {
    method, credentials: "same-origin", cache: "no-store",
    ...(method === "GET" ? {} : {
      headers: { "content-type": "application/json" }, body: JSON.stringify(payload),
    }),
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({}));
    const failure = new Error(error.code === "EXPORT_STALE" ? "范围或词库已变化，请重新刷新并脱敏" :
      error.code === "REDACT_RULES_CONFLICT" ? "其他客户端已修改词库，请重新读取" :
      error.error || "请求失败");
    failure.status = res.status;
    failure.code = error.code;
    throw failure;
  }
  return res;
}

function formatLocalDate(dateObj) {
  return `${dateObj.getFullYear()}-${String(dateObj.getMonth() + 1).padStart(2, "0")}-${String(dateObj.getDate()).padStart(2, "0")}`;
}

function shiftDays(daysBack) {
  const d = new Date();
  d.setDate(d.getDate() - daysBack);
  return formatLocalDate(d);
}

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function shortWorkspaceLabel(ws) {
  const clean = String(ws || "").replace(/[\\/]+$/, "");
  const parts = clean.split(/[\\/]/).filter(Boolean);
  if (parts.length <= 2) return clean || "未标记工作区";
  return `…/${parts.slice(-2).join("/")}`;
}

function singleExportUrl(sessionId, format = "html", redact = "standard") {
  return `/api/audit/export?session=${encodeURIComponent(sessionId)}&format=${encodeURIComponent(format)}&redact=${encodeURIComponent(redact)}`;
}

/**
 * Create the dedicated Audit Export view (mounted directly inside the Audit panel's "导出" tab
 * or inside a dialog wrapper via openAuditExport).
 */
export function createAuditExportView({ getSessionId = () => "" } = {}) {
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  let state = createInitialAuditExportState(tz);
  const todayStr = formatLocalDate(new Date());
  state = auditExportReducer(state, { type: "SET_FILTER", field: "from", value: todayStr });
  state = auditExportReducer(state, { type: "SET_FILTER", field: "to", value: todayStr });

  const root = h("div.audit-export-view", { "aria-label": "审计导出中心" });
  let disposed = false;
  let activeTab = "export"; // "export" | "archives" | "rules"
  let quickRedact = "standard";
  let quickSessionId = "";
  let downloading = false;
  let error = "";
  let notice = "";
  let confirmation = false;
  let activeProgressId = null;
  let progressTimer = null;
  let exportProgress = null;
  let archiveRows = null;
  let archiveUnavailable = [];
  let archiveBusy = false;
  let archiveMessage = "";
  let archiveError = false;
  let currentJob = false;
  let rules = null;
  let rulesTerms = "";
  let rulesBusy = false;
  let rulesVisible = false;
  let ruleTestGeneration = 0;
  let ruleTestBusy = false;
  let moreFiltersOpen = false;
  let adhocOpen = false;
  // Preserve window-level workspace/model options so picking one still allows switching.
  let windowWorkspaces = {};
  let windowModels = {};

  const testSample = h("textarea", {
    rows: 4,
    maxLength: 8192,
    autocomplete: "off",
    spellcheck: false,
    placeholder: "请输入虚构测试文本，请勿粘贴真实凭据",
    oninput: () => invalidateRuleTest(),
  });
  const testOutput = h("div.audit-redact-preview", { "aria-label": "脱敏试测结果" });
  const testStatus = h("p.dim", { role: "status" });
  const testRun = button("试测脱敏规则", async () => {
    if (ruleTestBusy || disposed || state.loading || rulesBusy || downloading) return;
    const sample = testSample.value;
    if (!sample.trim()) {
      testStatus.textContent = "请先输入测试文本。";
      return;
    }
    invalidateRuleTest();
    const generation = ruleTestGeneration;
    ruleTestBusy = true;
    testStatus.textContent = "正在试测…";
    render();
    try {
      const payload = {
        sample,
        profile: state.redactProfile,
        alias_scope: "per_export",
        adhoc_keywords: state.adhocKeywords,
      };
      if (rulesVisible && rules) {
        const current = new Map((rules.keywords || []).map((kw) => [kw.term, kw]));
        payload.keywords = [...new Set(rulesTerms.split("\n").map((v) => v.trim()).filter(Boolean))]
          .map((term) => current.get(term) || { term });
      }
      const data = await (await auditRequest("/api/audit/redact-rules/test", payload)).json();
      if (disposed || generation !== ruleTestGeneration) return;
      if (!Array.isArray(data?.segments) || !data.segments.length || typeof data.redacted_text !== "string") {
        throw new Error("invalid preview");
      }
      mountRedactPreview(testOutput, { ...data, originalText: sample });
      testStatus.textContent = "本机试测完成。与正式导出使用独立别名作用域；请切回「导出日志」运行检查。";
    } catch {
      if (!disposed && generation === ruleTestGeneration) {
        testOutput.replaceChildren();
        testStatus.textContent = "规则试测失败或响应不完整，请检查规则后重试。";
      }
    } finally {
      if (!disposed && generation === ruleTestGeneration) {
        ruleTestBusy = false;
        render();
      }
    }
  });

  function invalidateRuleTest() {
    ++ruleTestGeneration;
    ruleTestBusy = false;
    testOutput.replaceChildren();
    testStatus.textContent = "";
  }

  function dispatch(action) {
    if (action.type === "SET_REDACT_PROFILE") invalidateRuleTest();
    state = auditExportReducer(state, action);
    confirmation = false;
    error = "";
    notice = "";
    if (!disposed) render();
  }

  function button(text, onclick, disabled = false, cls = "") {
    return h(cls ? `button.${cls}` : "button", { type: "button", onclick, disabled }, text);
  }

  function field(label, type, value, onChange) {
    return h("label.audit-export-field", {}, h("span.audit-export-label", {}, label),
      h("input", { type, value, onchange: (e) => onChange(e.target.value) }));
  }

  function check(label, checked, onchange, disabled = false) {
    return h("label.audit-export-check", {},
      h("input", { type: "checkbox", checked, onchange, disabled }), h("span", {}, label));
  }

  function setFilterAndReload(key, value, { resetFacets = false } = {}) {
    if (resetFacets) {
      windowWorkspaces = {};
      windowModels = {};
      if (state.filters.workspace) state = auditExportReducer(state, { type: "SET_FILTER", field: "workspace", value: "" });
      if (state.filters.model) state = auditExportReducer(state, { type: "SET_FILTER", field: "model", value: "" });
    }
    dispatch({ type: "SET_FILTER", field: key, value });
    void preview();
  }

  function applyDatePreset(preset) {
    const end = preset === "all" ? "" : formatLocalDate(new Date());
    const start = preset === "all" ? "" : preset === 0 ? end : shiftDays(preset);
    windowWorkspaces = {};
    windowModels = {};
    state = auditExportReducer(state, { type: "SET_FILTER", field: "workspace", value: "" });
    state = auditExportReducer(state, { type: "SET_FILTER", field: "model", value: "" });
    state = auditExportReducer(state, { type: "SET_FILTER", field: "from", value: start });
    state = auditExportReducer(state, { type: "SET_FILTER", field: "to", value: end });
    confirmation = false;
    error = "";
    notice = "";
    if (!disposed) render();
    void preview();
  }

  function setContentMode(enabled) {
    const mode = enabled ? "full_text" : "stats_only";
    dispatch({ type: "SET_CONTENT_MODE", mode });
  }

  function redrawProgress() {
    const label = root.querySelector(".audit-export-progress-label");
    const bar = root.querySelector(".audit-export-progress-bar");
    if (!label || !bar || !exportProgress) return;
    const cancel = root.querySelector(".audit-export-cancel");
    if (cancel) {
      cancel.textContent = exportProgress.phase === "cancelling" ? "取消中…" : "取消导出";
      cancel.disabled = ["cancelling", "committing"].includes(exportProgress.phase);
    }
    const view = describeExportProgress(exportProgress);
    if (label.textContent !== view.text) label.textContent = view.text;
    if (view.determinate) {
      bar.max = view.total;
      bar.value = view.processed;
    } else {
      bar.removeAttribute("value");
    }
  }

  function stopProgress(progressId) {
    if (activeProgressId !== progressId) return;
    activeProgressId = null;
    if (progressTimer !== null) clearTimeout(progressTimer);
    progressTimer = null;
    exportProgress = null;
  }

  const EXPORT_JOB_KEY = "xsgent.audit.active-export-job";

  function savedJob() {
    try {
      const id = localStorage.getItem(EXPORT_JOB_KEY);
      return /^[0-9a-f]{32}$/.test(id || "") ? id : null;
    } catch { return null; }
  }

  function saveJob(id) {
    try { localStorage.setItem(EXPORT_JOB_KEY, id); } catch { /* private mode */ }
  }

  function forgetJob(id) {
    try {
      if (savedJob() === id) localStorage.removeItem(EXPORT_JOB_KEY);
    } catch { /* private mode */ }
  }

  function finishJob(progressId, result) {
    if (activeProgressId !== progressId) return;
    stopProgress(progressId);
    currentJob = false;
    confirmation = false;
    if (result.state === "ready" && result.result?.archiveId) {
      state = { ...state, loading: false, error: null,
        contentMode: result.result.content_mode, dryRun: result.result };
      notice = "脱敏完成，ZIP 已保存到导出记录。";
      error = "";
    } else {
      forgetJob(progressId);
      state = { ...state, loading: false, dryRun: null, error: null };
      error = result.error || "上次导出未完成，请刷新列表后重新开始。";
      notice = "";
    }
    if (!disposed) {
      render();
      if (activeTab === "archives" && result.state === "ready") void loadArchives();
    }
  }

  function startProgress(total = 0, { background = false, resumeId = null } = {}) {
    stopProgress(activeProgressId);
    const progressId = resumeId || Array.from(crypto.getRandomValues(new Uint8Array(16)),
      (v) => v.toString(16).padStart(2, "0")).join("");
    activeProgressId = progressId;
    currentJob = background;
    if (background) saveJob(progressId);
    exportProgress = { phase: "starting", processed: 0, total };
    let missing = 0;
    async function poll() {
      if (disposed || activeProgressId !== progressId) return;
      try {
        const data = await (await auditRequest("/api/audit/export/progress", { progressId })).json();
        if (disposed || activeProgressId !== progressId || data.progressId !== progressId) return;
        missing = 0;
        if (background && ["ready", "failed", "cancelled"].includes(data.state)) {
          finishJob(progressId, data);
          return;
        }
        exportProgress = data.state === "cancelling" ? { ...data, phase: "cancelling" } : data;
        // Update the native progress element without recreating the list or
        // stealing focus/scroll position from a user reading the footer.
        redrawProgress();
      } catch (err) {
        if (disposed || activeProgressId !== progressId || !background) return;
        if (err.status === 404 && ++missing >= 5) {
          finishJob(progressId, { state: "failed",
            error: "上次导出任务不存在或服务已重启。已完成的 ZIP 仍可在导出记录中下载；未完成请重新导出。" });
          return;
        }
        if (!err.status) {
          exportProgress = { phase: "reconnecting", processed: 0, total: 0 };
          redrawProgress();
        }
      } finally {
        if (!disposed && activeProgressId === progressId) {
          progressTimer = setTimeout(poll, 400);
        }
      }
    }
    void poll();
    return progressId;
  }

  async function preview() {
    if (disposed) return;
    const id = (state.previewRequestId ?? state.activeRequestId) + 1;
    const payload = buildExportPayload({ ...state, preview: null });
    const unfilteredWs = !state.filters.workspace;
    const unfilteredModel = !state.filters.model;
    const progressId = startProgress();
    dispatch({ type: "PREVIEW_START", requestId: id });
    try {
      const data = await (await auditRequest("/api/audit/export/preview", { ...payload, progressId })).json();
      if (disposed || id !== (state.previewRequestId ?? state.activeRequestId)) return;
      const counts = data?.hierarchy_counts || {};
      if (unfilteredWs && counts.by_workspace && typeof counts.by_workspace === "object") {
        windowWorkspaces = { ...counts.by_workspace };
      } else if (counts.by_workspace) {
        windowWorkspaces = { ...windowWorkspaces, ...counts.by_workspace };
      }
      if (unfilteredModel && counts.by_model && typeof counts.by_model === "object") {
        windowModels = { ...counts.by_model };
      } else if (counts.by_model) {
        windowModels = { ...windowModels, ...counts.by_model };
      }
      stopProgress(progressId);
      dispatch({ type: "PREVIEW_SUCCESS", requestId: id, preview: data });
    } catch (err) {
      if (disposed || id !== (state.previewRequestId ?? state.activeRequestId)) return;
      stopProgress(progressId);
      dispatch({ type: "PREVIEW_ERROR", requestId: id, error: err.message });
    } finally {
      stopProgress(progressId);
    }
  }

  async function preflight() {
    const id = state.activeRequestId + 1;
    const payload = buildExportPayload(state);
    const progressId = startProgress(state.selectedSessionIds.length, { background: true });
    dispatch({ type: "DRY_RUN_START", requestId: id });
    try {
      await auditRequest("/api/audit/export/job", { ...payload, progressId });
      // The worker now lives independently of the browser. Polling is the
      // authoritative completion path, including after a reload.
    } catch (err) {
      if (disposed || activeProgressId !== progressId) return;
      if (err.status) finishJob(progressId, { state: "failed", error: err.message });
      // Transport failure may mean the job was accepted before disconnect.
      // Keep the persisted capability and reconnect instead of resubmitting.
    }
  }

  async function cancelExport() {
    if (!activeProgressId || !currentJob) return;
    try {
      await auditRequest("/api/audit/export/cancel", { progressId: activeProgressId });
      exportProgress = { phase: "cancelling", total: 0, processed: 0 };
      redrawProgress();
    } catch (err) {
      error = err.message;
      render();
    }
  }

  async function saveZip(response) {
    const blob = await response.blob();
    if (disposed) return;
    const url = URL.createObjectURL(blob);
    const anchor = h("a", { href: url, download: "xsgent-audit.zip" });
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function download() {
    if (disposed || downloading || state.loading || !state.dryRun || (state.contentMode === "full_text" && !confirmation)) return;
    const archiveId = state.dryRun.archiveId;
    const planId = state.dryRun.planId;
    const confirmText = confirmation;
    downloading = true;
    error = "";
    notice = "";
    render();
    try {
      const res = archiveId
        ? await auditRequest("/api/audit/export/archive/download", { archiveId, confirmText })
        : await auditRequest("/api/audit/export/bundle", { planId,
          operationId: Array.from(crypto.getRandomValues(new Uint8Array(16)), (v) => v.toString(16).padStart(2, "0")).join(""),
          confirmText });
      await saveZip(res);
      if (archiveId) forgetJob(archiveId);
      notice = archiveId ? "下载完成。ZIP 仍在导出记录中，可重复下载或手动删除。" :
        "已收到脱敏 ZIP，请在分享前自行检查。";
    } catch (err) {
      error = archiveId ? err.message : `${err.message}；请重新开始脱敏，不自动重试。`;
    } finally {
      downloading = false;
      if (!archiveId) state = { ...state, dryRun: null };
      confirmation = false;
      if (!disposed) render();
    }
  }

  async function loadArchives() {
    archiveBusy = true;
    archiveMessage = "";
    archiveError = false;
    render();
    try {
      const data = await (await auditRequest("/api/audit/export/archives", {})).json();
      archiveRows = Array.isArray(data.archives) ? data.archives : [];
      archiveUnavailable = Array.isArray(data.unavailable) ? data.unavailable : [];
    } catch (err) {
      archiveMessage = err.message;
      archiveError = true;
    } finally {
      archiveBusy = false;
      if (!disposed) render();
    }
  }

  async function downloadArchive(row) {
    if (archiveBusy || !await confirmBox(
      row.content_mode === "full_text"
        ? "档案含脱敏正文，使用生成时的规则，仍可能存在敏感信息。确认下载？"
        : "这是按生成时规则脱敏的旧档案，确认下载？",
      "确认下载", { danger: false, title: "下载导出档案" },
    ) || disposed || archiveBusy) return;
    archiveBusy = true;
    archiveError = false;
    archiveMessage = "正在校验并下载档案…";
    render();
    try {
      await saveZip(await auditRequest("/api/audit/export/archive/download", {
        archiveId: row.archiveId, confirmText: true, confirmOldRules: true,
      }));
      archiveMessage = "下载完成，档案仍保留在本机。";
    } catch (err) {
      archiveMessage = err.message;
      archiveError = true;
    } finally {
      archiveBusy = false;
      if (!disposed) render();
    }
  }

  async function deleteArchive(row) {
    if (archiveBusy || !await confirmBox(row.status === "unreadable"
      ? "删除此不可读取的导出档案？此操作不可撤销，不会删除原始会话。"
      : `删除此导出档案（${formatBytes(row.size_bytes)}）？此操作不可撤销，不会删除原始会话。`, "确认删除", { title: "删除导出档案" }) || disposed || archiveBusy) return;
    archiveBusy = true;
    archiveError = false;
    archiveMessage = "";
    render();
    try {
      await auditRequest("/api/audit/export/archive/delete", {
        archiveId: row.archiveId, confirmDelete: true,
      });
      archiveRows = (archiveRows || []).filter((item) => item.archiveId !== row.archiveId);
      archiveUnavailable = archiveUnavailable.filter((item) => item.archiveId !== row.archiveId);
      forgetJob(row.archiveId);
      if (state.dryRun?.archiveId === row.archiveId) state = { ...state, dryRun: null };
      archiveMessage = "已删除该导出档案，原始会话未受影响。";
    } catch (err) {
      archiveMessage = err.message;
      archiveError = true;
    } finally {
      archiveBusy = false;
      if (!disposed) render();
    }
  }

  async function loadRules() {
    invalidateRuleTest();
    rulesBusy = true;
    error = "";
    notice = "";
    render();
    try {
      rules = await (await auditRequest("/api/audit/redact-rules", null, "GET")).json();
      rulesTerms = (rules.keywords || []).map((k) => k.term).join("\n");
      rulesVisible = true;
    } catch (err) { error = err.message; }
    finally { rulesBusy = false; if (!disposed) render(); }
  }

  async function saveRules() {
    invalidateRuleTest();
    rulesBusy = true;
    error = "";
    notice = "";
    render();
    try {
      const current = new Map((rules.keywords || []).map((kw) => [kw.term, kw]));
      const terms = [...new Set(rulesTerms.split("\n").map((v) => v.trim()).filter(Boolean))];
      rules = await (await auditRequest("/api/audit/redact-rules", {
        expectedRevision: rules.revision,
        operationId: Array.from(crypto.getRandomValues(new Uint8Array(16)), (v) => v.toString(16).padStart(2, "0")).join(""),
        default_profile: rules.default_profile,
        builtins: rules.builtins,
        alias_scope: rules.alias_scope,
        recipient_scope_id: rules.recipient_scope_id,
        mask_project_titles: rules.mask_project_titles,
        keywords: terms.map((term) => current.get(term) || { term }),
      }, "PUT")).json();

      state = { ...state, preview: null, selectedSessionIds: [], textSessionIds: [], dryRun: null };
      notice = "词库已保存，已自动刷新会话列表。";
      void preview();
    } catch (err) { error = err.message; }
    finally { rulesBusy = false; if (!disposed) render(); }
  }

  function buildOptionSelect(label, value, countsMap, allLabel, formatLabel, onChange) {
    const entries = Object.entries(countsMap || {}).sort((a, b) => (b[1] - a[1]) || a[0].localeCompare(b[0]));
    if (value && !Object.hasOwn(countsMap || {}, value)) {
      entries.unshift([value, 0]);
    }
    const sel = h(
      "select.audit-export-select",
      { "aria-label": label, onchange: (e) => onChange(e.target.value) },
      h("option", { value: "" }, allLabel),
      ...entries.map(([key, count]) =>
        h(
          "option",
          { value: key, title: key },
          count > 0 ? `${formatLabel(key)}（${count}）` : formatLabel(key)
        )
      )
    );
    sel.value = value || "";
    return h("label.audit-export-field", {}, h("span.audit-export-label", {}, label), sel);
  }

  function renderQuickCurrentCard() {
    const sid = String(getSessionId() || "").trim();
    quickSessionId = sid;
    if (!sid) return null;
    const redactSel = h(
      "select.audit-select",
      {
        title: "当前会话快捷导出脱敏档位",
        onchange: (e) => { quickRedact = e.target.value; render(); },
      },
      h("option", { value: "standard" }, "标准脱敏"),
      h("option", { value: "strict" }, "严格脱敏")
    );
    redactSel.value = quickRedact;
    return h("section.audit-card.audit-export-quick", {},
      h("div.audit-sec-head", {},
        h("h4", {}, "当前会话快捷导出"),
        redactSel,
      ),
      h("p.dim", {}, "独立单会话报告；不受下方所选模块、费用和正文开关约束。对外分享建议使用下方作用域脱敏 ZIP。"),
      h("div.audit-downloads", {},
        ...[["html", "HTML 图表"], ["md", "Markdown"], ["json", "JSON"], ["bundle", "统计包"]].map(([fmt, label]) =>
          h("a.button.audit-dl", { href: singleExportUrl(sid, fmt, quickRedact), download: "" }, icon("download"), label)
        )
      ),
    );
  }

  function renderExportTab(locked) {
    const todayNow = formatLocalDate(new Date());
    const preset7 = shiftDays(6);
    const preset30 = shiftDays(29);
    const isToday = state.filters.from === todayNow && state.filters.to === todayNow;
    const is7d = state.filters.from === preset7 && state.filters.to === todayNow;
    const is30d = state.filters.from === preset30 && state.filters.to === todayNow;
    const isAll = !state.filters.from && !state.filters.to;

    const filterSection = h("fieldset.audit-export-group", { disabled: locked || Boolean(state.loading) },
      h("legend", {}, "1. 选择时间与会话"),
      h("div.audit-export-presets", {},
        button("今天", () => applyDatePreset(0), state.loading || locked, isToday ? "audit-export-chip active" : "audit-export-chip"),
        button("近 7 天", () => applyDatePreset(6), state.loading || locked, is7d ? "audit-export-chip active" : "audit-export-chip"),
        button("近 30 天", () => applyDatePreset(29), state.loading || locked, is30d ? "audit-export-chip active" : "audit-export-chip"),
        button("全部", () => applyDatePreset("all"), state.loading || locked, isAll ? "audit-export-chip active" : "audit-export-chip"),
        h("span.spacer"),
        button("刷新列表", () => void preview(), state.loading || locked, "audit-export-chip"),
      ),
      h("div.audit-export-filter-grid", {},
        field("开始日期", "date", state.filters.from, (v) => setFilterAndReload("from", v, { resetFacets: true })),
        field("结束日期", "date", state.filters.to, (v) => setFilterAndReload("to", v, { resetFacets: true })),
        buildOptionSelect("工作区", state.filters.workspace, windowWorkspaces, "全部工作区", shortWorkspaceLabel, (v) => setFilterAndReload("workspace", v)),
        buildOptionSelect("模型", state.filters.model, windowModels, "全部模型", (m) => m, (v) => setFilterAndReload("model", v)),
      ),
      h("details.audit-export-subdetails", {
        open: moreFiltersOpen,
        ontoggle: (e) => { moreFiltersOpen = e.currentTarget.open; },
      },
        h("summary", {}, `更多筛选（时区：${tz}）`),
        h("div.audit-export-actions", {},
          check("包含归档会话", state.filters.includeArchived, (e) => setFilterAndReload("includeArchived", e.target.checked, { resetFacets: true })),
          check("列出子会话（仍需勾选）", state.filters.includeSubagents, (e) => setFilterAndReload("includeSubagents", e.target.checked, { resetFacets: true })),
        ),
      ),
    );

    const matchedSessions = state.preview?.sessions || [];
    const skippedCount = Number(state.preview?.skipped_count || 0);
    const previewTruncated = Boolean(state.preview?.truncated);
    const previewSummaryParts = [`共找到 ${matchedSessions.length} 个会话，已选 ${state.selectedSessionIds.length} 个`];
    if (state.contentMode === "full_text") {
      previewSummaryParts.push(`已选正文 ${state.textSessionIds.length}/${state.selectedSessionIds.length} 个`);
    }
    if (previewTruncated) previewSummaryParts.push("仅显示最近部分，可缩小时间范围");
    if (skippedCount > 0) previewSummaryParts.push(`已跳过 ${skippedCount} 个暂不可安全读取的会话`);
    const canSelectAllText = state.contentMode === "full_text" &&
      state.selectedSessionIds.length > 0 &&
      state.textSessionIds.length < state.selectedSessionIds.length;
    const canClearAllText = state.contentMode === "full_text" && state.textSessionIds.length > 0;
    const sessionHeader = h("div.audit-export-list-head", {},
      h("span.dim", {}, state.loading === "preview"
        ? "正在加载会话…"
        : state.preview
          ? previewSummaryParts.join(" · ")
          : state.error
            ? `加载失败：${state.error}`
            : "尚未加载会话列表"),
      h("div.audit-export-actions", {},
        button("全选当前结果", () => dispatch({ type: "SELECT_ALL_SESSIONS", selected: true }), !state.preview || !matchedSessions.length),
        button("取消全选", () => dispatch({ type: "SELECT_ALL_SESSIONS", selected: false }), !state.preview || !state.selectedSessionIds.length),
        state.contentMode === "full_text"
          ? button("全选已选正文", () => dispatch({ type: "SELECT_ALL_TEXT_SESSIONS", selected: true }), !canSelectAllText)
          : null,
        state.contentMode === "full_text"
          ? button("取消正文勾选", () => dispatch({ type: "SELECT_ALL_TEXT_SESSIONS", selected: false }), !canClearAllText)
          : null,
      ),
    );
    const listing = h("div.audit-export-list");
    if (state.loading === "preview" && !matchedSessions.length) {
      listing.append(h("div.dim.audit-export-empty", {}, "正在读取该时间范围内的会话…"));
    } else if (!state.preview) {
      listing.append(h("div.dim.audit-export-empty", {}, state.error
        ? `会话列表加载失败（${state.error}），请缩小时间范围或点击「刷新列表」重试。`
        : "点击「刷新列表」加载该时间范围内的会话。"));
    } else if (!matchedSessions.length) {
      listing.append(h("div.dim.audit-export-empty", {}, "当前筛选条件下没有会话，可点击上方「近 7 天」或「全部」。"));
    } else {
      for (const session of matchedSessions) {
        const sid = session.session_id;
        const selected = state.selectedSessionIds.includes(sid);
        listing.append(h("div.audit-export-row", {},
          check(session.title || sid, selected, () => dispatch({ type: "TOGGLE_SESSION", sessionId: sid })),
          h("small.dim", {}, `${session.day} · ${shortWorkspaceLabel(session.workspace)} · ${session.model || "未知模型"} · ${Number(session.total_tokens || 0).toLocaleString()} Tokens`),
          state.contentMode === "full_text" ? check("包含本会话脱敏正文",
            state.textSessionIds.includes(sid), () => dispatch({ type: "TOGGLE_TEXT_SESSION", sessionId: sid }), !selected) : null,
        ));
      }
    }
    filterSection.append(sessionHeader, listing);

    const activeSections = Array.isArray(state.includeSections) ? state.includeSections : EXPORT_SECTIONS.filter((s) => s.key !== "execution_trace").map((s) => s.key);
    const contentSection = h("fieldset.audit-export-group", { disabled: locked || Boolean(state.loading) },
      h("legend", {}, "2. 选择导出内容（时间轴默认关闭）"),
      h("div.audit-export-sections-grid", {},
        ...EXPORT_SECTIONS.map((sec) => {
          const checked = activeSections.includes(sec.key);
          return h("label.audit-export-sec-card" + (checked ? ".active" : ""), {},
            h("input", {
              type: "checkbox",
              checked,
              onchange: () => dispatch({ type: "TOGGLE_SECTION", section: sec.key }),
            }),
            h("div", {},
              h("strong", {}, sec.label),
              h("div.dim", {}, sec.desc),
            ),
          );
        })
      ),
      h("div.audit-export-extras", {},
        check("包含脱敏对话正文（须显式勾选会话正文，可识别信息仍可能残留）", state.contentMode === "full_text",
          (e) => setContentMode(e.target.checked)),
        state.contentMode === "full_text"
          ? h("div.audit-export-actions", {},
              button(`全选已选会话正文（${state.selectedSessionIds.length}）`, () => dispatch({ type: "SELECT_ALL_TEXT_SESSIONS", selected: true }), !canSelectAllText, "audit-export-chip"),
              button("清空正文勾选", () => dispatch({ type: "SELECT_ALL_TEXT_SESSIONS", selected: false }), !canClearAllText, "audit-export-chip"),
              h("span.dim", {}, `已选正文 ${state.textSessionIds.length}/${state.selectedSessionIds.length}`),
            )
          : null,
        check("包含已知费用估算（可能暴露实际支出，默认不导出）", state.includeCost,
          (e) => dispatch({ type: "SET_INCLUDE_COST", value: e.target.checked })),
      ),
      h("div.audit-export-filter-grid", {},
        h("label.audit-export-field", {}, h("span.audit-export-label", {}, "脱敏档位"), h("select.audit-export-select", {
          value: state.redactProfile, onchange: (e) => dispatch({ type: "SET_REDACT_PROFILE", profile: e.target.value }),
        }, h("option", { value: "strict", selected: state.redactProfile === "strict" }, "严格（对外分享仍须检查）"),
        h("option", { value: "standard", selected: state.redactProfile === "standard" }, "标准"))),
      ),
      h("details.audit-export-subdetails", {
        open: adhocOpen || state.adhocKeywords.length > 0,
        ontoggle: (e) => { adhocOpen = e.currentTarget.open; },
      },
        h("summary", {}, `本次额外脱敏词（${state.adhocKeywords.length} 项，仅本次有效）`),
        h("label.audit-export-field", {}, h("span.audit-export-label", {}, "一行一词"),
          h("textarea", {
            rows: 3, value: state.adhocKeywords.join("\n"),
            placeholder: "例如客户名、内部代号（仅本次导出生效）",
            onchange: (e) => {
              invalidateRuleTest();
              state = {
                ...state,
                adhocKeywords: e.target.value.split("\n").map((v) => v.trim()).filter(Boolean),
                dryRun: null,
                activeRequestId: state.activeRequestId + 1,
                loading: state.loading === "preview" ? "preview" : false,
              };
              confirmation = false;
              render();
            },
          })),
      ),
    );

    const canPreflight = !state.loading && !locked && state.selectedSessionIds.length > 0 &&
      activeSections.length > 0 &&
      (state.contentMode !== "full_text" || state.textSessionIds.length > 0);
    const canDownload = !state.loading && !locked && Boolean(state.dryRun) &&
      (state.contentMode !== "full_text" || confirmation);

    let hint = "";
    if (!state.selectedSessionIds.length) {
      hint = "请先在上方勾选至少 1 个会话";
    } else if (!activeSections.length) {
      hint = "请至少保留 1 个审计模块";
    } else if (state.contentMode === "full_text" && !state.textSessionIds.length) {
      hint = "已开启正文导出，请至少勾选 1 个会话的「包含本会话脱敏正文」";
    } else if (!state.dryRun) {
      hint = "点击「开始脱敏」，完成后可下载 ZIP。";
    } else if (state.contentMode === "full_text" && !confirmation) {
      hint = "请先确认正文下载风险。";
    }

    const footerStatus = error || state.error || notice || "";
    const isWorking = state.loading || downloading;
    const progressView = exportProgress ? describeExportProgress(exportProgress) :
      { text: downloading ? "正在下载 ZIP…" : "正在准备…", determinate: false };
    const footer = h("div.audit-export-footer", {},
      h("strong.audit-export-footer-title", {}, "3. 脱敏并下载"),
      skippedCount > 0
        ? h("p.audit-export-status.error", { role: "status" },
            `有 ${skippedCount} 个会话暂不可安全读取，未加入本次列表；修复日志或结束正在写入的会话后可刷新重试。`)
        : null,
      footerStatus
        ? h("p.audit-export-status" + (error || state.error ? ".error" : ""), { role: "status" }, footerStatus)
        : null,
      isWorking ? h("div.audit-export-progress", {},
        h("span.audit-export-progress-label", { role: "status", "aria-live": "polite" }, progressView.text),
        h("progress.audit-export-progress-bar", {
          "aria-label": "导出进度",
          max: progressView.determinate ? progressView.total : 1,
          value: progressView.determinate ? progressView.processed : null,
        }),
      ) : null,
      state.dryRun
        ? h("div.audit-export-summary", {},
            `脱敏完成：${state.dryRun.session_count} 个会话 · ZIP ${formatBytes(state.dryRun.estimated_bytes)} · 脱敏命中 ${state.dryRun.redaction?.hits || 0} 处 · 仅供分析`)
        : (hint && !isWorking ? h("div.dim.audit-export-hint", {}, hint) : null),
      state.dryRun && state.contentMode === "full_text"
        ? check("我确认下载所选脱敏正文，理解仍可能有敏感信息",
            confirmation, (e) => { confirmation = e.target.checked; render(); })
        : null,
      h("div.audit-export-footer-actions", {},
        button(state.loading === "dry_run" ? "脱敏中…" : "开始脱敏", preflight, !canPreflight),
        button(downloading ? "下载中…" : "下载 ZIP", download, !canDownload, "primary"),
        currentJob && state.loading === "dry_run"
          ? button(exportProgress?.phase === "cancelling" ? "取消中…" : "取消导出", cancelExport,
              exportProgress?.phase === "cancelling" || exportProgress?.phase === "committing", "audit-export-cancel")
          : null,
      ),
    );

    const quickCard = renderQuickCurrentCard();
    return [...(quickCard ? [quickCard] : []), filterSection, contentSection, footer];
  }

  function renderArchivesTab() {
    const rows = archiveRows || [];
    const total = rows.reduce((sum, row) => sum + Number(row.size_bytes || 0), 0);
    return [
      h("div.audit-export-footer", {},
        h("strong.audit-export-footer-title", {}, "已完成的导出档案"),
        h("div.dim", {}, `${rows.length} 个档案 · 共 ${formatBytes(total)}，不会自动删除。`),
        h("div.audit-export-actions", {},
          button(archiveBusy ? "处理中…" : "刷新记录", loadArchives, archiveBusy)),
        archiveUnavailable.length ? h("p.audit-export-status.error", { role: "status" },
          `另有 ${archiveUnavailable.length} 个不可读取档案，已保留，未自动删除。`) : null,
        ...archiveUnavailable.map((row) => h("div.audit-export-row", {},
          h("strong", {}, `不可读取的档案 · ${row.archiveId.slice(0, 8)}`),
          button("删除不可读档案", () => deleteArchive(row), archiveBusy, "danger"),
        )),
        archiveMessage ? h("p.audit-export-status" + (archiveError ? ".error" : ""), { role: "status" }, archiveMessage) : null,
        ...rows.map((row) => h("div.audit-export-row", {},
          h("strong", {}, `脱敏 ZIP · ${row.session_count} 个会话`),
          h("span.dim", {}, `${formatLocalDate(new Date(row.createdAt))} ${new Date(row.createdAt).toLocaleTimeString()} · ${formatBytes(row.size_bytes)} · ${row.content_mode === "full_text" ? "含正文" : "仅统计"} · ${row.redact_profile === "strict" ? "严格" : "标准"}`),
          h("div.audit-export-actions", {},
            button("下载档案", () => downloadArchive(row), archiveBusy),
            button("删除档案", () => deleteArchive(row), archiveBusy, "danger")),
        )),
        !rows.length && !archiveBusy ? h("p.dim", {}, "暂无导出记录。") : null,
      ),
    ];
  }

  function renderRulesTab(locked) {
    const ruleSection = h("fieldset.audit-export-group", { disabled: locked },
      h("legend", {}, "本机敏感词库管理（点击读取才显示原词）"),
      h("p.dim", {}, "保存后的永久屏蔽词会自动应用于每次日志导出；修改后会重新刷新会话列表。"),
      h("div.audit-export-actions", {},
        button(rulesVisible ? "重新读取词库" : "读取词库", loadRules, locked || Boolean(state.loading)),
        rulesVisible && rules ? button("保存词库", saveRules, locked, "primary") : null,
      ),
      rulesVisible && rules ? h("div", {},
        h("label.audit-export-field", {}, h("span.audit-export-label", {}, "永久屏蔽词（一行一词）"),
          h("textarea", {
            rows: 5,
            value: rulesTerms,
            oninput: (e) => { rulesTerms = e.target.value; invalidateRuleTest(); },
          })),
      ) : null,
    );

    const testSection = h("fieldset.audit-export-group", { disabled: locked },
      h("legend", {}, "脱敏规则试测（本机、虚构示例）"),
      h("p.dim", {}, "只使用本次输入文本，不读取会话原文，不修改词库，不生成导出包。不可逆内容在对照中隐藏。"),
      h("label.audit-export-field", {}, h("span.audit-export-label", {}, "试测文本"), testSample),
      h("div.audit-export-actions", {}, testRun),
      testStatus,
      testOutput,
    );

    return [ruleSection, testSection];
  }

  function render() {
    const locked = downloading || rulesBusy || ruleTestBusy;
    testSample.disabled = locked;
    testRun.disabled = locked || Boolean(state.loading);

    const tabs = h("div.audit-export-tabs", {},
      h("div.segments", {},
        h("button" + (activeTab === "export" ? ".active" : ""), {
          type: "button", "aria-pressed": String(activeTab === "export"),
          onclick: () => { activeTab = "export"; render(); },
        }, "导出日志"),
        h("button" + (activeTab === "archives" ? ".active" : ""), {
          type: "button", "aria-pressed": String(activeTab === "archives"),
          onclick: () => { activeTab = "archives"; render(); void loadArchives(); },
        }, "导出记录"),
        h("button" + (activeTab === "rules" ? ".active" : ""), {
          type: "button", "aria-pressed": String(activeTab === "rules"),
          onclick: () => { activeTab = "rules"; render(); },
        }, "敏感词库与试测"),
      ),
    );

    const statusText = downloading
      ? "正在接收脱敏 ZIP…"
      : state.loading === "dry_run"
        ? "脱敏中…"
        : state.loading === "preview"
          ? "正在加载会话列表…"
          : error || state.error || notice || "";
    const statusCls = (error || state.error) ? "audit-export-status error" : "audit-export-status";
    const statusBanner = activeTab === "rules" && statusText
      ? h(`p.${statusCls}`, { role: "status" }, statusText) : null;

    const prevList = root.querySelector(".audit-export-list");
    const prevScrollTop = prevList ? prevList.scrollTop : 0;
    const nodes = activeTab === "export" ? renderExportTab(locked) : activeTab === "archives" ? renderArchivesTab() : renderRulesTab(locked);
    root.replaceChildren(...[tabs, statusBanner, ...nodes].filter(Boolean));
    const nextList = root.querySelector(".audit-export-list");
    if (nextList && prevScrollTop > 0) nextList.scrollTop = prevScrollTop;
  }

  const resumeJobId = savedJob();
  if (resumeJobId) {
    state = { ...state, loading: "dry_run" };
    startProgress(0, { background: true, resumeId: resumeJobId });
    render();
  } else {
    render();
    void preview();
  }

  return {
    el: root,
    // A different current chat updates only the independent quick export card;
    // unsolicited audit refreshes must not clear the scoped selection/preflight.
    refresh: () => {
      if (!disposed && activeTab === "export" && String(getSessionId() || "").trim() !== quickSessionId) render();
    },
    dispose: () => {
      disposed = true;
      stopProgress(activeProgressId);
      invalidateRuleTest();
      testSample.value = "";
    },
  };
}

export function openAuditExport(opts = {}) {
  if (document.querySelector("dialog.audit-export-dialog")) return;
  const dlg = h("dialog.wide.audit-export-dialog", { "aria-label": "导出脱敏日志包" });
  const view = createAuditExportView(opts);
  const header = h("header", {}, h("strong", {}, "导出脱敏日志包"), h("button", { type: "button", onclick: () => dlg.close() }, "关闭"));
  dlg.append(header, view.el);
  makeDialogDraggable(dlg, header);
  dlg.addEventListener("close", () => {
    view.dispose();
    dlg.remove();
  });
  document.body.append(dlg);
  dlg.showModal();
}
