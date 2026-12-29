// @ts-check
// WebSocket 连接代次、帧解析与等待器纯状态辅助（0038 W2-B1：无 DOM/网络/计时器副作用）

/**
 * @typedef {{
 *   kind: "reply",
 *   re: number | string,
 *   data: unknown,
 *   error: string | undefined,
 *   extra: Record<string, unknown>,
 * }} ParsedReplyFrame
 * @typedef {{
 *   kind: "event",
 *   detail: Record<string, unknown>,
 * }} ParsedEventFrame
 * @typedef {{
 *   kind: "malformed",
 *   reason: string,
 * }} ParsedMalformedFrame
 * @typedef {ParsedReplyFrame | ParsedEventFrame | ParsedMalformedFrame} ParsedWireFrame
 */

/**
 * 安全解析服务端下行 WebSocket 文本帧，不向调用方抛出 SyntaxError。
 * @param {unknown} raw
 * @returns {ParsedWireFrame}
 */
export function parseWireFrame(raw) {
  if (typeof raw !== "string" || !raw) {
    return { kind: "malformed", reason: "empty_or_non_string" };
  }
  /** @type {unknown} */
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { kind: "malformed", reason: "invalid_json" };
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { kind: "malformed", reason: "non_object_payload" };
  }
  const obj = /** @type {Record<string, unknown>} */ (parsed);
  if ("re" in obj) {
    const re = obj.re;
    if (typeof re !== "number" && typeof re !== "string") {
      return { kind: "malformed", reason: "invalid_reply_id" };
    }
    const extra =
      obj.extra && typeof obj.extra === "object" && !Array.isArray(obj.extra)
        ? /** @type {Record<string, unknown>} */ (obj.extra)
        : {};
    const error = obj.error === undefined ? undefined : String(obj.error);
    return { kind: "reply", re, data: obj.data, error, extra };
  }
  return { kind: "event", detail: obj };
}

/**
 * 判断回调是否仍属于当前活跃连接代次。
 * @param {number} currentEpoch
 * @param {number} callbackEpoch
 * @returns {boolean}
 */
export function isCurrentConnectionEpoch(currentEpoch, callbackEpoch) {
  return Number.isSafeInteger(currentEpoch) && currentEpoch > 0 && currentEpoch === callbackEpoch;
}

/**
 * 计算下一次断线重连退避毫秒数（上限 10_000ms）。
 * @param {number} currentDelayMs
 * @param {number} [maxDelayMs]
 * @returns {number}
 */
export function nextReconnectDelay(currentDelayMs, maxDelayMs = 10_000) {
  const base = Number.isFinite(currentDelayMs) && currentDelayMs > 0 ? currentDelayMs : 500;
  return Math.min(base * 2, maxDelayMs);
}

/**
 * 构造带有显式传输/结果分类标记的 RPC 错误对象。
 * @param {string} message
 * @param {{ extra?: Record<string, unknown>, unknownOutcome?: boolean, code?: string }} [opts]
 * @returns {Error & { extra: Record<string, unknown>, unknownOutcome: boolean, code: string }}
 */
export function makeRpcError(message, { extra = {}, unknownOutcome = false, code = "" } = {}) {
  const err = /** @type {Error & { extra: Record<string, unknown>, unknownOutcome: boolean, code: string }} */ (
    new Error(message)
  );
  err.extra = extra;
  err.unknownOutcome = Boolean(unknownOutcome);
  err.code = code;
  return err;
}

/**
 * 判断异常是否表示传输层结果未知（断线、超时、发送异常），不可自动重放写请求。
 * @param {unknown} err
 * @returns {boolean}
 */
export function isUnknownOutcomeError(err) {
  if (!err || typeof err !== "object") return false;
  return Boolean(/** @type {{ unknownOutcome?: unknown }} */ (err).unknownOutcome);
}
