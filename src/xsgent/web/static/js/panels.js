// 侧边面板：会话列表、目录（浏览、搜索、预览、编辑、上传下载）、Git、子代理。
// 这几个面板各只有一个，内容跟随“当前对话面板”（最近操作过的那个）的会话与工作区。
import { api, callHere, state } from "./api.js";
import { itemNode } from "./chat.js";
import { chooseFolder, confirmBox, modal, promptText } from "./dialogs.js";
import { $, attempt, codeView, diffView, h, markdown, store, toast } from "./util.js";

let hooks = {}; // app.js 提供：openSession(id)、newSession(cwd)、openSessions() → 各对话面板正看着的会话 id 集合
export function initPanels(options) {
  hooks = options;
}

const panel = (label) => h("section.panel", { tabIndex: -1, ariaLabel: label });
export const sessionsPanel = panel("会话");
export const filesPanel = panel("目录");
export const gitPanel = panel("Git");
export const agentsPanel = panel("子代理");

const button = (label, onclick, props = {}) => h("button", { type: "button", onclick, ...props }, label);

// ---- 会话 -----------------------------------------------------------------------

const sessionView = { archived: false, sort: store("session-sort") ?? "time", filter: "" };
let sessionRows = [];
let collapsed = null;
const sessionList = h("div.list");
const sessionFilter = h("input", {
  type: "search", placeholder: "筛选会话", ariaLabel: "筛选会话",
  oninput: () => { sessionView.filter = sessionFilter.value.trim().toLowerCase(); drawSessions(); },
});
const archiveToggle = button("", () => { sessionView.archived = !sessionView.archived; drawSessions(); });
const sortToggle = button("", () => {
  sessionView.sort = store("session-sort", sessionView.sort === "time" ? "workspace" : "time");
  drawSessions();
});
sessionsPanel.append(
  h("header", {}, button("＋ 新建", () => newSession(""), { className: "primary" }), button("选目录…", newSessionIn), h("span.spacer"), sortToggle, archiveToggle),
  sessionFilter, sessionList);

const newSession = (cwd) => hooks.newSession(cwd);

async function newSessionIn() {
  const start = state.meta?.remote ? state.hello.root : state.meta?.root ?? "";
  const path = await chooseFolder("在哪个目录新建会话（本机）", start, (folder) => api.call("folders", { path: folder }),
    (parent, name) => api.call("folders.create", { parent, name }));
  if (path) newSession(path);
}

export async function refreshSessions() {
  const rows = await api.call("sessions.list").catch(() => null);
  if (!rows) return;
  sessionRows = rows;
  drawSessions();
}

function sessionRow(row) {
  const rename = async () => {
    const title = await promptText("重命名会话", row.title);
    if (title) await attempt(api.call("session.rename", { session: row.id, title }));
  };
  const archive = () => attempt(api.call("session.archive", { session: row.id, archived: !row.archived }));
  const stamp = new Date(row.updated * 1000).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  const where = row.id === state.meta?.id ? ".current" : hooks.openSessions().has(row.id) ? ".open" : "";
  return h("div.row" + where, {},
    h("button.main", { type: "button", onclick: () => hooks.openSession(row.id) },
      h("span.title", {}, row.remote ? h("span.blue", {}, "[remote] ") : null, row.title),
      row.badge ? h("span.badge." + row.badge.kind, {}, row.badge.text) : null,
      h("span.dim.sub", {}, stamp + (sessionView.sort === "time" ? ` · ${row.remote ? row.remote + ":" : ""}${row.place}` : ""))),
    h("span.actions", {}, button("改名", rename), button(row.archived ? "恢复" : "归档", archive)));
}

