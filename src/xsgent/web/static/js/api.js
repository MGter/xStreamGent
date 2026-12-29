// 与服务端的操作通道：call() 发操作等结果，events 收推送；断线自动重连。
import { isCurrentConnectionEpoch, makeRpcError, nextReconnectDelay, parseWireFrame } from "./api_state.js";
import { $ } from "./util.js";

export const socketUrl = (path) => `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}${path}`;

class Api extends EventTarget {
  #socket = null;
  #epoch = 0;
  #next = 1;
  #waiting = new Map();
  #delay = 500;
  #reconnectTimer = null;

  /** 当前活跃连接代次；每次发起新连接递增，旧连接回调一律忽略。 */
  get epoch() {
    return this.#epoch;
  }

  #clearReconnectTimer() {
    if (this.#reconnectTimer !== null) {
      clearTimeout(this.#reconnectTimer);
      this.#reconnectTimer = null;
    }
  }

  #rejectWaitersForEpoch(epoch, message, code) {
    for (const [id, waiter] of this.#waiting.entries()) {
      if (waiter.epoch !== epoch) continue;
      if (waiter.timer !== null) clearTimeout(waiter.timer);
      this.#waiting.delete(id);
      waiter.reject(makeRpcError(message, { unknownOutcome: true, code }));
    }
  }

  connect() {
    this.#clearReconnectTimer();
    const previousEpoch = this.#epoch;
    const epoch = ++this.#epoch;
    const prev = this.#socket;
    if (prev) {
      this.#rejectWaitersForEpoch(previousEpoch, "连接已替换", "WS_REPLACED");
      this.dispatchEvent(new CustomEvent("close", { detail: { epoch: previousEpoch, code: 1000 } }));
    }
    if (prev && prev.readyState <= WebSocket.OPEN) {
      try { prev.close(); } catch { /* ignore stale close */ }
    }
    const socket = (this.#socket = new WebSocket(socketUrl("/ws")));
    socket.onopen = () => {
      if (!isCurrentConnectionEpoch(this.#epoch, epoch)) return;
      this.#clearReconnectTimer();
      this.#delay = 500;
      const offline = $("#offline");
      if (offline) offline.hidden = true;
      this.dispatchEvent(new CustomEvent("open", { detail: { epoch } }));
    };
    socket.onmessage = ({ data }) => {
      if (!isCurrentConnectionEpoch(this.#epoch, epoch)) return;
      const frame = parseWireFrame(data);
      if (frame.kind === "malformed") {
        console.warn("[xsgent:ws] 忽略畸形帧：", frame.reason);
        return;
      }
      if (frame.kind === "event") {
        this.dispatchEvent(new CustomEvent("event", { detail: frame.detail }));
        return;
      }
      const waiter = this.#waiting.get(frame.re);
      if (!waiter || waiter.epoch !== epoch) return;
      if (waiter.timer !== null) clearTimeout(waiter.timer);
      this.#waiting.delete(frame.re);
      if (frame.error === undefined) {
        waiter.resolve(frame.data);
      } else {
        waiter.reject(makeRpcError(frame.error, { extra: frame.extra, unknownOutcome: false }));
      }
    };
    socket.onerror = () => {
      if (!isCurrentConnectionEpoch(this.#epoch, epoch)) return;
      // 实际清理与重连统一由 onclose 承担，避免双触发
    };
    socket.onclose = ({ code }) => {
      if (!isCurrentConnectionEpoch(this.#epoch, epoch)) return;
      this.#rejectWaitersForEpoch(epoch, "连接已断开", "WS_CLOSED");
      this.dispatchEvent(new CustomEvent("close", { detail: { epoch, code } }));
      if (code === 4401) return location.reload(); // 登录失效：仅当前代次触发回到登录页
      const offline = $("#offline");
      if (offline) offline.hidden = false;
      this.#clearReconnectTimer();
      const delay = this.#delay;
      this.#delay = nextReconnectDelay(this.#delay);
      this.#reconnectTimer = setTimeout(() => {
        this.#reconnectTimer = null;
        if (isCurrentConnectionEpoch(this.#epoch, epoch)) this.connect();
      }, delay);
    };
  }

  /**
   * 调用服务端操作（绝不自动重放写请求）。
   * @template {keyof import('./protocol.d.ts').OpRequestMap} K
   * @param {K} op
   * @param {import('./protocol.d.ts').OpRequestMap[K]} [args]
   * @param {{ timeoutMs?: number }} [opts]
   * @returns {Promise<K extends keyof import('./protocol.d.ts').OpResponseMap ? import('./protocol.d.ts').OpResponseMap[K] : unknown>}
   */
  call(op, args = {}, { timeoutMs = 0 } = {}) {
    return new Promise((resolve, reject) => {
      const socket = this.#socket;
      const epoch = this.#epoch;
      if (!socket || socket.readyState !== WebSocket.OPEN) {
        return reject(makeRpcError("连接已断开，正在重连", { unknownOutcome: true, code: "WS_OFFLINE" }));
      }
      const id = this.#next++;
      let timer = null;
      if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
        timer = setTimeout(() => {
          const pending = this.#waiting.get(id);
          if (!pending || pending.epoch !== epoch) return;
          this.#waiting.delete(id);
          pending.reject(makeRpcError("请求超时，服务端结果未知", { unknownOutcome: true, code: "RPC_TIMEOUT" }));
        }, timeoutMs);
      }
      this.#waiting.set(id, { epoch, resolve, reject, timer });
      try {
        socket.send(JSON.stringify({ id, op, args }));
      } catch (err) {
        if (timer !== null) clearTimeout(timer);
        this.#waiting.delete(id);
        reject(makeRpcError(err instanceof Error ? err.message : "发送失败", { unknownOutcome: true, code: "WS_SEND_FAILED" }));
      }
    });
  }
}

export const api = new Api();

/** 当前页面的共享状态。 */
export const state = {
  hello: null, // 版本、键位、命令表
  meta: null, // 当前会话的状态栏信息
  keys: {},
};

/**
 * 针对当前会话的操作。
 * @template {keyof import('./protocol.d.ts').OpRequestMap} K
 * @param {K} op
 * @param {Omit<import('./protocol.d.ts').OpRequestMap[K], "session"> & { session?: string }} [args]
 * @returns {Promise<K extends keyof import('./protocol.d.ts').OpResponseMap ? import('./protocol.d.ts').OpResponseMap[K] : unknown>}
 */
export const callHere = (op, args = {}) => api.call(op, { session: state.meta?.id ?? "", ...args });
