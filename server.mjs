import crypto from "node:crypto";
import fs from "node:fs";
import fsp from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import express from "express";
import { WebSocketServer } from "ws";
import { GoogleGenAI } from "@google/genai";
import { createPreviewAccess } from "./preview_access.mjs";

const execFileAsync = promisify(execFile);

const IS_MANAGED_PREVIEW = Boolean(process.env.K_SERVICE && process.env.APP_URL);
const PORT = Number(
  process.env.XSGENT_PREVIEW_PORT
  ?? (IS_MANAGED_PREVIEW && (!process.env.PORT || process.env.PORT === "8080") ? 3000 : process.env.PORT || 3000)
);
const HOST = process.env.HOST || (IS_MANAGED_PREVIEW ? "0.0.0.0" : "127.0.0.1");
const PREVIEW_TOKEN = process.env.XSGENT_PREVIEW_TOKEN || "";
const { previewOriginAllowed, previewTokenMatches, previewAuthorized } = createPreviewAccess(
  HOST,
  PREVIEW_TOKEN,
  IS_MANAGED_PREVIEW ? { trustedOrigin: process.env.APP_URL } : {},
);
const WORKSPACE_ROOT = path.resolve(process.env.XSGENT_ROOT || process.cwd());
const STATIC_DIR = path.resolve(WORKSPACE_ROOT, "src/xsgent/web/static");
const APP_VERSION = "0.31.0";
const PREVIEW_LIMIT = 256 * 1024;

// ---- Actions, Keymap & Slash Commands ---------------------------------------

const ACTIONS = [
  { id: "session.new", label: "新建会话", description: "在当前项目新建会话" },
  { id: "panel.sessions", label: "会话", description: "定位会话列表；再按一次开关" },
  { id: "panel.chat", label: "对话", description: "定位对话面板；再按一次开关" },
  { id: "panel.files", label: "目录", description: "定位目录面板；再按一次开关" },
  { id: "panel.git", label: "Git", description: "定位 Git 面板；再按一次开关" },
  { id: "panel.agents", label: "子代理", description: "定位子代理面板；再按一次开关" },
  { id: "panel.metrics", label: "统计", description: "用量、tok/s 与缓存可视化统计面板；再按一次开关" },
  { id: "settings", label: "设置", description: "模型、网络与快捷键设置" },
  { id: "panel.terminal", label: "终端", description: "定位终端面板；再按一次开关" },
  { id: "expand", label: "展开输出", description: "展开或收起当前对话里的工具结果与长提示" },
  { id: "maximize", label: "最大化", description: "最大化当前面板；再按一次还原" },
  { id: "permission", label: "切换权限", description: "read-only ⇄ workspace-write" },
  { id: "theme", label: "配色", description: "选择配色（TUI）；Web 切换深浅" },
  { id: "help", label: "快捷键速查", description: "打开或关闭本速查面板" },
];

const DEFAULT_KEYS = {
  "session.new": "alt+n",
  "panel.sessions": "alt+s",
  "panel.chat": "alt+i",
  "panel.files": "alt+e",
  "panel.git": "alt+g",
  "panel.agents": "alt+a",
  "panel.metrics": "alt+m",
  settings: "alt+p",
  "panel.terminal": "alt+j",
  expand: "ctrl+o",
  maximize: "alt+z",
  permission: "shift+tab",
  theme: "alt+t",
  help: "alt+h",
};

const SLASH_COMMANDS = [
  { name: "/model", usage: "[名称|default]", description: "查看或切换当前会话模型" },
  { name: "/effort", usage: "[auto|off|low|medium|high|xhigh|default]", description: "查看或切换当前会话思考强度" },
  { name: "/permission", usage: "[预设]", description: "查看或切换沙箱与审批预设" },
  { name: "/session", usage: "[rename <标题>]", description: "查看当前会话或修改标题" },
  { name: "/tools", usage: "", description: "列出可用工具及当前权限下的策略" },
  { name: "/stats", usage: "", description: "查看当前会话的用量与上下文统计" },
  { name: "/name", usage: "[user|agent <名称>]", description: "查看或修改显示名称" },
  { name: "/theme", usage: "[名字]", description: "查看或切换配色主题" },
  { name: "/config", usage: "", description: "打开设置页" },
  { name: "/clear", usage: "", description: "开启新会话（继承权限、名称与模型）" },
  { name: "/help", usage: "", description: "在对话区输出完整命令说明" },
];

const EFFORT_ORDER = ["auto", "off", "minimal", "low", "medium", "high", "xhigh"];
const EFFORT_LABELS = {
  auto: "自动",
  off: "关闭",
  minimal: "极简",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "最高",
  max: "最高",
};

const PERMISSION_PRESETS = {
  "read-only": { label: "只读", level: "read" },
  "workspace-write": { label: "工作区可写", level: "write" },
  "danger-full-access": { label: "完全访问", level: "danger" },
};

const API_KINDS = [
  { id: "openai-chat", label: "OpenAI Chat Completions", baseUrl: "https://api.openai.com/v1" },
  { id: "openai-responses", label: "OpenAI Responses", baseUrl: "https://api.openai.com/v1" },
  { id: "anthropic", label: "Anthropic Messages", baseUrl: "https://api.anthropic.com" },
  { id: "gemini", label: "Gemini API", baseUrl: "https://generativelanguage.googleapis.com/v1beta" },
];

const API_LABELS = Object.fromEntries(API_KINDS.map((k) => [k.id, k.label]));
const API_DEFAULT_BASE_URLS = Object.fromEntries(API_KINDS.map((k) => [k.id, k.baseUrl]));

const PROVIDER_PRESETS = [
  {
    id: "google-ai-studio",
    label: "Google AI Studio",
    api: "gemini",
    baseUrl: "https://generativelanguage.googleapis.com/v1beta",
    proxyMode: "inherit",
  },
  {
    id: "deepseek",
    label: "DeepSeek",
    api: "openai-chat",
    baseUrl: "https://api.deepseek.com",
    proxyMode: "inherit",
  },
  {
    id: "kimi",
    label: "Kimi (Moonshot)",
    api: "openai-chat",
    baseUrl: "https://api.moonshot.cn/v1",
    proxyMode: "inherit",
  },
  {
    id: "glm",
    label: "GLM (智谱)",
    api: "openai-chat",
    baseUrl: "https://open.bigmodel.cn/api/paas/v4",
    proxyMode: "inherit",
  },
  {
    id: "opencode-go",
    label: "OpenCode Go",
    api: "openai-chat",
    baseUrl: "https://opencode.ai/inference/go/openai/v1",
    proxyMode: "inherit",
  },
  {
    id: "command-code",
    label: "Command Code",
    api: "openai-chat",
    baseUrl: "https://api.commandcode.ai/provider/v1",
    proxyMode: "inherit",
  },
  {
    id: "openrouter",
    label: "OpenRouter",
    api: "openai-chat",
    baseUrl: "https://openrouter.ai/api/v1",
    proxyMode: "inherit",
  },
];

const GEMINI_DEFAULT_MODELS = ["gemini-helium", "gemini-4-hydrogen", "gemini-3.5-flash-lite"];

const DEEPSEEK_ASR_URL = "https://api.deepseek.com/v1/tools/asr";
const DEEPSEEK_ASR_HOST = "api.deepseek.com";
const DEEPSEEK_ASR_MAX_SECONDS = 120;
const DEEPSEEK_ASR_MAX_PCM_BYTES = DEEPSEEK_ASR_MAX_SECONDS * 16000 * 2;
const DEEPSEEK_ASR_MAX_RESPONSE_BYTES = 128 * 1024;

const SPEECH_PRESETS = [
  {
    id: "volcengine-doubao-realtime",
    company: "火山引擎",
    label: "豆包语音 · 实时识别",
    protocol: "doubao-asr-realtime",
    endpoint: "wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime",
    lockedHost: "openspeech.bytedance.com",
    model: "seed-asr-realtime-2.0",
    tier: "medium",
    autoPunctuate: true,
    tierSupported: false,
    autoPunctuateSupported: false,
    requiresKey: true,
    streaming: true,
  },
  {
    id: "deepseek-asr",
    company: "DeepSeek",
    label: "DeepSeek · 语音转文字（文件上传）",
    protocol: "deepseek-asr",
    endpoint: DEEPSEEK_ASR_URL,
    lockedHost: DEEPSEEK_ASR_HOST,
    model: "deepseek-asr",
    tier: "medium",
    autoPunctuate: true,
    tierSupported: false,
    autoPunctuateSupported: false,
    requiresKey: true,
    streaming: false,
    maxDurationSeconds: DEEPSEEK_ASR_MAX_SECONDS,
  },
];

const SEARCH_PRESETS = [
  {
    id: "deepseek-search",
    company: "DeepSeek",
    label: "DeepSeek 原生搜索",
    protocol: "deepseek",
    endpoint: "https://api.deepseek.com",
    model: "deepseek-chat",
    supportsProviderRef: true,
    requiresKey: true,
  },
  {
    id: "deepseek-official-search",
    company: "DeepSeek",
    label: "DeepSeek 官方直连",
    protocol: "deepseek-official",
    endpoint: "https://chat.deepseek.com",
    model: "deepseek-chat",
    supportsProviderRef: true,
    requiresKey: true,
  },
  {
    id: "tavily-search",
    company: "Tavily",
    label: "Tavily Search API",
    protocol: "tavily",
    endpoint: "https://api.tavily.com",
    supportsProviderRef: false,
    requiresKey: true,
  },
  {
    id: "brave-search",
    company: "Brave",
    label: "Brave Search API",
    protocol: "brave",
    endpoint: "https://api.search.brave.com",
    supportsProviderRef: false,
    requiresKey: true,
  },
  {
    id: "serper-search",
    company: "Serper",
    label: "Serper Google Search",
    protocol: "serper",
    endpoint: "https://google.serper.dev",
    supportsProviderRef: false,
    requiresKey: true,
  },
  {
    id: "searxng-search",
    company: "自托管 / SearXNG",
    label: "SearXNG 实例",
    protocol: "searxng",
    endpoint: "",
    supportsProviderRef: false,
    requiresKey: false,
  },
];

const BOOK_TIERS = [
  { level: 1, tierName: "短篇初逢", title: "《麦琪的礼物》", author: "欧·亨利", threshold: 2_500, maxTokens: 30_000, unit: "篇", unitTokens: 2_500 },
  { level: 2, tierName: "星际童话", title: "《小王子》", author: "圣埃克苏佩里", threshold: 30_000, maxTokens: 200_000, unit: "本", unitTokens: 25_000 },
  { level: 3, tierName: "魔幻长卷", title: "《百年孤独》", author: "马尔克斯", threshold: 200_000, maxTokens: 1_500_000, unit: "本", unitTokens: 180_000 },
  { level: 4, tierName: "全集殿堂", title: "《莎士比亚全集》", author: "莎士比亚", threshold: 1_500_000, maxTokens: 15_000_000, unit: "套", unitTokens: 1_200_000 },
  { level: 5, tierName: "文学长河", title: "《人间喜剧》全集", author: "巴尔扎克", threshold: 15_000_000, maxTokens: 150_000_000, unit: "套", unitTokens: 10_000_000 },
  { level: 6, tierName: "百科典藏", title: "《大英百科全书》", author: "32 卷全本", threshold: 150_000_000, maxTokens: 1_500_000_000, unit: "套", unitTokens: 60_000_000 },
  { level: 7, tierName: "文明总汇", title: "《四库全书》", author: "清代大型丛书", threshold: 1_500_000_000, maxTokens: 15_000_000_000, unit: "套", unitTokens: 1_200_000_000 },
  { level: 8, tierName: "世界书海", title: "《古腾堡世界书库》", author: "约 7 万册公版经典", threshold: 15_000_000_000, maxTokens: null, unit: "座", unitTokens: 6_000_000_000 },
];

// ---- Helpers ----------------------------------------------------------------

function nowIso() {
  return new Date().toISOString();
}

function formatCount(n) {
  const v = Math.max(0, Number(n) || 0);
  if (v < 1000) return String(Math.round(v));
  let scaled = v;
  for (const unit of ["K", "M", "B", "T"]) {
    scaled /= 1000;
    const rounded = Math.round(scaled * 10) / 10;
    if (rounded < 1000 || unit === "T") {
      return `${String(rounded).replace(/\.0$/, "")}${unit}`;
    }
  }
  return String(Math.round(v));
}

function shortenPath(p, maxChars = 48) {
  const home = os.homedir();
  let s = String(p || "");
  if (home && s.startsWith(home)) {
    s = "~" + s.slice(home.length);
  }
  if (s.length <= maxChars) return s;
  const parts = s.split(path.sep).filter(Boolean);
  if (parts.length <= 2) return s.slice(-maxChars);
  return `…/${parts.slice(-2).join("/")}`;
}

function newId(prefix = "s") {
  return `${prefix}_${Date.now().toString(36)}_${crypto.randomBytes(4).toString("hex")}`;
}

function computeAssetVersion() {
  try {
    const hash = crypto.createHash("sha256");
    for (const file of ["index.html", "app.css", "js/app.js"]) {
      const full = path.join(STATIC_DIR, file);
      if (fs.existsSync(full)) {
        hash.update(file);
        hash.update(fs.readFileSync(full));
      }
    }
    return hash.digest("hex").slice(0, 16);
  } catch {
    return "0";
  }
}

const ASSET_VERSION = computeAssetVersion();

// ---- In-memory Runtime State ------------------------------------------------

let settingsRevision = `rev_${Date.now().toString(36)}`;
function bumpSettingsRevision() {
  settingsRevision = `rev_${Date.now().toString(36)}_${crypto.randomBytes(2).toString("hex")}`;
  return settingsRevision;
}

function normalizeApiKind(raw) {
  const value = String(raw || "").trim();
  if (value === "chat_completions") return "openai-chat";
  if (value === "responses") return "openai-responses";
  return API_LABELS[value] ? value : "openai-chat";
}

function maskSecret(secret) {
  const value = String(secret || "").trim();
  if (!value) return "";
  if (value.length <= 16) return "•".repeat(Math.min(12, Math.max(8, value.length)));
  return `${value.slice(0, 5)}${"•".repeat(8)}${value.slice(-4)}`;
}

const runtimeSettings = {
  model: process.env.XSGENT_MODEL || "gpt-4o-mini",
  baseUrl: process.env.OPENAI_BASE_URL || "https://api.openai.com/v1",
  apiKey: process.env.OPENAI_API_KEY || "",
  apiKeyName: "",
  proxy: "",
  judgeModel: "",
  api: normalizeApiKind(process.env.XSGENT_API || "openai-chat"),
  reasoningEffort: "auto",
  reasoningOffValue: "",
  userName: "你",
  agentName: "xSgent",
  soul: "",
  userProfile: "",
  suggestNext: true,
  suggestCount: 3,
  subagentModel: "",
  subagentReasoningEffort: "inherit",
  subagentTimeoutSeconds: 300,
  maxSubagentDepth: 2,
  maxActiveSubagents: 4,
  subagentInheritMcp: false,
  worktreePostApplyCmd: "",
  additionalDirs: [],
  keys: { ...DEFAULT_KEYS },
  auxModels: {
    title: "",
    suggest: "",
    compaction: "",
    judge: "",
    instructions_clean: "",
    web_digest: "",
    auto_review: "",
  },
  webSearch: {
    enabled: false,
    provider: "disabled",
    maxResults: 5,
  },
  speechSources: {
    schemaVersion: 1,
    enabled: false,
    defaultSourceId: "",
    overrideSource: "",
    sources: [],
  },
  searchSources: {
    schemaVersion: 2,
    enabled: false,
    defaultSourceId: "",
    overrideSource: "",
    sources: [],
  },
  webNetwork: {
    mode: "local",
    bindHosts: [HOST],
    allowlist: [],
    denylist: [],
    trustProxy: false,
    activeHosts: [HOST],
    activePort: PORT,
    clientIp: "127.0.0.1",
  },
  providers: [
    {
      id: "google-ai-studio",
      name: "Google AI Studio",
      api: "gemini",
      baseUrl: API_DEFAULT_BASE_URLS.gemini,
      apiKey: "",
      apiKeyEnv: "GEMINI_API_KEY",
      models: [...GEMINI_DEFAULT_MODELS],
      maxOutputTokens: null,
      reasoningOffValue: "",
      proxyMode: "inherit",
      proxy: "",
      enabled: Boolean(process.env.GEMINI_API_KEY),
      source: "ui",
    },
  ],
  experts: [],
  hooks: [],
  disabledSkills: [],
  modelContextProfiles: {},
  modelContextBaseProfiles: {},
  modelContextGlobalRatios: null,
  modelContextGlobalWindow: 256000,
  orchestrationPreset: "direct",
  policyModes: {
    branch_budget_mode: "balanced",
    file_hint_mode: "auto",
    read_budget_mode: "balanced",
    request_guard_mode: "warn",
    claim_gate_mode: "off",
    effort_policy_mode: "auto",
  },
};

