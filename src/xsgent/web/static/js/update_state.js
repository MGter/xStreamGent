// 0046 在线更新前端纯状态机（零 DOM 依赖，供 update_dialog.js 与 node --test 复用）。

export const UPDATE_PHASE_LABELS = Object.freeze({
  idle: "未开始更新",
  checking: "正在检查更新",
  available: "发现新版本",
  downloading: "正在下载发布包",
  verifying: "正在离线验签",
  preparing: "正在准备隔离环境",
  staged: "新版本已就绪",
  waiting_idle: "等待活跃任务排空",
  draining: "正在进入维护态",
  switching: "正在原子切换版本",
  starting: "正在重启服务",
  health_check: "正在健康探活",
  committed: "更新已完成",
  rollback: "正在回滚",
  rolled_back: "已回滚至上一版本",
  recovery_required: "需要人工恢复",
});

export function createInitialUpdateState(hello = null) {
  return {
    loading: false,
    busy: false,
    error: "",
    installMode: hello?.installMode ?? "unknown",
    updateSupported: Boolean(hello?.updateSupported),
    currentVersion: hello?.version ?? "",
    maintenanceActive: Boolean(hello?.maintenanceMode),
    state: "idle",
    stateRevision: 0,
    operationId: "",
    pendingAction: "",
    cancelRequested: false,
    supportsCancelIntent: false,
    candidate: null,
    updateAvailable: false,
    releaseFound: null,
    previewCandidate: null,
    previewReleaseFound: null,
    previewUpdateAvailable: false,
    supportsChannels: false,
    supportsDevBranches: false,
    currentCommit: "",
    currentBranch: "",
    currentChannel: "stable",
    hasPrevious: false,
    rollbackSafe: true,
    installedVersions: [],
    devCandidate: null,
    devBranches: [],
    devBranchesSource: "",
    devBranchesCheckedAt: "",
    gitDev: null,
    gitSyncResult: null,
    proxyUrl: "",
    canMutate: false,
    mutationBlockedReason: "",
    lastError: null,
    updatedAt: "",
  };
}

export function applyUpdateStatusPayload(prev, payload) {
  const base = prev || createInitialUpdateState();
  if (!payload || typeof payload !== "object") {
    return { ...base, loading: false, busy: false };
  }
  if (Number.isInteger(payload.stateRevision) && payload.stateRevision < base.stateRevision) return base;
  const install = payload.install && typeof payload.install === "object" ? payload.install : {};
  const maint = payload.maintenance && typeof payload.maintenance === "object" ? payload.maintenance : {};
  const candidate = payload.candidate && typeof payload.candidate === "object" ? payload.candidate : null;
  const previewCandidate = Object.hasOwn(payload, "previewCandidate")
    ? (payload.previewCandidate && typeof payload.previewCandidate === "object" ? payload.previewCandidate : null)
    : base.previewCandidate;
  const currentVersion = install.version ?? base.currentVersion;
  const updateAvailable =
    typeof payload.updateAvailable === "boolean"
      ? payload.updateAvailable
      : Boolean(candidate && candidate.version && candidate.version !== currentVersion);
  const previewUpdateAvailable =
    typeof payload.previewUpdateAvailable === "boolean"
      ? payload.previewUpdateAvailable
      : Boolean(previewCandidate?.available && previewCandidate?.verified);

  return {
    ...base,
    loading: false,
    busy: false,
    error: "",
    installMode: install.installMode ?? base.installMode,
    updateSupported:
      typeof install.updateSupported === "boolean" ? install.updateSupported : base.updateSupported,
    currentVersion,
    maintenanceActive: Boolean(maint.active),
    state: String(payload.state || "idle"),
    stateRevision: Number.isInteger(payload.stateRevision) ? payload.stateRevision : base.stateRevision,
    operationId: String(payload.operationId || ""),
    pendingAction: String(payload.pendingAction || ""),
    cancelRequested: Boolean(payload.cancelRequested),
    supportsCancelIntent: Boolean(payload.supportsCancelIntent),
    candidate,
    updateAvailable,
    releaseFound: payload.releaseFound ?? base.releaseFound ?? null,
    previewCandidate,
    previewReleaseFound: payload.previewReleaseFound ?? base.previewReleaseFound ?? null,
    previewUpdateAvailable,
    supportsChannels: Boolean(payload.supportsChannels),
    supportsDevBranches: Boolean(payload.supportsDevBranches),
    currentCommit: String(payload.currentCommit || ""),
    currentBranch: String(payload.currentBranch || ""),
    currentChannel: String(payload.currentChannel || install.channel || "stable"),
    hasPrevious: Boolean(payload.hasPrevious),
    rollbackSafe: payload.rollbackSafe !== false,
    installedVersions: Array.isArray(payload.installedVersions)
      ? payload.installedVersions
      : base.installedVersions,
    devCandidate: Object.hasOwn(payload, "devCandidate")
      ? (payload.devCandidate && typeof payload.devCandidate === "object" ? payload.devCandidate : null)
      : base.devCandidate,
    gitDev:
      payload.gitDev && typeof payload.gitDev === "object" ? payload.gitDev : base.gitDev,
    gitSyncResult:
      payload.gitSyncResult && typeof payload.gitSyncResult === "object"
        ? payload.gitSyncResult
        : base.gitSyncResult,
    proxyUrl: typeof payload.proxyUrl === "string" ? payload.proxyUrl : base.proxyUrl,
    canMutate: Boolean(payload.canMutate),
    mutationBlockedReason: String(payload.mutationBlockedReason || ""),
    lastError: payload.lastError ?? null,
    updatedAt: String(payload.updatedAt || ""),
  };
}

