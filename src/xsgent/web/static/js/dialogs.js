// 弹窗：审批、设置、快捷键帮助、远程连接、选目录、改名与确认。
import { api, state } from "./api.js";
import { $, attempt, diffView, h, highlight, isFunctionKey, keyLabel, keyName, toast } from "./util.js";

/** 打开一个模态框；返回 dialog 元素，关闭时自动移除并调用 onclose(returnValue)。 */
export function modal(title, body, { className = "", buttons = [], onclose } = {}) {
  const box = h("dialog" + (className && "." + className), {},
    h("header", {}, h("b", {}, title), h("span.spacer"), h("button", { type: "button", ariaLabel: "关闭", onclick: () => box.close() }, "✕")),
    h("div.dialog-body", {}, ...body), buttons.length ? h("footer", {}, ...buttons) : null);
  box.addEventListener("close", () => { box.remove(); onclose?.(box.returnValue); });
  document.body.append(box);
  box.showModal();
  return box;
}

const button = (label, onclick, className = "") => h("button", { type: "button", onclick, className }, label);

export function promptText(title, value) {
  return new Promise((resolve) => {
    const input = h("input", { value, ariaLabel: title });
    const form = h("form", { onsubmit: (event) => { event.preventDefault(); box.close(input.value.trim()); } }, input);
    const box = modal(title, [form], { buttons: [button("取消", () => box.close("")), button("保存", () => form.requestSubmit(), "primary")], onclose: resolve });
    input.select();
  });
}

export function confirmBox(text, action) {
  return new Promise((resolve) => {
    const box = modal("请确认", [h("p", {}, text)], {
      buttons: [button("取消", () => box.close("")), button(action, () => box.close("yes"), "danger")],
      onclose: (value) => resolve(value === "yes"),
    });
  });
}

/** 逐级浏览目录并选定一个；取消返回空串。browse(path) → {path, parent, folders}。 */
export function chooseFolder(title, start, browse) {
  return new Promise((resolve) => {
    let current = "";
    const input = h("input", { ariaLabel: "目录路径" });
    const list = h("div.list.folder-list");
    const open = async (path) => {
      const result = await attempt(browse(path));
      if (!result) return;
      current = input.value = result.path;
      const entry = (label, target) => h("button.row.file.folder", { type: "button", onclick: () => open(target) }, label);
      list.replaceChildren(result.parent !== result.path ? entry("../", result.parent) : "",
        ...result.folders.map((name) => entry(name + "/", `${result.path.replace(/\/$/, "")}/${name}`)));
    };
    const form = h("form", { onsubmit: (event) => { event.preventDefault(); open(input.value.trim()); } }, input);
    const box = modal(title, [form, h("p.dim", {}, "点目录进入；也可以直接输入路径后回车"), list], {
      buttons: [button("取消", () => box.close("")), button("使用此目录", () => current && box.close(current), "primary")],
      onclose: resolve,
    });
    open(start);
  });
}

// ---- 审批 -----------------------------------------------------------------------

let approvals = [];
let approvalBox = null;

export function setApprovals(list) {
  approvals = [...list];
  if (approvalBox && approvalBox.dataset.id !== approvals[0]?.id) closeApproval();
  nextApproval();
}

export function addApproval(approval) {
  approvals.push(approval);
  nextApproval();
}

export function removeApproval(id) {
  approvals = approvals.filter((item) => item.id !== id);
  if (approvalBox?.dataset.id === id) closeApproval();
  nextApproval();
}

function closeApproval() {
  const box = approvalBox;
  approvalBox = null;
  box.dataset.done = "1"; // 服务端已撤下：关闭时不要再回一次“拒绝”
  box.close();
}