function resolveProviderKey(provider) {
  if (!provider) return "";
  if (provider.id === "default") {
    const explicit = String(provider.apiKey || runtimeSettings.apiKey || "").trim();
    if (explicit) return explicit;
    if (normalizeApiKind(provider.api || runtimeSettings.api) === "gemini") {
      return String(process.env.GEMINI_API_KEY || "").trim();
    }
    return "";
  }
  const explicit = String(provider.apiKey || "").trim();
  if (explicit) return explicit;
  const envName = String(provider.apiKeyEnv || "").trim();
  if (envName && process.env[envName]) {
    return String(process.env[envName]).trim();
  }
  if (normalizeApiKind(provider.api) === "gemini" && envName === "GEMINI_API_KEY") {
    return String(process.env.GEMINI_API_KEY || "").trim();
  }
  return "";
}

function providerPrefixFor(provider, allProviders) {
  if (!provider || provider.id === "default") return "";
  const raw = String(provider.name || "").trim().replaceAll("/", "-");
  if (!raw || raw.toLowerCase() === "default") return provider.id || "";
  const dup = allProviders.some(
    (item) =>
      item !== provider &&
      item.id !== "default" &&
      (String(item.name || "").trim().replaceAll("/", "-").toLowerCase() === raw.toLowerCase() ||
        String(item.id || "").toLowerCase() === raw.toLowerCase())
  );
  return dup ? provider.id || raw : raw;
}

function toProviderRow(provider) {
  const api = normalizeApiKind(provider.api);
  const envName = String(provider.apiKeyEnv || "").trim();
  const explicitKey = String(provider.apiKey || "").trim();
  const envKey = envName ? String(process.env[envName] || "").trim() : "";
  const effectiveKey = resolveProviderKey(provider);
  const models = Array.isArray(provider.models) ? provider.models.filter(Boolean) : [];
  return {
    id: provider.id,
    name: provider.name || (provider.id === "default" ? "默认" : provider.id),
    label: provider.name || (provider.id === "default" ? "默认" : provider.id),
    api,
    apiLabel: API_LABELS[api] || api,
    baseUrl: provider.baseUrl || API_DEFAULT_BASE_URLS[api] || "",
    hasKey: Boolean(effectiveKey),
    keyPreview: explicitKey ? maskSecret(explicitKey) : envKey ? "" : "",
    apiKeyEnv: envName,
    models,
    available: models.length || (api === "gemini" ? GEMINI_DEFAULT_MODELS.length : 0),
    maxOutputTokens: provider.maxOutputTokens ?? null,
    reasoningOffValue: provider.reasoningOffValue || "",
    proxyMode: provider.proxyMode || "inherit",
    proxy: provider.proxy || "",
    enabled: provider.id === "default" ? true : Boolean(provider.enabled),
    source: provider.source || (provider.id === "default" ? "default" : "ui"),
    readonly: provider.id === "default" || provider.source === "config",
  };
}

function buildDefaultProviderConfig() {
  const api = normalizeApiKind(runtimeSettings.api);
  return {
    id: "default",
    name: runtimeSettings.apiKeyName || "默认",
    api,
    baseUrl: runtimeSettings.baseUrl || API_DEFAULT_BASE_URLS[api] || "",
    apiKey: runtimeSettings.apiKey,
    apiKeyEnv: api === "gemini" && !runtimeSettings.apiKey && process.env.GEMINI_API_KEY ? "GEMINI_API_KEY" : "",
    models: [],
    maxOutputTokens: null,
    reasoningOffValue: runtimeSettings.reasoningOffValue || "",
    proxyMode: "inherit",
    proxy: runtimeSettings.proxy || "",
    enabled: true,
    source: "default",
  };
}

function buildProviderRows() {
  return [toProviderRow(buildDefaultProviderConfig()), ...runtimeSettings.providers.map(toProviderRow)];
}

function redactSourceStore(store, expectedVersion) {
  const list = Array.isArray(store?.sources) ? store.sources : [];
  return {
    schemaVersion: expectedVersion,
    enabled: Boolean(store?.enabled),
    defaultSourceId: String(store?.defaultSourceId || ""),
    overrideSource: String(store?.overrideSource || ""),
    sources: list.map((row) => {
      const secret = String(row.apiKey || "").trim();
      const { apiKey: _hidden, clearApiKey: _clear, ...rest } = row;
      return {
        ...rest,
        hasKey: Boolean(secret),
        apiKeyPreview: secret ? maskSecret(secret) : "",
      };
    }),
  };
}

function mergeSavedSourceStore(prevStore, incoming, expectedVersion) {
  if (!incoming || typeof incoming !== "object" || incoming.schemaVersion !== expectedVersion || !Array.isArray(incoming.sources)) {
    return prevStore;
  }
  const prevById = new Map((prevStore?.sources || []).map((item) => [item.id, item]));
  const sources = incoming.sources
    .filter((item) => item && typeof item === "object" && !Array.isArray(item))
    .map((item) => {
      const id = String(item.id || "").trim() || newId("src");
      const prev = prevById.get(id);
      const clearApiKey = Boolean(item.clearApiKey);
      const incomingKey = String(item.apiKey || "").trim();
      const sameTarget =
        prev &&
        String(prev.protocol || "") === String(item.protocol || "") &&
        String(prev.endpoint || "").trim() === String(item.endpoint || "").trim();
      const apiKey = clearApiKey
        ? ""
        : incomingKey || (sameTarget ? String(prev?.apiKey || "").trim() : "");
      return {
        ...item,
        id,
        apiKey,
        clearApiKey: false,
      };
    });
  return {
    schemaVersion: expectedVersion,
    enabled: Boolean(incoming.enabled),
    defaultSourceId: String(incoming.defaultSourceId || ""),
    overrideSource: String(prevStore?.overrideSource || ""),
    sources,
  };
}

function encodePcm16Wav(pcmBuffer, sampleRate = 16000) {
  const dataSize = pcmBuffer.length;
  const header = Buffer.alloc(44);
  header.write("RIFF", 0, 4, "ascii");
  header.writeUInt32LE(36 + dataSize, 4);
  header.write("WAVE", 8, 4, "ascii");
  header.write("fmt ", 12, 4, "ascii");
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20); // PCM
  header.writeUInt16LE(1, 22); // mono
  header.writeUInt32LE(sampleRate, 24);
  header.writeUInt32LE(sampleRate * 2, 28); // byteRate
  header.writeUInt16LE(2, 32); // blockAlign
  header.writeUInt16LE(16, 34); // bitsPerSample
  header.write("data", 36, 4, "ascii");
  header.writeUInt32LE(dataSize, 40);
  return Buffer.concat([header, pcmBuffer]);
}

function resolveActiveSpeechSource() {
  const store = runtimeSettings.speechSources;
  if (!store?.enabled || !Array.isArray(store.sources)) return null;
  const source = store.sources.find(
    (item) => item.id === store.defaultSourceId && item.enabled !== false && String(item.apiKey || "").trim()
  );
  return source ? { ...source, apiKey: String(source.apiKey).trim() } : null;
}

