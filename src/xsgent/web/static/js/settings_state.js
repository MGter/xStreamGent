// @ts-check
// 设置草稿规范化、脏态检测、提交快照与全局保存单飞协调器（0038 W2-B2：无 DOM/网络/计时器副作用）

/**
 * @typedef {{
 *   dialogId: number,
 *   sessionId: string,
 *   epoch: number,
 * }} SettingsDialogBinding
 * @typedef {{
 *   nextDialogId: number,
 *   pendingOpenId: number,
 *   activeDialogId: number,
 *   saving: boolean,
 *   inFlightSubmitId: number,
 *   nextSubmitId: number,
 * }} SettingsCoordinator
 */

/**
 * 将多行或逗号分隔的模型列表文本规整为有序去空数组。
 * @param {unknown} value
 * @returns {string[]}
 */
export function splitModelNames(value) {
  return String(value ?? "")
    .split(/[\n,]/)
    .map((part) => part.trim())
    .filter(Boolean);
}

/**
 * 创建全局设置对话框与保存单飞协调器（全 Hub/页面共享一把保存锁）。
 * @returns {SettingsCoordinator}
 */
export function createSettingsCoordinator() {
  return {
    nextDialogId: 1,
    pendingOpenId: 0,
    activeDialogId: 0,
    saving: false,
    inFlightSubmitId: 0,
    nextSubmitId: 1,
  };
}

/**
 * 为一次打开设置请求分配绑定 `(dialogId, sessionId, epoch)`。
 * 若当前已有保存提交在途，拒绝新建冲突对话框。
 * @param {SettingsCoordinator} coord
 * @param {string} sessionId
 * @param {number} epoch
 * @returns {{ coord: SettingsCoordinator, accepted: boolean, binding: SettingsDialogBinding | null }}
 */
export function beginSettingsOpen(coord, sessionId, epoch) {
  if (coord.saving || coord.activeDialogId) {
    return { coord, accepted: false, binding: null };
  }
  const dialogId = coord.nextDialogId;
  const binding = {
    dialogId,
    sessionId: String(sessionId || ""),
    epoch: Number.isSafeInteger(epoch) ? epoch : 0,
  };
  return {
    coord: {
      ...coord,
      nextDialogId: dialogId + 1,
      pendingOpenId: dialogId,
    },
    accepted: true,
    binding,
  };
}

/**
 * 校验 settings.get 返回时该打开请求是否仍有效且连接代次未过时。
 * @param {SettingsCoordinator} coord
 * @param {SettingsDialogBinding | null | undefined} binding
 * @param {number} currentEpoch
 * @returns {boolean}
 */
export function canMountSettingsDialog(coord, binding, currentEpoch) {
  if (!binding) return false;
  if (coord.saving) return false;
  if (coord.pendingOpenId !== binding.dialogId) return false;
  if (currentEpoch > 0 && binding.epoch > 0 && binding.epoch !== currentEpoch) return false;
  return true;
}

/**
 * 挂载当前活跃设置对话框实例。
 * @param {SettingsCoordinator} coord
 * @param {number} dialogId
 * @returns {SettingsCoordinator}
 */
export function mountSettingsDialog(coord, dialogId) {
  return { ...coord, activeDialogId: dialogId, pendingOpenId: 0 };
}

/**
 * 卸载/关闭设置对话框实例（仅当 dialogId 匹配时清理，晚到关闭不会关掉新窗）。
 * @param {SettingsCoordinator} coord
 * @param {number} dialogId
 * @returns {SettingsCoordinator}
 */
export function unmountSettingsDialog(coord, dialogId) {
  if (coord.activeDialogId !== dialogId) return coord;
  return { ...coord, activeDialogId: 0 };
}

/**
 * 判断指定 dialogId 是否仍为当前活跃设置窗。
 * @param {SettingsCoordinator} coord
 * @param {number} dialogId
 * @returns {boolean}
 */
export function isActiveSettingsDialog(coord, dialogId) {
  return dialogId > 0 && coord.activeDialogId === dialogId;
}

/**
 * 抢占全局保存单飞锁（保存按钮、Ctrl+S、保存并重启共用）。
 * @param {SettingsCoordinator} coord
 * @param {number} dialogId
 * @returns {{ coord: SettingsCoordinator, accepted: boolean, submitId: number }}
 */
