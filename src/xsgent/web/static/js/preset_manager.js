// 外观预设管理弹窗（0041 41-E：导入 JSON/ZIP、从图片创建头像组、刷新、导出与删除自定义预设）
import {
  currentSkin,
  getAvatarGroups,
  getCatalog,
  getSkins,
  onCatalogChange,
  refreshCatalog,
  setSkin,
} from "./appearance.js";
import { processImageFile } from "./avatars.js";
import { confirmBox, modal } from "./dialogs.js";
import {
  MAX_AVATAR_ITEMS_PER_GROUP,
  MAX_IMPORT_ZIP_BYTES,
  RESERVED_AVATAR_IDS,
  buildAvatarPackManifest,
  buildStoredZip,
  dataUrlToImageAsset,
  defaultAvatarLabel,
  formatPresetError,
  resolveImportContentType,
  slugifyAvatarItemId,
  slugifyPresetId,
} from "./preset_pack.js";
import { h, icon } from "./util.js";

/** 从 Content-Disposition 响应头安全提取下载文件名。 */
function parseDownloadFilename(header, fallback) {
  const match = /filename="([^"]+)"/i.exec(String(header || ""));
  return match?.[1] || fallback;
}

/** 尝试解析 JSON 响应体，失败返回 null。 */
async function readJsonSafe(response) {
  try {
    return await response.json();
  } catch {
    return null;
  }
}

/**
 * 打开「管理预设」弹窗。
 * @param {{ initialTab?: "skins" | "avatars" }} [options]
 */
