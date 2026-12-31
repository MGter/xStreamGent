// 自动生成，请勿手动编辑；请运行 scripts/gen_web_protocol_dts.py 重新生成。
// 契约单一源：src/xsgent/web/protocol.py

export interface ApproveRequest {
  session?: string;
  approval?: string;
  outcome?: string;
}

export interface AskRespondRequest {
  session?: string;
  ask?: string;
  outcome?: string;
  option?: string;
  text?: string;
}

export interface AuditContextDiffRequest {
  session?: string;
  kind?: string;
  fromHash?: string;
  toHash?: string;
}

export interface AvatarClearRequest {
  session?: string;
  role?: string;
}

export interface AvatarSetRequest {
  session?: string;
  role?: string;
  dataUrl?: string;
}

export interface BranchTakeoverRequest {
  session?: string;
  handoffId?: string;
  worktreeId?: string;
  childId?: string;
  precheckOnly?: boolean;
  explicitBudgetMs?: number | null;
}

export interface CompleteRequest {
  session?: string;
  line?: string;
}

export interface FilesInspectRequest {
  session?: string;
  path?: string;
}

export interface FilesListRequest {
  session?: string;
  path?: string;
}

export interface FilesLocateRequest {
  session?: string;
  paths: unknown[];
}

export interface FilesReadRequest {
  session?: string;
  path?: string;
}

export interface FilesSearchRequest {
  session?: string;
  query?: string;
  path?: string;
  text?: boolean;
}

export interface FilesWriteRequest {
  session?: string;
  path?: string;
  text?: string;
  stamp?: string;
}

export interface FoldersCreateRequest {
  session?: string;
  parent?: string;
  name?: string;
}

export interface FoldersRequest {
  session?: string;
  path?: string;
}

export interface GitDiffRequest {
  session?: string;
  commit?: string;
  staged?: boolean;
  path?: string;
}

export interface GitLogRequest {
  session?: string;
  scope?: string;
  limit?: number | null;
}

export interface GitStatusRequest {
  session?: string;
  staged?: boolean;
}

export interface HelloRequest {
  session?: string;
}

export interface IdentityLoadRequest {
  session?: string;
}

export interface IdentitySaveRequest {
  session?: string;
  expectedRevision?: string | null;
  operationId?: string | null;
  userName?: string | null;
  agentName?: string | null;
  userProfile?: string | null;
  soul?: string | null;
}

export interface InputRequest {
  session?: string;
  text?: string;
  attachments?: Record<string, unknown>[] | null;
  requestId?: string | null;
  mode?: string;
  choiceMeta?: Record<string, unknown> | null;
}

export interface InterruptRequest {
  session?: string;
}

export interface ItemQueryRequest {
  session?: string;
  item?: string;
  child?: string;
}

export interface MetricsRequest {
  session?: string;
  includeContext?: boolean;
}

export interface PanelsSaveRequest {
  session?: string;
  open: boolean;
  layout: Record<string, unknown>;
}

export interface PermissionCycleRequest {
  session?: string;
}

export interface PermissionUpdateRequest {
  session?: string;
  action: "read-only" | "workspace-write" | "danger-full-access" | "strict-on" | "strict-off" | "network-allow" | "network-deny" | "forget-all";
  expectedPreset: string;
  expectedLabel: string;
  expectedStrict: boolean;
  expectedNetwork: "deny" | "allow";
}

export interface ProvidersModelsRequest {
  session?: string;
  provider: Record<string, unknown>;
}

export interface ProvidersTestRequest {
  session?: string;
  provider: Record<string, unknown>;
  model?: string;
}

export interface QueueClearRequest {
  session?: string;
}

export interface QueueResumeRequest {
  session?: string;
}

export interface RemoteBrowseRequest {
  session?: string;
  path?: string;
}

export interface RemoteCancelRequest {
  session?: string;
}

export interface RemoteChooseRequest {
  session?: string;
  path?: string;
  leave?: string;
}

export interface RemoteConnectRequest {
  session?: string;
  host?: string;
  user?: string;
  password?: string;
  port?: string;
  path?: string;
  platform?: string;
  leave?: string;
}

export interface RemoteOffRequest {
  session?: string;
}

export interface SchedulesDeleteRequest {
  session?: string;
  id?: string;
}

export interface SchedulesListRequest {
  session?: string;
}

export interface SchedulesRunRequest {
  session?: string;
  id?: string;
}

export interface SchedulesSaveRequest {
  session?: string;
  task: Record<string, unknown>;
}