export function beginSettingsSave(coord, dialogId) {
  if (coord.saving || !isActiveSettingsDialog(coord, dialogId)) {
    return { coord, accepted: false, submitId: 0 };
  }
  const submitId = coord.nextSubmitId;
  return {
    coord: {
      ...coord,
      saving: true,
      inFlightSubmitId: submitId,
      nextSubmitId: submitId + 1,
    },
    accepted: true,
    submitId,
  };
}

/**
 * 释放全局保存单飞锁（仅匹配当前 submitId 才释放）。
 * @param {SettingsCoordinator} coord
 * @param {number} submitId
 * @returns {SettingsCoordinator}
 */
export function finishSettingsSave(coord, submitId) {
  if (coord.inFlightSubmitId !== submitId) return coord;
  return { ...coord, saving: false, inFlightSubmitId: 0 };
}

/**
 * 深拷贝纯 JSON 值，确保提交快照不受后续界面编辑污染。
 * @template T
 * @param {T} value
 * @returns {T}
 */
function cloneJson(value) {
  if (value === null || value === undefined || typeof value !== "object") return value;
  if (Array.isArray(value)) {
    return /** @type {T} */ (value.map((item) => cloneJson(item)));
  }
  /** @type {Record<string, unknown>} */
  const out = {};
  for (const [k, v] of Object.entries(value)) {
    if (v !== undefined) Object.defineProperty(out, k, {
      value: cloneJson(v), enumerable: true, writable: true, configurable: true,
    });
  }
  return /** @type {T} */ (out);
}

/**
 * 稳定序列化：对象按 key 排序，数组严格保留业务语义顺序（provider/hooks/experts 等不排序）。
 * @param {unknown} value
 * @returns {string}
 */
export function canonicalStringify(value) {
  if (value === null) return "null";
  if (value === undefined) return "undefined";
  if (typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) {
    return "[" + value.map((item) => canonicalStringify(item)).join(",") + "]";
  }
  const keys = Object.keys(value).filter((k) => /** @type {Record<string, unknown>} */ (value)[k] !== undefined).sort();
  return "{" + keys.map((k) => `${JSON.stringify(k)}:${canonicalStringify(/** @type {Record<string, unknown>} */ (value)[k])}`).join(",") + "}";
}

/**
 * 序列化界面管理的模型来源列表：排除 default 与 config.toml 只读来源，保留原数组顺序。
 * @param {unknown} rawProviders
 * @returns {Array<Record<string, unknown>>}
 */
export function normalizeProviderForms(rawProviders) {
  const list = Array.isArray(rawProviders) ? rawProviders : [];
  return list
    .filter((provider) => provider && typeof provider === "object" && provider.id !== "default" && provider.source !== "config")
    .map((provider) => ({
      id: provider.id,
      name: provider.name ?? "",
      api: provider.api,
      baseUrl: provider.baseUrl ?? "",
      apiKey: provider.apiKey ?? "",
      apiKeyEnv: provider.apiKeyEnv ?? "",
      models: Array.isArray(provider.models) ? provider.models.slice() : splitModelNames(provider.models ?? ""),
      maxOutputTokens: provider.maxOutputTokens === "" ? null : (provider.maxOutputTokens ?? null),
      reasoningOffValue: provider.reasoningOffValue ?? null,
      enabled: Boolean(provider.enabled),
    }));
}

/**
 * 序列化网页搜索表单字段（保持与 wsFormPayload 完全一致的 tri-state enabled/clearApiKey 语义）。
 * @param {Record<string, any> | null | undefined} ws
 * @param {string} selectedProvider
 * @returns {Record<string, unknown>}
 */
export function normalizeWebSearchPayload(ws, selectedProvider) {
  const src = ws && typeof ws === "object" ? ws : {};
  return {
    enabled: src.enabled === false ? false : (src.enabled === true ? true : (src.active ? true : null)),
    provider: selectedProvider,
    source: src.source ?? "",
    model: src.model ?? "",
    baseUrl: src.baseUrl ?? "",
    apiKey: src.apiKey ?? "",
    clearApiKey: Boolean(src.clearApiKey),
    maxResults: src.maxResults,
    searchMaxQueries: src.searchMaxQueries,
    timeoutSeconds: src.timeoutSeconds,
    fetch: Boolean(src.fetch),
    sendOriginalQuestion: Boolean(src.sendOriginalQuestion),
  };
}

/**
 * 序列化 Web 网络绑定与 IP 访问控制字段。
 * @param {Record<string, any> | null | undefined} net
 * @returns {Record<string, unknown> | null}
 */
