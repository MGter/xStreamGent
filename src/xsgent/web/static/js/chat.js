// 对话面板：消息流、工具行、活动状态、斜杠菜单与输入框。
// 每个对话面板是一个 ChatPane 实例，各看一个会话；几个面板看同一个会话时，事件同时更新它们，
// 从任一面板输入都进同一个会话的队列（像 tmux 的多个窗格挂在同一会话上）。
import { api, state } from "./api.js";
import { $, attempt, codeView, copyText, diffView, formatElapsed, h, markdown, store, toast } from "./util.js";

const SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏";

/** 工具行的展开内容；load 返回服务端给的完整参数与结果。 */
function toolDetails(details) {
  const { format, text, header, path, start } = details;
  const body = format === "diff" ? diffView(text)
    : format === "code" ? codeView(text, path, start)
    : h("pre", {}, text || "（空输出）");
  return h("div.tool-details", {},
    details.arguments ? h("details", {}, h("summary", {}, "调用参数"), h("pre", {}, details.arguments)) : null,
    header ? h("div.dim", {}, header) : null, body);
}

/** 改文件的增删：像 Claude Code 那样随工具行直接展开。 */
function changeDetails(change) {
  return h("div.tool-details.change", {}, diffView(change.lines.join("\n")),
    change.truncated ? h("p.dim", {}, "…只显示开头；完整改动见 Git 面板") : null);
}

function toolNode(item, load, folded) {
  const change = item.change;
  const open = async () => {
    const existing = $(".tool-details", node);
    if (change) folded?.[existing ? "add" : "delete"](item.id);
    if (existing) return existing.remove();
    if (change) return node.append(changeDetails(change));
    if (item.status === "running") return;
    const details = await attempt(load(item.id));
    if (details && !$(".tool-details", node)) node.append(toolDetails(details));
  };
  const node = h("div.tool." + (item.status || "idle"), {},
    h("button.tool-line", { type: "button", onclick: open, title: "点击展开或收起" },
      h("span.dot", {}, item.status === "running" ? "◐" : "●"),
      h("b", {}, item.name),
      item.elapsed ? h("span.dim", {}, item.elapsed) : null,
      h("span.dim.args", {}, item.args),
      change ? h("span.stats", {}, h("span.add", {}, `+${change.added}`), " ", h("span.del", {}, `-${change.removed}`), change.newFile ? h("span.dim", {}, " 新文件") : null)
        : item.summary ? h("span.summary", {}, "· " + item.summary) : null));
  if (change && !folded?.has(item.id)) node.append(changeDetails(change));
  return node;
}

function systemNode(item) {
  const icon = { info: "◈", notice: "!", warning: "⚠", error: "✗" }[item.level] ?? "◈";
  const [first, ...rest] = item.text.split("\n");
  const thinking = first.startsWith("💭");
  const kind = "system." + item.level + (thinking ? ".thinking" : "");
  if (!rest.length) return h("div." + kind, {}, `${icon} ${first}`);
  // 思考过程与短的命令输出直接展开；系统提示词等长文折叠
  const open = item.open ?? (rest.length <= 14 && !first.includes("点击展开"));
  return h("details." + kind, { open }, h("summary", {}, thinking ? first : `${icon} ${first}`), h("pre", {}, rest.join("\n")));
}

/** 一条对话条目；chat 给了才带“复制、引用、分支”等按钮。 */
export function itemNode(item, { load, chat = null, folded = null } = {}) {
  if (item.kind === "tool") return toolNode(item, load ?? ((id) => chat.call("item", { item: id })), folded);
  if (item.kind === "usage") return h("div.usage", {}, "✻ " + item.text);
  if (item.kind === "system") return systemNode(item);
  const user = item.kind === "user";
  const tools = chat && h("span.actions", {},
    h("button", { type: "button", onclick: () => copyText(item.text) }, "复制"),
    h("button", { type: "button", onclick: () => chat.insertText(user ? item.text : quote(item.text)) }, user ? "填回输入框" : "引用"),
    h("button", { type: "button", onclick: () => chat.fork(item.id) }, user ? "从这里重新提问" : "从这里分支"));
  const body = user ? h("div.body.plain", {}, item.text) : h("div.body.markdown", { innerHTML: markdown(item.text) });
  return h("article." + item.kind, {}, h("header", {}, user ? "● " : "✦ ", h("b", {}, item.name), tools), body);
}

