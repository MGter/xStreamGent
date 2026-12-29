// @ts-check
// 外观预设目录与皮肤纯状态模块（0041 41-B：无 DOM/网络副作用，与 appearance.js 共享单一真源）

export const DEFAULT_SKIN = "nebula";
export const DEFAULT_LIGHT_SKIN = "prism";

/** @type {Readonly<Record<string, string>>} */
export const LEGACY_SKIN_MAP = Object.freeze({
  obsidian: "nebula",
  forest: "jade",
  charcoal: "dusk",
  twilight: "amethyst",
  oat: "prism",
  celadon: "prism",
});

/** @type {ReadonlySet<string>} */
export const ALLOWED_COLOR_TOKENS = Object.freeze(new Set([
  "bg",
  "sidebar",
  "surface",
  "card-inner",
  "boost",
  "raised",
  "inset",
  "fg",
  "dim",
  "primary",
  "on-primary",
  "accent",
  "blue",
  "purple",
  "avatar-bg-user",
  "bubble-assistant-bg",
  "bubble-user-bg",
  "bubble-user-fg",
  "line",
  "line-soft",
  "surface-2",
  "git-lane-0",
  "git-lane-1",
  "git-lane-2",
  "git-lane-3",
  "git-lane-4",
  "git-lane-5",
  "git-lane-6",
  "git-lane-7",
]));

/** @type {ReadonlySet<string>} */
export const ALLOWED_RADIUS_TOKENS = Object.freeze(new Set([
  "radius-xs",
  "radius",
  "radius-md",
  "radius-card",
  "radius-lg",
]));

/** @type {readonly string[]} */
export const ALL_ALLOWED_TOKEN_CSS_PROPS = Object.freeze([
  ...[...ALLOWED_COLOR_TOKENS].map((k) => `--${k}`),
  ...[...ALLOWED_RADIUS_TOKENS].map((k) => `--${k}`),
]);

