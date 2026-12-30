// 弹窗：审批、提问、设置、快捷键帮助、远程连接、选目录、改名与确认。
import { api, callHere, state } from "./api.js";
import { isUnknownOutcomeError } from "./api_state.js";
import {
  addPrompt,
  beginPromptSubmit,
  buildAskPayload as _buildAskPayload,
  createPromptState,
  defaultAskOptionId as _defaultAskOptionId,
  dropSessionPrompts,
  markPromptDone,
  markSubmittingUnknownOnDisconnect,
  resolvePromptSubmit,
  setSessionPrompts,
} from "./prompt_state.js";
import {
  advanceBaselineToSubmitted,
  beginSettingsOpen,
  validateModelContextProfiles,
  beginSettingsSave,
  buildSettingsSubmission,
  canonicalStringify,
  createSourceStoreDraft,
  normalizeSourceStore,
  normalizePrivacyProxy,
  SOURCE_STORE_KEYS,
  canMountSettingsDialog,
  createSettingsCoordinator,
  finishSettingsSave,
  isActiveSettingsDialog,
  isSettingsDirty,
  mountSettingsDialog,
  planSettingsReapply,
  reconcileAfterUnknownOutcome,
  unmountSettingsDialog,
} from "./settings_state.js";
import { getAvatars, openAvatarDialog } from "./avatars.js";
import { sourceEditor } from "./source_editor.js";
import { openPresetManagerDialog } from "./preset_manager.js";
import { modelContextEditor } from "./model_context_editor.js";
import { createUpdateDialog } from "./update_dialog.js";
import { $, attempt, diffView, h, highlight, icon, iconButton, isFunctionKey, keyLabel, keyName, makeDialogDraggable, openMenu, pathSeparatorOf, toast } from "./util.js";

/**
 * 打开一个模态框；返回 dialog 元素，关闭时自动移除并调用 onclose(returnValue)。
 * guard() 返回 false 时不关（有未保存的修改）；dismiss 为真时点窗口外面也关闭。
 */
let dialogTitleSerial = 0;
export function modal(title, body, { className = "", buttons = [], onclose, guard = null, dismiss = false, draggable = true } = {}) {
  const id = `xsgent-dialog-title-${++dialogTitleSerial}`;
  const header = h("header", {}, h("b", { id }, title), h("span.spacer"), iconButton("close", "关闭（Esc）", () => box.leave()));
  const box = h("dialog" + (className && "." + className.trim().replace(/\s+/g, ".")), { "aria-labelledby": id },
    header,
    h("div.dialog-body", {}, ...body), buttons.length ? h("footer", {}, ...buttons) : null);
  if (draggable && !matchMedia("(max-width: 900px)").matches) makeDialogDraggable(box, header);
  let asking = false;
  box.leave = async () => {
    if (asking) return;
    asking = true;
    try {
      if (!guard || await guard()) { box.close(); return true; }
      return false;
    } finally { asking = false; }
  };
  box.addEventListener("cancel", (event) => { if (guard && event.target === box) { event.preventDefault(); box.leave(); } });
  if (dismiss) box.addEventListener("pointerdown", (event) => {
    const { left, right, top, bottom } = box.getBoundingClientRect(), { clientX: x, clientY: y } = event;
    if (event.target === box && (x < left || x > right || y < top || y > bottom)) box.leave();
  });
  box.addEventListener("close", () => { box.remove(); onclose?.(box.returnValue); });
  document.body.append(box);
  box.tabIndex = -1;
  box.showModal();
  box.focus(); // 否则浏览器会聚焦右上角的关闭按钮；需要别的初始焦点的弹窗自己再设
  return box;
}

const updateDialog = createUpdateDialog({
  rpc: (op, args) => api.call(op, args),
  toast,
  getHello: () => state.hello,
  modal,
});
export function openVersionDialog() { updateDialog.open(); }

const button = (label, onclick, className = "") => h("button", { type: "button", onclick, className }, label);

export function promptText(title, value, action = "保存") {
  return new Promise((resolve) => {
    const input = h("input", { value, ariaLabel: title });
    const form = h("form", { onsubmit: (event) => { event.preventDefault(); box.close(input.value.trim()); } }, input);
    const box = modal(title, [form], { buttons: [button("取消", () => box.close("")), button(action, () => form.requestSubmit(), "primary")], onclose: resolve });
    input.focus();
    input.select();
  });
}

export function confirmBox(text, action, { danger = true, title = "请确认" } = {}) {
  return new Promise((resolve) => {
    const cancel = button("取消", () => box.close(""));
    const box = modal(title, [h("p.prewrap", {}, text)], {
      className: "small",
      buttons: [cancel, button(action, () => box.close("yes"), danger ? "danger" : "primary")],
      onclose: (value) => resolve(value === "yes"),
    });
    cancel.focus();
  });
}

/**
 * 逐级浏览目录并选定一个；取消返回空串。browse(path) → {path, parent, folders, sep?, drives?}。
 * 路径分隔符跟随目录所在平台（本机 Windows 为 \，POSIX/远端为 /），响应带 sep 时以它为准。
 * Windows 本机响应带 drives（如 C:\、D:\）：输入框清空（或只输入盘符前缀）时列出磁盘可选，
 * 在盘符根目录再往上（..\）也回到磁盘列表；POSIX/远端没有磁盘概念，保持原来的目录浏览。
 * 给了 create(parent, name) → {path} 时多一个“新建目录”按钮：在当前目录下建好后直接进入。
 *
 * 输入框像 shell 一样用：最后一个路径分隔符之前是目录（输入到新目录时自动列出它），之后是过滤词（边输边筛）；
 * Tab 补全：只剩一个候选时补全并进入，多个时先补到共同前缀，再按 Tab / Shift+Tab（或 ↑↓）依次切换；回车进入。
 */
export function chooseFolder(title, start, browse, create = null) {
  return new Promise((resolve) => {
    let listing = null; // 当前列出的目录 {path, parent, folders, sep, drives?}
    let listedFor = null; // 它对应输入框里的哪个目录部分
    let shown = []; // 过滤后的子目录名（磁盘模式下是匹配的磁盘）
    let cycle = null; // 正在切换候选：{items, index, base, partial}
    let timer = 0;
    let round = 0;
    let sep = pathSeparatorOf(start, "/"); // 当前目录树的分隔符：随浏览结果切换（本机/远端）
    let drives = []; // 本机磁盘根（Windows 如 C:\）；POSIX/远端为空
    const input = h("input", { ariaLabel: "目录路径", autocomplete: "off", spellcheck: false });
    const list = h("div.list.folder-list");
    const hint = h("p.dim", {}, "输入即过滤；Tab 补全（多个候选时继续按 Tab 切换），回车或点目录进入");
    const slash = (path) => {
      const text = String(path ?? "");
      return text.endsWith("/") || (sep === "\\" && text.endsWith("\\")) ? text : text + sep;
    };
    const split = (value) => {
      for (let i = value.length - 1; i >= 0; i--) {
        // Windows 用户可能直接粘贴正斜杠路径，也按分隔符处理
        if (value[i] === "/" || (sep === "\\" && value[i] === "\\")) {
          return [value.slice(0, i + 1), value.slice(i + 1)];
        }
      }
      return [null, value];
    };
    const applyListing = (result) => {
      listing = result;
      if (result.sep === "/" || result.sep === "\\") sep = result.sep;
      else sep = pathSeparatorOf(result.path, sep);
      if (Array.isArray(result.drives)) drives = result.drives;
      if (drives.length) {
        hint.textContent = "输入即过滤；清空输入可选磁盘；Tab 补全（多个候选时继续按 Tab 切换），回车或点目录进入";
      }
    };
    const filter = (partial) => {
      const key = partial.toLowerCase();
      const names = listing?.folders ?? [];
      if (!key) return names;
      const lower = (name) => name.toLowerCase();
      return [...names.filter((name) => lower(name).startsWith(key)),
        ...names.filter((name) => !lower(name).startsWith(key) && lower(name).includes(key))];
    };
    /** 输入框清空或输入了盘符（如 C:），或在磁盘列表视图下输入单字母时，Windows 本机切到磁盘列表。 */
    const drivesMode = () => {
      if (!drives.length) return false;
      const value = input.value.trim();
      return value === "" || /^[A-Za-z]:$/.test(value) || (listedFor === null && /^[A-Za-z]$/.test(value));
    };
    const matchingDrives = (partial = input.value.trim()) => {
      const key = partial.toLowerCase();
      return drives.filter((drive) => drive.toLowerCase().startsWith(key));
    };
    let makeBtn = null;
    const syncMakeButton = () => {
      if (makeBtn) makeBtn.disabled = drivesMode() || !listing;
    };
    const entry = (label, target, active = false) =>
      h("button.row.file.folder" + (active ? ".current" : ""), {
        type: "button",
        onclick: () => (target === "" ? openDrives() : open(target)),
      }, label);
    const drawDrives = (partial = "", problem = "") => {
      syncMakeButton();
      const items = matchingDrives(partial);
      shown = items;
      list.replaceChildren(
        problem ? h("p.warning", {}, problem) : "",
        ...items.map((drive) => entry(drive, drive)),
        items.length || problem ? "" : h("p.dim.empty", {}, partial ? `没有匹配“${partial}”的磁盘` : "没有可用磁盘"));
    };
    const draw = (partial = "", problem = "") => {
      if (drivesMode()) return drawDrives(input.value.trim(), problem);
      syncMakeButton();
      shown = filter(partial);
      const atRoot = Boolean(listing) && listing.parent === listing.path;
      const up = !partial && listing && listing.parent !== listing.path
        ? entry(`..${sep}`, listing.parent)
        : !partial && atRoot && drives.length
          ? entry(`..${sep}`, "") // 盘符根目录再往上：回到磁盘列表
          : "";
      list.replaceChildren(
        problem ? h("p.warning", {}, problem) : "",
        up,
        ...shown.map((name) => entry(name + sep, slash(listing.path) + name, cycle?.items[cycle.index] === name)),
        shown.length || problem ? "" : h("p.dim.empty", {}, partial ? `没有匹配“${partial}”的目录` : "没有子目录"));
      list.querySelector(".current")?.scrollIntoView({ block: "nearest" });
    };
    /** 进入一个目录：列出它，输入框换成它的完整路径。 */
    const open = async (path) => {
      cycle = null;
      clearTimeout(timer);
      const mine = ++round;
      const result = await attempt(browse(path));
      if (!result || mine !== round) return;
      applyListing(result);
      input.value = listedFor = slash(result.path);
      draw("");
      input.focus();
    };
    /** 回到磁盘列表（清空输入，仅 Windows 本机有磁盘时）。 */
    const openDrives = () => {
      cycle = null;
      clearTimeout(timer);
      round++;
      listing = null;
      input.value = "";
      listedFor = null;
      draw("");
      input.focus();
    };
    /** 边输边过滤：目录部分变了就（防抖后）列出新目录，再按过滤词筛选。 */
    const onInput = () => {
      cycle = null;
      clearTimeout(timer);
      const [dir, partial] = split(input.value);
      if (drivesMode()) return drawDrives(input.value.trim());
      if (dir === null || dir === listedFor) return draw(partial);
      timer = setTimeout(async () => {
        const mine = ++round;
        const result = await browse(dir).catch((error) => ({ error }));
        if (mine !== round) return;
        if (result.error) return draw(partial, `打不开 ${dir}：${result.error.message}`);
        applyListing(result);
        listedFor = dir;
        const [, latest] = split(input.value);
        draw(latest);
      }, 150);
    };
    const commonPrefix = (names) => names.reduce((prefix, name) => {
      let size = 0;
      while (size < prefix.length && size < name.length && prefix[size].toLowerCase() === name[size].toLowerCase()) size++;
      return prefix.slice(0, size);
    });
    const step = (direction) => {
      if (!cycle) {
        const [dir, partial] = split(input.value);
        if (!shown.length || !listing) return;
        cycle = { items: shown, index: direction > 0 ? -1 : 0, base: dir ?? slash(listing.path), partial };
      }
      const { items } = cycle;
      cycle.index = (cycle.index + direction + items.length) % items.length;
      input.value = cycle.base + items[cycle.index];
      draw(cycle.partial);
    };
    const complete = (direction) => {
      if (drivesMode()) {
        const matches = matchingDrives();
        if (matches.length === 1) return open(matches[0]);
        return draw("");
      }
      if (cycle) return step(direction);
      const [dir, partial] = split(input.value);
      if (!listing || !shown.length) return;
      const base = dir ?? slash(listing.path);
      if (shown.length === 1) return open(base + shown[0]);
      const starts = shown.filter((name) => name.toLowerCase().startsWith(partial.toLowerCase()));
      const prefix = starts.length ? commonPrefix(starts) : "";
      if (prefix.length > partial.length) {
        input.value = base + prefix;
        return draw(prefix);
      }
      step(direction);
    };
    input.addEventListener("input", onInput);
    input.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if (event.key === "Tab") {
        event.preventDefault();
        complete(event.shiftKey ? -1 : 1);
      } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (drivesMode()) return;
        step(event.key === "ArrowDown" ? 1 : -1);
      } else if (event.key === "Escape" && cycle) {
        event.preventDefault(); // 退出切换，回到原来输入的过滤词
        input.value = cycle.base + cycle.partial;
        const { partial } = cycle;
        cycle = null;
        draw(partial);
      }
    });
    const enter = () => {
      const value = input.value.trim();
      if (drivesMode()) {
        const matches = matchingDrives(value);
        if (value && matches.length === 1) return open(matches[0]);
        return;
      }
      const [dir, partial] = split(value);
      // 仅在当前列出的目录未切换且过滤词正好只剩一个目录时，回车直接进入它
      if (listing && (dir === null || dir === listedFor) && !cycle && partial && shown.length === 1) {
        return open(slash(listing.path) + shown[0]);
      }
      open(value || listing?.path || start);
    };
    const form = h("form", { onsubmit: (event) => { event.preventDefault(); enter(); } }, input);
    const choose = async () => {
      const value = input.value.trim();
      if (drivesMode()) {
        const matches = matchingDrives(value);
        if (matches.length !== 1) return;
        const result = await attempt(browse(matches[0]));
        if (result) box.close(result.path);
        return;
      }
      const [, partial] = split(value);
      const target = partial || cycle ? value : listing?.path;
      if (!target) return;
      const result = await attempt(browse(target));
      if (result) box.close(result.path);
    };
    const makeFolder = async () => {
      if (drivesMode() || !listing) return;
      const name = await promptText(`新目录名（建在 ${listing.path} 下）`, "", "创建");
      if (!name) return;
      const created = await attempt(create(listing.path, name));
      if (created) open(created.path);
    };
    makeBtn = create ? button("新建目录…", makeFolder) : null;
    const box = modal(title, [form, hint, list], {
      buttons: [
        makeBtn,
        button("取消", () => box.close("")),
        button("使用此目录", choose, "primary"),
      ].filter(Boolean),
      onclose: resolve,
    });
    syncMakeButton();
    open(start);
  });
}

// ---- 审批与提问（共用同一模态通道：审批优先于提问） --------------------------------

// 所有待审批 / 待回答项统一交由 prompt_state.js 管理；按 (session, kind, id) 隔离。
let promptState = createPromptState();
let dockResolver = null;
const inlineCards = new Map(); // session -> { kind, id, el }
let approvalBox = null;
let askBox = null;

export function defaultAskOptionId(ask) {
  return _defaultAskOptionId(ask);
}

export function buildAskPayload(session, ask, choice) {
  return _buildAskPayload(session, ask, choice);
}

api.addEventListener("close", (event) => {
  const epoch = event?.detail?.epoch ?? 0;
  promptState = markSubmittingUnknownOnDisconnect(promptState, epoch);
});

/** 注册会话内嵌卡片停靠槽解析器，使审批与选项询问以内嵌小卡片形式留在对应会话内。 */
export function setPromptDockResolver(resolver) {
  dockResolver = typeof resolver === "function" ? resolver : null;
  pumpDialogs();
}

function clearInlineCard(session) {
  const entry = inlineCards.get(session);
  if (entry) {
    entry.el.dataset.done = "1";
    entry.el.remove();
    inlineCards.delete(session);
  }
  const dock = dockResolver?.(session);
  if (dock && !dock.childElementCount) dock.hidden = true;
}

function submitApproval(session, id, outcome, shownItem) {
  const current = promptState.approvals.find((entry) => entry.session === session && entry.id === id);
  if (!current || JSON.stringify(current.item) !== JSON.stringify(shownItem)) {
    pumpDialogs();
    return false;
  }
  const started = beginPromptSubmit(promptState, "approval", session, id, { epoch: api.epoch });
  promptState = started.state;
  if (!started.accepted) return false;
  const seq = started.submitSeq;
  api.call("approve", { session, approval: id, outcome: outcome || "reject" }).then(
    () => {
      promptState = resolvePromptSubmit(promptState, "approval", session, id, seq, {
        outcome: "acknowledged",
      });
      // 若服务端尚未推 approval.done，保持已确认隐藏，等待 done 最终移除
      pumpDialogs();
    },
    (err) => {
      const message = err instanceof Error ? err.message : String(err || "提交失败");
      const unknown = isUnknownOutcomeError(err) || message.includes("已经处理过了");
      promptState = resolvePromptSubmit(promptState, "approval", session, id, seq, {
        outcome: unknown ? "unknown" : "rejected",
        error: message,
      });
      toast(unknown ? `${message}（结果待同步）` : message, "warning");
      if (unknown) api.dispatchEvent(new CustomEvent("prompt-resync", { detail: { session } }));
      pumpDialogs();
    },
  );
  return true;
}

