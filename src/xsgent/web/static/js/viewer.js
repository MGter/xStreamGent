// 常见文件查看器：xlsx/xls/ods/csv 表格、docx 文档、pptx 幻灯片、PDF、图片/SVG、音视频、HTML、压缩包。
// 重量级第三方库（SheetJS、JSZip、docx-preview）均按需懒加载，不拖慢首屏。
import { api } from "./api.js";
import { downloadPath, downloadTitle } from "./download.js";
import { codeView, copyText, formatSize, h, icon, iconButton, localLinkCandidate, markdown, normalizeLocalImageSrc, toast } from "./util.js";

const PREVIEWABLE_EXTENSIONS = new Set([
  "xlsx", "xlsm", "xls", "xlsb", "ods", "csv", "tsv",
  "docx", "doc", "pptx", "ppt", "odt", "odp", "rtf",
  "pdf",
  "png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "avif", "svg",
  "mp3", "wav", "ogg", "m4a", "flac", "aac", "opus",
  "mp4", "webm", "mov", "m4v",
  "html", "htm", "md", "markdown",
  "zip", "whl", "jar", "tar", "tgz", "tbz2", "txz",
]);

export function isPreviewablePath(path) {
  const lower = String(path || "").toLowerCase();
  if (lower.endsWith(".tar.gz") || lower.endsWith(".tar.bz2") || lower.endsWith(".tar.xz")) return true;
  const dot = lower.lastIndexOf(".");
  return dot >= 0 && PREVIEWABLE_EXTENSIONS.has(lower.slice(dot + 1));
}

export const fileUrl = (session, path, stamp = "") =>
  `/api/file?${new URLSearchParams({ session, path, ...(stamp ? { v: stamp } : {}) })}`;

export const officePdfUrl = (session, path, stamp = "") =>
  `/api/office-pdf?${new URLSearchParams({ session, path, ...(stamp ? { v: stamp } : {}) })}`;

/** 打开全屏图片预览灯箱；传入 session/path 时额外提供查看与下载入口。 */
export function openImageLightbox(url, { session = "", path = "", onOpenFile = null } = {}) {
  const filename = path ? path.split("/").pop() || path : "";
  const dialog = h("dialog.image-lightbox", {
    onclick: (event) => { if (event.target === dialog) dialog.close(); },
  });
  const actions = [];
  if (path && onOpenFile) {
    actions.push(h("button.lightbox-btn", {
      type: "button",
      title: `在目录面板查看 ${path}`,
      onclick: () => {
        dialog.close();
        onOpenFile(path);
      },
    }, icon("eye"), h("span", {}, "查看")));
  }
  if (session && path) {
    actions.push(h("button.lightbox-btn", {
      type: "button",
      title: `下载 ${path}`,
      onclick: () => downloadPath(session, path),
    }, icon("download"), h("span", {}, "下载")));
  } else if (url) {
    actions.push(h("a.lightbox-btn", {
      href: url,
      download: filename || "image",
      title: "下载图片",
    }, icon("download"), h("span", {}, "下载")));
  }
  dialog.append(
    h("img", { src: url, alt: path || "图片预览" }),
    actions.length
      ? h("div.lightbox-bar", {},
        filename ? h("span.lightbox-name", { title: path }, filename) : null,
        ...actions)
      : null,
    iconButton("close", "关闭预览", () => dialog.close(), "lightbox-close"));
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
}

/** 将 Markdown 中的 `img[data-local-src]` 改写为 `/api/file` 并绑定加载失败降级。 */
export function bindLocalMarkdownImages(root, session, { baseDir = "", stamp = "" } = {}) {
  if (!root || !session) return;
  for (const img of root.querySelectorAll("img[data-local-src]")) {
    const raw = img.getAttribute("data-local-src") ?? "";
    const normalized = normalizeLocalImageSrc(raw, baseDir);
    if (!normalized) continue;
    if (img.dataset.resolvedSession === session && img.dataset.resolvedPath === normalized) continue;
    img.dataset.resolvedSession = session;
    img.dataset.resolvedPath = normalized;
    if (!img.dataset.localImgBound) {
      img.dataset.localImgBound = "1";
      img.addEventListener("load", () => {
        img.classList.remove("is-broken");
      });
      img.addEventListener("error", () => {
        img.classList.add("is-broken");
        const origin = img.getAttribute("data-local-src") || normalized;
        img.title = `无法加载图片：${origin}`;
      });
    }
    if (!img.title) img.title = raw;
    img.src = fileUrl(session, normalized, stamp);
  }
}