async function transcribeDeepSeekAsr(apiKey, wavBuffer, { signal, timeoutMs = 35_000 } = {}) {
  const key = String(apiKey || "").trim();
  if (!key) {
    const err = new Error("missing_key");
    err.errorKind = "missing_key";
    throw err;
  }
  const controller = new AbortController();
  const onAbort = () => controller.abort();
  signal?.addEventListener("abort", onAbort, { once: true });
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const form = new FormData();
    form.append("file", new Blob([wavBuffer], { type: "audio/wav" }), "speech.wav");
    const response = await fetch(DEEPSEEK_ASR_URL, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${key}`,
        Accept: "application/json",
      },
      body: form,
      redirect: "manual",
      signal: controller.signal,
    });
    if (response.status >= 300 && response.status < 400) {
      const err = new Error("redirect_blocked");
      err.errorKind = "protocol";
      throw err;
    }
    if (response.status === 401 || response.status === 403) {
      const err = new Error("auth_failed");
      err.errorKind = "auth";
      throw err;
    }
    if (response.status === 429) {
      const err = new Error("rate_limited");
      err.errorKind = "rate_limit";
      throw err;
    }
    if (!response.ok) {
      const err = new Error(`http_${response.status}`);
      err.errorKind = "protocol";
      throw err;
    }
    const chunks = [];
    let size = 0;
    for await (const chunk of response.body || []) {
      size += chunk.byteLength;
      if (size > DEEPSEEK_ASR_MAX_RESPONSE_BYTES) {
        controller.abort();
        const err = new Error("response_too_large");
        err.errorKind = "protocol";
        throw err;
      }
      chunks.push(Buffer.from(chunk));
    }
    let payload;
    try {
      payload = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks, size)));
    } catch {
      const err = new Error("invalid_json");
      err.errorKind = "protocol";
      throw err;
    }
    if (!payload || typeof payload !== "object" || typeof payload.text !== "string") {
      const err = new Error("missing_text");
      err.errorKind = "protocol";
      throw err;
    }
    return payload;
  } catch (err) {
    if (err?.errorKind) throw err;
    const wrapped = new Error(err?.name === "AbortError" ? "timeout" : "network");
    wrapped.errorKind = err?.name === "AbortError" ? "timeout" : "network";
    throw wrapped;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", onAbort);
  }
}

const fetchedModelsByProvider = new Map();

function providerCacheKey(provider) {
  const id = String(provider?.id || "default").trim() || "default";
  const base = String(provider?.baseUrl || "").trim().replace(/\/+$/, "").toLowerCase();
  return `${id}::${base}`;
}

function getCachedProviderModels(provider) {
  const byExact = fetchedModelsByProvider.get(providerCacheKey(provider));
  if (Array.isArray(byExact) && byExact.length) return byExact;
  const byId = fetchedModelsByProvider.get(String(provider?.id || "default").trim() || "default");
  return Array.isArray(byId) ? byId : [];
}

function cacheProviderModels(provider, models) {
  const clean = Array.isArray(models)
    ? [...new Set(models.map((m) => String(m || "").trim()).filter(Boolean))]
    : [];
  if (!clean.length) return;
  const id = String(provider?.id || "default").trim() || "default";
  fetchedModelsByProvider.set(id, clean);
  fetchedModelsByProvider.set(providerCacheKey(provider), clean);
}

function buildAvailableModels() {
  const out = [];
  const push = (name) => {
    const clean = String(name || "").trim();
    if (clean && !out.includes(clean)) out.push(clean);
  };
  push(runtimeSettings.model);
  const def = buildDefaultProviderConfig();
  const defFetched = getCachedProviderModels(def);
  if (defFetched.length) {
    for (const m of defFetched) push(m);
  } else if (normalizeApiKind(runtimeSettings.api) === "gemini") {
    for (const m of GEMINI_DEFAULT_MODELS) push(m);
  } else {
    for (const m of ["gpt-4o-mini", "gpt-4o", "deepseek-chat", "claude-sonnet-4-5"]) push(m);
  }
  const all = [def, ...runtimeSettings.providers];
  for (const p of runtimeSettings.providers) {
    if (!p.enabled) continue;
    const prefix = providerPrefixFor(p, all);
    const cached = getCachedProviderModels(p);
    const list = Array.isArray(p.models) && p.models.length
      ? p.models
      : cached.length
        ? cached
        : normalizeApiKind(p.api) === "gemini"
          ? GEMINI_DEFAULT_MODELS
          : [];
    for (const m of list) {
      push(prefix ? `${prefix}/${m}` : m);
    }
  }
  return out;
}

function resolveModelTarget(rawModelName) {
  const full = String(rawModelName || runtimeSettings.model || "").trim();
  const slashIdx = full.indexOf("/");
  if (slashIdx > 0) {
    const prefix = full.slice(0, slashIdx).trim().toLowerCase();
    const model = full.slice(slashIdx + 1).trim();
    const all = [buildDefaultProviderConfig(), ...runtimeSettings.providers];
    const matched = runtimeSettings.providers.find((p) => {
      if (!p.enabled) return false;
      const pfx = providerPrefixFor(p, all).toLowerCase();
      return p.id.toLowerCase() === prefix || pfx === prefix;
    });
    if (matched && model) {
      return {
        provider: matched,
        providerLabel: matched.name || matched.id,
        api: normalizeApiKind(matched.api),
        baseUrl: (matched.baseUrl || API_DEFAULT_BASE_URLS[normalizeApiKind(matched.api)] || "").trim(),
        apiKey: resolveProviderKey(matched),
        model,
      };
    }
  }
  const def = buildDefaultProviderConfig();
  return {
    provider: def,
    providerLabel: "default",
    api: def.api,
    baseUrl: def.baseUrl,
    apiKey: resolveProviderKey(def),
    model: full || runtimeSettings.model,
  };
}

function createGeminiClient(apiKey, baseUrl = "") {
  const httpOptions = {
    headers: { "User-Agent": "aistudio-build" },
  };
  const cleanBase = String(baseUrl || "").trim().replace(/\/+$/, "");
  if (
    cleanBase &&
    cleanBase !== "https://generativelanguage.googleapis.com/v1beta" &&
    cleanBase !== "https://generativelanguage.googleapis.com/v1" &&
    cleanBase !== "https://generativelanguage.googleapis.com"
  ) {
    httpOptions.baseUrl = cleanBase;
  }
  return new GoogleGenAI({ apiKey, httpOptions });
}

function formatApiError(err) {
  if (!err) return "未知错误";
  const rawBody = typeof err.body === "string" ? err.body : "";
  if (rawBody) {
    try {
      const parsed = JSON.parse(rawBody);
      const item = Array.isArray(parsed) ? parsed[0] : parsed;
      const msg = item?.error?.message || item?.message;
      const status = item?.error?.status || err.status || "";
      if (msg) return status ? `${status}: ${msg}` : msg;
    } catch {
      return rawBody.slice(0, 220);
    }
  }
  return String(err.message || err);
}

const avatarsStore = {
  user: null, // { data: Buffer, mime: string, ver: string }
  agent: null,
};

function avatarUrls() {
  return {
    user: avatarsStore.user ? `/api/avatar/user?v=${avatarsStore.user.ver}` : null,
    agent: avatarsStore.agent ? `/api/avatar/agent?v=${avatarsStore.agent.ver}` : null,
  };
}

const collapsedWorkspaces = new Set();
let workspaceOrder = [WORKSPACE_ROOT];
const knownWorkspaces = [
  {
    workspace: WORKSPACE_ROOT,
    place: shortenPath(WORKSPACE_ROOT, 40),
    remote: null,
  },
];
const hiddenWorkspaces = new Set();
let pinnedSessions = [];
const sessionPanels = {};
let schedules = [];
let redactRulesConfig = {
  schema_version: 2,
  revision: "rr_1",
  default_profile: "strict",
  builtins: { secrets: true, emails: true, ips: false, paths: false },
  keywords: [],
};

// ---- Sessions & Clients -----------------------------------------------------

/** @type {Map<string, any>} */
const sessions = new Map();
/** @type {Set<{ ws: import('ws').WebSocket, sessions: Set<string>, send: (obj: any) => void }>} */
const clients = new Set();

function createSession(rootDir = WORKSPACE_ROOT, title = "新会话") {
  const id = newId("ses");
  const now = Date.now() / 1000;
  const session = {
    id,
    title,
    root: path.resolve(rootDir),
    archived: false,
    model: null,
    reasoningEffort: null,
    permission: {
      preset: "workspace-write",
      strict: false,
      network: "allow",
    },
    userName: runtimeSettings.userName,
    agentName: runtimeSettings.agentName,
    suggestNext: null,
    messages: [],
    geminiSteps: [],
    items: [],
    nextItemId: 1,
    version: 1,
    streamRev: 0,
    running: false,
    abortController: null,
    status: idleStatus(),
    approvals: [],
    asks: [],
    subagents: [],
    queue: [],
    queuePaused: false,
    staged: [],
    suggestions: [],
    suggestionItems: [],
    usage: {
      prompt: 0,
      completion: 0,
      total: 0,
      cached: 0,
      reasoning: 0,
      subagentTotal: 0,
    },
    series: [],
    createdAt: now,
    updatedAt: now,
    lastRunAt: null,
  };
  sessions.set(id, session);
  return session;
}

function idleStatus() {
  return {
    active: false,
    label: "",
    waiting: false,
    turn: 0,
    phase: 0,
    kind: "idle",
    detail: "",
    step: 0,
    up: 0,
    down: 0,
    estimated: true,
    paused: false,
    rate: 0,
    out: 0,
  };
}

function ensureDefaultSession() {
  if (sessions.size === 0) {
    createSession(WORKSPACE_ROOT, "新会话");
  }
  return [...sessions.values()][0];
}

function resolveContextWindowTokens(modelName) {
  const profiles = runtimeSettings.modelContextProfiles;
  const rawModel = String(modelName || runtimeSettings.model || "").trim();
  const candidates = [];
  if (rawModel) {
    candidates.push(rawModel);
    if (rawModel.includes("/")) {
      const [prefix, ...rest] = rawModel.split("/");
      const bare = rest.join("/");
      const matched = runtimeSettings.providers.find(
        (p) => p.id === prefix || p.name === prefix
      );
      if (matched) candidates.push(`${matched.id}/${bare}`, `${matched.name}/${bare}`);
      candidates.push(bare);
    } else {
      const resolved = resolveModelTarget(rawModel);
      if (resolved?.providerId) candidates.push(`${resolved.providerId}/${rawModel}`);
      candidates.push(`default/${rawModel}`);
    }
  }
  if (profiles && typeof profiles === "object") {
    for (const key of candidates) {
      const entry = profiles[key];
      const w = Number(entry?.window_tokens);
      if (Number.isInteger(w) && w >= 4096) return w;
    }
  }
  return Number(runtimeSettings.modelContextGlobalWindow) || 256_000;
}

function buildMeta(session) {
  const permInfo = PERMISSION_PRESETS[session.permission.preset] || PERMISSION_PRESETS["workspace-write"];
  const modelName = session.model || runtimeSettings.model;
  const resolvedTarget = resolveModelTarget(modelName);
  const effortKey = session.reasoningEffort || runtimeSettings.reasoningEffort || "auto";
  const maxCtx = resolveContextWindowTokens(modelName);
  const usedCtx = session.series.at(-1)?.prompt || session.messages.reduce((sum, m) => sum + Math.ceil((m.content?.length || 0) / 4), 0);
  const ratio = Math.min(1, Number((usedCtx / maxCtx).toFixed(4)));
  const lastRate = session.series.length ? session.series[session.series.length - 1].tokPerSec : null;
  // Preview requests currently estimate usage, rather than sampling provider cache usage.
  const cacheRate = null;

  return {
    id: session.id,
    archived: session.archived,
    title: session.title,
    model: modelName,
    modelTarget: modelName,
    modelConfigured: Boolean(resolvedTarget.apiKey),
    modelProvider: resolvedTarget.providerLabel,
    vision: true,
    effort: {
      current: effortKey,
      override: session.reasoningEffort,
      label: EFFORT_LABELS[effortKey] || effortKey,
    },
    permission: {
      preset: session.permission.preset,
      label: permInfo.label,
      level: permInfo.level,
      strict: session.permission.strict,
      requestedNetwork: session.permission.network,
      effectiveNetwork: session.permission.network,
      networkSummary: session.permission.network === "deny" ? "禁网" : "允许网络",
    },
    usage: formatCount(session.usage.total),
    activeSec: Number(
      (session.series.reduce((sum, s) => sum + (s.durationMs || 0), 0) / 1000).toFixed(2)
    ),
    context: {
      used: usedCtx,
      max: maxCtx,
      ratio,
      estimated: true,
      label: `${formatCount(usedCtx)}/${formatCount(maxCtx)}`,
    },
    metrics: {
      tokens: session.usage.total,
      cacheRate,
      tokPerSec: lastRate,
      requests: session.series.length,
    },
    root: session.root,
    workspace: session.root,
    place: shortenPath(session.root, 48),
    remote: null,
    sandbox: "Node.js 沙箱工作区",
    messages: session.messages.length,
    userName: session.userName,
    agentName: session.agentName,
    goal: null,
    running: session.running,
    state: session.running ? "running" : "idle",
    frozen: false,
    freezeReason: "",
    frozenChildren: 0,
    trackedPids: 0,
    queued: session.queue.length,
    queuedItems: [...session.queue],
    queuePaused: session.queuePaused,
    staged: session.staged,
    suggestions: session.suggestions,
    suggestionItems: session.suggestionItems,
    suggesting: false,
    suggest: {
      enabled: session.suggestNext !== null ? session.suggestNext : runtimeSettings.suggestNext,
      global: runtimeSettings.suggestNext,
      override: session.suggestNext,
    },
  };
}

function buildMetrics(session) {
  const series = session.series;
  const rates = series.map((s) => s.tokPerSec).filter((v) => typeof v === "number" && v > 0);
  const ttfts = series.map((s) => s.ttftMs).filter((v) => typeof v === "number" && v >= 0);
  const avgTokPerSec = rates.length ? Number((rates.reduce((a, b) => a + b, 0) / rates.length).toFixed(1)) : 0;
  const peakTokPerSec = rates.length ? Math.max(...rates) : 0;
  const latestTokPerSec = rates.length ? rates[rates.length - 1] : 0;
  const avgTtftMs = ttfts.length ? Math.round(ttfts.reduce((a, b) => a + b, 0) / ttfts.length) : null;
  const sortedTtft = [...ttfts].sort((a, b) => a - b);
  const p95TtftMs = sortedTtft.length ? sortedTtft[Math.floor(sortedTtft.length * 0.95)] : null;
  const maxCtx = resolveContextWindowTokens(session.model || runtimeSettings.model);
  const currentCtx = series.at(-1)?.prompt || session.messages.reduce((sum, m) => sum + Math.ceil((m.content?.length || 0) / 4), 0);
  const hitRate = null;

  return {
    usage: {
      total: session.usage.total,
      prompt: session.usage.prompt,
      completion: session.usage.completion,
      cached: session.usage.cached,
      uncached: Math.max(0, session.usage.prompt - session.usage.cached),
      reasoning: session.usage.reasoning,
      subagentTotal: session.usage.subagentTotal,
    },
    cache: {
      hitRate,
      cachedTokens: session.usage.cached,
      uncachedTokens: Math.max(0, session.usage.prompt - session.usage.cached),
      mainCachedTokens: session.usage.cached,
      mainPromptTokens: session.usage.prompt,
      mainObservedPromptTokens: 0,
      breakCount: 0,
      breaks: [],
    },
    speed: {
      latestTokPerSec,
      avgTokPerSec,
      peakTokPerSec,
      avgTtftMs,
      p95TtftMs,
      requestCount: series.length,
      mainRequestCount: series.length,
      auxRequestCount: 0,
    },
    context: {
      current: currentCtx,
      max: maxCtx,
      ratio: Number(Math.min(1, currentCtx / maxCtx).toFixed(4)),
      estimated: currentCtx,
      compactions: 0,
      parts: currentCtx > 0
        ? [
            { name: "系统提示词", tokens: Math.min(800, currentCtx) },
            { name: "对话消息", tokens: Math.max(0, currentCtx - 800) },
          ]
        : [],
    },
    cost: null,
    models: [],
    tools: [],
    deduplicatedReads: 0,
    series,
  };
}

function buildSnapshot(session) {
  return {
    version: session.version,
    streamRev: session.streamRev,
    meta: buildMeta(session),
    items: session.items,
    status: session.status,
    approvals: session.approvals,
    asks: session.asks,
    subagents: session.subagents,
    metrics: buildMetrics(session),
  };
}

function buildUsageOverview(args = {}) {
  const all = [...sessions.values()];
  const includeArchived = args.includeArchived !== false;
  const wsFilter = typeof args.workspace === "string" ? args.workspace : "";
  const filtered = all.filter((s) => {
    if (!includeArchived && s.archived) return false;
    if (wsFilter && s.root !== wsFilter) return false;
    return true;
  });

  let totalTokens = 0;
  let promptTokens = 0;
  let cachedTokens = 0;
  let totalMessages = 0;
  let activeSessions = 0;
  let archivedSessions = 0;
  const modelTotals = new Map();

  for (const s of filtered) {
    if (s.archived) archivedSessions += 1;
    else activeSessions += 1;
    totalTokens += s.usage.total;
    promptTokens += s.usage.prompt;
    cachedTokens += s.usage.cached;
    totalMessages += s.messages.length;
    const mName = s.model || runtimeSettings.model;
    const prev = modelTotals.get(mName) || { model: mName, displayName: mName, totalTokens: 0, promptTokens: 0, cachedTokens: 0, requests: 0 };
    prev.totalTokens += s.usage.total;
    prev.promptTokens += s.usage.prompt;
    prev.cachedTokens += s.usage.cached;
    prev.requests += s.series.length;
    modelTotals.set(mName, prev);
  }

  const today = new Date();
  const todayStr = today.toISOString().slice(0, 10);
  const weeks = [];
  const months = [];
  const startDate = new Date(today);
  startDate.setDate(startDate.getDate() - 26 * 7 + 1);
  // Align to Monday
  const dayOfWeek = (startDate.getDay() + 6) % 7;
  startDate.setDate(startDate.getDate() - dayOfWeek);

  let lastMonth = -1;
  let cursor = new Date(startDate);
  let colIdx = 0;
  while (cursor <= today || colIdx < 26) {
    const col = [];
    for (let r = 0; r < 7; r += 1) {
      if (cursor > today) {
        col.push(null);
      } else {
        const dStr = cursor.toISOString().slice(0, 10);
        if (r === 0 && cursor.getMonth() !== lastMonth) {
          lastMonth = cursor.getMonth();
          months.push({ col: colIdx, label: `${lastMonth + 1}月` });
        }
        const isToday = dStr === todayStr;
        const tok = isToday ? totalTokens : 0;
        const level = tok <= 0 ? 0 : tok < 500 ? 1 : tok < 2000 ? 2 : tok < 10_000 ? 3 : 4;
        col.push({
          date: dStr,
          tokens: tok,
          mainTokens: tok,
          subagentTokens: 0,
          sessions: isToday && totalMessages > 0 ? filtered.length : 0,
          messages: isToday ? totalMessages : 0,
          level,
        });
      }
      cursor.setDate(cursor.getDate() + 1);
    }
    weeks.push(col);
    colIdx += 1;
    if (colIdx >= 27) break;
  }

  const firstTier = BOOK_TIERS[0];
  let book;
  if (totalTokens < firstTier.threshold) {
    const eq = totalTokens > 0 ? totalTokens / firstTier.unitTokens : 0;
    const formattedCount = eq <= 0 ? "0" : eq < 0.05 ? "<0.1" : String(Number(eq.toFixed(1)));
    book = {
      level: 0,
      tierName: "扉页待启",
      title: firstTier.title,
      author: firstTier.author,
      unit: firstTier.unit,
      unitTokens: firstTier.unitTokens,
      count: eq,
      formattedCount,
      summary: totalTokens <= 0
        ? "扉页尚白，现在开始书写你的第一篇章。"
        : `你的 Token 用量相当于 ${formattedCount} ${firstTier.unit}${firstTier.title}。`,
      nextTier: {
        level: firstTier.level,
        tierName: firstTier.tierName,
        title: firstTier.title,
        author: firstTier.author,
        threshold: firstTier.threshold,
        remainingTokens: Math.max(0, firstTier.threshold - totalTokens),
        progress: Math.min(1, Math.max(0, totalTokens / firstTier.threshold)),
      },
      tiers: BOOK_TIERS,
    };
  } else {
    let idx = 0;
    for (let i = 0; i < BOOK_TIERS.length; i += 1) {
      if (totalTokens >= BOOK_TIERS[i].threshold) idx = i;
    }
    const cur = BOOK_TIERS[idx];
    const next = BOOK_TIERS[idx + 1] || null;
    const eq = totalTokens / cur.unitTokens;
    const formattedCount = eq < 0.05 ? "<0.1" : eq < 10 ? String(Number(eq.toFixed(1))) : Math.round(eq).toLocaleString("en-US");
    book = {
      level: cur.level,
      tierName: cur.tierName,
      title: cur.title,
      author: cur.author,
      unit: cur.unit,
      unitTokens: cur.unitTokens,
      count: eq,
      formattedCount,
      summary: `你的 Token 用量相当于 ${formattedCount} ${cur.unit}${cur.title}。`,
      nextTier: next
        ? {
            level: next.level,
            tierName: next.tierName,
            title: next.title,
            author: next.author,
            threshold: next.threshold,
            remainingTokens: Math.max(0, next.threshold - totalTokens),
            progress: Math.min(1, Math.max(0, (totalTokens - cur.threshold) / (next.threshold - cur.threshold))),
          }
        : null,
      tiers: BOOK_TIERS,
    };
  }

  const modelsArr = [...modelTotals.values()]
    .filter((m) => m.totalTokens > 0)
    .sort((a, b) => b.totalTokens - a.totalTokens)
    .map((m) => ({
      ...m,
      share: totalTokens > 0 ? m.totalTokens / totalTokens : 0,
      cacheHitRate: m.promptTokens > 0 ? m.cachedTokens / m.promptTokens : null,
      cost: null,
    }));

  const currentWs = args.currentWorkspace || WORKSPACE_ROOT;
  const projectOptions = knownWorkspaces.map((w) => ({
    workspace: w.workspace,
    name: path.basename(w.workspace) || w.workspace,
    place: w.place,
    remote: w.remote,
  }));
  const projects = projectOptions.map((p) => ({
    ...p,
    totalTokens: p.workspace === WORKSPACE_ROOT ? totalTokens : 0,
    share: p.workspace === WORKSPACE_ROOT && totalTokens > 0 ? 1 : 0,
    sessions: all.filter((s) => s.root === p.workspace).length,
    messages: all.filter((s) => s.root === p.workspace).reduce((acc, s) => acc + s.messages.length, 0),
    isCurrent: p.workspace === currentWs,
    isSelected: p.workspace === wsFilter,
  }));

  return {
    userName: runtimeSettings.userName,
    totals: {
      sessions: filtered.length,
      activeSessions,
      archivedSessions,
      messages: totalMessages,
      totalTokens,
      mainTokens: totalTokens,
      subagentTokens: 0,
      mainShare: totalTokens > 0 ? 1 : 0,
      subagentShare: 0,
      activeDays: totalTokens > 0 ? 1 : 0,
      currentStreak: totalTokens > 0 ? 1 : 0,
      promptTokens,
      cachedTokens,
      cacheHitRate: promptTokens > 0 ? cachedTokens / promptTokens : null,
      mostUsedModel: modelsArr[0] || null,
    },
    heatmap: {
      weeks,
      months,
      activeDays: totalTokens > 0 ? 1 : 0,
      maxDailyTokens: totalTokens,
    },
    book,
    models: modelsArr,
    projects,
    projectOptions,
  };
}

// ---- Broadcast / Publish Helpers --------------------------------------------

function broadcast(event) {
  for (const client of clients) {
    client.send(event);
  }
}

function publishToSession(session, event) {
  let payload;
  if (event.type === "item" || event.type === "delta") {
    session.streamRev += 1;
    payload = { ...event, rev: session.streamRev, session: session.id };
  } else {
    payload = { ...event, session: session.id };
  }
  for (const client of clients) {
    if (client.sessions.has(session.id)) {
      client.send(payload);
    }
  }
}

function addItem(session, kind, data) {
  const needsAt = (kind === "user" || kind === "assistant") && !data?.at;
  const item = { id: `r${session.nextItemId++}`, kind, ...(needsAt ? { at: nowIso() } : {}), ...data };
  session.items.push(item);
  session.version += 1;
  session.updatedAt = Date.now() / 1000;
  publishToSession(session, { type: "item", item });
  return item;
}

function updateItem(session, item) {
  session.version += 1;
  session.updatedAt = Date.now() / 1000;
  publishToSession(session, { type: "item", item });
}

function notifySessionChanged(session) {
  if (session) {
    publishToSession(session, { type: "meta", meta: buildMeta(session) });
    publishToSession(session, { type: "metrics", metrics: buildMetrics(session) });
  }
  broadcast({ type: "sessions" });
}

// ---- Safe Filesystem Helpers ------------------------------------------------

function resolveWorkspacePath(root, rel = "") {
  const cleanRel = String(rel || "").replace(/^\/+/, "");
  const resolvedRoot = path.resolve(root);
  const candidate = path.resolve(resolvedRoot, cleanRel);
  if (candidate !== resolvedRoot && !candidate.startsWith(resolvedRoot + path.sep)) {
    throw new Error("路径超出工作区范围");
  }
  return candidate;
}

function relLabel(fullPath, root) {
  const rel = path.relative(root, fullPath).split(path.sep).join("/");
  return rel === "." ? "" : rel;
}

function detectPreviewKind(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  if ([".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp"].includes(ext)) return "image";
  if (ext === ".svg") return "svg";
  if ([".mp4", ".webm", ".mov"].includes(ext)) return "video";
  if ([".mp3", ".wav", ".ogg", ".m4a"].includes(ext)) return "audio";
  if (ext === ".pdf") return "pdf";
  if ([".md", ".markdown"].includes(ext)) return "markdown";
  if ([".html", ".htm"].includes(ext)) return "html";
  return "code";
}

async function listDirectoryEntries(root, folder) {
  const entries = await fsp.readdir(folder, { withFileTypes: true });
  const visible = entries
    .filter((e) => !e.name.startsWith(".") && e.name !== "node_modules" && e.name !== "__pycache__")
    .sort((a, b) => {
      if (a.isDirectory() !== b.isDirectory()) return a.isDirectory() ? -1 : 1;
      return a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
    });
  return visible.map((e) => {
    const full = path.join(folder, e.name);
    return {
      name: e.name,
      path: relLabel(full, root),
      folder: e.isDirectory(),
    };
  });
}

async function searchWorkspaceFiles(root, baseFolder, query, searchText = false) {
  const results = [];
  const lower = query.toLowerCase();
  const maxResults = 80;
  const skipDirs = new Set([".git", "node_modules", "__pycache__", ".venv", "dist"]);

  async function walk(dir, depth = 0) {
    if (results.length >= maxResults || depth > 8) return;
    let dirents;
    try {
      dirents = await fsp.readdir(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const d of dirents) {
      if (results.length >= maxResults) return;
      if (d.name.startsWith(".") || skipDirs.has(d.name)) continue;
      const full = path.join(dir, d.name);
      const rel = relLabel(full, root);
      if (d.isDirectory()) {
        if (!searchText && rel.toLowerCase().includes(lower)) {
          results.push({ path: rel, kind: "目录", folder: true });
        }
        await walk(full, depth + 1);
      } else if (d.isFile()) {
        if (!searchText) {
          if (rel.toLowerCase().includes(lower)) {
            results.push({ path: rel, kind: "文件", folder: false });
          }
        } else {
          try {
            const st = await fsp.stat(full);
            if (st.size > 128 * 1024) continue;
            const buf = await fsp.readFile(full);
            if (buf.includes(0)) continue;
            if (buf.toString("utf8").toLowerCase().includes(lower)) {
              results.push({ path: rel, kind: "内容匹配", folder: false });
            }
          } catch {
            // ignore unreadable files
          }
        }
      }
    }
  }

  await walk(baseFolder);
  return results;
}

// ---- Presets Catalog Scanner ------------------------------------------------

function loadPresetCatalog() {
  const skins = [];
  const avatarGroups = [];
  const warnings = [];
  const hasher = crypto.createHash("sha256");

  const skinsDir = path.join(STATIC_DIR, "skins");
  if (fs.existsSync(skinsDir)) {
    for (const dirent of fs.readdirSync(skinsDir, { withFileTypes: true })) {
      if (!dirent.isDirectory() || dirent.name.startsWith(".")) continue;
      const manifestPath = path.join(skinsDir, dirent.name, "manifest.json");
      if (!fs.existsSync(manifestPath)) continue;
      try {
        const raw = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
        const skin = {
          schemaVersion: raw.schemaVersion ?? 1,
          kind: "skin",
          id: raw.id || dirent.name,
          name: raw.name || dirent.name,
          description: raw.description || "",
          mode: raw.mode === "light" ? "light" : "dark",
          variant: raw.variant === "comic" ? "comic" : "standard",
          order: typeof raw.order === "number" ? raw.order : 1000,
          swatches: Array.isArray(raw.swatches) ? raw.swatches : ["#0b0c10", "#22d3ee", "#6366f1"],
          tokens: raw.tokens && typeof raw.tokens === "object" ? raw.tokens : {},
          origin: "builtin",
          deletable: false,
        };
        skins.push(skin);
        hasher.update(`skin:${skin.id}:${JSON.stringify(skin.tokens)}`);
      } catch (err) {
        warnings.push({ kind: "skin", origin: "builtin", id: dirent.name, message: String(err.message || err) });
      }
    }
  }
  skins.sort((a, b) => a.order - b.order || a.id.localeCompare(b.id));

  const avatarsDir = path.join(STATIC_DIR, "avatars");
  if (fs.existsSync(avatarsDir)) {
    for (const dirent of fs.readdirSync(avatarsDir, { withFileTypes: true })) {
      if (!dirent.isDirectory() || dirent.name.startsWith(".")) continue;
      const manifestPath = path.join(avatarsDir, dirent.name, "manifest.json");
      if (!fs.existsSync(manifestPath)) continue;
      try {
        const raw = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
        const groupId = raw.id || dirent.name;
        const items = (Array.isArray(raw.items) ? raw.items : []).map((it) => ({
          id: it.id,
          label: it.label || it.id,
          assetUrl: `/static/avatars/${groupId}/${it.file}`,
        }));
        const group = {
          schemaVersion: raw.schemaVersion ?? 1,
          kind: "avatars",
          id: groupId,
          name: raw.name || groupId,
          description: raw.description || "",
          order: typeof raw.order === "number" ? raw.order : 1000,
          origin: "builtin",
          deletable: false,
          items,
        };
        avatarGroups.push(group);
        hasher.update(`avatars:${group.id}:${items.length}`);
      } catch (err) {
        warnings.push({ kind: "avatars", origin: "builtin", id: dirent.name, message: String(err.message || err) });
      }
    }
  }
  avatarGroups.sort((a, b) => a.order - b.order || a.id.localeCompare(b.id));

  return {
    schemaVersion: 1,
    revision: hasher.digest("hex").slice(0, 16),
    skins,
    avatarGroups,
    warnings,
  };
}

// ---- Chat Turn Execution ----------------------------------------------------

async function handleSlashInput(session, rawText) {
  const trimmed = rawText.trim();
  const [cmd, ...restParts] = trimmed.split(/\s+/);
  const rest = restParts.join(" ").trim();

  if (cmd === "/help") {
    const lines = SLASH_COMMANDS.map((c) => `- \`${c.name}${c.usage ? " " + c.usage : ""}\` — ${c.description}`);
    addItem(session, "system", { level: "info", text: `可用斜杠命令：\n${lines.join("\n")}`, open: true });
    return { handled: true };
  }
  if (cmd === "/config") {
    return { handled: true, ui: "config" };
  }
  if (cmd === "/theme") {
    return { handled: true, ui: "theme", name: rest || "" };
  }
  if (cmd === "/clear") {
    const fresh = createSession(session.root, "新会话");
    fresh.model = session.model;
    fresh.permission = { ...session.permission };
    return { handled: true, newSession: fresh };
  }
  if (cmd === "/session") {
    if (restParts[0] === "rename" && restParts.length > 1) {
      session.title = restParts.slice(1).join(" ").trim() || session.title;
      addItem(session, "system", { level: "notice", text: `会话已重命名为「${session.title}」`, open: true });
      notifySessionChanged(session);
    } else {
      addItem(session, "system", {
        level: "info",
        text: `当前会话：${session.title}（ID: ${session.id}）\n工作区：${session.root}\n消息数：${session.messages.length}`,
        open: true,
      });
    }
    return { handled: true };
  }
  if (cmd === "/model") {
    if (!rest) {
      addItem(session, "system", {
        level: "info",
        text: `当前模型：${session.model || runtimeSettings.model}${session.model ? "（会话覆盖）" : "（全局默认）"}`,
        open: true,
      });
    } else if (rest === "default") {
      session.model = null;
      addItem(session, "system", { level: "notice", text: `已恢复全局默认模型：${runtimeSettings.model}`, open: true });
      notifySessionChanged(session);
    } else {
      session.model = rest;
      addItem(session, "system", { level: "notice", text: `已切换当前会话模型为：${rest}`, open: true });
      notifySessionChanged(session);
    }
    return { handled: true };
  }
  if (cmd === "/effort") {
    const current = session.reasoningEffort || runtimeSettings.reasoningEffort || "auto";
    if (!rest) {
      addItem(session, "system", {
        level: "info",
        text: `当前思考强度：${EFFORT_LABELS[current] || current}（${current}）${session.reasoningEffort ? "（会话覆盖）" : "（全局默认）"}`,
        open: true,
      });
    } else if (rest === "default") {
      session.reasoningEffort = null;
      const eff = runtimeSettings.reasoningEffort || "auto";
      addItem(session, "system", {
        level: "notice",
        text: `已恢复全局默认思考强度：${EFFORT_LABELS[eff] || eff}（${eff}）`,
        open: true,
      });
      notifySessionChanged(session);
    } else if (EFFORT_LABELS[rest]) {
      session.reasoningEffort = rest;
      addItem(session, "system", {
        level: "notice",
        text: `已切换当前会话思考强度为：${EFFORT_LABELS[rest]}（${rest}）`,
        open: true,
      });
      notifySessionChanged(session);
    } else {
      addItem(session, "system", {
        level: "warning",
        text: `不支持的思考强度：${rest}。可选：${EFFORT_ORDER.join(" / ")} / default`,
        open: true,
      });
    }
    return { handled: true };
  }
  if (cmd === "/permission") {
    if (rest && PERMISSION_PRESETS[rest]) {
      session.permission.preset = rest;
      addItem(session, "system", {
        level: "notice",
        text: `权限预设已切换为：${PERMISSION_PRESETS[rest].label}（${rest}）`,
        open: true,
      });
      notifySessionChanged(session);
    } else {
      addItem(session, "system", {
        level: "info",
        text: `当前权限：${PERMISSION_PRESETS[session.permission.preset]?.label || session.permission.preset}\n可选预设：read-only / workspace-write / danger-full-access`,
        open: true,
      });
    }
    return { handled: true };
  }
  if (cmd === "/name") {
    const [target, ...valParts] = restParts;
    const val = valParts.join(" ").trim();
    if (target === "user" && val) {
      runtimeSettings.userName = val;
      session.userName = val;
      broadcast({ type: "identity", userName: val, agentName: runtimeSettings.agentName });
      notifySessionChanged(session);
      addItem(session, "system", { level: "notice", text: `用户显示名已更新为：${val}`, open: true });
    } else if (target === "agent" && val) {
      runtimeSettings.agentName = val;
      session.agentName = val;
      broadcast({ type: "identity", userName: runtimeSettings.userName, agentName: val });
      notifySessionChanged(session);
      addItem(session, "system", { level: "notice", text: `助手显示名已更新为：${val}`, open: true });
    } else {
      addItem(session, "system", {
        level: "info",
        text: `当前名称：用户=${session.userName} · 助手=${session.agentName}`,
        open: true,
      });
    }
    return { handled: true };
  }
  if (cmd === "/tools") {
    addItem(session, "system", {
      level: "info",
      text: "工作台已就绪工具：\n- 右侧「目录」面板：浏览、搜索、内联预览与编辑工作区文件\n- 右侧「Git」面板：查看工作区变更与提交图\n- 右侧「终端」面板：交互式 Shell（xterm.js）\n- 顶栏「设置」：配置 OpenAI 兼容模型接口以启用实时对话流",
      open: true,
    });
    return { handled: true };
  }
  if (cmd === "/stats") {
    addItem(session, "system", {
      level: "info",
      text: `当前会话统计：消息 ${session.messages.length} 条 · 总用量 ${formatCount(session.usage.total)} tokens · 请求 ${session.series.length} 次`,
      open: true,
    });
    return { handled: true };
  }

  addItem(session, "system", { level: "warning", text: `未知命令：${cmd}。输入 /help 查看可用命令。`, open: true });
  return { handled: true };
}