function submitAsk(session, id, payload) {
  const started = beginPromptSubmit(promptState, "ask", session, id, { epoch: api.epoch });
  promptState = started.state;
  if (!started.accepted) return false;
  const seq = started.submitSeq;
  api.call("ask.respond", payload).then(
    () => {
      promptState = resolvePromptSubmit(promptState, "ask", session, id, seq, {
        outcome: "acknowledged",
      });
      pumpDialogs();
    },
    (err) => {
      const message = err instanceof Error ? err.message : String(err || "提交失败");
      const unknown = isUnknownOutcomeError(err) || message.includes("已经处理过了");
      promptState = resolvePromptSubmit(promptState, "ask", session, id, seq, {
        outcome: unknown ? "unknown" : "rejected",
        error: message,
      });
      toast(unknown ? `${message}（结果待同步）` : message, "warning");
      if (unknown) api.dispatchEvent(new CustomEvent("prompt-resync", { detail: { session } }));
      pumpDialogs();
    },
  );
  return true;
}

function renderInlineApproval(dock, entry, pendingCount) {
  const { session, item } = entry;
  const row = (label, value, className = "") => (value ? [h("dt", {}, label), h("dd", { className }, value)] : []);
  const change = item.change && [
    h("p.inline-card-diff-head", {}, h("b", {}, item.change.newFile ? "新增文件 " : "修改文件 "), h("span.add", {}, `+${item.change.added}`), " ", h("span.del", {}, `-${item.change.removed}`)),
    item.change.lines.length ? diffView(item.change.lines.join("\n")) : null,
    item.change.truncated ? h("p.dim", {}, "…（只显示开头）") : null,
  ];
  const argsBlock = item.arguments
    ? h("details.inline-card-details", {},
      h("summary", {}, "查看参数"),
      h("pre.hljs", { innerHTML: highlight(item.arguments, "json") }))
    : null;
  const finish = (outcome) => {
    if (card.dataset.done) return;
    if (!submitApproval(session, item.id, outcome, item)) return;
    card.dataset.done = "1";
    inlineCards.delete(session);
    card.remove();
    if (!dock.childElementCount) dock.hidden = true;
    pumpDialogs();
  };
  const rejectBtn = button("拒绝 (n)", () => finish("reject"), "danger");
  const card = h("section.inline-prompt-card.approval-card", {
    tabIndex: -1,
    role: "region",
    ariaLabel: "需要审批",
    "data-id": item.id,
    "data-kind": "approval",
  },
    h("header.inline-prompt-head", {},
      h("span.inline-prompt-badge.is-approval", {}, "审批"),
      h("strong.inline-prompt-title", {}, item.tool || "需要审批"),
      item.mode ? h("span.inline-prompt-mode", {}, `→ ${item.mode}`) : null,
      pendingCount > 1 ? h("span.inline-prompt-count", {}, `还有 ${pendingCount - 1} 项`) : null),
    h("div.inline-prompt-body", {},
      h("dl.inline-prompt-dl", {},
        row("来自", item.agent),
        row(item.mode ? "理由" : "说明", item.reason),
        row("始终允许时", item.rule && `本会话内记住「${item.rule}」`)),
      argsBlock,
      ...(change ?? [])),
    h("footer.inline-prompt-foot", {},
      h("span.dim.inline-prompt-hint", {}, "y 允许一次 · n 拒绝" + (item.rule ? " · a 始终允许" : "")),
      h("span.spacer"),
      rejectBtn,
      item.rule ? button("始终允许 (a)", () => finish("session")) : null,
      button("允许一次 (y)", () => finish("once"), "primary")));
  const shownAt = performance.now();
  card.addEventListener("keydown", (event) => {
    if (event.ctrlKey || event.altKey || event.metaKey) return;
    if (performance.now() - shownAt < 300) return event.preventDefault();
    const outcome = { y: "once", n: "reject", a: item.rule ? "session" : undefined, Escape: "reject" }[event.key];
    if (outcome) { event.preventDefault(); finish(outcome); }
  });
  dock.replaceChildren(card);
  dock.hidden = false;
  inlineCards.set(session, { kind: "approval", id: item.id, item, el: card });
}

function renderInlineAsk(dock, entry, pendingCount) {
  const { session, item } = entry;
  const options = Array.isArray(item.options) ? item.options : [];
  const allowCustom = item.allowCustom !== false;
  const allowSkip = item.allowSkip !== false;
  let mode = "option";
  let selectedId = defaultAskOptionId(item);
  let customOpen = false;

  const optionButtons = [];
  const optionsGroup = h("div.ask-options.inline-ask-options", {
    role: "radiogroup",
    ariaLabel: item.header || item.question || "选项",
  });
  const customInput = allowCustom
    ? h("input.ask-custom-input", {
      type: "text",
      maxLength: 500,
      placeholder: "输入你的回答（Enter 提交）",
      autocomplete: "off",
      ariaLabel: "其他回答",
    })
    : null;
  const customCount = allowCustom ? h("span.dim.ask-custom-count") : null;
  const customWrap = allowCustom ? h("div.ask-custom-wrap", { hidden: true }, customInput, customCount) : null;
  const customToggle = allowCustom
    ? h("button.ask-custom-toggle", { type: "button", onclick: () => openCustom(true) }, "其他回答…")
    : null;
  const customArea = allowCustom ? h("div.ask-custom", {}, customToggle, customWrap) : null;

  const currentPayload = () => buildAskPayload(session, item, {
    mode,
    optionId: selectedId,
    customText: customInput?.value ?? "",
  });

  const finishWith = (payload) => {
    if (card.dataset.done || !payload) return;
    if (!submitAsk(session, item.id, payload)) return;
    card.dataset.done = "1";
    inlineCards.delete(session);
    card.remove();
    if (!dock.childElementCount) dock.hidden = true;
    pumpDialogs();
  };

  const submitBtn = button("提交 (Enter)", () => finishWith(currentPayload()), "primary");
  const skipBtn = allowSkip ? button("跳过 (Esc)", () => finishWith(buildAskPayload(session, item, { mode: "skip" }))) : null;

  const syncUi = () => {
    for (const btn of optionButtons) {
      const active = mode === "option" && btn.dataset.optionId === selectedId;
      btn.classList.toggle("is-selected", active);
      btn.setAttribute("aria-checked", active ? "true" : "false");
    }
    if (allowCustom && customWrap && customToggle) {
      customWrap.hidden = !customOpen;
      customArea.classList.toggle("is-active", mode === "custom");
      customToggle.classList.toggle("is-active", mode === "custom");
      const len = (customInput.value || "").trim().length;
      customCount.textContent = len >= 400 ? `${len}/500` : "";
    }
    submitBtn.disabled = !currentPayload();
  };

  const selectOption = (optionId, { focus = false } = {}) => {
    mode = "option";
    selectedId = optionId;
    syncUi();
    if (focus) optionButtons.find((btn) => btn.dataset.optionId === optionId)?.focus();
  };

  const openCustom = (focusInput = true) => {
    if (!allowCustom) return;
    customOpen = true;
    mode = "custom";
    syncUi();
    if (focusInput) customInput?.focus();
  };

  for (let i = 0; i < options.length; i += 1) {
    const opt = options[i];
    const btn = h("button.ask-option" + (opt.recommended ? ".is-recommended" : ""), {
      type: "button",
      role: "radio",
      "data-option-id": opt.id,
      onclick: () => selectOption(opt.id),
      ondblclick: () => { selectOption(opt.id); finishWith(currentPayload()); },
    },
      h("span.ask-idx", {}, String(i + 1)),
      h("span.ask-opt-body", {},
        h("span.ask-opt-head", {},
          h("span.ask-label", {}, opt.label || ""),
          opt.recommended ? h("span.ask-rec-badge", {}, icon("sparkles"), h("span", {}, "推荐")) : null),
        opt.description ? h("span.ask-desc", {}, opt.description) : null));
    optionButtons.push(btn);
    optionsGroup.append(btn);
  }

  if (customInput) {
    customInput.addEventListener("focus", () => { mode = "custom"; customOpen = true; syncUi(); });
    customInput.addEventListener("input", () => { mode = "custom"; syncUi(); });
  }

  const card = h("section.inline-prompt-card.ask-card", {
    tabIndex: -1,
    role: "region",
    ariaLabel: item.header || "需要你的选择",
    "data-id": item.id,
    "data-kind": "ask",
  },
    h("header.inline-prompt-head", {},
      h("span.inline-prompt-badge.is-ask", {}, item.header || "请选择"),
      h("strong.inline-prompt-title", {}, item.question || "需要你的选择"),
      pendingCount > 1 ? h("span.inline-prompt-count", {}, `还有 ${pendingCount - 1} 项`) : null),
    h("div.inline-prompt-body", {}, optionsGroup, customArea),
    h("footer.inline-prompt-foot", {},
      h("span.dim.inline-prompt-hint", {}, "1–4 选择 · Enter 提交" + (allowCustom ? " · o 其他" : "") + (allowSkip ? " · Esc 跳过" : "")),
      h("span.spacer"),
      skipBtn,
      submitBtn));

  const shownAt = performance.now();
  card.addEventListener("keydown", (event) => {
    if (event.isComposing || event.ctrlKey || event.altKey || event.metaKey) return;
    if (performance.now() - shownAt < 300) return event.preventDefault();
    const inInput = event.target === customInput;
    if (inInput) {
      if (event.key === "Enter") { event.preventDefault(); finishWith(currentPayload()); }
      return;
    }
    if (event.key >= "1" && event.key <= "4") {
      const idx = Number(event.key) - 1;
      if (idx < options.length) { event.preventDefault(); selectOption(options[idx].id, { focus: true }); }
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (!options.length) return;
      event.preventDefault();
      const curIdx = options.findIndex((opt) => opt.id === selectedId);
      const delta = event.key === "ArrowDown" ? 1 : -1;
      const nextIdx = curIdx < 0 ? 0 : (curIdx + delta + options.length) % options.length;
      selectOption(options[nextIdx].id, { focus: true });
      return;
    }
    if ((event.key === "o" || event.key === "O") && allowCustom) {
      event.preventDefault();
      openCustom(true);
      return;
    }
    if (event.key === "Escape" && allowSkip) {
      event.preventDefault();
      finishWith(buildAskPayload(session, item, { mode: "skip" }));
      return;
    }
    if (event.key === "Enter") {
      if (event.target === skipBtn || event.target === customToggle) return;
      event.preventDefault();
      finishWith(currentPayload());
    }
  });

  dock.replaceChildren(card);
  dock.hidden = false;
  inlineCards.set(session, { kind: "ask", id: item.id, el: card });
  syncUi();
}

const isPresentable = (entry) =>
  entry.clientSubmit === "idle" || entry.clientSubmit === "rejected";

function pumpDialogs() {
  const visibleApprovals = promptState.approvals.filter(isPresentable);
  const visibleAsks = promptState.asks.filter(isPresentable);
  const activeSessions = new Set([
    ...visibleApprovals.map((a) => a.session),
    ...visibleAsks.map((a) => a.session),
    ...inlineCards.keys(),
  ]);
  const fallbackApprovals = [];
  const fallbackAsks = [];

  for (const session of activeSessions) {
    const sessApprovals = visibleApprovals.filter((a) => a.session === session);
    const sessAsks = visibleAsks.filter((a) => a.session === session);
    const dock = dockResolver?.(session) ?? null;
    if (!dock) {
      fallbackApprovals.push(...sessApprovals);
      fallbackAsks.push(...sessAsks);
      if (inlineCards.has(session)) clearInlineCard(session);
      continue;
    }
    const existing = inlineCards.get(session);
    if (sessApprovals.length) {
      const top = sessApprovals[0];
      if (!existing || existing.kind !== "approval" || existing.id !== top.id || JSON.stringify(existing.item) !== JSON.stringify(top.item) || !dock.contains(existing.el)) {
        if (existing) clearInlineCard(session);
        renderInlineApproval(dock, top, sessApprovals.length + sessAsks.length);
      }
    } else if (sessAsks.length) {
      const top = sessAsks[0];
      if (!existing || existing.kind !== "ask" || existing.id !== top.id || !dock.contains(existing.el)) {
        renderInlineAsk(dock, top, sessAsks.length);
      }
    } else {
      clearInlineCard(session);
    }
  }

  // 仅当存在未挂载到任何会话面板的孤立请求时，回退到传统模态框
  if (approvalBox) {
    const current = fallbackApprovals.find((entry) => entry.session === approvalBox.dataset.session && entry.id === approvalBox.dataset.id);
    if (!current || JSON.stringify(current.item) !== JSON.stringify(approvalBox.promptItem)) closeApproval();
  }
  if (approvalBox || askBox) return;
  if (fallbackApprovals.length) {
    openApproval(fallbackApprovals[0]);
    return;
  }
  if (fallbackAsks.length) {
    openAsk(fallbackAsks[0]);
  }
}

/** 某个会话的完整待审批列表（来自快照）。 */
export function setApprovals(session, list) {
  promptState = setSessionPrompts(promptState, "approval", session, list);
  if (
    approvalBox &&
    !promptState.approvals.some(
      (entry) =>
        entry.id === approvalBox.dataset.id &&
        entry.session === approvalBox.dataset.session &&
        isPresentable(entry),
    )
  ) {
    closeApproval();
  }
  pumpDialogs();
}

/** 页面不再看这个会话：撤下它的审批投影（服务端仍在等，不发送拒绝）。 */
export function dropApprovals(session) {
  promptState = dropSessionPrompts(promptState, "approval", session);
  if (approvalBox?.dataset.session === session) closeApproval();
  pumpDialogs();
}

export function addApproval(session, approval) {
  promptState = addPrompt(promptState, "approval", session, approval);
  pumpDialogs();
}

export function removeApproval(id, session = null) {
  const res = markPromptDone(promptState, "approval", id, session);
  promptState = res.state;
  if (
    approvalBox &&
    approvalBox.dataset.id === id &&
    (!session || approvalBox.dataset.session === session) &&
    res.removed.length > 0
  ) {
    closeApproval();
  }
  pumpDialogs();
  return res.needsResync;
}

function closeApproval() {
  const box = approvalBox;
  if (!box) return;
  approvalBox = null;
  box.dataset.done = "1"; // 服务端已撤下或会话切离：关闭时不要回传拒绝
  box.close();
}

function openApproval(entry) {
  if (approvalBox || askBox || !entry) return;
  const { session, item } = entry;
  const row = (label, value, className = "") => value ? [h("dt", {}, label), h("dd", { className }, value)] : [];
  const change = item.change && [
    h("p", {}, h("b", {}, item.change.newFile ? "新增文件 " : "修改文件 "), h("span.add", {}, `+${item.change.added}`), " ", h("span.del", {}, `-${item.change.removed}`)),
    item.change.lines.length ? diffView(item.change.lines.join("\n")) : null,
    item.change.truncated ? h("p.dim", {}, "…（只显示开头，完整内容见上方参数）") : null,
  ];
  const reject = button("拒绝 (n)", () => box.close("reject"), "danger");
  const box = modal("需要审批", [
    h("dl", {}, row("会话", state.titleOf?.(session)), row("工具", item.tool, "blue"), row("来自", item.agent), row("申请升权到", item.mode, "error"),
      row(item.mode ? "理由" : "说明", item.reason), row("始终允许时", item.rule && `本会话内记住「${item.rule}」`)),
    item.arguments ? h("pre.hljs", { innerHTML: highlight(item.arguments, "json") }) : null,
    ...(change ?? []),
  ], {
    className: "approval",
    buttons: [h("span.dim", {}, "Esc / 关闭 = 拒绝"), h("span.spacer"), reject,
      item.rule ? button("本会话始终允许 (a)", () => box.close("session")) : null, button("允许一次 (y)", () => box.close("once"), "primary")].filter(Boolean),
    onclose: (outcome) => {
      if (box.dataset.done) return;
      approvalBox = null;
      submitApproval(session, item.id, outcome || "reject", item);
      pumpDialogs();
    },
  });
  approvalBox = box;
  box.promptItem = item;
  box.dataset.id = item.id;
  box.dataset.session = session;
  const shownAt = performance.now();
  box.addEventListener("keydown", (event) => {
    if (event.ctrlKey || event.altKey || event.metaKey) return;
    if (performance.now() - shownAt < 400) return event.preventDefault();
    const outcome = { y: "once", n: "reject", a: item.rule ? "session" : undefined }[event.key];
    if (outcome) { event.preventDefault(); box.close(outcome); }
  });
  reject.focus();
}

/** 某个会话的完整待回答提问列表（来自快照）。 */
export function setAsks(session, list) {
  promptState = setSessionPrompts(promptState, "ask", session, list);
  if (
    askBox &&
    !promptState.asks.some(
      (entry) =>
        entry.id === askBox.dataset.id &&
        entry.session === askBox.dataset.session &&
        isPresentable(entry),
    )
  ) {
    closeAsk();
  }
  pumpDialogs();
}

/** 页面不再看这个会话：撤下它的提问弹窗投影（服务端仍在等，不发送跳过）。 */
export function dropAsks(session) {
  promptState = dropSessionPrompts(promptState, "ask", session);
  if (askBox?.dataset.session === session) closeAsk();
  pumpDialogs();
}

export function addAsk(session, ask) {
  promptState = addPrompt(promptState, "ask", session, ask);
  pumpDialogs();
}

export function removeAsk(id, session = null) {
  const res = markPromptDone(promptState, "ask", id, session);
  promptState = res.state;
  if (
    askBox &&
    askBox.dataset.id === id &&
    (!session || askBox.dataset.session === session) &&
    res.removed.length > 0
  ) {
    closeAsk();
  }
  pumpDialogs();
  return res.needsResync;
}

function closeAsk() {
  const box = askBox;
  if (!box) return;
  askBox = null;
  box.dataset.done = "1"; // 服务端已撤下或会话切离：关闭时不再回传
  box.close();
}

