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
