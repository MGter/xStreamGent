import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const skinStateSrc = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/skin_state.js", import.meta.url)),
  "utf8"
);
const {
  DEFAULT_SKIN,
  DEFAULT_LIGHT_SKIN,
  FALLBACK_SKINS,
  createCatalogState,
  resolveSkinId,
  resolveInitialSkin,
  resolveThemeTarget,
  buildApplyPlan,
  reconcileActiveSkin,
  shouldAcceptCatalogReply,
  isComicVariant,
  formatTokenCssValue,
  buildCssVariables,
} = await import("data:text/javascript;base64," + Buffer.from(skinStateSrc).toString("base64"));

const SEVEN_SKINS = [
  { id: "nebula", name: "星云微光", mode: "dark", variant: "standard", order: 10, swatches: ["#0b0c10", "#22d3ee"] },
  { id: "aurora", name: "极光海雾", mode: "dark", variant: "standard", order: 20, swatches: ["#090c10", "#2dd4bf"] },
  { id: "dusk", name: "暮色琥珀", mode: "dark", variant: "standard", order: 30, swatches: ["#0c0b0b", "#f59e0b"] },
  { id: "jade", name: "幽林薄雾", mode: "dark", variant: "standard", order: 40, swatches: ["#090c0a", "#10b981"] },
  { id: "amethyst", name: "紫晶星尘", mode: "dark", variant: "standard", order: 50, swatches: ["#0b0a0f", "#a855f7"] },
  { id: "p5r", name: "P5R 怪盗团", mode: "dark", variant: "comic", order: 60, swatches: ["#08080a", "#e60012"] },
  { id: "prism", name: "晨雾白昼", mode: "light", variant: "standard", order: 70, swatches: ["#fafafa", "#0ea5e9"] },
];

test("createCatalogState falls back safely on empty or malformed catalog", () => {
  const empty = createCatalogState(null);
  assert.equal(empty.loaded, false);
  assert.deepEqual(
    empty.skins.map((s) => s.id),
    FALLBACK_SKINS.map((s) => s.id)
  );
  assert.deepEqual(empty.avatarGroups, []);

  const malformed = createCatalogState({ skins: [null, { id: "" }], avatarGroups: "bad" });
  assert.deepEqual(malformed.skins.map((s) => s.id), [DEFAULT_SKIN, DEFAULT_LIGHT_SKIN]);
  assert.deepEqual(malformed.avatarGroups, []);
});

test("legacy aliases, initial skin, and dark/light mode switches resolve cleanly", () => {
  const catalog = createCatalogState({ revision: "rev1", skins: SEVEN_SKINS, avatarGroups: [] });
  assert.equal(resolveSkinId("obsidian", catalog), "nebula");
  assert.equal(resolveSkinId("forest", catalog), "jade");
  assert.equal(resolveSkinId("charcoal", catalog), "dusk");
  assert.equal(resolveSkinId("twilight", catalog), "amethyst");
  assert.equal(resolveSkinId("oat", catalog), "prism");
  assert.equal(resolveSkinId("celadon", catalog), "prism");
  assert.equal(resolveSkinId("unknown-skin", catalog), null);

  assert.equal(resolveInitialSkin({ savedSkin: "forest", savedTheme: "dark", catalog }).id, "jade");
  assert.equal(resolveInitialSkin({ savedSkin: null, savedTheme: "light", catalog }).id, "prism");
  assert.equal(resolveInitialSkin({ savedSkin: "missing", savedTheme: null, catalog }).id, "nebula");

  assert.equal(
    resolveThemeTarget("dark", { savedDark: "dusk", savedLight: "prism", catalog })?.id,
    "dusk"
  );
  assert.equal(
    resolveThemeTarget("light", { savedDark: "dusk", savedLight: "missing", catalog })?.id,
    "prism"
  );
  assert.equal(
    resolveThemeTarget("obsidian", { savedDark: "dusk", savedLight: "prism", catalog })?.id,
    "nebula"
  );
});

test("buildApplyPlan detects same-ID updates across revisions and tokens", () => {
  const cat1 = createCatalogState({
    revision: "rev1",
    skins: [...SEVEN_SKINS, { id: "my-dark", name: "My Dark", mode: "dark", variant: "standard", tokens: { bg: "#101114" } }],
    avatarGroups: [],
  });
  const plan1 = buildApplyPlan("my-dark", cat1);
  assert.equal(plan1.changed, true);
  assert.deepEqual(plan1.dataset, { skin: "my-dark", theme: "dark", variant: "standard" });

  // Same revision & tokens -> unchanged
  const planSame = buildApplyPlan("my-dark", cat1, { previousFingerprint: plan1.fingerprint });
  assert.equal(planSame.changed, false);

  // Updated revision/tokens on same ID -> changed
  const cat2 = createCatalogState({
    revision: "rev2",
    skins: [...SEVEN_SKINS, { id: "my-dark", name: "My Dark", mode: "dark", variant: "standard", tokens: { bg: "#14161b" } }],
    avatarGroups: [],
  });
  const planUpdated = buildApplyPlan("my-dark", cat2, { previousFingerprint: plan1.fingerprint });
  assert.equal(planUpdated.changed, true);
});