async function generateLocalReply(session, userText) {
  let entries = [];
  try {
    entries = await listDirectoryEntries(session.root, session.root);
  } catch {
    entries = [];
  }
  const topFolders = entries.filter((e) => e.folder).map((e) => `\`${e.name}/\``).slice(0, 8);
  const topFiles = entries.filter((e) => !e.folder).map((e) => `\`${e.name}\``).slice(0, 8);

  if (/结构|入口|项目|目录|overview|structure/i.test(userText)) {
    return [
      `当前工作区为 **\`${path.basename(session.root)}\`**（\`${session.root}\`），已运行在 xSgent Web 工作台（Node.js 服务层）。`,
      "",
      topFolders.length ? `- **主要目录**：${topFolders.join("、")}` : "",
      topFiles.length ? `- **根目录文件**：${topFiles.join("、")}` : "",
      "",
      "你可以在右侧检查器中直接打开 **目录** 浏览与编辑源码、在 **终端** 中执行命令，或在右上角 **设置** 中填入 OpenAI 兼容 API Key 以接入真实大模型流式对话。",
    ].filter(Boolean).join("\n");
  }

  return [
    `已收到你的消息：**${userText.slice(0, 120)}${userText.length > 120 ? "…" : ""}**`,
    "",
    "当前尚未配置外部 LLM API Key，因此由本地工作台助手应答。你可以：",
    "1. 点击右上角 **设置（Alt+P）**，填写 `Base URL`、`API Key` 与模型名称以开启真实大模型对话；",
    "2. 打开右侧 **目录 / Git / 终端** 面板直接浏览和编辑工作区文件；",
    "3. 输入 `/help` 查看支持的斜杠命令。",
  ].join("\n");
}

