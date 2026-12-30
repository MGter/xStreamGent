/**
 * Tool Panel「脱敏统计」视图渲染器（设计 0047 批次 47-E）。
 *
 * 全部 DOM 写入仅使用 textContent，绝不展示任何原文、首字符或 L1 秘密去重数。
 */

import { h, icon } from "./util.js";
import { CATEGORY_LABELS, canonicalRedactionCategory } from "./redaction_categories.js";

export function renderPrivacyStatsPanel(container, state) {
  if (!container || !state) return;
  container.replaceChildren();

  const wrap = document.createElement("div");
  wrap.className = "privacy-stats-panel";

  const statusLine = document.createElement("div");
  statusLine.className = "privacy-stats-status";
  const statusText = !state.sessionId
    ? "请先打开会话"
    : state.statusKnown
      ? `最近收到的隐私代理状态：${state.enabled ? "已开启" : "关闭"}`
      : "隐私代理：尚未收到该会话的配置状态（默认关闭）";
  statusLine.appendChild(document.createTextNode(statusText));
  const expBadge = h("span.experimental-badge", {
    title: "实验性功能：开启后可能影响软件性能与 LLM 理解",
  }, icon("flask"), "实验性");
  statusLine.appendChild(expBadge);
  wrap.appendChild(statusLine);
  const expNotice = document.createElement("p");
  expNotice.className = "dim";
  expNotice.textContent = "提示：在线隐私代理为实验性功能，开启后可能会影响软件性能及 LLM 对上下文的理解。";
  wrap.appendChild(expNotice);
  if (typeof state.configuredEnabled === "boolean") {
    const configured = document.createElement("p");
    configured.className = "dim";
    configured.textContent = `保存设置：${state.configuredEnabled ? "开启" : "关闭"}（已在途回合沿用原设置）`;
    wrap.appendChild(configured);
  }
  const scopeNote = document.createElement("p");
  scopeNote.className = "dim";
  scopeNote.textContent = state.saturated
    ? "已达到本页统计上限，以下为部分计数。"
    : "仅统计本页收到的实时事件及服务端近期内存快照；不是完整会话历史，服务重启或缓存截断可能缺失记录。";
  wrap.appendChild(scopeNote);

  const kpiGrid = document.createElement("div");
  kpiGrid.className = "privacy-stats-kpis";
  const kpis = [
    ["已检查请求", String(state.totalRequestsChecked || 0)],
    ["已发送请求", String(state.totalRequestsSent || 0)],
    ["已拦截请求", String(state.totalRequestsBlocked || 0)],
    ["平均检查耗时", state.processingSamples ? `${Number((state.totalProcessingMs / state.processingSamples).toFixed(3))} ms` : "—"],
    ["总脱敏命中", String(state.totalHits || 0)],
    ["Project 脱敏", String(state.projectHits || 0)],
    ["凭据遮盖（不可逆）", String(state.secretHits || 0)],
    ["本地工具还原值", String(state.toolRestoredCount || 0)],
    ["已拦截工具调用", String(state.toolBlockedCount || 0)],
  ];
  for (const [label, val] of kpis) {
    const card = document.createElement("div");
    card.className = "privacy-kpi-card";
    const lEl = document.createElement("div");
    lEl.className = "privacy-kpi-label";
    lEl.textContent = label;
    const vEl = document.createElement("div");
    vEl.className = "privacy-kpi-value";
    vEl.textContent = val;
    card.append(lEl, vEl);
    kpiGrid.appendChild(card);
  }
  wrap.appendChild(kpiGrid);

  const catEntries = Object.entries(state.categoryCounts || {});
  if (catEntries.length) {
    const list = document.createElement("ul");
    list.className = "privacy-stats-categories";
    for (const [cat, count] of catEntries) {
      const canonical = canonicalRedactionCategory(cat);
      if (!canonical || !Number.isSafeInteger(count) || count <= 0) continue;
      const li = document.createElement("li");
      li.textContent = `${CATEGORY_LABELS[canonical].label}: ${count}`;
      list.appendChild(li);
    }
    wrap.appendChild(list);
  }

  container.appendChild(wrap);
}