export function normalizeWebNetworkPayload(net) {
  if (!net || typeof net !== "object") return null;
  return {
    bindMode: net.bindMode || "loopback",
    bindHosts: typeof net.bindHostsText === "string" ? net.bindHostsText : (net.bindHosts ?? []),
    ipMode: net.ipMode || "any",
    allowlist: typeof net.allowlistText === "string" ? net.allowlistText : (net.allowlist ?? []),
    blocklist: typeof net.blocklistText === "string" ? net.blocklistText : (net.blocklist ?? []),
    alwaysAllowLoopback: Boolean(net.alwaysAllowLoopback ?? true),
    trustProxyHeaders: Boolean(net.trustProxyHeaders ?? false),
  };
}

/** @typedef {"speechSources" | "searchSources"} SourceStoreKey */

/** @type {readonly SourceStoreKey[]} */
export const SOURCE_STORE_KEYS = ["speechSources", "searchSources"];

/** Known optional search budgets; omit absent values so the server preserves legacy defaults. */
export const SEARCH_SOURCE_OPTIONAL_FIELDS = [
  "maxTokens", "maxUses", "maxResults", "searchMaxQueries", "timeoutSeconds",
  "requestsPerSecond", "sendOriginalQuestion", "fetch", "fetchBaseUrl",
  "fetchMaxChars", "digest", "digestThresholdChars", "maxInflightAsync",
];

/**
 * Serialize only editable source fields; server's masks/preview/override metadata never becomes credentials.
 * @param {SourceStoreKey} kind
 * @param {Record<string, any>} row
 * @returns {Record<string, any>}
 */
export function normalizeSourceRow(kind, row) {
  const providerRef = kind === "searchSources" ? String(row.providerRef ?? "") : "";
  const clearApiKey = !providerRef && Boolean(row.clearApiKey);
  /** @type {Record<string, any>} */
  const normalized = {
    id: String(row.id ?? ""),
    name: String(row.name ?? ""),
    company: String(row.company ?? ""),
    protocol: String(row.protocol ?? ""),
    endpoint: String(row.endpoint ?? ""),
    model: String(row.model ?? ""),
    enabled: row.enabled !== false,
    apiKeyName: String(row.apiKeyName ?? ""),
    apiKey: providerRef || clearApiKey ? "" : String(row.apiKey ?? ""),
    clearApiKey,
  };
  if (kind === "speechSources") {
    normalized.tier = String(row.tier ?? "medium");
    normalized.autoPunctuate = row.autoPunctuate !== false;
  } else {
    normalized.providerRef = providerRef;
    for (const key of SEARCH_SOURCE_OPTIONAL_FIELDS) {
      if (Object.prototype.hasOwnProperty.call(row, key) && row[key] !== undefined) {
        normalized[key] = cloneJson(row[key]);
      }
    }
  }
  return normalized;
}

/**
 * @param {SourceStoreKey} kind
 * @param {unknown} store
 * @returns {Record<string, any> | null}
 */
export function normalizeSourceStore(kind, store) {
  if (!store || typeof store !== "object") return null;
  const row = /** @type {Record<string, any>} */ (store);
  const version = kind === "speechSources" ? 1 : 2;
  if (row.schemaVersion !== version || !Array.isArray(row.sources)
      || row.sources.some((/** @type {unknown} */ item) => !item || typeof item !== "object" || Array.isArray(item))) return null;
  return {
    schemaVersion: version,
    enabled: Boolean(row.enabled),
    defaultSourceId: String(row.defaultSourceId ?? ""),
    sources: row.sources.map((/** @type {Record<string, any>} */ source) => normalizeSourceRow(kind, source)),
  };
}

/**
 * Initialize a mutable settings draft from a redacted GET. Never copy a server-returned raw key.
 * @param {SourceStoreKey} kind
 * @param {unknown} store
 * @returns {Record<string, any> | null}
 */
export function createSourceStoreDraft(kind, store) {
  const normalized = normalizeSourceStore(kind, store);
  if (!normalized) return null;
  const raw = /** @type {Record<string, any>} */ (store);
  return {
    ...normalized,
    overrideSource: String(raw.overrideSource ?? ""),
    sources: normalized.sources.map((/** @type {Record<string, any>} */ source, /** @type {number} */ index) => ({
      ...source, apiKey: "", clearApiKey: false,
      hasKey: Boolean(raw.sources[index].hasKey),
      apiKeyPreview: String(raw.sources[index].apiKeyPreview ?? ""),
    })),
  };
}