function drawSessions() {
  collapsed ??= new Set(state.hello.collapsed);
  archiveToggle.textContent = sessionView.archived ? "看活动" : "看归档";
  sortToggle.textContent = sessionView.sort === "time" ? "按时间" : "按工作区";
  const rows = sessionRows.filter((row) => row.archived === sessionView.archived &&
    `${row.title} ${row.workspace}`.toLowerCase().includes(sessionView.filter));
  if (sessionView.sort === "time") {
    sessionList.replaceChildren(...rows.map(sessionRow));
  } else {
    const groups = Map.groupBy ? Map.groupBy(rows, (row) => row.workspace) : rows.reduce((map, row) => map.set(row.workspace, [...(map.get(row.workspace) ?? []), row]), new Map());
    sessionList.replaceChildren(...[...groups].sort(([a], [b]) => a.localeCompare(b)).flatMap(([workspace, members]) => {
      const closed = collapsed.has(workspace);
      const toggle = () => {
        closed ? collapsed.delete(workspace) : collapsed.add(workspace);
        attempt(api.call("workspaces.collapse", { workspace, collapsed: !closed }));
        drawSessions();
      };
      const { remote, place } = members[0];
      return [h("button.group", { type: "button", onclick: toggle, title: workspace }, `${closed ? "▸" : "▾"} ${remote ? `${remote}:` : ""}${place}${closed ? ` (${members.length})` : ""}`),
        ...(closed ? [] : members.map(sessionRow))];
    }));
  }
  if (!rows.length) sessionList.append(h("p.dim.empty", {}, sessionView.archived ? "没有已归档的会话" : "没有匹配的会话"));
}

// ---- 目录 -----------------------------------------------------------------------

const files = { path: "", preview: null };
const filesHead = h("header");
const filesBody = h("div.list");
const fileSearch = h("input", { type: "search", ariaLabel: "搜索文件", oninput: () => scheduleSearch() });
const fullText = h("input", { type: "checkbox", onchange: () => scheduleSearch() });
const searchBar = h("div.search", {}, fileSearch, h("label", {}, fullText, "全文"));
const uploader = h("input", { type: "file", multiple: true, hidden: true, onchange: () => { upload([...uploader.files]); uploader.value = ""; } });
filesPanel.append(filesHead, searchBar, filesBody, uploader);

const join = (folder, name) => (folder ? `${folder}/${name}` : name);
const parentOf = (path) => path.split("/").slice(0, -1).join("/");

function crumbs(path) {
  const parts = path ? path.split("/") : [];
  return h("span.crumbs", {}, button("⌂", () => openFolder("")),
    ...parts.map((part, index) => button(part, () => openFolder(parts.slice(0, index + 1).join("/")))));
}

export async function openFolder(path) {
  if (!state.meta) return;
  const session = state.meta.id;
  const result = await attempt(callHere("files.list", { path }));
  if (!result || session !== state.meta.id) return;
  Object.assign(files, { path: result.path, preview: null });
  fileSearch.value = "";
  fileSearch.placeholder = "搜索：空格=多条件，!词=排除";
  searchBar.hidden = false;
  filesHead.replaceChildren(crumbs(result.path), h("span.spacer"),
    state.meta.remote ? "" : button("上传", () => uploader.click()), button("刷新", () => openFolder(files.path)));
  const rows = result.entries.map((entry) => fileRow(entry.path, entry.name + (entry.folder ? "/" : ""), entry.folder));
  if (result.path) rows.unshift(fileRow(parentOf(result.path), "../", true));
  filesBody.replaceChildren(...(rows.length ? rows : [h("p.dim.empty", {}, "空目录")]));
}

const fileRow = (path, label, folder, note = "") =>
  h("button.row.file" + (folder ? ".folder" : ""), { type: "button", onclick: () => (folder ? openFolder(path) : openFile(path)) },
    note ? h("span.dim", {}, note + " ") : null, label);

let searchTimer = 0;
let searchRound = 0;
function scheduleSearch() {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(async () => {
    const query = fileSearch.value.trim();
    const round = ++searchRound;
    if (!query) return openFolder(files.path);
    const found = await attempt(callHere("files.search", { query, path: files.path, text: fullText.checked }));
    if (!found || round !== searchRound) return; // 结果已过时
    filesBody.replaceChildren(found.problem ? h("p.warning", {}, found.problem) : "",
      ...found.results.map((hit) => fileRow(hit.path, hit.path, hit.folder, `[${hit.kind}]`)),
      found.results.length || found.problem ? "" : h("p.dim.empty", {}, "没有找到"));
  }, 200);
}

