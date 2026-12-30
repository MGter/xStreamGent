import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/settings_state.js", import.meta.url)),
  "utf8"
);
const {
  splitModelNames,
  createSettingsCoordinator,
  beginSettingsOpen,
  canMountSettingsDialog,
  mountSettingsDialog,
  unmountSettingsDialog,
  isActiveSettingsDialog,
  beginSettingsSave,
  finishSettingsSave,
  normalizeProviderForms,
  normalizeWebSearchPayload,
  buildSettingsSubmission,
  isSettingsDirty,
  reconcileAfterUnknownOutcome,
  advanceBaselineToSubmitted,
} = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));

function makeSampleDraft() {
  return {
    api: "openai-chat",
    model: "deepseek-chat",
    baseUrl: "https://api.deepseek.com",
    apiKey: "",
    apiKeyName: "Default",
    proxy: "",
    judgeModel: "",
    userName: "Alice",
    agentName: "xSgent",
    suggestNext: false,
    suggestCount: 0,
    reasoningEffort: null,
    experts: [{ name: "sec", prompt: "audit" }],
    hooks: [],
    keys: { send: "Enter" },
    skills: [
      { name: "s-on", enabled: true },
      { name: "s-off", enabled: false },
    ],
    soul: "",
    userProfile: "",
    providers: [
      { id: "default", name: "Default", api: "openai-chat", baseUrl: "https://api.deepseek.com", enabled: true },
      { id: "cfg-only", source: "config", name: "FromConfig", api: "openai-chat", baseUrl: "https://cfg.example", enabled: true },
      { id: "ui-1", source: "ui", name: "Kimi", api: "openai-chat", baseUrl: "https://api.moonshot.cn/v1", apiKey: "", apiKeyEnv: "", models: ["moonshot-v1"], maxOutputTokens: "", reasoningOffValue: null, enabled: true, _uiExpanded: true },
      { id: "ui-2", source: "ui", name: "GLM", api: "openai-chat", baseUrl: "https://open.bigmodel.cn/api/paas/v4", apiKey: "", apiKeyEnv: "", models: "glm-4, glm-4-air", maxOutputTokens: 4096, reasoningOffValue: "none", enabled: false },
    ],
    webSearch: {
      lockedByConfigToml: false,
      enabled: null,
      active: false,
      provider: "",
      source: "",
      model: "",
      baseUrl: "",
      apiKey: "",
      clearApiKey: false,
      maxResults: 5,
      searchMaxQueries: 3,
      timeoutSeconds: 15,
      fetch: true,
      sendOriginalQuestion: false,
    },
    webNetwork: {
      bindMode: "loopback",
      bindHosts: ["127.0.0.1"],
      bindHostsText: "127.0.0.1",
      ipMode: "any",
      allowlistText: "",
      blocklistText: "",
      alwaysAllowLoopback: true,
      trustProxyHeaders: false,
    },
    // UI-only / read-only fields that must not affect dirty state or payload
    models: ["deepseek-chat", "deepseek-reasoner"],
    apiKinds: [{ id: "openai-chat", label: "OpenAI", baseUrl: "" }],
    providerPresets: [{ id: "deepseek", label: "DeepSeek" }],
    serverControl: { canRestart: true, runningSessions: 2 },
  };
}

