// 外观预设目录加载与 DOM 皮肤协调器（0041 41-C：唯一写 data-skin / data-theme / data-variant 的入口）
import {
  DEFAULT_LIGHT_SKIN,
  DEFAULT_SKIN,
  LEGACY_SKIN_MAP,
  buildApplyPlan,
  createCatalogState,
  getSkinById,
  reconcileActiveSkin,
  resolveInitialSkin,
  resolveThemeTarget,
  shouldAcceptCatalogReply,
} from "./skin_state.js";
import { store } from "./util.js";

let catalog = createCatalogState(null);
let catalogSeq = 0;
let pendingCatalog = null;

let activeFingerprint = "";
/** @type {Set<(next: import("./skin_state.js").AppearanceCatalog) => void>} */
const catalogListeners = new Set();

function notifyCatalogListeners() {
  for (const listener of catalogListeners) {
    try {
      listener(catalog);
    } catch {
      // 单个监听器失败不影响其他视图刷新
    }
  }
}

/** 订阅预设目录变更，返回取消订阅函数。 */
export function onCatalogChange(listener) {
  catalogListeners.add(listener);
  return () => catalogListeners.delete(listener);
}

/** 获取当前只读目录快照。 */
export function getCatalog() {
  return catalog;
}

/** 获取当前可用皮肤列表。 */
export function getSkins() {
  return catalog.skins;
}

/** 获取当前可用头像组列表。 */
export function getAvatarGroups() {
  return catalog.avatarGroups;
}

/** 获取当前生效的皮肤对象（未知时回退到安全默认）。 */
export function currentSkin() {
  const rootEl = document.documentElement;
  const fallbackMode = rootEl.dataset.theme === "light" ? "light" : "dark";
  return getSkinById(rootEl.dataset.skin, catalog, fallbackMode);
}

/**
 * 同步写入 DOM data-* 属性并在指纹变化时触发一次 xsgent:skin-change。
 * 仅在 persist=true（用户主动切换）时更新 localStorage。
 */
export function setSkin(id, { persist = true } = {}) {
  const rootEl = document.documentElement;
  const fallbackMode = rootEl.dataset.theme === "light" ? "light" : "dark";
  const plan = buildApplyPlan(id, catalog, {
    previousFingerprint: activeFingerprint,
    fallbackMode,
  });

  if (persist) {
    for (const [key, value] of Object.entries(plan.storageUpdates)) {
      store(key, value);
    }
  }

  const domDiffers =
    rootEl.dataset.skin !== plan.dataset.skin ||
    rootEl.dataset.theme !== plan.dataset.theme ||
    rootEl.dataset.variant !== plan.dataset.variant;

  if (!plan.changed && !domDiffers) {
    return { skin: plan.skin, changed: false };
  }

  for (const prop of plan.clearCssVars) {
    rootEl.style.removeProperty(prop);
  }
  rootEl.dataset.skin = plan.dataset.skin;
  rootEl.dataset.theme = plan.dataset.theme;
  rootEl.dataset.variant = plan.dataset.variant;
  for (const [prop, val] of Object.entries(plan.cssVars)) {
    rootEl.style.setProperty(prop, val);
  }
  activeFingerprint = plan.fingerprint;

  window.dispatchEvent(
    new CustomEvent("xsgent:skin-change", {
      detail: {
        skin: plan.skin.id,
        mode: plan.skin.mode,
        variant: plan.skin.variant,
      },
    })
  );
  return { skin: plan.skin, changed: true };
}

/** 按皮肤 ID、旧别名或 "dark" / "light" 切换主题。 */
export function setTheme(target) {
  const skin = resolveThemeTarget(target, {
    savedDark: store("skin-dark"),
    savedLight: store("skin-light"),
    catalog: catalog,
  });
  if (!skin) return null;
  return setSkin(skin.id, { persist: true });
}

/** 在深色与浅色模式之间切换。 */
export function toggleTheme() {
  return setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
}

/**
 * 首屏在 hello 之前立即应用本地已存皮肤（防闪烁），不写入 localStorage；
 * 待 /api/presets 返回后再与真实目录核对并收敛。
 */
export function initInitialSkin() {
  const savedSkin = store("skin");
  const savedTheme = store("theme");
  const rootEl = document.documentElement;

  const mappedSaved =
    typeof savedSkin === "string" && savedSkin
      ? (Object.hasOwn(LEGACY_SKIN_MAP, savedSkin) ? LEGACY_SKIN_MAP[savedSkin] : savedSkin)
      : null;

  if (mappedSaved && /^[a-z0-9][a-z0-9_-]{0,47}$/.test(mappedSaved) && !catalog.loaded) {
    const mode = savedTheme === "light" || mappedSaved === DEFAULT_LIGHT_SKIN ? "light" : "dark";
    rootEl.dataset.skin = mappedSaved;
    rootEl.dataset.theme = mode;
    rootEl.dataset.variant = mappedSaved === "p5r" ? "comic" : "standard";
    activeFingerprint = "";
    return;
  }

  const initial = resolveInitialSkin({ savedSkin, savedTheme, catalog });
  rootEl.dataset.skin = initial.id;
  rootEl.dataset.theme = initial.mode;
  rootEl.dataset.variant = initial.variant;
  activeFingerprint = "";
}

/**
 * 从 GET /api/presets 拉取最新目录快照（带序号防乱序，失败保留旧目录不白屏）。
 */
export async function refreshCatalog({ afterMutation = false, requireSuccess = false } = {}) {
  // 写入完成前发出的 GET 可能返回旧快照；等待它结束，再读取一次。
  if (afterMutation && pendingCatalog) await pendingCatalog;
  if (!pendingCatalog) {
    pendingCatalog = fetchCatalog().finally(() => { pendingCatalog = null; });
  }
  const success = await pendingCatalog;
  if (!success && requireSuccess) throw new Error("无法确认最新预设目录，请刷新重试");
  return catalog;
}

async function fetchCatalog() {
  const seq = ++catalogSeq;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch("/api/presets", {
      credentials: "same-origin",
      cache: "no-store",
      signal: controller.signal,
      headers: { Accept: "application/json" },
    });
    if (!response.ok) return false;
    const payload = await response.json();
    if (!shouldAcceptCatalogReply(catalogSeq, seq)) return false;
    if (!payload || typeof payload !== "object" || payload.schemaVersion !== 1 ||
        typeof payload.revision !== "string" || !Array.isArray(payload.skins) ||
        !Array.isArray(payload.avatarGroups) || !Array.isArray(payload.warnings)) {
      return false;
    }
    const changed = !catalog.loaded || catalog.revision !== payload.revision;
    catalog = createCatalogState(payload);
    {
      const rootEl = document.documentElement;
      const reconciled = reconcileActiveSkin({
        currentId: rootEl.dataset.skin,
        currentMode: rootEl.dataset.theme,
        savedSkin: store("skin"),
        savedDark: store("skin-dark"),
        savedLight: store("skin-light"),
        catalog: catalog,
      });
      for (const [key, value] of Object.entries(reconciled.repairedStorage)) {
        store(key, value);
      }
      setSkin(reconciled.skin.id, { persist: false });
    }
    if (changed) notifyCatalogListeners();
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timeout);
  }
}

export { DEFAULT_LIGHT_SKIN, DEFAULT_SKIN };

/** 当前是否处于漫画变体（所有 variant="comic" 皮肤共用，不再硬编码皮肤 ID）。 */
export function isCurrentComicVariant() {
  return document.documentElement.dataset.variant === "comic";
}
