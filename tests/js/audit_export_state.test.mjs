import test from 'node:test';
import assert from 'node:assert/strict';

import {
  auditExportReducer,
  buildExportPayload,
  buildSaveRulesPayload,
  createInitialAuditExportState,
  describeExportProgress,
} from '../../src/xsgent/web/static/js/audit_export_state.js';

test('defaults to stats_only and strict redaction and rejects none profile', () => {
  let state = createInitialAuditExportState('Asia/Shanghai');
  assert.equal(state.contentMode, 'stats_only');
  assert.equal(state.redactProfile, 'strict');
  assert.equal(state.filters.timezone, 'Asia/Shanghai');

  // Web reducer must never allow 'none'
  state = auditExportReducer(state, { type: 'SET_REDACT_PROFILE', profile: 'none' });
  assert.equal(state.redactProfile, 'strict');
});

test('two-stage preview drops stale responses and preserves selected sessions', () => {
  let state = createInitialAuditExportState('UTC');
  state = auditExportReducer(state, { type: 'PREVIEW_START', requestId: 1 });
  state = auditExportReducer(state, { type: 'PREVIEW_START', requestId: 2 });

  // Stale response for requestId 1 must be ignored
  state = auditExportReducer(state, {
    type: 'PREVIEW_SUCCESS',
    requestId: 1,
    preview: { sessions: [{ session_id: 'stale-1' }] },
  });
  assert.equal(state.preview, null);
  assert.equal(state.loading, 'preview');

  // Current response for requestId 2 applies
  state = auditExportReducer(state, {
    type: 'PREVIEW_SUCCESS',
    requestId: 2,
    preview: { sessions: [{ session_id: 's1' }, { session_id: 's2' }] },
  });
  assert.equal(state.step, 'select');
  assert.deepEqual(state.selectedSessionIds, []);

  state = auditExportReducer(state, { type: 'TOGGLE_SESSION', sessionId: 's2' });
  assert.deepEqual(state.selectedSessionIds, ['s2']);

  state = auditExportReducer(state, { type: 'ADD_ADHOC_KEYWORD', term: 'ProjectPhoenix' });
  const payload = buildExportPayload(state);
  assert.deepEqual(payload.session_ids, ['s2']);
  assert.deepEqual(payload.adhoc_keywords, ['ProjectPhoenix']);
  assert.equal(payload.content_mode, 'stats_only');
  assert.equal(payload.redact_profile, 'strict');
});

test('rules CAS state locks L1 secrets builtin and surfaces 409 conflict', () => {
  let state = createInitialAuditExportState('UTC');
  state = auditExportReducer(state, {
    type: 'RULES_LOADED',
    rules: {
      revision: 'rev-1',
      default_profile: 'strict',
      builtins: { secrets: false, ips: true },
      keywords: [{ id: 'kw_1', term: 'AcmeCorp', enabled: true }],
      legacy_regex_count: 1,
    },
  });
  // L1 secrets is always forced true
  assert.equal(state.rules.builtins.secrets, true);

  // Attempting to toggle secrets must be a no-op
  state = auditExportReducer(state, { type: 'RULES_TOGGLE_BUILTIN', key: 'secrets' });
  assert.equal(state.rules.builtins.secrets, true);
  assert.equal(state.rules.dirty, false);

  state = auditExportReducer(state, { type: 'RULES_ADD_KEYWORD', id: 'kw_2', term: 'InternalCode' });
  assert.equal(state.rules.dirty, true);
  const savePayload = buildSaveRulesPayload(state, 'op-123');
  assert.equal(savePayload.expectedRevision, 'rev-1');
  assert.equal(savePayload.operationId, 'op-123');
  assert.equal(savePayload.keywords.length, 2);

  state = auditExportReducer(state, {
    type: 'RULES_SAVE_CONFLICT',
    expectedRevision: 'rev-1',
    currentRevision: 'rev-2',
    message: 'conflict',
  });
  assert.equal(state.rules.conflict.currentRevision, 'rev-2');
});


test('cost sharing is opt-in and changing it invalidates an existing preflight', () => {
  let state = createInitialAuditExportState('UTC');
  assert.equal(buildExportPayload(state).include_cost, false);
  state = { ...state, dryRun: { planId: 'old' }, activeRequestId: 10 };
  state = auditExportReducer(state, { type: 'SET_INCLUDE_COST', value: true });
  assert.equal(buildExportPayload(state).include_cost, true);
  assert.equal(state.dryRun, null);
  state = auditExportReducer(state, { type: 'DRY_RUN_SUCCESS', requestId: 10,
    dryRun: { planId: 'stale' } });
  assert.equal(state.dryRun, null);
});


test('include_sections defaults to all four audit pillars and toggling invalidates preflight', () => {
  let state = createInitialAuditExportState('UTC');
  assert.deepEqual(buildExportPayload(state).include_sections, ['model', 'harness', 'user', 'rsi']);
  state = { ...state, dryRun: { planId: 'old' }, activeRequestId: 5 };
  state = auditExportReducer(state, { type: 'TOGGLE_SECTION', section: 'user' });
  assert.deepEqual(buildExportPayload(state).include_sections, ['model', 'harness', 'rsi']);
  assert.equal(state.dryRun, null);
  state = auditExportReducer(state, { type: 'TOGGLE_SECTION', section: 'user' });
  assert.deepEqual(buildExportPayload(state).include_sections, ['model', 'harness', 'user', 'rsi']);
});

