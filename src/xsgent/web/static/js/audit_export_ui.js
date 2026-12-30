// Two-stage audit export. UI never receives raw report bytes before explicit download.
import { auditExportReducer, buildExportPayload, createInitialAuditExportState } from "./audit_export_state.js";
import { h, makeDialogDraggable } from "./util.js";
import { mountRedactPreview } from "./redact_preview.js";

async function auditRequest(path, payload, method = "POST") {
  const res = await fetch(path, {
    method, credentials: "same-origin", cache: "no-store",
    ...(method === "GET" ? {} : {
      headers: { "content-type": "application/json" }, body: JSON.stringify(payload),
    }),
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({}));
    throw new Error(error.code === "EXPORT_STALE" ? "范围或词库已变化，请重新筛选、预审" :
      error.code === "REDACT_RULES_CONFLICT" ? "其他客户端已修改词库，请重新读取" :
      error.error || "请求失败");
  }
  return res;
}

export function openAuditExport() {
  if (document.querySelector("dialog.audit-export-dialog")) return;
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  let state = createInitialAuditExportState(tz);
  const today = new Date();
  const date = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
  state = auditExportReducer(state, { type: "SET_FILTER", field: "from", value: date });
  state = auditExportReducer(state, { type: "SET_FILTER", field: "to", value: date });
  const dlg = h("dialog.wide.audit-export-dialog", { "aria-label": "作用域审计导出" });
  const body = h("div.audit-export-body");
  let closed = false;
  let downloading = false;
  let error = "";
  let confirmation = false;
  let rules = null;
  let rulesTerms = "";
  let rulesBusy = false;
  let rulesVisible = false;
  let ruleTestGeneration = 0;
  let ruleTestBusy = false;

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
    if (ruleTestBusy || closed || state.loading || rulesBusy || downloading) return;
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
      // If the user loaded/edited the local rules, test that draft without
      // writing disk. Otherwise the server loads authoritative local rules.
      if (rulesVisible && rules) {
        const current = new Map((rules.keywords || []).map(kw => [kw.term, kw]));
        payload.keywords = [...new Set(rulesTerms.split("\n").map(v => v.trim()).filter(Boolean))]
          .map(term => current.get(term) || { term });
      }
      const data = await (await auditRequest("/api/audit/redact-rules/test", payload)).json();
      if (closed || generation !== ruleTestGeneration) return;
      if (!Array.isArray(data?.segments) || !data.segments.length || typeof data.redacted_text !== "string") {
        throw new Error("invalid preview");
      }
      mountRedactPreview(testOutput, { ...data, originalText: sample });
      testStatus.textContent = "本机试测完成。与正式导出使用独立别名作用域；请另行运行导出预审。";
    } catch {
      if (!closed && generation === ruleTestGeneration) {
        testOutput.replaceChildren();
        testStatus.textContent = "规则试测失败或响应不完整，请检查规则后重试。";
      }
    } finally {
      if (!closed && generation === ruleTestGeneration) {
        ruleTestBusy = false;
        render();
      }
    }
  });
  const testPanel = h("details.audit-export-group", {},
    h("summary", {}, "脱敏规则试测（本机、虚构示例）"),
    h("p.dim", {}, "只使用本次输入文本，不读取会话原文，不修改词库，不生成导出包。不可逆内容在对照中隐藏。"),
    h("label.audit-export-field", {}, "试测文本", testSample),
    testRun, testStatus, testOutput,
  );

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
    if (!closed) render();
  }

  function button(text, onclick, disabled = false) {
    return h("button", { type: "button", onclick, disabled }, text);
  }

  function field(label, type, value, onChange) {
    return h("label.audit-export-field", {}, label,
      h("input", { type, value, onchange: (e) => onChange(e.target.value) }));
  }

  function check(label, checked, onchange, disabled = false) {
    return h("label.audit-export-field", {},
      h("input", { type: "checkbox", checked, onchange, disabled }), label);
  }

  function setFilter(key, value) {
    dispatch({ type: "SET_FILTER", field: key, value });
  }

  async function preview() {
    const id = state.activeRequestId + 1;
    const payload = buildExportPayload({ ...state, preview: null });
    dispatch({ type: "PREVIEW_START", requestId: id });
    try {
      const data = await (await auditRequest("/api/audit/export/preview", payload)).json();
      dispatch({ type: "PREVIEW_SUCCESS", requestId: id, preview: data });
    } catch (err) {
      dispatch({ type: "PREVIEW_ERROR", requestId: id, error: err.message });
    }
  }

  async function preflight() {
    const id = state.activeRequestId + 1;
    const payload = buildExportPayload(state);
    dispatch({ type: "DRY_RUN_START", requestId: id });
    try {
      const data = await (await auditRequest("/api/audit/export/dry-run", payload)).json();
      dispatch({ type: "DRY_RUN_SUCCESS", requestId: id, dryRun: data });
    } catch (err) {
      dispatch({ type: "DRY_RUN_ERROR", requestId: id, error: err.message });
    }
  }

  async function download() {
    if (downloading || !state.dryRun || (state.contentMode === "full_text" && !confirmation)) return;
    const planId = state.dryRun.planId;
    const confirmText = confirmation;
    downloading = true;
    render();
    try {
      const res = await auditRequest("/api/audit/export/bundle", {
        planId, operationId: Array.from(crypto.getRandomValues(new Uint8Array(16)), v => v.toString(16).padStart(2, "0")).join(""), confirmText,
      });
      const blob = await res.blob();
      if (closed) return;
      const url = URL.createObjectURL(blob);
      const anchor = h("a", { href: url, download: "xsgent-audit.zip" });
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      error = "已收到脱敏 ZIP，请在分享前自行检查。";
    } catch (err) {
      error = err.message + "；需重新预审，不自动重试。";
    } finally {
      downloading = false;
      state = { ...state, dryRun: null };
      confirmation = false;
      if (!closed) render();
    }
  }

  async function loadRules() {
    invalidateRuleTest();
    rulesBusy = true;
    render();
    try {
      rules = await (await auditRequest("/api/audit/redact-rules", null, "GET")).json();
      rulesTerms = (rules.keywords || []).map((k) => k.term).join("\n");

      rulesVisible = true;
    } catch (err) { error = err.message; }
    finally { rulesBusy = false; if (!closed) render(); }
  }

  async function saveRules() {
    invalidateRuleTest();
    rulesBusy = true;
    render();
    try {
      const current = new Map((rules.keywords || []).map((kw) => [kw.term, kw]));
      const terms = [...new Set(rulesTerms.split("\n").map((v) => v.trim()).filter(Boolean))];
      rules = await (await auditRequest("/api/audit/redact-rules", {
        expectedRevision: rules.revision, operationId: Array.from(crypto.getRandomValues(new Uint8Array(16)), v => v.toString(16).padStart(2, "0")).join(""),
        default_profile: rules.default_profile, builtins: rules.builtins,
        alias_scope: rules.alias_scope, recipient_scope_id: rules.recipient_scope_id,
        mask_project_titles: rules.mask_project_titles,
        keywords: terms.map((term) => current.get(term) || { term }),
      }, "PUT")).json();

      state = { ...state, preview: null, selectedSessionIds: [], textSessionIds: [], dryRun: null };
      error = "词库已保存；请重新筛选。";
    } catch (err) { error = err.message; }
    finally { rulesBusy = false; if (!closed) render(); }
  }

  function render() {
    const locked = downloading || rulesBusy || ruleTestBusy;
    testSample.disabled = locked;
    testRun.disabled = locked || state.loading;
    const filters = h("fieldset.audit-export-group", { disabled: locked },
      h("legend", {}, "1. 时间窗与筛选（日期含当日）"),
      field("开始日期", "date", state.filters.from, (v) => setFilter("from", v)),
      field("结束日期", "date", state.filters.to, (v) => setFilter("to", v)),
      h("p.dim", {}, `时区：${tz}`),
      field("工作区（精确）", "text", state.filters.workspace, (v) => setFilter("workspace", v)),
      field("模型（精确）", "text", state.filters.model, (v) => setFilter("model", v)),
      check("包含归档会话", state.filters.includeArchived, (e) => setFilter("includeArchived", e.target.checked)),
      check("列出子会话（仍需勾选）", state.filters.includeSubagents, (e) => setFilter("includeSubagents", e.target.checked)),
      button("筛选会话", preview, state.loading || locked),
    );
    const sessions = h("fieldset.audit-export-group", { disabled: locked },
      h("legend", {}, `2. 会话选择（${state.selectedSessionIds.length} 项）`),
      h("div.audit-export-actions", {},
        button("全选当前结果", () => dispatch({ type: "SELECT_ALL_SESSIONS", selected: true }), !state.preview),
        button("取消全选", () => dispatch({ type: "SELECT_ALL_SESSIONS", selected: false }), !state.preview),
      ),
    );
    const listing = h("div.audit-export-list");
    for (const session of state.preview?.sessions || []) {
      const sid = session.session_id;
      const selected = state.selectedSessionIds.includes(sid);
      listing.append(h("div.audit-export-row", {},
        check(session.title || sid, selected, () => dispatch({ type: "TOGGLE_SESSION", sessionId: sid })),
        h("small.dim", {}, `${session.day} · ${session.workspace} · ${session.total_tokens} Tokens`),
        state.contentMode === "full_text" ? check("包含本会话脱敏正文",
          state.textSessionIds.includes(sid), () => dispatch({ type: "TOGGLE_TEXT_SESSION", sessionId: sid }), !selected) : null,
      ));
    }
    sessions.append(listing);
    const content = h("fieldset.audit-export-group", { disabled: locked },
      h("legend", {}, "3. 内容与脱敏"),
      check("允许逐会话选择正文（可识别信息仍可能残留）", state.contentMode === "full_text",
        (e) => dispatch({ type: "SET_CONTENT_MODE", mode: e.target.checked ? "full_text" : "stats_only" })),
      check("包含已知费用估算（可能暴露实际支出，默认不导出）", state.includeCost,
        (e) => dispatch({ type: "SET_INCLUDE_COST", value: e.target.checked })),
      h("label.audit-export-field", {}, "脱敏档位", h("select", {
        value: state.redactProfile, onchange: (e) => dispatch({ type: "SET_REDACT_PROFILE", profile: e.target.value }),
      }, h("option", { value: "strict", selected: state.redactProfile === "strict" }, "严格"),
      h("option", { value: "standard", selected: state.redactProfile === "standard" }, "标准"))),
      h("label.audit-export-field", {}, "临时关键词（一行一词，本次有效）",
        h("textarea", {
          rows: 3, value: state.adhocKeywords.join("\n"),
          onchange: (e) => {
            invalidateRuleTest();
            state = { ...state, adhocKeywords: e.target.value.split("\n").map((v) => v.trim()).filter(Boolean),
              dryRun: null, activeRequestId: state.activeRequestId + 1, loading: false };
            confirmation = false; render();
          },
        })),
      button("运行脱敏预审", preflight, state.loading || locked || !state.selectedSessionIds.length ||
        (state.contentMode === "full_text" && !state.textSessionIds.length)),
    );
    const approval = h("fieldset.audit-export-group", { disabled: locked },
      h("legend", {}, "4. 预审确认与下载"),
      state.dryRun ? h("p", {}, `${state.dryRun.session_count} 会话 · ${state.dryRun.estimated_bytes} 字节 · 命中 ${state.dryRun.redaction?.hits || 0} · 分析用途，非原始备份`) : h("p.dim", {}, "请先预审。"),
      state.dryRun && state.contentMode === "full_text" ? check("我确认下载所选脱敏正文，理解仍可能有敏感信息",
        confirmation, (e) => { confirmation = e.target.checked; render(); }) : null,
      button("确认下载 ZIP", download, locked || !state.dryRun || (state.contentMode === "full_text" && !confirmation)),
    );
    const rulePanel = h("details.audit-export-group", { open: rulesVisible },
      h("summary", {}, "本机敏感词库管理（点击读取才显示原词）"),
      button("读取词库", loadRules, locked || !!state.loading),
      rulesVisible && rules ? h("div", {},
        h("label.audit-export-field", {}, "持久字面词（一行一词）",
          h("textarea", { rows: 5, value: rulesTerms, oninput: (e) => { rulesTerms = e.target.value; invalidateRuleTest(); } })),
        button("保存词库", saveRules, locked),
      ) : null,
    );
    body.replaceChildren(filters, sessions, content, approval, rulePanel, testPanel,
      h("p.audit-export-status", { role: "status" }, downloading ? "正在接收 ZIP…" :
        state.loading ? "正在处理…" : error || state.error || ""));
  }

  const header = h("header", {}, h("strong", {}, "作用域审计导出"), button("关闭", () => dlg.close()));
  dlg.append(header, body);
  makeDialogDraggable(dlg, header);
  dlg.addEventListener("close", () => {
    closed = true;
    invalidateRuleTest();
    testSample.value = "";
    dlg.remove();
  });
  document.body.append(dlg);
  render();
  dlg.showModal();
}
