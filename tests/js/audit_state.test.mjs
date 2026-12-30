import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/audit_state.js", import.meta.url)),
  "utf8"
);
const {
  auditCoverageWarning,
  createInflightFetchRegistry,
  createAuditQueryTracker,
  beginAuditQuery,
  shouldAcceptAuditResult,
  commitAuditSlotKey,
  disposeAuditQueryTracker,
  fmtMs,
  fmtPct,
  fmtCohortVal,
  fmtCohortDelta,
  extractRadarRaw,
  packFixedRadarAxes,
  buildRadarCohort,
  fmtRadarVal,
  fmtRadarDetail,
  fmtBypassList,
  behMetrics,
} = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

test("createInflightFetchRegistry deduplicates same URL, isolates redact tiers, and cleans up cleanly on failure for retry", async () => {
  const reg = createInflightFetchRegistry();
  let calls = 0;

  let resolveFirst;
  const p1 = reg.run("/api/audit/data?session_id=s1&redact=standard", () => {
    calls += 1;
    return new Promise((r) => { resolveFirst = r; });
  });
  const p2 = reg.run("/api/audit/data?session_id=s1&redact=standard", () => {
    calls += 1;
    return Promise.resolve({ unexpected: true });
  });
  const pStrict = reg.run("/api/audit/data?session_id=s1&redact=strict", () => {
    calls += 1;
    return Promise.resolve({ tier: "strict" });
  });

  assert.equal(p1, p2);
  assert.notEqual(p1, pStrict);
  assert.equal(calls, 2);

  resolveFirst({ tier: "standard" });
  assert.deepEqual(await p1, { tier: "standard" });
  assert.deepEqual(await pStrict, { tier: "strict" });
  assert.equal(reg.size, 0);

  // Failure removes inflight entry cleanly (no unhandled rejection) and allows immediate retry
  let attempt = 0;
  await assert.rejects(
    reg.run("/api/audit/data?session_id=s2&redact=standard", async () => {
      attempt += 1;
      throw new Error("boom");
    }),
    /boom/,
  );
  // Wait a microtask to ensure cleanup settled
  await Promise.resolve();
  assert.equal(reg.size, 0);

  const retried = await reg.run("/api/audit/data?session_id=s2&redact=standard", async () => {
    attempt += 1;
    return { recovered: true };
  });
  assert.equal(attempt, 2);
  assert.deepEqual(retried, { recovered: true });
});

test("audit query tracker rejects out-of-order A/B, A->B->A, strict-vs-standard cache bleed, and disposed panels", () => {
  let tracker = createAuditQueryTracker(1);

  // Query A (session s1, standard)
  const qA1 = beginAuditQuery(tracker, { pillar: "model", scope: "session", resolvedSessionId: "s1", redact: "standard", archetype: "" });
  tracker = commitAuditSlotKey(qA1.tracker, qA1.identity);
  assert.equal(shouldAcceptAuditResult(tracker, qA1.identity), true);

  // Switch to strict redaction on same session -> invalidates cached standard slot
  const qStrict = beginAuditQuery(tracker, { pillar: "model", scope: "session", resolvedSessionId: "s1", redact: "strict", archetype: "" });
  assert.equal(qStrict.invalidateSlots.single, true);
  tracker = qStrict.tracker;
  // Stale standard response or error cannot overwrite strict view
  assert.equal(shouldAcceptAuditResult(tracker, qA1.identity), false);
  assert.equal(shouldAcceptAuditResult(tracker, qStrict.identity), true);

  // Switch A -> B -> A: original A1 identity is still stale even though queryKey matches again
  const qB = beginAuditQuery(tracker, { pillar: "model", scope: "session", resolvedSessionId: "s2", redact: "standard", archetype: "" });
  tracker = qB.tracker;
  const qA2 = beginAuditQuery(tracker, { pillar: "model", scope: "session", resolvedSessionId: "s1", redact: "standard", archetype: "" });
  tracker = qA2.tracker;
  assert.equal(shouldAcceptAuditResult(tracker, qA1.identity), false);
  assert.equal(shouldAcceptAuditResult(tracker, qB.identity), false);
  assert.equal(shouldAcceptAuditResult(tracker, qA2.identity), true);

  // Dispose invalidates current active query
  tracker = disposeAuditQueryTracker(tracker);
  assert.equal(shouldAcceptAuditResult(tracker, qA2.identity), false);
});