test("dirty detection ignores UI-only fields, distinguishes 0/false/null/empty, and reverts to clean", () => {
  const draft = makeSampleDraft();
  const wsBefore = JSON.stringify(normalizeWebSearchPayload(draft.webSearch, ""));
  const opts = { wsInitialSerialized: wsBefore, wsSelectedProvider: "", initialNetBindMode: "loopback", initialNetBindHosts: "127.0.0.1", session: "sess-1" };

  const baseline = buildSettingsSubmission(draft, opts).comparable;
  assert.equal(isSettingsDirty(baseline, buildSettingsSubmission(draft, opts).comparable), false);

  // Mutating UI-only metadata does not dirty the form
  draft.models.push("new-model");
  draft.serverControl.runningSessions = 9;
  draft.providers[2]._uiExpanded = false;
  assert.equal(isSettingsDirty(baseline, buildSettingsSubmission(draft, opts).comparable), false);

  // 0 vs null vs false vs "" are strictly distinct
  draft.suggestCount = null;
  assert.equal(isSettingsDirty(baseline, buildSettingsSubmission(draft, opts).comparable), true);
  draft.suggestCount = 0;
  assert.equal(isSettingsDirty(baseline, buildSettingsSubmission(draft, opts).comparable), false);

  draft.suggestNext = true;
  assert.equal(isSettingsDirty(baseline, buildSettingsSubmission(draft, opts).comparable), true);
  draft.suggestNext = false;
  assert.equal(isSettingsDirty(baseline, buildSettingsSubmission(draft, opts).comparable), false);

  // Provider order matters (arrays are NOT sorted)
  const reordered = { ...draft, providers: [draft.providers[0], draft.providers[1], draft.providers[3], draft.providers[2]] };
  assert.equal(isSettingsDirty(baseline, buildSettingsSubmission(reordered, opts).comparable), true);
});

test("buildSettingsSubmission excludes default/config providers, respects webSearch lock, and binds explicit session", () => {
  const draft = makeSampleDraft();
  const wsBefore = JSON.stringify(normalizeWebSearchPayload(draft.webSearch, ""));

  const sub = buildSettingsSubmission(draft, {
    wsInitialSerialized: wsBefore,
    wsSelectedProvider: "",
    initialNetBindMode: "loopback",
    initialNetBindHosts: "127.0.0.1",
    session: "sess-target",
  });

  assert.equal(sub.payload.session, "sess-target");
  assert.deepEqual(sub.payload.disabledSkills, ["s-off"]);
  assert.equal("webSearch" in sub.payload, false);
  assert.equal(sub.bindChanged, false);

  const providers = /** @type {Array<Record<string, unknown>>} */ (sub.payload.providers);
  assert.equal(providers.length, 2);
  assert.equal(providers[0].id, "ui-1");
  assert.equal(providers[0].maxOutputTokens, null);
  assert.equal("_uiExpanded" in providers[0], false);
  assert.equal(providers[1].id, "ui-2");
  assert.deepEqual(providers[1].models, ["glm-4", "glm-4-air"]);

  // Locked webSearch is omitted even if mutated
  draft.webSearch.lockedByConfigToml = true;
  draft.webSearch.provider = "deepseek";
  const lockedSub = buildSettingsSubmission(draft, {
    wsInitialSerialized: wsBefore,
    wsSelectedProvider: "deepseek",
  });
  assert.equal("webSearch" in lockedSub.payload, false);

  // Unlocked and changed webSearch is included
  draft.webSearch.lockedByConfigToml = false;
  const unlockedSub = buildSettingsSubmission(draft, {
    wsInitialSerialized: wsBefore,
    wsSelectedProvider: "deepseek",
  });
  assert.equal("webSearch" in unlockedSub.payload, true);
  assert.equal(/** @type {Record<string, unknown>} */ (unlockedSub.payload.webSearch).provider, "deepseek");
});

test("immutable submit snapshot is isolated from in-flight edits and baseline advances only to submitted snapshot", () => {
  const draft = makeSampleDraft();
  const wsBefore = JSON.stringify(normalizeWebSearchPayload(draft.webSearch, ""));
  const opts = { wsInitialSerialized: wsBefore, wsSelectedProvider: "", session: "s1" };

  draft.userName = "Bob";
  const submitted = buildSettingsSubmission(draft, opts);

  // User edits draft while save RPC is still in-flight
  draft.userName = "Charlie";
  draft.experts[0].prompt = "changed-in-flight";

  // Submitted payload must remain untouched
  assert.equal(submitted.payload.userName, "Bob");
  assert.equal(/** @type {Array<{prompt: string}>} */ (submitted.payload.experts)[0].prompt, "audit");

  // After save confirms, baseline advances to submitted snapshot, so in-flight edit stays dirty
  const nextBaseline = advanceBaselineToSubmitted(submitted.comparable);
  const currentAfterEdit = buildSettingsSubmission(draft, opts).comparable;
  assert.equal(isSettingsDirty(nextBaseline, currentAfterEdit), true);
});

