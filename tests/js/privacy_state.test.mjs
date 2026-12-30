import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const stateSrc = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/privacy_state.js", import.meta.url)),
  "utf8"
);
const panelSrc = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/privacy_panel.js", import.meta.url)),
  "utf8"
);
const {
  createPrivacyStatsState,
  reducePrivacyEvent,
  switchPrivacyStatsSession,
} = await import("data:text/javascript;base64," + Buffer.from(stateSrc).toString("base64"));

test("R46/R47: deduplicates request_sent and tool_restored events by request_id/attempt_id/call_id", () => {
  let st = createPrivacyStatsState({ sessionId: "sess_1", enabled: false });
  const ev = {
    type: "privacy/request_sent",
    session_id: "sess_1",
    request_id: "req_1",
    attempt_id: "att_1",
    call_site: "main_turn",
    provider: "openai",
    protocol: "chat_completions",
    scope_generation: 1,
    counts: { project: 2, api_key_sk: 1, workspace: 1 },
    total_hits: 4,
    secret_hits: 1,
    project_hits: 2,
    timestamp: 1700000000,
  };
  st = reducePrivacyEvent(st, ev);
  // 重放同一事件不得重复累加
  st = reducePrivacyEvent(st, ev);
  assert.equal(st.totalRequestsSent, 1);
  assert.equal(st.totalHits, 4);
  assert.equal(st.secretHits, 1);
  assert.equal(st.projectHits, 2);
  assert.equal(st.categoryCounts.project, 2);

  // 工具还原事件按 call_id 幂等去重
  const tr = {
    type: "privacy/tool_restored",
    session_id: "sess_1",
    call_id: "tc_1",
    tool_name: "read_file",
    restored_count: 2,
  };
  st = reducePrivacyEvent(st, tr);
  st = reducePrivacyEvent(st, tr);
  assert.equal(st.toolRestoredCount, 2);
});

test("R48: strictly isolates sessions and resets cleanly on session switch", () => {
  let st = createPrivacyStatsState({ sessionId: "sess_A", enabled: true });
  st = reducePrivacyEvent(st, {
    type: "privacy/request_sent",
    session_id: "sess_B",
    request_id: "req_other",
    attempt_id: "att_other",
    total_hits: 9,
    secret_hits: 3,
    project_hits: 2,
  });
  // 其他会话的事件被完全忽略
  assert.equal(st.totalRequestsSent, 0);
  assert.equal(st.totalHits, 0);

  st = reducePrivacyEvent(st, {
    type: "privacy/scope_reset",
    session_id: "sess_A",
    generation: 2,
  });
  assert.equal(st.scopeGeneration, 2);

  const switched = switchPrivacyStatsSession("sess_C", { enabled: false });
  assert.equal(switched.sessionId, "sess_C");
  assert.equal(switched.totalRequestsSent, 0);
  assert.equal(switched.scopeGeneration, 1);
});

test("R49/R50: privacy_panel renderer uses textContent only and never innerHTML", () => {
  const codeOnly = panelSrc.replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, "");
  assert.equal(/\binnerHTML\b/.test(codeOnly), false);
  assert.equal(/\bouterHTML\b/.test(codeOnly), false);
  assert.equal(/\binsertAdjacentHTML\b/.test(codeOnly), false);
  assert.equal(/\btextContent\b/.test(codeOnly), true);
});

test("privacy sends are not counted at check time; rejects unbound and malformed events", () => {
  let st = createPrivacyStatsState({ sessionId: "a" });
  const event = { session: "a", request_id: "req_1", attempt_id: "a_1", total_hits: 2, processing_ms: 4 };
  st = reducePrivacyEvent(st, { ...event, type: "privacy/request_checked" });
  assert.equal(st.totalRequestsChecked, 1);
  assert.equal(st.totalRequestsSent, 0);
  assert.equal(st.totalProcessingMs, 4);
  st = reducePrivacyEvent(st, { ...event, type: "privacy/request_blocked" });
  assert.equal(st.totalRequestsBlocked, 1);
  assert.equal(st.totalRequestsSent, 0);
  st = reducePrivacyEvent(st, { ...event, type: "privacy/request_sent", session_id: "other" });
  assert.equal(st.totalRequestsSent, 0);
  st = reducePrivacyEvent(st, { ...event, type: "privacy/request_sent", session: "" });
  assert.equal(st.totalRequestsSent, 0);
  st = reducePrivacyEvent(st, { ...event, type: "privacy/request_sent", attempt_id: "" });
  assert.equal(st.totalRequestsSent, 0);
  st = reducePrivacyEvent(st, { ...event, type: "privacy/request_sent", counts: { project: 2, "raw private text": 99, host: -3 } });
  assert.equal(st.totalRequestsSent, 1);
  assert.deepEqual(st.categoryCounts, { project: 2 });
  assert.equal(JSON.stringify(st).includes("raw private text"), false);
  st = reducePrivacyEvent(st, { type: "privacy/status", session: "a", enabled: true });
  assert.equal(st.enabled, true);
  st = reducePrivacyEvent(st, { type: "privacy/status", session: "a", enabled: false });
  assert.equal(st.enabled, false);
  assert.equal(st.statusKnown, true);
});