/** 确认是工作区里的文件或目录后，统一标记查看（非目录）与下载入口。 */
export function markFileRef(el, info) {
  const dlTitle = downloadTitle(info);
  el.dataset.ref = info.path;
  if (el.dataset.refCandidate) { // 工具行上预留的下载按钮
    Object.assign(el, { title: dlTitle, ariaLabel: dlTitle, hidden: false });
    el.dataset.download = info.path;
    return;
  }
  if (el.dataset.atRef) {
    el.classList.add("file-ref", "is-resolved");
    const viewable = !info.folder;
    delete el.dataset.preview;
    delete el.dataset.openFolder;
    if (viewable) {
      el.dataset.preview = info.path;
      el.title = `查看 ${info.path}`;
    } else {
      el.dataset.openFolder = info.path;
      el.title = `打开目录 ${info.path}`;
    }
    el.after(h("button.ref-download", {
      type: "button",
      title: dlTitle,
      ariaLabel: dlTitle,
      "data-download": info.path,
    }, icon("download")));
    return;
  }
  el.classList.add("file-ref");
  const viewable = !info.folder;
  if (el.tagName === "A") {
    el.removeAttribute("target");
    el.removeAttribute("rel");
    delete el.dataset.preview;
    delete el.dataset.download;
    Object.assign(el.dataset, viewable ? { preview: info.path } : { download: info.path });
    if (!el.title) el.title = viewable ? `查看 ${info.path}` : dlTitle;
  }
  const controls = [];
  if (viewable) {
    controls.push(h("button.ref-preview", {
      type: "button",
      title: `查看 ${info.path}`,
      ariaLabel: `查看 ${info.path}`,
      "data-preview": info.path,
    }, icon("eye")));
  }
  controls.push(h("button.ref-download", {
    type: "button",
    title: dlTitle,
    ariaLabel: dlTitle,
    "data-download": info.path,
  }, icon("download")));
  el.after(...controls);
}

/** 扫描 Markdown 文档中的本地链接并向 `files.locate` 校验，存在时挂载查看与下载按钮。 */
export async function bindLocalMarkdownLinks(root, session, { baseDir = "", locate = null } = {}) {
  if (!root || !session) return;
  const targets = [];
  for (const el of root.querySelectorAll("a[href]")) {
    if (el.dataset.ref || el.closest("pre")) continue;
    const candidate = localLinkCandidate(el.getAttribute("href") ?? "", baseDir);
    if (!candidate) continue;
    targets.push({ el, candidate });
  }
  if (!targets.length) return;
  const unique = [...new Set(targets.map((item) => item.candidate))];
  const query = locate ?? ((sid, paths) => api.call("files.locate", { session: sid, paths }));
  const found = {};
  for (let i = 0; i < unique.length; i += 200) {
    const chunk = unique.slice(i, i + 200);
    const res = await query(session, chunk).catch(() => null);
    if (res && typeof res === "object") Object.assign(found, res);
  }
  if (!root.isConnected) return;
  for (const { el, candidate } of targets) {
    if (el.dataset.ref) continue;
    const info = found[candidate];
    if (info) markFileRef(el, info);
  }
}

// ---- 懒加载第三方库 ---------------------------------------------------------------

let xlsxPromise = null;
const loadXlsx = () => (xlsxPromise ??= import("../vendor/xlsx.mjs"));

const scriptPromises = new Map();
function loadScript(src) {
  if (!scriptPromises.has(src)) {
    scriptPromises.set(src, new Promise((resolve, reject) => {
      const el = document.createElement("script");
      el.src = src;
      el.onload = () => resolve();
      el.onerror = () => {
        scriptPromises.delete(src);
        reject(new Error(`加载脚本失败：${src}`));
      };
      document.head.append(el);
    }));
  }
  return scriptPromises.get(src);
}

async function loadJSZip() {
  if (window.JSZip) return window.JSZip;
  await loadScript("/static/vendor/jszip.min.js");
  if (!window.JSZip) throw new Error("JSZip 初始化失败");
  return window.JSZip;
}

async function loadDocxPreview() {
  await loadJSZip();
  if (window.docx) return window.docx;
  await loadScript("/static/vendor/docx-preview.min.js");
  if (!window.docx) throw new Error("docx-preview 初始化失败");
  return window.docx;
}

// ---- 通用辅助 ---------------------------------------------------------------------

const button = (label, onclick, props = {}) => h("button", { type: "button", onclick, ...props }, label);
const emptyNote = (text, ...extra) => h("div.viewer-message", {}, h("p.dim", {}, text), ...extra);
const loadingNote = (text = "正在加载预览…") => h("div.viewer-message", {}, h("p.dim", {}, text));

function errorNote(message, session, path) {
  return emptyNote(message, button("下载文件", () => downloadPath(session, path)));
}

function pdfFrame(url, session, path, extraTools = []) {
  const bar = h("div.viewer-toolbar", {},
    h("span.dim.viewer-meta", {}, "PDF 预览"),
    h("span.spacer"),
    ...extraTools,
    h("a.button", { href: url, target: "_blank", rel: "noopener noreferrer" }, "新标签页打开"));
  const frame = h("iframe.viewer-frame.pdf-frame", { src: url, title: path });
  return h("div.viewer-stack", {}, bar, frame);
}

async function fetchBuffer(url) {
  const response = await fetch(url);
  if (!response.ok) {
    const detail = (await response.text().catch(() => "")).trim();
    throw new Error(detail || `读取失败（HTTP ${response.status}）`);
  }
  return response.arrayBuffer();
}

// ---- 电子表格（xlsx / xlsm / xls / xlsb / ods / csv / tsv） ---------------------

const SHEET_PAGE_SIZE = 200;
const SHEET_MAX_COLS = 200;