export function reduceUpdateAction(prev, action) {
  const base = prev || createInitialUpdateState();
  switch (action?.type) {
    case "begin_loading":
      return { ...base, loading: true, error: "" };
    case "begin_busy":
      return { ...base, busy: true, error: "" };
    case "status":
      return applyUpdateStatusPayload(base, action.payload);
    case "dev_branches": {
      const payload = action.payload && typeof action.payload === "object" ? action.payload : {};
      const list = Array.isArray(payload.branches)
        ? payload.branches
            .filter((item) => item && typeof item === "object" && typeof item.name === "string")
            .map((item) => ({
              name: String(item.name),
              sha: String(item.sha || ""),
              shortSha: String(item.shortSha || String(item.sha || "").slice(0, 7)),
              protected: Boolean(item.protected),
            }))
        : [];
      return {
        ...base,
        loading: false,
        busy: false,
        error: "",
        devBranches: list,
        devBranchesSource: String(payload.source || ""),
        devBranchesCheckedAt: String(payload.checkedAt || ""),
      };
    }
    case "error":
      return {
        ...base,
        loading: false,
        busy: false,
        error: String(action.message || "更新操作失败"),
      };
    default:
      return base;
  }
}

export function formatUpdatePhaseLabel(state) {
  return UPDATE_PHASE_LABELS[state] || state || "未知状态";
}

export function deriveUpdateButtons(viewState, selectedDevBranch = "") {
  const s = viewState || createInitialUpdateState();
  const inFlight = [
    "checking",
    "downloading",
    "verifying",
    "preparing",
    "waiting_idle",
    "draining",
    "switching",
    "starting",
    "health_check",
    "rollback",
  ].includes(s.state);
  const canCheck = !s.loading && !s.busy && !inFlight;
  const canInstall =
    Boolean(s.canMutate) &&
    !s.loading &&
    !s.busy &&
    !inFlight &&
    Boolean(s.candidate?.tag) &&
    (s.state === "available" || s.state === "staged") &&
    s.updateAvailable;
  const canPreviewInstall =
    Boolean(s.canMutate) &&
    !s.loading &&
    !s.busy &&
    !inFlight &&
    Boolean(s.previewCandidate?.tag) &&
    Boolean(s.previewCandidate?.verified) &&
    Boolean(s.supportsChannels) && s.previewUpdateAvailable && !s.pendingAction;
  const canCancel =
    Boolean(s.canMutate) &&
    !s.loading &&
    !s.busy &&
    Boolean(s.supportsCancelIntent) &&
    !s.cancelRequested &&
    ["checking", "downloading", "verifying", "preparing", "staged", "waiting_idle", "draining"].includes(s.state) &&
    Boolean(s.pendingAction && s.operationId);
  const canRollback =
    Boolean(s.canMutate) && !s.loading && !s.busy && !inFlight && Boolean(s.hasPrevious) && Boolean(s.rollbackSafe);
  const canSwitch = Boolean(s.supportsChannels && s.canMutate) && !s.loading && !s.busy && !inFlight && !s.pendingAction;
  const canDevBranches = !s.loading && !s.busy && !inFlight;
  const canDevCheck = !s.loading && !s.busy && !inFlight;
  const candBranch = String(s.devCandidate?.branch || "master");
  const normalizedTarget = selectedDevBranch ? normalizeDevBranch(selectedDevBranch) : "";
  const branchMatches = !normalizedTarget || candBranch === normalizedTarget;
  const branchSupported = candBranch === "master" || Boolean(s.supportsDevBranches);
  const canDevInstall =
    Boolean(s.canMutate) &&
    !s.loading &&
    !s.busy &&
    !inFlight &&
    s.installMode === "managed" &&
    Boolean(s.supportsChannels) &&
    Boolean(s.devCandidate?.sha) &&
    branchMatches &&
    branchSupported &&
    s.devCandidate.sha !== s.currentCommit &&
    !s.pendingAction;
  const canGitSync = false; // Live editable checkouts have no transactional supervisor.
  return {
    inFlight,
    canCheck,
    canInstall,
    canPreviewInstall,
    canCancel,
    canRollback,
    canSwitch,
    canDevBranches,
    canDevCheck,
    canDevInstall,
    canGitSync,
  };
}