const quote = (text) => text.trim().split("\n").map((line) => "> " + line).join("\n") + "\n\n";

export class ChatPane {
  /**
   * hooks（app.js 提供）：shared(chat) → 页面上是否还有别的面板看着它的会话；
   * changed(chat, {snapshot, previous, finished}) 换了会话（快照）或状态信息变了；closed(chat) 面板关掉了；
   * runUi(chat, request) 需要界面配合的命令；remote(chat, extra) 打开远端会话前先连机器。
   */
  constructor(pane, hooks) {
    this.pane = pane;
    this.hooks = hooks;
    this.session = pane.opts.session ?? "";
    this.meta = null;
    this.nodes = new Map(); // 条目 id → {item, node}
    this.dirty = new Set();
    this.folded = new Set(); // 用户手动收起的改文件条目
    this.status = null;
    this.statusAt = 0;
    this.menu = [];
    this.picked = -1;
    this.cycled = null;
    this.history = [];
    this.historyIndex = null;
    this.draft = "";
    this.flushTimer = 0;
    this.build();
    this.timer = setInterval(() => this.status?.active && this.drawStatus(), 100);
  }

  build() {
    this.head = h("div.chat-head");
    this.transcript = h("div.transcript", { tabIndex: -1 });
    this.unseen = 0; // 往上翻看期间新来的条目数
    this.jump = h("button.jump", { type: "button", hidden: true, title: "回到最新（输入框里按 Ctrl+End）", onclick: () => this.toBottom() });
    this.transcript.addEventListener("scroll", () => { if (this.atBottom()) this.drawJump(0); else this.drawJump(); });
    this.suggestions = h("div.suggestions", { hidden: true });
    this.goal = h("div.goal", { hidden: true });
    this.activity = h("div.activity", { role: "status", hidden: true });
    this.slash = h("div.slash-menu", { role: "listbox", hidden: true });
    this.prefix = h("span.prefix", { ariaHidden: "true" }, "❯");
    this.prompt = h("textarea.prompt", { rows: 1, ariaLabel: "输入消息", placeholder: "输入问题，或输入 / 查看命令…（Shift+Enter 换行）" });
    this.stop = h("button.danger", { type: "button", hidden: true, onclick: () => this.interrupt() }, "中断");
    const form = h("form.composer", { onsubmit: (event) => { event.preventDefault(); this.submit(); } },
      this.prefix, this.prompt, this.stop, h("button.primary", {}, "发送"));
    const body = h("div.transcript-wrap", {}, this.transcript, this.jump);
    this.el = h("section.panel.chat", { ariaLabel: "对话" }, this.head, body, this.suggestions, this.goal, this.activity, this.slash, form);
    this.prompt.addEventListener("input", () => { this.historyIndex = null; this.onEdited(); });
    this.prompt.addEventListener("keydown", (event) => this.onKey(event));
  }

  // ---- 面板接口 ------------------------------------------------------------------

  title() {
    return this.meta ? `${this.meta.running ? "⟳ " : ""}${this.meta.title ?? "新会话"}` : "对话";
  }

  serialize() {
    return { session: this.session };
  }

  focus() {
    this.prompt.focus();
  }

  destroy() {
    clearInterval(this.timer);
    clearTimeout(this.flushTimer);
    if (this.session && !this.hooks.shared(this)) api.call("session.close", { session: this.session }).catch(() => {});
    this.hooks.closed(this);
  }

  /** 针对本面板会话的操作。 */
  call(op, args = {}) {
    return api.call(op, { session: this.session, ...args });
  }

