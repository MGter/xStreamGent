// 终端面板：xterm 连到工作区所在机器的 shell，或任意 SSH 主机。
// 可以开多个：每个面板有自己的编号（slot），编号不同各是一个 shell；“复制此面板”沿用编号，两处看同一个 shell。
import { Terminal } from "../vendor/xterm.mjs";
import { FitAddon } from "../vendor/addon-fit.mjs";
import { api, socketUrl, state } from "./api.js";
import { attempt, copyText, h, keyName, worksInTerminal } from "./util.js";

const THEMES = {
  dark: { background: "#1b1a18", foreground: "#ece9e3", cursor: "#d97757", selectionBackground: "#4a443c" },
  light: {
    background: "#fbfaf7", foreground: "#1f2328", cursor: "#c45a38", selectionBackground: "#ddd6c9",
    white: "#6e7781", brightWhite: "#57606a", yellow: "#9a6700", brightYellow: "#7d4e00",
  },
};
const encoder = new TextEncoder();
const hosts = h("datalist", { id: "ssh-hosts" });
document.body.append(hosts);

export class TerminalPane {
  constructor(pane, hooks) {
    this.pane = pane;
    this.hooks = hooks; // titled(terminal)：标题变了
    this.target = pane.opts.target ?? ""; // SSH 目标；空串表示跟随当前会话的工作区
    this.slot = pane.opts.slot ?? Math.random().toString(36).slice(2, 10);
    this.label = "";
    this.term = null;
    this.fit = null;
    this.socket = null;
    this.connected = ""; // 已连接的目标标识，避免重复连接
    this.ended = false;
    this.muted = false; // 回放历史输出时不把终端的自动应答发回去
    this.address = h("input", { placeholder: "SSH 到 账号@主机，回车连接", ariaLabel: "SSH 目标", value: this.target });
    this.address.setAttribute("list", "ssh-hosts");
    this.screen = h("div.screen");
    this.el = h("section.panel.term", { ariaLabel: "终端" },
      h("header", {},
        h("form", { onsubmit: (event) => { event.preventDefault(); if (this.address.value.trim()) this.openTarget(this.address.value.trim()); } }, this.address),
        h("button", { type: "button", onclick: () => this.openTarget("") }, "工作区终端")),
      this.screen);
    this.resizer = new ResizeObserver(() => { if (this.el.offsetParent && this.fit) this.fit.fit(); this.sync(); });
    this.resizer.observe(this.screen);
  }

  title() {
    return this.label ? `终端 · ${this.label}` : "终端";
  }

  serialize() {
    return { target: this.target, slot: this.slot };
  }

  destroy() {
    this.resizer.disconnect();
    const socket = this.socket;
    this.socket = null;
    socket?.close();
    this.term?.dispose();
  }

  create() {
    const term = (this.term = new Terminal({
      cursorBlink: true, fontSize: 13, scrollback: 5000,
      fontFamily: 'ui-monospace, "JetBrains Mono", "Cascadia Mono", Menlo, Consolas, "DejaVu Sans Mono", "Noto Sans Mono", "Liberation Mono", monospace',
    }));
    this.fit = new FitAddon();
    term.loadAddon(this.fit);
    term.open(this.screen);
    this.setTheme();
    term.attachCustomKeyEventHandler((event) => {
      if (event.type !== "keydown") return true;
      const key = keyName(event);
      if (key === "ctrl+shift+c") {
        event.preventDefault();
        if (term.hasSelection()) copyText(term.getSelection());
        return false;
      }
      if (key === "ctrl+shift+v") return false; // 交给浏览器粘贴
      // 只有定位面板的键留给页面，其余（含 Ctrl+C、Shift+Tab、Esc）都归终端里的程序
      return !Object.entries(state.keys).some(([id, bound]) => bound === key && worksInTerminal(id, key));
    });
    const send = (bytes) => { if (!this.muted && this.socket?.readyState === WebSocket.OPEN) this.socket.send(bytes); };
    term.onData((data) => {
      if (this.ended) { if (data === "\r") this.connect(); } else send(encoder.encode(data));
    });
    term.onBinary((data) => send(Uint8Array.from(data, (c) => c.charCodeAt(0))));
    term.onResize(({ cols, rows }) => {
      if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify({ resize: [cols, rows] }));
    });
  }

  identity() {
    return this.target ? `ssh:${this.target}` : `${state.meta?.remote ?? ""}:${state.meta?.root}`;
  }

  connect() {
    const { term } = this;
    this.socket?.close();
    this.fit.fit();
    term.reset();
    this.ended = this.muted = false;
    this.connected = this.identity();
    const query = new URLSearchParams({ session: state.meta?.id ?? "", target: this.target, slot: this.slot, columns: term.cols, lines: term.rows });
    const current = (this.socket = new WebSocket(socketUrl(`/ws/terminal?${query}`)));
    current.binaryType = "arraybuffer";
    current.onmessage = ({ data }) => {
      if (current !== this.socket) return;
      if (typeof data !== "string") {
        const replaying = this.muted;
        return term.write(new Uint8Array(data), () => { if (replaying && current === this.socket) this.muted = false; });
      }
      const message = JSON.parse(data);
      if (message.title) {
        this.label = message.title;
        this.hooks.titled(this);
        this.muted = message.replay;
      } else {
        this.ended = true;
        const reason = message.error ?? `已结束，退出码 ${message.exit}`;
        term.write(`\r\n\x1b[2m[${reason}；按 Enter 重新打开]\x1b[0m\r\n`);
      }
    };
    current.onclose = () => {
      if (current === this.socket) this.connected = ""; // 断线或服务重启：恢复连接后接上原来的终端，没有就新开
    };
  }

  /** 跟上当前会话与目标；面板不可见时什么都不做，第一次显示才真正启动。 */
  sync() {
    if (!this.el.offsetParent || (!state.meta && !this.target)) return;
    if (!this.term) this.create();
    if (this.connected !== this.identity()) this.connect();
  }

  openTarget(next) {
    this.target = next;
    this.address.value = next;
    this.hooks.titled(this);
    this.sync();
    this.term?.focus();
  }

  async focus() {
    this.sync();
    this.term?.focus();
    const names = await attempt(api.call("ssh.hosts"));
    hosts.replaceChildren(...(names ?? []).map((value) => h("option", { value })));
  }

  setTheme() {
    if (this.term) this.term.options.theme = THEMES[document.documentElement.dataset.theme];
  }
}
