// @ts-check
// 外观预设包纯构建与校验模块（0041 41-E：无 DOM/网络副作用，与后端 presets.py 契约对齐）

const ID_RE = /^[a-z0-9][a-z0-9_-]{0,47}$/;

/** @type {ReadonlySet<string>} */
export const WINDOWS_DEVICE_NAMES = Object.freeze(new Set([
  "con", "prn", "aux", "nul",
  "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
  "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
]));

/** @type {ReadonlySet<string>} */
export const RESERVED_SKIN_IDS = Object.freeze(new Set([
  "nebula", "aurora", "dusk", "jade", "amethyst", "p5r", "prism",
  "obsidian", "forest", "charcoal", "twilight", "oat", "celadon",
  "dark", "light",
]));

/** @type {ReadonlySet<string>} */
export const RESERVED_AVATAR_IDS = Object.freeze(new Set([
  "p5r", "ai-girls", "ai-girls-q", "plush", "github", "export",
]));

export const MAX_AVATAR_ITEMS_PER_GROUP = 128;
export const MAX_IMPORT_ZIP_BYTES = 16 * 1024 * 1024;

/** @type {Uint32Array} */
const CRC32_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) {
      c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    }
    table[i] = c >>> 0;
  }
  return table;
})();

/**
 * 计算标准 IEEE 802.3 CRC-32。
 * @param {Uint8Array} bytes
 * @returns {number}
 */