function formatCellText(cell) {
  if (!cell) return "";
  if (cell.w !== undefined && cell.w !== null) return String(cell.w);
  if (cell.v === undefined || cell.v === null) return "";
  if (cell.v instanceof Date) return cell.v.toLocaleString("zh-CN");
  return String(cell.v);
}

function colWidthPx(info) {
  if (!info) return 110;
  if (info.wpx) return Math.min(420, Math.max(48, Math.round(info.wpx)));
  if (info.wch) return Math.min(420, Math.max(48, Math.round(info.wch * 8 + 18)));
  return 110;
}

function mountSpreadsheet(container, file, session, { extraTools = [] } = {}) {
  const root = h("div.viewer-stack.sheet-viewer");
  root.append(loadingNote("正在解析表格…"));
  container.replaceChildren(root);

  (async () => {
    try {
      const XLSX = await loadXlsx();
      let workbook;
      if (file.kind === "csv") {
        const fs = file.path.toLowerCase().endsWith(".tsv") ? "\t" : undefined;
        workbook = XLSX.read(file.text ?? "", { type: "string", raw: false, FS: fs });
      } else {
        const buffer = await fetchBuffer(fileUrl(session, file.path, file.stamp));
        workbook = XLSX.read(buffer, { type: "array", cellFormula: true, cellDates: true, cellNF: true });
      }
      if (!root.isConnected) return;
      const names = workbook.SheetNames ?? [];
      if (!names.length) {
        root.replaceChildren(emptyNote("表格里没有工作表"));
        return;
      }

      let activeSheet = names[0];
      let page = 0;
      let showAll = false;
      let selected = null;
      let matches = [];
      let matchIndex = -1;

      const searchInput = h("input.sheet-search", {
        type: "search", placeholder: "搜索单元格…", ariaLabel: "搜索单元格",
      });
      const matchCount = h("span.dim.viewer-meta", {});
      const stats = h("span.dim.viewer-meta", {});
      const fxAddr = h("span.sheet-fx-addr", {}, "—");
      const fxText = h("span.sheet-fx-text", {}, "点击任意单元格查看完整内容或公式");
      const fxCopy = iconButton("copy", "复制单元格内容", () => { if (selected) copyText(selected.copyValue); });
      const tableHost = h("div.sheet-scroll");
      const pager = h("div.sheet-pager");
      const tabsBar = h("div.sheet-tabs");

      const toolbar = h("div.viewer-toolbar", {},
        searchInput,
        iconButton("up", "上一个匹配", () => stepMatch(-1)),
        iconButton("down", "下一个匹配", () => stepMatch(1)),
        matchCount,
        h("span.spacer"),
        stats,
        ...extraTools);

      const fxBar = h("div.sheet-fx", {},
        fxAddr,
        h("span.sheet-fx-tag", {}, "fx"),
        fxText,
        fxCopy);

      root.replaceChildren(toolbar, fxBar, tableHost, pager, tabsBar);

      function sheetInfo() {
        const ws = workbook.Sheets[activeSheet];
        const ref = ws?.["!ref"];
        if (!ws || !ref) return { ws, range: null, rows: 0, cols: 0, merges: new Map(), skip: new Set() };
        const range = XLSX.utils.decode_range(ref);
        const rows = range.e.r - range.s.r + 1;
        const cols = range.e.c - range.s.c + 1;
        const merges = new Map();
        const skip = new Set();
        for (const m of ws["!merges"] ?? []) {
          const rs = m.e.r - m.s.r + 1;
          const cs = m.e.c - m.s.c + 1;
          merges.set(`${m.s.r},${m.s.c}`, { rs, cs });
          for (let r = m.s.r; r <= m.e.r; r++) {
            for (let c = m.s.c; c <= m.e.c; c++) {
              if (r !== m.s.r || c !== m.s.c) skip.add(`${r},${c}`);
            }
          }
        }
        return { ws, range, rows, cols, merges, skip };
      }

      function computeMatches(info) {
        const query = searchInput.value.trim().toLowerCase();
        matches = [];
        matchIndex = -1;
        if (!query || !info.range) {
          matchCount.textContent = "";
          return;
        }
        const { ws, range } = info;
        const maxC = Math.min(range.e.c, range.s.c + SHEET_MAX_COLS - 1);
        for (let r = range.s.r; r <= range.e.r; r++) {
          for (let c = range.s.c; c <= maxC; c++) {
            const addr = XLSX.utils.encode_cell({ r, c });
            const cell = ws[addr];
            if (!cell) continue;
            const hay = `${formatCellText(cell)} ${cell.f ?? ""}`.toLowerCase();
            if (hay.includes(query)) matches.push({ r, c, addr });
          }
        }
        if (matches.length) {
          matchIndex = 0;
          matchCount.textContent = `1/${matches.length}`;
        } else {
          matchCount.textContent = "0/0";
        }
      }

      function stepMatch(delta) {
        if (!matches.length) return;
        matchIndex = (matchIndex + delta + matches.length) % matches.length;
        matchCount.textContent = `${matchIndex + 1}/${matches.length}`;
        const hit = matches[matchIndex];
        const info = sheetInfo();
        if (!showAll && info.range) {
          const targetPage = Math.floor((hit.r - info.range.s.r) / SHEET_PAGE_SIZE);
          if (targetPage !== page) page = targetPage;
        }
        drawTable(info, hit);
      }

      function selectCell(addr, cell, td) {
        tableHost.querySelector("td.selected")?.classList.remove("selected");
        td.classList.add("selected");
        const display = formatCellText(cell);
        const formula = cell?.f ? `=${cell.f}` : "";
        selected = { addr, copyValue: formula || display };
        fxAddr.textContent = addr;
        fxText.textContent = formula ? `${formula}   →   ${display}` : (display || "（空）");
      }

      function drawTabs() {
        tabsBar.hidden = names.length <= 1;
        tabsBar.replaceChildren(...names.map((name) =>
          button(name, () => {
            if (name === activeSheet) return;
            activeSheet = name;
            page = 0;
            showAll = false;
            selected = null;
            fxAddr.textContent = "—";
            fxText.textContent = "点击任意单元格查看完整内容或公式";
            const info = sheetInfo();
            computeMatches(info);
            drawTabs();
            drawTable(info, matches[0] ?? null);
          }, { className: "sheet-tab" + (name === activeSheet ? " active" : "") })));
      }

      function drawTable(info, focusHit = null) {
        const { ws, range, rows, cols, merges, skip } = info;
        if (!range) {
          stats.textContent = "空工作表";
          tableHost.replaceChildren(emptyNote("此工作表为空"));
          pager.hidden = true;
          return;
        }
        const visibleCols = Math.min(cols, SHEET_MAX_COLS);
        const colEnd = range.s.c + visibleCols - 1;
        const truncatedCols = cols > SHEET_MAX_COLS;
        stats.textContent = `${rows.toLocaleString()} 行 × ${cols.toLocaleString()} 列` +
          (truncatedCols ? `（显示前 ${SHEET_MAX_COLS} 列）` : "");

        const pageCount = Math.max(1, Math.ceil(rows / SHEET_PAGE_SIZE));
        page = Math.min(Math.max(0, page), pageCount - 1);
        const rStart = showAll ? range.s.r : range.s.r + page * SHEET_PAGE_SIZE;
        const rEnd = showAll ? range.e.r : Math.min(range.e.r, rStart + SHEET_PAGE_SIZE - 1);

        const matchSet = new Set(matches.map((m) => `${m.r},${m.c}`));
        const activeMatchKey = matches[matchIndex] ? `${matches[matchIndex].r},${matches[matchIndex].c}` : "";

        const colgroup = h("colgroup", {}, h("col.sheet-col-idx"));
        const wsCols = ws["!cols"] ?? [];
        for (let c = range.s.c; c <= colEnd; c++) {
          const width = colWidthPx(wsCols[c]);
          colgroup.append(h("col", { style: `width:${width}px` }));
        }

        const theadRow = h("tr", {}, h("th.sheet-corner", {}, ""));
        for (let c = range.s.c; c <= colEnd; c++) {
          theadRow.append(h("th.sheet-col-head", {}, XLSX.utils.encode_col(c)));
        }
        const tbody = h("tbody");
        for (let r = rStart; r <= rEnd; r++) {
          const tr = h("tr", {}, h("th.sheet-row-head", {}, String(r + 1)));
          for (let c = range.s.c; c <= colEnd; c++) {
            const key = `${r},${c}`;
            if (skip.has(key)) continue;
            const addr = XLSX.utils.encode_cell({ r, c });
            const cell = ws[addr];
            const merge = merges.get(key);
            const classes = [];
            if (cell?.t === "n") classes.push("num");
            else if (cell?.t === "b") classes.push("bool");
            if (cell?.f) classes.push("has-formula");
            if (matchSet.has(key)) classes.push("match");
            if (key === activeMatchKey) classes.push("match-current");
            if (selected?.addr === addr) classes.push("selected");
            const display = formatCellText(cell);
            const td = h("td", {
              className: classes.join(" "),
              colSpan: merge?.cs > 1 ? merge.cs : undefined,
              rowSpan: merge?.rs > 1 ? merge.rs : undefined,
              title: cell?.f ? `=${cell.f}` : (display.length > 40 ? display : ""),
              onclick: () => selectCell(addr, cell, td),
            }, display);
            tr.append(td);
          }
          tbody.append(tr);
        }
        tableHost.replaceChildren(h("table.sheet-table", {}, colgroup, h("thead", {}, theadRow), tbody));

        if (focusHit) {
          tableHost.querySelector("td.match-current")?.scrollIntoView({ block: "center", inline: "center" });
        }

        pager.hidden = pageCount <= 1;
        if (!pager.hidden) {
          pager.replaceChildren(
            button("上一页", () => { showAll = false; page -= 1; drawTable(info); }, { disabled: showAll || page === 0 }),
            h("span.dim.viewer-meta", {}, showAll
              ? `已显示全部 ${rows.toLocaleString()} 行`
              : `第 ${page + 1} / ${pageCount} 页（第 ${rStart - range.s.r + 1}–${rEnd - range.s.r + 1} 行）`),
            button("下一页", () => { showAll = false; page += 1; drawTable(info); }, { disabled: showAll || page >= pageCount - 1 }),
            rows <= 2000
              ? button(showAll ? "分页显示" : "显示全部", () => { showAll = !showAll; drawTable(info); })
              : "");
        }
      }

      let searchTimer = 0;
      searchInput.addEventListener("input", () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => {
          const info = sheetInfo();
          computeMatches(info);
          if (matches.length && !showAll && info.range) {
            page = Math.floor((matches[0].r - info.range.s.r) / SHEET_PAGE_SIZE);
          }
          drawTable(info, matches[0] ?? null);
        }, 120);
      });
      searchInput.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          stepMatch(event.shiftKey ? -1 : 1);
        }
      });

      const info = sheetInfo();
      computeMatches(info);
      drawTabs();
      drawTable(info);
    } catch (error) {
      if (root.isConnected) root.replaceChildren(errorNote(`表格解析失败：${error.message}`, session, file.path));
    }
  })();
}

