// 侧边面板：会话列表、目录（浏览、搜索、预览、编辑、上传下载）、Git、子代理。
// 这几个面板各只有一个，内容跟随“当前对话面板”（最近操作过的那个）的会话与工作区。
import { api, callHere, state } from "./api.js";
import { itemNode } from "./chat.js";
import { chooseFolder, confirmBox, modal, promptText } from "./dialogs.js";
import { downloadPath } from "./download.js";
import { $, attempt, codeView, copyText, diffView, h, icon, iconButton, markdown, openMenu, relativeTime, store, toast } from "./util.js";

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
  type: "search", placeholder: "搜索会话", ariaLabel: "搜索会话",
  oninput: () => { sessionView.filter = sessionFilter.value.trim().toLowerCase(); drawSessions(); },
});
const setSort = (sort) => { sessionView.sort = store("session-sort", sort); drawSessions(); };
const setArchived = (archived) => { sessionView.archived = archived; drawSessions(); };
const viewMenu = iconButton("sort", "排序与归档", () => openMenu(viewMenu, [
  { label: "按时间", checked: sessionView.sort === "time", onclick: () => setSort("time") },
  { label: "按工作区", checked: sessionView.sort === "workspace", onclick: () => setSort("workspace") },
  null,
  { icon: "archive", label: "已归档的会话", checked: sessionView.archived, onclick: () => setArchived(!sessionView.archived) },
]));
sessionsPanel.append(
  h("div.search", {}, sessionFilter, iconButton("folder", "在其他目录新建会话…", newSessionIn), viewMenu), sessionList);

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
  const title = row.title === row.id.slice(-8) ? "新会话" : row.title; // 还没起名时服务端给的是 ID 尾巴
  const rename = async () => {
    const name = await promptText("重命名会话", title);
    if (name) await attempt(api.call("session.rename", { session: row.id, title: name }));
  };
  const archive = async () => {
    const done = await attempt(api.call("session.archive", { session: row.id, archived: !row.archived }).then(() => true));
    if (done) toast(row.archived ? "已恢复到会话列表" : "已归档；可在“排序与归档”里查看和恢复");
  };
  const more = iconButton("more", "更多操作", () => openMenu(more, [
    { icon: "edit", label: "重命名", onclick: rename },
    { icon: "layout", label: "在旁边打开", onclick: () => hooks.openBeside(row.id) },
    { icon: "copy", label: "复制会话 ID", hint: row.id, onclick: () => copyText(row.id) },
  ]));
  const archiveButton = row.archived
    ? iconButton("unarchive", "恢复", archive)
    : iconButton("archive", "归档", archive);
  const where = row.id === state.meta?.id ? ".current" : hooks.openSessions().has(row.id) ? ".open" : "";
  return h("div.row" + where, {},
    h("button.main", { type: "button", title: `${title}\n${new Date(row.updated * 1000).toLocaleString("zh-CN")}\n${row.remote ? row.remote + ":" : ""}${row.workspace}`, onclick: () => hooks.openSession(row.id) },
      h("span.title", {}, title),
      row.badge ? h("span.badge." + row.badge.kind, {}, row.badge.text) : h("span.dim.when", {}, relativeTime(row.updated)),
      sessionView.sort === "time" ? h("span.dim.sub", {}, row.remote ? h("span.blue", {}, `${row.remote}:`) : null, row.place.split("/").pop() || row.place) : null),
    h("span.session-actions", {}, archiveButton, more));
}

/** 时间分组：今天 / 昨天 / 近 7 天 / 更早。 */
function periodOf(seconds) {
  const midnight = new Date().setHours(0, 0, 0, 0) / 1000;
  return seconds >= midnight ? "今天" : seconds >= midnight - 86400 ? "昨天" : seconds >= midnight - 6 * 86400 ? "近 7 天" : "更早";
}

