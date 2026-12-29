import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/prompt_state.js", import.meta.url)),
  "utf8"
);
const {
  promptKey,
  createPromptState,
  defaultAskOptionId,
  buildAskPayload,
  setSessionPrompts,
  addPrompt,
  dropSessionPrompts,
  markPromptDone,
  beginPromptSubmit,
  resolvePromptSubmit,
  markSubmittingUnknownOnDisconnect,
} = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

test("promptKey isolates identical IDs across sessions and kinds", () => {
  assert.notEqual(promptKey("s1", "approval", "id1"), promptKey("s2", "approval", "id1"));
  assert.notEqual(promptKey("s1", "approval", "id1"), promptKey("s1", "ask", "id1"));
});

test("setSessionPrompts and addPrompt handle duplicates, empty snapshots, and metadata updates without duplicating", () => {
  let state = createPromptState();
  state = setSessionPrompts(state, "approval", "s1", [
    { id: "a1", tool: "bash", command: "ls" },
    { id: "a1", tool: "bash", command: "ls dup" },
    null,
    { tool: "missing_id" },
  ]);
  assert.equal(state.approvals.length, 1);
  assert.equal(state.approvals[0].item.command, "ls");

  // Adding same (session, id) merges metadata instead of duplicating
  state = addPrompt(state, "approval", "s1", { id: "a1", tool: "bash", command: "ls -la", risk: "low" });
  assert.equal(state.approvals.length, 1);
  assert.equal(state.approvals[0].item.command, "ls -la");
  assert.equal(state.approvals[0].item.risk, "low");

  // Another session with same id stays isolated
  state = addPrompt(state, "approval", "s2", { id: "a1", tool: "write_file" });
  assert.equal(state.approvals.length, 2);

  // Empty snapshot for s1 clears only s1, keeping s2 intact
  state = setSessionPrompts(state, "approval", "s1", []);
  assert.equal(state.approvals.length, 1);
  assert.equal(state.approvals[0].session, "s2");
});

test("markPromptDone uses explicit session, handles unique legacy sessionless done, and flags ambiguity", () => {
  let state = createPromptState();
  state = addPrompt(state, "approval", "s1", { id: "shared-id", tool: "bash" });
  state = addPrompt(state, "approval", "s2", { id: "shared-id", tool: "write_file" });

  // Ambiguous sessionless done must NOT delete either entry and must request resync
  const ambiguous = markPromptDone(state, "approval", "shared-id");
  assert.equal(ambiguous.needsResync, true);
  assert.equal(ambiguous.removed.length, 0);
  assert.equal(ambiguous.state.approvals.length, 2);

  // Explicit session deletes only that session's entry
  const explicit = markPromptDone(state, "approval", "shared-id", "s1");
  assert.equal(explicit.needsResync, false);
  assert.equal(explicit.removed.length, 1);
  assert.equal(explicit.removed[0].session, "s1");
  assert.equal(explicit.state.approvals.length, 1);
  assert.equal(explicit.state.approvals[0].session, "s2");

  // Unique sessionless legacy done removes the sole match cleanly
  const unique = markPromptDone(explicit.state, "approval", "shared-id");
  assert.equal(unique.needsResync, false);
  assert.equal(unique.removed.length, 1);
  assert.equal(unique.removed[0].session, "s2");
  assert.equal(unique.state.approvals.length, 0);
});