async function runChatTurn(session, text, attachments = []) {
  const startedAt = Date.now();
  session.running = true;
  session.lastRunAt = startedAt / 1000;
  session.abortController = new AbortController();

  if (session.messages.length === 0 && session.title === "新会话") {
    session.title = text.replace(/\s+/g, " ").trim().slice(0, 28) || "新会话";
  }

  session.messages.push({ role: "user", content: text });
  addItem(session, "user", {
    name: session.userName,
    text,
    at: nowIso(),
    ...(attachments.length ? { files: attachments } : {}),
  });

  session.status = {
    ...idleStatus(),
    active: true,
    label: "正在思考…",
    kind: "thinking",
    detail: session.model || runtimeSettings.model,
  };
  publishToSession(session, { type: "status", status: session.status });
  notifySessionChanged(session);

  let assistantItem = null;
  let fullReply = "";
  let ttftMs = 120;
  let promptTokens = Math.max(32, Math.ceil(text.length / 3) + 64);
  let completionTokens = 0;

  try {
    const modelName = session.model || runtimeSettings.model;
    const target = resolveModelTarget(modelName);
    const systemPrompt = runtimeSettings.soul || "你是 xSgent，一名专业、简洁的中文编码助手。";
    let gotFirstToken = false;

    const appendDelta = (delta) => {
      if (typeof delta !== "string" || !delta.length) return;
      if (!gotFirstToken) {
        gotFirstToken = true;
        ttftMs = Math.max(1, Date.now() - startedAt);
      }
      fullReply += delta;
      if (!assistantItem) {
        assistantItem = addItem(session, "assistant", {
          name: session.agentName,
          text: delta,
          at: nowIso(),
        });
      } else {
        assistantItem.text += delta;
        session.version += 1;
        publishToSession(session, { type: "delta", id: assistantItem.id, text: delta });
      }
    };

    if (target.apiKey && target.api === "gemini") {
      const ai = createGeminiClient(target.apiKey, target.baseUrl);
      const userStep = { type: "user_input", content: [{ type: "text", text }] };
      const geminiInput = session.geminiSteps.length > 0 ? [...session.geminiSteps, userStep] : text;

      session.status = { ...session.status, label: "正在生成回复…", kind: "generating" };
      publishToSession(session, { type: "status", status: session.status });

      const stream = await ai.interactions.create({
        model: target.model,
        input: geminiInput,
        system_instruction: systemPrompt,
        stream: true,
        store: false,
      });

      let completedSteps = null;
      for await (const event of stream) {
        if (session.abortController.signal.aborted) break;
        if (event.event_type === "step.delta" && event.delta?.type === "text" && event.delta.text) {
          appendDelta(event.delta.text);
        } else if (event.event_type === "interaction.completed" && Array.isArray(event.interaction?.steps)) {
          completedSteps = event.interaction.steps;
        }
      }
      if (fullReply) {
        session.geminiSteps.push(userStep);
        if (completedSteps && completedSteps.length > 0) {
          session.geminiSteps.push(...completedSteps);
        } else {
          session.geminiSteps.push({ type: "model_output", content: [{ type: "text", text: fullReply }] });
        }
        if (session.geminiSteps.length > 40) {
          session.geminiSteps = session.geminiSteps.slice(-40);
        }
      }
      completionTokens = Math.max(1, Math.ceil(fullReply.length / 3));
    } else if (target.apiKey && target.api === "anthropic" && target.baseUrl) {
      const endpoint = `${target.baseUrl.replace(/\/+$/, "")}/v1/messages`;
      const res = await fetch(endpoint, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-api-key": target.apiKey,
          "anthropic-version": "2023-06-01",
        },
        body: JSON.stringify({
          model: target.model,
          max_tokens: Number(target.provider?.maxOutputTokens) || 4096,
          system: systemPrompt,
          messages: session.messages.slice(-20).map((m) => ({
            role: m.role === "assistant" ? "assistant" : "user",
            content: m.content,
          })),
        }),
        signal: session.abortController.signal,
      });
      if (!res.ok) {
        const errText = await res.text().catch(() => `HTTP ${res.status}`);
        throw new Error(`模型请求失败（HTTP ${res.status}）：${errText.slice(0, 200)}`);
      }
      const data = await res.json();
      const replyText = Array.isArray(data?.content)
        ? data.content.filter((c) => c?.type === "text" && c.text).map((c) => c.text).join("")
        : "";
      appendDelta(replyText || "（空回复）");
      completionTokens = Math.max(1, Math.ceil(fullReply.length / 3));
    } else if (target.apiKey && target.baseUrl) {
      const endpoint = `${target.baseUrl.replace(/\/+$/, "")}/chat/completions`;
      const res = await fetch(endpoint, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: `Bearer ${target.apiKey}`,
        },
        body: JSON.stringify({
          model: target.model,
          stream: true,
          messages: [
            { role: "system", content: systemPrompt },
            ...session.messages.slice(-20),
          ],
        }),
        signal: session.abortController.signal,
      });

      if (!res.ok || !res.body) {
        const errText = await res.text().catch(() => `HTTP ${res.status}`);
        throw new Error(`模型请求失败（HTTP ${res.status}）：${errText.slice(0, 200)}`);
      }

      session.status = { ...session.status, label: "正在生成回复…", kind: "generating" };
      publishToSession(session, { type: "status", status: session.status });

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";
        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed.startsWith("data:")) continue;
          const payload = trimmed.slice(5).trim();
          if (payload === "[DONE]") continue;
          try {
            const parsed = JSON.parse(payload);
            const delta = parsed.choices?.[0]?.delta?.content;
            if (typeof delta === "string" && delta.length > 0) {
              appendDelta(delta);
            }
          } catch {
            // ignore non-json SSE lines
          }
        }
      }
      completionTokens = Math.max(1, Math.ceil(fullReply.length / 3));
    } else {
      const replyText = await generateLocalReply(session, text);
      session.status = { ...session.status, label: "正在生成回复…", kind: "generating" };
      publishToSession(session, { type: "status", status: session.status });

      const chunks = replyText.match(/.{1,18}/gs) || [replyText];
      ttftMs = Math.max(40, Date.now() - startedAt);
      for (const chunk of chunks) {
        if (session.abortController.signal.aborted) break;
        appendDelta(chunk);
        await new Promise((r) => setTimeout(r, 15));
      }
      completionTokens = Math.max(1, Math.ceil(fullReply.length / 3));
    }

    if (assistantItem) {
      assistantItem.ratable = true;
      updateItem(session, assistantItem);
      session.messages.push({ role: "assistant", content: fullReply });
    }

    const durationMs = Math.max(100, Date.now() - startedAt);
    const tokPerSec = Number(((completionTokens / durationMs) * 1000).toFixed(1));
    const turnTotal = promptTokens + completionTokens;
    session.usage.prompt += promptTokens;
    session.usage.completion += completionTokens;
    session.usage.total += turnTotal;
    session.series.push({
      index: session.series.length + 1,
      model: modelName,
      prompt: promptTokens,
      completion: completionTokens,
      cached: 0,
      cacheRate: null,
      ttftMs,
      durationMs,
      tokPerSec,
      cost: null,
    });

    addItem(session, "usage", {
      final: true,
      text: `本轮 ↑ ${formatCount(promptTokens)} ↓ ${formatCount(completionTokens)} · 共 ${formatCount(session.usage.total)} · ${modelName} · ${(durationMs / 1000).toFixed(2)}s`,
      promptTokens,
      completionTokens,
      totalTokens: turnTotal,
      cachedTokens: 0,
      elapsedSec: Number((durationMs / 1000).toFixed(3)),
    });
  } catch (err) {
    if (err?.name === "AbortError") {
      addItem(session, "system", { level: "info", text: "已取消本轮。", open: true });
    } else {
      addItem(session, "system", { level: "error", text: formatApiError(err), open: true });
    }
  } finally {
    session.running = false;
    session.abortController = null;
    session.status = idleStatus();
    publishToSession(session, { type: "status", status: session.status });
    notifySessionChanged(session);
  }
}

function hydrateProviderInput(raw = {}) {
  const id = String(raw.id || "default").trim() || "default";
  const existing =
    id === "default"
      ? buildDefaultProviderConfig()
      : runtimeSettings.providers.find((p) => p.id === id);
  const api = normalizeApiKind(raw.api || existing?.api || runtimeSettings.api);
  const baseUrl = String(raw.baseUrl ?? existing?.baseUrl ?? API_DEFAULT_BASE_URLS[api] ?? "").trim()
    || API_DEFAULT_BASE_URLS[api]
    || "";
  const incomingKey = String(raw.apiKey || "").trim();
  const apiKey = incomingKey || String(existing?.apiKey || "").trim();
  const apiKeyEnv = String(raw.apiKeyEnv ?? existing?.apiKeyEnv ?? "").trim();
  const models = Array.isArray(raw.models)
    ? raw.models.map((m) => String(m || "").trim()).filter(Boolean)
    : Array.isArray(existing?.models)
      ? existing.models
      : [];
  const merged = {
    id,
    name: String(raw.name ?? existing?.name ?? "").trim(),
    api,
    baseUrl,
    apiKey,
    apiKeyEnv,
    models,
  };
  return { ...merged, effectiveKey: resolveProviderKey(merged) };
}

