// @ts-check
// 审批与交互提问队列纯状态归约器（0038 W2-B1：无 DOM/网络/计时器副作用）

/**
 * @typedef {"approval" | "ask"} PromptKind
 * @typedef {"idle" | "submitting" | "acknowledged" | "rejected" | "unknown"} ClientSubmitState
 * @typedef {{
 *   session: string,
 *   kind: PromptKind,
 *   id: string,
 *   item: Record<string, any>,
 *   clientSubmit: ClientSubmitState,
 *   submitSeq: number,
 *   submitEpoch: number,
 *   lastError: string | null,
 * }} PromptEntry
 * @typedef {{
 *   approvals: PromptEntry[],
 *   asks: PromptEntry[],
 *   nextSubmitSeq: number,
 * }} PromptQueueState
 */

/**
 * 构造跨会话无冲突的复合键 `(session, kind, id)`。
 * @param {string} session
 * @param {PromptKind} kind
 * @param {string} id
 * @returns {string}
 */
export function promptKey(session, kind, id) {
  return `${session}\0${kind}\0${id}`;
}

/**
 * 创建初始审批/提问队列状态。
 * @returns {PromptQueueState}
 */
export function createPromptState() {
  return {
    approvals: [],
    asks: [],
    nextSubmitSeq: 1,
  };
}

/**
 * 为提问弹窗选择默认选项 id：优先推荐项，否则第一项，不改动选项顺序。
 * @param {Record<string, any> | null | undefined} ask
 * @returns {string}
 */
export function defaultAskOptionId(ask) {
  const options = Array.isArray(ask?.options) ? ask.options : [];
  const recommended = options.find((opt) => opt?.recommended === true && opt?.id);
  return String(recommended?.id || options[0]?.id || "");
}

/**
 * 构造 ask.respond RPC 载荷；非法或空自定义回答返回 null。
 * @param {string} session
 * @param {Record<string, any> | null | undefined} ask
 * @param {{ mode?: string, optionId?: string, customText?: string } | null | undefined} choice
 * @returns {import('./protocol.d.ts').AskRespondRequest | null}
 */
export function buildAskPayload(session, ask, choice) {
  if (!session || !ask?.id || !choice) return null;
  const askId = String(ask.id);
  if (choice.mode === "skip") {
    if (ask.allowSkip === false) return null;
    return { session, ask: askId, outcome: "skip" };
  }
  if (choice.mode === "custom") {
    if (ask.allowCustom === false) return null;
    const text = String(choice.customText ?? "").trim();
    if (!text) return null;
    return { session, ask: askId, outcome: "custom", text: text.slice(0, 500) };
  }
  const options = Array.isArray(ask.options) ? ask.options : [];
  const optionId = String(choice.optionId ?? "");
  if (!optionId || !options.some((opt) => opt?.id === optionId)) return null;
  return { session, ask: askId, outcome: "answer", option: optionId };
}

/**
 * @param {PromptQueueState} state
 * @param {PromptKind} kind
 * @returns {PromptEntry[]}
 */
function listOf(state, kind) {
  return kind === "approval" ? state.approvals : state.asks;
}

/**
 * @param {PromptQueueState} state
 * @param {PromptKind} kind
 * @param {PromptEntry[]} nextList
 * @returns {PromptQueueState}
 */
function withList(state, kind, nextList) {
  return kind === "approval"
    ? { ...state, approvals: nextList }
    : { ...state, asks: nextList };
}

/**
 * 用服务端权威快照同步指定会话的待处理列表：
 * - 保留其他会话条目；
 * - 同 `(session, kind, id)` 合并更新服务端字段，但不重置已在途的提交态（除非已标记 unknown 后重新回到权威 pending，则恢复为 idle 供用户明确再选）。
 * @param {PromptQueueState} state
 * @param {PromptKind} kind
 * @param {string} session
 * @param {unknown} rawList
 * @returns {PromptQueueState}
 */
