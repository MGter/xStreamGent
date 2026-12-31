import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/update_state.js", import.meta.url)),
  "utf8"
);
const {
  createInitialUpdateState,
  applyUpdateStatusPayload,
  reduceUpdateAction,
  formatUpdatePhaseLabel,
  formatInstallModeSummary,
  formatProxySummary,
  normalizeDevBranch,
  buildDevBranchOptions,
  normalizeDevCheckSource,
  formatDevCheckSourceLabel,
  deriveUpdateButtons,
  buildInstallOperationId,
} = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

test("createInitialUpdateState and applyUpdateStatusPayload normalize update status cleanly", () => {
  const init = createInitialUpdateState({
    version: "0.25.1",
    installMode: "managed",
    updateSupported: true,
    maintenanceMode: false,
  });
  assert.equal(init.currentVersion, "0.25.1");
  assert.equal(init.installMode, "managed");
  assert.equal(init.updateSupported, true);

  const next = applyUpdateStatusPayload(init, {
    install: { version: "0.25.1", installMode: "managed", updateSupported: true },
    state: "available",
    stateRevision: 3,
    candidate: { version: "0.26.0", tag: "v0.26.0" },
    hasPrevious: true,
    canMutate: true,
    maintenance: { active: false },
  });
  assert.equal(next.state, "available");
  assert.equal(next.stateRevision, 3);
  assert.equal(next.updateAvailable, true);
  assert.equal(next.hasPrevious, true);

  const buttons = deriveUpdateButtons(next);
  assert.equal(buttons.canCheck, true);
  assert.equal(buttons.canInstall, true);
  assert.equal(buttons.canRollback, true);
});

test("deriveUpdateButtons disables mutations for remote read-only or in-flight states", () => {
  const remoteReadOnly = applyUpdateStatusPayload(createInitialUpdateState(), {
    install: { version: "0.25.1", installMode: "managed", updateSupported: true },
    state: "available",
    stateRevision: 2,
    candidate: { version: "0.26.0", tag: "v0.26.0" },
    hasPrevious: true,
    canMutate: false,
    mutationBlockedReason: "远端访问默认仅可查看",
  });
  const bRemote = deriveUpdateButtons(remoteReadOnly);
  assert.equal(bRemote.canCheck, true);
  assert.equal(bRemote.canInstall, false);
  assert.equal(bRemote.canRollback, false);

  const switching = reduceUpdateAction(remoteReadOnly, {
    type: "status",
    payload: { state: "switching", canMutate: true, hasPrevious: true },
  });
  const bSwitch = deriveUpdateButtons(switching);
  assert.equal(bSwitch.inFlight, true);
  assert.equal(bSwitch.canCheck, false);
  assert.equal(bSwitch.canInstall, false);
  assert.equal(bSwitch.canRollback, false);
});

test("formatUpdatePhaseLabel and buildInstallOperationId produce deterministic outputs", () => {
  assert.equal(formatUpdatePhaseLabel("health_check"), "正在健康探活");
  assert.equal(formatUpdatePhaseLabel("rolled_back"), "已回滚至上一版本");
  assert.equal(buildInstallOperationId(1700000000000, "abcd1234"), "web-upd-1700000000000-abcd1234");
});

test("dual-channel dev state, installedVersions, and proxyUrl derive buttons accurately", () => {
  const managedDev = applyUpdateStatusPayload(createInitialUpdateState(), {
    install: { version: "0.30.0", installMode: "managed", updateSupported: true },
    state: "idle",
    stateRevision: 4,
    installedVersions: [
      { dir: "0.30.0-abc", version: "0.30.0", tag: "v0.30.0", isCurrent: true, switchSafe: true },
      { dir: "0.28.2-def", version: "0.28.2", tag: "v0.28.2", isCurrent: false, switchSafe: false },
    ],
    supportsChannels: true,
    previewUpdateAvailable: true,
    previewCandidate: { tag: "v0.30.0-preview.20261230", version: "0.30.0", verified: true },
    devCandidate: { branch: "master", sha: "a".repeat(40), shortSha: "aaaaaaa", message: "test" },
    proxyUrl: "http://127.0.0.1:7890",
    canMutate: true,
  });
  assert.equal(managedDev.installedVersions.length, 2);
  assert.equal(managedDev.proxyUrl, "http://127.0.0.1:7890");
  const bManaged = deriveUpdateButtons(managedDev);
  assert.equal(bManaged.canSwitch, true);
  assert.equal(bManaged.canPreviewInstall, true);
  assert.equal(bManaged.canDevInstall, true);
  assert.equal(bManaged.canGitSync, false);

  const gitMode = applyUpdateStatusPayload(createInitialUpdateState(), {
    install: { version: "0.30.0", installMode: "editable", updateSupported: false },
    state: "idle",
    stateRevision: 1,
    gitDev: { available: true, mode: "git_worktree", branch: "master", canSync: true, behindCount: 2 },
    canMutate: false,
  });
  const bGit = deriveUpdateButtons(gitMode);
  assert.equal(bGit.canGitSync, false);
  assert.equal(bGit.canDevInstall, false);
});