test('refresh or new preflight cannot download the previous frozen plan', () => {
  let state = { ...createInitialAuditExportState('UTC'), dryRun: { planId: 'old' } };
  state = auditExportReducer(state, { type: 'PREVIEW_START', requestId: 1 });
  assert.equal(state.loading, 'preview');
  assert.equal(state.dryRun, null);
  state = { ...state, dryRun: { planId: 'another-old' } };
  state = auditExportReducer(state, { type: 'DRY_RUN_START', requestId: 2 });
  assert.equal(state.loading, 'dry_run');
  assert.equal(state.dryRun, null);
  state = auditExportReducer(state, { type: 'DRY_RUN_SUCCESS', requestId: 1, dryRun: { planId: 'late' } });
  assert.equal(state.dryRun, null);
});

test('toggling export options does not cancel an in-flight preview request', () => {
  let state = createInitialAuditExportState('Asia/Shanghai');
  state = auditExportReducer(state, { type: 'PREVIEW_START', requestId: 1 });
  assert.equal(state.loading, 'preview');

  state = auditExportReducer(state, { type: 'TOGGLE_SECTION', section: 'rsi' });
  state = auditExportReducer(state, { type: 'SET_INCLUDE_COST', value: true });
  state = auditExportReducer(state, { type: 'SET_REDACT_PROFILE', profile: 'standard' });
  assert.equal(state.loading, 'preview');

  state = auditExportReducer(state, {
    type: 'PREVIEW_SUCCESS',
    requestId: 1,
    preview: { sessions: [{ session_id: 's-live' }], skipped_count: 1, truncated: false },
  });
  assert.equal(state.loading, false);
  assert.equal(state.preview?.sessions?.length, 1);
  assert.equal(state.preview?.skipped_count, 1);
});

test('SELECT_ALL_TEXT_SESSIONS selects and clears text sessions only for selected sessions in full_text mode', () => {
  let state = createInitialAuditExportState('UTC');
  state = auditExportReducer(state, {
    type: 'PREVIEW_SUCCESS',
    requestId: 0,
    preview: { sessions: [{ session_id: 's1' }, { session_id: 's2' }, { session_id: 's3' }] },
  });
  state = auditExportReducer(state, { type: 'TOGGLE_SESSION', sessionId: 's1' });
  state = auditExportReducer(state, { type: 'TOGGLE_SESSION', sessionId: 's3' });

  // No-op when not in full_text mode
  state = auditExportReducer(state, { type: 'SELECT_ALL_TEXT_SESSIONS', selected: true });
  assert.deepEqual(state.textSessionIds, []);

  // Enabling full_text never auto-selects textSessionIds
  state = auditExportReducer(state, { type: 'SET_CONTENT_MODE', mode: 'full_text' });
  assert.deepEqual(state.textSessionIds, []);

  // Explicit select-all applies only to currently selected sessions
  state = auditExportReducer(state, { type: 'SELECT_ALL_TEXT_SESSIONS', selected: true });
  assert.deepEqual(state.textSessionIds, ['s1', 's3']);

  state = auditExportReducer(state, { type: 'SELECT_ALL_TEXT_SESSIONS', selected: false });
  assert.deepEqual(state.textSessionIds, []);
});

test('all-selection is compact and full text still requires an explicit selection', () => {
  let state = createInitialAuditExportState('UTC');
  const sessions = Array.from({ length: 205 }, (_, i) => ({ session_id: `s${i}` }));
  state = auditExportReducer(state, { type: 'PREVIEW_SUCCESS', requestId: 0,
    preview: { sessions, previewId: 'frozen' } });
  state = auditExportReducer(state, { type: 'SELECT_ALL_SESSIONS', selected: true });
  let payload = buildExportPayload(state);
  assert.equal(payload.select_all, true);
  assert.equal(payload.session_ids, undefined);
  state = auditExportReducer(state, { type: 'SET_CONTENT_MODE', mode: 'full_text' });
  payload = buildExportPayload(state);
  assert.deepEqual(payload.text_session_ids, []);
  assert.equal(payload.text_select_all, undefined);
  state = auditExportReducer(state, { type: 'SELECT_ALL_TEXT_SESSIONS', selected: true });
  payload = buildExportPayload(state);
  assert.equal(payload.text_select_all, true);
  assert.equal(payload.text_session_ids, undefined);
});

test('progress gives the actual processed count and never fabricates a percentage', () => {
  assert.deepEqual(describeExportProgress({ phase: 'redacting', processed: 37, total: 179 }),
    { text: '脱敏中 · 已完成 37/179 个会话（第 38 个处理中）', processed: 37, total: 179, determinate: true });
  assert.deepEqual(describeExportProgress({ phase: 'packaging', processed: 179, total: 205 }),
    { text: '正在压缩 ZIP · 已压缩 179/205 个文件', processed: 179, total: 205, determinate: true });
  assert.equal(describeExportProgress({ phase: 'redacting', processed: 180, total: 179 }).determinate, false);
});

test('execution trace is explicitly opt-in and invalidates preflight', () => {
  let state = createInitialAuditExportState('UTC');
  assert.ok(!buildExportPayload(state).include_sections.includes('execution_trace'));
  state = { ...state, dryRun: { planId: 'old' } };
  state = auditExportReducer(state, { type: 'TOGGLE_SECTION', section: 'execution_trace' });
  assert.ok(buildExportPayload(state).include_sections.includes('execution_trace'));
  assert.equal(state.dryRun, null);
  state = auditExportReducer(state, { type: 'TOGGLE_SECTION', section: 'execution_trace' });
  assert.ok(!buildExportPayload(state).include_sections.includes('execution_trace'));
});