/**
 * Test a provider reference using the *saved* model provider, not an unsaved draft or fallback.
 * Only opaque origin metadata participates; API keys are never copied into the search test.
 * @param {SourceStoreKey} kind
 * @param {Record<string, any>} row
 * @param {Record<string, any>[]} savedProviders
 * @param {Record<string, any>[]} currentProviders
 * @returns {{draft: Record<string, any>, origin: string, host: string}}
 */
export function sourceTestTarget(kind, row, savedProviders, currentProviders) {
  const draft = normalizeSourceRow(kind, row);
  let endpoint = draft.endpoint;
  if (kind === "searchSources" && draft.providerRef) {
    if (!["deepseek", "deepseek-official"].includes(draft.protocol)) {
      throw new Error("当前搜索协议不支持引用模型来源");
    }
    const id = draft.providerRef;
    const saved = savedProviders.find(provider => provider.id === id);
    const current = currentProviders.find(provider => provider.id === id);
    if (!saved || !current || saved.enabled === false || current.enabled === false ||
      !["openai", "openai-chat", "openai-responses", "anthropic"].includes(saved.api)) {
      throw new Error("引用的模型来源尚未保存或已停用，请先保存合法的模型来源");
    }
    const shape = (/** @type {Record<string, any>} */ provider) => canonicalStringify({
      baseUrl: provider.baseUrl, api: provider.api, enabled: provider.enabled,
      apiKeyEnv: provider.apiKeyEnv, apiKey: provider.apiKey || "",
    });
    if (shape(saved) !== shape(current)) {
      throw new Error("引用的模型来源地址、协议或凭据有未保存修改，请先保存后测试");
    }
    endpoint = draft.endpoint || String(saved.baseUrl ?? "");
    const savedUrl = new URL(saved.baseUrl);
    if (savedUrl.protocol !== "https:" || new URL(endpoint).origin !== savedUrl.origin
      || (draft.fetchBaseUrl && new URL(draft.fetchBaseUrl).origin !== savedUrl.origin)) {
      throw new Error("引用的模型来源与搜索/抓取地址必须使用同一 HTTPS 协议、域名及端口");
    }
  }
  let url;
  try {
    url = new URL(endpoint);
  } catch {
    throw new Error("请先填写有效的来源地址");
  }
  const validScheme = kind === "speechSources"
    ? (draft.protocol === "deepseek-asr"
        ? url.href === "https://api.deepseek.com/v1/tools/asr"
        : url.href === "wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime")
    : url.protocol === "https:" || (draft.protocol === "searxng" && !draft.providerRef && !draft.apiKey && url.protocol === "http:");
  if (url.username || url.password || !validScheme) {
    throw new Error("来源地址不合法：语音只允许对应协议的固定官方地址，凭据型搜索只允许 HTTPS，HTTP 仅限无密钥 SearXNG");
  }
  return { draft, origin: url.origin, host: url.hostname.toLowerCase().replace(/^\[|\]$/g, "") };
}

/** Serialize only supported privacy toggles, never unrelated backend options.
 * @param {unknown} raw
 * @returns {{enabled: boolean, mask_project_titles: boolean, mask_private_ipv4: boolean, mask_private_ipv6: boolean} | null}
 */
export function normalizePrivacyProxy(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const config = /** @type {Record<string, unknown>} */ (raw);
  return {
    enabled: config.enabled === true,
    mask_project_titles: config.mask_project_titles === true,
    mask_private_ipv4: config.mask_ips !== false && config.mask_private_ipv4 !== false,
    mask_private_ipv6: config.mask_ips !== false && config.mask_private_ipv6 !== false,
  };
}

/** Context profile helpers intentionally mirror config.resolve_model's provider prefix rules. */
export const DEFAULT_CONTEXT_RATIOS = Object.freeze({
  warning_pct: 70, auto_compact_pct: 80, keep_recent_pct: 15,
  max_keep_recent_pct: 25, phase_early_pct: 35, ordinary_early_pct: 50,
});
const optionalEarlyRatios = new Set(["phase_early_pct", "ordinary_early_pct"]);

/**
 * @param {unknown} model
 * @param {Record<string, any>[]} providers
 * @returns {{target: string, key: string, display: string} | null}
 */