  /** 离开当前会话时带上 leave：页面上没有别的面板再看它，服务端就停止推送。 */
  leaving() {
    return this.session && !this.hooks.shared(this) ? { leave: this.session } : {};
  }

  // ---- 会话 ----------------------------------------------------------------------

  /** 打开会话；失败时依次退回 fallback（面板原来记着的会话）与本目录默认会话。 */
  async open(id, fallback = "") {
    try {
      this.showSnapshot(await api.call("session.open", { session: id, ...this.leaving() }));
    } catch (error) {
      if (error.extra?.remote) { // 远端会话：先连上它所在的机器
        const snapshot = await this.hooks.remote(this, error.extra);
        if (snapshot) this.showSnapshot(snapshot);
        else if (!this.meta) this.open("");
        return;
      }
      toast(error.message, "error");
      if (id && !this.meta) this.open(fallback && fallback !== id ? fallback : ""); // 记住的会话已不存在
    }
  }

  async newSession(cwd = "") {
    const snapshot = await attempt(api.call("session.new", { cwd, session: this.session, ...this.leaving() }));
    if (snapshot) this.showSnapshot(snapshot);
  }

  showSnapshot(snapshot) {
    const previous = this.session;
    this.session = snapshot.meta.id;
    this.meta = snapshot.meta;
    this.showTranscript(snapshot.items);
    this.showStatus(snapshot.status);
    this.refreshChat();
    this.hooks.changed(this, { snapshot, previous });
  }

  applyMeta(meta) {
    const same = this.meta?.id === meta.id;
    const finished = this.meta?.running && !meta.running;
    this.meta = meta;
    this.refreshChat();
    if (same) this.refreshBanner();
    this.hooks.changed(this, { finished });
  }

  /** 服务端推来的本会话事件。 */
  handle(event) {
    const actions = {
      item: ({ item }) => this.upsertItem(item),
      delta: ({ id, text }) => this.appendDelta(id, text),
      status: ({ status }) => this.showStatus(status),
      meta: ({ meta }) => this.applyMeta(meta),
      switch: ({ snapshot }) => this.showSnapshot(snapshot),
      closed: ({ text }) => { toast(text, "warning"); this.session = ""; this.meta = null; this.open(""); },
    };
    actions[event.type]?.(event);
  }

  // ---- 消息流 --------------------------------------------------------------------

  atBottom() {
    const { transcript } = this;
    return transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 60;
  }

  keepBottom(change) {
    const stick = this.atBottom();
    change();
    if (stick) this.transcript.scrollTop = this.transcript.scrollHeight;
    return stick;
  }

  /** 往上翻看时显示“回到最新”（同 Claude Code）；unseen 给出时重设新内容计数。 */
  drawJump(unseen = this.unseen) {
    this.unseen = unseen;
    this.jump.hidden = this.atBottom();
    this.jump.textContent = `↓ 回到最新${this.unseen ? ` · ${this.unseen} 条新内容` : ""}`;
  }

  toBottom() {
    this.transcript.scrollTop = this.transcript.scrollHeight;
    this.drawJump(0);
  }

  showTranscript(items) {
    this.nodes.clear();
    this.dirty.clear();
    this.refreshBanner();
    this.transcript.replaceChildren();
    for (const item of items) this.upsertItem(item);
    this.toBottom();
    this.resetInput();
  }

  refreshBanner() {
    const { meta } = this;
    const { hello } = state;
    const row = (label, ...content) => h("div", {}, h("span.dim", {}, label), ...content);
    this.head.replaceChildren(h("section.banner", {},
      h("h2", {}, `✦ xSgent v${hello.version}`),
      row("模型", h("b", {}, meta.model)),
      row("权限", h("span.perm." + meta.permission.level, {}, meta.permission.label), h("span.dim", {}, ` · 沙箱 ${meta.sandbox}`)),
      row("目录", h("span.blue", {}, (meta.remote ? `⇄ ${meta.remote}:` : "") + meta.place)),
      row("会话", meta.id + (meta.title ? ` · ${meta.title}` : ""))));
  }