export interface SchedulesToggleRequest {
  session?: string;
  id?: string;
  enabled?: boolean | null;
}

export interface SearchTestRequest {
  draft: Record<string, unknown>;
  confirmed: boolean;
  expectedRevision: string;
}

export interface ServerRestartRequest {
  session?: string;
}

export interface SessionArchiveRequest {
  session?: string;
  archived?: boolean;
}

export interface SessionCloseRequest {
  session?: string;
}

export interface SessionDeleteRequest {
  session?: string;
  confirmed: boolean;
}

export interface SessionFeedbackRequest {
  session?: string;
  item?: string;
  rating?: string;
}

export interface SessionForkRequest {
  session?: string;
  item?: string;
  leave?: string;
}

export interface SessionNewRequest {
  session?: string;
  cwd?: string;
  leave?: string;
}

export interface SessionOpenRequest {
  session?: string;
  knownVersion?: number | null;
  leave?: string;
}

export interface SessionPinRequest {
  session?: string;
  pinned?: boolean;
}

export interface SessionPrefetchRequest {
  session?: string;
  knownVersion?: number | null;
}

export interface SessionRenameRequest {
  session?: string;
  title?: string;
}

export interface SessionSuggestRequest {
  session?: string;
  scope?: string;
  enabled?: boolean | null;
}

export interface SessionTreeRequest {
  session?: string;
}

export interface SessionsListRequest {
  session?: string;
}

export interface SessionsReorderPinnedRequest {
  session?: string;
  order: string[];
}

export interface SettingsGetRequest {
  session?: string;
  operationId?: string | null;
}

export interface SettingsModelsRequest {
  session?: string;
  baseUrl?: string;
  apiKey?: string;
  proxy?: string;
}

export interface SettingsSaveRequest {
  session?: string;
  model?: string;
  baseUrl?: string;
  apiKey?: string;
  apiKeyName?: string;
  proxy?: string;
  judgeModel?: string;
  userName?: string;
  agentName?: string;
  suggestNext?: unknown;
  suggestCount?: unknown;
  experts?: unknown;
  hooks?: unknown;
  keys?: unknown;
  disabledSkills?: unknown;
  soul?: string;
  userProfile?: string;
  api?: string | null;
  reasoningEffort?: string | null;
  reasoningOffValue?: string | null;
  auxModels?: unknown;
  additionalDirs?: unknown;
  providers?: unknown;
  subagentModel?: string | null;
  subagentReasoningEffort?: string | null;
  subagentTimeoutSeconds?: unknown;
  maxSubagentDepth?: unknown;
  maxActiveSubagents?: unknown;
  subagentInheritMcp?: unknown;
  webSearch?: unknown;
  speechSources?: unknown;
  searchSources?: unknown;
  modelContextProfiles?: unknown;
  orchestrationPreset?: unknown;
  privacyProxy?: unknown;
  webNetwork?: unknown;
  expectedRevision?: string | null;
  settingsRevision?: string | null;
  operationId?: string | null;
}

export interface SpeechTestRequest {
  draft: Record<string, unknown>;
  confirmed: boolean;
  expectedRevision: string;
  mode?: "connect" | "sample";
}

export interface SshHostsRequest {
  session?: string;
}

export interface StagedInjectRequest {
  session?: string;
  id?: string;
}

export interface StagedRemoveRequest {
  session?: string;
  id?: string;
}

export interface StagedTakeAllRequest {
  session?: string;
}

export interface StagedTakeRequest {
  session?: string;
  id?: string;
}

export interface SubagentRequest {
  session?: string;
  child?: string;
  seen?: string;
}

export interface UpdateCancelRequest {
  session?: string;
  expectedRevision: number;
  operationId?: string;
}

export interface UpdateCheckRequest {
  session?: string;
  channel?: string;
  proxyUrl?: string;
}

export interface UpdateDevBranchesRequest {
  session?: string;
  proxyUrl?: string;
  source?: string;
}

export interface UpdateDevCheckRequest {
  session?: string;
  branch?: string;
  proxyUrl?: string;
  source?: string;
}

export interface UpdateDevInstallRequest {
  session?: string;
  targetSha: string;
  expectedRevision: number;
  operationId: string;
  branch?: string;
  allowUnverifiedDev?: boolean;
  proxyUrl?: string;
}

export interface UpdateGitSyncRequest {
  session?: string;
  branch?: string;
  runUvSync?: boolean;
  allowUnverifiedDev?: boolean;
  proxyUrl?: string;
}