const downloadUrl = (path) => `/api/download?${new URLSearchParams({ session: state.meta.id, path })}`;

export async function openFile(path) {
  const file = await attempt(callHere("files.read", { path }));
  if (file) showFile(file);
}

function showFile(file, raw = false) {
  const { path, kind, text } = file;
  files.preview = path;
  searchBar.hidden = true;
  filesHead.replaceChildren(button("← 返回", () => openFolder(parentOf(path))), h("b.path", { title: path }, path), h("span.spacer"),
    kind === "markdown" ? button(raw ? "排版" : "源码", () => showFile(file, !raw)) : "",
    file.editable ? button("编辑", () => editFile(file)) : "",
    h("a.button", { href: downloadUrl(path), download: "" }, "下载"), button("刷新", () => openFile(path)));
  const body = kind === "message" ? h("p.dim.empty", {}, text)
    : kind === "markdown" && !raw ? h("div.markdown.document", { innerHTML: markdown(text) })
    : text ? codeView(text, path) : h("p.dim.empty", {}, "空文件");
  filesBody.replaceChildren(file.truncated ? h("p.warning", {}, "文件较大，只显示开头 1 MB；完整内容请下载") : "", body);
}

function editFile(file) {
  const area = h("textarea.editor", { value: file.text, spellcheck: false, ariaLabel: `编辑 ${file.path}` });
  const save = async () => {
    const saved = await attempt(callHere("files.write", { path: file.path, text: area.value, stamp: file.stamp }));
    if (!saved) return;
    toast("已保存");
    showFile(saved);
    refreshGit();
  };
  const cancel = async () => {
    if (area.value === file.text || await confirmBox("放弃未保存的修改？", "放弃")) showFile(file);
  };
  area.onkeydown = (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "s") { event.preventDefault(); save(); }
    if (event.key === "Tab" && !event.shiftKey) { event.preventDefault(); area.setRangeText("\t", area.selectionStart, area.selectionEnd, "end"); }
  };
  filesHead.replaceChildren(h("b.path", {}, `编辑 ${file.path}`), h("span.spacer"), button("取消", cancel), button("保存 Ctrl+S", save, { className: "primary" }));
  filesBody.replaceChildren(area);
  area.focus();
  area.setSelectionRange(0, 0);
}

async function upload(list) {
  const folder = files.path;
  for (const file of list) {
    const send = (overwrite) => fetch(`/api/upload?${new URLSearchParams({ session: state.meta.id, path: folder, name: file.name, overwrite })}`, { method: "POST", body: file });
    try {
      let response = await send("");
      if (response.status === 409) {
        if (!await confirmBox(`${join(folder, file.name)} 已存在，要覆盖吗？`, "覆盖")) continue;
        response = await send("1");
      }
      if (!response.ok) throw new Error((await response.json()).error);
      toast(`已上传 ${file.name}`);
    } catch (error) {
      toast(`上传 ${file.name} 失败：${error.message}`, "error");
    }
  }
  openFolder(folder);
}
filesPanel.addEventListener("dragover", (event) => { if (event.dataTransfer.types.includes("Files")) event.preventDefault(); });
filesPanel.addEventListener("drop", (event) => {
  if (!event.dataTransfer.files.length) return;
  event.preventDefault();
  if (state.meta.remote) toast("远程工作区暂不支持上传，请用 scp", "warning");
  else upload([...event.dataTransfer.files]);
});

// ---- Git ------------------------------------------------------------------------

const git = { tab: "changes" };
const gitHead = h("header");
const gitBody = h("div.list");
gitPanel.append(gitHead, gitBody);

