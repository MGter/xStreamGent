// 对话身份与头像管理：支持用户与助手自定义头像（上传裁剪、粘贴、预设、恢复默认）、显示名称与角色设定（USER.md / SOUL.md）。
import { api, state } from "./api.js";
import { modal } from "./dialogs.js";
import { attempt, h, icon, toast } from "./util.js";

const avatars = { user: null, agent: null };
let avatarVersion = 0;
const MAX_AVATAR_BYTES = 15 * 1024 * 1024;
const AVATAR_SIZE = 256;

const defaults = { user: "/static/avatars/github/cyan.svg", agent: "/static/icon.svg" };
const presetGroups = [
  { name: "P5R系列", items: [
    { label: "红白面具", src: "/static/avatars/p5r/joker-mask.png" },
    { label: "黑猫面具", src: "/static/avatars/p5r/mona-cat.png" },
    { label: "闪电骷髅", src: "/static/avatars/p5r/skull-bolt.png" },
    { label: "白蓝妖狐", src: "/static/avatars/p5r/fox-kitsune.png" },
    { label: "黑客护目镜", src: "/static/avatars/p5r/oracle-goggles.png" },
    { label: "银翼铁面", src: "/static/avatars/p5r/queen-iron.png" },
  ] },
  { name: "AI娘系列", items: [
    { label: "DeepSeek", src: "/static/avatars/ai-girls/deepseek.png" },
    { label: "Claude", src: "/static/avatars/ai-girls/claude.png" },
    { label: "Gemini", src: "/static/avatars/ai-girls/gemini.png" },
    { label: "GLM", src: "/static/avatars/ai-girls/glm.png" },
    { label: "GPT", src: "/static/avatars/ai-girls/gpt.png" },
    { label: "Grok", src: "/static/avatars/ai-girls/grok.png" },
    { label: "Kimi", src: "/static/avatars/ai-girls/kimi.png" },
    { label: "Qwen", src: "/static/avatars/ai-girls/qwen.png" },
    { label: "Seed", src: "/static/avatars/ai-girls/seed.png" },
  ] },
  { name: "AI娘Q版系列", items: [
    { label: "DeepSeek Q版", src: "/static/avatars/ai-girls-q/deepseek.png" },
    { label: "Claude Q版", src: "/static/avatars/ai-girls-q/claude.png" },
    { label: "Gemini Q版", src: "/static/avatars/ai-girls-q/gemini.png" },
    { label: "GLM Q版", src: "/static/avatars/ai-girls-q/glm.png" },
    { label: "GPT Q版", src: "/static/avatars/ai-girls-q/gpt.png" },
    { label: "Grok Q版", src: "/static/avatars/ai-girls-q/grok.png" },
    { label: "Kimi Q版", src: "/static/avatars/ai-girls-q/kimi.png" },
    { label: "Qwen Q版", src: "/static/avatars/ai-girls-q/qwen.png" },
    { label: "豆龙", src: "/static/avatars/ai-girls-q/doulong.png" },
  ] },
  { name: "毛绒玩偶", items: [
    { label: "糯糯", src: "/static/avatars/plush/nuonuo.png" },
    { label: "菲比啾比", src: "/static/avatars/plush/phoebe.png" },
  ] },
  { name: "GITHUB系列", items: [
    { label: "极光青", src: "/static/avatars/github/cyan.svg" },
    { label: "星云靛", src: "/static/avatars/github/indigo.svg" },
    { label: "翡翠绿", src: "/static/avatars/github/emerald.svg" },
    { label: "琥珀橘", src: "/static/avatars/github/amber.svg" },
    { label: "暮色玫", src: "/static/avatars/github/rose.svg" },
    { label: "紫晶兰", src: "/static/avatars/github/violet.svg" },
  ] },
];

// 角色设定通用示例段落：点击插入正文（保留已有内容），示例值可按需改成自己的信息。
// agent: 助手角色设定 SOUL.md；user: 我的背景与偏好 USER.md。
const personaSamples = {
  user: [
    { label: "基础资料", heading: "## 基础资料", text:
      "## 基础资料\n- 称呼：小明\n- 职业：软件工程师\n- 所在城市：西安\n- 常用语言：简体中文" },
    { label: "回复偏好", heading: "## 回复偏好", text:
      "## 回复偏好\n- 先给结论，再给关键步骤\n- 表达简洁直接，少用客套话\n- 代码给完整可运行的片段" },
    { label: "工作背景", heading: "## 工作背景", text:
      "## 工作背景\n- 主要方向：后端开发 / 全栈\n- 技术栈：Python、TypeScript、Docker\n- 当前项目：xSgent" },
    { label: "沟通习惯", heading: "## 沟通习惯", text:
      "## 沟通习惯\n- 不确定的地方直接说明，不要猜\n- 有歧义时先给默认方案，再说明假设\n- 涉及删除、发布等操作前先向我确认" },
  ],
  agent: [
    { label: "回答风格", heading: "## 回答风格", text:
      "## 回答风格\n- 默认使用简体中文，语气自然、直接\n- 先给结论，再给必要细节\n- 少用客套话和感叹号" },
    { label: "做事原则", heading: "## 做事原则", text:
      "## 做事原则\n- 先读代码和上下文，再动手修改\n- 改动小而聚焦，不顺手重构无关部分\n- 不确定就查证；查不到就如实说明" },
    { label: "回答结构", heading: "## 回答结构", text:
      "## 回答结构\n- 复杂问题分点说明，步骤清晰\n- 给出可直接执行的命令或代码\n- 结尾简要说明验证结果与剩余风险" },
    { label: "边界", heading: "## 边界", text:
      "## 边界\n- 删除、发布、对外发送等不可逆操作前先确认\n- 不编造事实、文件内容或执行结果" },
  ],
};

