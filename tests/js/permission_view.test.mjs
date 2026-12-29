import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(fileURLToPath(new URL("../../src/xsgent/web/static/js/permission_view.js", import.meta.url)), "utf8");
const { PERMISSION_PRESETS, buildPermissionPanelState, permissionNetworkLabel } = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

test("network badge uses effective status rather than requested intent", () => {
  assert.equal(permissionNetworkLabel({requestedNetwork:"deny", effectiveNetwork:"not-enforced"}), "网络未隔离");
  assert.equal(permissionNetworkLabel({requestedNetwork:"deny", effectiveNetwork:"enforced-deny"}), "严格禁网");
  assert.equal(permissionNetworkLabel({requestedNetwork:"allow", effectiveNetwork:"unavailable"}), "严格策略不可用");
  assert.equal(permissionNetworkLabel({requestedNetwork:"allow", effectiveNetwork:"user-allowed"}), "网络放行");
  assert.equal(permissionNetworkLabel({requestedNetwork:"deny"}), "网络状态未知");
  assert.equal(permissionNetworkLabel(null), "网络状态未知");
});

test("buildPermissionPanelState reflects orthogonal strict/network/danger rules", () => {
  assert.equal(PERMISSION_PRESETS.length, 3);

  const strictDeny = buildPermissionPanelState({
    preset: "workspace-write",
    label: "workspace-write [strict=on]",
    strict: true,
    requestedNetwork: "deny",
    effectiveNetwork: "enforced-deny",
    networkSummary: "严格模式禁网",
  });
  assert.equal(strictDeny.preset, "workspace-write");
  assert.equal(strictDeny.strict, true);
  assert.equal(strictDeny.network, "deny");
  assert.equal(strictDeny.networkDisabled, false);
  assert.equal(strictDeny.dangerDisabled, true);
  assert.match(strictDeny.dangerConflictHint, /严格隔离/);

  const compat = buildPermissionPanelState({
    preset: "danger-full-access",
    label: "danger-full-access",
    strict: false,
    requestedNetwork: "allow",
    effectiveNetwork: "not-enforced",
  });
  assert.equal(compat.preset, "danger-full-access");
  assert.equal(compat.strict, false);
  assert.equal(compat.networkDisabled, true);
  assert.equal(compat.dangerDisabled, false);
  assert.equal(compat.dangerConflictHint, "");
  assert.equal(compat.networkHint, "网络未隔离");
  assert.equal(compat.strictDisabled, true);
  const unknown = buildPermissionPanelState({ preset: "custom" });
  assert.equal(unknown.preset, null);
  assert.equal(unknown.known, false);
  assert.equal(unknown.network, null);
  assert.equal(unknown.dangerDisabled, true);
  const unavailable = buildPermissionPanelState({
    preset: "workspace-write", strict: true, requestedNetwork: "deny",
    effectiveNetwork: "unavailable",
  });
  assert.equal(unavailable.networkHint, "严格策略不可用");
});