export function crc32(bytes) {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) {
    crc = CRC32_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

/**
 * 简单确定性短哈希（用于纯中文/符号名称生成稳定 ASCII slug）。
 * @param {string} input
 * @returns {string}
 */
function shortStableHash(input) {
  let h = 2166136261;
  for (let i = 0; i < input.length; i++) {
    h ^= input.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return h.toString(36).slice(0, 6).padStart(4, "0");
}

/**
 * 将用户输入名称规范化为合法、唯一的预设 ID。
 * @param {string} raw
 * @param {{
 *   fallbackPrefix?: string,
 *   existingIds?: ReadonlySet<string> | Iterable<string>,
 *   reservedIds?: ReadonlySet<string> | Iterable<string>,
 * }} [options]
 * @returns {string}
 */
export function slugifyPresetId(raw, options = {}) {
  const fallbackPrefix = (options.fallbackPrefix || "pack").toLowerCase().replace(/[^a-z0-9]/g, "") || "pack";
  const blocked = new Set();
  if (options.existingIds) {
    for (const id of options.existingIds) blocked.add(String(id).toLowerCase());
  }
  if (options.reservedIds) {
    for (const id of options.reservedIds) blocked.add(String(id).toLowerCase());
  }
  blocked.add("export");

  const trimmed = String(raw ?? "").trim();
  let base = trimmed
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/[-_]{2,}/g, "-")
    .replace(/^[-_]+|[-_]+$/g, "")
    .slice(0, 40);

  if (!base || !/^[a-z0-9]/.test(base) || WINDOWS_DEVICE_NAMES.has(base)) {
    base = `${fallbackPrefix}-${shortStableHash(trimmed || fallbackPrefix)}`;
  }
  if (base.length > 48) base = base.slice(0, 48).replace(/[-_]+$/, "") || fallbackPrefix;

  let candidate = base;
  let seq = 2;
  while (
    !ID_RE.test(candidate) ||
    blocked.has(candidate) ||
    WINDOWS_DEVICE_NAMES.has(candidate)
  ) {
    const suffix = `-${seq}`;
    candidate = `${base.slice(0, 48 - suffix.length).replace(/[-_]+$/, "") || fallbackPrefix}${suffix}`;
    seq += 1;
  }
  return candidate;
}

/**
 * 为头像条目生成合法的条目 ID（避免冲突、保留名与设备名）。
 * @param {string} rawName
 * @param {number} index
 * @param {Set<string>} usedIds
 * @returns {string}
 */
export function slugifyAvatarItemId(rawName, index, usedIds) {
  const stem = String(rawName ?? "").replace(/\.[^.]+$/, "").trim();
  const id = slugifyPresetId(stem || `avatar-${index + 1}`, {
    fallbackPrefix: `avatar-${index + 1}`,
    existingIds: usedIds,
    reservedIds: new Set(["export"]),
  });
  usedIds.add(id);
  return id;
}

/**
 * 从文件名提取默认显示标签（去掉扩展名并裁剪到 40 字符）。
 * @param {string} filename
 * @param {number} index
 * @returns {string}
 */
export function defaultAvatarLabel(filename, index) {
  const stem = String(filename ?? "")
    .replace(/\.[^.]+$/, "")
    .replace(/[\x00-\x1f\x7f-\x9f]+/g, " ")
    .trim();
  return Array.from(stem || `头像 ${index + 1}`).slice(0, 40).join("");
}

/**
 * 将 data:image/(png|webp|jpeg);base64,... 解码为原始字节与扩展名。
 * @param {string} dataUrl
 * @returns {{ ext: "png" | "webp" | "jpg", bytes: Uint8Array }}
 */
export function dataUrlToImageAsset(dataUrl) {
  const match = /^data:image\/(png|webp|jpeg);base64,([A-Za-z0-9+/=]+)$/.exec(String(dataUrl ?? "").trim());
  if (!match) {
    throw new Error("不支持的图片编码格式（仅支持 PNG、WebP 或 JPEG）");
  }
  const subtype = match[1];
  const ext = subtype === "jpeg" ? "jpg" : subtype === "webp" ? "webp" : "png";
  const b64 = match[2];
  let binary;
  if (typeof globalThis.atob === "function") {
    binary = globalThis.atob(b64);
  } else {
    throw new Error("当前运行环境不支持 Base64 解码");
  }
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return { ext, bytes };
}

/**
 * @typedef {{ id: string, label: string, file: string }} AvatarPackItemSpec
 * @typedef {{
 *   schemaVersion: 1,
 *   kind: "avatars",
 *   id: string,
 *   name: string,
 *   description: string,
 *   items: AvatarPackItemSpec[],
 * }} AvatarPackManifest
 */

/**
 * 构造符合 0041 v1 契约的头像组 manifest.json 对象。
 * @param {{
 *   id: string,
 *   name: string,
 *   description?: string,
 *   items: AvatarPackItemSpec[],
 * }} params
 * @returns {AvatarPackManifest}
 */
export function buildAvatarPackManifest({ id, name, description = "", items }) {
  const cleanId = String(id ?? "").trim();
  const cleanName = String(name ?? "").trim();
  const cleanDesc = String(description ?? "").trim().slice(0, 160);
  if (!ID_RE.test(cleanId) || RESERVED_AVATAR_IDS.has(cleanId) || WINDOWS_DEVICE_NAMES.has(cleanId)) {
    throw new Error(`无效或保留的头像组 ID：${cleanId}`);
  }
  if (!cleanName || cleanName.length > 48) {
    throw new Error("头像组名称长度需在 1–48 个字符之间");
  }
  if (!Array.isArray(items) || items.length === 0) {
    throw new Error("请至少选择一张头像图片");
  }
  if (items.length > MAX_AVATAR_ITEMS_PER_GROUP) {
    throw new Error(`单组最多支持 ${MAX_AVATAR_ITEMS_PER_GROUP} 张头像`);
  }
  return {
    schemaVersion: 1,
    kind: "avatars",
    id: cleanId,
    name: cleanName,
    description: cleanDesc,
    items: items.map((item) => ({
      id: item.id,
      label: item.label,
      file: item.file,
    })),
  };
}

/**
 * 零依赖标准 STORE（无压缩）ZIP 打包器，严格输出 UTF-8 标志与 IEEE CRC-32。
 * 与 Python zipfile.ZipFile / import_preset_zip 完全兼容。
 * @param {Array<{ name: string, data: Uint8Array }>} entries
 * @returns {Uint8Array}
 */
export function buildStoredZip(entries) {
  if (entries.length > MAX_AVATAR_ITEMS_PER_GROUP + 1) {
    throw new Error("ZIP 条目超过上限");
  }
  const encoder = new TextEncoder();
  /** @type {Uint8Array[]} */
  const localParts = [];
  /** @type {Uint8Array[]} */
  const centralParts = [];
  let offset = 0;

  for (const entry of entries) {
    const nameBytes = encoder.encode(entry.name);
    const data = entry.data instanceof Uint8Array ? entry.data : new Uint8Array(entry.data);
    const checksum = crc32(data);

    // Local file header (30 bytes + name)
    const localHeader = new Uint8Array(30 + nameBytes.length);
    const lv = new DataView(localHeader.buffer);
    lv.setUint32(0, 0x04034b50, true); // signature
    lv.setUint16(4, 20, true);         // version needed (2.0)
    lv.setUint16(6, 0x0800, true);     // flags: UTF-8 filename
    lv.setUint16(8, 0, true);          // compression: STORE (0)
    lv.setUint16(10, 0, true);         // mod time
    lv.setUint16(12, 0x5421, true);    // mod date (2022-01-01)
    lv.setUint32(14, checksum, true);  // crc32
    lv.setUint32(18, data.length, true); // compressed size
    lv.setUint32(22, data.length, true); // uncompressed size
    lv.setUint16(26, nameBytes.length, true); // filename length
    lv.setUint16(28, 0, true);         // extra length
    localHeader.set(nameBytes, 30);

    // Central directory header (46 bytes + name)
    const centralHeader = new Uint8Array(46 + nameBytes.length);
    const cv = new DataView(centralHeader.buffer);
    cv.setUint32(0, 0x02014b50, true); // signature
    cv.setUint16(4, 20, true);         // version made by
    cv.setUint16(6, 20, true);         // version needed
    cv.setUint16(8, 0x0800, true);     // flags: UTF-8
    cv.setUint16(10, 0, true);         // compression: STORE
    cv.setUint16(12, 0, true);         // mod time
    cv.setUint16(14, 0x5421, true);    // mod date
    cv.setUint32(16, checksum, true);  // crc32
    cv.setUint32(20, data.length, true); // compressed size
    cv.setUint32(24, data.length, true); // uncompressed size
    cv.setUint16(28, nameBytes.length, true); // filename length
    cv.setUint16(30, 0, true);         // extra length
    cv.setUint16(32, 0, true);         // comment length
    cv.setUint16(34, 0, true);         // disk number
    cv.setUint16(36, 0, true);         // internal attrs
    cv.setUint32(38, 0, true);         // external attrs
    cv.setUint32(42, offset, true);    // relative offset of local header
    centralHeader.set(nameBytes, 46);

    localParts.push(localHeader, data);
    centralParts.push(centralHeader);
    offset += localHeader.length + data.length;
  }

  let centralSize = 0;
  for (const part of centralParts) centralSize += part.length;

  // End of central directory record (22 bytes)
  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(4, 0, true);
  ev.setUint16(6, 0, true);
  ev.setUint16(8, entries.length, true);
  ev.setUint16(10, entries.length, true);
  ev.setUint32(12, centralSize, true);
  ev.setUint32(16, offset, true);
  ev.setUint16(20, 0, true);

  const totalSize = offset + centralSize + eocd.length;
  if (totalSize > MAX_IMPORT_ZIP_BYTES) throw new Error("头像组超过 ZIP 大小上限，请减少图片");
  const out = new Uint8Array(totalSize);
  let pos = 0;
  for (const part of localParts) {
    out.set(part, pos);
    pos += part.length;
  }
  for (const part of centralParts) {
    out.set(part, pos);
    pos += part.length;
  }
  out.set(eocd, pos);
  return out;
}

/**
 * 根据导入文件名与 MIME 推断请求 Content-Type（仅支持 JSON 或 ZIP）。
 * @param {string} filename
 * @param {string} [mimeType]
 * @returns {"application/json" | "application/zip" | null}
 */
export function resolveImportContentType(filename, mimeType = "") {
  const lowerName = String(filename ?? "").toLowerCase();
  const lowerMime = String(mimeType ?? "").split(";")[0].trim().toLowerCase();
  if (lowerName.endsWith(".json") || lowerMime === "application/json") {
    return "application/json";
  }
  if (
    lowerName.endsWith(".zip") ||
    lowerMime === "application/zip" ||
    lowerMime === "application/x-zip-compressed"
  ) {
    return "application/zip";
  }
  return null;
}

/**
 * 格式化 /api/presets/* 错误响应为可读提示。
 * @param {number} status
 * @param {any} payload
 * @param {string} fallback
 * @returns {string}
 */
export function formatPresetError(status, payload, fallback) {
  if (payload && typeof payload === "object" && typeof payload.error === "string" && payload.error.trim()) {
    const field = typeof payload.field === "string" && payload.field.trim() ? `（${payload.field.trim()}）` : "";
    return `${payload.error.trim()}${field}`;
  }
  if (status === 401) return "登录已失效，请重新登录";
  if (status === 403) return "请求来源被拒绝";
  if (status === 404) return "目标预设不存在或已被删除";
  if (status === 409) return "已存在同 ID 预设，请修改 ID 后重试";
  if (status === 413) return "预设文件超过大小上限";
  if (status === 415) return "仅支持 .json（皮肤）或 .zip（预设包）";
  if (status === 429) return "导入任务繁忙，请稍后重试";
  return fallback;
}