export interface UpdateInstallRequest {
  session?: string;
  targetTag: string;
  expectedRevision: number;
  operationId: string;
  channel?: string;
  proxyUrl?: string;
}

export interface UpdateRollbackRequest {
  session?: string;
  expectedRevision: number;
  operationId: string;
}

export interface UpdateStatusRequest {
  session?: string;
}

export interface UpdateSwitchRequest {
  session?: string;
  targetDir: string;
  expectedRevision: number;
  operationId: string;
  allowIncompatible?: boolean;
}

export interface UsageOverviewRequest {
  session?: string;
  workspace?: string;
  currentWorkspace?: string;
  includeArchived?: boolean;
  days?: number | "" | null;
}

export interface WorkspacesCollapseRequest {
  session?: string;
  workspace?: string;
  collapsed?: boolean;
}

export interface WorkspacesHideRequest {
  session?: string;
  workspace?: string;
  hidden?: boolean;
}

export interface WorkspacesReorderRequest {
  session?: string;
  order: string[];
}

export interface WorktreeRequest {
  session?: string;
  action?: string;
  worktreeId?: string;
  all?: boolean;
  statOnly?: boolean;
  maxBytes?: number;
  checkOnly?: boolean;
  cleanup?: boolean;
  force?: boolean;
  keepBranch?: boolean;
  dryRun?: boolean;
}

export interface WorktreeTreeRequest {
  session?: string;
  includeAll?: boolean;
  mainLimit?: number;
  branchLimit?: number;
}

export interface AvatarsResponse {
  avatars: Record<string, string | null>;
}

export interface FeedbackResponse {
  item: string;
  rating: string;
}

export interface FilesListResponse {
  path: string;
  entries: { name: string; path: string; folder: boolean }[];
}

export interface FilesReadResponse {
  path: string;
  stamp: string;
  size: number;
  truncated: boolean;
  editable: boolean;
  kind?: string | null;
  text?: string | null;
  archive?: Record<string, unknown> | null;
  libreoffice?: boolean | null;
}

export interface FilesSearchResponse {
  results: { path: string; kind: string; folder: boolean }[];
  problem: string;
}

export interface FolderCreateResponse {
  path: string;
}

export interface FoldersResponse {
  path: string;
  parent: string;
  folders: string[];
  sep: string;
  drives: string[];
}

export interface GitDiffResponse {
  text: string;
  truncated: boolean;
}

export interface GitStatusResponse {
  branch: string;
  changes: { path: string; status: string }[];
}

export interface IdentityPayloadResponse {
  settingsRevision: string;
  userName: string;
  agentName: string;
  userProfile: string;
  soul: string;
  userEnv: string | null;
  agentEnv: string | null;
  maxChars: number;
}

export interface OkResponse {
  ok?: boolean;
}

export interface PermissionUpdateResponse {
  removed?: number;
}

export interface ProvidersModelsResponse {
  models: string[];
}

export interface ServerRestartResponse {
  restarting?: boolean;
  runningSessions?: number;
}

export interface SessionTreeResponse {
  events: { id: string; kind: "turn" | "spawn" | "decision" | "end" | "join" | "answer" | "resume" | "apply" | "signal"; branch: string; title: string; parent?: string; childId?: string; turn?: number; step?: number; status?: string; model?: string; context?: string; worktree?: string; worktreeOrigin?: string; modelLabel?: string; run?: number; durationMs?: number; attempts?: number; method?: string; summaries?: string[]; summary?: string; sources?: string[]; batch?: string }[];
}

export interface SettingsSaveResponse {
  keys: Record<string, string>;
  settingsRevision: string;
  operationId?: string | null;
  deduplicated?: boolean;
}

export interface SourceTestResponse {
  ok: boolean;
  kind: string;
  mode: string;
  targetHost: string;
  billed: boolean;
  message: string;
  errorKind?: string;
  query?: string;
  title?: string;
  domain?: string;
  emptyResult?: boolean;
}

export interface WorkspacesStateResponse {
  known: unknown[];
  hidden: string[];
}

export interface WorktreeResponse {
  ok: boolean;
  action: string;
  data: unknown;
}