test("reconcileActiveSkin falls back to same-mode default when custom skin is removed", () => {
  const catalog = createCatalogState({ revision: "rev2", skins: SEVEN_SKINS, avatarGroups: [] });

  const removedDark = reconcileActiveSkin({
    currentId: "custom-dark",
    currentMode: "dark",
    savedSkin: "custom-dark",
    savedDark: "custom-dark",
    savedLight: "prism",
    catalog,
  });
  assert.equal(removedDark.fellBack, true);
  assert.equal(removedDark.skin.id, "nebula");
  assert.equal(removedDark.repairedStorage.skin, "nebula");
  assert.equal(removedDark.repairedStorage["skin-dark"], "nebula");

  const removedLight = reconcileActiveSkin({
    currentId: "custom-light",
    currentMode: "light",
    savedSkin: "custom-light",
    savedDark: "jade",
    savedLight: "custom-light",
    catalog,
  });
  assert.equal(removedLight.fellBack, true);
  assert.equal(removedLight.skin.id, "prism");
  assert.equal(removedLight.repairedStorage.skin, "prism");
  assert.equal(removedLight.repairedStorage["skin-light"], "prism");
});

test("shouldAcceptCatalogReply guards against out-of-order catalog fetches", () => {
  assert.equal(shouldAcceptCatalogReply(3, 2), false);
  assert.equal(shouldAcceptCatalogReply(3, 3), true);
});

test("two comic skins share variant logic without hardcoded IDs", () => {
  const catalog = createCatalogState({
    revision: "rev1",
    skins: [
      ...SEVEN_SKINS,
      { id: "neo-comic", name: "新漫画", mode: "dark", variant: "comic", order: 65, swatches: ["#08080a", "#00e5ff"] },
    ],
    avatarGroups: [],
  });
  assert.equal(isComicVariant(catalog.skinById.get("p5r")), true);
  assert.equal(isComicVariant(catalog.skinById.get("neo-comic")), true);
  assert.equal(isComicVariant(catalog.skinById.get("nebula")), false);
});

test("app.js and avatars.js wire into appearance.js instead of hardcoded arrays", () => {
  const appSrc = fs.readFileSync(
    fileURLToPath(new URL("../../src/xsgent/web/static/js/app.js", import.meta.url)),
    "utf8"
  );
  const avatarsSrc = fs.readFileSync(
    fileURLToPath(new URL("../../src/xsgent/web/static/js/avatars.js", import.meta.url)),
    "utf8"
  );
  assert.match(appSrc, /from "\.\/appearance\.js"/);
  assert.doesNotMatch(appSrc, /const SKINS\s*=/);
  assert.match(avatarsSrc, /from "\.\/appearance\.js"/);
  assert.doesNotMatch(avatarsSrc, /const presetGroups\s*=/);
});

test("formatTokenCssValue and buildCssVariables enforce strict token allowlist", () => {
  assert.equal(formatTokenCssValue("bg", "#101114"), "#101114");
  assert.equal(formatTokenCssValue("surface", "rgba(24, 25, 33, 0.9)"), "rgba(24, 25, 33, 0.9)");
  assert.equal(formatTokenCssValue("radius", 0), "0px");
  assert.equal(formatTokenCssValue("radius-card", 12), "12px");

  // Reject unsafe CSS expressions, unknown keys, and out-of-range numbers
  assert.equal(formatTokenCssValue("bg", "url(https://evil.example/x)"), null);
  assert.equal(formatTokenCssValue("bg", "var(--other)"), null);
  assert.equal(formatTokenCssValue("red", "#ffffff"), null);
  assert.equal(formatTokenCssValue("radius", -1), null);
  assert.equal(formatTokenCssValue("radius", 25), null);
  assert.equal(formatTokenCssValue("radius", Number.NaN), null);

  const vars = buildCssVariables({
    bg: "#101114",
    radius: 8,
    red: "#000000",
    primary: "calc(100%)",
  });
  assert.deepEqual(vars, { "--bg": "#101114", "--radius": "8px" });
});

test("buildApplyPlan always returns clearCssVars so dark->light switching leaks no stale tokens", () => {
  const catalog = createCatalogState({
    revision: "rev1",
    skins: [
      ...SEVEN_SKINS,
      { id: "custom-dark", name: "Custom", mode: "dark", variant: "standard", tokens: { bg: "#101114", radius: 6 } },
    ],
    avatarGroups: [],
  });
  const darkPlan = buildApplyPlan("custom-dark", catalog);
  assert.deepEqual(darkPlan.cssVars, { "--bg": "#101114", "--radius": "6px" });
  assert.ok(darkPlan.clearCssVars.includes("--bg"));
  assert.ok(darkPlan.clearCssVars.includes("--radius"));

  const lightPlan = buildApplyPlan("prism", catalog, { previousFingerprint: darkPlan.fingerprint });
  assert.deepEqual(lightPlan.cssVars, {});
  assert.ok(lightPlan.clearCssVars.includes("--bg"));
});

test("41-C removes all hardcoded p5r skin checks from app/audit/chat/app.css", () => {
  for (const rel of [
    "../../src/xsgent/web/static/js/app.js",
    "../../src/xsgent/web/static/js/audit.js",
    "../../src/xsgent/web/static/js/chat.js",
  ]) {
    const content = fs.readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");
    assert.doesNotMatch(content, /dataset\.skin\s*===\s*["']p5r["']/);
  }
  const appCss = fs.readFileSync(
    fileURLToPath(new URL("../../src/xsgent/web/static/app.css", import.meta.url)),
    "utf8"
  );
  assert.doesNotMatch(appCss, /data-skin="p5r"/);
  const comicCss = fs.readFileSync(
    fileURLToPath(new URL("../../src/xsgent/web/static/variants/comic.css", import.meta.url)),
    "utf8"
  );
  assert.match(comicCss, /:root\[data-variant="comic"\]/);
});
