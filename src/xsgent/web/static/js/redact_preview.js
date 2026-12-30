/**
 * 脱敏左右对照预览组件（设计 0047 批次 47-B）。
 *
 * 安全铁律：所有原文、脱敏文本、卡片字段一律通过 textContent 写入，
 * 严禁使用 innerHTML 拼接不受信任文本，彻底杜绝预览 XSS。
 */

import {
  activeHighlightCardId,
  createPreviewState,
  formatCardBadge,
  reducePreviewState,
} from "./redact_preview_state.js";

/**
 * 将脱敏对照预览渲染到指定容器。
 * @param {HTMLElement} container
 * @param {object} previewPayload - POST /api/audit/redact-rules/test 返回体与原始 sample
 */
export function mountRedactPreview(container, previewPayload) {
  if (!container) return { destroy() {} };

  let state = createPreviewState({
    originalText: previewPayload?.originalText || "",
    redactedText: previewPayload?.redacted_text || "",
    segments: previewPayload?.segments || [],
    cards: previewPayload?.cards || [],
    counts: previewPayload?.counts || {},
    revision: previewPayload?.revision || "",
    aliasScope: previewPayload?.alias_scope || "per_export",
    projectCount: previewPayload?.project_count || 0,
  });

  function dispatch(action) {
    state = reducePreviewState(state, action);
    if (action.type === "TOGGLE_GROUP") {
      render();
      return;
    }
    const activeId = activeHighlightCardId(state);
    for (const node of container.querySelectorAll("[data-card-id]")) {
      node.classList.toggle("is-highlighted", !!activeId && node.dataset.cardId === activeId);
      if (node.tagName === "BUTTON") node.setAttribute("aria-pressed", String(state.selectedCardId === node.dataset.cardId));
    }
  }

  function renderPane(paneEl, side) {
    paneEl.replaceChildren();
    const activeId = activeHighlightCardId(state);
    const expanded = new Set(state.expandedGroupIds);

    for (const block of state.blocks) {
      if (block.type === "collapsed") {
        const isOpen = expanded.has(block.id);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "redact-unchanged-toggle";
        btn.dataset.groupId = block.id;
        btn.textContent = isOpen
          ? `收起 ${block.unchangedLines} 行未改动内容 (${block.byteLength} B)`
          : `${block.unchangedLines} 行没有改动 > (${block.byteLength} B)`;
        btn.addEventListener("click", () => dispatch({ type: "TOGGLE_GROUP", groupId: block.id }));
        paneEl.appendChild(btn);

        if (isOpen) {
          const span = document.createElement("span");
          span.className = "redact-span redact-span-literal";
          span.textContent = side === "left" ? block.origText : block.redText;
          paneEl.appendChild(span);
        }
        continue;
      }

      const span = document.createElement("span");
      span.className = `redact-span redact-span-${block.kind}`;
      if (block.cardId) {
        span.dataset.cardId = block.cardId;
        span.tabIndex = 0;
        if (activeId && activeId === block.cardId) {
          span.classList.add("is-highlighted");
        }
        span.addEventListener("click", () => dispatch({ type: "SELECT_CARD", cardId: block.cardId }));
        span.addEventListener("keydown", event => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            dispatch({ type: "SELECT_CARD", cardId: block.cardId });
          }
        });
        span.addEventListener("mouseenter", () => dispatch({ type: "HOVER_CARD", cardId: block.cardId }));
        span.addEventListener("mouseleave", () => dispatch({ type: "HOVER_CARD", cardId: null }));
      }
      span.textContent = side === "left" ? block.origText : block.redText;
      paneEl.appendChild(span);
    }
  }

  function renderCards(cardsEl) {
    cardsEl.replaceChildren();
    const activeId = activeHighlightCardId(state);

    if (!state.cards.length) {
      const empty = document.createElement("div");
      empty.className = "redact-cards-empty";
      empty.textContent = "未命中任何脱敏规则";
      cardsEl.appendChild(empty);
      return;
    }

    for (const card of state.cards) {
      const badge = formatCardBadge(card);
      const item = document.createElement("button");
      item.type = "button";
      item.setAttribute("aria-pressed", String(state.selectedCardId === card.id));
      item.className = `redact-card redact-card-${badge.tone}`;
      item.dataset.cardId = card.id;
      if (activeId && activeId === card.id) {
        item.classList.add("is-highlighted");
      }

      const header = document.createElement("div");
      header.className = "redact-card-header";
      const badgeEl = document.createElement("span");
      badgeEl.className = `redact-badge redact-badge-${badge.tone}`;
      badgeEl.textContent = badge.label;
      const countEl = document.createElement("span");
      countEl.className = "redact-card-count";
      countEl.textContent = `${card.count || 0} 处`;
      header.append(badgeEl, countEl);
      item.appendChild(header);

      const mapping = document.createElement("div");
      mapping.className = "redact-card-mapping";
      if (card.kind === "irreversible") {
        // L1 凭据绝不展示原文、首字符、长度或去重数
        mapping.textContent = card.placeholder || "<REDACTED:secret>";
      } else {
        mapping.textContent = card.alias || "[脱敏替换]";
      }
      item.appendChild(mapping);

      item.addEventListener("click", () => dispatch({ type: "SELECT_CARD", cardId: card.id }));
      item.addEventListener("mouseenter", () => dispatch({ type: "HOVER_CARD", cardId: card.id }));
      item.addEventListener("mouseleave", () => dispatch({ type: "HOVER_CARD", cardId: null }));
      cardsEl.appendChild(item);
    }
  }

  function render() {
    container.replaceChildren();
    const root = document.createElement("div");
    root.className = "redact-preview-root";

    const mainCol = document.createElement("div");
    mainCol.className = "redact-preview-diff";

    const headerRow = document.createElement("div");
    headerRow.className = "redact-preview-headers";
    const leftTitle = document.createElement("div");
    leftTitle.className = "redact-preview-col-title";
    leftTitle.textContent = "输入示例（不可逆内容隐藏）";
    const rightTitle = document.createElement("div");
    rightTitle.className = "redact-preview-col-title";
    rightTitle.textContent = "本次规则试测结果";
    headerRow.append(leftTitle, rightTitle);

    const bodyRow = document.createElement("div");
    bodyRow.className = "redact-preview-columns";
    const leftPre = document.createElement("pre");
    leftPre.className = "redact-preview-pane redact-preview-left";
    const rightPre = document.createElement("pre");
    rightPre.className = "redact-preview-pane redact-preview-right";

    renderPane(leftPre, "left");
    renderPane(rightPre, "right");
    bodyRow.append(leftPre, rightPre);
    mainCol.append(headerRow, bodyRow);

    const sideCol = document.createElement("aside");
    sideCol.className = "redact-preview-cards";
    renderCards(sideCol);

    root.append(mainCol, sideCol);
    container.appendChild(root);
  }

  render();
  return {
    getState: () => state,
    destroy: () => container.replaceChildren(),
  };
}
