// 0046 Web 在线更新弹窗：点击左下角版本号打开，支持状态查询、离线验签检查、本机一键确认更新与回滚。

import { h } from "./util.js";
import {
  buildInstallOperationId,
  createInitialUpdateState,
  deriveUpdateButtons,
  formatUpdatePhaseLabel,
  reduceUpdateAction,
} from "./update_state.js";

export function createUpdateDialog({ rpc, toast, getHello, modal }) {
  let state = createInitialUpdateState(getHello?.());
  let overlay = null;
  let pollTimer = null;
  let polling = false;

  function render() {
    if (!overlay) return;
    const buttons = deriveUpdateButtons(state);
    const body = overlay.querySelector(".update-dialog-body");
    if (!body) return;

    const infoRows = [
      ["当前版本", state.currentVersion ? `v${state.currentVersion}` : "未知"],
      ["安装模式", state.installMode || "unknown"],
      ["当前状态", formatUpdatePhaseLabel(state.state)],
    ];
    if (state.candidate?.version) {
      infoRows.push([
        "候选版本",
        `v${state.candidate.version} (${state.candidate.tag || ""})`,
      ]);
    }

    const listEl = h(
      "dl.update-dialog-meta",
      {},
      ...infoRows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]),
    );

    const noticeParts = [];
    if (state.releaseFound === false) {
      noticeParts.push(h("p.update-dialog-notice", {}, "尚未找到正式 GitHub Release。"));
    } else if (state.candidate?.verified === false) {
      noticeParts.push(h("p.update-dialog-notice", {}, "仅查询发布元数据，安装包尚未验签。"));
    }
    if (state.maintenanceActive) {
      noticeParts.push(
        h("p.update-dialog-notice", {}, "服务当前处于更新维护/只读健康模式，探活通过后将自动恢复可写。"),
      );
    }
    if (!state.canMutate && state.mutationBlockedReason) {
      noticeParts.push(h("p.update-dialog-notice", {}, state.mutationBlockedReason));
    }
    if (state.error) {
      noticeParts.push(h("p.update-dialog-error", {}, state.error));
    } else if (state.lastError?.message) {
      noticeParts.push(h("p.update-dialog-error", {}, state.lastError.message));
    }

    const checkBtn = h(
      "button.btn",
      {
        type: "button",
        disabled: !buttons.canCheck,
        onclick: () => void runCheck(),
      },
      state.loading ? "检查中…" : "检查更新",
    );

    const installBtn = h(
      "button.btn.primary",
      {
        type: "button",
        disabled: !buttons.canInstall,
        onclick: () => void runInstall(),
      },
      state.busy ? "提交中…" : "安装更新",
    );

    const rollbackBtn = h(
      "button.btn",
      {
        type: "button",
        disabled: !buttons.canRollback,
        onclick: () => void runRollback(),
      },
      "回滚上一版本",
    );

    const closeBtn = h(
      "button.btn",
      {
        type: "button",
        onclick: () => close(),
      },
      "关闭",
    );

    const actions = h("div.update-dialog-actions", {}, checkBtn, installBtn, rollbackBtn, closeBtn);
    body.replaceChildren(listEl, ...noticeParts, actions);
  }

  async function pollProgress() {
    const box = overlay;
    if (!box || polling || state.loading || state.busy) return;
    polling = true;
    try {
      const data = await rpc("update.status", {});
      if (box === overlay) {
        state = reduceUpdateAction(state, { type: "status", payload: data });
        render();
      }
    } catch (_) {
      // The old Web process is expected to disconnect during activation.
    } finally {
      polling = false;
    }
  }

  async function refresh() {
    state = reduceUpdateAction(state, { type: "begin_loading" });
    render();
    try {
      const data = await rpc("update.status", {});
      state = reduceUpdateAction(state, { type: "status", payload: data });
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runCheck() {
    state = reduceUpdateAction(state, { type: "begin_loading" });
    render();
    try {
      const data = await rpc("update.check", {});
      state = reduceUpdateAction(state, { type: "status", payload: data });
      if (state.updateAvailable && state.candidate?.version) {
        toast?.(`发现新版本 v${state.candidate.version}`, "info");
      } else if (state.releaseFound === false) {
        toast?.("尚未找到正式 GitHub Release", "info");
      } else {
        toast?.("没有发现更高的正式版本", "info");
      }
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runInstall() {
    if (!state.candidate?.tag) return;
    state = reduceUpdateAction(state, { type: "begin_busy" });
    render();
    try {
      const data = await rpc("update.install", {
        targetTag: state.candidate.tag,
        expectedRevision: state.stateRevision,
        operationId: buildInstallOperationId(),
      });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      toast?.("已提交更新事务，更新器将在排空后切换版本", "info");
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runRollback() {
    state = reduceUpdateAction(state, { type: "begin_busy" });
    render();
    try {
      const data = await rpc("update.rollback", {
        expectedRevision: state.stateRevision,
        operationId: buildInstallOperationId(),
      });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      toast?.("已提交回滚事务", "info");
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  function close() {
    if (pollTimer !== null) { clearInterval(pollTimer); pollTimer = null; }
    if (overlay) {
      const box = overlay;
      overlay = null;
      box.close();
    }
  }

  function open() {
    close();
    state = createInitialUpdateState(getHello?.());
    const body = h("div.update-dialog-body");
    const box = modal("版本与在线更新", [body], {
      className: "small",
      onclose: () => { if (overlay === box) { overlay = null; clearInterval(pollTimer); pollTimer = null; } },
    });
    overlay = box;
    pollTimer = setInterval(() => { if (state.pendingAction || deriveUpdateButtons(state).inFlight) void pollProgress(); }, 1000);
    render();
    void refresh();
  }

  return { open, close, refresh };
}
