// @ts-check
/**
 * 实时听写前端纯状态机（0045）：
 * - 按 itemId 维护有序分句，partial 替换临时文本、final 仅定稿一次，忽略迟到 partial 与重复 final；
 * - 追踪录音开始时的草稿快照：未改动时正常结束自动插入一次；录音期间用户改过草稿则保留预览供手动插入；
 * - 取消或切换会话时立即丢弃迟到回调；异常断线保留已定稿文本供手动取回，绝不自动发送。
 */

/**
 * @typedef {"idle" | "connecting" | "recording" | "stopping" | "error"} SpeechPhase
 */

/**
 * @typedef {{
 *   phase: SpeechPhase,
 *   sessionId: string,
 *   recordingId: string,
 *   draftBaseline: string,
 *   draftEditedDuringRecording: boolean,
 *   order: string[],
 *   segments: Record<string, { text: string, finalized: boolean }>,
 *   pendingManualText: string,
 *   error: string,
 * }} SpeechDictationState
 */

/**
 * @returns {SpeechDictationState}
 */
export function createSpeechState() {
  return {
    phase: "idle",
    sessionId: "",
    recordingId: "",
    draftBaseline: "",
    draftEditedDuringRecording: false,
    order: [],
    segments: {},
    pendingManualText: "",
    error: "",
  };
}

/**
 * @param {SpeechDictationState} state
 * @param {{ sessionId: string, recordingId: string, draftText: string }} params
 * @returns {SpeechDictationState}
 */
export function beginRecording(state, { sessionId, recordingId, draftText }) {
  return {
    ...createSpeechState(),
    phase: "connecting",
    sessionId,
    recordingId,
    draftBaseline: draftText,
  };
}

/**
 * @param {SpeechDictationState} state
 * @param {string} recordingId
 * @returns {SpeechDictationState}
 */
export function onSpeechReady(state, recordingId) {
  if (state.recordingId !== recordingId || state.phase !== "connecting") {
    return state;
  }
  return { ...state, phase: "recording" };
}

/**
 * @param {SpeechDictationState} state
 * @param {string} currentDraft
 * @returns {SpeechDictationState}
 */
export function onDraftChanged(state, currentDraft) {
  if (state.phase !== "connecting" && state.phase !== "recording" && state.phase !== "stopping") {
    return state;
  }
  if (currentDraft !== state.draftBaseline) {
    return { ...state, draftEditedDuringRecording: true };
  }
  return state;
}

/**
 * @param {SpeechDictationState} state
 * @param {{ recordingId: string, itemId: string, text: string }} evt
 * @returns {SpeechDictationState}
 */
export function onSpeechPartial(state, { recordingId, itemId, text }) {
  if (!recordingId || state.recordingId !== recordingId || !itemId || typeof text !== "string") {
    return state;
  }
  if (state.phase !== "recording" && state.phase !== "stopping") {
    return state;
  }
  const existing = Object.hasOwn(state.segments, itemId) ? state.segments[itemId] : undefined;
  if (existing && existing.finalized) {
    return state; // 忽略迟到 partial
  }
  const order = existing ? state.order : [...state.order, itemId];
  return {
    ...state,
    order,
    segments: {
      ...state.segments,
      [itemId]: { text, finalized: false },
    },
  };
}

/**
 * @param {SpeechDictationState} state
 * @param {{ recordingId: string, itemId: string, text: string }} evt
 * @returns {SpeechDictationState}
 */
export function onSpeechFinal(state, { recordingId, itemId, text }) {
  if (!recordingId || state.recordingId !== recordingId || !itemId || typeof text !== "string") {
    return state;
  }
  if (state.phase !== "recording" && state.phase !== "stopping") {
    return state;
  }
  const existing = Object.hasOwn(state.segments, itemId) ? state.segments[itemId] : undefined;
  if (existing && existing.finalized) {
    return state; // 忽略重复定稿
  }
  const order = existing ? state.order : [...state.order, itemId];
  return {
    ...state,
    order,
    segments: {
      ...state.segments,
      [itemId]: { text, finalized: true },
    },
  };
}

/**
 * @param {SpeechDictationState} state
 * @returns {string}
 */
export function getPreviewText(state) {
  return state.order.map((id) => state.segments[id]?.text || "").join("");
}

/**
 * @param {SpeechDictationState} state
 * @returns {string}
 */
export function getFinalizedText(state) {
  return state.order
    .filter((id) => state.segments[id]?.finalized)
    .map((id) => state.segments[id]?.text || "")
    .join("");
}

/**
 * A local stop request is required before a normal closed event may auto-insert.
 * @param {SpeechDictationState} state
 * @param {string} recordingId
 * @returns {SpeechDictationState}
 */
export function requestSpeechStop(state, recordingId) {
  if (state.recordingId !== recordingId || state.phase !== "recording") return state;
  return { ...state, phase: "stopping" };
}

/**
 * 正常停止收到 closed 后决定：自动插入一次还是保留预览供手动插入。
 * @param {SpeechDictationState} state
 * @param {{ recordingId: string, reason: string, finalText?: string }} evt
 * @returns {{ state: SpeechDictationState, autoInsertText: string }}
 */
export function onSpeechClosed(state, { recordingId, reason, finalText }) {
  if (!recordingId || state.recordingId !== recordingId) {
    return { state, autoInsertText: "" };
  }
  const resolvedText = (finalText || getFinalizedText(state)).trim();
  if (reason === "cancelled") {
    return { state: createSpeechState(), autoInsertText: "" };
  }
  if (reason === "completed" && state.phase === "stopping" && resolvedText && !state.draftEditedDuringRecording) {
    return { state: createSpeechState(), autoInsertText: resolvedText };
  }
  return {
    state: {
      ...createSpeechState(),
      pendingManualText: resolvedText,
      error: reason === "completed" ? "" : `听写结束（${reason}），可手动插入已定稿文本`,
    },
    autoInsertText: "",
  };
}

/**
 * 异常断线：仅保留已定稿文本供手动取回，绝不自动插入或发送。
 * @param {SpeechDictationState} state
 * @param {string} recordingId
 * @param {string} message
 * @param {string} [finalText] Finalized-only text held by the bridge, if available.
 * @returns {SpeechDictationState}
 */
export function onSpeechDisconnected(state, recordingId, message, finalText) {
  if (!recordingId || state.recordingId !== recordingId) {
    return state;
  }
  return {
    ...createSpeechState(),
    phase: "error",
    pendingManualText: (finalText || getFinalizedText(state)).trim(),
    error: message || "语音连接意外断开",
  };
}

/**
 * 取消或切会话：彻底清空并让旧 recordingId 失效，丢弃一切迟到回调。
 * @returns {SpeechDictationState}
 */
export function cancelOrSwitchSession() {
  return createSpeechState();
}