test("formatters render valid zero faithfully and never disguise null/undefined/NaN/Infinity as zero", () => {
  assert.equal(fmtMs(0), "0ms");
  assert.equal(fmtMs(450), "450ms");
  assert.equal(fmtMs(1500), "1.5s");
  assert.equal(fmtMs(65000), "1m05s");
  assert.equal(fmtMs(null), "—");
  assert.equal(fmtMs(undefined), "—");
  assert.equal(fmtMs(NaN), "—");
  assert.equal(fmtMs(Infinity), "—");

  assert.equal(fmtPct(0), "0.0%");
  assert.equal(fmtPct(1), "100.0%");
  assert.equal(fmtPct(null), "—");
  assert.equal(fmtPct(NaN), "—");
  assert.equal(fmtPct(-Infinity), "—");

  assert.equal(fmtCohortVal(0, "pct"), "0.0%");
  assert.equal(fmtCohortVal(0, "int"), "0");
  assert.equal(fmtCohortVal(0, "ms"), "0ms");
  assert.equal(fmtCohortVal(0, "ratio"), "0.00×");
  assert.equal(fmtCohortVal(null, "pct"), "—");
  assert.equal(fmtCohortVal(NaN, "int"), "—");
  assert.equal(fmtCohortVal(Infinity, "score"), "—");

  assert.equal(fmtCohortDelta({ delta: 0, unit: "pct" }), "0.0pp");
  assert.equal(fmtCohortDelta({ delta: 0.05, unit: "pct" }), "+5.0pp");
  assert.equal(fmtCohortDelta({ delta: -2000, unit: "ms" }), "-2.0s");
  assert.equal(fmtCohortDelta({ delta: null, unit: "pct" }), "—");
  assert.equal(fmtCohortDelta({ delta: NaN, unit: "int" }), "—");
});

test("radar extraction, cohort packing, behMetrics, and fmtBypassList handle zero/missing/legacy fields without mutating input", () => {
  const input = Object.freeze({
    calls: 4,
    prompt_tokens: 1000,
    cached_tokens: 500,
    behavior: Object.freeze({
      valid_tool_calls: 10,
      hard_call_errors: 0,
      tool_requests: 5,
      todo_only_requests: 1, // legacy field when meta_only_requests is absent
      emitted_tools: 10,
      completion_tokens: 200,
      reasoning_tokens: 0,
      read_calls: 0,
      read_ranged_calls: 0,
      compliance_checks: 2,
      tool_bypass_count: 0,
      skill_bypass_count: 0,
      generation_ms: 500,
      generation_tokens: 100,
    }),
  });

  const raw = extractRadarRaw(input);
  assert.deepEqual(raw.call_accuracy, [10, 10, 1]);
  assert.deepEqual(raw.step_efficiency, [4, 5, 0.8]);
  assert.deepEqual(raw.batch, [10, 5, 2]);
  assert.deepEqual(raw.thinking_restraint, [200, 200, 1]);
  assert.deepEqual(raw.read_restraint, [0, 0, null]); // zero denominator stays null
  assert.deepEqual(raw.instruction_following, [2, 2, 1]);

  const packed = packFixedRadarAxes(raw);
  const readAxis = packed.find((a) => a.key === "read_restraint");
  assert.equal(fmtRadarVal(readAxis), "—");
  assert.equal(fmtRadarDetail(readAxis), "暂无样本");
  const compAxis = packed.find((a) => a.key === "instruction_following");
  assert.equal(compAxis.lowSample, true);
  assert.equal(fmtRadarVal(compAxis), "100.0%*");

  const cohort = buildRadarCohort({ "model-a": input, "model-b": input, unknown: input });
  assert.equal(cohort.modelCount, 2);
  assert.ok(cohort.baseline);

  const m = behMetrics(input.behavior);
  assert.equal(m.toolsPerStep, 2);
  assert.equal(m.reasTokShare, 0);
  assert.equal(m.readRangedRate, null);
  assert.equal(m.tps, 200);

  // Stable tie-breaker sort on equal counts
  assert.equal(fmtBypassList({ zebra: 2, alpha: 2, top: 5 }), "top 5 次、alpha 2 次、zebra 2 次");
});


test("audit coverage warning distinguishes partial, unknown and complete", () => {
  assert.equal(auditCoverageWarning({ status: "complete" }), null);
  assert.equal(auditCoverageWarning(undefined), null);
  assert.match(auditCoverageWarning({ status: "unknown" }), /覆盖范围未知/);
  const partial = auditCoverageWarning({ status: "partial", skipped_sessions: 2, omitted_by_limit: 7, sources_changed: 1, incomplete_tail: true });
  assert.match(partial, /跳过 2 个会话/);
  assert.match(partial, /数量上限 7 条/);
  assert.match(partial, /1 个日志在扫描期间变化/);
  assert.match(partial, /末尾记录尚不完整/);
  assert.match(partial, /刷新或缩小统计范围/);
});