export function setSessionPrompts(state, kind, session, rawList) {
  const sid = String(session || "");
  if (!sid) return state;
  const incoming = Array.isArray(rawList)
    ? rawList.filter((item) => item && typeof item === "object" && item.id)
    : [];
  const prevList = listOf(state, kind);
  /** @type {Map<string, PromptEntry>} */
  const existingByKey = new Map();
  for (const entry of prevList) {
    existingByKey.set(promptKey(entry.session, entry.kind, entry.id), entry);
  }

  /** @type {PromptEntry[]} */
  const keptOtherSessions = prevList.filter((entry) => entry.session !== sid);
  /** @type {PromptEntry[]} */
  const nextForSession = [];
  /** @type {Set<string>} */
  const seen = new Set();

  for (const raw of incoming) {
    const id = String(raw.id);
    const key = promptKey(sid, kind, id);
    if (seen.has(key)) continue;
    seen.add(key);
    const prev = existingByKey.get(key);
    const mergedItem = { ...raw, id, session: sid };
    if (prev) {
      // 重连快照确认仍 pending 时，将 unknown 恢复为 idle 供用户重新显式决定（绝不自动重放）
      const nextSubmit = prev.clientSubmit === "unknown" ? "idle" : prev.clientSubmit;
      nextForSession.push({
        ...prev,
        item: mergedItem,
        clientSubmit: nextSubmit,
        lastError: nextSubmit === "idle" ? null : prev.lastError,
      });
    } else {
      nextForSession.push({
        session: sid,
        kind,
        id,
        item: mergedItem,
        clientSubmit: "idle",
        submitSeq: 0,
        submitEpoch: 0,
        lastError: null,
      });
    }
  }

  return withList(state, kind, [...keptOtherSessions, ...nextForSession]);
}

/**
 * 增量添加单条服务端推送的待处理项；同 `(session, kind, id)` 合并更新而不重复入队。
 * @param {PromptQueueState} state
 * @param {PromptKind} kind
 * @param {string} session
 * @param {Record<string, any> | null | undefined} raw
 * @returns {PromptQueueState}
 */
export function addPrompt(state, kind, session, raw) {
  const sid = String(session || "");
  if (!sid || !raw || typeof raw !== "object" || !raw.id) return state;
  const id = String(raw.id);
  const prevList = listOf(state, kind);
  const idx = prevList.findIndex((entry) => entry.session === sid && entry.id === id);
  const mergedItem = { ...raw, id, session: sid };
  if (idx >= 0) {
    const nextList = prevList.slice();
    nextList[idx] = { ...prevList[idx], item: mergedItem };
    return withList(state, kind, nextList);
  }
  /** @type {PromptEntry} */
  const entry = {
    session: sid,
    kind,
    id,
    item: mergedItem,
    clientSubmit: "idle",
    submitSeq: 0,
    submitEpoch: 0,
    lastError: null,
  };
  return withList(state, kind, [...prevList, entry]);
}

/**
 * 页面切离某会话时撤下本地投影（不向服务端发送拒绝或跳过）。
 * @param {PromptQueueState} state
 * @param {PromptKind} kind
 * @param {string} session
 * @returns {PromptQueueState}
 */
export function dropSessionPrompts(state, kind, session) {
  const sid = String(session || "");
  if (!sid) return state;
  const prevList = listOf(state, kind);
  const nextList = prevList.filter((entry) => entry.session !== sid);
  return nextList.length === prevList.length ? state : withList(state, kind, nextList);
}

/**
 * 根据服务端 `approval.done` / `ask.done` 事件移除已结算项。
 * 若事件省略 session（旧协议兼容），仅当 id 在当前所有会话中唯一命中时才移除；
 * 若命中多条（跨会话同 ID 歧义），不误删并标记 `needsResync: true`。
 * @param {PromptQueueState} state
 * @param {PromptKind} kind
 * @param {string} id
 * @param {string | null | undefined} [session]
 * @returns {{ state: PromptQueueState, removed: PromptEntry[], needsResync: boolean }}
 */