export function resolveContextProfileRoute(model, providers = []) {
  const target = String(model ?? "").trim();
  if (!target) return null;
  const rows = providers.filter(provider => provider && provider.id !== "default");
  const rawPrefix = (/** @type {Record<string, any>} */ p) => {
    const name = String(p.name ?? "").trim().replaceAll("/", "-");
    return name && name.toLowerCase() !== "default" ? name : "";
  };
  const prefix = (/** @type {Record<string, any>} */ p) => {
    const candidate = rawPrefix(p);
    if (!candidate) return p.id;
    const lower = candidate.toLowerCase();
    return rows.some(other => other.id !== p.id &&
      (rawPrefix(other).toLowerCase() === lower || String(other.id).toLowerCase() === lower))
      ? p.id : candidate;
  };
  const slash = target.indexOf("/");
  if (slash > 0 && slash < target.length - 1) {
    const head = target.slice(0, slash);
    const rest = target.slice(slash + 1);
    if (head === "default") return { target, key: "default/" + rest, display: rest };
    const provider = rows.find(p => p.id === head)
      || rows.find(p => prefix(p) === head)
      || rows.find(p => String(prefix(p)).toLowerCase() === head.toLowerCase());
    if (provider) return { target, key: provider.id + "/" + rest, display: prefix(provider) + "/" + rest };
  }
  return { target, key: "default/" + target, display: target };
}

/**
 * @param {Record<string, any>} profiles
 * @param {{target: string, key: string, display: string}} route
 */
export function effectiveContextProfile(profiles, route) {
  for (const key of [route.key, route.target, route.display]) {
    if (Object.prototype.hasOwnProperty.call(profiles, key)) return cloneJson(profiles[key]);
  }
  return null;
}

/**
 * Replace precisely one stable route's aliases; other route drafts survive switching.
 * A null profile is an explicit route removal, including a TOML-supplied profile.
 * @param {Record<string, any>} profiles
 * @param {{key: string}} route
 * @param {Record<string, any> | null} profile
 * @param {Record<string, any>[]} providers
 * @returns {Record<string, any>}
 */
export function editContextProfile(profiles, route, profile, providers) {
  const retained = Object.entries(profiles).filter(([name]) =>
    resolveContextProfileRoute(name, providers)?.key !== route.key);
  if (profile !== null) retained.push([route.key, cloneJson(profile)]);
  return Object.fromEntries(retained);
}

/**
 * Restore this route's exact TOML entries, preserving unrelated UI overrides.
 * @param {Record<string, any>} profiles
 * @param {Record<string, any>} base
 * @param {{key: string}} route
 * @param {Record<string, any>[]} providers
 */
export function restoreBaseContextProfile(profiles, base, route, providers) {
  const cleaned = editContextProfile(profiles, route, null, providers);
  return Object.fromEntries([
    ...Object.entries(cleaned),
    ...Object.entries(base).filter(([name]) => resolveContextProfileRoute(name, providers)?.key === route.key)
      .map(([name, row]) => [name, cloneJson(row)]),
  ]);
}

/**
 * @param {string} raw
 * @returns {number | string | null}
 */
export function parseProfileWindow(raw) {
  const value = raw.trim();
  if (!value) return null;
  const n = Number(value);
  return /^\d+$/.test(value) && Number.isSafeInteger(n) ? n : value;
}

/** @param {string} raw @returns {number | string} */
export function parseProfilePercentage(raw) {
  const value = raw.trim();
  const n = Number(value);
  return /^(?:\d+(?:\.\d*)?|\.\d+)$/.test(value) && Number.isFinite(n) ? n : value;
}

/**
 * Lower dependent thresholds deterministically when the auto threshold is reduced;
 * explicitly disabled early stages (null/false) are never re-enabled.
 * @param {Record<string, any>} ratios
 * @param {string} field
 * @param {unknown} value
 */
export function editContextRatio(ratios, field, value) {
  const next = { ...ratios, [field]: value };
  if (typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 100) {
    if (field === "auto_compact_pct") {
      for (const key of ["warning_pct", "phase_early_pct", "ordinary_early_pct"]) {
        if (typeof next[key] === "number") next[key] = Math.min(next[key], value);
      }
    }
    if (field === "ordinary_early_pct" && typeof next.phase_early_pct === "number") {
      next.phase_early_pct = Math.min(next.phase_early_pct, value);
    }
    if (field === "max_keep_recent_pct" && typeof next.keep_recent_pct === "number") {
      next.keep_recent_pct = Math.min(next.keep_recent_pct, value);
    }
  }
  return next;
}

/**
 * Exact validation mirrors Python boundary; invalid partial strings survive in draft
 * and block saving instead of being rounded or silently discarded.
 * @param {unknown} profiles
 * @returns {string | null}
 */
