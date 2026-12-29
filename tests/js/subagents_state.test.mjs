import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/subagents_state.js", import.meta.url)),
  "utf8"
);
const {
  normalizeStatus,
  normalizeRecentTools,
  normalizeRow,
  buildSubagentTopology,
  findFocusRow,
  reconcileSelection,
  syncElapsedBase,
  computeDisplayElapsed,
  shouldAcceptSubagentPoll,
} = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

test("normalizeRow preserves backend status/worktree/pending_settlement/stale facts and maps unknown statuses safely", () => {
  const unknownRow = normalizeRow({
    id: "c1",
    status: "custom_gate_wait",
    elapsed: 0,
    duration: null,
    tokens: 0,
    worktree_id: "wt-abc1234567",
    worktree_state: "dirty",
    pending_settlement: true,
    stale: true,
    stale_reason: "base moved",
    parent_id: "p0",
    reviewer_of: "c0",
    depends_on: ["d1", ""],
  });

  assert.equal(unknownRow.status, "unknown");
  assert.equal(unknownRow.rawStatus, "custom_gate_wait");
  assert.equal(unknownRow.state, "custom_gate_wait");
  assert.equal(unknownRow.elapsed, 0);
  assert.equal(unknownRow.duration, null);
  assert.equal(unknownRow.tokens, 0);
  assert.equal(unknownRow.worktree_state, "dirty");
  assert.equal(unknownRow.pendingSettlement, true);
  assert.equal(unknownRow.stale, true);
  assert.equal(unknownRow.staleReason, "base moved");
  assert.equal(unknownRow.parentId, "p0");
  assert.equal(unknownRow.reviewerOf, "c0");
  assert.deepEqual(unknownRow.dependsOn, ["d1"]);

  assert.equal(normalizeStatus("pending_settlement"), "pending_settlement");
  assert.equal(normalizeStatus(""), "");

  // Missing fields do not throw
  const minimal = normalizeRow({});
  assert.equal(minimal.id, "");
  assert.equal(minimal.label, "subagent");
  assert.equal(minimal.elapsed, null);
  assert.deepEqual(minimal.recentTools, []);

  // Recent tools capped at MAX_RECENT_TOOLS (6)
  const many = Array.from({ length: 10 }, (_, i) => ({ name: `t${i}`, status: i % 2 ? "error" : "running" }));
  assert.equal(normalizeRecentTools(many).length, 6);
  assert.equal(normalizeRecentTools(many)[0].name, "t4");
});

test("buildSubagentTopology handles orphans, missing dependencies, self-loops, and cycles without infinite recursion", () => {
  const topo = buildSubagentTopology([
    { id: "a", parentId: "b", dependsOn: ["missing-dep"] },
    { id: "b", parentId: "a" }, // 2-node cycle a <-> b
    { id: "c", parentId: "ghost-parent", reviewerOf: "missing-rev" }, // orphan
    { id: "self", parentId: "self" }, // self-loop
    { id: "root", parentId: "" },
    { id: "child", parentId: "root", dependsOn: ["root"] },
  ]);

  assert.equal(topo.nodeCount, 6);
  assert.equal(topo.hasCycle, true);
  assert.ok(topo.cycleNodeIds.includes("a"));
  assert.ok(topo.cycleNodeIds.includes("b"));
  assert.ok(topo.cycleNodeIds.includes("self"));
  assert.deepEqual(topo.orphanIds, ["c"]);
  assert.equal(topo.unknownLinks.length, 3);
  assert.equal(topo.depthById.get("root"), 0);
  assert.equal(topo.depthById.get("child"), 1);
});

test("findFocusRow and reconcileSelection handle duplicate labels, pending focus, missing rows, and session switches", () => {
  const rows = [
    { id: "1", label: "worker", status: "completed" },
    { id: "2", label: "worker", status: "running" },
    { id: "3", label: "reviewer", status: "idle" },
  ];

  // Duplicate label prefers running row
  assert.equal(findFocusRow(rows, { label: "worker" })?.id, "2");
  // Exact id takes precedence
  assert.equal(findFocusRow(rows, { id: "1", label: "worker" })?.id, "1");

  // Pending focus resolves when matching row arrives
  const resolved = reconcileSelection(rows, {
    session: "s1",
    selectedId: "",
    pendingFocus: { label: "worker", session: "s1" },
  });
  assert.equal(resolved.selectedId, "2");
  assert.equal(resolved.focusedRowId, "2");
  assert.equal(resolved.pendingFocus, null);

  // Pending focus for another session is cleared rather than mis-applied
  const wrongSession = reconcileSelection(rows, {
    session: "s2",
    selectedId: "gone-id",
    pendingFocus: { label: "worker", session: "s1" },
  });
  assert.equal(wrongSession.selectedId, "");
  assert.equal(wrongSession.pendingFocus, null);

  // Unmatched target in same session remains pending
  const waiting = reconcileSelection(rows, {
    session: "s1",
    selectedId: "3",
    pendingFocus: { id: "future-id", session: "s1" },
  });
  assert.equal(waiting.selectedId, "3");
  assert.deepEqual(waiting.pendingFocus, { id: "future-id", session: "s1" });
});

test("elapsed clock advances only while running and freezes immediately on terminal state", () => {
  const runningRow = { id: "r1", status: "running", elapsed: 10, duration: null };
  let base = syncElapsedBase(new Map(), [runningRow], 1000);
  assert.equal(computeDisplayElapsed(base, runningRow, 3500), 12.5);

  // Transition to completed freezes at duration (or elapsed) and drops running base
  const doneRow = { id: "r1", status: "completed", elapsed: 12.5, duration: 12.8 };
  base = syncElapsedBase(base, [doneRow], 4000);
  assert.equal(base.size, 0);
  assert.equal(computeDisplayElapsed(base, doneRow, 99999), 12.8);
});

test("shouldAcceptSubagentPoll rejects late A->B->A trace replies with stale epoch or detached container", () => {
  // Active matching session & epoch -> accepted
  assert.equal(
    shouldAcceptSubagentPoll({
      active: true,
      runnerSession: "s1",
      runnerEpoch: 1,
      ctrlSession: "s1",
      ctrlEpoch: 1,
      isConnected: true,
    }),
    true,
  );

  // A -> B -> A: session matches "s1" again, but epoch advanced to 3 -> rejected!
  assert.equal(
    shouldAcceptSubagentPoll({
      active: true,
      runnerSession: "s1",
      runnerEpoch: 1,
      ctrlSession: "s1",
      ctrlEpoch: 3,
      isConnected: true,
    }),
    false,
  );

  // Detached container -> rejected
  assert.equal(
    shouldAcceptSubagentPoll({
      active: true,
      runnerSession: "s1",
      runnerEpoch: 3,
      ctrlSession: "s1",
      ctrlEpoch: 3,
      isConnected: false,
    }),
    false,
  );
});
