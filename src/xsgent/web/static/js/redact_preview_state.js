/**
 * 脱敏对照预览纯状态与 Diff 归并模块（设计 0047 批次 47-B）。
 *
 * 零 DOM 依赖，支持 Node 原生单元测试与浏览器 ESM 共用：
 * - 左右对照分段对齐（这台电脑上的 vs 厂商看到的样子）；
 * - 长未改动段折叠与展开；
 * - 左侧原文 / 右侧脱敏 / 卡片三向联动高亮；
 * - Project 标签与 L1 凭据不可逆标签格式化（绝不拼装 HTML）。
 */

const CATEGORY_LABELS = Object.freeze({
  project: { label: "Project", tone: "project" },
  custom_term: { label: "你的词", tone: "term" },
  custom_regex: { label: "自定义规则", tone: "term" },
  workspace: { label: "工作区", tone: "path" },
  home_user: { label: "用户名", tone: "path" },
  unc_path: { label: "网络路径", tone: "path" },
  email: { label: "邮箱", tone: "identity" },
  url: { label: "URL", tone: "network" },
  ssh_target: { label: "SSH", tone: "network" },
  host: { label: "主机名", tone: "network" },
  ip_cidr: { label: "IP / CIDR", tone: "network" },
  ip: { label: "IP", tone: "network" },
});

/**
 * 格式化右侧脱敏卡片徽章（纯数据，不含 HTML）。
 * @param {object} card
 * @returns {{ label: string, tone: string, irreversible: boolean }}
 */
export function formatCardBadge(card) {
  if (!card || typeof card !== "object") {
    return { label: "内置规则", tone: "neutral", irreversible: false };
  }
  if (card.kind === "irreversible") {
    return { label: "凭据（不可逆）", tone: "secret", irreversible: true };
  }
  const cat = String(card.category || "").toLowerCase();
  if (CATEGORY_LABELS[cat]) {
    return { ...CATEGORY_LABELS[cat], irreversible: false };
  }
  return { label: "内置规则", tone: "neutral", irreversible: false };
}

/**
 * 构造左右对照预览初始状态模型。
 * @param {object} params
 * @param {string} params.originalText
 * @param {string} params.redactedText
 * @param {Array<object>} [params.segments]
 * @param {Array<object>} [params.cards]
 * @param {Record<string, number>} [params.counts]
 * @param {string} [params.revision]
 * @param {string} [params.aliasScope]
 * @param {number} [params.projectCount]
 * @param {number} [params.collapseLiteralMinChars]
 */
export function createPreviewState({
  originalText = "",
  redactedText = "",
  segments = [],
  cards = [],
  counts = {},
  revision = "",
  aliasScope = "per_export",
  projectCount = 0,
  collapseLiteralMinChars = 96,
} = {}) {
  // Backend offsets count Unicode code points, not UTF-16 units.
  const orig = Array.from(String(originalText ?? ""));
  const red = String(redactedText ?? "");
  const safeSegments = Array.isArray(segments) ? segments : [];
  const safeCards = Array.isArray(cards) ? cards.filter(c => c && typeof c === "object").map(c => ({
    id: String(c.id || ""),
    kind: c.kind === "irreversible" ? "irreversible" : "alias",
    category: Object.hasOwn(CATEGORY_LABELS, String(c.category || "")) ? c.category : "",
    count: Number.isSafeInteger(c.count) && c.count > 0 ? c.count : 0,
    // Do not retain backend hints, locations or any arbitrary raw fields.
    alias: /^(?:\{\{(?:Project|[A-Z]+)_[a-z2-7]{12}\}\}|Project_[a-z2-7]{12})$/.test(c.alias || "") ? c.alias : "",
    placeholder: c.kind === "irreversible" ? "<REDACTED>" : "",
  })) : [];

  const blocks = [];
  let collapsedIdx = 0;
  let cursor = 0;

  for (let i = 0; i < safeSegments.length; i += 1) {
    const seg = safeSegments[i] || {};
    const kind = String(seg.kind || "literal");
    const origStart = seg.orig_start;
    const origEnd = seg.orig_end;
    if (!["literal", "alias", "irreversible"].includes(kind)
        || !Number.isSafeInteger(origStart) || !Number.isSafeInteger(origEnd)
        || origStart !== cursor || origEnd <= origStart || origEnd > orig.length
        || typeof seg.text !== "string") throw new Error("invalid preview segments");
    cursor = origEnd;
    // Never reveal L1 or another irreversible interval in the left pane.
    const origSlice = kind === "irreversible" ? "[不可逆内容已隐藏]" : orig.slice(origStart, origEnd).join("");
    const redSlice = seg.text;
    if (kind === "literal" && redSlice !== origSlice) throw new Error("invalid preview segments");

    if (kind === "literal" && origSlice.length >= collapseLiteralMinChars) {
      collapsedIdx += 1;
      const lineCount = origSlice.split(/\r?\n/).length;
      blocks.push({
        type: "collapsed",
        id: `unchanged_${collapsedIdx}`,
        origText: origSlice,
        redText: redSlice,
        unchangedLines: lineCount,
        byteLength: new TextEncoder().encode(origSlice).length,
      });
    } else {
      blocks.push({
        type: "span",
        id: `span_${i}`,
        kind,
        category: String(seg.category || ""),
        source: String(seg.source || ""),
        cardId: seg.card_id ? String(seg.card_id) : null,
        origText: origSlice,
        redText: redSlice,
      });
    }
  }

  if (safeSegments.length && (cursor !== orig.length || blocks.map(block => block.redText).join("") !== red)) {
    throw new Error("invalid preview segments");
  }
  return {
    blocks,
    cards: safeCards,
    counts: counts && typeof counts === "object" ? { ...counts } : {},
    revision: String(revision || ""),
    aliasScope: String(aliasScope || "per_export"),
    projectCount: Number.isFinite(projectCount) ? Number(projectCount) : 0,
    selectedCardId: null,
    hoveredCardId: null,
    expandedGroupIds: [],
  };
}

/**
 * 纯函数状态规约：处理三向联动选中、悬停与未改动段展开/折叠。
 * @param {object} state
 * @param {object} action
 */
export function reducePreviewState(state, action) {
  if (!state || !action || typeof action !== "object") {
    return state;
  }
  switch (action.type) {
    case "SELECT_CARD": {
      const nextId = action.cardId ? String(action.cardId) : null;
      return {
        ...state,
        selectedCardId: state.selectedCardId === nextId ? null : nextId,
      };
    }
    case "HOVER_CARD": {
      const nextId = action.cardId ? String(action.cardId) : null;
      return {
        ...state,
        hoveredCardId: nextId,
      };
    }
    case "TOGGLE_GROUP": {
      const gid = String(action.groupId || "");
      if (!gid) return state;
      const set = new Set(state.expandedGroupIds || []);
      if (set.has(gid)) {
        set.delete(gid);
      } else {
        set.add(gid);
      }
      return {
        ...state,
        expandedGroupIds: Array.from(set),
      };
    }
    case "CLEAR_SELECTION":
      return {
        ...state,
        selectedCardId: null,
        hoveredCardId: null,
      };
    default:
      return state;
  }
}

/**
 * 返回当前应高亮的卡片 ID（选中优先于悬停）。
 * @param {object} state
 * @returns {string | null}
 */
export function activeHighlightCardId(state) {
  if (!state) return null;
  return state.selectedCardId || state.hoveredCardId || null;
}
