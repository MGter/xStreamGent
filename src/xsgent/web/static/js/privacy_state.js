// 会话实时隐私统计，只保留计数与有界幂等键。不得保存原值、别名、提示词或工具参数。
const MAX_SEEN_KEYS = 4096;

const SAFE_CATEGORIES = new Set([
  "project", "custom_term", "custom_keyword", "custom_regex", "workspace", "path",
  "home", "home_user", "username", "unc_path", "email", "url", "ssh_target",
  "host", "internal_host", "ip", "ipv4", "ipv6", "ip_cidr", "private_key", "jwt",
  "api_key_sk", "github_token", "slack_token", "google_api_key", "aws_access_key",
  "auth_header", "cookie_header", "bearer", "url_credential", "secret_kv",
  "secret_kv_numeric", "secret", "url_secret", "overlap",
]);

function count(value) {
  return Number.isSafeInteger(value) && value > 0 ? value : 0;
}
function keyPart(value) {
  return typeof value === "string" && /^[A-Za-z0-9_.:-]{1,200}$/.test(value) ? value : "";
}
function cappedAdd(left, right) {
  return Math.min(Number.MAX_SAFE_INTEGER, left + right);
}

export function createPrivacyStatsState({ sessionId = "", enabled = false } = {}) {
  return {
    sessionId: String(sessionId || ""),
    enabled: Boolean(enabled),
    statusKnown: false,
    configuredEnabled: null,
    observed: false,
    scopeGeneration: 1,
    totalRequestsChecked: 0,
    totalRequestsSent: 0,
    totalRequestsBlocked: 0,
    totalProcessingMs: 0,
    processingSamples: 0,
    totalHits: 0,
    secretHits: 0,
    projectHits: 0,
    toolRestoredCount: 0,
    toolBlockedCount: 0,
    categoryCounts: {},
    seenRequestKeys: [],
    seenToolRestoreIds: [],
    saturated: false,
  };
}

// Ring eviction would double count old retransmissions; stop at the cap instead.
function remember(state, field, key) {
  if (!key || state[field].includes(key) || state.saturated) return null;
  if (state[field].length >= MAX_SEEN_KEYS) return { ...state, saturated: true };
  return { ...state, observed: true, [field]: [...state[field], key] };
}

export function reducePrivacyEvent(state, event) {
  if (!state || !event || typeof event !== "object") return state;
  // The trusted WebSocket envelope supplies session. If two session fields
  // disagree, or no session is supplied, discard rather than infer active tab.
  const session = event.session || event.session_id || event.sessionId;
  if (!state.sessionId || session !== state.sessionId
      || (event.session && event.session_id && event.session !== event.session_id)
      || (event.session && event.sessionId && event.session !== event.sessionId)) return state;

  if (event.type === "privacy/status" && typeof event.enabled === "boolean") {
    return { ...state, enabled: event.enabled, statusKnown: true };
  }

  if (event.type === "privacy/scope_reset") {
    const generation = count(event.generation);
    return generation ? { ...state, scopeGeneration: generation, observed: true } : state;
  }

  const requestTypes = {
    "privacy/request_checked": "totalRequestsChecked",
    "privacy/request_sent": "totalRequestsSent",
    "privacy/request_blocked": "totalRequestsBlocked",
  };
  if (Object.hasOwn(requestTypes, event.type)) {
    const reqId = keyPart(event.request_id);
    const attId = keyPart(event.attempt_id);
    if (!reqId || !attId) return state;
    const next = remember(state, "seenRequestKeys", JSON.stringify([event.type, reqId, attId]));
    if (!next || next.saturated) return next || state;
    const field = requestTypes[event.type];
    next[field] = cappedAdd(state[field], 1);
    if (event.type === "privacy/request_checked" && Number.isSafeInteger(event.processing_ms) && event.processing_ms >= 0) {
      next.totalProcessingMs = cappedAdd(state.totalProcessingMs, event.processing_ms);
      next.processingSamples = cappedAdd(state.processingSamples, 1);
    }
    if (event.type !== "privacy/request_sent") return next;
    const nextCats = { ...state.categoryCounts };
    const counts = event.counts && typeof event.counts === "object" ? event.counts : {};
    for (const [k, value] of Object.entries(counts)) {
      // An unrecognized category, even if it resembles a label, is not UI data.
      const n = count(value);
      if (SAFE_CATEGORIES.has(k) && n > 0) nextCats[k] = cappedAdd(nextCats[k] || 0, n);
    }
    return {
      ...next,
      scopeGeneration: count(event.scope_generation) || state.scopeGeneration,
      totalHits: cappedAdd(state.totalHits, count(event.total_hits)),
      secretHits: cappedAdd(state.secretHits, count(event.secret_hits)),
      projectHits: cappedAdd(state.projectHits, count(event.project_hits)),
      categoryCounts: nextCats,
    };
  }

  if (event.type === "privacy/tool_restored" || event.type === "privacy/tool_blocked") {
    const callId = keyPart(event.call_id);
    if (!callId) return state;
    const next = remember(state, "seenToolRestoreIds", JSON.stringify([event.type, callId]));
    if (!next || next.saturated) return next || state;
    if (event.type === "privacy/tool_blocked") {
      next.toolBlockedCount = cappedAdd(state.toolBlockedCount, 1);
    } else {
      next.toolRestoredCount = cappedAdd(state.toolRestoredCount, count(event.restored_count));
    }
    return next;
  }
  return state;
}

export function switchPrivacyStatsSession(nextSessionId, { enabled = false } = {}) {
  return createPrivacyStatsState({ sessionId: nextSessionId, enabled });
}