// ---- Word 文档（.docx） ----------------------------------------------------------

function buildDocxSrcdoc(stylesHtml, bodyHtml, zoom) {
  const scale = Math.round(zoom * 100);
  const dark = document.documentElement.dataset.theme === "dark";
  const desk = getComputedStyle(document.documentElement).getPropertyValue("--inset").trim() || (dark ? "#141312" : "#e5e2dc");
  return `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><style>
html, body { margin: 0; padding: 0; background: ${desk}; font-family: system-ui, "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif; }
body { display: block; text-align: center; padding: 14px; min-height: 100vh; box-sizing: border-box; overflow: auto; }
.doc-zoom { display: inline-block; text-align: left; zoom: ${scale}%; }
.docx-wrapper { background: transparent !important; padding: 0 !important; display: block !important; align-items: stretch !important; }
.docx-wrapper > section.docx { box-shadow: 0 2px 14px rgb(0 0 0 / .22); margin: 0 auto 18px !important; }
</style>${stylesHtml}</head><body><div class="doc-zoom">${bodyHtml}</div></body></html>`;
}

function fitDocxZoom(containerWidth) {
  // A4 默认宽度约 794px（210mm @ 96dpi），留出内边距
  const avail = Math.max(240, (containerWidth || 600) - 36);
  return Math.min(1, Math.max(0.4, Math.floor((avail / 810) * 20) / 20));
}