async function fetchModelsForProvider(rawProvider = {}) {
  const p = hydrateProviderInput(rawProvider);
  if (p.api === "gemini") {
    const models = [...GEMINI_DEFAULT_MODELS];
    if (p.effectiveKey) {
      try {
        const endpoint = `${p.baseUrl.replace(/\/+$/, "")}/models`;
        const res = await fetch(endpoint, {
          headers: { "x-goog-api-key": p.effectiveKey },
          signal: AbortSignal.timeout(12_000),
        });
        if (res.ok) {
          const data = await res.json();
          const remote = (Array.isArray(data?.models) ? data.models : [])
            .map((m) => String(m?.name || "").replace(/^models\//, "").trim())
            .filter((name) => name && !/^gemini-(?:1\.0|1\.5|2\.0|pro\b)/.test(name));
          for (const name of remote) {
            if (!models.includes(name)) models.push(name);
          }
        }
      } catch {
        // Keep curated Gemini defaults if /models listing is unavailable.
      }
    }
    cacheProviderModels(p, models);
    return models;
  }
  if (!p.effectiveKey) {
    throw new Error("请先填写 API Key（或环境变量）后再获取模型列表");
  }
  if (p.api === "anthropic") {
    const endpoint = `${p.baseUrl.replace(/\/+$/, "")}/v1/models`;
    const res = await fetch(endpoint, {
      headers: { "x-api-key": p.effectiveKey, "anthropic-version": "2023-06-01" },
      signal: AbortSignal.timeout(15_000),
    });
    if (!res.ok) throw new Error(`获取模型失败（HTTP ${res.status}）`);
    const data = await res.json();
    const models = (Array.isArray(data?.data) ? data.data : []).map((m) => m?.id).filter(Boolean);
    cacheProviderModels(p, models);
    return models;
  }
  const endpoint = `${p.baseUrl.replace(/\/+$/, "")}/models`;
  const res = await fetch(endpoint, {
    headers: { authorization: `Bearer ${p.effectiveKey}` },
    signal: AbortSignal.timeout(15_000),
  });
  if (!res.ok) throw new Error(`获取模型失败（HTTP ${res.status}）`);
  const data = await res.json();
  const models = (Array.isArray(data?.data) ? data.data : []).map((m) => m?.id).filter(Boolean);
  cacheProviderModels(p, models);
  return models;
}

async function testProviderConnection(rawProvider = {}) {
  const p = hydrateProviderInput(rawProvider);
  const steps = [];
  if (!p.effectiveKey) {
    const hint = p.api === "gemini" ? "未检测到 API Key 或 GEMINI_API_KEY 环境变量" : "尚未填写 API Key";
    return {
      ok: false,
      summary: hint,
      steps: [`✗ 鉴权：${hint}`],
      models: null,
      latencyMs: null,
      model: null,
    };
  }

  let listed = null;
  try {
    listed = await fetchModelsForProvider(rawProvider);
    steps.push(`✓ 模型列表：${listed.length} 个`);
  } catch (err) {
    steps.push(`– 模型列表：${String(err?.message || err)}`);
  }

  const targetModel =
    p.models[0] ||
    (p.api === "gemini" ? GEMINI_DEFAULT_MODELS[0] : listed?.[0] || runtimeSettings.model);
  const started = Date.now();

  try {
    if (p.api === "gemini") {
      const ai = createGeminiClient(p.effectiveKey, p.baseUrl);
      const interaction = await ai.interactions.create({
        model: targetModel,
        input: "Reply with the single word: pong",
        store: false,
      });
      const latencyMs = Math.max(1, Date.now() - started);
      const replyText = String(interaction?.output_text || "").trim();
      steps.push(`✓ 对话（${targetModel}）：${(latencyMs / 1000).toFixed(2)}s${replyText ? ` · "${replyText.slice(0, 32)}"` : ""}`);
      return {
        ok: true,
        summary: `连通正常，耗时 ${(latencyMs / 1000).toFixed(2)} 秒`,
        steps,
        models: listed ? listed.length : null,
        latencyMs,
        model: targetModel,
      };
    }

    if (p.api === "anthropic") {
      const res = await fetch(`${p.baseUrl.replace(/\/+$/, "")}/v1/messages`, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-api-key": p.effectiveKey,
          "anthropic-version": "2023-06-01",
        },
        body: JSON.stringify({
          model: targetModel,
          max_tokens: 16,
          messages: [{ role: "user", content: "Reply with the single word: pong" }],
        }),
        signal: AbortSignal.timeout(20_000),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const latencyMs = Math.max(1, Date.now() - started);
      steps.push(`✓ 对话（${targetModel}）：${(latencyMs / 1000).toFixed(2)}s`);
      return {
        ok: true,
        summary: `连通正常，耗时 ${(latencyMs / 1000).toFixed(2)} 秒`,
        steps,
        models: listed ? listed.length : null,
        latencyMs,
        model: targetModel,
      };
    }

    const res = await fetch(`${p.baseUrl.replace(/\/+$/, "")}/chat/completions`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${p.effectiveKey}`,
      },
      body: JSON.stringify({
        model: targetModel,
        max_tokens: 16,
        messages: [{ role: "user", content: "Reply with the single word: pong" }],
      }),
      signal: AbortSignal.timeout(20_000),
    });
    if (!res.ok) {
      const errBody = await res.text().catch(() => "");
      throw new Error(`HTTP ${res.status}${errBody ? ` ${errBody.slice(0, 120)}` : ""}`);
    }
    const latencyMs = Math.max(1, Date.now() - started);
    steps.push(`✓ 对话（${targetModel}）：${(latencyMs / 1000).toFixed(2)}s`);
    return {
      ok: true,
      summary: `连通正常，耗时 ${(latencyMs / 1000).toFixed(2)} 秒`,
      steps,
      models: listed ? listed.length : null,
      latencyMs,
      model: targetModel,
    };
  } catch (err) {
    const msg = formatApiError(err);
    steps.push(`✗ 对话（${targetModel}）：${msg}`);
    return {
      ok: false,
      summary: `对话失败：${msg}`,
      steps,
      models: listed ? listed.length : null,
      latencyMs: null,
      model: targetModel,
    };
  }
}

// ---- WebSocket RPC Router ---------------------------------------------------

async function handleRpc(client, op, args = {}) {
  const getSession = (id) => {
    const target = id ? sessions.get(id) : ensureDefaultSession();
    if (!target) throw new Error("会话不存在或已关闭");
    return target;
  };

  switch (op) {
    case "hello":
      return {
        version: APP_VERSION,
        gitSha: "",
        assetVersion: ASSET_VERSION,
        root: WORKSPACE_ROOT,
        home: os.homedir(),
        userName: runtimeSettings.userName,
        keys: runtimeSettings.keys,
        actions: ACTIONS,
        commands: SLASH_COMMANDS,
        collapsed: [...collapsedWorkspaces],
        workspaceOrder,
        knownWorkspaces,
        hiddenWorkspaces: [...hiddenWorkspaces],
        pinnedSessions,
        avatars: avatarUrls(),
        sessionPanels,
      };

    case "sessions.list":
      return [...sessions.values()]
        .sort((a, b) => b.updatedAt - a.updatedAt)
        .map((s) => ({
          id: s.id,
          title: s.title || s.id.slice(-8),
          updated: s.updatedAt,
          lastRun: s.lastRunAt,
          workspace: s.root,
          place: shortenPath(s.root, 40),
          remote: null,
          archived: s.archived,
          badge: s.running ? "running" : null,
          live: s.running ? { kind: s.status.kind, label: s.status.label } : null,
        }));

    case "session.open": {
      const requestedId = typeof args.session === "string" ? args.session.trim() : "";
      let session = requestedId ? sessions.get(requestedId) : null;
      if (!session) session = ensureDefaultSession();
      if (args.leave && args.leave !== session.id) {
        client.sessions.delete(args.leave);
      }
      client.sessions.add(session.id);
      if (typeof args.knownVersion === "number" && args.knownVersion === session.version) {
        return {
          unchanged: true,
          version: session.version,
          streamRev: session.streamRev,
          meta: buildMeta(session),
          status: session.status,
          approvals: session.approvals,
          asks: session.asks,
          subagents: session.subagents,
        };
      }
      return buildSnapshot(session);
    }

    case "session.prefetch": {
      const session = sessions.get(args.session);
      if (!session) return null;
      if (typeof args.knownVersion === "number" && args.knownVersion === session.version) {
        return {
          unchanged: true,
          version: session.version,
          streamRev: session.streamRev,
          meta: buildMeta(session),
          status: session.status,
          approvals: session.approvals,
          asks: session.asks,
          subagents: session.subagents,
        };
      }
      return buildSnapshot(session);
    }

    case "session.new": {
      const cwd = typeof args.cwd === "string" && args.cwd.trim() ? path.resolve(args.cwd.trim()) : WORKSPACE_ROOT;
      if (!fs.existsSync(cwd) || !fs.statSync(cwd).isDirectory()) {
        throw new Error(`目录不存在：${cwd}`);
      }
      const session = createSession(cwd, "新会话");
      if (!knownWorkspaces.some((w) => w.workspace === cwd)) {
        knownWorkspaces.push({ workspace: cwd, place: shortenPath(cwd, 40), remote: null });
        broadcast({ type: "workspaces", known: knownWorkspaces, hidden: [...hiddenWorkspaces] });
      }
      if (args.leave) client.sessions.delete(args.leave);
      client.sessions.add(session.id);
      broadcast({ type: "sessions" });
      return buildSnapshot(session);
    }

    case "session.close": {
      if (args.session) client.sessions.delete(args.session);
      return { ok: true };
    }

    case "session.rename": {
      const session = getSession(args.session);
      const title = String(args.title || "").trim();
      if (title) session.title = title;
      notifySessionChanged(session);
      return { ok: true };
    }

    case "session.archive": {
      const session = getSession(args.session);
      if (session.running) throw new Error("会话正在运行，结束后再归档");
      session.archived = Boolean(args.archived ?? true);
      notifySessionChanged(session);
      return { ok: true };
    }

    case "session.pin": {
      const sid = String(args.session || "").trim();
      const pinned = Boolean(args.pinned ?? true);
      pinnedSessions = pinned
        ? [...new Set([...pinnedSessions, sid])]
        : pinnedSessions.filter((id) => id !== sid);
      broadcast({ type: "pinnedSessions", pinned: pinnedSessions });
      return pinnedSessions;
    }

    case "sessions.reorder_pinned": {
      if (Array.isArray(args.order)) {
        pinnedSessions = args.order.filter((id) => typeof id === "string" && id);
        broadcast({ type: "pinnedSessions", pinned: pinnedSessions });
      }
      return pinnedSessions;
    }

    case "session.feedback": {
      const session = getSession(args.session);
      const item = session.items.find((it) => it.id === args.item);
      const rating = String(args.rating || "");
      if (item && item.kind === "assistant") {
        if (rating) item.feedback = rating;
        else delete item.feedback;
        updateItem(session, item);
      }
      return { item: String(args.item || ""), rating };
    }

    case "session.fork": {
      const src = getSession(args.session);
      const fork = createSession(src.root, `${src.title}（分支）`);
      const idx = src.items.findIndex((it) => it.id === args.item);
      const sliceEnd = idx >= 0 ? idx + 1 : src.items.length;
      fork.items = src.items.slice(0, sliceEnd).map((it) => ({ ...it }));
      fork.messages = src.messages.slice();
      client.sessions.add(fork.id);
      broadcast({ type: "sessions" });
      return { ...buildSnapshot(fork), draft: "" };
    }

    case "session.suggest": {
      const scope = args.scope || "session";
      if (scope === "global") {
        runtimeSettings.suggestNext = Boolean(args.enabled);
        for (const s of sessions.values()) {
          publishToSession(s, { type: "meta", meta: buildMeta(s) });
        }
        return { suggest: { enabled: runtimeSettings.suggestNext, global: runtimeSettings.suggestNext, override: null } };
      }
      const session = getSession(args.session);
      session.suggestNext = args.enabled === null ? null : Boolean(args.enabled);
      const meta = buildMeta(session);
      publishToSession(session, { type: "meta", meta });
      return { suggest: meta.suggest };
    }

    case "session.tree":
      return { events: [] };

    case "input": {
      const session = getSession(args.session);
      const text = String(args.text || "").trim();
      if (!text) return { ok: true };
      if (text.startsWith("/")) {
        const res = await handleSlashInput(session, text);
        if (res.ui) return { ui: res.ui, name: res.name };
        if (res.newSession) {
          client.sessions.add(res.newSession.id);
          broadcast({ type: "sessions" });
          publishToSession(session, { type: "switch", from: session.id, snapshot: buildSnapshot(res.newSession) });
          return buildSnapshot(res.newSession);
        }
        return { ok: true };
      }
      if (session.running) {
        session.queue.push(text);
        notifySessionChanged(session);
        return { queued: true };
      }
      void runChatTurn(session, text, Array.isArray(args.attachments) ? args.attachments : []);
      return { ok: true };
    }

    case "interrupt": {
      const session = getSession(args.session);
      session.abortController?.abort();
      return { ok: true };
    }

    case "complete": {
      const session = args.session ? sessions.get(args.session) || ensureDefaultSession() : ensureDefaultSession();
      const line = String(args.line || "");
      if (!line.startsWith("/")) return [];
      const spaceIdx = line.indexOf(" ");
      if (spaceIdx > 0) {
        const cmd = line.slice(0, spaceIdx).toLowerCase();
        const query = line.slice(spaceIdx + 1).trim().toLowerCase();
        if (cmd === "/model") {
          const activeModel = session.model || runtimeSettings.model;
          const models = buildAvailableModels();
          const items = [];
          if (session.model && (!query || "default".includes(query))) {
            items.push({
              value: "/model default",
              label: "default",
              text: `恢复全局默认（${runtimeSettings.model}）`,
            });
          }
          for (const m of models) {
            if (query && !m.toLowerCase().includes(query)) continue;
            items.push({
              value: `/model ${m}`,
              label: m,
              text: m === activeModel ? "当前模型" : "",
            });
          }
          return items;
        }
        if (cmd === "/effort") {
          const activeEffort = session.reasoningEffort || runtimeSettings.reasoningEffort || "auto";
          const items = [];
          if (session.reasoningEffort && (!query || "default".includes(query))) {
            const globalEff = runtimeSettings.reasoningEffort || "auto";
            items.push({
              value: "/effort default",
              label: "default",
              text: `恢复全局默认（${EFFORT_LABELS[globalEff] || globalEff}）`,
            });
          }
          for (const eff of EFFORT_ORDER) {
            const label = EFFORT_LABELS[eff] || eff;
            if (query && !eff.includes(query) && !label.toLowerCase().includes(query)) continue;
            items.push({
              value: `/effort ${eff}`,
              label: `${label} (${eff})`,
              text: eff === activeEffort ? `${label}（当前）` : "",
            });
          }
          return items;
        }
        if (cmd === "/permission") {
          const activePreset = session.permission.preset;
          return Object.entries(PERMISSION_PRESETS)
            .filter(([key, info]) => !query || key.includes(query) || info.label.includes(query))
            .map(([key, info]) => ({
              value: `/permission ${key}`,
              label: `${info.label} (${key})`,
              text: key === activePreset ? "当前预设" : "",
            }));
        }
        return [];
      }
      const lower = line.toLowerCase();
      return SLASH_COMMANDS.filter((c) => c.name.startsWith(lower)).map((c) => ({
        value: c.name,
        label: line === "/" ? `${c.name}${c.usage ? " " + c.usage : ""}` : c.name,
        text: c.description,
      }));
    }

    case "item": {
      const session = getSession(args.session);
      const found = session.items.find((it) => it.id === args.item);
      return { format: "text", text: found?.text || "" };
    }

    case "permission.cycle": {
      const session = getSession(args.session);
      session.permission.preset =
        session.permission.preset === "read-only" ? "workspace-write" : "read-only";
      notifySessionChanged(session);
      return { ok: true };
    }

    case "permission.update": {
      const session = getSession(args.session);
      const action = args.action;
      if (PERMISSION_PRESETS[action]) session.permission.preset = action;
      else if (action === "strict-on") session.permission.strict = true;
      else if (action === "strict-off") session.permission.strict = false;
      else if (action === "network-allow") session.permission.network = "allow";
      else if (action === "network-deny") session.permission.network = "deny";
      notifySessionChanged(session);
      return { removed: 0 };
    }

    case "panels.save": {
      const sid = String(args.session || "").trim();
      if (sid) {
        sessionPanels[sid] = { open: Boolean(args.open), layout: args.layout };
      }
      return { ok: true };
    }

    case "metrics": {
      const session = getSession(args.session);
      return buildMetrics(session);
    }

    case "audit.context_diff":
      return { available: false, reason: "轻量模式未持久化历史上下文快照", diff: "" };

    case "usage.overview":
      return buildUsageOverview(args);

    case "files.list": {
      const session = getSession(args.session);
      const folder = resolveWorkspacePath(session.root, args.path || "");
      const entries = await listDirectoryEntries(session.root, folder);
      return { path: relLabel(folder, session.root), entries };
    }

    case "files.read": {
      const session = getSession(args.session);
      const target = resolveWorkspacePath(session.root, args.path || "");
      const st = await fsp.stat(target);
      if (!st.isFile()) throw new Error("只能读取普通文件");
      const kind = detectPreviewKind(target);
      const base = {
        path: relLabel(target, session.root),
        stamp: String(Math.trunc(st.mtimeMs * 1e6)),
        size: st.size,
        truncated: false,
        editable: false,
      };
      if (["image", "svg", "video", "audio", "pdf"].includes(kind)) {
        return { ...base, kind };
      }
      const fd = await fsp.open(target, "r");
      try {
        const buf = Buffer.alloc(Math.min(st.size, PREVIEW_LIMIT + 1));
        const { bytesRead } = await fd.read(buf, 0, buf.length, 0);
        const slice = buf.subarray(0, bytesRead);
        const truncated = bytesRead > PREVIEW_LIMIT;
        if (slice.includes(0)) {
          return { ...base, truncated, kind: "message", text: "二进制文件，无法预览" };
        }
        const text = slice.subarray(0, PREVIEW_LIMIT).toString("utf8");
        return {
          ...base,
          truncated,
          kind: kind || "code",
          text,
          editable: !truncated,
        };
      } finally {
        await fd.close();
      }
    }

    case "files.write": {
      const session = getSession(args.session);
      const target = resolveWorkspacePath(session.root, args.path || "");
      await fsp.writeFile(target, String(args.text ?? ""), "utf8");
      return handleRpc(client, "files.read", { session: session.id, path: args.path });
    }

    case "files.search": {
      const session = getSession(args.session);
      const query = String(args.query || "").trim();
      if (!query) return { results: [], problem: "" };
      const base = resolveWorkspacePath(session.root, args.path || "");
      const results = await searchWorkspaceFiles(session.root, base, query, Boolean(args.text));
      return { results, problem: "" };
    }

    case "files.inspect": {
      const session = getSession(args.session);
      const target = resolveWorkspacePath(session.root, args.path || "");
      const st = await fsp.stat(target);
      return {
        name: path.basename(target),
        folder: st.isDirectory(),
        size: st.size,
        files: st.isDirectory() ? 1 : 1,
      };
    }

    case "files.locate": {
      const session = getSession(args.session);
      const out = {};
      for (const p of Array.isArray(args.paths) ? args.paths : []) {
        if (typeof p !== "string" || !p) continue;
        try {
          const target = resolveWorkspacePath(session.root, p);
          const st = fs.statSync(target);
          out[p] = { path: relLabel(target, session.root), folder: st.isDirectory(), size: st.size };
        } catch {
          // ignore missing
        }
      }
      return out;
    }

    case "folders": {
      const dir = path.resolve(String(args.path || WORKSPACE_ROOT));
      const dirents = await fsp.readdir(dir, { withFileTypes: true });
      const folders = dirents
        .filter((d) => d.isDirectory() && !d.name.startsWith("."))
        .map((d) => d.name)
        .sort((a, b) => a.localeCompare(b));
      return {
        path: dir,
        parent: path.dirname(dir),
        folders,
        sep: path.sep,
        drives: [],
      };
    }

    case "folders.create": {
      const parent = path.resolve(String(args.parent || WORKSPACE_ROOT));
      const name = String(args.name || "").trim();
      if (!name || /[/\\\0]/.test(name) || name === "." || name === "..") {
        throw new Error("目录名不合法");
      }
      const created = path.join(parent, name);
      await fsp.mkdir(created);
      return { path: created };
    }

    case "git.status": {
      const session = getSession(args.session);
      try {
        const { stdout } = await execFileAsync("git", ["status", "--porcelain=v1", "-b"], { cwd: session.root });
        const lines = stdout.split("\n").filter(Boolean);
        let branch = "";
        const changes = [];
        for (const line of lines) {
          if (line.startsWith("## ")) {
            branch = line.slice(3).split("...")[0].trim();
          } else if (line.length > 3) {
            const x = line[0];
            const y = line[1];
            const file = line.slice(3).trim();
            if (args.staged ? x !== " " && x !== "?" : y !== " " || x === "?") {
              changes.push({ path: file, status: args.staged ? x : y === " " ? x : y });
            }
          }
        }
        return { branch, changes };
      } catch {
        return { branch: "", changes: [] };
      }
    }

    case "git.diff": {
      const session = getSession(args.session);
      try {
        const gitArgs = args.commit
          ? ["show", "--no-color", String(args.commit)]
          : ["diff", "--no-color", ...(args.staged ? ["--cached"] : []), "--", String(args.path || "")];
        const { stdout } = await execFileAsync("git", gitArgs, { cwd: session.root, maxBuffer: PREVIEW_LIMIT * 2 });
        return {
          text: stdout.slice(0, PREVIEW_LIMIT) || "没有变更",
          truncated: stdout.length > PREVIEW_LIMIT,
        };
      } catch {
        return { text: "当前目录不是 Git 仓库或暂无变更", truncated: false };
      }
    }

    case "git.log":
      return { scope: args.scope || "clean", limit: args.limit || 100, has_more: false, rows: [], branch: "" };

    case "workspaces.collapse": {
      const ws = String(args.workspace || "");
      if (args.collapsed) collapsedWorkspaces.add(ws);
      else collapsedWorkspaces.delete(ws);
      return { ok: true };
    }

    case "workspaces.hide": {
      const ws = String(args.workspace || "");
      if (args.hidden) hiddenWorkspaces.add(ws);
      else hiddenWorkspaces.delete(ws);
      const payload = { known: knownWorkspaces, hidden: [...hiddenWorkspaces] };
      broadcast({ type: "workspaces", ...payload });
      return payload;
    }

    case "workspaces.reorder": {
      if (Array.isArray(args.order)) {
        workspaceOrder = args.order.filter((x) => typeof x === "string" && x);
        broadcast({ type: "workspaceOrder", order: workspaceOrder });
      }
      return workspaceOrder;
    }

    case "settings.get": {
      const session = args.session ? sessions.get(args.session) : null;
      return {
        settingsRevision,
        model: runtimeSettings.model,
        baseUrl: runtimeSettings.baseUrl,
        proxy: runtimeSettings.proxy,
        judgeModel: runtimeSettings.judgeModel,
        auxModels: runtimeSettings.auxModels,
        webSearch: runtimeSettings.webSearch,
        speechPresets: SPEECH_PRESETS,
        speechSources: redactSourceStore(runtimeSettings.speechSources, 1),
        searchPresets: SEARCH_PRESETS,
        searchSources: redactSourceStore(runtimeSettings.searchSources, 2),
        webNetwork: runtimeSettings.webNetwork,
        serverControl: { canRestart: false, runningSessions: [...sessions.values()].filter((s) => s.running).length },
        additionalDirs: runtimeSettings.additionalDirs.join("\n"),
        reasoningOffValue: runtimeSettings.reasoningOffValue,
        api: runtimeSettings.api,
        apiKinds: API_KINDS,
        providerPresets: PROVIDER_PRESETS,
        providers: buildProviderRows(),
        reasoningEffort: runtimeSettings.reasoningEffort,
        efforts: ["auto", "off", "minimal", "low", "medium", "high", "xhigh"],
        suggestNext: runtimeSettings.suggestNext,
        suggestCount: runtimeSettings.suggestCount,
        subagentModel: runtimeSettings.subagentModel,
        subagentReasoningEffort: runtimeSettings.subagentReasoningEffort,
        subagentTimeoutSeconds: runtimeSettings.subagentTimeoutSeconds,
        maxSubagentDepth: runtimeSettings.maxSubagentDepth,
        maxActiveSubagents: runtimeSettings.maxActiveSubagents,
        subagentInheritMcp: runtimeSettings.subagentInheritMcp,
        worktreePostApplyCmd: runtimeSettings.worktreePostApplyCmd,
        modelContextProfilesVersion: 1,
        modelContextProfiles: runtimeSettings.modelContextProfiles,
        modelContextBaseProfiles: runtimeSettings.modelContextBaseProfiles,
        modelContextGlobalRatios: runtimeSettings.modelContextGlobalRatios,
        modelContextGlobalWindow: runtimeSettings.modelContextGlobalWindow,
        orchestrationPreset: runtimeSettings.orchestrationPreset,
        orchestrationEffectiveMode: "direct",
        orchestrationImplementedModes: ["direct"],
        orchestrationCandidateOnly: runtimeSettings.orchestrationPreset !== "direct",
        orchestrationModes: [
          "direct",
          "planner_executor",
          "parallel_investigation",
          "rigorous_review",
        ],
        policyModes: runtimeSettings.policyModes,
        subagentEfforts: ["inherit", "auto", "low", "medium", "high"],
        userName: runtimeSettings.userName,
        agentName: runtimeSettings.agentName,
        soul: runtimeSettings.soul,
        userProfile: runtimeSettings.userProfile,
        override: session?.model || null,
        models: buildAvailableModels(),
        keys: runtimeSettings.keys,
        defaultKeys: DEFAULT_KEYS,
        experts: runtimeSettings.experts,
        hooks: runtimeSettings.hooks,
        hookEvents: {},
        skills: [],
        skillChoices: [],
        skillDirs: [],
      };
    }

    case "settings.save": {
      if (args.expectedRevision !== settingsRevision) throw new Error("设置已变更，请重新加载后保存");
      if (typeof args.api === "string" && args.api.trim()) runtimeSettings.api = normalizeApiKind(args.api);
      if (typeof args.model === "string" && args.model.trim()) runtimeSettings.model = args.model.trim();
      if (typeof args.baseUrl === "string") runtimeSettings.baseUrl = args.baseUrl.trim();
      if (typeof args.apiKey === "string" && args.apiKey.trim()) runtimeSettings.apiKey = args.apiKey.trim();
      if (typeof args.apiKeyName === "string") runtimeSettings.apiKeyName = args.apiKeyName.trim();
      if (typeof args.proxy === "string") runtimeSettings.proxy = args.proxy.trim();
      if (typeof args.reasoningEffort === "string" && args.reasoningEffort.trim()) {
        runtimeSettings.reasoningEffort = args.reasoningEffort.trim();
      }
      if (typeof args.reasoningOffValue === "string") runtimeSettings.reasoningOffValue = args.reasoningOffValue.trim();
      if (typeof args.userName === "string" && args.userName.trim()) runtimeSettings.userName = args.userName.trim();
      if (typeof args.agentName === "string" && args.agentName.trim()) runtimeSettings.agentName = args.agentName.trim();
      if (typeof args.soul === "string") runtimeSettings.soul = args.soul;
      if (typeof args.userProfile === "string") runtimeSettings.userProfile = args.userProfile;
      if (typeof args.suggestNext === "boolean") runtimeSettings.suggestNext = args.suggestNext;
      if (args.keys && typeof args.keys === "object") {
        runtimeSettings.keys = { ...DEFAULT_KEYS, ...args.keys };
      }
      if (Array.isArray(args.providers)) {
        const previousById = new Map(runtimeSettings.providers.map((p) => [p.id, p]));
        const nextProviders = [];
        for (const item of args.providers) {
          if (!item || typeof item !== "object" || item.id === "default") continue;
          const id = String(item.id || "").trim() || newId("key");
          const prev = previousById.get(id);
          const api = normalizeApiKind(item.api || prev?.api || "openai-chat");
          const incomingKey = String(item.apiKey || "").trim();
          const apiKey = incomingKey || String(prev?.apiKey || "").trim();
          const apiKeyEnv = String(item.apiKeyEnv ?? "").trim();
          const models = Array.isArray(item.models)
            ? item.models.map((m) => String(m || "").trim()).filter(Boolean)
            : [];
          nextProviders.push({
            id,
            name: String(item.name || "").trim() || id,
            api,
            baseUrl: String(item.baseUrl || "").trim() || API_DEFAULT_BASE_URLS[api] || "",
            apiKey,
            apiKeyEnv,
            models,
            maxOutputTokens: item.maxOutputTokens ?? null,
            reasoningOffValue: String(item.reasoningOffValue || "").trim(),
            proxyMode: item.proxyMode || "inherit",
            proxy: item.proxyMode === "custom" ? String(item.proxy || "").trim() : "",
            enabled: Boolean(item.enabled),
            source: "ui",
          });
        }
        runtimeSettings.providers = nextProviders;
      }
      if (args.speechSources && typeof args.speechSources === "object") {
        runtimeSettings.speechSources = mergeSavedSourceStore(runtimeSettings.speechSources, args.speechSources, 1);
      }
      if (args.searchSources && typeof args.searchSources === "object") {
        runtimeSettings.searchSources = mergeSavedSourceStore(runtimeSettings.searchSources, args.searchSources, 2);
      }
      if (args.modelContextProfiles && typeof args.modelContextProfiles === "object" && !Array.isArray(args.modelContextProfiles)) {
        runtimeSettings.modelContextProfiles = args.modelContextProfiles;
      }
      if (typeof args.orchestrationPreset === "string" && args.orchestrationPreset.trim()) {
        runtimeSettings.orchestrationPreset = args.orchestrationPreset.trim();
      }
      if (args.policyModes && typeof args.policyModes === "object" && !Array.isArray(args.policyModes)) {
        runtimeSettings.policyModes = { ...runtimeSettings.policyModes, ...args.policyModes };
      }
      if (args.auxModels && typeof args.auxModels === "object" && !Array.isArray(args.auxModels)) {
        runtimeSettings.auxModels = { ...runtimeSettings.auxModels, ...args.auxModels };
      }
      if (typeof args.subagentModel === "string") runtimeSettings.subagentModel = args.subagentModel.trim();
      if (typeof args.subagentReasoningEffort === "string" && args.subagentReasoningEffort.trim()) {
        runtimeSettings.subagentReasoningEffort = args.subagentReasoningEffort.trim();
      }
      if (typeof args.worktreePostApplyCmd === "string") {
        runtimeSettings.worktreePostApplyCmd = args.worktreePostApplyCmd.trim();
      }
      const nextRev = bumpSettingsRevision();
      for (const s of sessions.values()) {
        s.userName = runtimeSettings.userName;
        s.agentName = runtimeSettings.agentName;
        publishToSession(s, { type: "meta", meta: buildMeta(s) });
      }
      broadcast({ type: "identity", userName: runtimeSettings.userName, agentName: runtimeSettings.agentName });
      broadcast({ type: "keys", keys: runtimeSettings.keys, settingsRevision: nextRev });
      return {
        keys: runtimeSettings.keys,
        settingsRevision: nextRev,
        operationId: args.operationId || null,
        deduplicated: false,
      };
    }

    case "settings.models":
      return fetchModelsForProvider({
        id: "default",
        api: args.api || runtimeSettings.api,
        baseUrl: args.baseUrl ?? runtimeSettings.baseUrl,
        apiKey: args.apiKey ?? "",
      }).catch(() => buildAvailableModels());

    case "identity.load":
      return {
        settingsRevision,
        userName: runtimeSettings.userName,
        agentName: runtimeSettings.agentName,
        userProfile: runtimeSettings.userProfile,
        soul: runtimeSettings.soul,
        userEnv: null,
        agentEnv: null,
        maxChars: 8000,
      };

    case "identity.save": {
      if (args.expectedRevision !== settingsRevision) throw new Error("设置已变更，请重新加载后保存");
      if (typeof args.userName === "string" && args.userName.trim()) runtimeSettings.userName = args.userName.trim();
      if (typeof args.agentName === "string" && args.agentName.trim()) runtimeSettings.agentName = args.agentName.trim();
      if (typeof args.userProfile === "string") runtimeSettings.userProfile = args.userProfile;
      if (typeof args.soul === "string") runtimeSettings.soul = args.soul;
      const nextRev = bumpSettingsRevision();
      for (const s of sessions.values()) {
        s.userName = runtimeSettings.userName;
        s.agentName = runtimeSettings.agentName;
        publishToSession(s, { type: "meta", meta: buildMeta(s) });
      }
      broadcast({ type: "identity", userName: runtimeSettings.userName, agentName: runtimeSettings.agentName });
      return {
        settingsRevision: nextRev,
        userName: runtimeSettings.userName,
        agentName: runtimeSettings.agentName,
        userProfile: runtimeSettings.userProfile,
        soul: runtimeSettings.soul,
        userEnv: null,
        agentEnv: null,
        maxChars: 8000,
      };
    }

    case "avatar.set": {
      const role = args.role === "agent" ? "agent" : "user";
      const match = /^data:(image\/[a-zA-Z0-9.+-]+);base64,(.+)$/.exec(String(args.dataUrl || ""));
      if (!match) throw new Error("头像数据格式不合法");
      avatarsStore[role] = {
        mime: match[1],
        data: Buffer.from(match[2], "base64"),
        ver: String(Date.now()),
      };
      const urls = avatarUrls();
      broadcast({ type: "avatars", avatars: urls });
      return { avatars: urls };
    }

    case "avatar.clear": {
      const role = args.role === "agent" ? "agent" : "user";
      avatarsStore[role] = null;
      const urls = avatarUrls();
      broadcast({ type: "avatars", avatars: urls });
      return { avatars: urls };
    }

    case "schedules.list":
      return schedules;

    case "schedules.save": {
      const task = { id: args.task?.id || newId("sch"), enabled: true, ...args.task };
      const idx = schedules.findIndex((s) => s.id === task.id);
      if (idx >= 0) schedules[idx] = task;
      else schedules.push(task);
      broadcast({ type: "schedules", rows: schedules });
      return schedules;
    }

    case "schedules.delete": {
      schedules = schedules.filter((s) => s.id !== args.id);
      broadcast({ type: "schedules", rows: schedules });
      return schedules;
    }

    case "schedules.toggle": {
      schedules = schedules.map((s) =>
        s.id === args.id ? { ...s, enabled: args.enabled ?? !s.enabled } : s
      );
      broadcast({ type: "schedules", rows: schedules });
      return schedules;
    }

    case "schedules.run":
      return { ok: true };

    case "worktree.tree":
      return {
        available: false,
        reason: "no_git",
        message: "当前工作区未启用 Git Worktree 分支树",
        main: null,
        hiddenCount: 0,
        pruneCandidates: 0,
        branches: [],
      };

    case "worktree":
      return { ok: false, action: String(args.action || ""), data: null };

    case "ssh.hosts":
      return [];

    case "subagent":
      return { items: [], status: idleStatus() };

    case "providers.models": {
      const models = await fetchModelsForProvider(args.provider || {});
      return { models };
    }

    case "providers.test":
      return testProviderConnection(args.provider || {});

    case "speech.test": {
      const draft = args.draft && typeof args.draft === "object" ? args.draft : {};
      const mode = args.mode === "sample" ? "sample" : "connect";
      if (draft.protocol === "deepseek-asr") {
        if (mode !== "sample") return {
          ok: false, kind: "speech", mode, targetHost: DEEPSEEK_ASR_HOST,
          billed: false, errorKind: "protocol", message: "请明确选择静音样本测试",
        };
        const endpoint = String(draft.endpoint || "").trim() || DEEPSEEK_ASR_URL;
        if (endpoint !== DEEPSEEK_ASR_URL) {
          return {
            ok: false,
            kind: "speech",
            mode,
            targetHost: "",
            billed: false,
            errorKind: "protocol",
            message: "DeepSeek 语音识别仅允许完整官方 HTTPS 地址",
          };
        }
        const saved = (runtimeSettings.speechSources?.sources || []).find(
          (item) => item.id === draft.id && item.protocol === "deepseek-asr" && item.endpoint === DEEPSEEK_ASR_URL
        );
        const key = draft.clearApiKey
          ? ""
          : String(draft.apiKey || "").trim() || String(saved?.apiKey || "").trim();
        if (!key) {
          return {
            ok: false,
            kind: "speech",
            mode,
            targetHost: DEEPSEEK_ASR_HOST,
            billed: false,
            errorKind: "auth",
            message: "请先填写 DeepSeek API Key",
          };
        }
        try {
          const sampleWav = encodePcm16Wav(Buffer.alloc(3200), 16000);
          await transcribeDeepSeekAsr(key, sampleWav, { timeoutMs: 12_000 });
          return {
            ok: true,
            kind: "speech",
            mode,
            targetHost: DEEPSEEK_ASR_HOST,
            billed: true,
            message: "已向 DeepSeek ASR 上传 0.1 秒固定静音 WAV 并收到合法响应，不表示识别准确率",
          };
        } catch (err) {
          const kind = err?.errorKind || "network";
          const messages = {
            auth: "鉴权失败，请确认使用有效的 DeepSeek API Key",
            rate_limit: "语音服务限流，请稍后重试",
            protocol: "语音服务协议异常或重定向被拒绝",
            timeout: "连接 DeepSeek 语音服务超时",
            network: "无法连接 DeepSeek 语音服务",
          };
          return {
            ok: false,
            kind: "speech",
            mode,
            targetHost: DEEPSEEK_ASR_HOST,
            billed: true,
            errorKind: kind,
            message: messages[kind] || "语音测试失败",
          };
        }
      }
      return {
        ok: false,
        kind: "speech",
        mode,
        targetHost: "",
        billed: false,
        errorKind: "protocol",
        message: "当前轻量预览模式仅内置 DeepSeek ASR 直连测试；豆包实时 WSS 请使用 xsgent web",
      };
    }

    case "search.test":
      return {
        ok: false,
        kind: op,
        mode: "connect",
        targetHost: "",
        billed: false,
        message: "当前环境为轻量 Web 服务模式，未启用外部探测",
      };

    case "queue.clear": {
      const session = getSession(args.session);
      session.queue = [];
      notifySessionChanged(session);
      return { ok: true };
    }

    case "queue.resume": {
      const session = getSession(args.session);
      session.queuePaused = false;
      notifySessionChanged(session);
      return { ok: true };
    }

    case "approve":
    case "ask.respond":
    case "staged.inject":
    case "staged.remove":
    case "staged.take":
    case "staged.take_all":
      return { ok: true };

    default:
      throw new Error(`当前轻量模式暂不支持操作：${op}`);
  }
}

// ---- Express HTTP App -------------------------------------------------------

const app = express();
app.use((req, res, next) => {
  res.setHeader("Referrer-Policy", "no-referrer");
  if (!previewOriginAllowed(req)) return res.status(403).send("Forbidden origin");
  if (!previewAuthorized(req)) {
    // Only the entry page exchanges the explicitly configured preview token for
    // an HttpOnly same-site cookie; the redirect removes it from the URL.
    if (req.method === "GET" && req.path === "/" && previewTokenMatches(req.query.token)) {
      res.cookie("xsgent_preview", PREVIEW_TOKEN, {
        httpOnly: true, sameSite: "strict", secure: req.secure || req.headers["x-forwarded-proto"] === "https",
      });
      return res.redirect(303, "/");
    }
    return res.status(401).send("Preview authentication required");
  }
  next();
});
app.use(express.json({ limit: "2mb" }));

// Allow embedding inside AI Studio preview iframe while keeping basic safety headers.
app.use((req, res, next) => {
  res.setHeader("X-Content-Type-Options", "nosniff");
  res.setHeader("Referrer-Policy", "no-referrer");
  res.setHeader("Cache-Control", "no-cache");
  next();
});

app.get("/", (req, res) => {
  res.sendFile(path.join(STATIC_DIR, "index.html"));
});

app.use(
  "/static",
  express.static(STATIC_DIR, {
    setHeaders(res, filePath) {
      if (filePath.endsWith(".mjs") || filePath.endsWith(".js")) {
        res.setHeader("Content-Type", "text/javascript; charset=utf-8");
      }
    },
  })
);

app.get("/api/presets", (req, res) => {
  res.json(loadPresetCatalog());
});

app.get("/api/avatar/:role", (req, res) => {
  const role = req.params.role === "agent" ? "agent" : req.params.role === "user" ? "user" : null;
  if (!role || !avatarsStore[role]) return res.status(404).send("头像不存在");
  res.setHeader("Content-Type", avatarsStore[role].mime);
  res.setHeader("Cache-Control", "private, max-age=31536000, immutable");
  return res.send(avatarsStore[role].data);
});

app.get("/api/file", (req, res) => {
  try {
    const sid = String(req.query.session || "");
    const session = sessions.get(sid) || ensureDefaultSession();
    const target = resolveWorkspacePath(session.root, String(req.query.path || ""));
    if (!fs.existsSync(target) || !fs.statSync(target).isFile()) {
      return res.status(404).send("文件不存在");
    }
    return res.sendFile(target);
  } catch (err) {
    return res.status(400).send(String(err.message || err));
  }
});

app.get("/api/download", (req, res) => {
  try {
    const sid = String(req.query.session || "");
    const session = sessions.get(sid) || ensureDefaultSession();
    const target = resolveWorkspacePath(session.root, String(req.query.path || ""));
    if (!fs.existsSync(target) || !fs.statSync(target).isFile()) {
      return res.status(404).send("文件不存在");
    }
    return res.download(target, path.basename(target));
  } catch (err) {
    return res.status(400).send(String(err.message || err));
  }
});

app.get("/api/office-pdf", (req, res) => {
  res.status(501).json({ error: "当前容器未安装 LibreOffice，暂不支持服务端 PDF 转换" });
});

app.post("/api/upload", async (req, res) => {
  try {
    const sid = String(req.query.session || "");
    const session = sessions.get(sid) || ensureDefaultSession();
    const folder = resolveWorkspacePath(session.root, String(req.query.path || ""));
    const name = String(req.query.name || "").trim();
    if (!name || name === "." || name === ".." || name.includes("/") || name.includes("\0")) {
      return res.status(400).json({ error: "文件名不合法" });
    }
    const target = path.join(folder, name);
    if (fs.existsSync(target) && req.query.overwrite !== "1") {
      return res.status(409).json({ error: `${name} 已存在`, exists: true });
    }
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    await fsp.writeFile(target, Buffer.concat(chunks));
    return res.json({ name });
  } catch (err) {
    return res.status(400).json({ error: String(err.message || err) });
  }
});

// ---- Audit API Endpoints (clean structured projections) ---------------------

app.get("/api/audit/data", (req, res) => {
  const sid = String(req.query.session_id || req.query.session || "").trim();
  const session = (sid && sessions.get(sid)) || ensureDefaultSession();
  res.json({
    session_id: session.id,
    title: session.title,
    model: session.model || runtimeSettings.model,
    summary: {
      turns: session.series.length,
      messages: session.messages.length,
      total_tokens: session.usage.total,
      tool_calls: 0,
      errors: 0,
    },
    turns: [],
    findings: [],
    review: null,
    view_model: {
      headline: { status: "clean", title: session.title, subtitle: `${session.messages.length} 条消息` },
      kpis: [
        { label: "消息数", value: String(session.messages.length) },
        { label: "总 Token", value: formatCount(session.usage.total) },
        { label: "请求次数", value: String(session.series.length) },
      ],
      findings: [],
      timeline: [],
    },
  });
});

app.get("/api/audit/multi", (req, res) => {
  const rows = [...sessions.values()].map((s) => ({
    session_id: s.id,
    id: s.id,
    title: s.title,
    model: s.model || runtimeSettings.model,
    messages: s.messages.length,
    total_tokens: s.usage.total,
    updated_at: new Date(s.updatedAt * 1000).toISOString(),
  }));
  res.json({
    sessions: rows,
    totals: {
      sessions: rows.length,
      tokens: rows.reduce((acc, r) => acc + r.total_tokens, 0),
    },
    trends: [],
    view_model: {
      kpis: [
        { label: "会话总数", value: String(rows.length) },
        { label: "累计 Token", value: formatCount(rows.reduce((acc, r) => acc + r.total_tokens, 0)) },
      ],
      sessions: rows,
    },
  });
});

app.get("/api/audit/choices", (req, res) => {
  res.json({ total: 0, directions: [], profile: {}, entries: [] });
});

app.get("/api/audit/traces", (req, res) => {
  res.json({ total: 0, summary: {}, categories: {}, events: [] });
});

app.get("/api/audit/compare", (req, res) => {
  res.json({ left: { sessions: 0 }, right: { sessions: 0 }, deltas: [] });
});

app.get("/api/audit/redact-rules", (req, res) => {
  res.json(redactRulesConfig);
});

app.put("/api/audit/redact-rules", (req, res) => {
  const body = req.body || {};
  redactRulesConfig = {
    ...redactRulesConfig,
    revision: `rr_${Date.now().toString(36)}`,
    default_profile: body.default_profile === "standard" ? "standard" : "strict",
    builtins: typeof body.builtins === "object" && body.builtins ? body.builtins : redactRulesConfig.builtins,
    keywords: Array.isArray(body.keywords) ? body.keywords : redactRulesConfig.keywords,
  };
  res.json(redactRulesConfig);
});

app.post("/api/audit/redact-rules/test", (req, res) => {
  const sample = String(req.body?.sample || req.body?.text || "");
  res.json({ redacted_text: sample, redaction: { hits: 0, rules: [] } });
});

app.post("/api/audit/review", (req, res) => {
  res.json({ session_id: req.body?.session_id || "", review: { verdict: req.body?.verdict || "approved" } });
});

app.get("/health", (req, res) => {
  res.json({ ok: true, version: APP_VERSION });
});

// ---- HTTP + WebSocket Server ------------------------------------------------

const server = http.createServer(app);
const wssControl = new WebSocketServer({ noServer: true });
const wssTerminal = new WebSocketServer({ noServer: true });
const wssSpeech = new WebSocketServer({ noServer: true, maxPayload: 64 * 1024 });

server.on("upgrade", (request, socket, head) => {
  if (!previewOriginAllowed(request, true) || !previewAuthorized(request)) {
    socket.write("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
    socket.destroy();
    return;
  }
  const url = new URL(request.url || "/", `http://${request.headers.host || "localhost"}`);
  if (url.pathname === "/ws") {
    wssControl.handleUpgrade(request, socket, head, (ws) => {
      wssControl.emit("connection", ws, request);
    });
  } else if (url.pathname === "/ws/terminal") {
    wssTerminal.handleUpgrade(request, socket, head, (ws) => {
      wssTerminal.emit("connection", ws, request);
    });
  } else if (url.pathname === "/ws/speech") {
    wssSpeech.handleUpgrade(request, socket, head, (ws) => {
      wssSpeech.emit("connection", ws, request);
    });
  } else {
    socket.destroy();
  }
});

wssControl.on("connection", (ws) => {
  const client = {
    ws,
    sessions: new Set(),
    send(payload) {
      if (ws.readyState === ws.OPEN) {
        ws.send(JSON.stringify(payload));
      }
    },
  };
  clients.add(client);

  ws.on("message", async (raw) => {
    let message;
    try {
      message = JSON.parse(String(raw));
    } catch {
      return;
    }
    if (!message || typeof message !== "object") return;
    const reply = { re: message.id };
    try {
      reply.data = await handleRpc(client, String(message.op || ""), message.args || {});
    } catch (err) {
      reply.error = String(err?.message || err || "操作失败");
      reply.extra = {};
    }
    client.send(reply);
  });

  ws.on("close", () => {
    clients.delete(client);
  });
});

wssTerminal.on("connection", (ws, request) => {
  const url = new URL(request.url || "/", `http://${request.headers.host || "localhost"}`);
  const sid = url.searchParams.get("session") || "";
  const session = (sid && sessions.get(sid)) || ensureDefaultSession();
  const cwd = session.root;
  const shellBin = fs.existsSync("/bin/bash") ? "/bin/bash" : "/bin/sh";

  ws.send(JSON.stringify({ title: `本机 ${shortenPath(cwd, 36)}`, replay: false }));

  const proc = spawn(shellBin, ["-i"], {
    cwd,
    env: {
      ...Object.fromEntries(Object.entries(process.env).filter(([name]) => name !== "XSGENT_PREVIEW_TOKEN")),
      TERM: "xterm-256color",
      PS1: "xsgent:\\w$ ",
    },
    stdio: ["pipe", "pipe", "pipe"],
  });

  const banner = `\x1b[36m✦ xSgent 终端 (${shortenPath(cwd, 40)})\x1b[0m\r\n`;
  ws.send(Buffer.from(banner, "utf8"));

  const sendChunk = (chunk) => {
    if (ws.readyState === ws.OPEN) {
      const normalized = Buffer.from(chunk.toString("utf8").replace(/\r?\n/g, "\r\n"), "utf8");
      ws.send(normalized);
    }
  };

  proc.stdout.on("data", sendChunk);
  proc.stderr.on("data", sendChunk);
  proc.on("exit", (code) => {
    if (ws.readyState === ws.OPEN) {
      ws.send(JSON.stringify({ exit: code ?? 0 }));
    }
  });

  ws.on("message", (data, isBinary) => {
    if (isBinary) {
      const text = Buffer.from(data).toString("utf8");
      if (text === "\r") {
        proc.stdin.write("\n");
        ws.send(Buffer.from("\r\n", "utf8"));
      } else {
        proc.stdin.write(text);
        if (text === "\x7f" || text === "\b") {
          ws.send(Buffer.from("\b \b", "utf8"));
        } else if (text >= " " || text === "\t") {
          ws.send(Buffer.from(text, "utf8"));
        }
      }
    } else {
      try {
        const msg = JSON.parse(String(data));
        if (msg.close) proc.kill();
      } catch {
        // ignore
      }
    }
  });

  ws.on("close", () => {
    if (!proc.killed) proc.kill();
  });
});

const activePreviewSpeech = new Set();
wssSpeech.on("connection", (ws) => {
  let state = "init";
  let recordingId = "";
  let activeSource = null;
  let chunks = [];
  let totalBytes = 0;
  let uploadAbort = null;
  let deadline = setTimeout(() => sendError("START_TIMEOUT", "录音初始化超时"), 10_000);

  const sendJson = (payload) => {
    if (ws.readyState === ws.OPEN) {
      ws.send(JSON.stringify(payload));
    }
  };
  const sendError = (code, message) => {
    state = "done";
    clearTimeout(deadline);
    uploadAbort?.abort();
    sendJson({
      type: "error",
      code,
      message,
      ...(recordingId ? { recordingId } : {}),
    });
    ws.close();
  };

  const finishUpload = async () => {
    if (state !== "recording") return;
    state = "uploading";
    clearTimeout(deadline);
    if (!totalBytes) {
      sendError("EMPTY_RECORDING", "本次录音未收到音频");
      return;
    }
    const pcm = Buffer.concat(chunks, totalBytes);
    chunks = [];
    totalBytes = 0;
    const wav = encodePcm16Wav(pcm, 16000);
    uploadAbort = new AbortController();
    try {
      const payload = await transcribeDeepSeekAsr(activeSource.apiKey, wav, {
        signal: uploadAbort.signal,
        timeoutMs: 38_000,
      });
      if (state !== "uploading") return;
      const text = String(payload.text || "").split(activeSource.apiKey).join("[REDACTED]");
      if (text) {
        sendJson({
          type: "final",
          recordingId,
          itemId: "deepseek-1",
          text,
        });
      }
      state = "done";
      sendJson({
        type: "closed",
        recordingId,
        reason: "completed",
        finalText: text,
      });
      ws.close();
    } catch (err) {
      if (state !== "uploading") return;
      const kind = err?.errorKind || "network";
      const map = {
        auth: ["UPSTREAM_AUTH_ERROR", "语音服务鉴权失败，请检查 DeepSeek API Key"],
        rate_limit: ["UPSTREAM_RATE_LIMIT", "语音服务限流，请稍后重试"],
        protocol: ["UPSTREAM_PROTOCOL_ERROR", "DeepSeek 语音服务响应格式异常"],
        timeout: ["UPSTREAM_IO_TIMEOUT", "DeepSeek 语音识别上传或响应超时"],
        network: ["UPSTREAM_IO_ERROR", "语音服务连接或上传异常"],
      };
      const [code, message] = map[kind] || map.network;
      state = "done";
      sendError(code, message);
    } finally {
      uploadAbort = null;
    }
  };

  ws.on("message", (raw, isBinary) => {
    if (isBinary) {
      if (state !== "recording") {
        sendError("INVALID_AUDIO_STATE", "当前录音状态不允许音频");
        return;
      }
      const buf = Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
      if (!buf.length || buf.length % 2 !== 0) {
        sendError("INVALID_AUDIO_FRAME", "音频必须是非空 PCM16 对齐帧");
        return;
      }
      if (totalBytes + buf.length > DEEPSEEK_ASR_MAX_PCM_BYTES) {
        sendError("AUDIO_TOTAL_LIMIT", "音频总量超出 120 秒上限");
        return;
      }
      chunks.push(buf);
      totalBytes += buf.length;
      return;
    }

    let msg;
    try {
      msg = JSON.parse(String(raw));
    } catch {
      sendError("INVALID_CONTROL_FRAME", "非法语音控制消息");
      return;
    }
    if (state === "init") {
      recordingId = typeof msg?.recordingId === "string" ? msg.recordingId : "";
      if (msg?.type !== "start" || !/^[A-Za-z0-9_-]{1,128}$/.test(recordingId) ||
          typeof msg.session !== "string" || !sessions.has(msg.session)) {
        sendError("INVALID_START_FRAME", "首帧必须为 start 控制消息");
        return;
      }
      const source = resolveActiveSpeechSource();
      if (!source) {
        sendError("SPEECH_NOT_CONFIGURED", "尚未启用或配置默认语音来源");
        return;
      }
      if (source.protocol !== "deepseek-asr" || source.endpoint !== DEEPSEEK_ASR_URL) {
        sendError("SPEECH_NOT_CONFIGURED", "当前轻量预览环境支持 DeepSeek ASR；豆包实时 WSS 请运行 xsgent web");
        return;
      }
      if (activePreviewSpeech.size >= 8) {
        sendError("CONCURRENT_RECORDING_LIMIT", "语音服务并发已满");
        return;
      }
      activePreviewSpeech.add(ws);
      activeSource = source;
      state = "recording";
      clearTimeout(deadline);
      deadline = setTimeout(() => sendError("RECORDING_TIMEOUT", "录音超时，未上传音频"), DEEPSEEK_ASR_MAX_SECONDS * 1000);
      sendJson({
        type: "ready",
        recordingId,
        mode: "batch",
        maxDurationSeconds: DEEPSEEK_ASR_MAX_SECONDS,
      });
      return;
    }

    if (msg?.recordingId !== recordingId) {
      sendError("INVALID_CONTROL_FRAME", "控制消息与当前录音不匹配");
      return;
    }
    if (msg.type === "cancel") {
      state = "cancelled";
      chunks = [];
      totalBytes = 0;
      uploadAbort?.abort();
      sendJson({ type: "closed", recordingId, reason: "cancelled", finalText: "" });
      ws.close();
      return;
    }
    if (msg.type === "stop") {
      void finishUpload();
      return;
    }
    sendError("INVALID_CONTROL_FRAME", "非法语音控制消息");
  });

  ws.on("error", () => ws.terminate());
  ws.on("close", () => {
    state = "closed";
    clearTimeout(deadline);
    activePreviewSpeech.delete(ws);
    chunks = [];
    totalBytes = 0;
    uploadAbort?.abort();
  });
});

ensureDefaultSession();

server.listen(PORT, HOST, () => {
  console.log(`xSgent Web server listening on http://${HOST}:${server.address().port}`);
});
