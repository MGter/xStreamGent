import assert from "node:assert/strict";
import test from "node:test";

import {
  RESERVED_AVATAR_IDS,
  buildAvatarPackManifest,
  buildStoredZip,
  crc32,
  dataUrlToImageAsset,
  defaultAvatarLabel,
  formatPresetError,
  resolveImportContentType,
  slugifyAvatarItemId,
  slugifyPresetId,
} from "../../src/xsgent/web/static/js/preset_pack.js";

test("slugifyPresetId normalizes ASCII, Chinese, reserved, and device names", () => {
  assert.equal(slugifyPresetId("My Cool Pack!"), "my-cool-pack");
  // Builtin reserved ID gets disambiguated
  assert.equal(
    slugifyPresetId("p5r", { reservedIds: RESERVED_AVATAR_IDS }),
    "p5r-2",
  );
  // Existing ID gets incremented suffix
  assert.equal(
    slugifyPresetId("cats", { existingIds: ["cats", "cats-2"] }),
    "cats-3",
  );
  // Windows device name is avoided
  const conId = slugifyPresetId("CON", { fallbackPrefix: "avatars" });
  assert.match(conId, /^avatars-[a-z0-9]+$/);
  // Pure Chinese name produces stable valid ASCII slug
  const zh1 = slugifyPresetId("我的猫咪", { fallbackPrefix: "avatars" });
  const zh2 = slugifyPresetId("我的猫咪", { fallbackPrefix: "avatars" });
  assert.equal(zh1, zh2);
  assert.match(zh1, /^avatars-[a-z0-9]+$/);
});

test("slugifyAvatarItemId avoids export, collisions, and extensions", () => {
  const used = new Set();
  assert.equal(slugifyAvatarItemId("cat.png", 0, used), "cat");
  assert.equal(slugifyAvatarItemId("cat.webp", 1, used), "cat-2");
  const exp = slugifyAvatarItemId("export.png", 2, used);
  assert.notEqual(exp, "export");
  assert.match(exp, /^[a-z0-9][a-z0-9_-]{0,47}$/);
});

test("defaultAvatarLabel strips extension and falls back cleanly", () => {
  assert.equal(defaultAvatarLabel("糯糯.png", 0), "糯糯");
  assert.equal(defaultAvatarLabel("   ", 2), "头像 3");
});

test("dataUrlToImageAsset decodes PNG/WebP/JPEG and rejects unsupported types", () => {
  const png = dataUrlToImageAsset("data:image/png;base64,iVBORw0KGgo=");
  assert.equal(png.ext, "png");
  assert.deepEqual([...png.bytes.slice(0, 4)], [0x89, 0x50, 0x4e, 0x47]);

  const webp = dataUrlToImageAsset("data:image/webp;base64,UklGRg==");
  assert.equal(webp.ext, "webp");
  assert.equal(webp.bytes.length, 4);

  assert.throws(() => dataUrlToImageAsset("data:image/svg+xml;base64,PHN2Zz4="));
});

test("buildAvatarPackManifest validates id, name, and items", () => {
  const manifest = buildAvatarPackManifest({
    id: "my-cats",
    name: "我的猫咪",
    description: "测试头像组",
    items: [{ id: "mimi", label: "咪咪", file: "mimi.png" }],
  });
  assert.equal(manifest.schemaVersion, 1);
  assert.equal(manifest.kind, "avatars");
  assert.equal(manifest.id, "my-cats");
  assert.equal(manifest.items.length, 1);

  assert.throws(() =>
    buildAvatarPackManifest({ id: "p5r", name: "冲突", items: [{ id: "a", label: "a", file: "a.png" }] }),
  );
  assert.throws(() =>
    buildAvatarPackManifest({ id: "my-cats", name: "", items: [{ id: "a", label: "a", file: "a.png" }] }),
  );
  assert.throws(() =>
    buildAvatarPackManifest({ id: "my-cats", name: "空组", items: [] }),
  );
});

test("crc32 and buildStoredZip emit valid ZIP signatures and checksums", () => {
  const hello = new TextEncoder().encode("123456789");
  assert.equal(crc32(hello), 0xcbf43926);

  const zip = buildStoredZip([
    { name: "manifest.json", data: new TextEncoder().encode('{"ok":true}') },
    { name: "a.png", data: new Uint8Array([0x89, 0x50, 0x4e, 0x47]) },
  ]);
  const view = new DataView(zip.buffer, zip.byteOffset, zip.byteLength);
  // Local file header signature PK\x03\x04
  assert.equal(view.getUint32(0, true), 0x04034b50);
  // End of central directory signature PK\x05\x06 at tail - 22
  assert.equal(view.getUint32(zip.length - 22, true), 0x06054b50);
  // Total entries = 2
  assert.equal(view.getUint16(zip.length - 12, true), 2);
});

test("resolveImportContentType and formatPresetError handle edge cases", () => {
  assert.equal(resolveImportContentType("theme.JSON", ""), "application/json");
  assert.equal(resolveImportContentType("pack.zip", ""), "application/zip");
  assert.equal(resolveImportContentType("unknown", "application/json; charset=utf-8"), "application/json");
  assert.equal(resolveImportContentType("readme.txt", "text/plain"), null);

  assert.equal(
    formatPresetError(400, { error: "字段非法", field: "tokens.bg" }, "默认错误"),
    "字段非法（tokens.bg）",
  );
  assert.equal(formatPresetError(409, null, "默认错误"), "已存在同 ID 预设，请修改 ID 后重试");
  assert.equal(formatPresetError(500, null, "自定义兜底"), "自定义兜底");
});

test("avatar label truncation preserves Unicode code points and strips controls", () => {
  assert.equal(defaultAvatarLabel("a\u0001b.png", 0), "a b");
  assert.equal(defaultAvatarLabel("a".repeat(39) + "🐈🐈.png", 0), "a".repeat(39) + "🐈");
});

test("stored ZIP refuses more than the import limits before allocating output", () => {
  assert.throws(() => buildStoredZip(
    Array.from({length: 130}, (_, i) => ({name: String(i), data: new Uint8Array(1)}))
  ), /条目/);
  assert.throws(() => buildStoredZip([
    {name: "too-large.png", data: new Uint8Array(16 * 1024 * 1024)},
  ]), /大小/);
});
