// @ts-check
// 权限展示是后端事实的映射，不根据 requestedNetwork 或 legacy full 猜测隔离状态。

/**
 * @typedef {{
 *   preset?: string,
 *   label?: string,
 *   level?: string,
 *   strict?: boolean,
 *   requestedNetwork?: string,
 *   effectiveNetwork?: string,
 *   networkSummary?: string,
 * }} PermissionMeta
 */

/**
 * @typedef {{
 *   id: "read-only" | "workspace-write" | "danger-full-access",
 *   label: string,
 *   desc: string,
 *   danger?: boolean,
 * }} PermissionPresetOption
 */

/** @type {readonly PermissionPresetOption[]} */
export const PERMISSION_PRESETS = Object.freeze([
  {
    id: "read-only",
    label: "只读",
    desc: "普通写入被拒绝；命令按可用沙箱能力约束",
  },
  {
    id: "workspace-write",
    label: "工作区可写",
    desc: "工作区写隔离，越界需升权审批；兼容模式不保证读隔离或禁网",
  },
  {
    id: "danger-full-access",
    label: "完全访问",
    desc: "跳过沙箱与审批，仅限受信任环境使用",
    danger: true,
  },
]);

/**
 * @param {PermissionMeta | null | undefined} permission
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

/**
 * 将后端下发的 permission 元数据映射为分层权限面板的纯展示状态。
 * @param {PermissionMeta | null | undefined} permission
 */
export function buildPermissionPanelState(permission) {
  const rawPreset = permission?.preset;
  const preset = PERMISSION_PRESETS.some((opt) => opt.id === rawPreset) ? rawPreset : null;
  const strict = permission?.strict === true;
  const network = permission?.requestedNetwork === "allow" || permission?.requestedNetwork === "deny"
    ? permission.requestedNetwork : null;
  const known = typeof rawPreset === "string" && rawPreset !== "" &&
    typeof permission?.label === "string" && permission.label !== "" &&
    typeof permission.strict === "boolean" && network !== null;
  return {
    preset,
    strict,
    network,
    known,
    networkDisabled: !known || !strict,
    dangerDisabled: !known || strict,
    strictDisabled: !known || (!strict && (permission?.level === "danger" || rawPreset === "danger-full-access" || rawPreset === "auto")),
    networkHint: permission?.networkSummary || permissionNetworkLabel(permission),
    dangerConflictHint: strict ? "已请求严格隔离，需先关闭才可切换" : "",
  };
}