function nextApproval() {
  const item = approvals[0];
  if (approvalBox || !item) return;
  const session = state.meta.id;
  const row = (label, value, className = "") => value ? [h("dt", {}, label), h("dd", { className }, value)] : [];
  const change = item.change && [
    h("p", {}, h("b", {}, item.change.newFile ? "新增文件 " : "修改文件 "), h("span.add", {}, `+${item.change.added}`), " ", h("span.del", {}, `-${item.change.removed}`)),
    item.change.lines.length ? diffView(item.change.lines.join("\n")) : null,
    item.change.truncated ? h("p.dim", {}, "…（只显示开头，完整内容见上方参数）") : null,
  ];
  const reject = button("拒绝 (n)", () => box.close("reject"), "danger");
  const box = modal("⚠ 需要审批", [
    h("dl", {}, row("工具", item.tool, "blue"), row("来自", item.agent), row("申请升权到", item.mode, "error"),
      row(item.mode ? "理由" : "说明", item.reason), row("始终允许时", item.rule && `本会话内记住「${item.rule}」`)),
    item.arguments ? h("pre.hljs", { innerHTML: highlight(item.arguments, "json") }) : null,
    ...(change ?? []),
  ], {
    className: "approval",
    buttons: [h("span.dim", {}, "Esc / 关闭 = 拒绝"), h("span.spacer"), button("允许一次 (y)", () => box.close("once")),
      item.rule ? button("本会话始终允许 (a)", () => box.close("session")) : null, reject].filter(Boolean),
    onclose: (outcome) => {
      if (box.dataset.done) return;
      approvalBox = null;
      approvals = approvals.filter((other) => other !== item);
      attempt(api.call("approve", { session, approval: item.id, outcome: outcome || "reject" }));
      nextApproval();
    },
  });
  approvalBox = box;
  box.dataset.id = item.id;
  // 正在打字时弹出来的审批不能被按键误触：先等一下再接受快捷键
  const shownAt = performance.now();
  box.addEventListener("keydown", (event) => {
    if (event.ctrlKey || event.altKey || event.metaKey) return;
    if (performance.now() - shownAt < 400) return event.preventDefault();
    const outcome = { y: "once", n: "reject", a: item.rule ? "session" : undefined }[event.key];
    if (outcome) { event.preventDefault(); box.close(outcome); }
  });
  reject.focus();
}

// ---- 帮助 -----------------------------------------------------------------------

export function helpDialog() {
  const table = (rows) => h("table", {}, ...rows.map(([key, text]) => h("tr", {}, h("th", {}, key), h("td", {}, text))));
  return modal("快捷键与命令速查", [
    h("h3", {}, "键盘与交互"),
    table([["Enter / Shift+Enter", "发送 / 换行"],
      ...state.hello.actions.map((action) => [keyLabel(state.keys[action.id]), action.description]),
      ["Tab", "补全斜杠命令；输入框为空时填入下一问建议"], ["↑ / ↓", "选择候选，或浏览输入历史"],
      ["Ctrl+C", "没有选中文字时中断当前回合"], ["终端内", "除 F 键外都交给终端；Ctrl+Shift+C / V 复制粘贴"]]),
    h("h3", {}, "斜杠命令"),
    table(state.hello.commands.map((command) => [`${command.name} ${command.usage}`, command.description])),
  ], { className: "wide help" });
}

// ---- 远程工作区 -------------------------------------------------------------------

let progress = null;
export const showProgress = (text) => { if (progress) progress.textContent = text; };

