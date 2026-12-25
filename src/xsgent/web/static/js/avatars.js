// 对话身份与头像管理：支持用户与助手自定义头像（上传裁剪、粘贴、预设、恢复默认）、显示名称与角色设定（USER.md / SOUL.md）。
import { api, state } from "./api.js";
import { modal } from "./dialogs.js";
import { attempt, h, icon, toast } from "./util.js";

const avatars = { user: null, agent: null };
let avatarVersion = 0;
const MAX_AVATAR_BYTES = 15 * 1024 * 1024;
const AVATAR_SIZE = 256;

const svgPreset = (stopA, stopB, inner) =>
  `data:image/svg+xml;utf8,${encodeURIComponent(
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">` +
      `<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">` +
      `<stop offset="0%" stop-color="${stopA}"/><stop offset="100%" stop-color="${stopB}"/>` +
      `</linearGradient></defs>` +
      `<rect width="128" height="128" rx="28" fill="url(#g)"/>${inner}</svg>`
  )}`;

const USER_PRESETS = [
  {
    id: "user-slate",
    label: "石板蓝",
    src: svgPreset(
      "#3b6ea5",
      "#1e3a5f",
      `<circle cx="64" cy="48" r="21" fill="#e2eeff"/><path d="M26 106c4-22 20-34 38-34s34 12 38 34" fill="#e2eeff"/>`
    ),
  },
  {
    id: "user-sage",
    label: "青苔绿",
    src: svgPreset(
      "#2f855a",
      "#1d4d3b",
      `<circle cx="64" cy="48" r="20" fill="#ecfdf5"/><path d="M28 106c5-21 19-33 36-33s31 12 36 33" fill="#d1fae5"/><circle cx="88" cy="34" r="6" fill="#6ee7b7" opacity=".8"/>`
    ),
  },
  {
    id: "user-amber",
    label: "琥珀金",
    src: svgPreset(
      "#d97706",
      "#7c2d12",
      `<path d="M64 26l11 22 24 3.5-17.5 17 4 24L64 81l-21.5 11.5 4-24L29 51.5 53 48z" fill="#fff7ed" opacity=".95"/>`
    ),
  },
  {
    id: "user-rose",
    label: "晚霞粉",
    src: svgPreset(
      "#c04b69",
      "#582138",
      `<circle cx="64" cy="54" r="24" fill="#ffe4e6" opacity=".95"/><circle cx="64" cy="54" r="10" fill="#be123c" opacity=".35"/><path d="M26 108c10-18 24-26 38-26s28 8 38 26" fill="#fecdd3" opacity=".85"/>`
    ),
  },
  {
    id: "user-ink",
    label: "极简墨",
    src: svgPreset(
      "#374151",
      "#111827",
      `<rect x="28" y="34" width="72" height="54" rx="12" fill="none" stroke="#e5e7eb" stroke-width="6"/><path d="M44 54l12 9-12 9M64 72h20" fill="none" stroke="#93c5fd" stroke-width="6" stroke-linecap="round" stroke-linejoin="round"/>`
    ),
  },
  {
    id: "user-violet",
    label: "极光紫",
    src: svgPreset(
      "#6d5ce7",
      "#312e81",
      `<path d="M64 24c22 0 40 18 40 40s-18 40-40 40S24 86 24 64 42 24 64 24z" fill="#fff" opacity=".14"/><path d="M42 78c4-14 12-21 22-21s18 7 22 21" fill="none" stroke="#f5f3ff" stroke-width="7" stroke-linecap="round"/><circle cx="64" cy="46" r="10" fill="#f5f3ff"/>`
    ),
  },
];

const AGENT_PRESETS = [
  {
    id: "agent-spark",
    label: "星芒",
    src: svgPreset(
      "#2563eb",
      "#0f2547",
      `<path d="M64 20c2 22 22 42 44 44-22 2-42 22-44 44-2-22-22-42-44-44 22-2 42-22 44-44z" fill="#e0f2fe"/><circle cx="64" cy="64" r="9" fill="#38bdf8"/>`
    ),
  },
  {
    id: "agent-prism",
    label: "棱镜",
    src: svgPreset(
      "#7c3aed",
      "#2e1065",
      `<polygon points="64,22 102,88 26,88" fill="none" stroke="#e9d5ff" stroke-width="7" stroke-linejoin="round"/><polygon points="64,42 84,78 44,78" fill="#c084fc" opacity=".85"/><circle cx="64" cy="66" r="6" fill="#fff"/>`
    ),
  },
  {
    id: "agent-emerald",
    label: "翠脉",
    src: svgPreset(
      "#0d9488",
      "#064e3b",
      `<circle cx="64" cy="64" r="32" fill="none" stroke="#a7f3d0" stroke-width="6"/><path d="M40 66h12l7-18 10 34 7-16h12" fill="none" stroke="#ecfdf5" stroke-width="6" stroke-linecap="round" stroke-linejoin="round"/>`
    ),
  },
  {
    id: "agent-orbit",
    label: "轨道",
    src: svgPreset(
      "#0284c7",
      "#172554",
      `<ellipse cx="64" cy="64" rx="40" ry="16" transform="rotate(-28 64 64)" fill="none" stroke="#bae6fd" stroke-width="5"/><ellipse cx="64" cy="64" rx="40" ry="16" transform="rotate(28 64 64)" fill="none" stroke="#7dd3fc" stroke-width="5" opacity=".75"/><circle cx="64" cy="64" r="11" fill="#f0f9ff"/>`
    ),
  },
  {
    id: "agent-solar",
    label: "晨曜",
    src: svgPreset(
      "#ea580c",
      "#7c2d12",
      `<circle cx="64" cy="64" r="24" fill="#fef3c7"/><path d="M64 20v12M64 96v12M20 64h12M96 64h12M33 33l8.5 8.5M86.5 86.5L95 95M95 33l-8.5 8.5M41.5 86.5L33 95" stroke="#fde68a" stroke-width="6" stroke-linecap="round"/>`
    ),
  },
  {
    id: "agent-mono",
    label: "冷曜",
    src: svgPreset(
      "#334155",
      "#0b1120",
      `<rect x="30" y="30" width="68" height="68" rx="18" fill="#1e293b" stroke="#94a3b8" stroke-width="4"/><circle cx="51" cy="60" r="6" fill="#60a5fa"/><circle cx="77" cy="60" r="6" fill="#60a5fa"/><path d="M52 77c4 4 20 4 24 0" fill="none" stroke="#e2e8f0" stroke-width="5" stroke-linecap="round"/>`
    ),
  },
];

const firstChar = (displayName, role) => {
  if (role === "agent") return "✦";
  return (displayName || "我").trim().slice(0, 1).toUpperCase() || "我";
};

const roleTitle = (role) => (role === "user" ? "我的" : "助手");

function paintAvatarNode(el, role, displayName, { withHint = false } = {}) {
  const safeRole = role === "user" ? "user" : "agent";
  const name = displayName || (safeRole === "user" ? "我" : "xSgent");
  const url = avatars[safeRole];
  const content = url
    ? h("img.chat-avatar-img", { src: url, alt: name, draggable: false })
    : h("span.chat-avatar-fallback", {}, firstChar(name, safeRole));
  const hint = withHint ? h("span.chat-avatar-hint", { ariaHidden: "true" }, "编辑") : null;
  el.replaceChildren(content, ...(hint ? [hint] : []));
  el.classList.toggle("has-image", Boolean(url));
}

/** 实时同步页面上所有已挂载的显示名称、头像 fallback 字符与预览框，不重绘消息流。 */
export function syncIdentityNames({ userName, agentName } = {}) {
  const nextUser = typeof userName === "string" && userName.trim() ? userName.trim() : null;
  const nextAgent = typeof agentName === "string" && agentName.trim() ? agentName.trim() : null;
  if (state.meta) {
    if (nextUser) state.meta.userName = nextUser;
    if (nextAgent) state.meta.agentName = nextAgent;
  }
  if (nextUser) {
    for (const header of document.querySelectorAll("article.user > .msg-col > header")) {
      header.textContent = nextUser;
    }
  }
  if (nextAgent) {
    for (const header of document.querySelectorAll("article.assistant > .msg-col > header")) {
      header.textContent = nextAgent;
    }
  }
  for (const el of document.querySelectorAll(".chat-avatar[data-avatar-role], .avatar-preview-box[data-avatar-role]")) {
    const role = el.dataset.avatarRole === "user" ? "user" : "agent";
    const name = role === "user" ? nextUser : nextAgent;
    if (!name) continue;
    el.dataset.avatarName = name;
    if (el.classList.contains("chat-avatar")) {
      const tip = el.classList.contains("is-clickable")
        ? `点击设置${roleTitle(role)}头像、名称与角色设定`
        : name;
      el.title = tip;
      el.setAttribute("aria-label", tip);
    }
    paintAvatarNode(el, role, name, { withHint: el.classList.contains("is-clickable") });
  }
}

/** 获取当前已设置的头像地址映射（副本）。 */
export function getAvatars() {
  return { ...avatars };
}

/** 获取当前头像版本号，用于判断缓存 DOM 是否需要原地同步头像。 */
export function getAvatarVersion() {
  return avatarVersion;
}

/** 仅刷新指定容器内的头像节点（恢复缓存会话 DOM 时按需调用）。 */
export function syncAvatarsIn(root) {
  if (!root) return;
  for (const el of root.querySelectorAll(".chat-avatar[data-avatar-role]")) {
    const role = el.dataset.avatarRole === "user" ? "user" : "agent";
    const name = el.dataset.avatarName || (role === "user" ? "我" : "xSgent");
    paintAvatarNode(el, role, name, { withHint: el.classList.contains("is-clickable") });
  }
}

/** 更新头像映射并实时刷新页面上所有已挂载的头像与弹窗预览框，不重绘消息。 */
export function setAvatars(map) {
  let changed = false;
  if (map && typeof map === "object") {
    if ("user" in map) {
      const next = map.user || null;
      if (avatars.user !== next) { avatars.user = next; changed = true; }
    }
    if ("agent" in map) {
      const next = map.agent || null;
      if (avatars.agent !== next) { avatars.agent = next; changed = true; }
    }
  }
  if (changed) avatarVersion += 1;
  syncAvatarsIn(document);
  for (const box of document.querySelectorAll(".avatar-preview-box[data-avatar-role]")) {
    const role = box.dataset.avatarRole === "user" ? "user" : "agent";
    const name = box.dataset.avatarName || (role === "user" ? "我" : "xSgent");
    paintAvatarNode(box, role, name, { withHint: false });
  }
}

/** 构建消息旁可点击的圆角方形头像按钮（默认 36×36px）。 */
export function renderAvatarButton(role, displayName, { clickable = true } = {}) {
  const safeRole = role === "user" ? "user" : "agent";
  const name = displayName || (safeRole === "user" ? "我" : "xSgent");
  const title = clickable ? `点击设置${roleTitle(safeRole)}头像、名称与角色设定` : name;
  const btn = h("button.chat-avatar.role-" + safeRole + (clickable ? ".is-clickable" : ""), {
    type: "button",
    "data-avatar-role": safeRole,
    "data-avatar-name": name,
    title,
    ariaLabel: title,
    onclick: clickable
      ? (event) => {
          event.stopPropagation();
          openAvatarDialog(safeRole);
        }
      : undefined,
  });
  if (!clickable) btn.tabIndex = -1;
  paintAvatarNode(btn, safeRole, name, { withHint: clickable });
  return btn;
}

function loadImage(src) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("无法解码图片"));
    img.src = src;
  });
}

function readBlobAsDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("读取图片失败"));
    reader.readAsDataURL(blob);
  });
}

/** 将任意图片源居中裁剪为正方形并缩放到 ≤256×256 的 PNG/WebP data URI。 */
async function cropToSquareDataUrl(src, { targetSize = AVATAR_SIZE, preferWebp = false } = {}) {
  const img = await loadImage(src);
  const nw = img.naturalWidth || img.width || targetSize;
  const nh = img.naturalHeight || img.height || targetSize;
  const side = Math.max(1, Math.min(nw, nh));
  const sx = Math.max(0, (nw - side) / 2);
  const sy = Math.max(0, (nh - side) / 2);
  const out = Math.min(AVATAR_SIZE, Math.max(1, preferWebp ? Math.min(side, targetSize) : targetSize));
  const canvas = document.createElement("canvas");
  canvas.width = out;
  canvas.height = out;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("浏览器不支持图片裁剪");
  ctx.clearRect(0, 0, out, out);
  ctx.drawImage(img, sx, sy, side, side, 0, 0, out, out);
  if (preferWebp) {
    const webp = canvas.toDataURL("image/webp", 0.9);
    if (webp.startsWith("data:image/webp")) return webp;
  }
  return canvas.toDataURL("image/png");
}

async function processImageFile(file) {
  if (!file || (!file.type.startsWith("image/") && !/\.(png|jpe?g|webp|gif)$/i.test(file.name || ""))) {
    throw new Error("请选择 PNG、JPG、WebP 或 GIF 图片");
  }
  if (file.size > MAX_AVATAR_BYTES) throw new Error("图片大小不能超过 15 MB");
  const raw = await readBlobAsDataUrl(file);
  return cropToSquareDataUrl(raw, { targetSize: AVATAR_SIZE, preferWebp: true });
}

/** 打开统一的「身份与角色设定」弹窗：头像（即时保存）、显示名称与角色设定（点击保存设定生效）。 */
export function openAvatarDialog(initialRole = "user") {
  let role = initialRole === "agent" ? "agent" : "user";
  let busy = false;
  let savingIdentity = false;
  let loaded = false;

  const draft = {
    userName: state.meta?.userName || "我",
    agentName: state.meta?.agentName || "xSgent",
    userProfile: "",
    soul: "",
    userEnv: null,
    agentEnv: null,
    maxChars: 8000,
  };

  const tabs = h("div.avatar-tabs", { role: "tablist" });
  const previewBox = h("div.avatar-preview-box", {
    "data-avatar-role": role,
    "data-avatar-name": role === "user" ? draft.userName : draft.agentName,
  });
  const previewTitle = h("b.avatar-preview-title");
  const previewHint = h("span.dim.avatar-preview-sub");
  const uploadBtn = h("button.primary", { type: "button" }, icon("upload"), h("span", {}, "上传图片"));
  const resetBtn = h("button", { type: "button" }, icon("refresh"), h("span", {}, "恢复默认"));
  const presetGrid = h("div.avatar-preset-grid");
  const dropZone = h("div.avatar-dropzone", {},
    h("span.avatar-dropzone-icon", {}, icon("image")),
    h("div.avatar-dropzone-text", {},
      h("b", {}, "拖拽图片到此处，或按 Ctrl/Cmd+V 直接粘贴"),
      h("span.dim", {}, "自动居中裁剪为正方形 · ≤ 256×256 PNG/WebP")));
  const fileInput = h("input", {
    type: "file",
    accept: "image/png,image/jpeg,image/webp,image/gif",
    hidden: true,
    onchange: async () => {
      const file = fileInput.files?.[0];
      fileInput.value = "";
      if (file) await applyFile(file);
    },
  });

  const nameInput = h("input", {
    type: "text",
    placeholder: "输入显示名称…",
    maxLength: 40,
    oninput: () => {
      if (role === "user") draft.userName = nameInput.value;
      else draft.agentName = nameInput.value;
      updatePreviewIdentity();
    },
  });
  const envNote = h("span.identity-env-note", { hidden: true });
  const personaLabel = h("span");
  const charCount = h("span.identity-char-count");
  const personaArea = h("textarea", {
    rows: 5,
    placeholder: "加载中…",
    disabled: true,
    oninput: () => {
      if (role === "user") draft.userProfile = personaArea.value;
      else draft.soul = personaArea.value;
      updateCharCount();
    },
  });

  const saveBtn = h("button.primary", { type: "button", disabled: true }, "保存设定");
  const cancelBtn = h("button", { type: "button" }, "取消");

  uploadBtn.onclick = () => { if (!busy) fileInput.click(); };
  resetBtn.onclick = () => { if (!busy) clearRole(); };

  const currentName = () => (role === "user" ? draft.userName : draft.agentName).trim() || (role === "user" ? "我" : "xSgent");
  const currentPersona = () => (role === "user" ? draft.userProfile : draft.soul);

  const updatePreviewIdentity = () => {
    const name = currentName();
    previewBox.dataset.avatarRole = role;
    previewBox.dataset.avatarName = name;
    previewBox.className = `avatar-preview-box role-${role}`;
    paintAvatarNode(previewBox, role, name, { withHint: false });
    previewTitle.textContent = name;
    previewHint.textContent = avatars[role] ? "当前使用自定义头像" : "当前使用默认徽标";
  };

  const updateCharCount = () => {
    const len = currentPersona().length;
    const max = draft.maxChars || 8000;
    charCount.textContent = `${len} / ${max}`;
    charCount.classList.toggle("is-over", len > max);
  };

  const setBusy = (next) => {
    busy = next;
    uploadBtn.disabled = next;
    resetBtn.disabled = next || !avatars[role];
    saveBtn.disabled = next || savingIdentity || !loaded;
    for (const btn of presetGrid.querySelectorAll("button")) btn.disabled = next;
  };

  const saveDataUrl = async (dataUrl, label = "头像") => {
    if (busy) return;
    setBusy(true);
    try {
      const res = await attempt(api.call("avatar.set", { role, dataUrl }));
      if (res?.avatars) {
        setAvatars(res.avatars);
        toast(`已更新${roleTitle(role)}${label}`);
      }
    } finally {
      setBusy(false);
      syncView();
    }
  };

  const applyFile = async (file) => {
    if (busy) return;
    try {
      const dataUrl = await processImageFile(file);
      await saveDataUrl(dataUrl, "头像");
    } catch (error) {
      toast(error.message || "处理图片失败", "error");
    }
  };

  const clearRole = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const res = await attempt(api.call("avatar.clear", { role }));
      if (res?.avatars) {
        setAvatars(res.avatars);
        toast(`已恢复${roleTitle(role)}默认头像`);
      }
    } finally {
      setBusy(false);
      syncView();
    }
  };

  const applyPreset = async (preset) => {
    if (busy) return;
    try {
      const dataUrl = await cropToSquareDataUrl(preset.src, { targetSize: AVATAR_SIZE, preferWebp: false });
      await saveDataUrl(dataUrl, `预设「${preset.label}」`);
    } catch (error) {
      toast(error.message || "应用预设头像失败", "error");
    }
  };

  const saveIdentity = async () => {
    if (!loaded || savingIdentity || busy) return;
    savingIdentity = true;
    saveBtn.disabled = true;
    try {
      const res = await attempt(api.call("identity.save", {
        session: state.meta?.id ?? "",
        userName: draft.userName,
        agentName: draft.agentName,
        userProfile: draft.userProfile,
        soul: draft.soul,
      }));
      if (!res) return;
      syncIdentityNames(res);
      toast("已保存身份与角色设定（人设下一轮生效）");
      box.close();
    } finally {
      savingIdentity = false;
      saveBtn.disabled = !loaded || busy;
    }
  };

  const syncView = () => {
    tabs.replaceChildren(
      ...["user", "agent"].map((key) =>
        h("button.avatar-tab" + (key === role ? ".active" : ""), {
          type: "button",
          role: "tab",
          ariaSelected: String(key === role),
          onclick: () => {
            if (busy || role === key) return;
            role = key;
            syncView();
          },
        }, key === "user" ? "我的身份" : "助手身份"))
    );
    updatePreviewIdentity();
    resetBtn.disabled = busy || !avatars[role];

    const envKey = role === "user" ? draft.userEnv : draft.agentEnv;
    envNote.hidden = !envKey;
    envNote.textContent = envKey ? `当前被环境变量 ${envKey} 覆盖` : "";
    nameInput.value = role === "user" ? draft.userName : draft.agentName;
    nameInput.disabled = !loaded;
    nameInput.placeholder = loaded ? (role === "user" ? "例如：小明" : "例如：xSgent") : "加载中…";

    personaLabel.textContent = role === "user" ? "我的背景与偏好（USER.md）" : "助手角色设定（SOUL.md）";
    personaArea.value = currentPersona();
    personaArea.disabled = !loaded;
    personaArea.placeholder = loaded
      ? (role === "user"
        ? "例如：常用语言、项目背景、回复风格偏好（留空则不注入）…"
        : "例如：语气、回答方式、做事原则与边界（留空则使用默认）…")
      : "加载中…";
    saveBtn.disabled = !loaded || busy || savingIdentity;
    updateCharCount();

    const presets = role === "user" ? USER_PRESETS : AGENT_PRESETS;
    presetGrid.replaceChildren(
      ...presets.map((preset) =>
        h("button.avatar-preset", {
          type: "button",
          disabled: busy,
          title: `使用预设：${preset.label}`,
          ariaLabel: `使用预设 ${preset.label}`,
          onclick: () => applyPreset(preset),
        },
        h("img", { src: preset.src, alt: preset.label, draggable: false }),
        h("span", {}, preset.label)))
    );
  };

  const box = modal(
    "身份与角色设定",
    [
      tabs,
      h("div.avatar-preview-card", {},
        previewBox,
        h("div.avatar-preview-meta", {},
          previewTitle,
          previewHint,
          h("div.avatar-preview-actions", {}, uploadBtn, resetBtn))),
      dropZone,
      h("div.avatar-section-label", {}, "内置预设（点击即时生效）"),
      presetGrid,
      h("div.identity-fields", {},
        h("label", {},
          h("span.identity-label-row", {}, h("span", {}, "显示名称"), envNote),
          nameInput),
        h("label", {},
          h("span.identity-label-row", {}, personaLabel, charCount),
          personaArea),
        h("span.dim.identity-hint", {}, "保存后下一轮对话生效")),
      fileInput,
    ],
    { className: "avatar-dialog", dismiss: true, buttons: [cancelBtn, saveBtn] }
  );

  cancelBtn.onclick = () => box.leave();
  saveBtn.onclick = () => saveIdentity();
  box.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "s") {
      event.preventDefault();
      saveIdentity();
    }
  });

  box.addEventListener("paste", (event) => {
    const data = event.clipboardData;
    if (!data) return;
    let file = null;
    for (const item of data.items || []) {
      if (item.kind === "file" && item.type.startsWith("image/")) {
        file = item.getAsFile();
        if (file) break;
      }
    }
    if (!file) {
      for (const candidate of data.files || []) {
        if (candidate.type.startsWith("image/")) {
          file = candidate;
          break;
        }
      }
    }
    if (!file) return;
    event.preventDefault();
    applyFile(file);
  });

  dropZone.addEventListener("click", () => { if (!busy) fileInput.click(); });
  dropZone.addEventListener("dragover", (event) => {
    if ([...(event.dataTransfer?.types || [])].includes("Files")) {
      event.preventDefault();
      dropZone.classList.add("drag-over");
    }
  });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("drag-over"));
  dropZone.addEventListener("drop", (event) => {
    dropZone.classList.remove("drag-over");
    const file = [...(event.dataTransfer?.files || [])][0];
    if (!file) return;
    event.preventDefault();
    applyFile(file);
  });

  syncView();
  attempt(api.call("identity.load", { session: state.meta?.id ?? "" })).then((data) => {
    if (!data || !box.isConnected) return;
    draft.userName = data.userName ?? draft.userName;
    draft.agentName = data.agentName ?? draft.agentName;
    draft.userProfile = data.userProfile ?? "";
    draft.soul = data.soul ?? "";
    draft.userEnv = data.userEnv ?? null;
    draft.agentEnv = data.agentEnv ?? null;
    draft.maxChars = Number(data.maxChars) || 8000;
    loaded = true;
    syncView();
  });
  return box;
}