test("coordinator enforces global single-flight save lock, epoch/dialogId mount guard, and safe unmount", () => {
  let coord = createSettingsCoordinator();

  const open1 = beginSettingsOpen(coord, "s1", 1);
  coord = open1.coord;
  assert.equal(open1.accepted, true);

  // Second open supersedes first before first GET returns
  const open2 = beginSettingsOpen(coord, "s2", 1);
  coord = open2.coord;
  assert.equal(canMountSettingsDialog(coord, open1.binding, 1), false);
  // Changed connection epoch rejects mount
  assert.equal(canMountSettingsDialog(coord, open2.binding, 2), false);
  assert.equal(canMountSettingsDialog(coord, open2.binding, 1), true);

  coord = mountSettingsDialog(coord, open2.binding.dialogId);
  assert.equal(isActiveSettingsDialog(coord, open2.binding.dialogId), true);
  assert.equal(beginSettingsOpen(coord, "s3", 1).accepted, false);

  // First save acquires global barrier; second save or concurrent open is rejected
  const save1 = beginSettingsSave(coord, open2.binding.dialogId);
  coord = save1.coord;
  assert.equal(save1.accepted, true);

  const save2 = beginSettingsSave(coord, open2.binding.dialogId);
  assert.equal(save2.accepted, false);

  const openWhileSaving = beginSettingsOpen(coord, "s2", 1);
  assert.equal(openWhileSaving.accepted, false);

  // Wrong submitId cannot release lock
  coord = finishSettingsSave(coord, save1.submitId + 99);
  assert.equal(coord.saving, true);

  // Matching submitId releases lock
  coord = finishSettingsSave(coord, save1.submitId);
  assert.equal(coord.saving, false);

  // Late unmount from old dialogId does not close newer active dialog
  coord = unmountSettingsDialog(coord, open1.binding.dialogId);
  assert.equal(isActiveSettingsDialog(coord, open2.binding.dialogId), true);

  coord = unmountSettingsDialog(coord, open2.binding.dialogId);
  assert.equal(isActiveSettingsDialog(coord, open2.binding.dialogId), false);
});

test("reconcileAfterUnknownOutcome ignores write-only secrets and distinguishes confirmed/diverged/unverifiable", () => {
  const draft = makeSampleDraft();
  const wsBefore = JSON.stringify(normalizeWebSearchPayload(draft.webSearch, ""));
  const opts = { wsInitialSerialized: wsBefore, wsSelectedProvider: "", session: "s1" };

  draft.apiKey = "sk-secret-new";
  draft.providers[2].apiKey = "sk-provider-secret";
  const submitted = buildSettingsSubmission(draft, opts).comparable;

  // Server never echoes back apiKey; reloaded snapshot has empty apiKey strings
  const reloaded = makeSampleDraft();
  const reloadedComp = buildSettingsSubmission(reloaded, opts).comparable;
  assert.equal(reconcileAfterUnknownOutcome(submitted, reloadedComp), "unverifiable");
  assert.equal(reconcileAfterUnknownOutcome(reloadedComp, reloadedComp), "confirmed"); // readable comparison only

  // Diverged non-secret field
  reloaded.userName = "DifferentUser";
  assert.equal(
    reconcileAfterUnknownOutcome(submitted, buildSettingsSubmission(reloaded, opts).comparable),
    "diverged",
  );

  // Missing reload
  assert.equal(reconcileAfterUnknownOutcome(submitted, null), "unverifiable");
});