  upsertItem(item) {
    const existing = this.nodes.get(item.id);
    const stuck = this.keepBottom(() => {
      const node = itemNode(item, { chat: this, folded: this.folded });
      if (existing) existing.node.replaceWith(node);
      else this.transcript.append(node);
      this.nodes.set(item.id, { item, node });
    });
    if (!stuck && !existing) this.drawJump(this.unseen + 1);
  }

  appendDelta(id, text) {
    const entry = this.nodes.get(id);
    if (!entry) return;
    entry.item.text += text;
    this.dirty.add(id);
    // 流式输出按固定节奏整体重排，不跟着每个字刷新
    this.flushTimer ||= setTimeout(() => {
      this.flushTimer = 0;
      this.keepBottom(() => {
        for (const key of this.dirty) {
          const { item, node } = this.nodes.get(key);
          $(".body", node).innerHTML = markdown(item.text);
        }
        this.dirty.clear();
      });
    }, 90);
  }

  async fork(item) {
    const snapshot = await attempt(this.call("session.fork", { item, ...this.leaving() }));
    if (!snapshot) return;
    this.showSnapshot(snapshot);
    if (snapshot.draft) this.setPrompt(snapshot.draft);
    toast("已分支为新会话，原会话不受影响");
  }

  // ---- 活动状态、目标与建议 ------------------------------------------------------

  showStatus(next) {
    this.status = next;
    this.statusAt = performance.now();
    this.drawStatus();
  }

  drawStatus() {
    const { status, activity } = this;
    activity.hidden = !status?.active;
    if (activity.hidden) return;
    const passed = status.waiting ? 0 : (performance.now() - this.statusAt) / 1000;
    const glyph = status.waiting ? "⏸" : SPINNER[Math.floor(performance.now() / 100) % SPINNER.length];
    activity.classList.toggle("waiting", status.waiting);
    activity.replaceChildren(h("b", {}, `${glyph} ${status.label}`),
      h("span.dim", {}, status.waiting ? ` · 本轮 ${formatElapsed(status.turn)} · 等待确认（计时已暂停）`
        : ` ${formatElapsed(status.phase + passed)} · 本轮 ${formatElapsed(status.turn + passed)}`));
  }

  refreshChat() {
    const { goal, running, suggesting, suggestions: items } = this.meta;
    this.goal.hidden = !goal;
    if (goal) this.goal.replaceChildren(h("b", {}, `⊙ 目标（${goal.status}）`), h("span.dim", {}, ` ${goal.detail} · `), goal.text);
    this.stop.hidden = !running;
    this.prefix.textContent = running ? "…" : "❯";
    this.suggestions.hidden = !suggesting && !items.length;
    this.suggestions.replaceChildren(...(suggesting ? [h("span.dim", {}, "✦ 正在生成下一问建议…")]
      : items.map((text) => h("button", { type: "button", onclick: () => this.setPrompt(text) }, text))));
  }

  // ---- 输入框 --------------------------------------------------------------------

  resize() {
    this.prompt.style.height = "auto";
    this.prompt.style.height = `${Math.min(this.prompt.scrollHeight, innerHeight * 0.4)}px`;
  }

  setPrompt(text) {
    this.prompt.value = text;
    this.prompt.focus();
    this.prompt.setSelectionRange(text.length, text.length);
    this.onEdited();
  }

  insertText(text) {
    this.setPrompt(this.prompt.value ? `${this.prompt.value.trimEnd()}\n${text}` : text);
  }

  resetInput() {
    this.history = [...this.nodes.values()].filter(({ item }) => item.kind === "user").map(({ item }) => item.text);
    this.historyIndex = null;
    this.prompt.value = store("draft:" + this.session) ?? "";
    this.onEdited();
  }

  onEdited() {
    this.resize();
    this.cycled = null;
    if (this.session) store("draft:" + this.session, this.prompt.value);
    this.refreshMenu();
  }