function openAsk(entry) {
  if (approvalBox || askBox || !entry) return;
  const { session, item } = entry;
  const options = Array.isArray(item.options) ? item.options : [];
  const allowCustom = item.allowCustom !== false;
  const allowSkip = item.allowSkip !== false;

  let mode = "option";
  let selectedId = defaultAskOptionId(item);
  let customOpen = false;
  let submittedPayload = null;

  const sessionTitle = state.titleOf?.(session) || "";
  const metaRow = (item.header || sessionTitle)
    ? h("div.ask-meta", {},
      item.header ? h("span.ask-header-tag", {}, item.header) : null,
      sessionTitle ? h("span.dim.ask-session", {}, sessionTitle) : null)
    : null;
  const questionEl = h("p.ask-question", {}, item.question || "");

  const optionButtons = [];
  const optionsGroup = h("div.ask-options", {
    role: "radiogroup",
    ariaLabel: item.header || item.question || "选项",
  });

  const customInput = allowCustom
    ? h("input.ask-custom-input", {
      type: "text",
      maxLength: 500,
      placeholder: "输入你的回答（Enter 提交）",
      autocomplete: "off",
      ariaLabel: "其他回答",
    })
    : null;
  const customCount = allowCustom ? h("span.dim.ask-custom-count") : null;
  const customWrap = allowCustom ? h("div.ask-custom-wrap", { hidden: true }, customInput, customCount) : null;
  const customToggle = allowCustom
    ? h("button.ask-custom-toggle", {
      type: "button",
      onclick: () => openCustom(true),
    }, "其他回答…")
    : null;
  const customArea = allowCustom ? h("div.ask-custom", {}, customToggle, customWrap) : null;

  const submitBtn = button("提交 (Enter)", () => submit(), "primary");
  const skipBtn = allowSkip ? button("跳过 (Esc)", () => box.close("skip")) : null;

  const currentPayload = () => buildAskPayload(session, item, {
    mode,
    optionId: selectedId,
    customText: customInput?.value ?? "",
  });

  const syncUi = () => {
    for (const btn of optionButtons) {
      const active = mode === "option" && btn.dataset.optionId === selectedId;
      btn.classList.toggle("is-selected", active);
      btn.setAttribute("aria-checked", active ? "true" : "false");
    }
    if (allowCustom && customWrap && customToggle) {
      customWrap.hidden = !customOpen;
      customArea.classList.toggle("is-active", mode === "custom");
      customToggle.classList.toggle("is-active", mode === "custom");
      const len = (customInput.value || "").trim().length;
      customCount.textContent = len >= 400 ? `${len}/500` : "";
    }
    submitBtn.disabled = !currentPayload();
  };

  const selectOption = (optionId, { focus = false } = {}) => {
    mode = "option";
    selectedId = optionId;
    syncUi();
    if (focus) {
      const target = optionButtons.find((btn) => btn.dataset.optionId === optionId);
      target?.focus();
    }
  };

  const openCustom = (focusInput = true) => {
    if (!allowCustom) return;
    customOpen = true;
    mode = "custom";
    syncUi();
    if (focusInput) customInput?.focus();
  };

  const submit = () => {
    const payload = currentPayload();
    if (!payload) return;
    submittedPayload = payload;
    box.close("submit");
  };

  for (let i = 0; i < options.length; i += 1) {
    const opt = options[i];
    const btn = h("button.ask-option" + (opt.recommended ? ".is-recommended" : ""), {
      type: "button",
      role: "radio",
      "data-option-id": opt.id,
      onclick: () => selectOption(opt.id),
      ondblclick: () => { selectOption(opt.id); submit(); },
    },
      h("span.ask-idx", {}, String(i + 1)),
      h("span.ask-opt-body", {},
        h("span.ask-opt-head", {},
          h("span.ask-label", {}, opt.label || ""),
          opt.recommended ? h("span.ask-rec-badge", {}, icon("sparkles"), h("span", {}, "推荐")) : null),
        opt.description ? h("span.ask-desc", {}, opt.description) : null));
    optionButtons.push(btn);
    optionsGroup.append(btn);
  }

  if (customInput) {
    customInput.addEventListener("focus", () => {
      mode = "custom";
      customOpen = true;
      syncUi();
    });
    customInput.addEventListener("input", () => {
      mode = "custom";
      syncUi();
    });
  }

  const hintParts = ["1–4 选择", "↑↓ 移动", "Enter 提交"];
  if (allowCustom) hintParts.push("o 其他");
  if (allowSkip) hintParts.push("Esc 跳过");

  const box = modal("需要你的选择", [metaRow, questionEl, optionsGroup, customArea].filter(Boolean), {
    className: "ask",
    guard: allowSkip ? null : () => Boolean(submittedPayload || box.dataset.done),
    buttons: [h("span.dim.ask-hint", {}, hintParts.join(" · ")), h("span.spacer"), skipBtn, submitBtn].filter(Boolean),
    onclose: (outcome) => {
      if (box.dataset.done) return;
      askBox = null;
      const payload = outcome === "submit" && submittedPayload
        ? submittedPayload
        : buildAskPayload(session, item, { mode: "skip" });
      if (payload) submitAsk(session, item.id, payload);
      pumpDialogs();
    },
  });
  askBox = box;
  box.dataset.id = item.id;
  box.dataset.session = session;
  syncUi();

  const shownAt = performance.now();
  box.addEventListener("keydown", (event) => {
    if (event.isComposing || event.ctrlKey || event.altKey || event.metaKey) return;
    if (performance.now() - shownAt < 400) return event.preventDefault();
    const inInput = event.target === customInput;
    if (inInput) {
      if (event.key === "Enter") {
        event.preventDefault();
        submit();
      }
      return;
    }
    if (event.key >= "1" && event.key <= "4") {
      const idx = Number(event.key) - 1;
      if (idx < options.length) {
        event.preventDefault();
        selectOption(options[idx].id, { focus: true });
      }
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (!options.length) return;
      event.preventDefault();
      const curIdx = options.findIndex((opt) => opt.id === selectedId);
      const delta = event.key === "ArrowDown" ? 1 : -1;
      const nextIdx = curIdx < 0 ? 0 : (curIdx + delta + options.length) % options.length;
      selectOption(options[nextIdx].id, { focus: true });
      return;
    }
    if ((event.key === "o" || event.key === "O") && allowCustom) {
      event.preventDefault();
      openCustom(true);
      return;
    }
    if (event.key === "Enter") {
      if (event.target === skipBtn || event.target === customToggle) return;
      event.preventDefault();
      submit();
    }
  });

  const initialBtn = optionButtons.find((btn) => btn.dataset.optionId === selectedId) ?? optionButtons[0];
  initialBtn?.focus();
}

// ---- 帮助 -----------------------------------------------------------------------

export function helpDialog() {
  const table = (rows) => h("table", {}, ...rows.map(([key, text]) => h("tr", {}, h("th", {}, key), h("td", {}, text))));
  return modal("快捷键与命令速查", [
    h("h3", {}, "键盘与交互"),
    table([["Enter / Shift+Enter", "发送 / 换行"],
      ...state.hello.actions.map((action) => [keyLabel(state.keys[action.id]), action.description]),
      ["Tab", "补全斜杠命令；输入框为空时填入下一问建议"], ["↑ / ↓", "选择候选，或浏览输入历史"],
      ["Ctrl+C", "没有选中文字时中断当前回合"], ["Esc 再按 f", "给看得见的按钮和列表贴字母，按字母跳转；i 回到输入框，? 打开本页"],
      ["终端内", "除定位面板的键外都交给终端；Ctrl+Shift+C / V 复制粘贴"]]),
    h("h3", {}, "斜杠命令"),
    table(state.hello.commands.map((command) => [`${command.name} ${command.usage}`, command.description])),
  ], { className: "wide help", dismiss: true });
}

// ---- 远程工作区 -------------------------------------------------------------------

let progress = null;
export const showProgress = (text) => { if (progress) progress.textContent = text; };

/** 连接表单；成功时返回会话快照，取消返回 null。reconnect = {session, remote, cwd} 时重新打开远端会话。 */
export function remoteDialog(form, reconnect, extra = {}) {
  return new Promise((resolve) => {
    let result = null;
    let closed = false;
    const field = (name, label, placeholder, type = "text") => {
      const input = h("input", { name, type, placeholder, value: form?.[name] ?? "", autocomplete: "off" });
      return h("label", {}, h("span", {}, label), input);
    };
    const note = h("p.dim.prewrap");
    const submit = h("button.primary", { type: "submit" }, "连接");
    const platformField = () => {
      const select = h(
        "select",
        { name: "platform" },
        h("option", { value: "auto" }, "自动探测（Linux / macOS 自动识别，失败时提示）"),
        h("option", { value: "linux" }, "Linux"),
        h("option", { value: "macos" }, "macOS"),
        h("option", { value: "windows" }, "Windows"),
      );
      select.value = form?.platform || "auto";
      return h("label", {}, h("span", {}, "远端系统"), select);
    };
    const fields = reconnect
      ? [h("p", {}, `${reconnect.remote} ${reconnect.cwd}`), field("password", "密码", "可选；留空则用 SSH 密钥", "password")]
      : [field("host", "主机 / IP", "10.0.0.5"), field("user", "账号", "登录用户名"),
        field("password", "密码", "可选；留空则用 SSH 密钥", "password"),
        field("port", "端口", "可选；默认 22 或 ~/.ssh/config"), field("path", "工作区", "可选；留空则连上后再选"),
        platformField()];
    const connect = async (platformOverride = "") => {
      submit.disabled = true;
      progress = note;
      note.className = "dim prewrap";
      note.textContent = "正在连接…";
      const values = Object.fromEntries(new FormData(formNode));
      if (platformOverride) values.platform = platformOverride;
      try {
        result = await api.call("remote.connect", { ...values, ...extra, session: reconnect?.session ?? "" });
        if (result.choosePlatform) {
          const picked = await chooseRemotePlatform(result.host || values.host || "", result.message || "");
          result = null;
          if (!picked) {
            note.className = "dim prewrap";
            note.textContent = "已取消选择远端系统";
            submit.disabled = false;
            return;
          }
          if (formNode.elements.platform) formNode.elements.platform.value = picked;
          return await connect(picked);
        }
        if (result.pick) {
          const { pick } = result;
          result = null;
          if (closed) return void api.call("remote.cancel").catch(() => {});
          result = await pickRemote(pick.path, extra) ?? null;
        }
        if (closed) resolve(result);
        else box.close();
      } catch (error) {
        note.className = "error prewrap";
        note.textContent = error.message;
        submit.disabled = false;
      }
    };
    const formNode = h("form.fields", { onsubmit: (event) => { event.preventDefault(); connect(); } }, ...fields, note, h("div.end", {}, submit));
    const box = modal(reconnect ? "重新连接远程工作区" : "连接远程工作区", [formNode], {
      onclose: () => { closed = true; progress = null; if (result || !submit.disabled) resolve(result); },
    });
    if (reconnect) connect();
    else formNode.elements[form?.user ? "password" : "host"].focus();
  });
}

/** SSH 连通但无法自动识别对端系统时，弹出类似 VS Code 的三平台选择框并记住选择。 */
export function chooseRemotePlatform(host, message = "") {
  return new Promise((resolve) => {
    const pick = (value) => () => box.close(value);
    const box = modal("选择远端操作系统", [
      h("p.prewrap", {}, message || `请选择 ${host || "远端主机"} 的操作系统（后续将自动记住）：`),
    ], {
      className: "small",
      buttons: [
        button("Linux", pick("linux"), "primary"),
        button("macOS", pick("macos")),
        button("Windows", pick("windows")),
        button("取消", pick("")),
      ],
      onclose: (value) => resolve(value || ""),
    });
  });
}

/** 在已连接的远端上选目录并切过去；取消时丢弃尚未启用的连接。 */
export async function pickRemote(start, extra = {}) {
  const path = await chooseFolder("选择远端工作区", start, (folder) => api.call("remote.browse", { path: folder }));
  if (path) return attempt(api.call("remote.choose", { path, ...extra }));
  await attempt(api.call("remote.cancel"));
  return undefined;
}

// ---- 设置 -----------------------------------------------------------------------

let settingsCoord = createSettingsCoordinator();