export function validateModelContextProfiles(profiles) {
  if (profiles === null) return null; // explicit reset to TOML
  if (!profiles || typeof profiles !== "object" || Array.isArray(profiles)) return "上下文画像必须为对象";
  for (const [name, raw] of Object.entries(profiles)) {
    if (!name.trim() || name.trim().length > 200 || /[\x00-\x1f\x7f]/.test(name)) return "上下文画像路由名非法";
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return name + " 的画像必须为对象";
    const row = /** @type {Record<string, any>} */ (raw);
    if (Object.keys(row).some(key => !["window_tokens", "ratios"].includes(key))) return name + " 含不支持的画像字段";
    if (row.window_tokens != null && (!Number.isSafeInteger(row.window_tokens) || row.window_tokens < 4096)) {
      return name + "：上下文窗口必须为不少于 4096 的整数";
    }
    if (row.ratios == null) continue;
    if (typeof row.ratios !== "object" || Array.isArray(row.ratios)) return name + "：比例配置必须为对象";
    const ratios = { ...DEFAULT_CONTEXT_RATIOS, ...row.ratios };
    for (const [key, val] of Object.entries(ratios)) {
      if (!Object.prototype.hasOwnProperty.call(DEFAULT_CONTEXT_RATIOS, key)) return name + "：未知比例字段 " + key;
      if (optionalEarlyRatios.has(key) && (val === null || val === false)) continue;
      if (typeof val !== "number" || !Number.isFinite(val) || val < 0 || val > 100) {
        return name + "：" + key + " 必须为 0–100 的有限数值";
      }
    }
    if (ratios.warning_pct > ratios.auto_compact_pct) return name + "：预警比例不能超过自动压缩比例";
    if (ratios.max_keep_recent_pct > 25 || ratios.keep_recent_pct > ratios.max_keep_recent_pct) {
      return name + "：保留比例不能超过保留上限（安全上限 25%）";
    }
    for (const key of optionalEarlyRatios) {
      if (typeof ratios[key] === "number" && ratios[key] > ratios.auto_compact_pct) {
        return name + "：提前压缩比例不能超过自动压缩比例";
      }
    }
    if (typeof ratios.phase_early_pct === "number" && typeof ratios.ordinary_early_pct === "number" &&
        ratios.phase_early_pct > ratios.ordinary_early_pct) {
      return name + "：阶段提前压缩比例不能超过普通提前压缩比例";
    }
  }
  return null;
}

/**
 * 仅保留 settings.save 真正消费的领域字段（剔除 UI 辅助字段与只读元数据）。
 * 严格区分省略、null、false、0 与空字符串。
 * @param {Record<string, any>} draft
 * @param {{
 *   wsInitialSerialized?: string,
 *   wsSelectedProvider?: string,
 *   initialNetBindMode?: string,
 *   initialNetBindHosts?: string,
 *   session?: string,
 *   contextProfilesInitialSerialized?: string,
 *   privacyProxyInitialSerialized?: string,
 *   sourceInitialSerialized?: Partial<Record<SourceStoreKey, string>>,
 * }} [opts]
 * @returns {{
 *   payload: Record<string, unknown>,
 *   comparable: Record<string, unknown>,
 *   bindChanged: boolean,
 * }}
 */