export function buildInstallOperationId(nowMs = Date.now(), randomHex = "") {
  const suffix = randomHex || Math.random().toString(16).slice(2, 10);
  return `web-upd-${nowMs}-${suffix}`;
}

export function formatInstallModeSummary(installMode, gitDev = null) {
  if (installMode === "managed") {
    return { title: "受管安装", sub: "支持原子切换" };
  }
  if (gitDev?.available) {
    return { title: "源码工作树", sub: "手动同步更新" };
  }
  if (installMode === "editable") {
    return { title: "开发模式", sub: "本地可编辑环境" };
  }
  if (installMode === "package") {
    return { title: "包管理安装", sub: "仅查看状态" };
  }
  return { title: "标准环境", sub: "非受管运行" };
}

export const DEV_CHECK_SOURCE_OPTIONS = Object.freeze([
  { value: "github_api", label: "GitHub API（含提交说明，受限流影响）" },
  { value: "git_ls_remote", label: "git ls-remote（仅查 SHA，不占 API 限额）" },
]);

export function normalizeDevCheckSource(value) {
  const raw = String(value || "").trim().toLowerCase();
  return raw === "git_ls_remote" ? "git_ls_remote" : "github_api";
}

export function formatDevCheckSourceLabel(source) {
  return normalizeDevCheckSource(source) === "git_ls_remote" ? "git ls-remote" : "GitHub API";
}

export function normalizeDevBranch(value) {
  const raw = String(value || "").trim();
  if (
    !raw ||
    raw.length > 128 ||
    raw.startsWith("refs/") ||
    !/^[A-Za-z0-9][A-Za-z0-9._/-]*$/.test(raw) ||
    raw.includes("..") ||
    raw.includes("//") ||
    raw.endsWith("/") ||
    raw.endsWith(".") ||
    raw.endsWith(".lock")
  ) {
    return "master";
  }
  for (const seg of raw.split("/")) {
    if (!seg || seg.startsWith(".") || seg.endsWith(".lock")) return "master";
  }
  return raw;
}

export function buildDevBranchOptions(devBranches = [], selectedBranch = "master", checkedBranch = "") {
  const seen = new Set();
  const options = [];
  if (Array.isArray(devBranches)) {
    for (const item of devBranches) {
      if (!item || typeof item !== "object" || typeof item.name !== "string") continue;
      const name = normalizeDevBranch(item.name);
      if (name !== item.name || seen.has(name)) continue;
      seen.add(name);
      options.push({
        name,
        shortSha: String(item.shortSha || String(item.sha || "").slice(0, 7)),
      });
    }
  }
  for (const extra of [selectedBranch, checkedBranch, "master"]) {
    if (!extra) continue;
    const name = normalizeDevBranch(extra);
    if (!seen.has(name)) {
      seen.add(name);
      options.push({ name, shortSha: "" });
    }
  }
  return options;
}

export function formatProxySummary(proxyUrl) {
  const trimmed = String(proxyUrl || "").trim();
  if (!trimmed) return "未配置";
  try {
    const parsed = new URL(trimmed);
    return parsed.host || trimmed;
  } catch {
    return trimmed;
  }
}