const OPAQUE_COLOR_TOKENS = new Set(["bg", "fg", "dim", "primary", "on-primary", "accent", "blue", "purple", "bubble-user-fg"]);
const SAFE_HEX_RE = /^#[0-9a-fA-F]{6}$/;
const SAFE_RGBA_RE = /^rgba\(\s*(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\s*,\s*(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\s*,\s*(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\s*,\s*(0(?:\.\d{1,4})?|1(?:\.0{1,4})?)\s*\)$/;

/**
 * 校验并格式化单个受控 token 值，拒绝任何非法 CSS 表达式。
 * @param {string} key
 * @param {any} rawValue
 * @returns {string | null}
 */
export function formatTokenCssValue(key, rawValue) {
  if (ALLOWED_COLOR_TOKENS.has(key)) {
    if (typeof rawValue !== "string") return null;
    const trimmed = rawValue.trim();
    if (SAFE_HEX_RE.test(trimmed)) return trimmed.toLowerCase();
    if (!OPAQUE_COLOR_TOKENS.has(key) && SAFE_RGBA_RE.test(trimmed)) return trimmed;
    return null;
  }
  if (ALLOWED_RADIUS_TOKENS.has(key)) {
    if (typeof rawValue !== "number" || !Number.isFinite(rawValue)) return null;
    if (rawValue < 0 || rawValue > 24) return null;
    const rounded = Number.isInteger(rawValue) ? rawValue : Math.round(rawValue * 100) / 100;
    return `${rounded}px`;
  }
  return null;
}

/**
 * 将皮肤的受控 tokens 映射为安全的 CSS 变量字典（仅白名单键）。
 * @param {Record<string, string | number> | null | undefined} tokens
 * @returns {Record<string, string>}
 */
export function buildCssVariables(tokens) {
  /** @type {Record<string, string>} */
  const cssVars = {};
  if (!tokens || typeof tokens !== "object" || Array.isArray(tokens)) return cssVars;
  for (const [key, value] of Object.entries(tokens)) {
    const formatted = formatTokenCssValue(key, value);
    if (formatted !== null) {
      cssVars[`--${key}`] = formatted;
    }
  }
  return cssVars;
}

/**
 * @typedef {"dark" | "light"} SkinMode
 * @typedef {"standard" | "comic"} SkinVariant
 * @typedef {"builtin" | "user"} PresetOrigin
 * @typedef {{
 *   id: string,
 *   name: string,
 *   description: string,
 *   mode: SkinMode,
 *   variant: SkinVariant,
 *   order: number,
 *   swatches: string[],
 *   tokens: Record<string, string | number>,
 *   origin: PresetOrigin,
 *   deletable: boolean,
 * }} SkinPreset
 * @typedef {{
 *   id: string,
 *   label: string,
 *   assetUrl: string,
 * }} AvatarPresetItem
 * @typedef {{
 *   id: string,
 *   name: string,
 *   description: string,
 *   order: number,
 *   origin: PresetOrigin,
 *   deletable: boolean,
 *   items: AvatarPresetItem[],
 * }} AvatarGroupPreset
 * @typedef {{
 *   kind: string,
 *   origin: string,
 *   id: string,
 *   message: string,
 * }} PresetWarning
 * @typedef {{
 *   revision: string,
 *   skins: SkinPreset[],
 *   skinById: Map<string, SkinPreset>,
 *   avatarGroups: AvatarGroupPreset[],
 *   warnings: PresetWarning[],
 *   loaded: boolean,
 * }} AppearanceCatalog
 */

/** 目录不可用或首屏尚未加载时的最小安全回退（仅保留深/浅基底，不维护第二份完整列表）。 */
/** @type {readonly SkinPreset[]} */
export const FALLBACK_SKINS = Object.freeze([
  Object.freeze({
    id: DEFAULT_SKIN,
    name: "星云微光",
    description: "纯黑炭底 · 融合 B 同源青靛品红极光微光",
    mode: "dark",
    variant: "standard",
    order: 10,
    swatches: ["#0b0c10", "#22d3ee", "#6366f1", "#ec4899"],
    tokens: {},
    origin: "builtin",
    deletable: false,
  }),
  Object.freeze({
    id: DEFAULT_LIGHT_SKIN,
    name: "晨雾白昼",
    description: "纯净浅白底 · 底部极淡棱镜彩雾",
    mode: "light",
    variant: "standard",
    order: 70,
    swatches: ["#fafafa", "#0ea5e9", "#8b5cf6", "#f43f5e"],
    tokens: {},
    origin: "builtin",
    deletable: false,
  }),
]);

/**
 * 校验目录请求序号，拒绝迟到的旧响应覆盖较新目录。
 * @param {number} currentSeq
 * @param {number} replySeq
 * @returns {boolean}
 */
export function shouldAcceptCatalogReply(currentSeq, replySeq) {
  return Number(replySeq) === Number(currentSeq);
}

/**
 * @param {any} entry
 * @returns {SkinPreset | null}
 */
function normalizeSkinEntry(entry) {
  if (!entry || typeof entry !== "object") return null;
  const id = typeof entry.id === "string" ? entry.id.trim() : "";
  const name = typeof entry.name === "string" ? entry.name.trim() : "";
  const mode = entry.mode === "light" ? "light" : entry.mode === "dark" ? "dark" : null;
  if (!id || !name || !mode) return null;
  const variant = entry.variant === "comic" ? "comic" : "standard";
  const description = typeof entry.description === "string" ? entry.description : "";
  const order = Number.isInteger(entry.order) && entry.order >= 0 ? entry.order : 1000;
  const swatches = Array.isArray(entry.swatches)
    ? entry.swatches.filter((/** @type {any} */ c) => typeof c === "string" && /^#[0-9a-fA-F]{6}$/.test(c))
    : [];
  /** @type {Record<string, string | number>} */
  const tokens = {};
  if (entry.tokens && typeof entry.tokens === "object" && !Array.isArray(entry.tokens)) {
    for (const [k, v] of Object.entries(entry.tokens)) {
      if (typeof v === "string" || (typeof v === "number" && Number.isFinite(v))) {
        tokens[k] = v;
      }
    }
  }
  const origin = entry.origin === "user" ? "user" : "builtin";
  return {
    id,
    name,
    description,
    mode,
    variant,
    order,
    swatches: swatches.length ? swatches : mode === "light" ? ["#fafafa", "#0ea5e9"] : ["#0b0c10", "#22d3ee"],
    tokens,
    origin,
    deletable: origin === "user" && Boolean(entry.deletable),
  };
}

/**
 * @param {any} rawSkins
 * @returns {SkinPreset[]}
 */
export function normalizeSkinCatalog(rawSkins) {
  /** @type {SkinPreset[]} */
  const list = [];
  /** @type {Set<string>} */
  const seen = new Set();
  if (Array.isArray(rawSkins)) {
    for (const item of rawSkins) {
      const normalized = normalizeSkinEntry(item);
      if (normalized && !seen.has(normalized.id)) {
        seen.add(normalized.id);
        list.push(normalized);
      }
    }
  }
  for (const skin of FALLBACK_SKINS) {
    if (!seen.has(skin.id)) list.push({ ...skin, swatches: [...skin.swatches], tokens: { ...skin.tokens } });
  }
  return list.sort((a, b) => a.order - b.order || a.id.localeCompare(b.id));
}

/**
 * @param {any} rawGroups
 * @returns {AvatarGroupPreset[]}
 */
export function normalizeAvatarGroups(rawGroups) {
  if (!Array.isArray(rawGroups)) return [];
  /** @type {AvatarGroupPreset[]} */
  const groups = [];
  /** @type {Set<string>} */
  const seenGroups = new Set();
  for (const entry of rawGroups) {
    if (!entry || typeof entry !== "object") continue;
    const id = typeof entry.id === "string" ? entry.id.trim() : "";
    const name = typeof entry.name === "string" ? entry.name.trim() : "";
    if (!id || !name || seenGroups.has(id) || !Array.isArray(entry.items)) continue;
    /** @type {AvatarPresetItem[]} */
    const items = [];
    /** @type {Set<string>} */
    const seenItems = new Set();
    for (const item of entry.items) {
      if (!item || typeof item !== "object") continue;
      const itemId = typeof item.id === "string" ? item.id.trim() : "";
      const label = typeof item.label === "string" ? item.label.trim() : "";
      const assetUrl = typeof item.assetUrl === "string" ? item.assetUrl.trim() : "";
      if (!itemId || !label || !assetUrl || seenItems.has(itemId)) continue;
      seenItems.add(itemId);
      items.push({ id: itemId, label, assetUrl });
    }
    if (!items.length) continue;
    seenGroups.add(id);
    const origin = entry.origin === "user" ? "user" : "builtin";
    groups.push({
      id,
      name,
      description: typeof entry.description === "string" ? entry.description : "",
      order: Number.isInteger(entry.order) && entry.order >= 0 ? entry.order : 1000,
      origin,
      deletable: origin === "user" && Boolean(entry.deletable),
      items,
    });
  }
  return groups.sort((a, b) => a.order - b.order || a.id.localeCompare(b.id));
}

/**
 * 构建或更新只读外观目录状态。
 * @param {any} [rawCatalog]
 * @returns {AppearanceCatalog}
 */
export function createCatalogState(rawCatalog = null) {
  const loaded = Boolean(rawCatalog && typeof rawCatalog === "object" && Array.isArray(rawCatalog.skins));
  const skins = normalizeSkinCatalog(loaded ? rawCatalog.skins : null);
  const skinById = new Map(skins.map((skin) => [skin.id, skin]));
  const avatarGroups = loaded ? normalizeAvatarGroups(rawCatalog.avatarGroups) : [];
  /** @type {PresetWarning[]} */
  const warnings = loaded && Array.isArray(rawCatalog.warnings)
    ? rawCatalog.warnings
        .filter((/** @type {any} */ w) => w && typeof w === "object" && typeof w.message === "string")
        .map((/** @type {any} */ w) => ({
          kind: String(w.kind ?? ""),
          origin: String(w.origin ?? ""),
          id: String(w.id ?? ""),
          message: String(w.message ?? ""),
        }))
    : [];
  const revision = loaded && typeof rawCatalog.revision === "string" ? rawCatalog.revision : "";
  return { revision, skins, skinById, avatarGroups, warnings, loaded };
}

/**
 * 解析皮肤 ID（包含历史别名迁移）；不在目录中时返回 null。
 * @param {string | null | undefined} id
 * @param {AppearanceCatalog} catalog
 * @returns {string | null}
 */
export function resolveSkinId(id, catalog) {
  if (typeof id !== "string" || !id) return null;
  if (catalog.skinById.has(id)) return id;
  const mapped = Object.hasOwn(LEGACY_SKIN_MAP, id) ? LEGACY_SKIN_MAP[id] : null;
  if (mapped && catalog.skinById.has(mapped)) return mapped;
  return null;
}

/**
 * 获取指定明暗模式的默认皮肤。
 * @param {SkinMode} mode
 * @param {AppearanceCatalog} catalog
 * @returns {SkinPreset}
 */
export function defaultSkinForMode(mode, catalog) {
  const preferredId = mode === "light" ? DEFAULT_LIGHT_SKIN : DEFAULT_SKIN;
  const preferred = catalog.skinById.get(preferredId);
  if (preferred) return preferred;
  const sameMode = catalog.skins.find((skin) => skin.mode === mode);
  if (sameMode) return sameMode;
  return catalog.skinById.get(DEFAULT_SKIN) ?? catalog.skins[0] ?? FALLBACK_SKINS[0];
}

/**
 * 按 ID 获取已校验的皮肤对象，未知时回退到默认皮肤。
 * @param {string | null | undefined} id
 * @param {AppearanceCatalog} catalog
 * @param {SkinMode} [fallbackMode]
 * @returns {SkinPreset}
 */
export function getSkinById(id, catalog, fallbackMode = "dark") {
  const resolved = resolveSkinId(id, catalog);
  if (resolved) {
    const found = catalog.skinById.get(resolved);
    if (found) return found;
  }
  return defaultSkinForMode(fallbackMode, catalog);
}

/**
 * 根据本地存储决定初始皮肤。
 * @param {{
 *   savedSkin?: string | null,
 *   savedTheme?: string | null,
 *   catalog: AppearanceCatalog,
 * }} params
 * @returns {SkinPreset}
 */
export function resolveInitialSkin({ savedSkin, savedTheme, catalog }) {
  const resolved = resolveSkinId(savedSkin, catalog);
  if (resolved) {
    const found = catalog.skinById.get(resolved);
    if (found) return found;
  }
  if (savedTheme === "light") return defaultSkinForMode("light", catalog);
  return defaultSkinForMode("dark", catalog);
}

/**
 * 解析主题切换目标（具体皮肤 ID、别名，或 "dark"/"light" 模式切换）。
 * @param {string | null | undefined} target
 * @param {{
 *   savedDark?: string | null,
 *   savedLight?: string | null,
 *   catalog: AppearanceCatalog,
 * }} params
 * @returns {SkinPreset | null}
 */
export function resolveThemeTarget(target, { savedDark, savedLight, catalog }) {
  if (typeof target !== "string" || !target) return null;
  const direct = resolveSkinId(target, catalog);
  if (direct) return catalog.skinById.get(direct) ?? null;
  if (target === "dark") {
    const darkId = resolveSkinId(savedDark, catalog);
    const darkSkin = darkId ? catalog.skinById.get(darkId) : null;
    return darkSkin && darkSkin.mode === "dark" ? darkSkin : defaultSkinForMode("dark", catalog);
  }
  if (target === "light") {
    const lightId = resolveSkinId(savedLight, catalog);
    const lightSkin = lightId ? catalog.skinById.get(lightId) : null;
    return lightSkin && lightSkin.mode === "light" ? lightSkin : defaultSkinForMode("light", catalog);
  }
  return null;
}

/**
 * 生成包含皮肤 ID、模式、变体、目录版本与有效 tokens 的确定性指纹。
 * @param {SkinPreset} skin
 * @param {string} revision
 * @returns {string}
 */
export function skinFingerprint(skin, revision) {
  const tokenPairs = Object.keys(skin.tokens ?? {})
    .sort()
    .map((key) => `${key}=${skin.tokens[key]}`)
    .join(";");
  return `${skin.id}|${skin.mode}|${skin.variant}|${revision}|${tokenPairs}`;
}

/**
 * 计算皮肤应用计划（含 DOM dataset、指纹差异与 localStorage 写入项）。
 * @param {string | null | undefined} skinId
 * @param {AppearanceCatalog} catalog
 * @param {{ previousFingerprint?: string, fallbackMode?: SkinMode }} [opts]
 * @returns {{
 *   skin: SkinPreset,
 *   fingerprint: string,
 *   changed: boolean,
 *   dataset: { skin: string, theme: SkinMode, variant: SkinVariant },
 *   cssVars: Record<string, string>,
 *   clearCssVars: readonly string[],
 *   storageUpdates: Record<string, string>,
 * }}
 */
export function buildApplyPlan(
  skinId,
  catalog,
  { previousFingerprint = "", fallbackMode = "dark" } = {}
) {
  const skin = getSkinById(skinId, catalog, fallbackMode);
  const fingerprint = skinFingerprint(skin, catalog.revision);
  const modeKey = skin.mode === "dark" ? "skin-dark" : "skin-light";
  return {
    skin,
    fingerprint,
    changed: fingerprint !== previousFingerprint,
    dataset: {
      skin: skin.id,
      theme: skin.mode,
      variant: skin.variant,
    },
    cssVars: buildCssVariables(skin.tokens),
    clearCssVars: ALL_ALLOWED_TOKEN_CSS_PROPS,
    storageUpdates: {
      skin: skin.id,
      theme: skin.mode,
      [modeKey]: skin.id,
    },
  };
}

/**
 * 目录刷新或删除后核对当前皮肤与历史存储键，若已失效则回退到同 mode 默认。
 * @param {{
 *   currentId?: string | null,
 *   currentMode?: string | null,
 *   savedSkin?: string | null,
 *   savedDark?: string | null,
 *   savedLight?: string | null,
 *   catalog: AppearanceCatalog,
 * }} params
 * @returns {{
 *   skin: SkinPreset,
 *   repairedStorage: Record<string, string>,
 *   fellBack: boolean,
 * }}
 */
export function reconcileActiveSkin({
  currentId,
  currentMode,
  savedSkin,
  savedDark,
  savedLight,
  catalog,
}) {
  /** @type {Record<string, string>} */
  const repairedStorage = {};
  const fallbackMode = currentMode === "light" ? "light" : "dark";

  const candidate = resolveSkinId(savedSkin, catalog) ?? resolveSkinId(currentId, catalog);
  const fellBack = !candidate;
  const skin = candidate
    ? (catalog.skinById.get(candidate) ?? defaultSkinForMode(fallbackMode, catalog))
    : defaultSkinForMode(fallbackMode, catalog);

  if (fellBack) {
    repairedStorage.skin = skin.id;
    repairedStorage.theme = skin.mode;
    repairedStorage[skin.mode === "dark" ? "skin-dark" : "skin-light"] = skin.id;
  } else if (savedSkin && savedSkin !== skin.id) {
    repairedStorage.skin = skin.id;
  }

  if (savedDark) {
    const resolvedDark = resolveSkinId(savedDark, catalog);
    const darkObj = resolvedDark ? catalog.skinById.get(resolvedDark) : null;
    if (!darkObj || darkObj.mode !== "dark") {
      repairedStorage["skin-dark"] = defaultSkinForMode("dark", catalog).id;
    }
  }
  if (savedLight) {
    const resolvedLight = resolveSkinId(savedLight, catalog);
    const lightObj = resolvedLight ? catalog.skinById.get(resolvedLight) : null;
    if (!lightObj || lightObj.mode !== "light") {
      repairedStorage["skin-light"] = defaultSkinForMode("light", catalog).id;
    }
  }

  return { skin, repairedStorage, fellBack };
}

/**
 * 判断皮肤是否使用漫画变体（供 41-C 逐步替换直接的 skin === "p5r" 判断）。
 * @param {SkinPreset | null | undefined} skin
 * @returns {boolean}
 */
export function isComicVariant(skin) {
  return skin?.variant === "comic";
}
