import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(fileURLToPath(new URL("../../src/xsgent/web/static/js/permission_view.js", import.meta.url)), "utf8");
const { permissionNetworkLabel } = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

test("network badge uses effective status rather than requested intent", () => {
  assert.equal(permissionNetworkLabel({requestedNetwork:"deny", effectiveNetwork:"not-enforced"}), "网络未隔离");
  assert.equal(permissionNetworkLabel({requestedNetwork:"deny", effectiveNetwork:"enforced-deny"}), "严格禁网");
  assert.equal(permissionNetworkLabel({requestedNetwork:"allow", effectiveNetwork:"unavailable"}), "严格策略不可用");
  assert.equal(permissionNetworkLabel({requestedNetwork:"allow", effectiveNetwork:"user-allowed"}), "网络放行");
  assert.equal(permissionNetworkLabel({requestedNetwork:"deny"}), "网络状态未知");
  assert.equal(permissionNetworkLabel(null), "网络状态未知");
});