test("old bootstrap and cleared candidate never enable new mutation", () => {
  const base = createInitialUpdateState();
  const payload = {
    install: { installMode: "managed", version: "0.31.0", updateSupported: true },
    canMutate: true, state: "idle", stateRevision: 1, supportsChannels: false,
    previewCandidate: { tag: "v0.31.0-preview.2", verified: true },
    previewUpdateAvailable: true,
    devCandidate: { sha: "a".repeat(40) },
  };
  const blocked = deriveUpdateButtons(applyUpdateStatusPayload(base, payload));
  assert.equal(blocked.canDevInstall, false);
  assert.equal(blocked.canPreviewInstall, false);
  const enabled = applyUpdateStatusPayload(base, {...payload, supportsChannels: true});
  const cleared = applyUpdateStatusPayload(enabled, {
    ...payload, supportsChannels: true, stateRevision: 2,
    previewCandidate: null, devCandidate: null, previewUpdateAvailable: false,
  });
  assert.equal(deriveUpdateButtons(cleared).canPreviewInstall, false);
  assert.equal(deriveUpdateButtons(cleared).canDevInstall, false);
});

test("formatInstallModeSummary and formatProxySummary produce readable drawer labels", () => {
  assert.deepEqual(formatInstallModeSummary("managed"), { title: "受管安装", sub: "支持原子切换" });
  assert.deepEqual(formatInstallModeSummary("editable", { available: true }), { title: "源码工作树", sub: "手动同步更新" });
  assert.deepEqual(formatInstallModeSummary("unknown"), { title: "标准环境", sub: "非受管运行" });
  assert.equal(formatProxySummary(""), "未配置");
  assert.equal(formatProxySummary("http://127.0.0.1:7890"), "127.0.0.1:7890");
  assert.equal(formatProxySummary("http://[::1]:10808/"), "[::1]:10808");
});

test("cancel only with supported current operation before switching", () => {
  const payload = { state: "downloading", stateRevision: 7, operationId: "op", pendingAction: "install", canMutate: true };
  const init = createInitialUpdateState();
  assert.equal(deriveUpdateButtons(applyUpdateStatusPayload(init, payload)).canCancel, false);
  const active = applyUpdateStatusPayload(init, { ...payload, supportsCancelIntent: true });
  assert.equal(deriveUpdateButtons(active).canCancel, true);
  assert.equal(deriveUpdateButtons({ ...active, cancelRequested: true }).canCancel, false);
  assert.equal(deriveUpdateButtons({ ...active, state: "draining" }).canCancel, true);
  assert.equal(deriveUpdateButtons({ ...active, state: "switching" }).canCancel, false);
  assert.equal(deriveUpdateButtons({ ...active, operationId: "" }).canCancel, false);
});

test("normalizeDevCheckSource and formatDevCheckSourceLabel handle supported and unknown values", () => {
  assert.equal(normalizeDevCheckSource(""), "github_api");
  assert.equal(normalizeDevCheckSource("unknown"), "github_api");
  assert.equal(normalizeDevCheckSource("git_ls_remote"), "git_ls_remote");
  assert.equal(formatDevCheckSourceLabel("github_api"), "GitHub API");
  assert.equal(formatDevCheckSourceLabel("git_ls_remote"), "git ls-remote");
});

test("dev branch normalization, option building, and branch-aware install gating", () => {
  assert.equal(normalizeDevBranch(""), "master");
  assert.equal(normalizeDevBranch("feat/windows-desktop-packaging"), "feat/windows-desktop-packaging");
  assert.equal(normalizeDevBranch("-evil"), "master");
  assert.equal(normalizeDevBranch("foo..bar"), "master");
  assert.equal(normalizeDevBranch("refs/heads/master"), "master");

  const listed = reduceUpdateAction(createInitialUpdateState(), {
    type: "dev_branches",
    payload: {
      source: "git_ls_remote",
      checkedAt: "2026-12-31T06:40:00Z",
      branches: [
        { name: "master", sha: "1".repeat(40), shortSha: "1111111" },
        { name: "feat/windows-desktop-packaging", sha: "2".repeat(40), shortSha: "2222222" },
      ],
    },
  });
  assert.equal(listed.devBranches.length, 2);
  assert.equal(listed.devBranchesSource, "git_ls_remote");

  const opts = buildDevBranchOptions(listed.devBranches, "fix/extra", "master");
  assert.deepEqual(
    opts.map((o) => o.name),
    ["master", "feat/windows-desktop-packaging", "fix/extra"],
  );

  const customCand = applyUpdateStatusPayload(listed, {
    install: { version: "0.42.0", installMode: "managed", updateSupported: true },
    state: "idle",
    stateRevision: 2,
    canMutate: true,
    supportsChannels: true,
    supportsDevBranches: false,
    devCandidate: { branch: "feat/windows-desktop-packaging", sha: "2".repeat(40) },
  });
  // 未支持非 master 分支的旧 bootstrap -> 禁止部署非 master
  assert.equal(deriveUpdateButtons(customCand, "feat/windows-desktop-packaging").canDevInstall, false);
  // 切换下拉到别的分支但尚未检查 -> 禁止部署
  const customEnabled = applyUpdateStatusPayload(customCand, {
    ...customCand,
    install: { version: "0.42.0", installMode: "managed", updateSupported: true },
    stateRevision: 3,
    supportsDevBranches: true,
    devCandidate: { branch: "feat/windows-desktop-packaging", sha: "2".repeat(40) },
  });
  assert.equal(deriveUpdateButtons(customEnabled, "master").canDevInstall, false);
  assert.equal(deriveUpdateButtons(customEnabled, "feat/windows-desktop-packaging").canDevInstall, true);
});