export function markPromptDone(state, kind, id, session = null) {
  const targetId = String(id || "");
  if (!targetId) return { state, removed: [], needsResync: false };
  const prevList = listOf(state, kind);
  const sid = session ? String(session) : "";
  if (sid) {
    const removed = prevList.filter((entry) => entry.session === sid && entry.id === targetId);
    if (!removed.length) return { state, removed: [], needsResync: false };
    const nextList = prevList.filter((entry) => !(entry.session === sid && entry.id === targetId));
    return { state: withList(state, kind, nextList), removed, needsResync: false };
  }
  const matches = prevList.filter((entry) => entry.id === targetId);
  if (matches.length === 0) return { state, removed: [], needsResync: false };
  if (matches.length > 1) {
    return { state, removed: [], needsResync: true };
  }
  const only = matches[0];
  const nextList = prevList.filter(
    (entry) => !(entry.session === only.session && entry.id === only.id)
  );
  return { state: withList(state, kind, nextList), removed: [only], needsResync: false };
}

/**
 * 发起单次客户端提交占位：同条请求在 submitting 或 acknowledged 期间拒绝重复点击。
 * @param {PromptQueueState} state
 * @param {PromptKind} kind
 * @param {string} session
 * @param {string} id
 * @param {{ epoch?: number }} [opts]
 * @returns {{ state: PromptQueueState, accepted: boolean, submitSeq: number }}
 */
export function beginPromptSubmit(state, kind, session, id, { epoch = 0 } = {}) {
  const prevList = listOf(state, kind);
  const idx = prevList.findIndex((entry) => entry.session === session && entry.id === id);
  if (idx < 0) return { state, accepted: false, submitSeq: 0 };
  const current = prevList[idx];
  if (current.clientSubmit !== "idle" && current.clientSubmit !== "rejected") {
    return { state, accepted: false, submitSeq: 0 };
  }
  const submitSeq = state.nextSubmitSeq;
  const nextList = prevList.slice();
  nextList[idx] = {
    ...current,
    clientSubmit: "submitting",
    submitSeq,
    submitEpoch: epoch,
    lastError: null,
  };
  return {
    state: { ...withList(state, kind, nextList), nextSubmitSeq: submitSeq + 1 },
    accepted: true,
    submitSeq,
  };
}

/**
 * 结算一次客户端提交结果；若条目已被服务端 done 移除或 submitSeq 已过期则静默忽略。
 * @param {PromptQueueState} state
 * @param {PromptKind} kind
 * @param {string} session
 * @param {string} id
 * @param {number} submitSeq
 * @param {{ outcome: "acknowledged" | "rejected" | "unknown", error?: string | null }} result
 * @returns {PromptQueueState}
 */
export function resolvePromptSubmit(state, kind, session, id, submitSeq, result) {
  const prevList = listOf(state, kind);
  const idx = prevList.findIndex((entry) => entry.session === session && entry.id === id);
  if (idx < 0) return state;
  const current = prevList[idx];
  if (current.submitSeq !== submitSeq) return state;
  const nextList = prevList.slice();
  nextList[idx] = {
    ...current,
    clientSubmit: result.outcome,
    lastError: result.error ?? null,
  };
  return withList(state, kind, nextList);
}

/**
 * 连接断开时将所有正在提交（submitting）的条目转为 unknown（不自动重放）。
 * @param {PromptQueueState} state
 * @param {number} disconnectedEpoch
 * @returns {PromptQueueState}
 */
export function markSubmittingUnknownOnDisconnect(state, disconnectedEpoch) {
  /** @param {PromptEntry[]} list */
  const mapList = (list) =>
    list.map((entry) =>
      entry.clientSubmit === "submitting" &&
      (disconnectedEpoch <= 0 || entry.submitEpoch === disconnectedEpoch)
        ? { ...entry, clientSubmit: /** @type {ClientSubmitState} */ ("unknown"), lastError: "连接已断开，状态待同步" }
        : entry
    );
  return {
    ...state,
    approvals: mapList(state.approvals),
    asks: mapList(state.asks),
  };
}
