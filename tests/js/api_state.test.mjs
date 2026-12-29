import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/api_state.js", import.meta.url)),
  "utf8"
);
const {
  parseWireFrame,
  isCurrentConnectionEpoch,
  nextReconnectDelay,
  makeRpcError,
  isUnknownOutcomeError,
} = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

test("parseWireFrame classifies valid reply, event, and malformed frames safely", () => {
  const reply = parseWireFrame(JSON.stringify({ re: 7, data: { ok: true }, extra: { code: "OK" } }));
  assert.equal(reply.kind, "reply");
  assert.equal(reply.re, 7);
  assert.deepEqual(reply.data, { ok: true });
  assert.equal(reply.error, undefined);
  assert.deepEqual(reply.extra, { code: "OK" });

  const errReply = parseWireFrame(JSON.stringify({ re: "req-1", error: "denied", extra: ["bad"] }));
  assert.equal(errReply.kind, "reply");
  assert.equal(errReply.re, "req-1");
  assert.equal(errReply.error, "denied");
  assert.deepEqual(errReply.extra, {});

  const ev = parseWireFrame(JSON.stringify({ event: "chat.delta", session: "s1", text: "hi" }));
  assert.equal(ev.kind, "event");
  assert.equal(ev.detail.event, "chat.delta");
  assert.equal(ev.detail.session, "s1");

  // Unknown future extension event is still accepted as an event frame
  const ext = parseWireFrame(JSON.stringify({ event: "future.metric", value: 0 }));
  assert.equal(ext.kind, "event");
  assert.equal(ext.detail.value, 0);

  // Malformed payloads never throw
  assert.equal(parseWireFrame("").kind, "malformed");
  assert.equal(parseWireFrame(null).kind, "malformed");
  assert.equal(parseWireFrame("{broken json").kind, "malformed");
  assert.equal(parseWireFrame("[]").kind, "malformed");
  assert.equal(parseWireFrame("123").kind, "malformed");
  assert.equal(parseWireFrame(JSON.stringify({ re: null, data: {} })).kind, "malformed");
  assert.equal(parseWireFrame(JSON.stringify({ re: { nested: 1 } })).kind, "malformed");
});

test("isCurrentConnectionEpoch rejects stale, zero, negative, or non-integer epochs", () => {
  assert.equal(isCurrentConnectionEpoch(3, 3), true);
  assert.equal(isCurrentConnectionEpoch(3, 2), false);
  assert.equal(isCurrentConnectionEpoch(2, 3), false);
  assert.equal(isCurrentConnectionEpoch(0, 0), false);
  assert.equal(isCurrentConnectionEpoch(-1, -1), false);
  assert.equal(isCurrentConnectionEpoch(NaN, NaN), false);
});

test("nextReconnectDelay doubles up to cap and recovers from invalid inputs", () => {
  assert.equal(nextReconnectDelay(500), 1000);
  assert.equal(nextReconnectDelay(4000), 8000);
  assert.equal(nextReconnectDelay(8000), 10000);
  assert.equal(nextReconnectDelay(10000), 10000);
  assert.equal(nextReconnectDelay(0), 1000);
  assert.equal(nextReconnectDelay(NaN, 5000), 1000);
  assert.equal(nextReconnectDelay(3000, 5000), 5000);
});

test("makeRpcError and isUnknownOutcomeError distinguish explicit rejections from unknown transport outcomes", () => {
  const rejected = makeRpcError("permission denied", { extra: { reason: "policy" }, code: "SERVER_ERROR" });
  assert.equal(rejected.message, "permission denied");
  assert.deepEqual(rejected.extra, { reason: "policy" });
  assert.equal(rejected.unknownOutcome, false);
  assert.equal(isUnknownOutcomeError(rejected), false);

  const disconnected = makeRpcError("connection lost", { unknownOutcome: true, code: "WS_CLOSED" });
  assert.equal(disconnected.unknownOutcome, true);
  assert.equal(disconnected.code, "WS_CLOSED");
  assert.equal(isUnknownOutcomeError(disconnected), true);

  assert.equal(isUnknownOutcomeError(new Error("plain")), false);
  assert.equal(isUnknownOutcomeError(null), false);
});