function mountDocx(container, file, session) {
  let mode = "client";
  let zoom = null; // null 表示按容器宽度自动适应
  let cachedStyles = "";
  let cachedBody = "";
  const root = h("div.viewer-stack");
  container.replaceChildren(root);

  function toggleButton() {
    if (!file.libreoffice) return null;
    return button(mode === "pdf" ? "排版预览" : "LibreOffice PDF", () => {
      mode = mode === "pdf" ? "client" : "pdf";
      render();
    });
  }

  async function render() {
    if (mode === "pdf") {
      root.replaceChildren(pdfFrame(officePdfUrl(session, file.path, file.stamp), session, file.path, [toggleButton()]));
      return;
    }
    const effectiveZoom = () => zoom ?? fitDocxZoom(root.clientWidth || container.clientWidth);
    const zoomLabel = h("span.dim.viewer-meta", {}, `${Math.round(effectiveZoom() * 100)}%`);
    const frame = h("iframe.viewer-frame.docx-frame", { sandbox: "", title: file.path });
    const updateZoom = (next) => {
      zoom = next === null ? null : Math.min(2.5, Math.max(0.35, Math.round(next * 10) / 10));
      const z = effectiveZoom();
      zoomLabel.textContent = `${Math.round(z * 100)}%`;
      if (cachedBody) frame.srcdoc = buildDocxSrcdoc(cachedStyles, cachedBody, z);
    };
    const bar = h("div.viewer-toolbar", {},
      button("−", () => updateZoom(effectiveZoom() - 0.1), { title: "缩小", ariaLabel: "缩小" }),
      zoomLabel,
      button("+", () => updateZoom(effectiveZoom() + 0.1), { title: "放大", ariaLabel: "放大" }),
      button("适应", () => updateZoom(null)),
      button("100%", () => updateZoom(1)),
      h("span.spacer"),
      h("span.dim.viewer-meta", {}, formatSize(file.size)),
      toggleButton());
    if (cachedBody) {
      const z = effectiveZoom();
      zoomLabel.textContent = `${Math.round(z * 100)}%`;
      frame.srcdoc = buildDocxSrcdoc(cachedStyles, cachedBody, z);
      root.replaceChildren(bar, frame);
      return;
    }
    root.replaceChildren(bar, loadingNote("正在渲染 Word 文档…"));
    try {
      const docx = await loadDocxPreview();
      const buffer = await fetchBuffer(fileUrl(session, file.path, file.stamp));
      const bodyBox = document.createElement("div");
      const styleBox = document.createElement("div");
      await docx.renderAsync(buffer, bodyBox, styleBox, {
        inWrapper: true,
        useBase64URL: true,
        renderHeaders: true,
        renderFooters: true,
        renderFootnotes: true,
        renderEndnotes: true,
        ignoreWidth: false,
      });
      if (!root.isConnected) return;
      cachedStyles = styleBox.innerHTML;
      cachedBody = bodyBox.innerHTML;
      const z = effectiveZoom();
      zoomLabel.textContent = `${Math.round(z * 100)}%`;
      frame.srcdoc = buildDocxSrcdoc(cachedStyles, cachedBody, z);
      root.replaceChildren(bar, frame);
    } catch (error) {
      if (root.isConnected) root.replaceChildren(bar, errorNote(`文档渲染失败：${error.message}`, session, file.path));
    }
  }

  render();
}