export function buildSettingsSubmission(draft, opts = {}) {
  const skills = Array.isArray(draft.skills) ? draft.skills : [];
  const disabledSkills = skills.filter((skill) => skill && !skill.enabled).map((skill) => skill.name);
  const providers = normalizeProviderForms(draft.providers);

  /** @type {Record<string, unknown>} */
  const domain = {
    model: draft.model ?? "",
    baseUrl: draft.baseUrl ?? "",
    apiKey: draft.apiKey ?? "",
    apiKeyName: draft.apiKeyName ?? "",
    proxy: draft.proxy ?? "",
    judgeModel: draft.judgeModel ?? "",
    userName: draft.userName ?? "",
    agentName: draft.agentName ?? "",
    suggestNext: Boolean(draft.suggestNext),
    suggestCount: draft.suggestCount,
    experts: cloneJson(Array.isArray(draft.experts) ? draft.experts : []),
    hooks: cloneJson(Array.isArray(draft.hooks) ? draft.hooks : []),
    keys: cloneJson(draft.keys && typeof draft.keys === "object" ? draft.keys : {}),
    disabledSkills,
    soul: draft.soul ?? "",
    userProfile: draft.userProfile ?? "",
    providers,
  };

  // 可选顶层字段：仅在 draft 存在对应键时才透传（保留省略 vs null/0/"" 语义）
  const optionalKeys = [
    "api",
    "reasoningEffort",
    "reasoningOffValue",
    "auxModels",
    "additionalDirs",
    "subagentModel",
    "subagentReasoningEffort",
    "subagentTimeoutSeconds",
    "maxSubagentDepth",
    "maxActiveSubagents",
    "subagentInheritMcp",
    "worktreePostApplyCmd",
    "policyModes",
    "orchestrationPreset",
  ];
  for (const key of optionalKeys) {
    if (Object.prototype.hasOwnProperty.call(draft, key) && draft[key] !== undefined) {
      domain[key] = cloneJson(draft[key]);
    }
  }

  const ws = draft.webSearch;
  const wsLocked = Boolean(ws?.lockedByConfigToml);
  const wsPayload = normalizeWebSearchPayload(ws, opts.wsSelectedProvider ?? String(ws?.provider ?? ""));
  const wsSerialized = JSON.stringify(wsPayload);
  // A new-server source store (including an empty one) supersedes the old flat editor.
  // Unknown versions must not fall back to legacy writes either.
  const hasSearchSources = Object.prototype.hasOwnProperty.call(draft, "searchSources")
    && draft.searchSources != null;
  if (!hasSearchSources && !wsLocked && opts.wsInitialSerialized !== undefined && wsSerialized !== opts.wsInitialSerialized) {
    domain.webSearch = cloneJson(wsPayload);
  }

  let bindChanged = false;
  const netPayload = normalizeWebNetworkPayload(draft.webNetwork);
  if (netPayload) {
    domain.webNetwork = cloneJson(netPayload);
    const initialMode = opts.initialNetBindMode ?? "loopback";
    const initialHosts = opts.initialNetBindHosts ?? "";
    const curHosts = Array.isArray(netPayload.bindHosts)
      ? netPayload.bindHosts.join("\n")
      : String(netPayload.bindHosts ?? "");
    bindChanged = netPayload.bindMode !== initialMode || curHosts !== initialHosts;
  }

  const comparable = cloneJson(domain);
  const payload = cloneJson(domain);
  if (Object.prototype.hasOwnProperty.call(draft, "modelContextProfiles")
      && (draft.modelContextProfilesVersion === undefined || draft.modelContextProfilesVersion === 1)) {
    comparable.modelContextProfiles = cloneJson(draft.modelContextProfiles);
    const serial = canonicalStringify(draft.modelContextProfiles);
    if (opts.contextProfilesInitialSerialized === undefined
        || opts.contextProfilesInitialSerialized !== serial) {
      payload.modelContextProfiles = cloneJson(draft.modelContextProfiles);
    }
  }
  const privacy = normalizePrivacyProxy(draft.privacyProxy);
  if (privacy) {
    comparable.privacyProxy = privacy;
    if (opts.privacyProxyInitialSerialized !== undefined
        && opts.privacyProxyInitialSerialized !== canonicalStringify(privacy)) {
      payload.privacyProxy = cloneJson(privacy);
    }
  }
  for (const kind of SOURCE_STORE_KEYS) {
    const source = normalizeSourceStore(kind, draft[kind]);
    if (!source) continue;
    // Comparable includes all supported stores. Only explicit source edits are persisted,
    // so saving unrelated fields never migrates legacy search or disables auto discovery.
    const explicit = draft[kind]?._explicitSave === true;
    comparable[kind] = explicit ? { ...source, _explicitSave: true } : source;
    const initial = opts.sourceInitialSerialized?.[kind];
    if (initial !== undefined && (explicit || canonicalStringify(source) !== initial)
        && !draft[kind]?.overrideSource) {
      payload[kind] = cloneJson(source);
    }
  }
  if (opts.session) {
    payload.session = opts.session;
  }

  return { payload, comparable, bindChanged };
}

/**
 * 判断当前规范化草稿相对基线是否存在未保存修改。
 * @param {Record<string, unknown>} baselineComparable
 * @param {Record<string, unknown>} currentComparable
 * @returns {boolean}
 */
export function isSettingsDirty(baselineComparable, currentComparable) {
  return canonicalStringify(baselineComparable) !== canonicalStringify(currentComparable);
}