test("splitModelNames and normalizeProviderForms handle edge inputs safely", () => {
  assert.deepEqual(splitModelNames("a, b\n c , "), ["a", "b", "c"]);
  assert.deepEqual(normalizeProviderForms(null), []);
});

test("CAS reapply copies only independent changed scalars and refuses overlapping and secret fields", async () => {
  const { planSettingsReapply } = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));
  const old = { userName: "Alice", agentName: "Bot", suggestCount: 3, apiKey: "", providers: [] };
  const draft = { ...old, userName: "Bob", suggestCount: 0, apiKey: "write-only" };
  const latest = { ...old, agentName: "Updated", userName: "Carol" };
  assert.deepEqual(planSettingsReapply(old, draft, latest), {
    patch: { suggestCount: 0 }, blocked: ["userName", "apiKey"],
  });
  assert.deepEqual(planSettingsReapply(old, { ...old, userName: "Bob" }, latest), {
    patch: {}, blocked: ["userName"],
  });
  assert.deepEqual(planSettingsReapply(old, { ...old, userName: "Bob" }, { ...old, agentName: "Updated" }), {
    patch: { userName: "Bob" }, blocked: [],
  });
});

test("source draft initializes from masked metadata, emits only edited supported stores, never flat search", async () => {
  const { canonicalStringify, createSourceStoreDraft, normalizeSourceStore } = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));
  const data = makeSampleDraft();
  const raw = {
    schemaVersion: 2, enabled: true, defaultSourceId: "search-a",
    sources: [{ id: "search-a", name: "Tavily A", company: "Tavily", protocol: "tavily",
      endpoint: "https://api.tavily.com", enabled: true, hasKey: true,
      apiKeyPreview: "****", apiKey: "unexpected-server-key", maxResults: 7, fetch: false }],
  };
  data.searchSources = createSourceStoreDraft("searchSources", raw);
  data.speechSources = createSourceStoreDraft("speechSources", {
    schemaVersion: 1, enabled: false, defaultSourceId: "", sources: [],
  });
  const options = {
    wsInitialSerialized: "{}",
    sourceInitialSerialized: {
      searchSources: canonicalStringify(normalizeSourceStore("searchSources", data.searchSources)),
      speechSources: canonicalStringify(normalizeSourceStore("speechSources", data.speechSources)),
    },
  };
  const initial = buildSettingsSubmission(data, options);
  assert.equal(initial.payload.webSearch, undefined);
  assert.equal(initial.payload.searchSources, undefined);
  assert.equal(initial.payload.speechSources, undefined);
  assert.equal(data.searchSources.sources[0].apiKey, "");
  assert.equal(data.searchSources.sources[0].hasKey, true);
  const baseline = initial.comparable;
  data.searchSources.sources[0].name = "Tavily 新昵称";
  const changed = buildSettingsSubmission(data, options);
  assert.equal(isSettingsDirty(baseline, changed.comparable), true);
  assert.equal(changed.payload.searchSources.sources[0].apiKey, "");
  assert.equal(changed.payload.searchSources.sources[0].maxResults, 7);
  assert.equal(changed.payload.searchSources.sources[0].fetch, false);
  assert.ok(!JSON.stringify(changed.payload).includes("unexpected-server-key"));
  assert.ok(!JSON.stringify(changed.payload).includes("apiKeyPreview"));
  data.searchSources.sources[0].clearApiKey = true;
  const clear = buildSettingsSubmission(data, options);
  assert.equal(clear.payload.searchSources.sources[0].clearApiKey, true);
  assert.equal(clear.payload.searchSources.sources[0].apiKey, "");
  data.searchSources.overrideSource = "config.toml";
  assert.equal(buildSettingsSubmission(data, options).payload.searchSources, undefined);
  data.searchSources.schemaVersion = 99;
  const unknown = buildSettingsSubmission(data, options);
  assert.equal(unknown.payload.searchSources, undefined);
  assert.equal(unknown.payload.webSearch, undefined);
});