/** 连接表单；成功时返回会话快照，取消返回 null。reconnect = {session, remote, cwd} 时重新打开远端会话。 */
export function remoteDialog(form, reconnect) {
  return new Promise((resolve) => {
    let result = null;
    let closed = false;
    const field = (name, label, placeholder, type = "text") => {
      const input = h("input", { name, type, placeholder, value: form?.[name] ?? "", autocomplete: "off" });
      return h("label", {}, h("span", {}, label), input);
    };
    const note = h("p.dim.prewrap");
    const submit = h("button.primary", { type: "submit" }, "连接");
    const fields = reconnect
      ? [h("p", {}, `${reconnect.remote} ${reconnect.cwd}`), field("password", "密码", "可选；留空则用 SSH 密钥", "password")]
      : [field("host", "主机 / IP", "10.0.0.5"), field("user", "账号", "登录用户名"),
        field("password", "密码", "可选；留空则用 SSH 密钥", "password"),
        field("port", "端口", "可选；默认 22 或 ~/.ssh/config"), field("path", "工作区", "可选；留空则连上后再选")];
    const connect = async () => {
      submit.disabled = true;
      progress = note;
      note.className = "dim prewrap";
      note.textContent = "正在连接…";
      const values = Object.fromEntries(new FormData(formNode));
      try {
        result = await api.call("remote.connect", { ...values, session: reconnect?.session ?? "" });
        if (result.pick) {
          const { pick } = result;
          result = null;
          if (closed) return void api.call("remote.cancel").catch(() => {});
          result = await pickRemote(pick.path) ?? null;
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

/** 在已连接的远端上选目录并切过去；取消时丢弃尚未启用的连接。 */
export async function pickRemote(start) {
  const path = await chooseFolder("选择远端工作区", start, (folder) => api.call("remote.browse", { path: folder }));
  if (path) return attempt(api.call("remote.choose", { path }));
  await attempt(api.call("remote.cancel"));
  return undefined;
}

// ---- 设置 -----------------------------------------------------------------------

export async function settingsDialog() {
  const data = await attempt(api.call("settings.get"));
  if (!data) return;
  const text = (key, label, props = {}) => {
    const input = h(props.rows ? "textarea" : "input", { value: data[key], oninput: () => { data[key] = input.value; }, ...props });
    return h("label", {}, h("span", {}, label), input);
  };
  const flag = (target, key, label) => {
    const input = h("input", { type: "checkbox", checked: target[key], onchange: () => { target[key] = input.checked; } });
    return h("label.check", {}, input, h("span", {}, label));
  };
  const models = h("datalist", { id: "model-list" });
  const fillModels = (names) => models.replaceChildren(...names.map((value) => h("option", { value })));
  fillModels(data.models);
  const modelField = (key, label, placeholder = "") => {
    const field = text(key, label, { placeholder });
    $("input", field).setAttribute("list", "model-list");
    return field;
  };
  const refresh = async (event) => {
    event.target.disabled = true;
    const names = await attempt(api.call("settings.models", { baseUrl: data.baseUrl, proxy: data.proxy }));
    event.target.disabled = false;
    if (names) { fillModels(names); toast(`${names.length} 个可选模型`); }
  };

  const tabs = {
    模型与网络: () => [
      data.override ? h("p.warning", {}, `本会话指定了 ${data.override}，/model default 可跟随默认值`) : null,
      modelField("model", "默认模型"), h("div", {}, button("↻ 刷新模型列表", refresh)),
      text("baseUrl", "API Base URL（请求会携带当前 API Key，请只填可信地址）"),
      text("proxy", "HTTP(S) 代理（留空使用系统代理）", { placeholder: "http://127.0.0.1:7890" }),
      modelField("judgeModel", "目标评估模型（留空跟随主模型）")],
    对话: () => [flag(data, "suggestNext", "下一问建议：每次回答后额外请求一次模型，给出 3-5 个可能的后续提问（会多消耗少量 Token）")],
    身份: () => [text("userName", "你的名字"), text("agentName", "助手名字"),
      text("soul", "SOUL.md · 助手的人设、语气与习惯", { rows: 8 }), text("userProfile", "USER.md · 关于你的信息与偏好", { rows: 8 }),
      h("p.dim", {}, "两份 Markdown 每轮注入系统提示词，留空即不设置。")],
    快捷键: () => keyEditor(data),
    专家: () => listEditor(data.experts, {
      label: (item) => `${item.pinned ? "★" : "·"} ${item.title || item.name}`,
      create: () => {
        let index = 1;
        while (data.experts.some((item) => item.name === `expert-${index}`)) index++;
        return { name: `expert-${index}`, title: "新专家", description: "", persona: "", skills: [], tools: "all", model: null, isolation: "none", pinned: true };
      },
      fields: [["name", "名字（subagent 的 role 参数，小写字母/数字/-）"], ["title", "显示名"], ["description", "什么时候找它（一句话，进主代理提示词）"],
        ["persona", "角色设定", { rows: 5 }], ["skills", "默认 skill（逗号分隔）", { list: true }],
        ["tools", "工具范围", { options: { all: "全部工具", read_only: "只读工具" } }],
        ["isolation", "隔离方式", { options: { none: "共享工作区", worktree: "独立 worktree" } }],
        ["model", "模型（留空继承父代理）", { nullable: true }], ["pinned", "常驻：列进主代理提示词，/swarm 优先使用", { flag: true }]],
    }),
    Skills: () => [...data.skills.map((skill) => {
      const row = flag(skill, "enabled", "");
      $("span", row).append(h("b", {}, skill.name), h("span.dim", {}, ` [${skill.source}] `), skill.description);
      return row;
    }), h("p.dim.prewrap", {}, `新增 skill：在下列目录建 SKILL.md，同名时后者覆盖前者\n${data.skillDirs.join("\n")}`)],
    Hooks: () => [...listEditor(data.hooks, {
      label: (item) => `${item.enabled ? "●" : "○"} ${item.name} · ${item.event}`,
      create: () => ({ name: `hook-${data.hooks.length + 1}`, event: "pre_tool", matcher: "*", command: "", timeout: 30, enabled: true }),
      fields: [["name", "名字"], ["event", "事件", { options: data.hookEvents }], ["matcher", "工具匹配（通配符：run_command、mcp__*、*）"],
        ["command", "命令（stdin 收到 JSON；退出码 2 = 拦截/要求继续）"], ["timeout", "超时（秒）", { number: true }], ["enabled", "启用", { flag: true }]],
    }), h("p.dim", {}, "钩子只读用户级配置（~/.xsgent/hooks.json），不会执行仓库里自带的钩子。")],
  };
  const body = h("div.settings-body");
  const bar = h("div.tabs");
  const select = (name) => {
    bar.replaceChildren(...Object.keys(tabs).map((key) => button(key, () => select(key), key === name ? "active" : "")));
    body.replaceChildren(...tabs[name]().filter(Boolean));
  };
  select("模型与网络");
  const save = async () => {
    const disabledSkills = data.skills.filter((skill) => !skill.enabled).map((skill) => skill.name);
    if (!await attempt(api.call("settings.save", { ...data, disabledSkills }))) return;
    box.close();
    toast("设置已保存，下次请求生效");
  };
  const box = modal("设置", [bar, body, models], { className: "wide settings", buttons: [button("取消", () => box.close()), button("保存", save, "primary")] });
  box.addEventListener("keydown", (event) => {
    if (event.ctrlKey && event.key === "s") { event.preventDefault(); save(); }
  });
  return box;
}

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
      if (key !== "shift+tab" && !isFunctionKey(key) && !/^(ctrl|alt|meta)\+/.test(key)) return toast("请用 F 键或 Ctrl / Alt 组合键", "warning");
      data.keys[action.id] = key;
      stop();
    };
    return h("div.key-row", {}, h("b", {}, action.label), h("span.dim", {}, action.description), record);
  });
  const reset = button("恢复默认键位", () => { data.keys = { ...data.defaultKeys }; reset.parentElement.replaceChildren(...keyEditor(data)); });
  return [...rows, h("p.dim", {}, "与 TUI 共用一份键位；部分 Ctrl 组合键（如 Ctrl+T、Ctrl+W）会被浏览器占用。"), reset];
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
    let input;
    if (options.options) {
      input = h("select", { onchange: () => set(input.value) }, ...Object.entries(options.options).map(([value, text]) => h("option", { value }, text)));
      input.value = item[key];
    } else {
      input = h(options.rows ? "textarea" : "input", {
        value: options.list ? item[key].join(", ") : item[key] ?? "", rows: options.rows, type: options.number ? "number" : undefined,
        oninput: () => set(options.list ? input.value.split(",").map((part) => part.trim()).filter(Boolean)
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

