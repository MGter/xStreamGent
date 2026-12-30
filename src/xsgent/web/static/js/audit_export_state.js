/**
 * 作用域分层审计导出与脱敏规则管理的纯状态归约器（设计 0044 §44-D）。
 *
 * 设计约束：
 * - 纯函数、零 DOM 依赖，便于 ``node --test`` 离线单测与 Web 面板复用；
 * - 管理两段式导出状态（时间窗筛选 -> 会话勾选 -> 干跑预审 -> 下载）与
 *   脱敏规则 CAS 编辑状态（expectedRevision、冲突提示、防迟到响应乱序）。
 */

export function createInitialAuditExportState(defaultTz = 'UTC') {
  return {
    step: 'filter', // 'filter' | 'select' | 'preview'
    filters: {
      from: '',
      to: '',
      timezone: defaultTz || 'UTC',
      workspace: '',
      model: '',
      archetype: 'all',
      includeArchived: true,
      includeSubagents: false,
    },
    includeCost: false,
    includeSections: ['model', 'harness', 'user', 'rsi'],
    contentMode: 'stats_only', // 'stats_only' | 'full_text'
    redactProfile: 'strict', // 'strict' | 'standard'
    adhocKeywords: [],
    preview: null, // ExportPreviewResult
    selectedSessionIds: [],
    textSessionIds: [],
    dryRun: null, // ExportDryRunResult
    loading: false,
    error: null,
    activeRequestId: 0,
    previewRequestId: 0,
    rules: {
      revision: 'empty',
      defaultProfile: 'strict',
      builtins: {
        secrets: true,
        ips: true,
        hosts: true,
        emails: true,
        paths: true,
        usernames: true,
        identifiers: true,
      },
      keywords: [],
      legacyRegexCount: 0,
      dirty: false,
      saving: false,
      conflict: null,
      testResult: null,
    },
  };
}