function drawSessions() {
  collapsed ??= new Set(state.hello.collapsed);
  viewMenu.classList.toggle("active", sessionView.archived);
  sessionFilter.placeholder = sessionView.archived ? "搜索已归档的会话" : "搜索会话";
  const rows = sessionRows.filter((row) => row.archived === sessionView.archived &&
    `${row.title} ${row.workspace}`.toLowerCase().includes(sessionView.filter));
  if (sessionView.sort === "time") {
    let last = "";
    sessionList.replaceChildren(...rows.flatMap((row) => {
      const period = periodOf(row.updated);
      const title = period === last ? [] : [h("h4.group", {}, period)];
      last = period;
      return [...title, sessionRow(row)];
    }));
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
  if (!rows.length) sessionList.append(h("p.dim.empty", {}, sessionView.filter ? "没有匹配的会话" : sessionView.archived ? "没有已归档的会话" : "还没有会话"),
    sessionView.archived && !sessionView.filter ? button("返回会话列表", () => setArchived(false)) : "");
}

// ---- 目录 -----------------------------------------------------------------------

const files = { path: "", preview: null };
const filesHead = h("header");
const filesBody = h("div.list");
const fileSearch = h("input", { type: "search", ariaLabel: "搜索文件", title: "空格分隔多个条件，!词 表示排除", oninput: () => scheduleSearch() });
const fullText = h("input", { type: "checkbox", onchange: () => scheduleSearch() });
const searchBar = h("div.search", {}, fileSearch, h("label", {}, fullText, "全文"));
const uploader = h("input", { type: "file", multiple: true, hidden: true, onchange: () => { upload([...uploader.files]); uploader.value = ""; } });
filesPanel.append(filesHead, searchBar, filesBody, uploader);

const join = (folder, name) => (folder ? `${folder}/${name}` : name);
const parentOf = (path) => path.split("/").slice(0, -1).join("/");

function crumbs(path) {
  const parts = path ? path.split("/") : [];
  return h("span.crumbs", {}, button(state.meta.root.split("/").filter(Boolean).pop() ?? "/", () => openFolder(""), { title: state.meta.root }),
    ...parts.map((part, index) => button(part, () => openFolder(parts.slice(0, index + 1).join("/")))));
}

export async function openFolder(path) {
  if (!state.meta) return;
  const session = state.meta.id;
  const result = await attempt(callHere("files.list", { path }));
  if (!result || session !== state.meta.id) return;
  Object.assign(files, { path: result.path, preview: null });
  fileSearch.value = "";
  fileSearch.placeholder = "搜索文件";
  searchBar.hidden = false;
  // 远程工作区只能下载单个文件：整目录打包与上传都不提供
  filesHead.replaceChildren(crumbs(result.path), h("span.spacer"),
    state.meta.remote ? "" : iconButton("download", "打包下载此目录（zip，不含 .git）", () => downloadPath(session, result.path)),
    state.meta.remote ? "" : iconButton("upload", "上传到此目录（也可以拖进来）", () => uploader.click()), iconButton("refresh", "刷新", () => openFolder(files.path)));
  const rows = result.entries.map((entry) => fileRow(entry.path, entry.name + (entry.folder ? "/" : ""), entry.folder));
  if (result.path) rows.unshift(fileRow(parentOf(result.path), "../", true));
  filesBody.replaceChildren(...(rows.length ? rows : [h("p.dim.empty", {}, "空目录")]));
}

/** 目录里的一行：点开进入或预览；悬停（触屏上常显）时右侧有下载按钮，目录打成 zip。 */
function fileRow(path, label, folder, note = "") {
  const session = state.meta.id;
  const open = h("button.open", { type: "button", onclick: () => (folder ? openFolder(path) : openFile(path)) },
    icon(folder ? "folder" : "file"), h("span", {}, note ? h("span.dim", {}, note + " ") : null, label));
  const downloadable = label !== "../" && !(folder && state.meta.remote);
  return h("div.row.file" + (folder ? ".folder" : ""), {}, open,
    downloadable ? h("span.actions", {}, iconButton("download", folder ? `打包下载 ${label}（zip）` : `下载 ${label}`, () => downloadPath(session, path))) : null);
}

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

export async function openFile(path) {
  const file = await attempt(callHere("files.read", { path }));
  if (file) showFile(file);
}

/** 从预览返回：是从搜索结果点进来的就回到那次搜索。 */
async function leaveFile(path) {
  const query = fileSearch.value;
  if (!query.trim()) return openFolder(parentOf(path));
  await openFolder(files.path);
  fileSearch.value = query;
  scheduleSearch();
}

let unsaved = () => false;
export const hasUnsavedFile = () => unsaved();

function showFile(file, raw = false) {
  unsaved = () => false;
  const { path, kind, text } = file;
  files.preview = path;
  searchBar.hidden = true;
  filesHead.replaceChildren(iconButton("back", fileSearch.value.trim() ? "返回搜索结果" : "返回目录", () => leaveFile(path)), h("b.path", { title: path }, path), h("span.spacer"),
    kind === "markdown" ? button(raw ? "排版" : "源码", () => showFile(file, !raw)) : "",
    file.editable ? button("编辑", () => editFile(file)) : "",
    iconButton("download", "下载", () => downloadPath(state.meta.id, path)), iconButton("refresh", "刷新", () => openFile(path)));
  const body = kind === "message" ? h("p.dim.empty", {}, text)
    : kind === "markdown" && !raw ? h("div.markdown.document", { innerHTML: markdown(text) })
    : text ? codeView(text, path) : h("p.dim.empty", {}, "空文件");
  filesBody.replaceChildren(file.truncated ? h("p.warning", {}, "文件较大，只显示开头 1 MB；完整内容请下载") : "", body);
}

function editFile(file) {
  const session = state.meta.id; // 编辑期间可能切到别的会话：始终存回原来的工作区
  const finish = (result) => {
    showFile(result);
    if (state.meta?.id !== session) openFolder("");
  };
  const area = h("textarea.editor", { value: file.text, spellcheck: false, ariaLabel: `编辑 ${file.path}` });
  const save = async () => {
    const saved = await attempt(api.call("files.write", { session, path: file.path, text: area.value, stamp: file.stamp }));
    if (!saved) return;
    toast("已保存");
    finish(saved);
    refreshGit();
  };
  const cancel = async () => {
    if (area.value === file.text || await confirmBox("放弃未保存的修改？", "放弃")) finish(file);
  };
  area.onkeydown = (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "s") { event.preventDefault(); save(); }
    if (event.key === "Tab" && !event.shiftKey) { event.preventDefault(); area.setRangeText("\t", area.selectionStart, area.selectionEnd, "end"); }
  };
  filesHead.replaceChildren(h("b.path", {}, `编辑 ${file.path}`), h("span.spacer"), button("取消", cancel), button("保存", save, { className: "primary", title: "Ctrl+S" }));
  filesBody.replaceChildren(area);
  unsaved = () => area.value !== file.text;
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
    gitHead.replaceChildren(h("span.segments", {}, ...tabs), h("span.dim.path", {}, branch), h("span.spacer"), iconButton("refresh", "刷新", refreshGit));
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
          h("span.git-status", { "data-status": status }, status), h("span", {}, path))) : [h("p.dim.empty", {}, staged ? "没有已暂存的改动" : "工作区是干净的")]));
    }
  } catch (error) {
    if (session === state.meta.id) draw("", h("p.dim.empty", {}, error.message));
  }
}

function gitPreview(title, node, note) {
  gitHead.replaceChildren(iconButton("back", "返回", refreshGit), h("b.path", { title }, title));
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
    rows.length ? h("header.dim", {}, `${running} 个运行中，共 ${rows.length} 个`) : "",
    h("div.list", {}, ...(rows.length ? rows.map((row) =>
      h("button.row.agent", { type: "button", onclick: () => openSubagent(row.id) },
        h("span.agent-state." + row.status, {}, `● ${row.state}`), h("b", {}, " " + row.label),
        h("div", {}, row.description),
        h("div.dim", {}, [row.model, row.effort, row.elapsed != null && `${row.elapsed}s`, row.tokens && `${row.tokens} tokens`].filter(Boolean).join(" · ")),
        row.error ? h("div.error", {}, row.error) : null)) : [h("p.dim.empty", {}, "还没有子代理。助手委派子任务时会显示在这里。")])));
}

/** 子代理内部调用：运行中每半秒取一次，有变化才重画。 */
async function openSubagent(child) {
  const session = state.meta.id;
  const header = h("p.dim");
  const log = h("div.child-log");
  const box = modal("子代理内部调用", [header, log], { className: "wide", dismiss: true });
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