/** 按整行精确匹配角色设定 Markdown 标题，兼容 CRLF 与行尾空白，避免子串误判。 */
export function hasPersonaHeading(text, heading) {
  const escaped = String(heading ?? "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  if (!escaped) return false;
  const normalized = String(text ?? "").replace(/\r\n?/g, "\n");
  return new RegExp(`^${escaped}[ \\t]*$`, "m").test(normalized);
}

const firstChar = (displayName, role) => {
  if (role === "agent") return "✦";
  return (displayName || "我").trim().slice(0, 1).toUpperCase() || "我";
};

const roleTitle = (role) => (role === "user" ? "我的" : "助手");

function paintAvatarNode(el, role, displayName, { withHint = false } = {}) {
  const safeRole = role === "user" ? "user" : "agent";
  const name = displayName || (safeRole === "user" ? "我" : "xSgent");
  const url = avatars[safeRole] || defaults[safeRole];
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

/** 获取当前显示的头像地址，未上传时使用内置插画。 */
export function getAvatars() {
  return { user: avatars.user || defaults.user, agent: avatars.agent || defaults.agent };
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
  const presetGrid = h("div.avatar-preset-groups");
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
      updatePersonaSampleChips();
    },
  });
  const personaSamplesBar = h("div.persona-samples");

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
    previewHint.textContent = avatars[role] ? "当前使用自定义头像" : "当前使用默认头像";
  };

  const updateCharCount = () => {
    const len = currentPersona().length;
    const max = draft.maxChars || 8000;
    charCount.textContent = `${len} / ${max}`;
    charCount.classList.toggle("is-over", len > max);
  };

  const updatePersonaSampleChips = () => {
    const samples = personaSamples[role] || [];
    const current = currentPersona();
    personaSamplesBar.replaceChildren(
      h("span.persona-samples-label", {}, "通用设定（点击插入示例段落，可按自己的情况修改）"),
      h("div.persona-sample-chips", { role: "group", ariaLabel: "通用设定示例" },
        ...samples.map((sample) => {
          const added = hasPersonaHeading(current, sample.heading);
          return h("button.persona-sample-chip" + (added ? ".is-added" : ""), {
            type: "button",
            disabled: !loaded || busy || savingIdentity,
            title: added ? `「${sample.label}」已在正文中` : `插入「${sample.label}」示例段落`,
            "aria-pressed": String(added),
            onclick: () => insertPersonaSample(sample),
          }, sample.label);
        })));
  };

  const insertPersonaSample = (sample) => {
    if (!loaded || busy || savingIdentity) return;
    const current = currentPersona();
    if (hasPersonaHeading(current, sample.heading)) {
      toast(`「${sample.label}」已在正文中`);
      return;
    }
    const merged = current.trim() ? `${current.replace(/\s+$/, "")}\n\n${sample.text}` : sample.text;
    const max = draft.maxChars || 8000;
    if (merged.length > max) {
      toast(`插入后超过 ${max} 字符上限，请先精简正文`, "error");
      return;
    }
    if (role === "user") draft.userProfile = merged;
    else draft.soul = merged;
    personaArea.value = merged;
    updateCharCount();
    updatePersonaSampleChips();
    personaArea.focus();
    personaArea.setSelectionRange(merged.length, merged.length);
  };

  const setBusy = (next) => {
    busy = next;
    uploadBtn.disabled = next;
    resetBtn.disabled = next || !avatars[role];
    saveBtn.disabled = next || savingIdentity || !loaded;
    for (const btn of presetGrid.querySelectorAll("button")) btn.disabled = next;
    for (const btn of personaSamplesBar.querySelectorAll("button")) btn.disabled = next || !loaded || savingIdentity;
  };

  const saveAvatar = async (prepare, label = "头像") => {
    if (busy) return;
    setBusy(true);
    try {
      const dataUrl = await prepare();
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
      await saveAvatar(() => processImageFile(file));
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
      if (preset.src === defaults[role]) {
        if (avatars[role]) await clearRole();
        return;
      }
      await saveAvatar(
        () => cropToSquareDataUrl(preset.src, { targetSize: AVATAR_SIZE, preferWebp: false }),
        `预设「${preset.label}」`
      );
    } catch (error) {
      toast(error.message || "应用预设头像失败", "error");
    }
  };

  const saveIdentity = async () => {
    if (!loaded || savingIdentity || busy) return;
    savingIdentity = true;
    saveBtn.disabled = true;
    updatePersonaSampleChips();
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
      updatePersonaSampleChips();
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
        ? "例如：常用语言、项目背景、回复风格偏好（留空则不注入）…也可以点下方通用设定快速填入"
        : "例如：语气、回答方式、做事原则与边界（留空则使用默认）…也可以点下方通用设定快速填入")
      : "加载中…";
    saveBtn.disabled = !loaded || busy || savingIdentity;
    updateCharCount();
    updatePersonaSampleChips();

    presetGrid.replaceChildren(...presetGroups.flatMap(({ name, items }) => [
      h("div.avatar-section-label", {}, name),
      h("div.avatar-preset-grid", { role: "group", ariaLabel: name },
        ...items.map((preset) => h("button.avatar-preset", {
          type: "button",
          disabled: busy,
          title: `使用预设：${name} · ${preset.label}`,
          ariaLabel: `使用预设 ${name} ${preset.label}`,
          onclick: () => applyPreset(preset),
        },
        h("img", { src: preset.src, alt: "", draggable: false }),
        h("span", {}, preset.label)))),
    ]));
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
        personaSamplesBar,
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