/**
 * 去除只写不读的密钥字段，供 unknown-outcome 重读比对使用（绝不要求服务端回传真实密钥）。
 * @param {Record<string, unknown>} comparable
 * @returns {Record<string, unknown>}
 */
export function stripWriteOnlySecrets(comparable) {
  const copy = cloneJson(comparable);
  delete copy.apiKey;
  if (Array.isArray(copy.providers)) {
    copy.providers = copy.providers.map((item) => {
      if (!item || typeof item !== "object") return item;
      const next = { ...item };
      delete next.apiKey;
      return next;
    });
  }
  if (copy.webSearch && typeof copy.webSearch === "object") {
    const ws = { .../** @type {Record<string, unknown>} */ (copy.webSearch) };
    delete ws.apiKey;
    copy.webSearch = ws;
  }
  for (const kind of SOURCE_STORE_KEYS) {
    const source = /** @type {Record<string, any> | undefined} */ (copy[kind]);
    if (!source || !Array.isArray(source.sources)) continue;
    source.sources = source.sources.map((/** @type {Record<string, any>} */ row) => {
      const next = { ...row };
      delete next.apiKey;
      delete next.clearApiKey;
      return next;
    });
  }
  return copy;
}

/**
 * 保存请求出现未知结果（断线/超时）后，将提交快照与重读的权威快照比对：
 * - "confirmed": 可读领域字段一致（不是本次写入确定落盘的凭证）；
 * - "diverged": 与提交快照不一致，需用户确认是否覆盖或放弃；
 * - "unverifiable": 重读失败/无快照或存在无法回读验证的密钥操作。
 * @param {Record<string, unknown> | null | undefined} submittedComparable
 * @param {Record<string, unknown> | null | undefined} reloadedComparable
 * @returns {"confirmed" | "diverged" | "unverifiable"}
 */
export function reconcileAfterUnknownOutcome(submittedComparable, reloadedComparable) {
  if (!submittedComparable || !reloadedComparable) return "unverifiable";
  const left = stripWriteOnlySecrets(submittedComparable);
  const right = stripWriteOnlySecrets(reloadedComparable);
  if (canonicalStringify(left) !== canonicalStringify(right)) return "diverged";
  // Write-only changes cannot be confirmed by a GET that never echoes secrets.
  const submitted = /** @type {Record<string, any>} */ (submittedComparable);
  if (submitted.apiKey || submitted.providers?.some?.((/** @type {Record<string, unknown>} */ p) => p.apiKey) ||
      submitted.webSearch?.apiKey || submitted.webSearch?.clearApiKey ||
      SOURCE_STORE_KEYS.some(kind => submitted[kind]?.sources?.some(
        (/** @type {Record<string, any>} */ row) => row.apiKey || row.clearApiKey))) return "unverifiable";
  return "confirmed";
}

/**
 * 保存确认成功后，仅将 baseline 推进到该次已提交快照（不覆盖提交期间的新编辑）。
 * @param {Record<string, unknown>} submittedComparable
 * @returns {Record<string, unknown>}
 */
export function advanceBaselineToSubmitted(submittedComparable) {
  return cloneJson(submittedComparable);
}

/**
 * Three-way reapply of independent, non-secret scalar fields only.
 * Compound settings (provider credentials, hooks, networks, lists) stay in the
 * old draft for manual review; overlapping edits are never overwritten.
 * @param {Record<string, unknown>} baseline
 * @param {Record<string, unknown>} draft
 * @param {Record<string, unknown>} latest
 * @returns {{ patch: Record<string, unknown>, blocked: string[] }}
 */
export function planSettingsReapply(baseline, draft, latest) {
  const safe = new Set(["userName", "agentName", "soul", "userProfile", "suggestNext",
    "suggestCount", "subagentTimeoutSeconds", "maxSubagentDepth", "maxActiveSubagents"]);
  /** @type {Record<string, unknown>} */
  const patch = {};
  /** @type {string[]} */
  const blocked = [];
  for (const key of new Set([...Object.keys(baseline), ...Object.keys(draft)])) {
    if (canonicalStringify(baseline[key]) === canonicalStringify(draft[key])) continue;
    if (!safe.has(key)) {
      blocked.push(key);
      continue;
    }
    if (canonicalStringify(latest[key]) === canonicalStringify(draft[key])) continue;
    if (canonicalStringify(latest[key]) !== canonicalStringify(baseline[key])) {
      blocked.push(key);
      continue;
    }
    patch[key] = cloneJson(draft[key]);
  }
  return { patch, blocked };
}
