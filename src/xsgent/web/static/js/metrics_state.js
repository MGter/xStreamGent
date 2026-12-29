/** 统计 KPI 卡片的纯展示逻辑（无 DOM 依赖，便于 Node 单测）。 */

/**
 * 缓存前缀状态文案：缺少变动记录不等于稳定，辅助请求命中不等于主链命中。
 * @param {{ breakCount?: number, mainCachedTokens?: number, mainPromptTokens?: number, mainObservedPromptTokens?: number } | null | undefined} cache
 * @param {{ mainRequestCount?: number, requestCount?: number } | null | undefined} speed
 * @returns {{ text: string, warning: boolean }}
 */
export function formatCachePrefixLabel(cache, speed) {
  const breakCount = Number(cache?.breakCount || 0);
  if (breakCount > 0) {
    return { text: `前缀变动 ${breakCount} 次`, warning: true };
  }
  const mainCount = speed?.mainRequestCount;
  if (mainCount === 0) {
    return { text: "暂无主链采样", warning: false };
  }
  if (typeof mainCount !== "number" || typeof cache?.mainCachedTokens !== "number"
      || typeof cache.mainObservedPromptTokens !== "number"
      || typeof cache.mainPromptTokens !== "number") {
    return { text: "主链缓存状态未知", warning: false };
  }
  if (cache.mainCachedTokens > 0) {
    return { text: "已观测到主链命中", warning: false };
  }
  if (cache.mainPromptTokens <= 0 || cache.mainObservedPromptTokens <= 0) {
    return { text: "主链缓存未上报", warning: false };
  }
  if (cache.mainObservedPromptTokens < cache.mainPromptTokens) {
    return { text: "主链缓存观测不完整", warning: false };
  }
  if (mainCount === 1) {
    return { text: "首轮待复用", warning: false };
  }
  return { text: "主链尚未命中", warning: false };
}

/**
 * 请求计数文案：有辅助请求时显式拆出主请求与辅助请求，避免和主上下文窗口混淆。
 * @param {{ mainRequestCount?: number, auxRequestCount?: number, requestCount?: number } | null | undefined} speed
 * @param {number} [compactions=0]
 * @returns {string}
 */
export function formatRequestCountLabel(speed, compactions = 0) {
  const mainCount = speed?.mainRequestCount;
  const auxCount = Number(speed?.auxRequestCount || 0);
  const total = Number(speed?.requestCount || 0);
  const base =
    typeof mainCount === "number" && total > mainCount + auxCount
      ? `${total} 次请求 · 已采样 ${mainCount} 主 / ${auxCount} 辅`
      : typeof mainCount === "number" && auxCount > 0
        ? `${mainCount} 次主请求 · ${auxCount} 次辅助`
        : `${total} 次请求`;
  return compactions ? `${base} · 压缩 ${compactions} 次` : base;
}