test("source tests bind credentials to saved same-HTTPS origin and never use stale model draft", async () => {
  const { sourceTestTarget } = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));
  const saved = [{ id: "model-account", name: "A", enabled: true, api: "openai-chat",
    baseUrl: "https://api.example.test/v1", apiKey: "", apiKeyEnv: "MODEL_KEY" }];
  const row = { id: "search-ref", protocol: "deepseek", providerRef: "model-account",
    endpoint: "", apiKey: "must-not-send", hasKey: true, enabled: true };
  const ok = sourceTestTarget("searchSources", row, saved, structuredClone(saved));
  assert.equal(ok.origin, "https://api.example.test");
  assert.equal(ok.draft.apiKey, "");
  assert.equal(ok.draft.providerRef, "model-account");
  for (const endpoint of ["http://api.example.test", "https://evil.test", "https://api.example.test:444"]) {
    assert.throws(() => sourceTestTarget("searchSources", { ...row, endpoint }, saved, saved));
  }
  assert.throws(() => sourceTestTarget("searchSources", { ...row, fetchBaseUrl: "https://evil.test" }, saved, saved));
  assert.throws(() => sourceTestTarget("searchSources", row, saved, [{ ...saved[0], apiKey: "unsaved" }]));
  assert.throws(() => sourceTestTarget("searchSources", row, saved, [{ ...saved[0], enabled: false }]));
  assert.throws(() => sourceTestTarget("searchSources", { ...row, providerRef: "missing" }, saved, []));
  const defaultProvider = [{ ...saved[0], id: "default" }];
  assert.equal(sourceTestTarget("searchSources", { ...row, providerRef: "default" }, defaultProvider, defaultProvider).origin, "https://api.example.test");
  assert.throws(() => sourceTestTarget("searchSources", { ...row, providerRef: "", endpoint: "http://example.test", apiKey: "secret" }, [], []));
  assert.equal(sourceTestTarget("searchSources", { ...row, providerRef: "", protocol: "searxng", endpoint: "http://localhost:9000", apiKey: "" }, [], []).origin, "http://localhost:9000");
  assert.throws(() => sourceTestTarget("speechSources", { ...row, protocol: "doubao-asr-realtime", endpoint: "wss://not-official.test" }, [], []));
  assert.throws(() => sourceTestTarget("speechSources", { ...row, protocol: "doubao-asr-realtime", endpoint: "https://api.deepseek.com/v1/tools/asr" }, [], []));
  const ds = sourceTestTarget("speechSources", { ...row, protocol: "deepseek-asr", endpoint: "https://api.deepseek.com/v1/tools/asr" }, [], []);
  assert.equal(ds.origin, "https://api.deepseek.com");
  assert.equal(ds.host, "api.deepseek.com");
  assert.throws(() => sourceTestTarget("speechSources", { ...row, protocol: "deepseek-asr", endpoint: "https://evil.test/v1/tools/asr" }, [], []));
  assert.throws(() => sourceTestTarget("speechSources", { ...row, protocol: "deepseek-asr", endpoint: "wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime" }, [], []));
});

test("source CAS compound edits cannot be blindly reapplied and explicit fallback disable is dirty", async () => {
  const { canonicalStringify, normalizeSourceStore, planSettingsReapply } = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));
  const draft = makeSampleDraft();
  draft.searchSources = { schemaVersion: 2, enabled: false, defaultSourceId: "", sources: [] };
  const options = { sourceInitialSerialized: { searchSources: canonicalStringify(normalizeSourceStore("searchSources", draft.searchSources)) } };
  const old = buildSettingsSubmission(draft, options);
  assert.equal(old.payload.searchSources, undefined);
  draft.searchSources._explicitSave = true;
  const disabled = buildSettingsSubmission(draft, options);
  assert.equal(isSettingsDirty(old.comparable, disabled.comparable), true);
  assert.equal(disabled.payload.searchSources.enabled, false);
  assert.equal(disabled.payload.searchSources._explicitSave, undefined);
  assert.ok(planSettingsReapply(old.comparable, disabled.comparable, old.comparable).blocked.includes("searchSources"));
});