export function openPresetManagerDialog({ initialTab = "skins" } = {}) {
  const existing = document.querySelector("dialog.preset-manager-dialog[open]");
  if (existing) return existing;
  let needsRefresh = false;
  let activeTab = initialTab === "avatars" ? "avatars" : "skins";
  let busy = false;
  let mutationPending = false;
  let creatorOpen = false;
  /** @type {File[]} */
  let selectedImages = [];
  /** @type {{ kind: "skin" | "avatars", id: string, name: string } | null} */
  let recentImport = null;

  const tabs = h("div.avatar-tabs.preset-mgr-tabs", { role: "tablist", ariaLabel: "预设分类" });
  const noticeSlot = h("div.preset-mgr-notice-slot");
  // 原生 dialog 在 top layer，页面级 toast 可能被遮住；反馈放在当前弹窗内。
  const statusSlot = h("div.preset-mgr-status", { role: "status", ariaLive: "polite" });
  const report = (message, level = "info") => {
    statusSlot.textContent = message;
    statusSlot.classList.toggle("is-error", level === "error");
  };
  const warningsSlot = h("div.preset-mgr-warnings-slot");
  const creatorSlot = h("div.preset-mgr-creator-slot");
  const listSlot = h("div.preset-mgr-list");

  const importBtn = h("button.primary", { type: "button" }, icon("upload"), h("span", {}, "导入 JSON / ZIP"));
  const createGroupBtn = h("button", { type: "button" }, icon("plus"), h("span", {}, "从图片创建头像组"));
  const refreshBtn = h("button", { type: "button", title: "重新扫描预设目录", ariaLabel: "刷新预设目录" }, icon("refresh"), h("span", {}, "刷新"));

  const importInput = h("input", {
    type: "file",
    accept: ".json,.zip,application/json,application/zip,application/x-zip-compressed",
    hidden: true,
    onchange: async () => {
      const file = importInput.files?.[0];
      importInput.value = "";
      if (file) await handleImportFile(file);
    },
  });

  const groupNameInput = h("input", {
    type: "text",
    placeholder: "头像组名称，例如：我的猫咪",
    maxLength: 48,
    ariaLabel: "头像组名称",
  });
  const groupDescInput = h("input", {
    type: "text",
    placeholder: "简短说明（可选）",
    maxLength: 160,
    ariaLabel: "头像组说明",
  });
  const pickImagesBtn = h("button", { type: "button" }, icon("plus"), h("span", {}, "选择图片（可多选）"));
  const selectedSummary = h("span.dim.preset-mgr-picked-info", {}, "尚未选择图片");
  const submitGroupBtn = h("button.primary", { type: "button", disabled: true }, "创建并导入");
  const cancelGroupBtn = h("button", { type: "button" }, "收起");

  const imagesInput = h("input", {
    type: "file",
    accept: "image/png,image/jpeg,image/webp,image/gif",
    multiple: true,
    hidden: true,
    onchange: () => {
      const files = [...(imagesInput.files || [])];
      imagesInput.value = "";
      if (!files.length) return;
      if (files.length > MAX_AVATAR_ITEMS_PER_GROUP) {
        report(`单组最多支持 ${MAX_AVATAR_ITEMS_PER_GROUP} 张头像，请减少选择数量`, "error");
        return;
      }
      selectedImages = files;
      syncCreatorControls();
    },
  });

  const syncCreatorControls = () => {
    const count = selectedImages.length;
    selectedSummary.textContent = count
      ? `已选 ${count} 张图片（将自动裁剪为 ≤256×256 正方形）`
      : "尚未选择图片";
    const canSubmit = !busy && !needsRefresh && count > 0 && Boolean(groupNameInput.value.trim());
    submitGroupBtn.disabled = !canSubmit;
    pickImagesBtn.disabled = busy;
    groupNameInput.disabled = busy;
    groupDescInput.disabled = busy;
    cancelGroupBtn.disabled = busy;
  };

  groupNameInput.addEventListener("input", syncCreatorControls);
  pickImagesBtn.onclick = () => { if (!busy) imagesInput.click(); };
  cancelGroupBtn.onclick = () => {
    if (busy) return;
    creatorOpen = false;
    selectedImages = [];
    groupNameInput.value = "";
    groupDescInput.value = "";
    renderCreator();
  };

  const setBusy = (next) => {
    busy = next;
    if (next) statusSlot.textContent = "";
    importBtn.disabled = next || needsRefresh;
    createGroupBtn.disabled = next || needsRefresh;
    refreshBtn.disabled = next;
    syncCreatorControls();
    for (const btn of listSlot.querySelectorAll("button")) {
      if (btn.dataset.alwaysDisabled === "true") continue;
      btn.disabled = next || needsRefresh;
    }
    for (const btn of noticeSlot.querySelectorAll("button")) {
      btn.disabled = next || needsRefresh;
    }
  };

  const renderNotice = () => {
    if (needsRefresh) {
      noticeSlot.replaceChildren(h("div.preset-mgr-notice", { role: "status" },
        "预设操作结果或目录尚未确认，请先刷新目录；不要重复提交。"));
      return;
    }
    if (!recentImport) {
      noticeSlot.replaceChildren();
      return;
    }
    const item = recentImport;
    if (!(item.kind === "skin" ? getSkins() : getAvatarGroups()).some((p) => p.id === item.id)) {
      recentImport = null;
      noticeSlot.replaceChildren();
      return;
    }
    const isSkin = item.kind === "skin";
    const applyBtn = isSkin
      ? h("button.primary.preset-mgr-mini-btn", {
          type: "button",
          disabled: busy || needsRefresh,
          onclick: () => {
            if (busy || needsRefresh || !getSkins().some((s) => s.id === item.id)) {
              report("皮肤已不可用，请刷新目录", "error");
              return;
            }
            setSkin(item.id);
            report(`已应用皮肤「${item.name}」`);
            recentImport = null;
            renderNotice();
            renderList();
          },
        }, "立即应用")
      : null;
    const dismissBtn = h("button.preset-mgr-mini-btn", {
      type: "button",
      disabled: busy || needsRefresh,
      onclick: () => {
        recentImport = null;
        renderNotice();
      },
    }, "关闭提示");
    noticeSlot.replaceChildren(
      h("div.preset-mgr-notice", { role: "status" },
        h("span", {}, isSkin
          ? `已导入皮肤「${item.name}」，当前外观未自动切换。`
          : `已导入头像组「${item.name}」，现在可在身份与头像弹窗中使用。`),
        h("div.preset-mgr-notice-actions", {}, applyBtn, dismissBtn))
    );
  };

  const renderWarnings = () => {
    const warnings = getCatalog().warnings || [];
    if (!warnings.length) {
      warningsSlot.replaceChildren();
      return;
    }
    warningsSlot.replaceChildren(
      h("details.preset-mgr-warnings", {},
        h("summary", {}, `检测到 ${warnings.length} 条预设目录告警（已跳过异常项，不影响其他预设）`),
        h("ul", {},
          ...warnings.map((w) =>
            h("li", {},
              h("code", {}, `${w.kind}/${w.id || "?"}`),
              "：",
              w.message))))
    );
  };

  const renderCreator = () => {
    if (!creatorOpen) {
      creatorSlot.replaceChildren();
      return;
    }
    syncCreatorControls();
    creatorSlot.replaceChildren(
      h("div.preset-mgr-creator", {},
        h("div.preset-mgr-creator-title", {}, "从本地图片创建头像组"),
        h("div.preset-mgr-creator-fields", {}, groupNameInput, groupDescInput),
        h("div.preset-mgr-creator-row", {}, pickImagesBtn, selectedSummary),
        h("div.preset-mgr-creator-actions", {}, cancelGroupBtn, submitGroupBtn))
    );
  };

  const refreshAfterWrite = async () => {
    needsRefresh = true;
    try {
      await refreshCatalog({ afterMutation: true, requireSuccess: true });
      needsRefresh = false;
    } finally {
      syncView();
    }
  };

  const mutate = async (url, init, expectedKind, expectedId = null) => {
    mutationPending = true;
    const response = await fetch(url, {
      ...init, credentials: "same-origin", signal: AbortSignal.timeout(45000),
    });
    const payload = await readJsonSafe(response);
    if (!response.ok) {
      // 5xx/timeout 可能发生在服务器已落盘之后，不能直接报告失败。
      if (response.status >= 500 || response.status === 408) {
        throw new Error("服务器未能确认操作结果");
      }
      mutationPending = false;
      report(formatPresetError(response.status, payload, "预设操作被拒绝"), "error");
      return null;
    }
    if (!payload || (payload.kind !== "skin" && payload.kind !== "avatars") ||
        (expectedKind && payload.kind !== expectedKind) ||
        typeof payload.id !== "string" || !/^[a-z0-9][a-z0-9_-]{0,47}$/.test(payload.id) ||
        (expectedId && expectedId !== payload.id) || typeof payload.revision !== "string") {
      throw new Error("服务器返回的操作结果不完整");
    }
    mutationPending = false;
    return payload;
  };

  const handleWriteError = async (error, fallback) => {
    if (mutationPending) {
      mutationPending = false;
      recentImport = null;
      try { await refreshAfterWrite(); } catch { /* 保留刷新门禁 */ }
      report("操作结果未知，请核对最新目录后再决定是否重试", "error");
    } else if (needsRefresh) {
      report("操作已获服务器确认，但目录刷新失败，请点击刷新", "error");
    } else {
      report(error?.message || fallback, "error");
    }
  };

  const handleImportFile = async (file) => {
    if (busy || needsRefresh) return;
    const contentType = resolveImportContentType(file.name, file.type);
    if (!contentType) {
      report("仅支持 .json（皮肤）或 .zip（预设包）文件", "error");
      return;
    }
    const limit = contentType === "application/json" ? 64 * 1024 : MAX_IMPORT_ZIP_BYTES;
    if (file.size > limit) {
      report("预设文件超过大小上限", "error");
      return;
    }
    setBusy(true);
    try {
      const response = await mutate("/api/presets/import", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": contentType },
        body: file,
      }, contentType === "application/json" ? "skin" : null);
      if (!response) return;
      const payload = response;
      await refreshAfterWrite();
      const importedKind = payload?.kind === "avatars" ? "avatars" : "skin";
      const importedId = String(payload?.id || "");
      const displayName = importedKind === "skin"
        ? (getSkins().find((s) => s.id === importedId)?.name || importedId)
        : (getAvatarGroups().find((g) => g.id === importedId)?.name || importedId);
      activeTab = importedKind === "avatars" ? "avatars" : "skins";
      recentImport = { kind: importedKind, id: importedId, name: displayName };
      report(`已导入${importedKind === "skin" ? "皮肤" : "头像组"}「${displayName}」`);
      syncView();
    } catch (error) {
      await handleWriteError(error, "导入预设失败");
    } finally {
      setBusy(false);
    }
  };

  const handleCreateAvatarGroup = async () => {
    if (busy || needsRefresh) return;
    const name = groupNameInput.value.trim();
    const description = groupDescInput.value.trim();
    if (!name) {
      report("请输入头像组名称", "error");
      groupNameInput.focus();
      return;
    }
    if (!selectedImages.length) {
      report("请至少选择一张图片", "error");
      return;
    }
    setBusy(true);
    try {
      await refreshCatalog({ requireSuccess: true });
      const existingIds = new Set(getAvatarGroups().map((g) => g.id));
      const groupId = slugifyPresetId(name, {
        fallbackPrefix: "avatars",
        existingIds,
        reservedIds: RESERVED_AVATAR_IDS,
      });
      /** @type {Set<string>} */
      const usedItemIds = new Set();
      /** @type {Array<{ id: string, label: string, file: string }>} */
      const manifestItems = [];
      /** @type {Array<{ name: string, data: Uint8Array }>} */
      const zipEntries = [];

      let imageBytes = 0;
      for (let i = 0; i < selectedImages.length; i++) {
        const file = selectedImages[i];
        const croppedDataUrl = await processImageFile(file);
        const { ext, bytes } = dataUrlToImageAsset(croppedDataUrl);
        imageBytes += bytes.length;
        if (imageBytes > MAX_IMPORT_ZIP_BYTES) throw new Error("头像组超过 ZIP 大小上限，请减少图片");
        const itemId = slugifyAvatarItemId(file.name, i, usedItemIds);
        const filename = `${itemId}.${ext}`;
        manifestItems.push({
          id: itemId,
          label: defaultAvatarLabel(file.name, i),
          file: filename,
        });
        zipEntries.push({ name: filename, data: bytes });
      }

      const manifest = buildAvatarPackManifest({
        id: groupId,
        name,
        description,
        items: manifestItems,
      });
      const manifestBytes = new TextEncoder().encode(JSON.stringify(manifest, null, 2));
      const zipBytes = buildStoredZip([
        { name: "manifest.json", data: manifestBytes },
        ...zipEntries,
      ]);

      const response = await mutate("/api/presets/import", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/zip" },
        body: zipBytes,
      }, "avatars", groupId);
      if (!response) return;
      creatorOpen = false;
      selectedImages = [];
      groupNameInput.value = "";
      groupDescInput.value = "";
      activeTab = "avatars";
      await refreshAfterWrite();
      recentImport = { kind: "avatars", id: groupId, name };
      report(`已创建头像组「${name}」（${manifestItems.length} 张）`);
      syncView();
    } catch (error) {
      await handleWriteError(error, "创建头像组失败");
    } finally {
      setBusy(false);
    }
  };

  const handleExport = async (kind, id) => {
    if (busy || needsRefresh) return;
    setBusy(true);
    try {
      const response = await fetch(`/api/presets/${kind}/${encodeURIComponent(id)}/export`, {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        signal: AbortSignal.timeout(45000),
      });
      if (!response.ok) {
        const payload = await readJsonSafe(response);
        report(formatPresetError(response.status, payload, "导出预设失败"), "error");
        return;
      }
      const blob = await response.blob();
      const fallbackName = `${id}.${kind === "skin" ? "json" : "zip"}`;
      const filename = parseDownloadFilename(response.headers.get("content-disposition"), fallbackName);
      const url = URL.createObjectURL(blob);
      try {
        const link = h("a", { href: url, download: filename, hidden: true });
        document.body.append(link);
        link.click();
        link.remove();
      } finally {
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
      report(`已导出 ${filename}`);
    } catch (error) {
      report(error?.message || "导出预设失败", "error");
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (kind, item) => {
    if (busy || needsRefresh || !item.deletable) return;
    const hint = kind === "skin"
      ? `确定删除自定义皮肤「${item.name}」（${item.id}）？\n如果它当前正在使用，界面会自动回退到同明暗模式的默认皮肤。`
      : `确定删除自定义头像组「${item.name}」（${item.id}）？\n已设为当前「我的」或「助手」的头像不会受影响。`;
    setBusy(true);
    try {
      const confirmed = await confirmBox(hint, "删除");
      if (!confirmed || !box.isConnected) return;
      const response = await mutate(`/api/presets/${kind}/${encodeURIComponent(item.id)}`, {
        method: "DELETE",
        credentials: "same-origin",
      }, kind, item.id);
      if (!response) return;
      if (recentImport && recentImport.kind === kind && recentImport.id === item.id) {
        recentImport = null;
      }
      await refreshAfterWrite();
      report(`已删除${kind === "skin" ? "皮肤" : "头像组"}「${item.name}」`);
      syncView();
    } catch (error) {
      await handleWriteError(error, "删除预设失败");
    } finally {
      setBusy(false);
    }
  };

  const handleRefresh = async () => {
    if (busy) return;
    setBusy(true);
    try {
      await refreshCatalog({ afterMutation: true, requireSuccess: true });
      needsRefresh = false;
      report("已刷新预设目录");
      syncView();
    } catch (error) {
      needsRefresh = true;
      syncView();
      report(error.message, "error");
    } finally {
      setBusy(false);
    }
  };

  const renderSkinRows = () => {
    const skins = getSkins();
    const activeId = currentSkin().id;
    if (!skins.length) {
      return [h("div.dim.preset-mgr-empty", {}, "暂无可用皮肤预设")];
    }
    return skins.map((skin) => {
      const isActive = skin.id === activeId;
      const applyBtn = h("button.preset-mgr-mini-btn" + (isActive ? "" : ".primary"), {
        type: "button",
        disabled: busy || needsRefresh || isActive,
        "data-always-disabled": isActive ? "true" : undefined,
        onclick: () => {
          if (busy || needsRefresh) return;
          setSkin(skin.id);
          renderList();
        },
      }, isActive ? "当前使用" : "应用");
      const exportBtn = h("button.preset-mgr-mini-btn", {
        type: "button",
        disabled: busy || needsRefresh,
        title: `导出皮肤 ${skin.name}`,
        onclick: () => handleExport("skin", skin.id),
      }, "导出");
      const deleteBtn = skin.deletable
        ? h("button.preset-mgr-mini-btn.danger", {
            type: "button",
            disabled: busy || needsRefresh,
            title: `删除自定义皮肤 ${skin.name}`,
            onclick: () => handleDelete("skin", skin),
          }, "删除")
        : null;
      return h("div.preset-mgr-item" + (isActive ? ".is-active" : ""), { "data-preset-id": skin.id },
        h("span.skin-swatches", { ariaHidden: "true" },
          ...skin.swatches.slice(0, 4).map((hex) => h("span.skin-swatch", { style: `background:${hex}` }))),
        h("div.preset-mgr-meta", {},
          h("div.preset-mgr-title-row", {},
            h("span.preset-mgr-name", {}, skin.name),
            h("span.skin-badge", {}, skin.mode === "dark" ? "深色" : "浅色"),
            skin.variant === "comic" ? h("span.skin-badge", {}, "漫画") : null,
            h("span.skin-badge" + (skin.origin === "user" ? ".is-user" : ""), {}, skin.origin === "user" ? "自定义" : "内置")),
          h("div.preset-mgr-sub", {}, skin.description || skin.id)),
        h("div.preset-mgr-actions", {}, applyBtn, exportBtn, deleteBtn));
    });
  };

  const renderAvatarGroupRows = () => {
    const groups = getAvatarGroups();
    if (!groups.length) {
      return [h("div.dim.preset-mgr-empty", {}, "暂无可用头像组，可点击上方「从图片创建头像组」添加")];
    }
    return groups.map((group) => {
      const thumbs = h("div.preset-mgr-thumbs", { ariaHidden: "true" },
        ...group.items.slice(0, 4).map((item) =>
          h("img", {
            src: item.assetUrl,
            alt: "",
            loading: "lazy",
            draggable: false,
            onerror: (e) => { e.currentTarget.style.display = "none"; },
          })));
      const exportBtn = h("button.preset-mgr-mini-btn", {
        type: "button",
        disabled: busy || needsRefresh,
        title: `导出头像组 ${group.name}`,
        onclick: () => handleExport("avatars", group.id),
      }, "导出");
      const deleteBtn = group.deletable
        ? h("button.preset-mgr-mini-btn.danger", {
            type: "button",
            disabled: busy || needsRefresh,
            title: `删除自定义头像组 ${group.name}`,
            onclick: () => handleDelete("avatars", group),
          }, "删除")
        : null;
      return h("div.preset-mgr-item", { "data-preset-id": group.id },
        thumbs,
        h("div.preset-mgr-meta", {},
          h("div.preset-mgr-title-row", {},
            h("span.preset-mgr-name", {}, group.name),
            h("span.skin-badge", {}, `${group.items.length} 张`),
            h("span.skin-badge" + (group.origin === "user" ? ".is-user" : ""), {}, group.origin === "user" ? "自定义" : "内置")),
          h("div.preset-mgr-sub", {}, group.description || group.id)),
        h("div.preset-mgr-actions", {}, exportBtn, deleteBtn));
    });
  };

  const renderList = () => {
    listSlot.replaceChildren(...(activeTab === "skins" ? renderSkinRows() : renderAvatarGroupRows()));
  };

  const syncView = () => {
    const skinCount = getSkins().length;
    const groupCount = getAvatarGroups().length;
    tabs.replaceChildren(
      ...[
        { key: "skins", label: `皮肤预设（${skinCount}）` },
        { key: "avatars", label: `头像组（${groupCount}）` },
      ].map(({ key, label }) =>
        h("button.avatar-tab" + (key === activeTab ? ".active" : ""), {
          type: "button",
          role: "tab",
          ariaSelected: String(key === activeTab),
          onclick: () => {
            if (activeTab === key) return;
            activeTab = key;
            syncView();
          },
        }, label))
    );
    renderNotice();
    renderWarnings();
    renderCreator();
    renderList();
  };

  importBtn.onclick = () => { if (!busy) importInput.click(); };
  createGroupBtn.onclick = () => {
    if (busy) return;
    creatorOpen = !creatorOpen;
    renderCreator();
    if (creatorOpen) groupNameInput.focus();
  };
  submitGroupBtn.onclick = () => handleCreateAvatarGroup();
  refreshBtn.onclick = () => handleRefresh();

  const closeBtn = h("button", { type: "button", onclick: () => box.leave() }, "关闭");

  const box = modal(
    "管理外观预设",
    [
      h("div.preset-mgr-toolbar", {}, importBtn, createGroupBtn, refreshBtn),
      noticeSlot,
      statusSlot,
      warningsSlot,
      creatorSlot,
      tabs,
      listSlot,
      importInput,
      imagesInput,
    ],
    { className: "preset-manager-dialog", dismiss: true, guard: () => !busy, buttons: [closeBtn] }
  );

  const onSkinChanged = () => {
    if (box.isConnected && activeTab === "skins") renderList();
  };
  const unsubCatalog = onCatalogChange(() => {
    if (box.isConnected) syncView();
  });
  window.addEventListener("xsgent:skin-change", onSkinChanged);
  box.addEventListener("close", () => {
    unsubCatalog();
    window.removeEventListener("xsgent:skin-change", onSkinChanged);
  }, { once: true });

  syncView();
  void handleRefresh();
  return box;
}
