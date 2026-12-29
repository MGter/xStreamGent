import assert from "node:assert/strict";
import test from "node:test";

import {
  beginRecording,
  cancelOrSwitchSession,
  createSpeechState,
  getPreviewText,
  onDraftChanged,
  onSpeechClosed,
  onSpeechDisconnected,
  onSpeechFinal,
  onSpeechPartial,
  onSpeechReady,
  requestSpeechStop,
} from "../../src/xsgent/web/static/js/speech_state.js";

test("ordered partial replacement, idempotent final, and auto-insert when draft unchanged", () => {
  let st = beginRecording(createSpeechState(), {
    sessionId: "s-1",
    recordingId: "r-1",
    draftText: "原有草稿",
  });
  st = onSpeechReady(st, "r-1");
  st = onSpeechPartial(st, { recordingId: "r-1", itemId: "i1", text: "你好" });
  st = onSpeechPartial(st, { recordingId: "r-1", itemId: "i1", text: "你好世界" });
  assert.equal(getPreviewText(st), "你好世界");

  st = onSpeechFinal(st, { recordingId: "r-1", itemId: "i1", text: "你好，世界。" });
  // 迟到 partial 与重复 final 必须忽略
  st = onSpeechPartial(st, { recordingId: "r-1", itemId: "i1", text: "迟到" });
  st = onSpeechFinal(st, { recordingId: "r-1", itemId: "i1", text: "重复" });
  assert.equal(getPreviewText(st), "你好，世界。");

  st = requestSpeechStop(st, "r-1");
  const closed = onSpeechClosed(st, { recordingId: "r-1", reason: "completed" });
  assert.equal(closed.autoInsertText, "你好，世界。");
  assert.equal(closed.state.phase, "idle");
});

test("edited draft during recording preserves manual preview instead of auto-inserting", () => {
  let st = beginRecording(createSpeechState(), {
    sessionId: "s-1",
    recordingId: "r-2",
    draftText: "A",
  });
  st = onSpeechReady(st, "r-2");
  st = onDraftChanged(st, "A + 用户手打");
  st = onSpeechFinal(st, { recordingId: "r-2", itemId: "i1", text: "语音文本" });

  st = onDraftChanged(st, "A"); // even reverting an edit must not restore auto-insertion
  st = requestSpeechStop(st, "r-2");
  const closed = onSpeechClosed(st, { recordingId: "r-2", reason: "completed" });
  assert.equal(closed.autoInsertText, "");
  assert.equal(closed.state.pendingManualText, "语音文本");
});

test("cancel/switch discards late callbacks and disconnect keeps finalized text only", () => {
  let st = beginRecording(createSpeechState(), {
    sessionId: "s-1",
    recordingId: "r-3",
    draftText: "",
  });
  st = onSpeechReady(st, "r-3");
  st = onSpeechFinal(st, { recordingId: "r-3", itemId: "i1", text: "已定稿。" });
  st = onSpeechPartial(st, { recordingId: "r-3", itemId: "i2", text: "未定稿" });

  const disc = onSpeechDisconnected(st, "r-3", "网络断开");
  assert.equal(disc.phase, "error");
  assert.equal(disc.pendingManualText, "已定稿。");

  const cleared = cancelOrSwitchSession();
  const afterLate = onSpeechFinal(cleared, {
    recordingId: "r-3",
    itemId: "i3",
    text: "迟到句",
  });
  assert.equal(getPreviewText(afterLate), "");
});

test("spontaneous completion or timeout remains manual; stale ids and special item ids are safe", () => {
  let st = beginRecording(createSpeechState(), { sessionId: "sess", recordingId: "record1", draftText: "" });
  st = onSpeechReady(st, "record1");
  st = onSpeechFinal(st, { recordingId: "record1", itemId: "__proto__", text: "safe" });
  assert.equal(getPreviewText(st), "safe");
  const early = onSpeechClosed(st, { recordingId: "record1", reason: "completed" });
  assert.equal(early.autoInsertText, "");
  assert.equal(early.state.pendingManualText, "safe");
  const stopping = requestSpeechStop(st, "record1");
  assert.equal(requestSpeechStop(st, "wrong"), st);
  const timedOut = onSpeechClosed(stopping, { recordingId: "record1", reason: "timeout", finalText: "final" });
  assert.equal(timedOut.autoInsertText, "");
  assert.equal(timedOut.state.pendingManualText, "final");
  const disconnected = onSpeechDisconnected(stopping, "record1", "error", "confirmed");
  assert.equal(disconnected.pendingManualText, "confirmed");
  assert.equal(onSpeechClosed(createSpeechState(), { recordingId: "", reason: "completed", finalText: "late" }).autoInsertText, "");
});