test("context profile submission tracks compound dirty state, omission, reset and disabled thresholds", async () => {
  const { canonicalStringify, validateModelContextProfiles } = await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));
  const data = makeSampleDraft();
  data.modelContextProfilesVersion = 1;
  data.modelContextProfiles = {
    "default/demo": { window_tokens: 200000, ratios: { warning_pct: 30, auto_compact_pct: 40,
      keep_recent_pct: 12.5, max_keep_recent_pct: 25, phase_early_pct: null, ordinary_early_pct: null } },
  };
  data.orchestrationPreset = "direct";
  const opts = { contextProfilesInitialSerialized: canonicalStringify(data.modelContextProfiles) };
  const old = buildSettingsSubmission(data, opts);
  assert.equal(old.payload.modelContextProfiles, undefined);
  assert.equal(old.payload.orchestrationPreset, "direct");
  assert.equal(validateModelContextProfiles(data.modelContextProfiles), null);
  data.modelContextProfiles["default/demo"].window_tokens = 240000;
  const changed = buildSettingsSubmission(data, opts);
  assert.equal(isSettingsDirty(old.comparable, changed.comparable), true);
  assert.equal(changed.payload.modelContextProfiles["default/demo"].ratios.phase_early_pct, null);
  assert.equal(changed.payload.modelContextProfiles["default/demo"].ratios.ordinary_early_pct, null);
  data.orchestrationPreset = "planner_executor";
  assert.equal(buildSettingsSubmission(data, opts).payload.orchestrationPreset, "planner_executor");
  data.modelContextProfiles = null;
  assert.equal(buildSettingsSubmission(data, opts).payload.modelContextProfiles, null);
  data.modelContextProfiles = {};
  assert.deepEqual(buildSettingsSubmission(data, opts).payload.modelContextProfiles, {});
  data.modelContextProfilesVersion = 7;
  assert.equal(buildSettingsSubmission(data, opts).payload.modelContextProfiles, undefined);
});

test("context route edit follows canonical provider ID and preserves other route drafts", async () => {
  const { resolveContextProfileRoute, effectiveContextProfile, editContextProfile, restoreBaseContextProfile } =
    await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));
  const providers = [{ id: "acct-a", name: "Friendly A" }, { id: "acct-b", name: "Friendly B" }];
  const a = resolveContextProfileRoute("Friendly A/model/x", providers);
  assert.equal(a.key, "acct-a/model/x");
  assert.equal(resolveContextProfileRoute("acct-a/model/x", providers).key, a.key);
  assert.equal(resolveContextProfileRoute("friendly a/model/x", providers).key, a.key);
  const b = resolveContextProfileRoute("Friendly B/model/x", providers);
  assert.equal(b.key, "acct-b/model/x");
  assert.equal(resolveContextProfileRoute("unknown/model", providers).key, "default/unknown/model");
  const base = {
    "Friendly A/model/x": { window_tokens: 100000, ratios: null },
    "acct-b/model/x": { window_tokens: 110000, ratios: null },
  };
  assert.equal(effectiveContextProfile(base, a).window_tokens, 100000);
  const newMap = editContextProfile(base, a, { window_tokens: 200000, ratios: null }, providers);
  assert.equal(newMap["Friendly A/model/x"], undefined);
  assert.equal(newMap["acct-a/model/x"].window_tokens, 200000);
  assert.equal(effectiveContextProfile(newMap, b).window_tokens, 110000);
  const renamed = [{ id: "acct-a", name: "Renamed" }, providers[1]];
  assert.equal(effectiveContextProfile(newMap, resolveContextProfileRoute("Renamed/model/x", renamed)).window_tokens, 200000);
  const removed = editContextProfile(newMap, a, null, providers);
  assert.equal(effectiveContextProfile(removed, a), null);
  assert.deepEqual(restoreBaseContextProfile(removed, base, a, providers), base);
  assert.equal(base["Friendly A/model/x"].window_tokens, 100000);
});

