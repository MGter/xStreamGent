// 终端面板：一个面板只连一处——要么是当前工作区所在的机器（本机，或远程工作区的那台），要么是一台 SSH 主机。
// 顶栏左边切换这两种去处；SSH 要先选主机再连接，连上后顶栏写明连到了哪里，不会和本机的 shell 混在一起。
// 可以开多个：每个面板有自己的编号（slot），编号不同各是一个 shell；“复制此面板”沿用编号，两处看同一个 shell。
import { Terminal } from "../vendor/xterm.mjs";
import { FitAddon } from "../vendor/addon-fit.mjs";
import { api, socketUrl, state } from "./api.js";
import { confirmBox } from "./dialogs.js";
import { attempt, copyText, h, icon, iconButton, keyName, store, worksInTerminal } from "./util.js";

// 与界面同一套深曜石 / 霜白底色：16 色按 ANSI 顺序给全，ls、git、htop 的配色才不会掉回浏览器默认值
const THEMES = {
  dark: {
    background: "#0a0c10", foreground: "#eef1f6", cursor: "#6aa4ff", cursorAccent: "#0a0c10", selectionBackground: "#26344a",
    black: "#21262e", red: "#f27b73", green: "#58c98a", yellow: "#e5b754", blue: "#6aa4ff", magenta: "#b89af5", cyan: "#56d4dd", white: "#cfd6e3",
    brightBlack: "#6d7689", brightRed: "#f79c96", brightGreen: "#7ed9a6", brightYellow: "#f0cc75", brightBlue: "#8dbbff", brightMagenta: "#cdb6f8", brightCyan: "#82e1e8", brightWhite: "#eef1f6",
  },
  light: {
    background: "#f2f4f8", foreground: "#141923", cursor: "#2563eb", cursorAccent: "#f2f4f8", selectionBackground: "#cfe0fc",
    black: "#1e2430", red: "#b93329", green: "#1e7a3d", yellow: "#8a5d00", blue: "#1d5fd1", magenta: "#6e45b8", cyan: "#0e7490", white: "#5d677a",
    brightBlack: "#6b7485", brightRed: "#d14338", brightGreen: "#26944b", brightYellow: "#a16e00", brightBlue: "#2563eb", brightMagenta: "#8456d4", brightCyan: "#0891b2", brightWhite: "#141923",
  },
};
const FONT = 'ui-monospace, "JetBrains Mono", "Cascadia Mono", Menlo, Consolas, "DejaVu Sans Mono", "Noto Sans Mono", "Liberation Mono", monospace';
const RECENT_LIMIT = 6;
const encoder = new TextEncoder();
const cssColor = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

// 这些插件只有打开终端才用得上：第一次建终端时再取，不拖慢页面加载
let addons = null;
const loadAddons = () => (addons ??= Promise.all([
  import("../vendor/addon-web-links.mjs"), import("../vendor/addon-unicode11.mjs"), import("../vendor/addon-search.mjs"), import("../vendor/addon-webgl.mjs"),
]).then(([links, unicode, search, webgl]) => ({ ...links, ...unicode, ...search, ...webgl })));

export class TerminalPane {
  constructor(pane, hooks) {
    this.pane = pane;
    this.hooks = hooks; // titled(terminal)：标题变了
    this.target = pane.opts.target ?? ""; // SSH 目标；空串表示当前会话的工作区
    this.remote = Boolean(this.target || pane.opts.remote); // 选了 SSH 这一边（可能还没填主机）
    this.slot = pane.opts.slot ?? Math.random().toString(36).slice(2, 10);
    this.label = "";
    this.phase = "idle"; // idle / connecting / open / ended
    this.note = "";
    this.reopen = false; // 正在等服务端结束旧 shell，结束后立刻开新的
    this.term = null;
    this.fit = null;
    this.search = null;
    this.socket = null;
    this.connected = ""; // 已连接的目标标识，避免重复连接
    this.muted = false; // 回放历史输出时不把终端的自动应答发回去
    this.build();
    this.resizer = new ResizeObserver(() => { if (this.el.offsetParent && this.fit && !this.screen.hidden) this.fit.fit(); this.sync(); });
    this.resizer.observe(this.screen);
  }