test("submit lifecycle guards double-click, ignores stale submitSeq and done-before-ack, and recovers unknown after reconnect snapshot", () => {
  let state = createPromptState();
  state = addPrompt(state, "approval", "s1", { id: "a1", tool: "bash" });

  // First click accepted
  const first = beginPromptSubmit(state, "approval", "s1", "a1", { epoch: 2 });
  assert.equal(first.accepted, true);
  assert.equal(first.submitSeq, 1);
  state = first.state;
  assert.equal(state.approvals[0].clientSubmit, "submitting");

  // Double click while submitting is rejected
  const dupClick = beginPromptSubmit(state, "approval", "s1", "a1", { epoch: 2 });
  assert.equal(dupClick.accepted, false);

  // Disconnect on matching epoch transitions submitting -> unknown (no auto-replay)
  state = markSubmittingUnknownOnDisconnect(state, 2);
  assert.equal(state.approvals[0].clientSubmit, "unknown");

  assert.equal(beginPromptSubmit(state, "approval", "s1", "a1", { epoch: 3 }).accepted, false);
  state = setSessionPrompts(state, "approval", "s1", [{ id: "a1", tool: "bash" }]);
  // Late rejection from stale submitSeq after authoritative snapshot and retry is ignored
  const retry = beginPromptSubmit(state, "approval", "s1", "a1", { epoch: 3 });
  assert.equal(retry.accepted, true);
  assert.equal(retry.submitSeq, 2);
  state = retry.state;
  state = resolvePromptSubmit(state, "approval", "s1", "a1", 1, { outcome: "rejected", error: "late" });
  assert.equal(state.approvals[0].clientSubmit, "submitting");

  // Explicit server rejection allows user to choose again
  state = resolvePromptSubmit(state, "approval", "s1", "a1", 2, { outcome: "rejected", error: "bad decision" });
  assert.equal(state.approvals[0].clientSubmit, "rejected");
  assert.equal(state.approvals[0].lastError, "bad decision");

  // Reconnect snapshot showing item still pending turns unknown back to idle
  const third = beginPromptSubmit(state, "approval", "s1", "a1", { epoch: 3 });
  state = markSubmittingUnknownOnDisconnect(third.state, 3);
  assert.equal(state.approvals[0].clientSubmit, "unknown");
  state = setSessionPrompts(state, "approval", "s1", [{ id: "a1", tool: "bash" }]);
  assert.equal(state.approvals[0].clientSubmit, "idle");
  assert.equal(state.approvals[0].lastError, null);

  // Done arriving before ack safely discards late ack
  const fourth = beginPromptSubmit(state, "approval", "s1", "a1", { epoch: 4 });
  state = markPromptDone(fourth.state, "approval", "a1", "s1").state;
  assert.equal(state.approvals.length, 0);
  state = resolvePromptSubmit(state, "approval", "s1", "a1", fourth.submitSeq, { outcome: "acknowledged" });
  assert.equal(state.approvals.length, 0);
});

test("dropSessionPrompts only removes local view for target session", () => {
  let state = createPromptState();
  state = addPrompt(state, "ask", "s1", { id: "q1", question: "Continue?" });
  state = addPrompt(state, "ask", "s2", { id: "q2", question: "Deploy?" });
  state = dropSessionPrompts(state, "ask", "s1");
  assert.equal(state.asks.length, 1);
  assert.equal(state.asks[0].session, "s2");
});

test("defaultAskOptionId and buildAskPayload validate options, custom text, and skip flags", () => {
  const ask = {
    id: "q1",
    allowCustom: true,
    allowSkip: true,
    options: [
      { id: "opt-a", label: "A" },
      { id: "opt-b", label: "B", recommended: true },
    ],
  };
  assert.equal(defaultAskOptionId(ask), "opt-b");
  assert.equal(defaultAskOptionId({ options: [{ id: "only" }] }), "only");
  assert.equal(defaultAskOptionId({ options: [] }), "");

  assert.deepEqual(buildAskPayload("s1", ask, { mode: "option", optionId: "opt-a" }), {
    session: "s1",
    ask: "q1",
    outcome: "answer",
    option: "opt-a",
  });
  assert.equal(buildAskPayload("s1", ask, { mode: "option", optionId: "unknown" }), null);
  assert.deepEqual(buildAskPayload("s1", ask, { mode: "custom", customText: "  hello  " }), {
    session: "s1",
    ask: "q1",
    outcome: "custom",
    text: "hello",
  });
  assert.equal(buildAskPayload("s1", ask, { mode: "custom", customText: "   " }), null);
  assert.equal(buildAskPayload("s1", { ...ask, allowCustom: false }, { mode: "custom", customText: "hi" }), null);
  assert.deepEqual(buildAskPayload("s1", ask, { mode: "skip" }), {
    session: "s1",
    ask: "q1",
    outcome: "skip",
  });
  assert.equal(buildAskPayload("s1", { ...ask, allowSkip: false }, { mode: "skip" }), null);
});
