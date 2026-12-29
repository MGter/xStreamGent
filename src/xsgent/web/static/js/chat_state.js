// @ts-check
// ChatPane 纯状态归约器（0038 38-W1：无 DOM/网络副作用，与 ChatPane 真实处理入口共享单一真源）

/**
 * @typedef {{ signature: string, requestId: string }} PendingSubmit
 * @typedef {{
 *   session: string,
 *   version: number,
 *   streamRev: number,
 *   openSeq: number,
 *   pendingSubmit: PendingSubmit | null,
 *   running: boolean,
 * }} ChatPaneState
 */

/**
 * 创建初始会话面板纯状态。
 * @returns {ChatPaneState}
 */
export function createChatState() {
  return {
    session: "",
    version: 0,
    streamRev: 0,
    openSeq: 0,
    pendingSubmit: null,
    running: false,
  };
}

/**
 * 校验迟到的 session.open / session.new RPC 响应是否仍属于当前最新打开序号。
 * @param {number} currentOpenSeq
 * @param {number} replySeq
 * @returns {boolean}
 */
export function shouldAcceptOpenReply(currentOpenSeq, replySeq) {
  return Number(replySeq) === Number(currentOpenSeq);
}

/**
 * 拒绝会话/打开代次不匹配、结构错误或落后于已交付事件的 resync 快照。
 * @param {ChatPaneState} current
 * @param {{session: string, openSeq: number}} request
 * @param {any} snapshot
 * @returns {boolean}
 */
export function shouldAcceptResyncSnapshot(current, request, snapshot) {
  return Boolean(
    current.session &&
    current.session === request.session &&
    shouldAcceptOpenReply(current.openSeq, request.openSeq) &&
    snapshot?.meta?.id === request.session &&
    Array.isArray(snapshot.items) &&
    Number.isSafeInteger(snapshot.streamRev) &&
    snapshot.streamRev >= current.streamRev
  );
}

/**
 * 将完整会话快照归约到下一状态；跨会话切换时清理旧会话待提交去重状态。
 * @param {ChatPaneState} state
 * @param {any} snapshot
 * @param {{ previous?: string }} [opts]
 * @returns {{ state: ChatPaneState, sessionChanged: boolean, clearedPendingSubmit: boolean }}
 */
export function reduceSnapshot(state, snapshot, { previous = state.session } = {}) {
  const nextSession = String(snapshot?.meta?.id ?? "");
  const sessionChanged = Boolean(previous && previous !== nextSession);
  const clearedPendingSubmit = Boolean(sessionChanged && state.pendingSubmit !== null);
  return {
    state: {
      ...state,
      session: nextSession,
      version: Number(snapshot?.version ?? 0),
      streamRev: Number(snapshot?.streamRev ?? 0),
      pendingSubmit: sessionChanged ? null : state.pendingSubmit,
      running: Boolean(snapshot?.meta?.running),
    },
    sessionChanged,
    clearedPendingSubmit,
  };
}

/**
 * 服务端确认缓存版本未变（unchanged）时的状态同步。
 * @param {ChatPaneState} state
 * @param {any} reply
 * @returns {ChatPaneState}
 */
export function reduceUnchangedOpen(state, reply) {
  return {
    ...state,
    version: reply?.version ?? state.version,
    streamRev: Number(reply?.streamRev ?? state.streamRev ?? 0),
    running: Boolean(reply?.meta?.running),
  };
}

/**
 * 归约服务端推送的单条会话流事件，判定丢弃过期帧、触发断流重同步或推进状态。
 * @param {ChatPaneState} state
 * @param {any} event
 * @returns {{
 *   action: "apply" | "drop_stale" | "resync",
 *   state: ChatPaneState,
 *   invalidatePrefetch: boolean,
 *   finished: boolean,
 * }}
 */
export function reduceStreamEvent(state, event) {
  const type = String(event?.type ?? "");
  let nextStreamRev = state.streamRev;

  if ((type === "item" || type === "delta") && typeof event?.rev === "number") {
    if (event.rev <= state.streamRev) {
      return { action: "drop_stale", state, invalidatePrefetch: false, finished: false };
    }
    if (state.streamRev > 0 && event.rev > state.streamRev + 1) {
      return { action: "resync", state, invalidatePrefetch: false, finished: false };
    }
    nextStreamRev = event.rev;
  }

  const mutatesTranscript = type === "item" || type === "delta" || type === "switch";
  const nextVersion = mutatesTranscript ? state.version + 1 : state.version;
  const invalidatePrefetch = Boolean(mutatesTranscript && state.session);

  if (type === "meta") {
    const nextRunning = Boolean(event?.meta?.running);
    const finished = Boolean(state.running && !nextRunning);
    return {
      action: "apply",
      state: {
        ...state,
        version: nextVersion,
        streamRev: nextStreamRev,
        running: nextRunning,
      },
      invalidatePrefetch,
      finished,
    };
  }

  if (type === "closed") {
    return {
      action: "apply",
      state: {
        ...state,
        session: "",
        version: 0,
        streamRev: 0,
        pendingSubmit: null,
        running: false,
      },
      invalidatePrefetch: false,
      finished: false,
    };
  }

  return {
    action: "apply",
    state: {
      ...state,
      version: nextVersion,
      streamRev: nextStreamRev,
    },
    invalidatePrefetch,
    finished: false,
  };
}

/**
 * 计算待提交去重句柄：相同签名重试复用原 requestId，避免断网重发产生重复回合。
 * @param {PendingSubmit | null} pendingSubmit
 * @param {string} signature
 * @param {() => string} makeId
 * @returns {PendingSubmit}
 */
export function resolvePendingSubmit(pendingSubmit, signature, makeId) {
  const requestId = pendingSubmit?.signature === signature ? pendingSubmit.requestId : makeId();
  return { signature, requestId };
}

/**
 * 仅在 requestId 匹配当前待提交记录时清理 pendingSubmit，不误清更新的提交。
 * @param {PendingSubmit | null} pendingSubmit
 * @param {string} requestId
 * @returns {PendingSubmit | null}
 */
export function clearPendingSubmit(pendingSubmit, requestId) {
  return pendingSubmit?.requestId === requestId ? null : pendingSubmit;
}