export interface WorktreeTreeResponse {
  available: boolean;
  reason?: string | null;
  message?: string | null;
  main?: { ref: string; head: string; detached: boolean; commits: { sha: string; short: string; subject: string; ts: number; isMerge: boolean }[] } | null;
  hiddenCount?: number;
  pruneCandidates?: number;
  branches?: { worktreeId: string; branch: string; state: string; baseCommit: string; headCommit: string | null; baseSource: string; baseIsSynthetic: boolean; forkPoint: string | null; forkInWindow: boolean; dirty: boolean; dirtyFiles: string[]; commitsUnavailable: boolean; omittedCommits: number; commits: { sha: string; short: string; subject: string; ts: number; isMerge: boolean }[]; sessionId: string | null; inCurrentSession: boolean; childId: string | null; taskId: string | null; label: string; writeScopes: string[]; appliedMainHead: string | null; appliedMainHeadInferred: boolean; appliedCheckpoint: Record<string, unknown> | null; changedFiles: number; linesAdded: number; linesDeleted: number; overlaps: boolean; dirtyOverlaps: string[]; siblingOverlaps: string[]; compositionCheck?: Record<string, unknown> | null; createdAt: string }[];
}

export interface ItemEvent {
  type: "item";
  session?: string | null;
  rev?: number | null;
  item: Record<string, unknown>;
  [key: string]: unknown;
}

export interface DeltaEvent {
  type: "delta";
  session?: string | null;
  rev?: number | null;
  id: string;
  text: string;
  [key: string]: unknown;
}

export interface StateEvent {
  type: "status";
  session?: string | null;
  rev?: number | null;
  status: Record<string, unknown>;
  [key: string]: unknown;
}

export interface MetaEvent {
  type: "meta";
  session?: string | null;
  rev?: number | null;
  meta: Record<string, unknown>;
  [key: string]: unknown;
}

export interface MetricsEvent {
  type: "metrics";
  session?: string | null;
  rev?: number | null;
  metrics: Record<string, unknown>;
  [key: string]: unknown;
}