export async function settingsDialog(options = null) {
  const capturedSession = state.meta?.id ?? "";
  const openRes = beginSettingsOpen(settingsCoord, capturedSession, api.epoch);
  settingsCoord = openRes.coord;
  if (!openRes.accepted || !openRes.binding) {
    toast("设置窗口已打开或正在保存，请先完成当前编辑");
    return;
  }
  const binding = openRes.binding;
  const data = options?.freshData ?? await attempt(
    api.call("settings.get", capturedSession ? { session: capturedSession } : {}),
  );
  if (!data) return;
  if (!canMountSettingsDialog(settingsCoord, binding, api.epoch)) return;
  const canRestart = Boolean(data.serverControl?.canRestart);
  const kinds = data.apiKinds?.length ? data.apiKinds : [{ id: data.api, label: data.api, baseUrl: "" }];
  const defaultBase = (api) => kinds.find((kind) => kind.id === api)?.baseUrl ?? "";
  data.providers = data.providers ?? [];
  data.apiKey = "";
  data.apiKeyName = data.providers.find((item) => item.id === "default")?.name ?? "";
  for (const provider of data.providers) {
    // 密钥只写不读：界面管理的来源从空输入开始，绝不回填服务端的任何密钥字段
    if (provider.id !== "default" && provider.source !== "config") provider.apiKey = "";
  }
  // A redacted server snapshot is the only authority for credential references.
  // Never copy write-only values from a GET, even if a malformed server echoes them.
  const currentSourceProviders = () => data.providers.map(provider => provider.id === "default"
    ? { ...provider, baseUrl: data.baseUrl, api: data.api, apiKey: data.apiKey || "" }
    : provider);
  const savedSourceProviders = currentSourceProviders().map(provider => ({ ...provider, apiKey: "" }));
  const sourceInitialSerialized = {};
  const hasSearchSourceStore = data.searchSources != null;
  for (const key of SOURCE_STORE_KEYS) {
    const draft = createSourceStoreDraft(key, data[key]);
    if (!draft) continue;
    data[key] = draft;
    sourceInitialSerialized[key] = canonicalStringify(normalizeSourceStore(key, draft));
  }
  if (normalizePrivacyProxy(data.privacyProxy)) {
    data.privacyProxy = normalizePrivacyProxy(data.privacyProxy);
  }
  let privacyProxyInitialSerialized = canonicalStringify(data.privacyProxy);
  let contextProfilesInitialSerialized = canonicalStringify(data.modelContextProfiles);
  let revision = data.settingsRevision;
  let saveOutcomeUnknown = false;
  const sourcePanels = {};
  const sharedSourceTests = {
    inflight: null,
    onChange: () => { for (const panel of Object.values(sourcePanels)) panel.render(); },
  };
  const sourcePanel = (key, presets) => {
    if (!sourcePanels[key]) {
      sourcePanels[key] = sourceEditor(key, data[key], Array.isArray(presets) ? presets : [], {
        currentProviders: currentSourceProviders,
        savedProviders: () => savedSourceProviders,
        currentRevision: () => saveOutcomeUnknown ? "" : revision,
        isActive: () => isActiveSettingsDialog(settingsCoord, binding.dialogId),
        isSaving: () => settingsCoord.saving,
        confirm: confirmBox,
        call: (op, payload) => api.call(op, payload),
        testState: sharedSourceTests,
        effectiveSearch: data.webSearch,
      });
    }
    sourcePanels[key].render();
    return sourcePanels[key].element;
  };
  const text = (key, label, props = {}) => {
    const input = h(props.rows ? "textarea" : "input", { value: data[key], oninput: () => { data[key] = input.value; }, ...props });
    return h("label", {}, h("span", {}, label), input);
  };
  const field = (label, control) => h("label", {}, h("span", {}, label), control);
  const flag = (target, key, label) => {
    const input = h("input", { type: "checkbox", checked: target[key], onchange: () => { target[key] = input.checked; } });
    return h("label.check", {}, input, h("span", {}, label));
  };
  const models = h("datalist", { id: "model-list" });
  let modelOptions = [];
  const fillModels = (names) => {
    modelOptions = [...new Set((names ?? []).filter(Boolean))];
    models.replaceChildren(...modelOptions.map((value) => h("option", { value })));
  };
  const addModels = (names) => {
    const have = new Set(modelOptions);
    const extra = [...new Set(names)].filter((name) => name && !have.has(name));
    if (extra.length) {
      modelOptions.push(...extra);
      models.append(...extra.map((value) => h("option", { value })));
    }
  };
  fillModels(data.models);
  const modelInputRow = (input, { allowEmpty = false } = {}) => {
    input.setAttribute("list", "model-list");
    input.autocomplete = "off";
    const setModelValue = (next) => {
      input.value = next;
      input.dispatchEvent(new Event("input"));
      input.focus();
    };
    const pickBtn = iconButton("chevron", "展开全部可选模型", (event) => {
      event.preventDefault();
      event.stopPropagation();
      const current = input.value.trim();
      const items = [];
      if (allowEmpty && current) {
        items.push({ label: "清空（跟随默认）", onclick: () => setModelValue("") });
        if (modelOptions.length) items.push(null);
      }
      if (modelOptions.length) {
        items.push(...modelOptions.map((name) => ({
          label: name,
          checked: name === current,
          onclick: () => setModelValue(name),
        })));
      } else if (!items.length) {
        items.push({ label: "暂无可选模型（可点击「刷新模型列表」）", onclick: () => {} });
      }
      openMenu(pickBtn, items);
    }, "model-pick-btn");
    return h("div.model-input-row", {}, input, pickBtn);
  };
  const modelField = (key, label, placeholder = "从列表选择或直接输入模型名", { allowEmpty = false } = {}) => {
    const input = h("input", { value: data[key], oninput: () => { data[key] = input.value; }, placeholder });
    return h("label", {}, h("span", {}, label), modelInputRow(input, { allowEmpty }));
  };
  const refresh = async (event) => {
    event.target.disabled = true;
    const names = await attempt(api.call("settings.models", { baseUrl: data.baseUrl, proxy: data.proxy, apiKey: data.apiKey }));
    event.target.disabled = false;
    if (names) { fillModels(names); toast(`${names.length} 个可选模型`); }
  };

  const effortField = () => {
    const select = h("select", { onchange: () => { data.reasoningEffort = select.value; } },
      ...(data.efforts ?? ["auto"]).map((value) => h("option", { value }, `${value} · ${EFFORT_LABELS[value] ?? value}`)));
    select.value = data.reasoningEffort ?? "auto";
    return [h("label", {}, h("span", {}, "思考强度"), select),
      h("p.dim", {}, "auto 不发送思考强度参数，由服务端决定；本会话用 /effort 单独指定时以会话为准。")];
  };

  const suggestCountField = () => {
    const select = h("select", { onchange: () => { data.suggestCount = Number(select.value); } },
      ...[1, 2, 3, 4, 5].map((count) => h("option", { value: String(count) }, `${count} 条`)));
    select.value = String(data.suggestCount ?? 3);
    return [h("label", {}, h("span", {}, "每次生成条数"), select),
      h("p.dim", {}, "默认 3 条，可设 1-5 条；建议显示在输入框上方，点击填入或空输入时按 Tab 依次切换。")];
  };

  const subagentTab = () => {
    const subEffortSelect = h("select", { onchange: () => { data.subagentReasoningEffort = subEffortSelect.value; } },
      ...(data.subagentEfforts ?? ["inherit", "off", "low", "medium", "high", "xhigh"]).map((value) =>
        h("option", { value }, `${value} · ${EFFORT_LABELS[value] ?? value}`)));
    subEffortSelect.value = data.subagentReasoningEffort ?? "inherit";
    const numInput = (key, label, { min, max, fallback }) => {
      const input = h("input", {
        type: "number",
        min: String(min),
        max: String(max),
        value: String(data[key] ?? fallback),
        oninput: () => {
          const v = Number(input.value);
          if (Number.isFinite(v)) data[key] = Math.round(v);
        },
      });
      return h("label", {}, h("span", {}, label), input);
    };
    return [
      modelField("subagentModel", "子代理默认模型（留空继承父会话）", "留空 = 跟随父会话模型", { allowEmpty: true }),
      h("label", {}, h("span", {}, "子代理默认思考强度"), subEffortSelect),
      h("p.dim", {}, "优先级：工具显式参数 > 专家配置 > 此处默认值 > 父会话。建议日常委派设为 low/medium 以加快速度。"),
      numInput("subagentTimeoutSeconds", "单次子代理默认超时（秒，1-3600）", { min: 1, max: 3600, fallback: 1200 }),
      numInput("maxActiveSubagents", "同时活跃子代理上限（1-32）", { min: 1, max: 32, fallback: 4 }),
      numInput("maxSubagentDepth", "最大嵌套深度（0-5，0=禁止委派）", { min: 0, max: 5, fallback: 1 }),
      flag(data, "subagentInheritMcp", "子代理默认继承外部 MCP 工具（默认关闭以节省上下文；也可按专家或调用单独指定）"),
      (() => {
        const postInput = h("input", {
          value: data.worktreePostApplyCmd ?? "",
          placeholder: "例如：uv run pytest -q（留空则合入后不自动运行组合验证）",
          oninput: () => { data.worktreePostApplyCmd = postInput.value; },
        });
        return h("label", {}, h("span", {}, "Worktree 合入后组合验证命令（worktree_post_apply_cmd）"), postInput);
      })(),
      ...(() => {
        const orchModes = Array.isArray(data.orchestrationModes) && data.orchestrationModes.length
          ? data.orchestrationModes
          : ["direct", "planner_executor", "parallel_investigation", "rigorous_review"];
        const orchLabels = {
          direct: "direct（当前已实现：单模型直连执行）",
          planner_executor: "planner_executor（规划执行候选 · 未实现）",
          parallel_investigation: "parallel_investigation（并行调查候选 · 未实现）",
          rigorous_review: "rigorous_review（严格复核候选 · 未实现）",
        };
        data.orchestrationPreset = data.orchestrationPreset || "direct";
        const orchSel = h("select", {
          "data-field": "orchestrationPreset",
          onchange: () => { data.orchestrationPreset = orchSel.value; },
        }, ...orchModes.map((m) =>
          h("option", { value: m, selected: data.orchestrationPreset === m }, orchLabels[m] || m)
        ));
        data.policyModes = data.policyModes ?? {};
        const defs = [
          ["branch_budget_mode", "分支预算与自动交接（branch_budget_mode）"],
          ["request_guard_mode", "请求无进展守卫（request_guard_mode）"],
          ["read_budget_mode", "读取预算控制（read_budget_mode）"],
          ["claim_gate_mode", "交付声明门禁（claim_gate_mode）"],
          ["file_hint_mode", "文件提示校验（file_hint_mode）"],
          ["effort_policy_mode", "推理强度策略（effort_policy_mode）"],
        ];
        const policyDefaults = {
          branch_budget_mode: "enforce",
          request_guard_mode: "enforce",
          read_budget_mode: "observe",
          claim_gate_mode: "enforce",
          file_hint_mode: "observe",
          effort_policy_mode: "observe",
        };
        const selects = {};
        const applyPreset = (presetMap) => {
          for (const [k, v] of Object.entries(presetMap)) {
            data.policyModes[k] = v;
            if (selects[k]) selects[k].value = v;
          }
        };
        const allEnforce = Object.fromEntries(defs.map(([k]) => [k, "enforce"]));
        const allOff = Object.fromEntries(defs.map(([k]) => [k, "off"]));
        return [
          h("label", {}, h("span", {}, "角色编排候选配置（orchestration_preset）"), orchSel),
          h("p.dim", {}, "实际生效：direct。非 direct 仅保存候选，尚未接入执行链；"
            + "不会切换模型、启动额外付费调用或强制规划/确认/复核。"),
          h("p.dim", {}, "执行治理策略（0030）：off=关闭 · observe=仅观测记录 · enforce=启用拦截/续期"),
          h(
            "div.audit-tabs",
            { style: "margin:4px 0 8px" },
            h("button.audit-tab", { type: "button", onclick: () => applyPreset(policyDefaults) }, "稳健默认（推荐）"),
            h("button.audit-tab", { type: "button", onclick: () => applyPreset(allEnforce) }, "全量严格"),
            h("button.audit-tab", { type: "button", onclick: () => applyPreset(allOff) }, "全部关闭"),
          ),
          ...defs.map(([pkey, plabel]) => {
            const cur = data.policyModes[pkey] || policyDefaults[pkey] || "off";
            const sel = h("select", {
              onchange: () => { data.policyModes[pkey] = sel.value; },
            }, ...["off", "observe", "enforce"].map((m) =>
              h("option", { value: m, selected: cur === m }, m)
            ));
            selects[pkey] = sel;
            return h("label", {}, h("span", {}, plabel), sel);
          }),
        ];
      })(),
    ];
  };

  data.auxModels = data.auxModels ?? { title: "", suggest: "", compaction: "", judge: data.judgeModel ?? "", instructions_clean: "", web_digest: "", auto_review: "" };
  const auxModelField = (key, label) => {
    const input = h("input", { value: data.auxModels[key] ?? "", placeholder: "跟随主模型", oninput: () => { data.auxModels[key] = input.value; if (key === "judge") data.judgeModel = input.value; } });
    return h("label.field", {}, h("span", {}, label), modelInputRow(input, { allowEmpty: true }));
  };
  const ws = (data.webSearch = data.webSearch ?? {
    enabled: null,
    active: false,
    provider: "deepseek",
    source: "",
    model: "",
    baseUrl: "",
    hasKey: false,
    keyPreview: "",
    hasStoredKey: false,
    storedKeyPreview: "",
    keySource: "",
    maxResults: 5,
    searchMaxQueries: 10,
    timeoutSeconds: 20,
    fetch: true,
    sendOriginalQuestion: false,
    lockedByConfigToml: false,
    configSource: "default",
    providers: ["deepseek", "deepseek-official", "tavily", "brave", "serper", "searxng"],
    defaultModel: "deepseek-v4-flash",
  });
  ws.apiKey = "";
  ws.clearApiKey = false;
  const wsProviderOptions = ws.providers?.length
    ? ws.providers
    : ["deepseek", "deepseek-official", "tavily", "brave", "serper", "searxng"];
  const wsProviderLabels = {
    deepseek: "deepseek（官方 Search/Fetch API 直连）",
    "deepseek-official": "deepseek-official（native Messages，独立模型）",
    tavily: "tavily",
    brave: "brave",
    serper: "serper",
    searxng: "searxng",
  };
  const wsBasePlaceholders = {
    deepseek: "留空默认 https://api.deepseek.com",
    "deepseek-official": "留空默认 https://api.deepseek.com/anthropic/v1",
    tavily: "留空默认 https://api.tavily.com",
    brave: "留空默认 https://api.search.brave.com",
    serper: "留空默认 https://google.serper.dev",
    searxng: "例如 http://127.0.0.1:8080",
  };
  const wsIsEnabled = () => (ws.enabled === false ? false : Boolean(ws.enabled || ws.active));
  const wsSelectedProvider = () => (wsIsEnabled() ? (ws.provider || "deepseek") : "");
  const wsFormPayload = () => ({
    enabled: ws.enabled === false ? false : (ws.enabled === true ? true : (ws.active ? true : null)),
    provider: wsSelectedProvider(),
    source: ws.source ?? "",
    model: ws.model ?? "",
    baseUrl: ws.baseUrl ?? "",
    apiKey: ws.apiKey ?? "",
    clearApiKey: Boolean(ws.clearApiKey),
    maxResults: ws.maxResults,
    searchMaxQueries: ws.searchMaxQueries,
    timeoutSeconds: ws.timeoutSeconds,
    fetch: Boolean(ws.fetch),
    sendOriginalQuestion: Boolean(ws.sendOriginalQuestion),
  });
  const wsBefore = JSON.stringify(wsFormPayload());
  const webSearchSection = () => {
    const locked = Boolean(ws.lockedByConfigToml);
    const noteEl = h("p.dim");
    const updateProviderNote = () => {
      const p = wsSelectedProvider();
      if (!p) {
        noteEl.textContent = "未启用网页搜索。若配置了官方 api.deepseek.com 模型来源密钥且未显式关闭，将自动启用 deepseek 直连搜索。";
      } else if (p === "deepseek") {
        noteEl.textContent = "deepseek：直连官方 Search/Fetch API，不消耗模型轮次，无需填写搜索模型。";
      } else if (p === "deepseek-official") {
        noteEl.textContent = `deepseek-official：使用独立搜索模型（留空默认 ${ws.defaultModel || "deepseek-v4-flash"}），每次搜索会额外消耗一次模型轮次。`;
      } else {
        noteEl.textContent = `${p}：仅支持网页搜索（web_fetch 仅对 deepseek / deepseek-official 生效）。`;
      }
    };
    const keyPlaceholder = () => {
      if (ws.clearApiKey) return "保存后将清空已保存的 API Key";
      if (ws.hasStoredKey) return `已保存（${ws.storedKeyPreview || "••••"}），留空沿用`;
      if (ws.hasKey) return `当前复用：${ws.keyPreview || "已配置密钥"}（留空保持）`;
      return "粘贴 API Key（可留空并从来源复用）";
    };
    const enabledCheck = h("input", {
      type: "checkbox",
      checked: wsIsEnabled(),
      disabled: locked,
      onchange: () => {
        ws.enabled = enabledCheck.checked;
        if (enabledCheck.checked && !ws.provider) ws.provider = "deepseek";
        providerSelect.value = wsSelectedProvider();
        baseInput.placeholder = wsBasePlaceholders[ws.provider || "deepseek"] ?? "留空使用默认端点";
        updateProviderNote();
      },
    });
    const providerSelect = h("select", {
      disabled: locked,
      onchange: () => {
        const val = providerSelect.value;
        if (!val) {
          ws.enabled = false;
          enabledCheck.checked = false;
        } else {
          ws.provider = val;
          ws.enabled = true;
          enabledCheck.checked = true;
          baseInput.placeholder = wsBasePlaceholders[val] ?? "留空使用默认端点";
        }
        updateProviderNote();
      },
    },
      h("option", { value: "" }, "不启用"),
      ...wsProviderOptions.map((id) => h("option", { value: id }, wsProviderLabels[id] ?? id)));
    providerSelect.value = wsSelectedProvider();

    const sourceItems = [
      { value: "", label: "自定义（使用下方 Key / Base URL）" },
      { value: "default", label: "默认来源（default）" },
      ...data.providers
        .filter((item) => item.id && item.id !== "default")
        .map((item) => ({ value: item.id, label: item.name?.trim() ? `${item.id} · ${item.name}` : item.id })),
    ];
    if (ws.source && !sourceItems.some((item) => item.value === ws.source)) {
      sourceItems.push({ value: ws.source, label: ws.source });
    }
    const sourceSelect = h("select", {
      disabled: locked,
      onchange: () => { ws.source = sourceSelect.value; },
    }, ...sourceItems.map((item) => h("option", { value: item.value }, item.label)));
    sourceSelect.value = ws.source ?? "";

    const modelInput = h("input", {
      value: ws.model ?? "",
      disabled: locked,
      placeholder: `留空默认 ${ws.defaultModel || "deepseek-v4-flash"}（仅 deepseek-official 生效）`,
      oninput: () => { ws.model = modelInput.value; },
    });
    const modelRow = modelInputRow(modelInput, { allowEmpty: true });
    if (locked) modelRow.querySelector("button")?.setAttribute("disabled", "disabled");
    const fetchWsModels = async (event) => {
      event.target.disabled = true;
      const chosen = ws.source ? data.providers.find((item) => item.id === ws.source) : null;
      const targetBase = ws.source === "default"
        ? data.baseUrl
        : (chosen?.baseUrl || ws.baseUrl || data.baseUrl);
      const targetKey = ws.source === "default"
        ? data.apiKey
        : (chosen?.apiKey || ws.apiKey || (targetBase === data.baseUrl ? data.apiKey : ""));
      const names = await attempt(api.call("settings.models", {
        baseUrl: targetBase,
        proxy: data.proxy,
        apiKey: targetKey,
      }));
      event.target.disabled = locked;
      if (names) { addModels(names); toast(`获取到 ${names.length} 个可选模型`); }
    };

    const keyInput = h("input", {
      type: "password",
      autocomplete: "off",
      value: ws.apiKey,
      disabled: locked,
      placeholder: keyPlaceholder(),
      oninput: () => {
        ws.apiKey = keyInput.value;
        if (keyInput.value.trim() && ws.clearApiKey) {
          ws.clearApiKey = false;
          clearKeyBtn.textContent = "清空";
        }
        keyInput.placeholder = keyPlaceholder();
      },
    });
    const clearKeyBtn = button(ws.clearApiKey ? "撤销清空" : "清空", () => {
      ws.clearApiKey = !ws.clearApiKey;
      if (ws.clearApiKey) {
        ws.apiKey = "";
        keyInput.value = "";
      }
      clearKeyBtn.textContent = ws.clearApiKey ? "撤销清空" : "清空";
      keyInput.placeholder = keyPlaceholder();
    });
    clearKeyBtn.disabled = locked || (!ws.hasStoredKey && !ws.clearApiKey);

    const baseInput = h("input", {
      value: ws.baseUrl ?? "",
      disabled: locked,
      placeholder: wsBasePlaceholders[ws.provider || "deepseek"] ?? "留空使用默认端点",
      oninput: () => { ws.baseUrl = baseInput.value; },
    });
    const wsNum = (key, label, { min, max, fallback, integer = true }) => {
      const input = h("input", {
        type: "number",
        min: String(min),
        max: String(max),
        step: integer ? "1" : "any",
        value: String(ws[key] ?? fallback),
        disabled: locked,
        oninput: () => {
          if (input.value === "") return;
          const v = Number(input.value);
          if (Number.isFinite(v)) ws[key] = integer ? Math.round(v) : v;
        },
      });
      return h("label", {}, h("span", {}, label), input);
    };
    const wsFlag = (key, label) => {
      const input = h("input", {
        type: "checkbox",
        checked: Boolean(ws[key]),
        disabled: locked,
        onchange: () => { ws[key] = input.checked; },
      });
      return h("label.check", {}, input, h("span", {}, label));
    };

    updateProviderNote();
    const sourceBadge = ws.configSource && ws.configSource !== "default"
      ? `配置来源：${ws.configSource}`
      : "";
    return h("section.web-search-section", {},
      h("div.web-search-head", {},
        h("b", {}, "网页搜索"),
        sourceBadge ? h("span.dim", {}, sourceBadge) : null),
      locked
        ? h("p.warning", {}, "当前网页搜索由 config.toml 的 [web_search] 只读接管，界面保存不会覆盖它；如需修改请直接编辑 config.toml。")
        : null,
      h("label.check", {}, enabledCheck, h("span", {}, "启用网页搜索")),
      h("div.provider-form-row", {},
        h("label", {}, h("span", {}, "提供方"), providerSelect),
        h("label", {}, h("span", {}, "模型来源（复用密钥/端点）"), sourceSelect)),
      noteEl,
      h("label", {}, h("span", {}, "搜索模型（仅 deepseek-official 生效）"),
        h("div.web-search-model-row", {}, modelRow, button("从来源拉取模型列表", fetchWsModels))),
      h("label", {}, h("span", {}, "API Key（留空保持原有密钥，绝不回显明文）"),
        h("div.key-input-row", {}, keyInput, clearKeyBtn)),
      h("label", {}, h("span", {}, "Base URL（可选）"), baseInput),
      h("div.web-search-grid", {},
        wsNum("maxResults", "最大结果数（1–50）", { min: 1, max: 50, fallback: 5, integer: true }),
        wsNum("searchMaxQueries", "单次最大查询数（1–10）", { min: 1, max: 10, fallback: 10, integer: true }),
        wsNum("timeoutSeconds", "超时时间（秒，0–120）", { min: 0.1, max: 120, fallback: 20, integer: false })),
      wsFlag("fetch", "启用 web_fetch 网页正文抓取（仅 deepseek / deepseek-official 生效）"),
      wsFlag("sendOriginalQuestion", "发送脱敏后的用户原始问题（ori_question，仅 deepseek Search API 且主回合生效）"));
  };
  const tabs = {
    模型与网络: () => {
      const primaryModel = modelField("model", "默认模型");
      const contextEditor = Object.prototype.hasOwnProperty.call(data, "modelContextProfiles")
        ? modelContextEditor(data, confirmBox) : null;
      if (contextEditor) {
        primaryModel.querySelector("input")?.addEventListener("input", () => contextEditor.refresh());
      }
      return [
      data.override ? h("p.warning", {}, `本会话指定了 ${data.override}，/model default 可跟随默认值`) : null,
      primaryModel, h("div", {}, button("刷新模型列表", refresh)),
      text("baseUrl", "API Base URL（请求会携带当前 API Key，请只填可信地址）"),
      text("proxy", "HTTP(S) 代理（留空使用系统代理）", { placeholder: "http://127.0.0.1:7890" }),
      ...effortField(),
      contextEditor?.element,
      text("reasoningOffValue", "off 档位 API 参数覆盖（留空用协议默认；填 omit 省略字段）", { placeholder: "none / omit / minimal" }),
      h("p.dim", {}, "辅助任务模型（留空均跟随主模型，可填便宜快速的小模型）："),
      auxModelField("title", "会话标题模型"),
      auxModelField("suggest", "下一问建议模型"),
      auxModelField("compaction", "上下文压缩模型"),
      auxModelField("judge", "目标评估模型"),
      auxModelField("instructions_clean", "指令清洗模型"),
      auxModelField("web_digest", "网页裁剪模型"),
      auxModelField("auto_review", "自动评审模型（auto 预设，留空跟随主模型）"),
      hasSearchSourceStore
        ? h("p.dim", {}, "网页搜索与语音的默认账号独立管理，请使用相应来源页。")
        : webSearchSection()];
    },
    子代理: subagentTab,
    模型来源: () => {
      const expand = pendingExpandProvider;
      pendingExpandProvider = null;
      return providerEditor(data, { defaultBase, addModels, initialExpand: expand });
    },
    ...(data.speechSources != null ? { 语音来源: () => [sourcePanel("speechSources", data.speechPresets)] } : {}),
    ...(hasSearchSourceStore ? { 搜索来源: () => [sourcePanel("searchSources", data.searchPresets)] } : {}),
    对话: () => [
      flag(data, "suggestNext", "下一问建议：每次回答后额外请求一次模型，生成可能的后续提问（会多消耗少量 Token）"),
      ...suggestCountField()],
    工作区权限: () => [
      text("additionalDirs", "额外工作区目录（每行一个路径；read-only 可读，workspace-write 可写）", { rows: 4, placeholder: "/path/to/shared-lib" })],
    系统与维护: () => [
      h("p.dim", {}, `当前版本：${state.hello?.version ?? "未知"}；版本、发行渠道、签名验收及回滚由更新中心管理。`),
      button("检查版本与更新", () => openAfterSettings(openVersionDialog), "primary"),
      canRestart ? button("重启服务", () => restartServer(), "danger") : null,
      button("快捷键与命令帮助", () => openAfterSettings(helpDialog))],
    ...(normalizePrivacyProxy(data.privacyProxy) ? {
      隐私与脱敏: () => {
        const expBadge = h("span.experimental-badge", {
          title: "实验性功能：开启后可能影响软件性能与 LLM 理解",
        }, icon("flask"), "实验性");
        return [
          h("div.settings-section-title", {}, h("span", {}, "模型请求隐私代理"), expBadge),
          flag(data.privacyProxy, "enabled", "启用模型请求脱敏（实验性，默认关闭）"),
          flag(data.privacyProxy, "mask_project_titles", "自动脱敏 Project 名称（可单独开启）"),
          flag(data.privacyProxy, "mask_private_ipv4", "脱敏内网 IPv4（RFC1918）"),
          flag(data.privacyProxy, "mask_private_ipv6", "脱敏内网 IPv6（ULA）"),
          h("p.dim", {}, "开启后，受支持的模型请求文本在本地脱敏。工具参数仅按受控字段还原，再执行现有权限与沙箱检查。密钥类信息不还原。"),
          h("p.warning", {}, "实验性功能：开启后可能会影响软件性能（本地脱敏计算耗时）以及 LLM 对上下文的理解；脱敏不是匿名化保证，未支持的内容或无法安全还原的命令可能被拦截；审计导出规则与此开关独立。"),
        ];
      },
    } : {}),
    身份: () => {
      const current = getAvatars();
      const previewCard = (role, displayName, btnLabel) => {
        const url = current[role];
        const fallback = role === "agent" ? "✦" : (displayName || "我").trim().slice(0, 1).toUpperCase() || "我";
        const box = h("div.avatar-preview-box.role-" + role, {
          "data-avatar-role": role,
          "data-avatar-name": displayName,
        }, url
          ? h("img.chat-avatar-img", { src: url, alt: displayName, draggable: false })
          : h("span.chat-avatar-fallback", {}, fallback));
        return h("div.avatar-settings-card", {},
          box,
          h("div.avatar-settings-meta", {},
            h("b", {}, role === "user" ? "我的头像" : "助手头像"),
            button(btnLabel, () => openAvatarDialog(role))));
      };
      return [
        h("div.avatar-settings-row", {},
          previewCard("user", data.userName || "我", "更换我的头像"),
          previewCard("agent", data.agentName || "xSgent", "更换助手头像")),
        text("userName", "你的名字"), text("agentName", "助手名字"),
        text("soul", "SOUL.md · 助手的人设、语气与习惯", { rows: 8 }), text("userProfile", "USER.md · 关于你的信息与偏好", { rows: 8 }),
        h("p.dim", {}, "两份 Markdown 每轮注入系统提示词，留空即不设置。"),
      ];
    },
    外观预设: () => [
      h("p.dim", {}, "皮肤与头像资源独立于当前设置草稿；先预览再应用，用户包可导入、导出与删除。"),
      button("管理皮肤预设…", () => openAfterSettings(() => openPresetManagerDialog({ initialTab: "skins" }))),
      button("管理头像预设…", () => openAfterSettings(() => openPresetManagerDialog({ initialTab: "avatars" })))],
    快捷键: () => keyEditor(data),
    专家: () => listEditor(data.experts, {
      label: (item) => `${item.pinned ? "★" : "·"} ${item.title || item.name}`,
      create: () => {
        let index = 1;
        while (data.experts.some((item) => item.name === `expert-${index}`)) index++;
        return { name: `expert-${index}`, title: "新专家", description: "", persona: "", skills: [], tools: "all", model: null, reasoning_effort: null, timeout_seconds: null, isolation: "none", pinned: true };
      },
      fields: [["name", "名字（subagent 的 role 参数，小写字母/数字/-）"], ["title", "显示名"], ["description", "什么时候找它（一句话，进主代理提示词）"],
        ["persona", "角色设定", { rows: 5 }], ["skills", "默认 skill（点一下选中，再点取消）", { choices: data.skillChoices }],
        ["tools", "工具范围", { options: { all: "全部工具", inspect: "只读 + 沙箱命令", read_only: "纯只读工具" } }],
        ["isolation", "隔离方式", { options: { none: "共享工作区", worktree: "独立 worktree" } }],
        ["model", "模型（留空继承默认/父代理）", { nullable: true }],
        ["reasoning_effort", "思考强度（如 low / medium / high，留空继承）", { nullable: true }],
        ["timeout_seconds", "超时上限（秒，1-3600，留空继承全局）", { nullableNumber: true }],
        ["pinned", "常驻：列进主代理提示词，/swarm 优先使用", { flag: true }]],
    }),
    Skills: () => [...data.skills.map((skill) => {
      const row = flag(skill, "enabled", "");
      $("span", row).append(h("b", {}, skill.name), h("span.dim", {}, ` [${skill.source}] `), skill.description);
      return row;
    }), h("p.dim.prewrap", {}, `新增 skill：在下列目录建 SKILL.md，同名时后者覆盖前者\n${data.skillDirs.join("\n")}\n本机其他 agent 的 skill 只在「专家」页供选择，被专家选中才加载。`)],
    Hooks: () => [...listEditor(data.hooks, {
      label: (item) => `${item.enabled ? "●" : "○"} ${item.name} · ${item.event}`,
      create: () => ({ name: `hook-${data.hooks.length + 1}`, event: "pre_tool", matcher: "*", command: "", timeout: 30, enabled: true }),
      fields: [["name", "名字"], ["event", "事件", { options: data.hookEvents }], ["matcher", "工具匹配（通配符：run_command、mcp__*、*）"],
        ["command", "命令（stdin 收到 JSON；退出码 2 = 拦截/要求继续）"], ["timeout", "超时（秒）", { number: true }], ["enabled", "启用", { flag: true }]],
    }), h("p.dim", {}, "钩子只读用户级配置（~/.xsgent/hooks.json），不会执行仓库里自带的钩子。")],
    访问与安全: () => {
      const net = data.webNetwork ?? (data.webNetwork = {
        bindMode: "loopback",
        bindHosts: ["127.0.0.1"],
        ipMode: "any",
        allowlist: [],
        blocklist: [],
        alwaysAllowLoopback: true,
        trustProxyHeaders: false,
        activeHosts: [],
        activePort: null,
        clientIp: "",
        localIps: [],
        restartRequired: false,
      });
      if (typeof net.bindHostsText !== "string") {
        net.bindHostsText = Array.isArray(net.bindHosts) ? net.bindHosts.join("\n") : String(net.bindHosts ?? "");
      }
      if (typeof net.allowlistText !== "string") {
        net.allowlistText = Array.isArray(net.allowlist) ? net.allowlist.join("\n") : String(net.allowlist ?? "");
      }
      if (typeof net.blocklistText !== "string") {
        net.blocklistText = Array.isArray(net.blocklist) ? net.blocklist.join("\n") : String(net.blocklist ?? "");
      }

      const activeList = Array.isArray(net.activeHosts) && net.activeHosts.length
        ? net.activeHosts.map((host) => (net.activePort ? `${host}:${net.activePort}` : host)).join("、")
        : "127.0.0.1（默认）";
      const localIps = Array.isArray(net.localIps) ? net.localIps : [];
      const clientIp = String(net.clientIp ?? "").trim();

      const customBindInput = h("textarea", {
        rows: 2,
        value: net.bindHostsText,
        placeholder: "每行或逗号分隔一个监听 IP，例如：\n192.168.1.10\n100.64.0.1",
        oninput: () => { net.bindHostsText = customBindInput.value; },
      });
      const customBindField = field("指定绑定 IP（可填多个本机网卡 / Tailscale IP）", customBindInput);
      const bindNote = h("p.dim");
      const updateBindUi = () => {
        const mode = net.bindMode || "loopback";
        customBindField.hidden = mode !== "custom";
        if (mode === "loopback") {
          bindNote.textContent = "仅本机 127.0.0.1 可访问，默认最安全。修改监听地址后需重启 Web 服务生效。";
        } else if (mode === "all") {
          bindNote.textContent = "监听 0.0.0.0（全部网卡），手机/局域网设备可直接访问；强烈建议配合下方「仅本机与局域网」或「仅白名单」模式使用。修改后需重启 Web 服务生效。";
        } else {
          bindNote.textContent = "仅监听你指定的本机 IP（桌面端会自动保留 127.0.0.1 用于本地健康检查）。修改后需重启 Web 服务生效。";
        }
      };

      const bindSelect = h("select", {
        onchange: () => {
          net.bindMode = bindSelect.value;
          updateBindUi();
        },
      },
        h("option", { value: "loopback" }, "仅本机（127.0.0.1，默认）"),
        h("option", { value: "all" }, "全部网卡（0.0.0.0，局域网/手机可访问）"),
        h("option", { value: "custom" }, "指定 IP 地址"));
      bindSelect.value = net.bindMode || "loopback";
      updateBindUi();

      const appendLine = (currentText, value) => {
        const lines = String(currentText || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
        if (!lines.includes(value)) lines.push(value);
        return lines.join("\n");
      };

      const localIpBar = localIps.length
        ? h("div.net-chip-row", {},
          h("span.dim", {}, "检测到本机 IP："),
          ...localIps.map((ip) => button(ip, () => {
            net.bindMode = "custom";
            bindSelect.value = "custom";
            net.bindHostsText = appendLine(net.bindHostsText, ip);
            customBindInput.value = net.bindHostsText;
            updateBindUi();
            toast(`已将 ${ip} 填入指定绑定 IP`);
          }, "mini")))
        : null;

      const allowInput = h("textarea", {
        rows: 3,
        value: net.allowlistText,
        placeholder: "支持单个 IP 或 CIDR 网段（每行或逗号分隔），例如：\n192.168.1.0/24\n100.64.0.0/10\n192.168.1.88",
        oninput: () => { net.allowlistText = allowInput.value; },
      });
      const blockInput = h("textarea", {
        rows: 3,
        value: net.blocklistText,
        placeholder: "黑名单优先级高于白名单与默认策略，例如：\n192.168.1.200\n203.0.113.0/24",
        oninput: () => { net.blocklistText = blockInput.value; },
      });

      const ipModeNote = h("p.dim");
      const updateIpModeUi = () => {
        const mode = net.ipMode || "any";
        if (mode === "any") {
          ipModeNote.textContent = "不限来源 IP（仍需令牌认证，且黑名单立即拦截）。";
        } else if (mode === "private") {
          ipModeNote.textContent = "自动放行本机、局域网（10/8、172.16/12、192.168/16）、Tailscale（100.64/10）及下方白名单；黑名单优先生效。";
        } else {
          ipModeNote.textContent = "严格白名单模式：仅放行下方白名单内的 IP / 网段（以及开启防锁死时的本机回环）。";
        }
      };
      const ipModeSelect = h("select", {
        onchange: () => {
          net.ipMode = ipModeSelect.value;
          updateIpModeUi();
        },
      },
        h("option", { value: "any" }, "不限来源 IP（黑名单 + 令牌认证）"),
        h("option", { value: "private" }, "仅本机与局域网 / 内网 / Tailscale（推荐手机访问）"),
        h("option", { value: "allowlist" }, "仅白名单 IP / 网段（最严格）"));
      ipModeSelect.value = net.ipMode || "any";
      updateIpModeUi();

      const clientIpRow = clientIp
        ? h("div.net-chip-row", {},
          h("span.dim", {}, `当前访客 IP：${clientIp}`),
          button("+ 加入白名单", () => {
            net.allowlistText = appendLine(net.allowlistText, clientIp);
            allowInput.value = net.allowlistText;
            toast(`已将 ${clientIp} 加入白名单（点击保存后立即生效）`);
          }, "mini"))
        : null;

      return [
        h("div.net-status-card", {},
          h("div.net-status-line", {}, h("b", {}, "当前监听："), h("code", {}, activeList)),
          net.restartRequired
            ? h("div.net-restart-hint", {},
              h("span", {}, "检测到监听 IP 配置与当前进程不一致，请重启 Web 服务使新监听地址生效。"),
              canRestart ? button("立即重启", () => restartServer(), "mini") : null)
            : null,
          localIpBar,
          clientIpRow),
        h("div.settings-section-title", {}, "监听绑定 IP（重启 Web 服务后生效）"),
        field("开放范围 / 绑定模式", bindSelect),
        customBindField,
        bindNote,
        h("div.settings-section-title", {}, "来源 IP 访问控制（保存后立即热生效，无需重启）"),
        field("来源 IP 策略", ipModeSelect),
        ipModeNote,
        field("IP 白名单（支持单个 IP 与 CIDR 网段）", allowInput),
        field("IP 黑名单（最高优先级，始终拦截）", blockInput),
        flag(net, "alwaysAllowLoopback", "始终放行本机回环（127.0.0.1 / ::1，防止把自己锁在外面）"),
        flag(net, "trustProxyHeaders", "信任反向代理转发头（X-Forwarded-For / X-Real-IP，仅在 Nginx/Caddy 后开启）"),
      ];
    },
  };
  const body = h("div.settings-body", { role: "region", ariaLabel: "设置内容" });
  const bar = h("nav.settings-nav", { ariaLabel: "设置导航" });
  const groupMap = [
    ["模型与连接", ["模型与网络", "模型来源", "语音来源", "搜索来源"]],
    ["对话与执行", ["对话", "子代理"]],
    ["安全与隐私", ["工作区权限", "隐私与脱敏", "访问与安全"]],
    ["外观与身份", ["身份", "外观预设"]],
    ["扩展与快捷键", ["专家", "Skills", "Hooks", "快捷键"]],
    ["系统与维护", ["系统与维护"]],
  ].map(([label, keys]) => ({ label, keys: keys.filter(key => Object.hasOwn(tabs, key)) }))
    .filter(group => group.keys.length);
  let pendingExpandProvider = options?.expandProvider ?? null;
  let selectedTab = options?.tab && Object.hasOwn(tabs, options.tab) ? options.tab : "模型与网络";
  const select = (name) => {
    selectedTab = name;
    const activeGroup = groupMap.find(group => group.keys.includes(name));
    const groupSelect = h("select", { ariaLabel: "设置分类", onchange: (event) => {
      select(groupMap.find(group => group.label === event.target.value)?.keys[0] ?? selectedTab);
      bar.querySelector('[aria-label="设置分类"]')?.focus();
    } }, ...groupMap.map(group => h("option", { value: group.label }, group.label)));
    groupSelect.value = activeGroup.label;
    const tabSelect = h("select", { ariaLabel: "分类内设置", onchange: (event) => {
      select(event.target.value);
      bar.querySelector('[aria-label="分类内设置"]')?.focus();
    } }, ...activeGroup.keys.map(key => h("option", { value: key }, key)));
    tabSelect.value = name;
    bar.replaceChildren(h("div.tabs", {},
      ...groupMap.map(group => h("div.settings-nav-group", { role: "group", ariaLabel: group.label },
        h("div.settings-nav-group-title", {}, group.label),
        ...group.keys.map(key => h("button", {
          type: "button", className: key === name ? "active" : "", "aria-current": key === name ? "page" : null,
          onclick: () => { select(key); [...bar.querySelectorAll(".tabs button")].find(el => el.textContent === key)?.focus(); },
        }, key))))), h("div.settings-mobile-select", {}, groupSelect, tabSelect));
    body.setAttribute("aria-label", name);
    body.replaceChildren(...tabs[name]().filter(Boolean));
    body.scrollTop = 0;
  };
  select(selectedTab);
  if (data.webNetwork) {
    const net = data.webNetwork;
    if (typeof net.bindHostsText !== "string") {
      net.bindHostsText = Array.isArray(net.bindHosts) ? net.bindHosts.join("\n") : String(net.bindHosts ?? "");
    }
    if (typeof net.allowlistText !== "string") {
      net.allowlistText = Array.isArray(net.allowlist) ? net.allowlist.join("\n") : String(net.allowlist ?? "");
    }
    if (typeof net.blocklistText !== "string") {
      net.blocklistText = Array.isArray(net.blocklist) ? net.blocklist.join("\n") : String(net.blocklist ?? "");
    }
  }
  const initialNetBindMode = data.webNetwork?.bindMode || "loopback";
  const initialNetBindHosts = Array.isArray(data.webNetwork?.bindHosts)
    ? data.webNetwork.bindHosts.join("\n")
    : String(data.webNetwork?.bindHosts ?? "");
  const buildCurrentSubmission = () => buildSettingsSubmission(data, {
    wsInitialSerialized: wsBefore,
    wsSelectedProvider: wsSelectedProvider(),
    initialNetBindMode,
    initialNetBindHosts,
    session: capturedSession,
    sourceInitialSerialized,
    contextProfilesInitialSerialized,
    privacyProxyInitialSerialized,
  });
  let baselineComparable = buildCurrentSubmission().comparable;
  if (options?.reapplyPatch) {
    Object.assign(data, options.reapplyPatch);
    select(selectedTab);
  }
  const isDirty = () => isSettingsDirty(baselineComparable, buildCurrentSubmission().comparable);
  // Once the exact submitted source store is known committed, scrub its write-only
  // key inputs and clear flags. New unsaved edits in other domains remain intact.
  const finalizeSourceCommit = submission => {
    for (const key of SOURCE_STORE_KEYS) {
      const committed = submission.payload[key];
      if (!committed || !data[key]) continue;
      const current = normalizeSourceStore(key, data[key]);
      if (canonicalStringify(current) !== canonicalStringify(committed)) continue;
      for (const row of data[key].sources) {
        row.hasKey = row.providerRef || row.clearApiKey ? false : Boolean(row.apiKey || row.hasKey);
        row.apiKey = "";
        row.clearApiKey = false;
        row.apiKeyPreview = "";
      }
      data[key]._explicitSave = false;
      const clean = normalizeSourceStore(key, data[key]);
      sourceInitialSerialized[key] = canonicalStringify(clean);
      submission.comparable[key] = clean;
      sourcePanels[key]?.clearResults();
    }
  };
  const conflictBanner = h("div", { role: "alert", hidden: true },
    h("p", {}, "设置已被其他客户端更新或需要恢复，草稿保留，不能再提交旧版本。"),
    button("重新加载最新设置", async () => {
      if (!await confirmBox("重新加载将放弃当前草稿，是否继续？", "重新加载")) return;
      if (settingsCoord.saving || !isActiveSettingsDialog(settingsCoord, binding.dialogId)) return;
      box.addEventListener("close", () => settingsDialog({ tab: selectedTab }), { once: true });
      box.close();
    }),
    button("在最新设置上重新应用我的修改", async () => {
      if (settingsCoord.saving || !isActiveSettingsDialog(settingsCoord, binding.dialogId)) return;
      const latest = await attempt(api.call("settings.get", capturedSession ? { session: capturedSession } : {}));
      if (!latest?.settingsRevision || !isActiveSettingsDialog(settingsCoord, binding.dialogId)) return;
      const proposed = planSettingsReapply(baselineComparable, buildCurrentSubmission().comparable, latest);
      if (proposed.blocked.length) {
        // Do not disclose any actual secret or replace the existing draft.
        conflictDetails.textContent = "需要手动审核重叠修改或复合设置：" + proposed.blocked.join("、") + "。原草稿保留。";
        return;
      }
      if (!await confirmBox("仅把独立、无冲突的修改应用到最新设置，尚不会保存。是否继续？", "重新应用")) return;
      if (!isActiveSettingsDialog(settingsCoord, binding.dialogId)) return;
      box.addEventListener("close", () => settingsDialog({ freshData: latest, reapplyPatch: proposed.patch, tab: selectedTab }), { once: true });
      box.close();
    }),
  );
  const conflictDetails = h("p", { className: "dim" });
  conflictBanner.append(conflictDetails);
  let saveBtn = null;
  let cancelBtn = null;
  const setSavingUi = (busy) => {
    if (saveBtn) saveBtn.disabled = busy;
    if (restartBtn) restartBtn.disabled = busy;
    if (cancelBtn) cancelBtn.disabled = busy;
    for (const panel of Object.values(sourcePanels)) panel.setBusy(busy);
  };
  const save = async ({ close = true, silent = false, fromRestart = false } = {}) => {
    if (restarting && !fromRestart) return false;
    if (saveOutcomeUnknown || !revision) {
      toast("设置版本已失效或上次保存结果未知，请关闭并重新打开设置核对后再保存", "warning");
      return false;
    }
    const lock = beginSettingsSave(settingsCoord, binding.dialogId);
    settingsCoord = lock.coord;
    if (!lock.accepted) return false;
    const submitId = lock.submitId;
    setSavingUi(true);
    let submission;
    const operationId = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
    try {
      submission = buildCurrentSubmission();
      const { payload, comparable: submittedComparable, bindChanged } = submission;
      if (Object.prototype.hasOwnProperty.call(payload, "modelContextProfiles")) {
        const problem = validateModelContextProfiles(payload.modelContextProfiles);
        if (problem) throw new Error(problem);
      }
      const reply = await api.call("settings.save", { ...payload, expectedRevision: revision, operationId });
      if (!reply?.settingsRevision || reply.operationId !== operationId) {
        saveOutcomeUnknown = true;
        toast("设置保存返回了无法核验的提交结果，请重新打开设置核对", "warning");
        return false;
      }
      revision = reply.settingsRevision;
      if (Object.prototype.hasOwnProperty.call(submission.payload, "modelContextProfiles")) {
        contextProfilesInitialSerialized = canonicalStringify(submission.payload.modelContextProfiles);
      }
      if (Object.prototype.hasOwnProperty.call(submission.payload, "privacyProxy")) {
        privacyProxyInitialSerialized = canonicalStringify(submission.payload.privacyProxy);
      }
      finalizeSourceCommit(submission);
      baselineComparable = advanceBaselineToSubmitted(submittedComparable);
      if (close && !isDirty() && isActiveSettingsDialog(settingsCoord, binding.dialogId)) box.close();
      if (!silent) {
        toast(
          bindChanged
            ? "设置已保存（IP 黑白名单已立即生效；监听 IP 需重启 Web 服务后生效）"
            : "设置已保存，下次请求生效",
        );
      }
      return true;
    } catch (err) {
      if (submission && isUnknownOutcomeError(err)) {
        saveOutcomeUnknown = true;
        // 传输层结果未知：禁止自动重放，先只读重拉权威设置进行比对
        let outcome = "unverifiable";
        try {
          const reloaded = await api.call(
            "settings.get",
            { ...(capturedSession ? { session: capturedSession } : {}), operationId },
          );
          if (reloaded?.committedOperation?.revision && reloaded.committedOperation.revision === reloaded.settingsRevision) {
            revision = reloaded.settingsRevision;
            if (Object.prototype.hasOwnProperty.call(submission.payload, "modelContextProfiles")) {
              contextProfilesInitialSerialized = canonicalStringify(submission.payload.modelContextProfiles);
            }
            if (Object.prototype.hasOwnProperty.call(submission.payload, "privacyProxy")) {
              privacyProxyInitialSerialized = canonicalStringify(submission.payload.privacyProxy);
            }
            finalizeSourceCommit(submission);
            baselineComparable = advanceBaselineToSubmitted(submission.comparable);
            saveOutcomeUnknown = false;
            toast("已核验本次保存已落盘；请再次检查后手动重启（如需要）");
            return false;
          }
          if (reloaded && typeof reloaded === "object") {
            for (const key of SOURCE_STORE_KEYS) {
              const draft = createSourceStoreDraft(key, reloaded[key]);
              if (draft) reloaded[key] = draft;
            }
            const reloadedComparable = buildSettingsSubmission(reloaded, {
              wsInitialSerialized: wsBefore,
              wsSelectedProvider: String(reloaded.webSearch?.provider ?? ""),
              initialNetBindMode,
              initialNetBindHosts,
              session: capturedSession,
            }).comparable;
            outcome = reconcileAfterUnknownOutcome(submission.comparable, reloadedComparable);
          }
        } catch {
          outcome = "unverifiable";
        }
        if (outcome === "confirmed") {
          // Matching readable fields does not prove this write completed (or its write-only effects).
          toast("服务端当前可读配置与提交一致，但本次保存结果未知；请重新打开设置核对", "warning");
          return false;
        }
        toast(
          outcome === "diverged"
            ? "保存结果未知，且服务端当前配置与本次提交不一致，请核对后再保存"
            : "保存结果未知（连接中断），草稿已保留，请在连接恢复后核对再保存",
          true,
        );
        return false;
      }
      const errorCode = err?.extra?.code || err?.code;
      if (["SETTINGS_CONFLICT", "SETTINGS_REVISION_REQUIRED", "SETTINGS_RECOVERY_REQUIRED", "SETTINGS_OPERATION_MISMATCH"].includes(errorCode)) {
        saveOutcomeUnknown = true;
        conflictBanner.hidden = false;
        return false;
      }
      toast(err instanceof Error ? err.message : String(err), true);
      return false;
    } finally {
      settingsCoord = finishSettingsSave(settingsCoord, submitId);
      setSavingUi(false);
    }
  };
  const guard = () => {
    if (settingsCoord.saving || restarting) {
      toast("设置正在保存中，请等待提交完成");
      return false;
    }
    return !isDirty() || confirmBox("设置有未保存的修改，要放弃吗？", "放弃修改");
  };
  const openAfterSettings = async (action) => {
    // Wait for the old dialog's close settlement; cancelling the guard must
    // not open another dialog or discard a settings draft.
    let onClose;
    const closed = new Promise(resolve => { onClose = resolve; });
    box.addEventListener("close", onClose, { once: true });
    if (!await box.leave()) {
      box.removeEventListener("close", onClose);
      return;
    }
    await closed;
    action();
  };
  const versionText = state.hello?.version
    ? `xSgent v${state.hello.version}${state.hello.gitSha ? ` · ${state.hello.gitSha}` : ""}`
    : "";
  const versionLabel = versionText ? h("button.dim.dialog-version", { type: "button", onclick: () => openAfterSettings(openVersionDialog) }, versionText) : null;
  let restarting = false;
  const restartServer = async () => {
    if (restarting || settingsCoord.saving || saveOutcomeUnknown || !isActiveSettingsDialog(settingsCoord, binding.dialogId)) return;
    const dirty = isDirty();
    const runningCount = Number(data.serverControl?.runningSessions ?? 0);
    const runningNote = runningCount > 0 ? `（当前有 ${runningCount} 个对话正在运行，重启会中断它们）` : "";
    if (dirty) {
      const ok = await confirmBox(
        `当前有未保存的设置${runningNote}，是否先保存再重启 Web 服务？`,
        "保存并重启",
      );
      if (!ok || restarting || settingsCoord.saving || !isActiveSettingsDialog(settingsCoord, binding.dialogId)) return;
      restarting = true;
      if (!await save({ close: false, silent: true, fromRestart: true }) || isDirty()) { restarting = false; return; }
    } else {
      const ok = await confirmBox(
        `确定要重启 Web 服务吗？${runningNote}重启后页面将自动重连。`,
        "重启服务",
      );
      if (!ok || restarting || settingsCoord.saving || saveOutcomeUnknown || isDirty() || !isActiveSettingsDialog(settingsCoord, binding.dialogId)) return;
      restarting = true;
    }
    setSavingUi(true);
    const res = await attempt(api.call("server.restart", {}));
    if (!res) {
      restarting = false;
      setSavingUi(false);
      return;
    }
    if (isActiveSettingsDialog(settingsCoord, binding.dialogId)) box.close();
    toast("正在重启 Web 服务，请稍候，页面将自动重连…");
    api.addEventListener("open", () => {
      toast("Web 服务已重启并重新连接");
    }, { once: true });
  };
  const restartBtn = canRestart
    ? h("button.restart-server-btn", {
      type: "button",
      onclick: () => restartServer(),
      title: "重启 Web 服务（如有未保存修改会提示先保存）",
    }, icon("refresh"), h("span", {}, "重启服务"))
    : null;
  cancelBtn = button("取消", () => box.leave());
  saveBtn = button("保存", () => save(), "primary");
  settingsCoord = mountSettingsDialog(settingsCoord, binding.dialogId);
  const box = modal("设置", [conflictBanner, bar, body, models], {
    className: "wide settings",
    guard,
    dismiss: true,
    onclose: () => {
      settingsCoord = unmountSettingsDialog(settingsCoord, binding.dialogId);
      // Credentials are held only in this local draft; wipe after explicit dismissal.
      for (const key of SOURCE_STORE_KEYS) {
        for (const row of (Array.isArray(data[key]?.sources) ? data[key].sources : [])) {
          if (row && typeof row === "object") {
            row.apiKey = "";
            row.clearApiKey = false;
          }
        }
      }
    },
    buttons: [
      ...(versionLabel ? [versionLabel] : []),
      ...(restartBtn ? [restartBtn] : []),
      ...((versionLabel || restartBtn) ? [h("span.spacer")] : []),
      cancelBtn,
      saveBtn,
    ],
  });
  for (const panel of Object.values(sourcePanels)) panel.render();
  box.addEventListener("keydown", (event) => {
    if (event.ctrlKey && event.key === "s") { event.preventDefault(); save(); }
  });
  return box;
}

/** 模型来源编辑器：默认来源 + 其他来源（界面管理的可编辑，config.toml 里的只读）。 */
const DEFAULT_PROVIDER_PRESETS = [
  { id: "google-ai-studio", label: "Google AI Studio", api: "gemini", baseUrl: "https://generativelanguage.googleapis.com/v1beta", proxyMode: "inherit" },
  { id: "deepseek", label: "DeepSeek", api: "openai-chat", baseUrl: "https://api.deepseek.com", proxyMode: "inherit" },
  { id: "kimi", label: "Kimi (Moonshot)", api: "openai-chat", baseUrl: "https://api.moonshot.cn/v1", proxyMode: "inherit" },
  { id: "glm", label: "GLM (智谱)", api: "openai-chat", baseUrl: "https://open.bigmodel.cn/api/paas/v4", proxyMode: "inherit" },
  { id: "opencode-go", label: "OpenCode Go", api: "openai-chat", baseUrl: "https://opencode.ai/inference/go/openai/v1", proxyMode: "inherit" },
  { id: "command-code", label: "Command Code", api: "openai-chat", baseUrl: "https://api.commandcode.ai/provider/v1", proxyMode: "inherit" },
  { id: "openrouter", label: "OpenRouter", api: "openai-chat", baseUrl: "https://openrouter.ai/api/v1", proxyMode: "inherit" },
];

function providerEditor(data, { defaultBase, addModels, initialExpand = null }) {
  const kinds = data.apiKinds?.length ? data.apiKinds : [{ id: data.api, label: data.api, baseUrl: "" }];
  const presets = data.providerPresets?.length ? data.providerPresets : DEFAULT_PROVIDER_PRESETS;
  const presetLabels = new Set(presets.map((item) => item.label));
  const providers = (data.providers = data.providers ?? []);
  const apiLabel = (id) => kinds.find((kind) => kind.id === id)?.label ?? id ?? "";
  const isDefault = (provider) => provider.id === "default";
  const isConfig = (provider) => !isDefault(provider) && provider.source === "config";
  const editable = (provider) => !isDefault(provider) && provider.source !== "config";
  // 默认来源也能展开表单；config.toml 里的来源只读，只展示摘要
  const canEditForm = (provider) => !isConfig(provider);
  const results = new Map(); // provider → 最近一次获取模型 / 测试的结果（不放进 data，免得触发未保存提示）
  const busy = new Map(); // provider → 正在进行的操作集合
  const refsByProvider = new Map();
  let editing = null; // 正在展开表单的来源；已保存的来源默认收起，只显示基本信息和操作按钮
  if (initialExpand) {
    const exact = initialExpand !== "auto"
      ? providers.find((provider) => provider.id === initialExpand && canEditForm(provider))
      : null;
    const defaultRow = providers.find((provider) => isDefault(provider));
    const missingKey = providers.find((provider) => canEditForm(provider) && !provider.hasKey);
    editing = exact ?? (defaultRow && !defaultRow.hasKey ? defaultRow : null) ?? missingKey ?? defaultRow ?? null;
  }

  const busyWith = (provider, kind) => busy.get(provider)?.has(kind) ?? false;
  const setBusy = (provider, kind, on) => {
    const set = busy.get(provider) ?? new Set();
    if (on) set.add(kind); else set.delete(kind);
    if (set.size) busy.set(provider, set); else busy.delete(provider);
  };
  const providerLabel = (provider) => provider.name?.trim() || provider.id || "未命名";
  const providerPrefix = (provider) => {
    if (isDefault(provider)) return "";
    const raw = (provider.name ?? "").trim().replaceAll("/", "-");
    if (!raw || raw.toLowerCase() === "default") return provider.id || "";
    const dup = providers.some(
      (item) => item !== provider && !isDefault(item)
        && ((((item.name ?? "").trim().replaceAll("/", "-")).toLowerCase() === raw.toLowerCase())
          || (item.id || "").toLowerCase() === raw.toLowerCase()),
    );
    return dup ? (provider.id || raw) : raw;
  };
  const baseUrlOf = (provider) => (isDefault(provider) ? data.baseUrl ?? "" : provider.baseUrl ?? "");
  const keyStatus = (provider) => {
    if (provider.apiKeyEnv && !isDefault(provider)) return `密钥：环境变量 ${provider.apiKeyEnv}`;
    if (isDefault(provider) ? data.apiKey : provider.apiKey) return "新 Key 待保存";
    if (provider.hasKey) return `密钥：已保存（${provider.keyPreview || "••••"}）`;
    return "密钥：未设置";
  };
  const modelsSummary = (provider) => {
    const models = Array.isArray(provider.models) ? provider.models : [];
    if (models.length) {
      const head = models.slice(0, 3).join("、");
      return `模型：手动指定 ${models.length} 个（${head}${models.length > 3 ? "…" : ""}）`;
    }
    const available = provider.available ?? 0;
    return `模型：使用接口返回的全部${available ? `（可用 ${available} 个）` : ""}`;
  };
  const proxySummary = (provider) => {
    if (isDefault(provider)) {
      const globalProxy = (data.proxy ?? "").trim();
      return globalProxy ? `代理：${globalProxy}` : "";
    }
    const mode = provider.proxyMode || "inherit";
    if (mode === "direct") return "代理：直连";
    if (mode === "custom") {
      const custom = (provider.proxy ?? "").trim();
      return custom ? `代理：${custom}` : "代理：自定义（未填）";
    }
    const globalProxy = (data.proxy ?? "").trim();
    return globalProxy ? `代理：跟随全局（${globalProxy}）` : "";
  };
  const summaryText = (provider) => {
    const fallback = defaultBase(provider.api);
    const base = baseUrlOf(provider) || (fallback ? `默认地址 ${fallback}` : "未填写地址");
    const proxyText = proxySummary(provider);
    return [base, keyStatus(provider), proxyText, modelsSummary(provider)].filter(Boolean).join(" · ");
  };
  const formPayload = (provider) => {
    if (isDefault(provider)) {
      return {
        id: "default",
        api: data.api,
        baseUrl: data.baseUrl ?? "",
        apiKey: data.apiKey,
        proxy: data.proxy ?? "",
      };
    }
    const mode = provider.proxyMode || "inherit";
    return {
      id: provider.id ?? "",
      name: provider.name ?? "",
      api: provider.api ?? "",
      baseUrl: provider.baseUrl ?? "",
      apiKey: provider.apiKey ?? "",
      apiKeyEnv: provider.apiKeyEnv ?? "",
      models: Array.isArray(provider.models) ? [...provider.models] : splitModelNames(provider.models),
      maxOutputTokens: provider.maxOutputTokens === "" ? null : provider.maxOutputTokens ?? null,
      reasoningOffValue: provider.reasoningOffValue ?? null,
      proxyMode: mode,
      proxy: mode === "custom" ? (provider.proxy ?? "") : "",
      globalProxy: data.proxy ?? "",
      enabled: Boolean(provider.enabled),
    };
  };

  const renderResult = (entry) => {
    if (!entry) return null;
    if (entry.pending) return h("p.dim", {}, entry.pending);
    if (entry.error) return h("p.error.prewrap", {}, `✗ ${entry.error}`);
    if (entry.kind === "models") {
      const names = entry.models ?? [];
      return h("div.provider-result.ok", {},
        h("b", {}, `✓ 获取到 ${names.length} 个模型`),
        names.length ? h("div.provider-models.dim", {}, names.join("、")) : null);
    }
    const payload = entry.payload ?? {};
    const extra = [
      payload.model ? `测试模型：${payload.model}` : "",
      payload.latencyMs !== null && payload.latencyMs !== undefined ? `首个回复：${payload.latencyMs} ms` : "",
      payload.models !== null && payload.models !== undefined ? `模型列表：${payload.models} 个` : "",
    ].filter(Boolean).join(" · ");
    return h("div.provider-result." + (payload.ok ? "ok" : "fail"), {},
      h("b", {}, `${payload.ok ? "✓" : "✗"} ${payload.summary ?? "测试完成"}`),
      ...(payload.steps ?? []).map((step) => h("div.provider-step", {}, String(step))),
      extra ? h("div.dim", {}, extra) : null);
  };
  const paint = (provider) => {
    const refs = refsByProvider.get(provider);
    if (!refs) return;
    refs.result.replaceChildren();
    const node = renderResult(results.get(provider));
    if (node) refs.result.append(node);
    const isBusy = busy.has(provider);
    for (const btn of refs.modelsBtns) btn.disabled = isBusy;
    for (const btn of refs.testBtns) btn.disabled = isBusy;
  };
  const paintSummary = (provider) => {
    const refs = refsByProvider.get(provider);
    if (!refs) return;
    refs.title.textContent = providerLabel(provider);
    if (refs.sourceTag && !isDefault(provider) && !isConfig(provider)) {
      refs.sourceTag.textContent = `${providerPrefix(provider)}/`;
    }
    const hintEl = refs.card?.querySelector?.(".provider-prefix-hint");
    if (hintEl) hintEl.textContent = `模型全名：${providerPrefix(provider)}/模型名 · 按来源名称拼接`;
    refs.summary.textContent = summaryText(provider);
    refs.apiTag.textContent = apiLabel(isDefault(provider) ? data.api : provider.api);
  };

  const runModels = async (provider) => {
    if (busyWith(provider, "models")) return;
    setBusy(provider, "models", true);
    results.set(provider, { kind: "models", pending: "正在获取模型列表…" });
    paint(provider);
    try {
      const reply = await callHere("providers.models", { provider: formPayload(provider) });
      if (!results.has(provider)) return;
      const names = Array.isArray(reply?.models) ? reply.models : [];
      results.set(provider, { kind: "models", models: names });
      if (providers.includes(provider)) {
        const pfx = providerPrefix(provider);
        const prefix = pfx ? `${pfx}/` : "";
        addModels(names.map((name) => `${prefix}${name}`));
      }
      toast(`获取到 ${names.length} 个模型`);
    } catch (error) {
      if (!results.has(provider)) return;
      results.set(provider, { kind: "models", error: error.message });
      toast(error.message, "error");
    } finally {
      setBusy(provider, "models", false);
      paint(provider);
    }
  };
  const runTest = async (provider) => {
    if (busyWith(provider, "test")) return;
    setBusy(provider, "test", true);
    results.set(provider, { kind: "test", pending: "正在测试连通性（列模型并对话一次，可能需要几十秒）…" });
    paint(provider);
    try {
      const payload = await callHere("providers.test", { provider: formPayload(provider) });
      if (!results.has(provider)) return;
      results.set(provider, { kind: "test", payload });
      toast(`连通性测试：${payload.summary ?? (payload.ok ? "通过" : "失败")}`, payload.ok ? "info" : "error");
    } catch (error) {
      if (!results.has(provider)) return;
      results.set(provider, { kind: "test", error: error.message });
      toast(error.message, "error");
    } finally {
      setBusy(provider, "test", false);
      paint(provider);
    }
  };
  const remove = async (provider) => {
    const ok = await confirmBox(`删除模型来源「${providerLabel(provider)}」？保存后它的密钥也会一起删除。`, "删除");
    if (!ok) return;
    const at = providers.indexOf(provider);
    if (at >= 0) providers.splice(at, 1);
    results.delete(provider);
    busy.delete(provider);
    refsByProvider.delete(provider);
    if (editing === provider) editing = null;
    draw();
  };

  const keyFields = (provider) => {
    const target = isDefault(provider) ? data : provider;
    const name = h("input", {
      value: provider.name ?? "", placeholder: "例如 工作账号",
      oninput: () => {
        provider.name = name.value;
        if (isDefault(provider)) data.apiKeyName = name.value;
        paintSummary(provider);
      },
    });
    const key = h("input", {
      type: "password", autocomplete: "off", value: target.apiKey,
      placeholder: provider.hasKey ? "留空沿用已保存的 Key" : "粘贴 API Key",
      oninput: () => { target.apiKey = key.value; paintSummary(provider); },
    });
    const row = h("div.provider-form-row", {},
      h("label", {}, h("span", {}, "Key 名称"), name),
      h("label", {}, h("span", {}, "API Key"), key));
    return { row, nameInput: name, keyInput: key };
  };

  const presetBar = (getCurrentBase, onSelect) => {
    const select = h("select.provider-preset-select", {
      ariaLabel: "常用平台预设",
      onchange: () => {
        const picked = presets.find((item) => item.id === select.value);
        if (!picked) return;
        onSelect(picked);
        syncActive();
      },
    },
      h("option", { value: "" }, "选择常用平台预设…"),
      ...presets.map((preset) =>
        h("option", { value: preset.id, title: preset.baseUrl }, preset.label)
      ));
    const syncActive = () => {
      const current = (getCurrentBase() ?? "").trim().replace(/\/+$/, "").toLowerCase();
      const matched = presets.find((preset) => current === preset.baseUrl.replace(/\/+$/, "").toLowerCase());
      select.value = matched ? matched.id : "";
      select.title = matched ? `${matched.label} · ${matched.baseUrl}` : "选择常用平台预设";
    };
    const bar = h("label.provider-presets", {},
      h("span.dim.provider-presets-label", {}, "常用平台预设："),
      select);
    syncActive();
    return { bar, syncActive };
  };

  const defaultControls = (provider) => {
    const { row: keyRow, nameInput } = keyFields(provider);
    const select = h("select", {}, ...kinds.map((kind) => h("option", { value: kind.id }, `${kind.label}（${kind.id}）`)));
    select.value = data.api ?? kinds[0]?.id ?? "";
    const baseInput = h("input", {
      value: data.baseUrl ?? "", placeholder: defaultBase(select.value),
      oninput: () => {
        data.baseUrl = baseInput.value;
        provider.baseUrl = baseInput.value;
        presetsUi.syncActive();
        paintSummary(provider);
      },
    });
    const presetsUi = presetBar(() => data.baseUrl, (preset) => {
      data.api = preset.api;
      provider.api = preset.api;
      select.value = preset.api;
      data.baseUrl = preset.baseUrl;
      provider.baseUrl = preset.baseUrl;
      baseInput.value = preset.baseUrl;
      baseInput.placeholder = defaultBase(preset.api);
      if (!nameInput.value.trim() || nameInput.value.trim() === "默认" || presetLabels.has(nameInput.value.trim())) {
        nameInput.value = preset.label;
        provider.name = preset.label;
        data.apiKeyName = preset.label;
      }
      if (results.delete(provider)) paint(provider);
      paintSummary(provider);
    });
    select.onchange = () => {
      const oldDefault = defaultBase(data.api);
      const next = select.value;
      const nextDefault = defaultBase(next);
      const current = baseInput.value.trim();
      data.api = next;
      provider.api = next;
      if (nextDefault && (!current || current.replace(/\/+$/, "") === oldDefault)) {
        baseInput.value = nextDefault;
        data.baseUrl = nextDefault;
        provider.baseUrl = nextDefault;
      }
      baseInput.placeholder = nextDefault;
      presetsUi.syncActive();
      paintSummary(provider);
    };
    const proxyInput = h("input", {
      value: data.proxy ?? "",
      placeholder: "http://127.0.0.1:7890（留空使用系统代理）",
      oninput: () => {
        data.proxy = proxyInput.value;
        paintSummary(provider);
      },
    });
    return h("div.fields.provider-form", {},
      presetsUi.bar,
      keyRow,
      h("div.provider-form-row", {},
        h("label", {}, h("span", {}, "接口形式"), select),
        h("label", {}, h("span", {}, "API Base URL（与模型与网络同步）"), baseInput)),
      h("label", {}, h("span", {}, "全局代理（与模型与网络同步，留空使用系统代理）"), proxyInput));
  };

  const editForm = (provider) => {
    const { row: keyRow, nameInput } = keyFields(provider);
    const apiSelect = h("select", {}, ...kinds.map((kind) => h("option", { value: kind.id }, `${kind.label}（${kind.id}）`)));
    apiSelect.value = provider.api ?? kinds[0]?.id ?? "";
    const baseInput = h("input", {
      value: provider.baseUrl ?? "", placeholder: defaultBase(apiSelect.value),
      oninput: () => {
        provider.baseUrl = baseInput.value;
        presetsUi.syncActive();
        paintSummary(provider);
      },
    });
    apiSelect.onchange = () => {
      const oldDefault = defaultBase(provider.api);
      const next = apiSelect.value;
      const nextDefault = defaultBase(next);
      const current = baseInput.value.trim();
      provider.api = next;
      if (nextDefault && (!current || current.replace(/\/+$/, "") === oldDefault)) {
        baseInput.value = nextDefault;
        provider.baseUrl = nextDefault;
      }
      baseInput.placeholder = nextDefault;
      paintSummary(provider);
    };
    const proxySelect = h("select", {},
      h("option", { value: "inherit" }, "跟随全局代理"),
      h("option", { value: "custom" }, "自定义代理"),
      h("option", { value: "direct" }, "不使用代理（直连）"));
    proxySelect.value = provider.proxyMode || "inherit";
    const proxyInput = h("input", {
      value: provider.proxy ?? "",
      oninput: () => { provider.proxy = proxyInput.value; paintSummary(provider); },
    });
    const syncProxyInput = () => {
      const mode = proxySelect.value;
      provider.proxyMode = mode;
      proxyInput.disabled = mode !== "custom";
      proxyInput.placeholder = mode === "custom"
        ? "http://127.0.0.1:7890 或 socks5://127.0.0.1:1080"
        : mode === "direct"
          ? "直连，不走全局与系统代理"
          : ((data.proxy ?? "").trim() ? `跟随全局：${data.proxy.trim()}` : "跟随全局 / 系统代理");
      paintSummary(provider);
    };
    proxySelect.onchange = syncProxyInput;
    syncProxyInput();
    const presetsUi = presetBar(() => provider.baseUrl, (preset) => {
      provider.api = preset.api;
      apiSelect.value = preset.api;
      provider.baseUrl = preset.baseUrl;
      baseInput.value = preset.baseUrl;
      baseInput.placeholder = defaultBase(preset.api);
      if (!nameInput.value.trim() || presetLabels.has(nameInput.value.trim())) {
        nameInput.value = preset.label;
        provider.name = preset.label;
      }
      if (preset.proxyMode && (!provider.proxy || !provider.proxy.trim())) {
        proxySelect.value = preset.proxyMode;
        syncProxyInput();
      }
      if (results.delete(provider)) paint(provider);
      paintSummary(provider);
    });
    const envInput = h("input", {
      value: provider.apiKeyEnv ?? "", placeholder: "例如 RELAY_API_KEY",
      oninput: () => { provider.apiKeyEnv = envInput.value; paintSummary(provider); },
    });
    const modelsInput = h("textarea", {
      rows: 3,
      value: Array.isArray(provider.models) ? provider.models.join("\n") : String(provider.models ?? ""),
      placeholder: "每行或逗号分隔一个模型名；留空使用接口返回的全部模型",
      oninput: () => { provider.models = splitModelNames(modelsInput.value); paintSummary(provider); },
    });
    const maxInput = h("input", {
      type: "number", min: "1", value: provider.maxOutputTokens ?? "",
      placeholder: "留空使用默认（Anthropic 默认 8192）",
      oninput: () => { provider.maxOutputTokens = maxInput.value === "" ? null : maxInput.value; },
    });
    const enabledInput = h("input", {
      type: "checkbox", checked: Boolean(provider.enabled),
      onchange: () => { provider.enabled = enabledInput.checked; },
    });
    return h("div.fields.provider-form", {},
      presetsUi.bar,
      keyRow,
      h("div.provider-form-row", {},
        h("label", {}, h("span", {}, "接口形式"), apiSelect),
        h("label", {}, h("span", {}, "API Base URL（留空用该接口默认地址）"), baseInput)),
      h("div.provider-form-row", {},
        h("label", {}, h("span", {}, "代理方式"), proxySelect),
        h("label", {}, h("span", {}, "代理地址"), proxyInput)),
      h("label", {}, h("span", {}, "环境变量名（可选，优先于 API Key）"), envInput),
      h("label", {}, h("span", {}, "模型列表"), modelsInput),
      h("div.provider-form-row", {},
        h("label", {}, h("span", {}, "最大输出 Token（可选）"), maxInput),
        h("label.check", {}, enabledInput, h("span", {}, "启用这个来源"))),
      h("small.dim.provider-prefix-hint", {}, `模型全名：${providerPrefix(provider)}/模型名 · 按来源名称拼接`));
  };

  const renderCard = (provider, { defaultCard = false } = {}) => {
    const canEdit = editable(provider);
    const expanded = canEditForm(provider) && editing === provider;
    const apiTag = h("span.badge", {}, apiLabel(defaultCard ? data.api : provider.api));
    const sourceTag = h("span.badge.provider-source-tag", {},
      defaultCard ? "默认" : isConfig(provider) ? "config.toml · 只读" : `${providerPrefix(provider)}/`);
    const title = h("b");
    const summary = h("div.provider-summary.dim");
    const toggle = canEdit && !expanded
      ? h("input", {
        type: "checkbox", checked: Boolean(provider.enabled), title: "启用/停用这个来源", ariaLabel: "启用这个来源",
        onchange: () => { provider.enabled = toggle.checked; },
      })
      : isConfig(provider) ? h("span.badge", {}, provider.enabled ? "已启用" : "已停用") : null;
    const toggleEdit = () => { editing = expanded ? null : provider; draw(); };
    const modelsBtns = [];
    const testBtns = [];
    const makeModelsBtn = () => {
      const btn = button("获取模型", () => runModels(provider));
      modelsBtns.push(btn);
      return btn;
    };
    const makeTestBtn = () => {
      const btn = button("测试连接", () => runTest(provider), "provider-test");
      testBtns.push(btn);
      return btn;
    };
    const actions = h("div.provider-actions", {},
      canEditForm(provider) ? button(expanded ? "收起" : "编辑", toggleEdit) : null,
      !expanded ? makeModelsBtn() : null,
      !expanded ? makeTestBtn() : null,
      canEdit ? button("删除", () => remove(provider), "danger") : null);
    const result = h("div.provider-result-wrap", { role: "status" });
    // 已加好的来源默认收起，只留名称（标题）和地址等基本信息；点标题/摘要或“编辑”才展开输入窗口
    if (canEditForm(provider) && !expanded) {
      title.classList.add("provider-toggle-edit");
      summary.classList.add("provider-toggle-edit");
      title.title = summary.title = "点击编辑";
      title.onclick = summary.onclick = toggleEdit;
    }
    const formFooter = expanded
      ? h("div.provider-form-footer", {},
        h("span.dim", {}, "填完即可直接测试，测试通过后再保存"),
        h("span.spacer"),
        makeModelsBtn(),
        makeTestBtn(),
        button("完成收起", toggleEdit, "primary"))
      : null;
    const card = h("div.provider-card", {
      oninput: () => { if (results.delete(provider)) paint(provider); },
    },
      h("div.provider-head", {},
        toggle,
        title,
        apiTag, sourceTag, h("span.spacer"), actions),
      summary,
      expanded ? (defaultCard ? defaultControls(provider) : editForm(provider)) : null,
      formFooter,
      result);
    refsByProvider.set(provider, { title, summary, apiTag, sourceTag, card, result, modelsBtns, testBtns });
    paintSummary(provider);
    paint(provider);
    return card;
  };

  const addProvider = () => {
    // 不复用刚删除的来源 id，避免留空时继承旧密钥。
    let id;
    do {
      id = `key-${crypto.getRandomValues(new Uint32Array(1))[0].toString(16)}`;
    } while (providers.some((item) => item.id === id));
    const api = data.api ?? kinds[0]?.id ?? "openai-chat";
    const draft = {
      id, name: "", api, apiLabel: apiLabel(api), baseUrl: data.baseUrl || defaultBase(api),
      hasKey: false, keyPreview: "", apiKey: "", apiKeyEnv: "", models: [], available: 0,
      maxOutputTokens: null, proxyMode: "inherit", proxy: "", enabled: true, source: "ui", readonly: false,
    };
    providers.push(draft);
    editing = draft;
    draw();
    $(".provider-list .provider-form input", root)?.focus();
  };

  const root = h("div.providers");
  function draw() {
    refsByProvider.clear();
    const defaultRow = providers.find((provider) => isDefault(provider));
    const others = providers.filter((provider) => !isDefault(provider));
    root.replaceChildren(
      h("div.provider-section-head", {}, h("b", {}, "API Keys"), h("span.spacer"), button("＋ 添加 API Key", addProvider, "primary")),
      h("p.dim", {}, "每个来源一把 Key，同一地址可重复添加；已添加的来源默认收起，点卡片或「编辑」展开，留空沿用原密钥，可在保存前测试。"),
      defaultRow ? renderCard(defaultRow, { defaultCard: true }) : null,
      ...(others.length ? [h("b", {}, "其他来源"),
        h("div.provider-list", {}, others.map((provider) => renderCard(provider)))] : []));
  }
  draw();
  if (initialExpand && editing) {
    requestAnimationFrame(() => {
      const keyInput = $(".provider-form input[type=password]", root) ?? $(".provider-form input", root);
      keyInput?.focus();
    });
  }
  return [root];
}

const EFFORT_LABELS = {
  inherit: "继承父会话",
  auto: "自动（不指定，由服务端决定）",
  off: "关闭思考",
  minimal: "最少",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "很高",
  max: "最高",
  ultra: "超强",
  persistent: "持久",
};

const splitModelNames = (value) => String(value ?? "").split(/[\n,]/).map((part) => part.trim()).filter(Boolean);

/** 录制快捷键：点按钮后按下新的组合键；合法性与 TUI 共用服务端规则，保存时校验。 */
function keyEditor(data) {
  const rows = state.hello.actions.map((action) => {
    const record = button(keyLabel(data.keys[action.id]), () => { record.textContent = "请按新快捷键…（Esc 取消）"; record.dataset.recording = "1"; });
    const stop = () => { delete record.dataset.recording; record.textContent = keyLabel(data.keys[action.id]); };
    record.onblur = stop;
    record.onkeydown = (event) => {
      if (!record.dataset.recording) return;
      event.preventDefault();
      event.stopPropagation();
      const key = keyName(event);
      if (!key) return;
      if (key === "escape") return stop();
      const owner = state.hello.actions.find((other) => other.id !== action.id && data.keys[other.id] === key);
      if (owner) return toast(`${keyLabel(key)} 已分配给「${owner.label}」`, "warning");
      if (key !== "shift+tab" && !isFunctionKey(key) && !/^(ctrl|alt|meta)\+/.test(key)) return toast("请用 Alt / Ctrl 组合键或 F 键", "warning");
      data.keys[action.id] = key;
      stop();
    };
    return h("div.key-row", {}, h("b", {}, action.label), h("span.dim", {}, action.description), record);
  });
  const reset = button("恢复默认键位", () => { data.keys = { ...data.defaultKeys }; reset.parentElement.replaceChildren(...keyEditor(data)); });
  return [...rows, h("p.dim", {}, "与 TUI 共用一份键位；部分 Ctrl 组合键（如 Ctrl+T、Ctrl+W、Ctrl+N）在普通浏览器标签页中可能被浏览器拦截，桌面端 / PWA 中 Ctrl+N 可直接新建会话。"), reset];
}

/** 多选按钮：每个候选一个按钮，点一下选中、再点取消；已选的排在最前，可按名字或说明筛选。 */
function chipPicker(item, key, title, choices) {
  const missing = item[key].filter((name) => !choices.some((choice) => choice.name === name))
    .map((name) => ({ name, description: "本机找不到这个 skill", source: "未找到" }));
  const all = [...missing, ...choices].sort((a, b) => item[key].includes(b.name) - item[key].includes(a.name));
  const count = h("span", {});
  const box = h("div.chips");
  const filter = h("input", { type: "search", placeholder: "筛选：输入 skill 名或说明里的词", oninput: () => draw() });
  const draw = () => {
    const needle = filter.value.trim().toLowerCase();
    count.textContent = `${title} · 已选 ${item[key].length} / 共 ${all.length}`;
    box.replaceChildren(...all.filter((choice) => !needle || `${choice.name} ${choice.description}`.toLowerCase().includes(needle)).map((choice) => {
      const on = item[key].includes(choice.name);
      return h("button.chip" + (on ? ".active" : ""), {
        type: "button", title: `[${choice.source}] ${choice.description}`, "aria-pressed": String(on),
        onclick: () => { item[key] = on ? item[key].filter((name) => name !== choice.name) : [...item[key], choice.name]; draw(); },
      }, choice.name);
    }));
  };
  draw();
  return h("div.picker", {}, count, filter, box);
}

/** 左列表右表单的编辑器：专家与 Hooks 共用。 */
function listEditor(items, { label, create, fields }) {
  let index = items.length ? 0 : -1;
  const list = h("div.list");
  const form = h("div.fields");
  const drawList = () => list.replaceChildren(...items.map((item, i) =>
    h("button.row" + (i === index ? ".current" : ""), { type: "button", onclick: () => { index = i; draw(); } }, label(item))));
  const control = (item, [key, title, options = {}]) => {
    const set = (value) => { item[key] = value; drawList(); };
    if (options.flag) {
      const input = h("input", { type: "checkbox", checked: item[key], onchange: () => set(input.checked) });
      return h("label.check", {}, input, h("span", {}, title));
    }
    if (options.choices) return chipPicker(item, key, title, options.choices);
    let input;
    if (options.options) {
      input = h("select", { onchange: () => set(input.value) }, ...Object.entries(options.options).map(([value, text]) => h("option", { value }, text)));
      input.value = item[key];
    } else {
      input = h(options.rows ? "textarea" : "input", {
        value: options.list ? item[key].join(", ") : item[key] ?? "", rows: options.rows,
        type: options.number || options.nullableNumber ? "number" : undefined,
        oninput: () => set(options.list ? input.value.split(",").map((part) => part.trim()).filter(Boolean)
          : options.nullableNumber ? (input.value.trim() ? Number(input.value) || null : null)
          : options.number ? Number(input.value) || 30 : options.nullable ? input.value.trim() || null : input.value),
      });
    }
    return h("label", {}, h("span", {}, title), input);
  };
  const draw = () => {
    drawList();
    form.replaceChildren(...(index < 0 ? [] : fields.map((field) => control(items[index], field))));
  };
  draw();
  return [h("div.list-editor", {},
    h("div", {}, list, button("新增", () => { items.push(create()); index = items.length - 1; draw(); }),
      button("删除", () => { if (index >= 0) { items.splice(index, 1); index = Math.min(index, items.length - 1); draw(); } }, "danger")), form)];
}

// ---- 定时任务 --------------------------------------------------------------------

const SCHEDULE_PRESETS = [
  { label: "每 5 分钟", kind: "interval", intervalSeconds: 300 },
  { label: "每 30 分钟", kind: "cron", expr: "*/30 * * * *" },
  { label: "每小时", kind: "cron", expr: "0 * * * *" },
  { label: "每天 09:00", kind: "cron", expr: "0 9 * * *" },
  { label: "工作日 09:30", kind: "cron", expr: "30 9 * * 1-5" },
];

function defaultOnceLocal() {
  const dt = new Date(Date.now() + 3600_000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

function toDatetimeLocal(raw) {
  if (!raw) return defaultOnceLocal();
  const normalized = String(raw).trim().replace(" ", "T");
  const match = normalized.match(/^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})(?::(\d{2}))?/);
  if (!match) return defaultOnceLocal();
  return match[2] && match[2] !== "00" ? `${match[1]}:${match[2]}` : match[1];
}

export async function scheduleDialog(existing = null, { workspace = "", sessionId = "" } = {}) {
  const draft = {
    id: existing?.id ?? "",
    name: existing?.name ?? "",
    prompt: existing?.prompt ?? "",
    kind: existing?.kind ?? "cron",
    expr: existing?.expr || "0 9 * * *",
    intervalSeconds: existing?.intervalSeconds ?? 1800,
    runAt: toDatetimeLocal(existing?.runAt),
    workspace: existing?.workspace ?? workspace,
    sessionMode: existing?.sessionMode ?? (existing?.sessionId ? "session" : "reuse"),
    sessionId: existing?.sessionId ?? "",
    model: existing?.model ?? "",
    reasoningEffort: existing?.reasoningEffort ?? "",
    enabled: existing?.enabled ?? true,
  };
  const nameInput = h("input", { value: draft.name, placeholder: "例如：巡检 card2 重启日志", oninput: () => { draft.name = nameInput.value; } });
  const promptInput = h("textarea", { value: draft.prompt, rows: 4, placeholder: "触发时发送给助手的完整指令", oninput: () => { draft.prompt = promptInput.value; } });
  const kindSelect = h("select", { onchange: () => { draft.kind = kindSelect.value; drawScheduleFields(); } },
    h("option", { value: "cron" }, "Cron 表达式（分 时 日 月 周）"),
    h("option", { value: "interval" }, "固定间隔"),
    h("option", { value: "once" }, "单次定时"));
  kindSelect.value = draft.kind;
  const exprInput = h("input", { value: draft.expr, placeholder: "例如：*/30 * * * * 或 0 9 * * 1-5", oninput: () => { draft.expr = exprInput.value; } });
  const intervalValue = h("input", { type: "number", min: "1", value: String(Math.max(1, Math.round(draft.intervalSeconds / 60))), oninput: () => syncInterval() });
  const intervalUnit = h("select", { onchange: () => syncInterval() },
    h("option", { value: "60" }, "分钟"),
    h("option", { value: "3600" }, "小时"),
    h("option", { value: "86400" }, "天"));
  const syncInterval = () => {
    const unit = Number(intervalUnit.value) || 60;
    draft.intervalSeconds = Math.max(60, Math.round((Number(intervalValue.value) || 1) * unit));
  };
  if (draft.intervalSeconds % 86400 === 0) {
    intervalUnit.value = "86400";
    intervalValue.value = String(draft.intervalSeconds / 86400);
  } else if (draft.intervalSeconds % 3600 === 0) {
    intervalUnit.value = "3600";
    intervalValue.value = String(draft.intervalSeconds / 3600);
  } else {
    intervalUnit.value = "60";
    intervalValue.value = String(Math.max(1, Math.round(draft.intervalSeconds / 60)));
  }
  const runAtInput = h("input", {
    type: "datetime-local",
    ...(draft.runAt.length > 16 ? { step: "1" } : {}),
    value: draft.runAt,
    oninput: () => { draft.runAt = runAtInput.value; },
  });
  const scheduleFields = h("div.sched-mode-fields");
  const drawScheduleFields = () => {
    if (draft.kind === "cron") {
      scheduleFields.replaceChildren(
        h("label", {}, h("span", {}, "Cron 表达式"), exprInput),
        h("p.dim", {}, "5 个字段：分(0-59) 时(0-23) 日(1-31) 月(1-12) 周(0-7，0/7 为周日)，支持 * , - /。"),
      );
    } else if (draft.kind === "interval") {
      scheduleFields.replaceChildren(
        h("label", {}, h("span", {}, "每隔"), h("div.sched-interval-row", {}, intervalValue, intervalUnit)),
      );
    } else {
      scheduleFields.replaceChildren(
        h("label", {}, h("span", {}, "执行时间（本地时区）"), runAtInput),
      );
    }
  };
  drawScheduleFields();
  const presets = h("div.sched-presets", {}, ...SCHEDULE_PRESETS.map((preset) =>
    h("button.chip", {
      type: "button",
      onclick: () => {
        draft.kind = preset.kind;
        kindSelect.value = preset.kind;
        if (preset.expr) { draft.expr = preset.expr; exprInput.value = preset.expr; }
        if (preset.intervalSeconds) {
          draft.intervalSeconds = preset.intervalSeconds;
          intervalUnit.value = "60";
          intervalValue.value = String(preset.intervalSeconds / 60);
        }
        drawScheduleFields();
      },
    }, preset.label)));
  const workspaceInput = h("input", { value: draft.workspace, placeholder: "留空使用默认工作区", oninput: () => { draft.workspace = workspaceInput.value; } });
  const reuseLabel = existing?.sessionMode === "reuse" && existing?.sessionId
    ? `专属会话（持续复用 ${existing.sessionId.slice(-6)}）`
    : "专属会话（首次新建并持续复用）";
  const targetSelect = h("select", {},
    h("option", { value: "reuse" }, reuseLabel),
    ...(sessionId ? [h("option", { value: "current" }, `续跑当前会话（${sessionId.slice(-6)}）`)] : []),
    ...(existing?.sessionMode === "session" && existing?.sessionId && existing.sessionId !== sessionId
      ? [h("option", { value: "existing" }, `续跑指定会话（${existing.sessionId.slice(-6)}）`)]
      : []),
    h("option", { value: "new" }, "每次新建独立会话"));
  if (draft.sessionMode === "new") targetSelect.value = "new";
  else if (draft.sessionMode === "session" && draft.sessionId && draft.sessionId === sessionId) targetSelect.value = "current";
  else if (draft.sessionMode === "session" && existing?.sessionId) targetSelect.value = "existing";
  else targetSelect.value = "reuse";
  targetSelect.onchange = () => {
    const val = targetSelect.value;
    if (val === "reuse") {
      draft.sessionMode = "reuse";
      draft.sessionId = existing?.sessionMode === "reuse" ? (existing.sessionId ?? "") : "";
    } else if (val === "current") {
      draft.sessionMode = "session";
      draft.sessionId = sessionId;
    } else if (val === "existing") {
      draft.sessionMode = "session";
      draft.sessionId = existing?.sessionId ?? "";
    } else {
      draft.sessionMode = "new";
      draft.sessionId = "";
    }
  };
  const modelInput = h("input", { value: draft.model, placeholder: "留空继承默认模型", oninput: () => { draft.model = modelInput.value; } });
  const effortSelect = h("select", { onchange: () => { draft.reasoningEffort = effortSelect.value; } },
    h("option", { value: "" }, "默认（继承配置）"),
    h("option", { value: "off" }, "off · 关闭思考"),
    h("option", { value: "low" }, "low · 低"),
    h("option", { value: "medium" }, "medium · 中"),
    h("option", { value: "high" }, "high · 高"),
    h("option", { value: "xhigh" }, "xhigh · 很高"));
  effortSelect.value = draft.reasoningEffort;
  const enabledInput = h("input", { type: "checkbox", checked: draft.enabled, onchange: () => { draft.enabled = enabledInput.checked; } });

  const save = async () => {
    const payload = { ...draft };
    const rows = await attempt(api.call("schedules.save", { task: payload }));
    if (rows) {
      box.close();
      toast(existing ? "定时任务已更新" : "定时任务已创建");
      return rows;
    }
    return null;
  };
  const remove = async () => {
    if (!existing || !await confirmBox(`确定删除定时任务「${existing.name}」吗？`, "删除")) return;
    const rows = await attempt(api.call("schedules.delete", { id: existing.id }));
    if (rows) {
      box.close();
      toast("定时任务已删除");
    }
  };
  const buttons = [
    ...(existing ? [button("删除", remove, "danger")] : []),
    button("取消", () => box.leave()),
    button(existing ? "保存" : "创建", save, "primary"),
  ];
  const form = h("div.sched-form", {},
    h("label", {}, h("span", {}, "任务名称"), nameInput),
    h("label", {}, h("span", {}, "执行指令"), promptInput),
    h("label", {}, h("span", {}, "触发模式"), kindSelect),
    presets,
    scheduleFields,
    h("label", {}, h("span", {}, "工作区目录"), workspaceInput),
    h("label", {}, h("span", {}, "目标会话"), targetSelect),
    h("div.sched-row-two", {},
      h("label", {}, h("span", {}, "模型（可选）"), modelInput),
      h("label", {}, h("span", {}, "思考强度（可选）"), effortSelect)),
    h("label.check", {}, enabledInput, h("span", {}, "启用此定时任务")));
  const box = modal(existing ? "编辑定时任务" : "新建定时任务", [form], { dismiss: true, buttons });
  return box;
}

