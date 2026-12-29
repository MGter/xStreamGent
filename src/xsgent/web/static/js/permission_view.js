// @ts-check
// 权限展示是后端事实的映射，不根据 requestedNetwork 或 legacy full 猜测隔离状态。

/**
 * @param {{ effectiveNetwork?: string } | null | undefined} permission
 * @returns {string}
 */
export function permissionNetworkLabel(permission) {
  switch (permission?.effectiveNetwork) {
    case "enforced-deny": return "严格禁网";
    case "user-allowed": return "网络放行";
    case "not-enforced": return "网络未隔离";
    case "unavailable": return "严格策略不可用";
    default: return "网络状态未知";
  }
}
