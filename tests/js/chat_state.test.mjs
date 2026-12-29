import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/chat_state.js", import.meta.url)),
  "utf8"
);
const {
  createChatState,
  shouldAcceptOpenReply,
  shouldAcceptResyncSnapshot,
  reduceSnapshot,
  reduceUnchangedOpen,
  reduceStreamEvent,
  resolvePendingSubmit,
  clearPendingSubmit,
} = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

test("late open RPC reply is rejected when openSeq has advanced", () => {
  assert.equal(shouldAcceptOpenReply(3, 2), false);
  assert.equal(shouldAcceptOpenReply(3, 3), true);
});

test("late resync snapshot cannot overwrite a different open generation or newer stream", () => {
  const request = {session: "s1", openSeq: 2};
  const current = {...createChatState(), session: "s1", openSeq: 2, streamRev: 7};
  const snapshot = {meta: {id: "s1"}, items: [], streamRev: 8};
  assert.equal(shouldAcceptResyncSnapshot({...current, session: "s2"}, request, snapshot), false);
  assert.equal(shouldAcceptResyncSnapshot({...current, session: ""}, request, snapshot), false);
  // s1 -> s2 -> s1: session id matches but original open is obsolete.
  assert.equal(shouldAcceptResyncSnapshot({...current, openSeq: 4}, request, snapshot), false);
  assert.equal(shouldAcceptResyncSnapshot(current, request, {...snapshot, items: null}), false);
  assert.equal(shouldAcceptResyncSnapshot(current, request, {...snapshot, meta: {id: "s2"}}), false);
  assert.equal(shouldAcceptResyncSnapshot(current, request, {...snapshot, streamRev: 6}), false);
  assert.equal(shouldAcceptResyncSnapshot(current, request, snapshot), true);
});

test("reduceSnapshot resets pendingSubmit only when switching to another session", () => {
  let state = createChatState();
  state.pendingSubmit = { signature: "s1\0chat\0hi\0", requestId: "req-1" };

  // Same session reconnect snapshot preserves pendingSubmit
  const same = reduceSnapshot(
    { ...state, session: "s1" },
    { meta: { id: "s1", running: true }, version: 5, streamRev: 12 },
    { previous: "s1" }
  );
  assert.equal(same.sessionChanged, false);
  assert.equal(same.clearedPendingSubmit, false);
  assert.deepEqual(same.state.pendingSubmit, { signature: "s1\0chat\0hi\0", requestId: "req-1" });
  assert.equal(same.state.version, 5);
  assert.equal(same.state.streamRev, 12);
  assert.equal(same.state.running, true);

  // Switching to s2 clears stale pendingSubmit
  const switched = reduceSnapshot(
    same.state,
    { meta: { id: "s2", running: false }, version: 1, streamRev: 0 },
    { previous: "s1" }
  );
  assert.equal(switched.sessionChanged, true);
  assert.equal(switched.clearedPendingSubmit, true);
  assert.equal(switched.state.session, "s2");
  assert.equal(switched.state.pendingSubmit, null);
  assert.equal(switched.state.running, false);
});

test("reduceUnchangedOpen updates version and streamRev without dropping pendingSubmit", () => {
  const base = {
    ...createChatState(),
    session: "s1",
    version: 3,
    streamRev: 7,
    pendingSubmit: { signature: "sig", requestId: "req-1" },
    running: false,
  };
  const next = reduceUnchangedOpen(base, {
    version: 4,
    streamRev: 8,
    meta: { id: "s1", running: true },
  });
  assert.equal(next.version, 4);
  assert.equal(next.streamRev, 8);
  assert.equal(next.running, true);
  assert.deepEqual(next.pendingSubmit, { signature: "sig", requestId: "req-1" });
});

test("reduceStreamEvent drops duplicate/stale frames and triggers resync on rev gap", () => {
  let state = {
    ...createChatState(),
    session: "s1",
    version: 10,
    streamRev: 5,
    running: true,
  };

  // Duplicate rev=5 -> dropped
  const dup = reduceStreamEvent(state, { type: "delta", rev: 5, id: "m1", text: "dup" });
  assert.equal(dup.action, "drop_stale");
  assert.equal(dup.state.version, 10);
  assert.equal(dup.state.streamRev, 5);

  // Older rev=3 -> dropped
  const old = reduceStreamEvent(state, { type: "item", rev: 3, item: { id: "m0" } });
  assert.equal(old.action, "drop_stale");

  // Consecutive rev=6 -> applied & version incremented & prefetch invalidated
  const ok = reduceStreamEvent(state, { type: "delta", rev: 6, id: "m1", text: "next" });
  assert.equal(ok.action, "apply");
  assert.equal(ok.invalidatePrefetch, true);
  assert.equal(ok.state.streamRev, 6);
  assert.equal(ok.state.version, 11);
  state = ok.state;

  // Gap rev=9 (skipped 7, 8) -> triggers resync without mutating version/streamRev
  const gap = reduceStreamEvent(state, { type: "item", rev: 9, item: { id: "m2" } });
  assert.equal(gap.action, "resync");
  assert.equal(gap.state.streamRev, 6);
  assert.equal(gap.state.version, 11);
});

test("reduceStreamEvent detects running->finished transition and resets state on closed", () => {
  const runningState = {
    ...createChatState(),
    session: "s1",
    version: 4,
    streamRev: 9,
    pendingSubmit: { signature: "sig", requestId: "req-9" },
    running: true,
  };

  // meta running: true -> false marks finished once
  const done = reduceStreamEvent(runningState, { type: "meta", meta: { id: "s1", running: false } });
  assert.equal(done.action, "apply");
  assert.equal(done.finished, true);
  assert.equal(done.state.running, false);

  // Duplicate terminal meta running: false -> false does NOT re-trigger finished
  const dupDone = reduceStreamEvent(done.state, { type: "meta", meta: { id: "s1", running: false } });
  assert.equal(dupDone.finished, false);

  // closed event clears session, streamRev, and pendingSubmit
  const closed = reduceStreamEvent(runningState, { type: "closed", text: "session closed" });
  assert.equal(closed.action, "apply");
  assert.equal(closed.state.session, "");
  assert.equal(closed.state.streamRev, 0);
  assert.equal(closed.state.pendingSubmit, null);
  assert.equal(closed.state.running, false);
});

test("pendingSubmit reuses requestId on same-signature retry and only clears matching requestId", () => {
  let seq = 0;
  const makeId = () => `req-${++seq}`;

  const first = resolvePendingSubmit(null, "s1\0chat\0hello\0", makeId);
  assert.deepEqual(first, { signature: "s1\0chat\0hello\0", requestId: "req-1" });

  // Offline retry with same signature reuses req-1
  const retry = resolvePendingSubmit(first, "s1\0chat\0hello\0", makeId);
  assert.deepEqual(retry, { signature: "s1\0chat\0hello\0", requestId: "req-1" });

  // Different signature allocates req-2
  const edited = resolvePendingSubmit(retry, "s1\0chat\0hello world\0", makeId);
  assert.deepEqual(edited, { signature: "s1\0chat\0hello world\0", requestId: "req-2" });

  // Stale completion for req-1 must NOT clear req-2
  assert.deepEqual(clearPendingSubmit(edited, "req-1"), edited);
  // Matching completion for req-2 clears pendingSubmit
  assert.equal(clearPendingSubmit(edited, "req-2"), null);
});