export interface SwitchEvent {
  type: "switch";
  session?: string | null;
  rev?: number | null;
  from?: string | null;
  snapshot: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ToastEvent {
  type: "toast";
  session?: string | null;
  rev?: number | null;
  text: string;
  level?: string;
  [key: string]: unknown;
}

export interface SessionsEvent {
  type: "sessions";
  session?: string | null;
  rev?: number | null;
  [key: string]: unknown;
}

export interface WorkspacesEvent {
  type: "workspaces";
  session?: string | null;
  rev?: number | null;
  known: unknown[];
  hidden: string[];
  [key: string]: unknown;
}

export interface WorkspaceOrderEvent {
  type: "workspaceOrder";
  session?: string | null;
  rev?: number | null;
  order: string[];
  [key: string]: unknown;
}

export interface PinnedSessionsEvent {
  type: "pinnedSessions";
  session?: string | null;
  rev?: number | null;
  pinned: string[];
  [key: string]: unknown;
}

export interface AvatarsEvent {
  type: "avatars";
  session?: string | null;
  rev?: number | null;
  avatars: Record<string, string | null>;
  [key: string]: unknown;
}

export interface IdentityEvent {
  type: "identity";
  session?: string | null;
  rev?: number | null;
  userName: string;
  agentName: string;
  [key: string]: unknown;
}

export interface KeysEvent {
  type: "keys";
  session?: string | null;
  rev?: number | null;
  keys: Record<string, string>;
  [key: string]: unknown;
}

export interface ApprovalEvent {
  type: "approval";
  session?: string | null;
  rev?: number | null;
  approval: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ApprovalDoneEvent {
  type: "approval.done";
  session?: string | null;
  rev?: number | null;
  id: string;
  [key: string]: unknown;
}

export interface AskEvent {
  type: "ask";
  session?: string | null;
  rev?: number | null;
  ask: Record<string, unknown>;
  [key: string]: unknown;
}

export interface AskDoneEvent {
  type: "ask.done";
  session?: string | null;
  rev?: number | null;
  id: string;
  [key: string]: unknown;
}

export interface SubagentsEvent {
  type: "subagents";
  session?: string | null;
  rev?: number | null;
  rows: Record<string, unknown>[];
  [key: string]: unknown;
}

export interface TaskStatusEvent {
  type: "taskStatus";
  session?: string | null;
  rev?: number | null;
  tasks: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ClosedEvent {
  type: "closed";
  session?: string | null;
  rev?: number | null;
  text: string;
  deleted?: boolean;
  [key: string]: unknown;
}

export interface ProgressEvent {
  type: "progress";
  session?: string | null;
  rev?: number | null;
  text: string;
  [key: string]: unknown;
}

export interface SchedulesEvent {
  type: "schedules";
  session?: string | null;
  rev?: number | null;
  rows: Record<string, unknown>[];
  [key: string]: unknown;
}

export interface WorktreesEvent {
  type: "worktrees";
  session?: string | null;
  rev?: number | null;
  action?: string;
  rows?: unknown[];
  [key: string]: unknown;
}

export interface PrivacyEvent {
  type: "privacy/status" | "privacy/request_checked" | "privacy/request_sent" | "privacy/request_blocked" | "privacy/tool_restored" | "privacy/tool_blocked" | "privacy/scope_reset";
  session?: string | null;
  rev?: number | null;
  enabled?: boolean | null;
  request_id?: string | null;
  attempt_id?: string | null;
  call_id?: string | null;
  counts?: Record<string, number>;
  total_hits?: number | null;
  secret_hits?: number | null;
  project_hits?: number | null;
  restored_count?: number | null;
  processing_ms?: number | null;
  scope_generation?: number | null;
  reason_code?: string | null;
  [key: string]: unknown;
}

export interface OpRequestMap {
  "approve": ApproveRequest;
  "ask.respond": AskRespondRequest;
  "audit.context_diff": AuditContextDiffRequest;
  "avatar.clear": AvatarClearRequest;
  "avatar.set": AvatarSetRequest;
  "branch.takeover": BranchTakeoverRequest;
  "complete": CompleteRequest;
  "files.inspect": FilesInspectRequest;
  "files.list": FilesListRequest;
  "files.locate": FilesLocateRequest;
  "files.read": FilesReadRequest;
  "files.search": FilesSearchRequest;
  "files.write": FilesWriteRequest;
  "folders": FoldersRequest;
  "folders.create": FoldersCreateRequest;
  "git.diff": GitDiffRequest;
  "git.log": GitLogRequest;
  "git.status": GitStatusRequest;
  "hello": HelloRequest;
  "identity.load": IdentityLoadRequest;
  "identity.save": IdentitySaveRequest;
  "input": InputRequest;
  "interrupt": InterruptRequest;
  "item": ItemQueryRequest;
  "metrics": MetricsRequest;
  "panels.save": PanelsSaveRequest;
  "permission.cycle": PermissionCycleRequest;
  "permission.update": PermissionUpdateRequest;
  "providers.models": ProvidersModelsRequest;
  "providers.test": ProvidersTestRequest;
  "queue.clear": QueueClearRequest;
  "queue.resume": QueueResumeRequest;
  "remote.browse": RemoteBrowseRequest;
  "remote.cancel": RemoteCancelRequest;
  "remote.choose": RemoteChooseRequest;
  "remote.connect": RemoteConnectRequest;
  "remote.off": RemoteOffRequest;
  "schedules.delete": SchedulesDeleteRequest;
  "schedules.list": SchedulesListRequest;
  "schedules.run": SchedulesRunRequest;
  "schedules.save": SchedulesSaveRequest;
  "schedules.toggle": SchedulesToggleRequest;
  "search.test": SearchTestRequest;
  "server.restart": ServerRestartRequest;
  "session.archive": SessionArchiveRequest;
  "session.close": SessionCloseRequest;
  "session.delete": SessionDeleteRequest;
  "session.feedback": SessionFeedbackRequest;
  "session.fork": SessionForkRequest;
  "session.new": SessionNewRequest;
  "session.open": SessionOpenRequest;
  "session.pin": SessionPinRequest;
  "session.prefetch": SessionPrefetchRequest;
  "session.rename": SessionRenameRequest;
  "session.suggest": SessionSuggestRequest;
  "session.tree": SessionTreeRequest;
  "sessions.list": SessionsListRequest;
  "sessions.reorder_pinned": SessionsReorderPinnedRequest;
  "settings.get": SettingsGetRequest;
  "settings.models": SettingsModelsRequest;
  "settings.save": SettingsSaveRequest;
  "speech.test": SpeechTestRequest;
  "ssh.hosts": SshHostsRequest;
  "staged.inject": StagedInjectRequest;
  "staged.remove": StagedRemoveRequest;
  "staged.take": StagedTakeRequest;
  "staged.take_all": StagedTakeAllRequest;
  "subagent": SubagentRequest;
  "update.cancel": UpdateCancelRequest;
  "update.check": UpdateCheckRequest;
  "update.dev_branches": UpdateDevBranchesRequest;
  "update.dev_check": UpdateDevCheckRequest;
  "update.dev_install": UpdateDevInstallRequest;
  "update.git_sync": UpdateGitSyncRequest;
  "update.install": UpdateInstallRequest;
  "update.rollback": UpdateRollbackRequest;
  "update.status": UpdateStatusRequest;
  "update.switch": UpdateSwitchRequest;
  "usage.overview": UsageOverviewRequest;
  "workspaces.collapse": WorkspacesCollapseRequest;
  "workspaces.hide": WorkspacesHideRequest;
  "workspaces.reorder": WorkspacesReorderRequest;
  "worktree": WorktreeRequest;
  "worktree.tree": WorktreeTreeRequest;
}

export interface OpResponseMap {
  "approve": unknown;
  "ask.respond": unknown;
  "audit.context_diff": unknown;
  "avatar.clear": AvatarsResponse;
  "avatar.set": AvatarsResponse;
  "branch.takeover": unknown;
  "complete": Record<string, string>[];
  "files.inspect": unknown;
  "files.list": FilesListResponse;
  "files.locate": unknown;
  "files.read": FilesReadResponse;
  "files.search": FilesSearchResponse;
  "files.write": FilesReadResponse;
  "folders": FoldersResponse;
  "folders.create": FolderCreateResponse;
  "git.diff": GitDiffResponse;
  "git.log": unknown;
  "git.status": GitStatusResponse;
  "hello": unknown;
  "identity.load": IdentityPayloadResponse;
  "identity.save": IdentityPayloadResponse;
  "input": unknown;
  "interrupt": unknown;
  "item": unknown;
  "metrics": unknown;
  "panels.save": OkResponse;
  "permission.cycle": unknown;
  "permission.update": PermissionUpdateResponse;
  "providers.models": ProvidersModelsResponse;
  "providers.test": unknown;
  "queue.clear": unknown;
  "queue.resume": unknown;
  "remote.browse": unknown;
  "remote.cancel": unknown;
  "remote.choose": unknown;
  "remote.connect": unknown;
  "remote.off": unknown;
  "schedules.delete": Record<string, unknown>[];
  "schedules.list": Record<string, unknown>[];
  "schedules.run": OkResponse;
  "schedules.save": Record<string, unknown>[];
  "schedules.toggle": Record<string, unknown>[];
  "search.test": SourceTestResponse;
  "server.restart": ServerRestartResponse;
  "session.archive": unknown;
  "session.close": unknown;
  "session.delete": OkResponse;
  "session.feedback": FeedbackResponse;
  "session.fork": unknown;
  "session.new": unknown;
  "session.open": unknown;
  "session.pin": string[];
  "session.prefetch": unknown;
  "session.rename": unknown;
  "session.suggest": unknown;
  "session.tree": SessionTreeResponse;
  "sessions.list": Record<string, unknown>[];
  "sessions.reorder_pinned": string[];
  "settings.get": unknown;
  "settings.models": string[];
  "settings.save": SettingsSaveResponse;
  "speech.test": SourceTestResponse;
  "ssh.hosts": string[];
  "staged.inject": unknown;
  "staged.remove": unknown;
  "staged.take": unknown;
  "staged.take_all": unknown;
  "subagent": unknown;
  "update.cancel": unknown;
  "update.check": unknown;
  "update.dev_branches": unknown;
  "update.dev_check": unknown;
  "update.dev_install": unknown;
  "update.git_sync": unknown;
  "update.install": unknown;
  "update.rollback": unknown;
  "update.status": unknown;
  "update.switch": unknown;
  "usage.overview": unknown;
  "workspaces.collapse": unknown;
  "workspaces.hide": WorkspacesStateResponse;
  "workspaces.reorder": string[];
  "worktree": WorktreeResponse;
  "worktree.tree": WorktreeTreeResponse;
}

export type ServerEvent =
  | ItemEvent
  | DeltaEvent
  | StateEvent
  | MetaEvent
  | MetricsEvent
  | SwitchEvent
  | ToastEvent
  | SessionsEvent
  | WorkspacesEvent
  | WorkspaceOrderEvent
  | PinnedSessionsEvent
  | AvatarsEvent
  | IdentityEvent
  | KeysEvent
  | ApprovalEvent
  | ApprovalDoneEvent
  | AskEvent
  | AskDoneEvent
  | SubagentsEvent
  | TaskStatusEvent
  | ClosedEvent
  | ProgressEvent
  | SchedulesEvent
  | WorktreesEvent
  | PrivacyEvent;