export function auditExportReducer(state, action) {
  if (!action || typeof action.type !== 'string') return state;

  switch (action.type) {
    case 'SET_FILTER': {
      const nextFilters = { ...state.filters, [action.field]: action.value };
      return {
        ...state,
        filters: nextFilters,
        preview: null,
        selectedSessionIds: [],
        textSessionIds: [],
        activeRequestId: state.activeRequestId + 1,
        previewRequestId: (state.previewRequestId ?? state.activeRequestId) + 1,
        loading: false,
        dryRun: null,
        error: null,
      };
    }

    case 'SET_CONTENT_MODE': {
      const mode = action.mode === 'full_text' ? 'full_text' : 'stats_only';
      return { ...state, contentMode: mode, textSessionIds: [], dryRun: null,
        error: state.loading === 'preview' ? state.error : null,
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false };
    }

    case 'TOGGLE_SECTION': {
      const key = String(action.section || '');
      const valid = ['model', 'harness', 'user', 'rsi', 'execution_trace'];
      if (!valid.includes(key)) return state;
      const cur = Array.isArray(state.includeSections) ? state.includeSections : ['model', 'harness', 'user', 'rsi'];
      const next = cur.includes(key)
        ? cur.filter((item) => item !== key)
        : valid.filter((item) => cur.includes(item) || item === key);
      return {
        ...state,
        includeSections: next,
        dryRun: null,
        error: state.loading === 'preview' ? state.error : null,
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false,
      };
    }

    case 'SET_INCLUDE_COST': {
      return { ...state, includeCost: action.value === true, dryRun: null,
        error: state.loading === 'preview' ? state.error : null,
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false };
    }

    case 'SET_REDACT_PROFILE': {
      // Web 端永不允许 'none'
      const profile = action.profile === 'standard' ? 'standard' : 'strict';
      return { ...state, redactProfile: profile, dryRun: null,
        error: state.loading === 'preview' ? state.error : null,
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false };
    }

    case 'ADD_ADHOC_KEYWORD': {
      const term = String(action.term || '').trim();
      if (!term) return state;
      if (state.adhocKeywords.includes(term)) return state;
      return {
        ...state,
        adhocKeywords: [...state.adhocKeywords, term],
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false,
        dryRun: null,
      };
    }

    case 'REMOVE_ADHOC_KEYWORD': {
      const term = String(action.term || '');
      return {
        ...state,
        adhocKeywords: state.adhocKeywords.filter((k) => k !== term),
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false,
        dryRun: null,
      };
    }

    case 'PREVIEW_START': {
      const nextPreviewId = action.requestId ?? (state.previewRequestId ?? state.activeRequestId) + 1;
      return {
        ...state,
        loading: 'preview',
        dryRun: null,
        error: null,
        previewRequestId: nextPreviewId,
        activeRequestId: state.activeRequestId + 1,
      };
    }

    case 'DRY_RUN_START': {
      return {
        ...state,
        loading: 'dry_run',
        dryRun: null,
        error: null,
        activeRequestId: action.requestId ?? state.activeRequestId + 1,
      };
    }

    case 'PREVIEW_SUCCESS': {
      // 丢弃迟到响应
      const curPreviewId = state.previewRequestId ?? state.activeRequestId;
      if (action.requestId !== undefined && action.requestId !== curPreviewId) {
        return state;
      }
      return {
        ...state,
        step: 'select',
        loading: false,
        error: null,
        preview: action.preview,
        selectedSessionIds: [],
        textSessionIds: [],
        dryRun: null,
      };
    }

    case 'PREVIEW_ERROR': {
      const curPreviewId = state.previewRequestId ?? state.activeRequestId;
      if (action.requestId !== undefined && action.requestId !== curPreviewId) {
        return state;
      }
      return {
        ...state,
        loading: false,
        error: String(action.error || '预览失败'),
      };
    }

    case 'DRY_RUN_ERROR': {
      if (action.requestId !== undefined && action.requestId !== state.activeRequestId) {
        return state;
      }
      return {
        ...state,
        loading: false,
        error: String(action.error || '预览失败'),
      };
    }

    case 'TOGGLE_SESSION': {
      const sid = String(action.sessionId || '');
      if (!sid || !state.preview?.sessions?.some((s) => s.session_id === sid)) return state;
      const exists = state.selectedSessionIds.includes(sid);
      const next = exists
        ? state.selectedSessionIds.filter((id) => id !== sid)
        : [...state.selectedSessionIds, sid];
      return { ...state, selectedSessionIds: next,
        textSessionIds: state.textSessionIds.filter((id) => next.includes(id)),
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false, dryRun: null };
    }

    case 'TOGGLE_TEXT_SESSION': {
      const sid = String(action.sessionId || '');
      if (!state.selectedSessionIds.includes(sid) || state.contentMode !== 'full_text') return state;
      const next = state.textSessionIds.includes(sid)
        ? state.textSessionIds.filter((id) => id !== sid) : [...state.textSessionIds, sid];
      return { ...state, textSessionIds: next, dryRun: null,
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false };
    }

    case 'SELECT_ALL_SESSIONS': {
      const sessions = Array.isArray(state.preview?.sessions) ? state.preview.sessions : [];
      return {
        ...state,
        selectedSessionIds: action.selected ? sessions.map((s) => s.session_id) : [],
        textSessionIds: action.selected ? state.textSessionIds : [],
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false, dryRun: null,
      };
    }

    case 'SELECT_ALL_TEXT_SESSIONS': {
      if (state.contentMode !== 'full_text') return state;
      return {
        ...state,
        textSessionIds: action.selected ? [...state.selectedSessionIds] : [],
        activeRequestId: state.activeRequestId + 1,
        loading: state.loading === 'preview' ? 'preview' : false,
        dryRun: null,
      };
    }

    case 'DRY_RUN_SUCCESS': {
      if (action.requestId !== undefined && action.requestId !== state.activeRequestId) {
        return state;
      }
      return {
        ...state,
        step: 'preview',
        loading: false,
        error: null,
        dryRun: action.dryRun,
      };
    }

    case 'RULES_LOADED': {
      const doc = action.rules || {};
      return {
        ...state,
        dryRun: null,
        rules: {
          ...state.rules,
          revision: String(doc.revision || 'empty'),
          defaultProfile: doc.default_profile === 'standard' ? 'standard' : 'strict',
          builtins: { ...state.rules.builtins, ...(doc.builtins || {}), secrets: true },
          keywords: Array.isArray(doc.keywords) ? doc.keywords : [],
          legacyRegexCount: Number(doc.legacy_regex_count || 0),
          dirty: false,
          saving: false,
          conflict: null,
        },
      };
    }

    case 'RULES_ADD_KEYWORD': {
      const term = String(action.term || '').trim();
      if (!term) return state;
      const kw = {
        id: action.id || `kw_${Date.now()}`,
        term,
        replacement: action.replacement ? String(action.replacement).trim() : undefined,
        case_sensitive: Boolean(action.case_sensitive),
        word_boundary: Boolean(action.word_boundary),
        enabled: true,
        note: String(action.note || '').trim(),
      };
      return {
        ...state,
        rules: {
          ...state.rules,
          keywords: [...state.rules.keywords, kw],
          dirty: true,
        },
      };
    }

    case 'RULES_REMOVE_KEYWORD': {
      return {
        ...state,
        rules: {
          ...state.rules,
          keywords: state.rules.keywords.filter((k) => k.id !== action.id),
          dirty: true,
        },
      };
    }

    case 'RULES_TOGGLE_BUILTIN': {
      const key = String(action.key || '');
      if (!key || key === 'secrets') return state; // L1 密钥脱敏不可关闭
      return {
        ...state,
        rules: {
          ...state.rules,
          builtins: {
            ...state.rules.builtins,
            [key]: !state.rules.builtins[key],
          },
          dirty: true,
        },
      };
    }

    case 'RULES_SAVE_CONFLICT': {
      return {
        ...state,
        rules: {
          ...state.rules,
          saving: false,
          conflict: {
            expectedRevision: action.expectedRevision,
            currentRevision: action.currentRevision,
            message: String(action.message || '脱敏规则已被其他客户端更新'),
          },
        },
      };
    }

    case 'RULES_TEST_RESULT': {
      return {
        ...state,
        rules: {
          ...state.rules,
          testResult: action.result || null,
        },
      };
    }

    default:
      return state;
  }
}