export async function refreshGit() {
  if (!gitPanel.offsetParent || !state.meta) return;
  const tab = git.tab;
  const session = state.meta.id;
  const tabs = [["changes", "未暂存"], ["staged", "已暂存"], ["history", "历史"]].map(([id, label]) =>
    button(label, () => { git.tab = id; refreshGit(); }, { className: id === tab ? "active" : "" }));
  const draw = (branch, ...rows) => {
    gitHead.replaceChildren(...tabs, h("span.dim.path", {}, branch), h("span.spacer"), button("刷新", refreshGit));
    gitBody.replaceChildren(...rows);
  };
  try {
    if (tab === "history") {
      const log = await callHere("git.log");
      if (git.tab !== tab || session !== state.meta.id) return;
      draw("", ...log.map((row) => h("button.row.commit", { type: "button", disabled: !row.sha, onclick: () => showDiff({ commit: row.sha }, `提交 ${row.sha}`) },
        h("span.graph", {}, row.graph), h("span.sha", {}, row.sha), row.refs ? h("span.refs", {}, ` (${row.refs})`) : null, " " + row.subject)));
    } else {
      const staged = tab === "staged";
      const { branch, changes } = await callHere("git.status", { staged });
      if (git.tab !== tab || session !== state.meta.id) return;
      draw(branch, ...(changes.length ? changes.map(({ path, status }) =>
        h("button.row.file", { type: "button", onclick: () => (status === "?" ? previewUntracked(path) : showDiff({ path, staged }, path)) },
          h("span.git-status", { "data-status": status }, status + " "), path)) : [h("p.dim.empty", {}, "无变更")]));
    }
  } catch (error) {
    if (session === state.meta.id) draw("", h("p.dim.empty", {}, error.message));
  }
}

function gitPreview(title, node, note) {
  gitHead.replaceChildren(button("← 返回", refreshGit), h("b.path", { title }, title));
  gitBody.replaceChildren(note ? h("p.warning", {}, note) : "", node);
}

async function showDiff(args, title) {
  const diff = await attempt(callHere("git.diff", args));
  if (diff) gitPreview(title, diffView(diff.text), diff.truncated ? "内容较长，已截断" : "");
}

async function previewUntracked(path) {
  const file = await attempt(callHere("files.read", { path }));
  if (file) gitPreview(`${path}（未跟踪）`, file.kind === "message" ? h("p.dim", {}, file.text) : codeView(file.text, path));
}

// ---- 子代理 ---------------------------------------------------------------------

export function showSubagents(rows) {
  const running = rows.filter((row) => row.status === "running").length;
  agentsPanel.replaceChildren(
    h("header", {}, h("b", {}, `子代理 · ${running} 运行中 / 共 ${rows.length}`)),
    h("div.list", {}, ...(rows.length ? rows.map((row) =>
      h("button.row.agent", { type: "button", onclick: () => openSubagent(row.id) },
        h("span.agent-state." + row.status, {}, `● ${row.state}`), h("b", {}, " " + row.label),
        h("div", {}, row.description),
        h("div.dim", {}, [row.model, row.tokens && `${row.tokens} tokens`].filter(Boolean).join(" · ")),
        row.error ? h("div.error", {}, row.error) : null)) : [h("p.dim.empty", {}, "当前会话暂无子代理任务")])));
}

/** 子代理内部调用：运行中每半秒取一次，有变化才重画。 */
async function openSubagent(child) {
  const session = state.meta.id;
  const header = h("p.dim");
  const log = h("div.child-log");
  const box = modal("子代理内部调用", [header, log], { className: "wide" });
  let seen = "";
  while (box.open) {
    const result = await api.call("subagent", { session, child, seen }).catch((error) => ({ failed: error.message }));
    if (result.failed) header.textContent = result.failed;
    if (result.items) {
      const stick = !seen || log.scrollHeight - log.scrollTop - log.clientHeight < 60;
      seen = result.version;
      header.textContent = `${result.title} · ${result.header}`;
      const load = (item) => api.call("item", { session, child, item });
      const opened = new Map([...log.children].filter((node) => $(".tool-details", node)).map((node) => [node.dataset.item, $(".tool-details", node)]));
      log.replaceChildren(...result.items.map((item) => {
        const node = itemNode(item, { load });
        node.dataset.item = item.id;
        if (opened.has(item.id) && !$(".tool-details", node)) node.append(opened.get(item.id));
        return node;
      }));
      if (stick) log.scrollTop = log.scrollHeight;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
}

