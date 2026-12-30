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