export function buildExportPayload(state) {
  const payload = {
    from: state.filters.from || null,
    to: state.filters.to || null,
    timezone: state.filters.timezone || 'UTC',
    include_archived: Boolean(state.filters.includeArchived),
    include_subagents: Boolean(state.filters.includeSubagents),
    content_mode: state.contentMode,
    include_cost: state.includeCost === true,
    include_sections: Array.isArray(state.includeSections)
      ? [...state.includeSections]
      : ['model', 'harness', 'user', 'rsi'],
    redact_profile: state.redactProfile,
    adhoc_keywords: [...state.adhocKeywords],
  };
  if (state.filters.workspace) {
    payload.workspaces = [state.filters.workspace];
  }
  if (state.filters.model) {
    payload.models = [state.filters.model];
  }
  if (state.filters.archetype && state.filters.archetype !== 'all') {
    payload.archetypes = [state.filters.archetype];
  }
  if (state.preview !== null) {
    const candidates = Array.isArray(state.preview.sessions) ? state.preview.sessions : [];
    const selected = new Set(state.selectedSessionIds);
    // Compact, explicit all-selection of the frozen preview so even very large
    // selections do not require transmitting thousands of duplicate IDs.
    if (candidates.length > 0 && selected.size === candidates.length &&
        candidates.every((row) => selected.has(row.session_id))) {
      payload.select_all = true;
    } else {
      payload.session_ids = [...state.selectedSessionIds];
    }
    payload.previewId = state.preview.previewId;
    if (state.contentMode === "full_text") {
      const text = new Set(state.textSessionIds);
      if (selected.size > 0 && text.size === selected.size && [...selected].every((id) => text.has(id))) {
        payload.text_select_all = true;
      } else {
        payload.text_session_ids = [...state.textSessionIds];
      }
    }
  }
  return payload;
}

export function buildSaveRulesPayload(state, operationId) {
  return {
    expectedRevision: state.rules.revision,
    operationId,
    default_profile: state.rules.defaultProfile,
    builtins: { ...state.rules.builtins, secrets: true },
    keywords: state.rules.keywords.map((kw) => ({
      id: kw.id,
      term: kw.term,
      ...(kw.replacement ? { replacement: kw.replacement } : {}),
      case_sensitive: Boolean(kw.case_sensitive),
      word_boundary: Boolean(kw.word_boundary),
      enabled: kw.enabled !== false,
      ...(kw.note ? { note: kw.note } : {}),
    })),
  };
}

/** Validated, stage-specific counters from the actual export worker. */
export function describeExportProgress(progress) {
  const phase = progress?.phase;
  const total = progress?.total;
  const processed = progress?.processed;
  if (!Number.isSafeInteger(total) || !Number.isSafeInteger(processed)
      || processed < 0 || total < 0 || processed > total) {
    return { text: "正在准备…", total: 0, processed: 0, determinate: false };
  }
  const suffix = total
    ? phase === "packaging"
      ? ` · 已压缩 ${processed}/${total} 个文件`
      : ` · 已完成 ${processed}/${total} 个会话${(phase === "scanning" || phase === "redacting") && processed < total ? `（第 ${processed + 1} 个处理中）` : ""}`
    : "";
  const labels = {
    starting: "正在准备…",
    scanning: "正在读取会话",
    redacting: "脱敏中",
    summarizing: "正在汇总审计统计",
    packaging: "正在压缩 ZIP",
    downloading: "正在下载 ZIP",
    committing: "正在保存导出档案",
    cancelling: "正在取消导出并清理暂存",
    reconnecting: "连接中断，正在重新连接导出任务",
  };
  const text = (labels[phase] || labels.starting) + suffix;
  return { text, total, processed, determinate: total > 0 && (phase === "scanning" || phase === "redacting" || phase === "packaging") };
}
