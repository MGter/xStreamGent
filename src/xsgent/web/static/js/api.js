// 与服务端的操作通道：call() 发操作等结果，events 收推送；断线自动重连。
import { $ } from "./util.js";

export const socketUrl = (path) => `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}${path}`;

class Api extends EventTarget {
  #socket = null;
  #next = 1;
  #waiting = new Map();
  #delay = 500;

  connect() {
    const socket = (this.#socket = new WebSocket(socketUrl("/ws")));
    socket.onopen = () => {
      this.#delay = 500;
      $("#offline").hidden = true;
      this.dispatchEvent(new Event("open"));
    };
    socket.onmessage = ({ data }) => {
      const message = JSON.parse(data);
      if (!("re" in message)) {
        this.dispatchEvent(new CustomEvent("event", { detail: message }));
        return;
      }
      const waiter = this.#waiting.get(message.re);
      this.#waiting.delete(message.re);
      if (message.error === undefined) waiter?.resolve(message.data);
      else waiter?.reject(Object.assign(new Error(message.error), { extra: message.extra ?? {} }));
    };
    socket.onclose = ({ code }) => {
      for (const { reject } of this.#waiting.values()) reject(new Error("连接已断开"));
      this.#waiting.clear();
      if (code === 4401) return location.reload(); // 登录失效：回到登录页
      $("#offline").hidden = false;
      setTimeout(() => this.connect(), this.#delay);
      this.#delay = Math.min(this.#delay * 2, 10_000);
    };
  }

  /**
   * 调用服务端操作。
   * @template {keyof import('./protocol.d.ts').OpRequestMap} K
   * @param {K} op
   * @param {import('./protocol.d.ts').OpRequestMap[K]} [args]
   * @returns {Promise<K extends keyof import('./protocol.d.ts').OpResponseMap ? import('./protocol.d.ts').OpResponseMap[K] : unknown>}
   */
  call(op, args = {}) {
    return new Promise((resolve, reject) => {
      if (this.#socket?.readyState !== WebSocket.OPEN) return reject(new Error("连接已断开，正在重连"));
      const id = this.#next++;
      this.#waiting.set(id, { resolve, reject });
      this.#socket.send(JSON.stringify({ id, op, args }));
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