// ---- PowerPoint（.pptx） ---------------------------------------------------------

function parseXml(text) {
  return new DOMParser().parseFromString(text, "application/xml");
}

function resolvePptxPath(basePath, target) {
  if (target.startsWith("/")) return target.slice(1);
  const parts = basePath.split("/").slice(0, -1);
  for (const segment of target.split("/")) {
    if (segment === "..") parts.pop();
    else if (segment && segment !== ".") parts.push(segment);
  }
  return parts.join("/");
}

function mimeFromName(name) {
  const ext = name.split(".").pop().toLowerCase();
  return { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp", svg: "image/svg+xml", bmp: "image/bmp" }[ext] ?? "application/octet-stream";
}

function extractParagraphs(node) {
  const out = [];
  for (const p of node.getElementsByTagName("a:p")) {
    const texts = [];
    for (const t of p.getElementsByTagName("a:t")) texts.push(t.textContent ?? "");
    const line = texts.join("").trim();
    if (line) out.push(line);
  }
  return out;
}

async function parsePptxSlides(buffer) {
  const JSZip = await loadJSZip();
  const zip = await JSZip.loadAsync(buffer);
  const slidePaths = Object.keys(zip.files)
    .filter((name) => /^ppt\/slides\/slide\d+\.xml$/.test(name))
    .sort((a, b) => Number(a.match(/\d+/)[0]) - Number(b.match(/\d+/)[0]));

  const slides = [];
  for (const slidePath of slidePaths) {
    const number = Number(slidePath.match(/\d+/)[0]);
    const xml = parseXml(await zip.file(slidePath).async("string"));
    const relPath = `ppt/slides/_rels/slide${number}.xml.rels`;
    const relMap = new Map();
    if (zip.file(relPath)) {
      const relXml = parseXml(await zip.file(relPath).async("string"));
      for (const rel of relXml.getElementsByTagName("Relationship")) {
        relMap.set(rel.getAttribute("Id"), resolvePptxPath(slidePath, rel.getAttribute("Target") ?? ""));
      }
    }

    const blocks = [];
    for (const sp of xml.getElementsByTagName("p:sp")) {
      const lines = extractParagraphs(sp);
      if (lines.length) blocks.push({ kind: "text", lines });
    }
    for (const tbl of xml.getElementsByTagName("a:tbl")) {
      const rows = [];
      for (const tr of tbl.getElementsByTagName("a:tr")) {
        const cells = [];
        for (const tc of tr.getElementsByTagName("a:tc")) {
          cells.push(extractParagraphs(tc).join(" "));
        }
        if (cells.length) rows.push(cells);
      }
      if (rows.length) blocks.push({ kind: "table", rows });
    }
    const images = [];
    for (const blip of xml.getElementsByTagName("a:blip")) {
      const rId = blip.getAttribute("r:embed") ?? blip.getAttributeNS("http://schemas.openxmlformats.org/officeDocument/2006/relationships", "embed");
      const target = relMap.get(rId);
      if (!target || !zip.file(target)) continue;
      try {
        const b64 = await zip.file(target).async("base64");
        images.push(`data:${mimeFromName(target)};base64,${b64}`);
      } catch {
        // 忽略单张损坏或不支持的图片
      }
    }
    let notes = "";
    const notesPath = `ppt/notesSlides/notesSlide${number}.xml`;
    if (zip.file(notesPath)) {
      const notesXml = parseXml(await zip.file(notesPath).async("string"));
      notes = extractParagraphs(notesXml).join("\n");
    }
    slides.push({ number, blocks, images, notes });
  }
  return slides;
}

function mountPptx(container, file, session) {
  let mode = file.libreoffice ? "pdf" : "outline";
  const root = h("div.viewer-stack");
  container.replaceChildren(root);

  const toggle = () => file.libreoffice
    ? button(mode === "pdf" ? "文本大纲" : "LibreOffice PDF", () => { mode = mode === "pdf" ? "outline" : "pdf"; render(); })
    : null;

  async function render() {
    if (mode === "pdf") {
      root.replaceChildren(pdfFrame(officePdfUrl(session, file.path, file.stamp), session, file.path, [toggle()]));
      return;
    }
    const bar = h("div.viewer-toolbar", {},
      h("span.dim.viewer-meta", {}, "幻灯片大纲"),
      h("span.spacer"),
      toggle());
    root.replaceChildren(bar, loadingNote("正在解析幻灯片…"));
    try {
      const buffer = await fetchBuffer(fileUrl(session, file.path, file.stamp));
      const slides = await parsePptxSlides(buffer);
      if (!root.isConnected) return;
      if (!slides.length) {
        root.replaceChildren(bar, emptyNote("没有找到幻灯片内容"));
        return;
      }
      const list = h("div.pptx-list", {}, ...slides.map((slide) => {
        const body = [];
        slide.blocks.forEach((block, index) => {
          if (block.kind === "table") {
            body.push(h("div.table-wrap", {}, h("table.pptx-table", {},
              h("tbody", {}, ...block.rows.map((row, ri) =>
                h("tr", {}, ...row.map((cell) => h(ri === 0 ? "th" : "td", {}, cell))))))));
          } else {
            const [first, ...rest] = block.lines;
            body.push(index === 0 ? h("h3.pptx-title", {}, first) : h("p", {}, first));
            for (const line of rest) body.push(h("p", {}, line));
          }
        });
        if (slide.images.length) {
          body.push(h("div.pptx-images", {}, ...slide.images.map((src) => h("img", { src, alt: `幻灯片 ${slide.number} 图片` }))));
        }
        if (slide.notes) {
          body.push(h("details.pptx-notes", {}, h("summary", {}, "演讲者备注"), h("p.prewrap.dim", {}, slide.notes)));
        }
        return h("article.pptx-slide", {},
          h("header.dim", {}, `第 ${slide.number} 页`),
          ...(body.length ? body : [h("p.dim", {}, "（空白页）")]));
      }));
      bar.firstChild.textContent = `共 ${slides.length} 页幻灯片`;
      root.replaceChildren(bar, list);
    } catch (error) {
      if (root.isConnected) root.replaceChildren(bar, errorNote(`幻灯片解析失败：${error.message}`, session, file.path));
    }
  }

  render();
}

// ---- 图片 / SVG ------------------------------------------------------------------

function mountImage(container, file, session) {
  const url = fileUrl(session, file.path, file.stamp);
  let zoom = null; // null 表示适应窗口
  const dimInfo = h("span.dim.viewer-meta", {}, formatSize(file.size));
  const zoomLabel = h("span.dim.viewer-meta", {}, "适应");
  const img = h("img.viewer-image", { src: url, alt: file.path });
  const stage = h("div.viewer-image-stage", {}, img);

  const applyZoom = (next) => {
    zoom = next === null ? null : Math.min(8, Math.max(0.1, Math.round(next * 100) / 100));
    if (zoom === null) {
      img.classList.add("fit");
      img.style.width = "";
      zoomLabel.textContent = "适应";
    } else {
      img.classList.remove("fit");
      img.style.width = img.naturalWidth ? `${Math.round(img.naturalWidth * zoom)}px` : `${Math.round(zoom * 100)}%`;
      zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
    }
  };
  applyZoom(null);

  img.onload = () => {
    dimInfo.textContent = `${img.naturalWidth} × ${img.naturalHeight} · ${formatSize(file.size)}`;
    if (zoom !== null) applyZoom(zoom);
  };
  img.ondblclick = () => applyZoom(zoom === null ? 1 : null);
  stage.addEventListener("wheel", (event) => {
    if (!event.ctrlKey && !event.metaKey) return;
    event.preventDefault();
    const base = zoom ?? (img.naturalWidth ? img.clientWidth / img.naturalWidth : 1);
    applyZoom(base * (event.deltaY < 0 ? 1.15 : 1 / 1.15));
  }, { passive: false });

  const step = (factor) => {
    const base = zoom ?? (img.naturalWidth ? img.clientWidth / img.naturalWidth : 1);
    applyZoom(base * factor);
  };
  const bar = h("div.viewer-toolbar", {},
    button("−", () => step(1 / 1.25), { title: "缩小", ariaLabel: "缩小" }),
    zoomLabel,
    button("+", () => step(1.25), { title: "放大", ariaLabel: "放大" }),
    button("适应", () => applyZoom(null)),
    button("1:1", () => applyZoom(1)),
    h("span.spacer"),
    dimInfo,
    h("a.button", { href: url, target: "_blank", rel: "noopener noreferrer" }, "原图"));
  container.replaceChildren(h("div.viewer-stack", {}, bar, stage));
}

// ---- 压缩包清单 ------------------------------------------------------------------

function mountArchive(container, file, session) {
  const archive = file.archive ?? { entries: [], totalEntries: 0, totalSize: 0, truncated: false };
  const filter = h("input.sheet-search", { type: "search", placeholder: "过滤包内文件…", ariaLabel: "过滤包内文件" });
  const summary = `${archive.totalEntries} 项 · 解压后 ${formatSize(archive.totalSize)}` +
    (archive.totalCompressed != null ? ` · 压缩后 ${formatSize(archive.totalCompressed)}` : "") +
    (archive.truncated ? "（仅显示前 500 项）" : "");
  const tbody = h("tbody");
  const draw = () => {
    const q = filter.value.trim().toLowerCase();
    const rows = q ? archive.entries.filter((e) => e.name.toLowerCase().includes(q)) : archive.entries;
    tbody.replaceChildren(...rows.map((e) => h("tr", {},
      h("td.archive-name", {}, h("span.archive-name-inner", {}, e.folder ? icon("folder") : icon("file"), h("span", {}, e.name))),
      h("td.num", {}, e.folder ? "—" : formatSize(e.size)),
      archive.totalCompressed != null ? h("td.num", {}, e.folder || e.compressed == null ? "—" : formatSize(e.compressed)) : null,
      h("td.dim", {}, e.mtime || ""))));
  };
  filter.addEventListener("input", draw);
  draw();
  const bar = h("div.viewer-toolbar", {},
    filter, h("span.spacer"), h("span.dim.viewer-meta", {}, summary));
  const table = h("table.archive-table", {},
    h("thead", {}, h("tr", {},
      h("th", {}, "路径"),
      h("th.num", {}, "大小"),
      archive.totalCompressed != null ? h("th.num", {}, "压缩后") : null,
      h("th", {}, "修改时间"))),
    tbody);
  container.replaceChildren(h("div.viewer-stack", {}, bar, h("div.archive-scroll", {}, table)));
}

// ---- 统一渲染入口 ----------------------------------------------------------------

export function renderFileBody(container, file, session, { raw = false, onOpenFile = null, locate = null } = {}) {
  const { kind, path } = file;
  if (kind === "spreadsheet") {
    const extraTools = file.libreoffice
      ? [button("LibreOffice PDF", () => {
          container.replaceChildren(pdfFrame(officePdfUrl(session, path, file.stamp), session, path, [
            button("表格预览", () => renderFileBody(container, file, session, { raw })),
          ]));
        })]
      : [];
    mountSpreadsheet(container, file, session, { extraTools });
    return;
  }
  if (kind === "csv" && !raw) {
    mountSpreadsheet(container, file, session);
    return;
  }
  if (kind === "docx") return mountDocx(container, file, session);
  if (kind === "pptx") return mountPptx(container, file, session);
  if (kind === "office") {
    if (file.libreoffice) {
      container.replaceChildren(pdfFrame(officePdfUrl(session, path, file.stamp), session, path));
    } else {
      container.replaceChildren(errorNote("此 Office 格式需要本机安装 LibreOffice 才能在线预览", session, path));
    }
    return;
  }
  if (kind === "pdf") {
    container.replaceChildren(pdfFrame(fileUrl(session, path, file.stamp), session, path));
    return;
  }
  if (kind === "image" || (kind === "svg" && !raw)) return mountImage(container, file, session);
  if (kind === "audio") {
    const url = fileUrl(session, path, file.stamp);
    container.replaceChildren(h("div.viewer-media", {},
      h("b", {}, path.split("/").pop()),
      h("span.dim.viewer-meta", {}, formatSize(file.size)),
      h("audio", { controls: true, preload: "metadata", src: url })));
    return;
  }
  if (kind === "video") {
    const url = fileUrl(session, path, file.stamp);
    container.replaceChildren(h("div.viewer-media.video", {},
      h("video", { controls: true, preload: "metadata", src: url })));
    return;
  }
  if (kind === "html" && !raw) {
    const url = fileUrl(session, path, file.stamp);
    const bar = h("div.viewer-toolbar", {},
      h("span.dim.viewer-meta", {}, "沙箱预览（已禁用脚本）"),
      h("span.spacer"),
      h("a.button", { href: url, target: "_blank", rel: "noopener noreferrer" }, "新标签页打开"));
    container.replaceChildren(h("div.viewer-stack", {}, bar, h("iframe.viewer-frame.html-frame", { sandbox: "", src: url, title: path })));
    return;
  }
  if (kind === "archive") return mountArchive(container, file, session);
  if (kind === "message") {
    container.replaceChildren(emptyNote(file.text));
    return;
  }
  if (kind === "markdown" && !raw) {
    const doc = h("div.markdown.document", { innerHTML: markdown(file.text ?? "") });
    const slashIdx = path.lastIndexOf("/");
    const baseDir = slashIdx >= 0 ? path.slice(0, slashIdx) : "";
    bindLocalMarkdownImages(doc, session, { baseDir, stamp: file.stamp });
    doc.addEventListener("click", (event) => {
      const preview = event.target.closest?.("[data-preview]");
      if (preview) {
        event.preventDefault();
        onOpenFile?.(preview.dataset.preview);
        return;
      }
      const trigger = event.target.closest?.("[data-download]");
      if (trigger) {
        event.preventDefault();
        downloadPath(session, trigger.dataset.download);
        return;
      }
      const localLink = event.target.closest?.("a[href]");
      if (localLink && localLinkCandidate(localLink.getAttribute("href") ?? "", baseDir) !== null) {
        event.preventDefault();
        toast("工作区内未找到该文件", "warning");
        return;
      }
      const img = event.target.closest?.("img:not(.is-broken)");
      if (img && img.getAttribute("src") && !img.closest("a[href], button")) {
        event.preventDefault();
        openImageLightbox(img.src, {
          session,
          path: img.dataset.resolvedPath || "",
          onOpenFile,
        });
      }
    });
    container.replaceChildren(h("div.viewer-scroll", {}, doc));
    bindLocalMarkdownLinks(doc, session, { baseDir, locate });
    return;
  }
  container.replaceChildren(
    h("div.viewer-scroll", {},
      file.truncated ? h("p.warning", { style: "padding:6px 12px" }, "文件较大，只显示开头 1 MB；完整内容请下载") : "",
      file.text ? codeView(file.text, path) : emptyNote("空文件")));
}
