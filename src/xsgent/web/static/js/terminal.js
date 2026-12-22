// 终端面板：对话框下方的 xterm，连到工作区所在机器的 shell，或任意 SSH 主机。
import { Terminal } from "../vendor/xterm.mjs";
import { FitAddon } from "../vendor/addon-fit.mjs";
import { api, socketUrl, state } from "./api.js";
import { $, attempt, copyText, h, isFunctionKey, keyName } from "./util.js";

const THEMES = {
  dark: { background: "#000000", foreground: "#e6edf3", cursor: "#d97757", selectionBackground: "#2a3a4d" },
  light: {
    background: "#faf8f5", foreground: "#1f2328", cursor: "#c45a38", selectionBackground: "#ddd6c9",
    white: "#6e7781", brightWhite: "#57606a", yellow: "#9a6700", brightYellow: "#7d4e00",
  },
};

const panel = $("#terminal");
const title = h("b");
const hosts = h("datalist", { id: "ssh-hosts" });
const address = h("input", { placeholder: "SSH 到 账号@主机，回车连接", ariaLabel: "SSH 目标" });
address.setAttribute("list", "ssh-hosts");
const screen = h("div.screen");
const encoder = new TextEncoder();
let term = null;
let fit = null;
let socket = null;
let target = ""; // SSH 目标；空串表示跟随当前会话的工作区
let connected = ""; // 已连接的目标标识，避免重复连接
let ended = false;
let muted = false; // 回放历史输出时不把终端的自动应答发回去

panel.append(
  h("header", {}, title, h("span.spacer"),
    h("form", { onsubmit: (event) => { event.preventDefault(); if (address.value.trim()) openTerminal(address.value.trim()); } }, address, hosts),
    h("button", { type: "button", onclick: () => openTerminal("") }, "工作区终端")),
  screen);

function create() {
  term = new Terminal({
    cursorBlink: true, fontSize: 13, scrollback: 5000,
    fontFamily: 'ui-monospace, "JetBrains Mono", "Cascadia Mono", Menlo, Consolas, "DejaVu Sans Mono", "Noto Sans Mono", "Liberation Mono", monospace',
  });
  fit = new FitAddon();
  term.loadAddon(fit);
  term.open(screen);
  setTerminalTheme();
  term.attachCustomKeyEventHandler((event) => {
    if (event.type !== "keydown") return true;
    const key = keyName(event);
    if (key === "ctrl+shift+c") {
      event.preventDefault();
      if (term.hasSelection()) copyText(term.getSelection());
      return false;
    }
    if (key === "ctrl+shift+v") return false; // 交给浏览器粘贴
    // 只有绑定了面板动作的 F 键留给页面，其余（含 Ctrl+C、Shift+Tab）都归终端里的程序
    return !(isFunctionKey(key) && Object.values(state.keys).includes(key));
  });
  term.onData((data) => {
    if (ended) {
      if (data === "\r") connect();
    } else if (!muted && socket?.readyState === WebSocket.OPEN) socket.send(encoder.encode(data));
  });
  term.onBinary((data) => {
    if (!muted && socket?.readyState === WebSocket.OPEN) socket.send(Uint8Array.from(data, (c) => c.charCodeAt(0)));
  });
  term.onResize(({ cols, rows }) => {
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ resize: [cols, rows] }));
  });
  new ResizeObserver(() => { if (panel.offsetParent) fit.fit(); }).observe(screen);
}

const identity = () => (target ? `ssh:${target}` : `${state.meta?.remote ?? ""}:${state.meta?.root}`);

function connect() {
  socket?.close();
  fit.fit();
  term.reset();
  ended = muted = false;
  connected = identity();
  const query = new URLSearchParams({ session: state.meta.id, target, columns: term.cols, lines: term.rows });
  const current = (socket = new WebSocket(socketUrl(`/ws/terminal?${query}`)));
  current.binaryType = "arraybuffer";
  current.onmessage = ({ data }) => {
    if (current !== socket) return;
    if (typeof data !== "string") {
      const replaying = muted;
      return term.write(new Uint8Array(data), () => { if (replaying && current === socket) muted = false; });
    }
    const message = JSON.parse(data);
    if (message.title) {
      title.textContent = message.title;
      muted = message.replay;
    } else {
      ended = true;
      const reason = message.error ?? `已结束，退出码 ${message.exit}`;
      term.write(`\r\n\x1b[2m[${reason}；按 Enter 重新打开]\x1b[0m\r\n`);
    }
  };
  current.onclose = () => {
    if (current === socket) connected = ""; // 断线或服务重启：恢复连接后接上原来的终端，没有就新开
  };
}

/** 让终端跟上当前会话与目标；面板不可见时什么都不做，第一次显示才真正启动。 */
export function syncTerminal() {
  if (!panel.offsetParent || !state.meta) return;
  if (!term) create();
  if (connected !== identity()) connect();
}

export async function openTerminal(next) {
  target = next;
  address.value = next;
  syncTerminal();
  term?.focus();
}

export async function focusTerminal() {
  syncTerminal();
  term?.focus();
  const names = await attempt(api.call("ssh.hosts"));
  hosts.replaceChildren(...(names ?? []).map((value) => h("option", { value })));
}

export function setTerminalTheme() {
  if (term) term.options.theme = THEMES[document.documentElement.dataset.theme];
}