  async refreshMenu() {
    const line = this.prompt.value;
    if (!line.startsWith("/") || line.includes("\n")) return this.showMenu([]);
    const items = await this.call("complete", { line }).catch(() => []);
    if (this.prompt.value !== line) return; // 等结果时又输入了内容：以新的为准
    this.showMenu(items.length === 1 && items[0].value === line ? [] : items);
  }

  showMenu(items) {
    this.menu = items;
    this.picked = items.length ? 0 : -1;
    this.drawMenu();
  }

  drawMenu() {
    const box = this.slash;
    box.hidden = !this.menu.length;
    box.replaceChildren(...this.menu.map((item, index) =>
      h("div" + (index === this.picked ? ".active" : ""), {
        role: "option",
        ariaSelected: String(index === this.picked),
        onmousedown: (event) => { event.preventDefault(); this.accept(index); },
      }, h("b", {}, item.label), h("span.dim", {}, item.text))));
    $(".active", box)?.scrollIntoView({ block: "nearest" });
  }

  /** 填入一个候选；保留菜单，继续按 Tab 切到下一个。 */
  accept(index) {
    this.picked = index;
    this.prompt.value = this.cycled = this.menu[index].value;
    this.resize();
    store("draft:" + this.session, this.prompt.value);
    this.drawMenu();
  }

  complete() {
    const items = this.meta.suggestions;
    if (!this.prompt.value || (this.cycled !== null && items.includes(this.cycled))) {
      if (!items.length) return;
      this.prompt.value = this.cycled = items[(items.indexOf(this.cycled) + 1) % items.length];
      this.resize();
    } else if (this.menu.length) {
      this.accept(this.cycled === null ? this.picked : (this.picked + 1) % this.menu.length);
    }
  }

  browseHistory(step) {
    if (this.historyIndex === null) {
      if (step > 0 || !this.history.length) return false;
      this.draft = this.prompt.value;
      this.historyIndex = this.history.length;
    }
    const next = this.historyIndex + step;
    if (next < 0) return true;
    this.historyIndex = next >= this.history.length ? null : next;
    this.prompt.value = this.historyIndex === null ? this.draft : this.history[this.historyIndex];
    this.resize();
    return true;
  }

  async submit() {
    const text = this.prompt.value.trim();
    if (!text || !this.session) return;
    const session = this.session;
    let result;
    try {
      result = await api.call("input", { session, text });
    } catch (error) {
      return toast(error.message, "error"); // 没发出去：原文留在输入框
    }
    if (this.session === session && this.prompt.value.trim() === text) {
      this.prompt.value = "";
      this.onEdited();
    }
    store("draft:" + session, null);
    if (this.history.at(-1) !== text) this.history.push(text);
    this.historyIndex = null;
    this.toBottom(); // 自己提问：不管翻到哪里都回到最新
    if (result.ui) this.hooks.runUi(this, result);
  }

  interrupt() {
    return attempt(this.call("interrupt"));
  }

  onKey(event) {
    if (event.isComposing || event.keyCode === 229) return; // 输入法选词中
    const plain = !event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey;
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      this.submit();
    } else if (event.key === "Tab" && plain) {
      event.preventDefault();
      this.complete();
    } else if (event.key === "End" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      this.toBottom();
    } else if (event.key === "Escape" && this.menu.length) {
      this.showMenu([]);
    } else if (plain && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
      const step = event.key === "ArrowUp" ? -1 : 1;
      if (this.menu.length) {
        event.preventDefault();
        this.accept((this.picked + (this.cycled === null && step > 0 ? 0 : step) + this.menu.length) % this.menu.length);
        return;
      }
      // 多行输入里先移动光标，到了首/末行再翻历史
      const { selectionStart: at, value } = this.prompt;
      const edge = step < 0 ? !value.slice(0, at).includes("\n") : !value.slice(at).includes("\n");
      if (edge && this.browseHistory(step)) event.preventDefault();
    }
  }
}