  build() {
    const tab = (label, remote) => h("button", { type: "button", role: "tab", onclick: () => this.setRemote(remote) }, label);
    this.tabs = [tab("本机", false), tab("SSH", true)];
    this.status = h("span.term-status");
    this.leave = h("button.quiet", { type: "button", title: "回到主机列表，连接另一台", onclick: () => this.openTarget("", true) }, "换一台");
    this.screen = h("div.screen");
    this.barButtons = [
      iconButton("search", "在输出里查找（Ctrl+Shift+F）", () => this.toggleFinder()),
      iconButton("refresh", "重新打开这个终端（结束当前的 shell）", () => this.restart()),
    ];

    // 查找：在已经输出的内容里搜，Enter 下一个、Shift+Enter 上一个
    this.query = h("input", { type: "search", placeholder: "在输出里查找", ariaLabel: "在终端输出里查找" });
    this.query.addEventListener("input", () => this.find(true, true));
    this.query.addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); this.find(!event.shiftKey); }
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); this.toggleFinder(false); }
    });
    this.count = h("span.dim");
    this.finder = h("div.term-finder", { hidden: true }, this.query, this.count,
      iconButton("up", "上一个（Shift+Enter）", () => this.find(false)), iconButton("down", "下一个（Enter）", () => this.find(true)),
      iconButton("close", "关闭查找（Esc）", () => this.toggleFinder(false)));

    // SSH 还没选主机时显示：填地址，或点一台用过的、~/.ssh/config 里写过的
    this.address = h("input", { placeholder: "账号@主机，或 ~/.ssh/config 里的主机名", ariaLabel: "SSH 目标", autocomplete: "off", spellcheck: false });
    this.hosts = h("div.term-hosts");
    this.connectCard = h("form.term-connect", { hidden: true, onsubmit: (event) => { event.preventDefault(); const value = this.address.value.trim(); if (value) this.openTarget(value); } },
      h("h3", {}, "连接到远程主机"),
      h("p.dim", {}, "用运行 xSgent 的这台机器上的 ssh 与密钥；要输入密码或确认指纹时，连上后在终端里操作。"),
      h("div.term-address", {}, this.address, h("button.primary", {}, "连接")),
      this.hosts);

    this.el = h("section.panel.term", { ariaLabel: "终端" },
      h("header", {},
        h("span.segments", { role: "tablist", ariaLabel: "终端连到哪里" }, ...this.tabs),
        this.status, h("span.spacer"), this.leave, ...this.barButtons),
      this.finder, this.connectCard, this.screen);
    this.draw();
  }

  /** 面板标题只写去处；完整的目录或地址在顶栏里。 */
  title() {
    if (this.remote) return `终端 · ${this.target || "SSH"}`;
    return `终端 · ${state.meta?.remote ?? "本机"}`;
  }

  serialize() {
    return { target: this.target, slot: this.slot, remote: this.remote };
  }

  destroy() {
    this.resizer.disconnect();
    this.disconnect();
    this.term?.dispose();
  }

  disconnect() {
    const socket = this.socket;
    this.socket = null;
    this.connected = "";
    socket?.close();
  }

  // ---- 顶栏 ----------------------------------------------------------------------

  /** 顶栏、连接卡片与终端画面按当前状态显示其一：选了 SSH 但没填主机时只有卡片，没有终端。 */
  draw() {
    const picking = this.remote && !this.target;
    this.tabs[0].textContent = state.meta?.remote ? "工作区" : "本机";
    this.tabs[0].title = state.meta?.remote ? `远程工作区所在的机器：${state.meta.remote}` : "运行 xSgent 的这台机器，目录是当前会话的工作区";
    this.tabs[1].title = "用 ssh 连到另一台机器";
    this.tabs.forEach((button, index) => {
      const active = Boolean(index) === this.remote;
      button.classList.toggle("active", active);
      button.ariaSelected = String(active);
    });
    this.connectCard.hidden = !picking;
    this.screen.hidden = picking;
    this.leave.hidden = !this.target;
    for (const button of this.barButtons) button.hidden = picking;
    if (picking) this.finder.hidden = true;
    // 左边已经写了“本机”，这里只留目录；SSH 与远程工作区写主机
    const text = picking ? "还没有连接"
      : this.phase === "open" ? this.label.replace(/^本机 /, "")
      : this.phase === "ended" ? this.note
      : this.phase === "connecting" ? `正在连接 ${this.target || "工作区"}…` : "";
    const led = picking ? "idle" : this.phase;
    this.status.replaceChildren(text ? h("i.led." + led) : "", h("span", { title: text }, text));
  }

  /** 切到“本机 / 工作区”或“SSH”；SSH 记得上次连的主机就直接连，否则先让人选。 */
  setRemote(remote) {
    if (remote === this.remote) return this.focus();
    if (!remote) return this.openTarget("");
    this.openTarget(this.lastTarget ?? "", true);
  }

  async showHosts() {
    const recent = store("ssh-recent") ?? [];
    const known = (await attempt(api.call("ssh.hosts"))) ?? [];
    const chip = (name, note) => h("button", { type: "button", title: `连接 ${name}`, onclick: () => this.openTarget(name) }, icon("terminal"), h("span", {}, name), note ? h("small", {}, note) : null);
    const rest = known.filter((name) => !recent.includes(name));
    this.hosts.replaceChildren(
      ...recent.map((name) => chip(name, "最近")), ...rest.map((name) => chip(name, "")),
      recent.length || rest.length ? "" : h("p.dim", {}, "~/.ssh/config 里还没有主机；直接在上面输入地址即可。"));
  }

  // ---- 终端 ----------------------------------------------------------------------

  create() {
    const term = (this.term = new Terminal({
      allowProposedApi: true, // Unicode 11 宽度表与查找高亮
      cursorBlink: true, cursorInactiveStyle: "outline", fontFamily: FONT, fontSize: 13, lineHeight: 1.25, scrollback: 10000,
      macOptionIsMeta: true, drawBoldTextInBrightColors: false, minimumContrastRatio: 4.5,
    }));
    this.fit = new FitAddon();
    term.loadAddon(this.fit);
    term.open(this.screen);
    this.setTheme();
    this.enhance(term);
    term.attachCustomKeyEventHandler((event) => {
      if (event.type !== "keydown") return true;
      const key = keyName(event);
      if (key === "ctrl+shift+c") {
        event.preventDefault();
        if (term.hasSelection()) copyText(term.getSelection());
        return false;
      }
      if (key === "ctrl+shift+f") {
        event.preventDefault();
        this.toggleFinder(true);
        return false;
      }
      if (key === "ctrl+shift+v") return false; // 交给浏览器粘贴
      // 只有定位面板的键留给页面，其余（含 Ctrl+C、Shift+Tab、Esc）都归终端里的程序
      return !Object.entries(state.keys).some(([id, bound]) => bound === key && worksInTerminal(id, key));
    });
    const send = (bytes) => { if (!this.muted && this.socket?.readyState === WebSocket.OPEN) this.socket.send(bytes); };
    term.onData((data) => {
      if (this.phase === "ended") { if (data === "\r") this.connect(); } else send(encoder.encode(data));
    });
    term.onBinary((data) => send(Uint8Array.from(data, (c) => c.charCodeAt(0))));
    term.onResize(({ cols, rows }) => {
      if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify({ resize: [cols, rows] }));
    });
  }

  /** 插件：网址可点、中文与表情按新版宽度对齐、查找，以及画线字符不留缝的 GPU 渲染（不支持时退回普通渲染）。 */
  async enhance(term) {
    const found = await loadAddons().catch(() => null);
    if (!found || term !== this.term) return;
    term.loadAddon(new found.WebLinksAddon());
    term.loadAddon(new found.Unicode11Addon());
    term.unicode.activeVersion = "11";
    this.search = new found.SearchAddon();
    term.loadAddon(this.search);
    this.search.onDidChangeResults?.(({ resultIndex, resultCount }) => { this.count.textContent = this.query.value ? (resultCount ? `${resultIndex + 1}/${resultCount}` : "没有匹配") : ""; });
    try {
      const gpu = new found.WebglAddon();
      gpu.onContextLoss(() => gpu.dispose());
      term.loadAddon(gpu);
    } catch {
      // 浏览器没有 WebGL2：继续用默认渲染
    }
  }

  identity() {
    return this.target ? `ssh:${this.target}` : `${state.meta?.remote ?? ""}:${state.meta?.root}`;
  }

  connect() {
    const { term } = this;
    this.socket?.close();
    this.fit.fit();
    term.reset();
    this.muted = false;
    this.phase = "connecting";
    this.connected = this.identity();
    this.draw();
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
        this.phase = "open";
        this.muted = message.replay;
        this.hooks.titled(this);
      } else {
        if (this.reopen && !message.error) { // 自己要求结束的：直接开新的
          this.reopen = false;
          return this.connect();
        }
        this.phase = "ended";
        this.note = message.error ?? `已结束，退出码 ${message.exit}`;
        term.write(`\r\n\x1b[2m[${this.note}；按 Enter 重新打开]\x1b[0m\r\n`);
      }
      this.draw();
    };
    current.onclose = () => {
      if (current === this.socket) this.connected = ""; // 断线或服务重启：恢复连接后接上原来的终端，没有就新开
    };
  }

  /** 跟上当前会话与目标；面板不可见、或 SSH 还没选主机时什么都不做，第一次显示才真正启动。 */
  sync() {
    if (!this.el.offsetParent) return;
    if (this.remote && !this.target) return this.draw();
    if (!state.meta && !this.target) return;
    if (!this.term) this.create();
    if (this.connected !== this.identity()) this.connect();
    else this.draw(); // 会话换到远程工作区时左边的名字要跟着变
  }

  /** 连到 next；空串且 remote 为假是回到工作区终端，remote 为真是回到主机列表。原来的 shell 留在服务端继续跑。 */
  openTarget(next, remote = Boolean(next)) {
    if (this.target) this.lastTarget = this.target;
    this.target = next;
    this.remote = remote;
    this.label = "";
    this.phase = "idle";
    if (next) store("ssh-recent", [next, ...(store("ssh-recent") ?? []).filter((name) => name !== next)].slice(0, RECENT_LIMIT));
    if (remote && !next) {
      this.disconnect();
      this.address.value = "";
      this.showHosts();
    }
    this.hooks.titled(this);
    this.draw();
    this.sync();
    this.focus();
  }

  /** 结束当前的 shell 再开一个新的：卡死、环境变量改了之后用。 */
  async restart() {
    if (!this.term || (this.remote && !this.target)) return;
    if (this.phase !== "open" || this.socket?.readyState !== WebSocket.OPEN) return this.connect();
    if (!await confirmBox("结束这个终端里正在运行的程序，并重新打开一个新的？", "重新打开")) return;
    this.reopen = true;
    this.socket?.send(JSON.stringify({ close: true }));
  }

  toggleFinder(open = this.finder.hidden) {
    if (!this.term || this.screen.hidden) return;
    this.finder.hidden = !open;
    if (open) { this.query.focus(); this.query.select(); this.find(true, true); }
    else { this.search?.clearDecorations(); this.count.textContent = ""; this.term.focus(); }
  }

  find(forward, incremental = false) {
    const text = this.query.value;
    if (!this.search) return;
    if (!text) { this.search.clearDecorations(); this.count.textContent = ""; return; }
    const options = { incremental, decorations: { matchBackground: cssColor("--boost"), activeMatchBackground: cssColor("--accent"), matchOverviewRuler: cssColor("--line"), activeMatchColorOverviewRuler: cssColor("--accent") } };
    if (forward) this.search.findNext(text, options);
    else this.search.findPrevious(text, options);
  }

  focus() {
    this.sync();
    if (this.remote && !this.target) {
      if (!this.hosts.childElementCount) this.showHosts();
      return this.address.focus();
    }
    this.term?.focus();
  }

  setTheme() {
    if (!this.term) return;
    const mode = document.documentElement.dataset.theme === "light" ? "light" : "dark";
    const base = THEMES[mode];
    const pick = (name, fallback) => cssColor(name) || fallback;
    const bg = pick("--inset", base.background);
    const fg = pick("--fg", base.foreground);
    const primary = pick("--primary", base.cursor);
    this.term.options.theme = {
      ...base,
      background: bg,
      foreground: fg,
      cursor: primary,
      cursorAccent: bg,
      selectionBackground: pick("--boost", base.selectionBackground),
      red: pick("--red", base.red),
      green: pick("--green", base.green),
      yellow: pick("--yellow", base.yellow),
      blue: pick("--blue", base.blue),
      magenta: pick("--purple", base.magenta),
      brightBlue: primary,
      brightWhite: fg,
    };
  }
}