test("profile edits preserve invalid drafts and deterministically derive legal low compaction thresholds", async () => {
  const { DEFAULT_CONTEXT_RATIOS, editContextRatio, validateModelContextProfiles, parseProfileWindow, parseProfilePercentage } =
    await import("data:text/javascript;base64," + Buffer.from(src).toString("base64"));
  const ratios = editContextRatio({ ...DEFAULT_CONTEXT_RATIOS, phase_early_pct: null }, "auto_compact_pct", 40);
  assert.equal(ratios.warning_pct, 40);
  assert.equal(ratios.ordinary_early_pct, 40);
  assert.equal(ratios.phase_early_pct, null);
  const valid = { "default/demo": { window_tokens: 200000, ratios } };
  assert.equal(validateModelContextProfiles(valid), null);
  for (const input of ["4096.5", "4096abc", "1e6", "Infinity", "NaN", "-2", "9007199254740992"]) {
    assert.equal(validateModelContextProfiles({ "default/m": { window_tokens: parseProfileWindow(input), ratios } }) !== null, true);
  }
  assert.equal(parseProfileWindow(""), null);
  assert.equal(parseProfilePercentage("12.5"), 12.5);
  assert.equal(validateModelContextProfiles({ "default/m": { ratios: { ...ratios, auto_compact_pct: "" } } }) !== null, true);
  assert.equal(validateModelContextProfiles({ "default/m": { ratios: { ...ratios, warning_pct: 70 } } }) !== null, true);
  assert.equal(validateModelContextProfiles({ "default/m": { ratios: { ...ratios, phase_early_pct: 39, ordinary_early_pct: 30 } } }) !== null, true);
  assert.equal(validateModelContextProfiles({ "default/m": { ratios: { ...ratios, ordinary_early_pct: null } } }), null);
});

test("0047 privacy toggles participate in dirty detection and CAS, omit untouched or unsupported settings", () => {
  const draft = makeSampleDraft();
  draft.privacyProxy = { enabled: false, mask_project_titles: true, providers: ["configured-only"], keep_safe_stats: false };
  const opts = { privacyProxyInitialSerialized: '{"enabled":false,"mask_private_ipv4":true,"mask_private_ipv6":true,"mask_project_titles":true}' };
  const initial = buildSettingsSubmission(draft, opts);
  assert.equal(Object.hasOwn(initial.payload, "privacyProxy"), false);
  assert.deepEqual(initial.comparable.privacyProxy, { enabled: false, mask_project_titles: true, mask_private_ipv4: true, mask_private_ipv6: true });
  draft.privacyProxy.enabled = true;
  draft.privacyProxy.mask_project_titles = false;
  const next = buildSettingsSubmission(draft, opts);
  assert.equal(isSettingsDirty(initial.comparable, next.comparable), true);
  assert.deepEqual(next.payload.privacyProxy, { enabled: true, mask_project_titles: false, mask_private_ipv4: true, mask_private_ipv6: true });
  const clean = advanceBaselineToSubmitted(next.comparable);
  assert.equal(reconcileAfterUnknownOutcome(clean, next.comparable), "confirmed");
  assert.equal(reconcileAfterUnknownOutcome(clean, initial.comparable), "diverged");
  delete draft.privacyProxy;
  assert.equal(Object.hasOwn(buildSettingsSubmission(draft, opts).payload, "privacyProxy"), false);
});
