"""Web 线协议单一契约源：请求/响应模型、事件模型与操作路由（Phase 4 / C5）。

所有 op 的参数与事件都在这里以 Pydantic v2 模型声明；``Hub.handle`` 统一校验、分派与序列化，
``scripts/gen_web_protocol_dts.py`` 从同一份模型生成零构建前端的 ``protocol.d.ts``。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypeAlias

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
)

# ---- 请求基类 -----------------------------------------------------------------


class OpRequest(BaseModel):
    """统一请求基类：camelCase 线协议别名可写，snake_case 字段名也兼容。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class SessionOpRequest(OpRequest):
    """会话相关请求：统一携带可选的 ``session``。"""

    session: str = ""


# ---- 请求模型 -----------------------------------------------


class HelloRequest(SessionOpRequest):
    pass


class SessionsListRequest(SessionOpRequest):
    pass


class SessionOpenRequest(SessionOpRequest):
    known_version: int | None = Field(default=None, alias="knownVersion")
    leave: str = ""


class SessionPrefetchRequest(SessionOpRequest):
    known_version: int | None = Field(default=None, alias="knownVersion")


class SessionCloseRequest(SessionOpRequest):
    pass


class SessionNewRequest(SessionOpRequest):
    cwd: str = ""
    leave: str = ""


class SessionRenameRequest(SessionOpRequest):
    title: str = ""


class SessionArchiveRequest(SessionOpRequest):
    archived: bool = True


class SessionDeleteRequest(SessionOpRequest):
    confirmed: StrictBool


class SessionPinRequest(SessionOpRequest):
    pinned: bool = True


class SessionsReorderPinnedRequest(SessionOpRequest):
    order: list[str]

    @field_validator("order", mode="before")
    @classmethod
    def _validate_order(cls, value: Any) -> Any:
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ValueError("无效的置顶会话顺序")
        return value


class SessionForkRequest(SessionOpRequest):
    item: str = ""
    leave: str = ""


class SessionFeedbackRequest(SessionOpRequest):
    item: str = ""
    rating: str = ""


class SessionSuggestRequest(SessionOpRequest):
    session: str = ""
    scope: str = "session"
    enabled: StrictBool | None = None


class PanelsSaveRequest(SessionOpRequest):
    open: StrictBool
    layout: dict[str, Any]


class InputRequest(SessionOpRequest):
    text: str = ""
    attachments: list[dict[str, Any]] | None = None
    request_id: str | None = Field(default=None, alias="requestId")
    mode: str = "stage"
    choice_meta: dict[str, Any] | None = Field(default=None, alias="choiceMeta")


class StagedInjectRequest(SessionOpRequest):
    id: str = ""


class StagedTakeRequest(SessionOpRequest):
    id: str = ""


class StagedTakeAllRequest(SessionOpRequest):
    pass


class StagedRemoveRequest(SessionOpRequest):
    id: str = ""


class InterruptRequest(SessionOpRequest):
    pass


class QueueResumeRequest(SessionOpRequest):
    pass


class QueueClearRequest(SessionOpRequest):
    pass


class PermissionCycleRequest(SessionOpRequest):
    pass


class PermissionUpdateRequest(SessionOpRequest):
    action: Literal[
        "read-only",
        "workspace-write",
        "danger-full-access",
        "strict-on",
        "strict-off",
        "network-allow",
        "network-deny",
        "forget-all",
    ]
    expected_preset: str = Field(alias="expectedPreset")
    expected_label: str = Field(alias="expectedLabel")
    expected_strict: StrictBool = Field(alias="expectedStrict")
    expected_network: Literal["deny", "allow"] = Field(alias="expectedNetwork")


class CompleteRequest(SessionOpRequest):
    line: str = ""


class ItemQueryRequest(SessionOpRequest):
    item: str = ""
    child: str = ""


class ApproveRequest(SessionOpRequest):
    approval: str = ""
    outcome: str = ""


class AskRespondRequest(SessionOpRequest):
    ask: str = ""
    outcome: str = ""
    option: str = ""
    text: str = ""


class SessionTreeRequest(SessionOpRequest):
    pass


class SubagentRequest(SessionOpRequest):
    child: str = ""
    seen: str = ""


class WorktreeRequest(SessionOpRequest):
    action: str = "list"
    worktree_id: str = Field(default="", alias="worktreeId")
    all: bool = False
    stat_only: bool = Field(default=False, alias="statOnly")
    max_bytes: int = Field(default=12000, alias="maxBytes")
    check_only: bool = Field(default=False, alias="checkOnly")
    cleanup: bool = False
    force: bool = False
    keep_branch: bool = Field(default=False, alias="keepBranch")
    dry_run: bool = Field(default=False, alias="dryRun")


class WorktreeTreeRequest(SessionOpRequest):
    include_all: bool = Field(default=False, alias="includeAll")
    main_limit: int = Field(default=20, alias="mainLimit")
    branch_limit: int = Field(default=50, alias="branchLimit")


class BranchTakeoverRequest(SessionOpRequest):
    handoff_id: str = Field(default="", alias="handoffId")
    worktree_id: str = Field(default="", alias="worktreeId")
    child_id: str = Field(default="", alias="childId")
    precheck_only: bool = Field(default=False, alias="precheckOnly")
    explicit_budget_ms: int | None = Field(default=None, alias="explicitBudgetMs")


class WorkspacesCollapseRequest(SessionOpRequest):
    workspace: str = ""
    collapsed: bool = False


class WorkspacesReorderRequest(SessionOpRequest):
    order: list[str]

    @field_validator("order", mode="before")
    @classmethod
    def _validate_order(cls, value: Any) -> Any:
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ValueError("无效的工作区顺序")
        return value


class WorkspacesHideRequest(SessionOpRequest):
    workspace: str = ""
    hidden: bool = True


class FoldersRequest(SessionOpRequest):
    path: str = ""


class FoldersCreateRequest(SessionOpRequest):
    parent: str = ""
    name: str = ""


class FilesListRequest(SessionOpRequest):
    path: str = ""


class FilesReadRequest(SessionOpRequest):
    path: str = ""


class FilesWriteRequest(SessionOpRequest):
    path: str = ""
    text: str = ""
    stamp: str = ""


class FilesSearchRequest(SessionOpRequest):
    query: str = ""
    path: str = ""
    text: bool = False


class FilesLocateRequest(SessionOpRequest):
    paths: list[Any]


class FilesInspectRequest(SessionOpRequest):
    path: str = ""


class GitStatusRequest(SessionOpRequest):
    staged: bool = False


class GitLogRequest(SessionOpRequest):
    scope: str = ""
    limit: int | None = None


class GitDiffRequest(SessionOpRequest):
    commit: str = ""
    staged: bool = False
    path: str = ""


class SettingsGetRequest(SessionOpRequest):
    operation_id: str | None = Field(default=None, alias="operationId")


class SettingsModelsRequest(SessionOpRequest):
    base_url: str = Field(default="", alias="baseUrl")
    api_key: str = Field(default="", alias="apiKey")
    proxy: str = ""


class ProvidersModelsRequest(SessionOpRequest):
    provider: dict[str, Any]


class SourceTestRequest(OpRequest):
    """Explicitly confirmed one-shot probe, bound to the settings snapshot."""

    draft: dict[str, Any]
    confirmed: StrictBool
    expected_revision: str = Field(alias="expectedRevision", min_length=1, max_length=256)


class SpeechTestRequest(SourceTestRequest):
    """测试未保存的语音来源草稿（connect 建连关闭，sample 发送短样音）。"""

    mode: Literal["connect", "sample"] = "connect"


class SearchTestRequest(SourceTestRequest):
    """测试未保存的搜索来源草稿（单条公开查询）。"""


class ProvidersTestRequest(SessionOpRequest):
    provider: dict[str, Any]
    model: str = ""


class SettingsSaveRequest(OpRequest):
    """设置页整表提交：过渡期忽略设置页回传但后端不消费的只读展示字段。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    session: str = ""
    model: str = ""
    base_url: str = Field(default="", alias="baseUrl")
    api_key: str = Field(default="", alias="apiKey")
    api_key_name: str = Field(default="", alias="apiKeyName")
    proxy: str = ""
    judge_model: str = Field(default="", alias="judgeModel")
    user_name: str = Field(default="", alias="userName")
    agent_name: str = Field(default="", alias="agentName")
    suggest_next: Any = Field(default=False, alias="suggestNext")
    suggest_count: Any = Field(default=None, alias="suggestCount")
    experts: Any = Field(default_factory=list)
    hooks: Any = Field(default_factory=list)
    keys: Any = None
    disabled_skills: Any = Field(default_factory=list, alias="disabledSkills")
    soul: str = ""
    user_profile: str = Field(default="", alias="userProfile")
    api: str | None = None
    reasoning_effort: str | None = Field(default=None, alias="reasoningEffort")
    reasoning_off_value: str | None = Field(default=None, alias="reasoningOffValue")
    aux_models: Any = Field(default=None, alias="auxModels")
    additional_dirs: Any = Field(default=None, alias="additionalDirs")
    providers: Any = None
    subagent_model: str | None = Field(default=None, alias="subagentModel")
    subagent_reasoning_effort: str | None = Field(default=None, alias="subagentReasoningEffort")
    subagent_timeout_seconds: Any = Field(default=None, alias="subagentTimeoutSeconds")
    max_subagent_depth: Any = Field(default=None, alias="maxSubagentDepth")
    max_active_subagents: Any = Field(default=None, alias="maxActiveSubagents")
    subagent_inherit_mcp: Any = Field(default=None, alias="subagentInheritMcp")
    web_search: Any = Field(default=None, alias="webSearch")
    speech_sources: Any = Field(default=None, alias="speechSources")
    search_sources: Any = Field(default=None, alias="searchSources")
    model_context_profiles: Any = Field(default=None, alias="modelContextProfiles")
    orchestration_preset: Any = Field(default=None, alias="orchestrationPreset")
    privacy_proxy: Any = Field(default=None, alias="privacyProxy")
    web_network: Any = Field(default=None, alias="webNetwork")
    expected_revision: str | None = Field(default=None, alias="expectedRevision")
    settings_revision: str | None = Field(default=None, alias="settingsRevision")
    operation_id: str | None = Field(default=None, alias="operationId")


class ServerRestartRequest(SessionOpRequest):
    """触发 Web 服务优雅重启。"""

    pass


class AvatarSetRequest(SessionOpRequest):
    role: str = ""
    data_url: str = Field(default="", alias="dataUrl")


class AvatarClearRequest(SessionOpRequest):
    role: str = ""


class IdentityLoadRequest(SessionOpRequest):
    pass


class IdentitySaveRequest(SessionOpRequest):
    expected_revision: str | None = Field(default=None, alias="expectedRevision")
    operation_id: str | None = Field(default=None, alias="operationId")
    user_name: str | None = Field(default=None, alias="userName")
    agent_name: str | None = Field(default=None, alias="agentName")
    user_profile: str | None = Field(default=None, alias="userProfile")
    soul: str | None = None


class RemoteConnectRequest(SessionOpRequest):
    host: str = ""
    user: str = ""
    password: str = ""
    port: str = ""
    path: str = ""
    platform: str = ""
    leave: str = ""


class RemoteBrowseRequest(SessionOpRequest):
    path: str = ""


class RemoteChooseRequest(SessionOpRequest):
    path: str = ""
    leave: str = ""


class RemoteCancelRequest(SessionOpRequest):
    pass


class RemoteOffRequest(SessionOpRequest):
    pass


class SshHostsRequest(SessionOpRequest):
    pass


class SchedulesListRequest(SessionOpRequest):
    pass


class SchedulesSaveRequest(SessionOpRequest):
    task: dict[str, Any]


class SchedulesToggleRequest(SessionOpRequest):
    id: str = ""
    enabled: bool | None = None


class SchedulesDeleteRequest(SessionOpRequest):
    id: str = ""


class SchedulesRunRequest(SessionOpRequest):
    id: str = ""


class MetricsRequest(SessionOpRequest):
    include_context: bool = Field(default=False, alias="includeContext")


class AuditContextDiffRequest(SessionOpRequest):
    kind: str = "prompt"
    from_hash: str = Field(default="", alias="fromHash")
    to_hash: str = Field(default="", alias="toHash")


class UsageOverviewRequest(SessionOpRequest):
    workspace: str = ""
    current_workspace: str = Field(default="", alias="currentWorkspace")
    include_archived: StrictBool = Field(default=True, alias="includeArchived")
    days: StrictInt | Literal[""] | None = None


class UpdateStatusRequest(SessionOpRequest):
    pass


class UpdateCheckRequest(SessionOpRequest):
    channel: str = "stable"
    proxy_url: str = Field(default="", alias="proxyUrl")


class UpdateInstallRequest(SessionOpRequest):
    target_tag: str = Field(alias="targetTag")
    expected_revision: StrictInt = Field(alias="expectedRevision")
    operation_id: str = Field(alias="operationId")
    channel: str = "stable"
    proxy_url: str = Field(default="", alias="proxyUrl")


class UpdateCancelRequest(SessionOpRequest):
    expected_revision: StrictInt = Field(alias="expectedRevision")
    operation_id: str = Field(default="", alias="operationId")


class UpdateRollbackRequest(SessionOpRequest):
    expected_revision: StrictInt = Field(alias="expectedRevision")
    operation_id: str = Field(alias="operationId")


class UpdateSwitchRequest(SessionOpRequest):
    target_dir: str = Field(alias="targetDir")
    expected_revision: StrictInt = Field(alias="expectedRevision")
    operation_id: str = Field(alias="operationId")
    allow_incompatible: StrictBool = Field(default=False, alias="allowIncompatible")


class UpdateDevBranchesRequest(SessionOpRequest):
    proxy_url: str = Field(default="", alias="proxyUrl")
    source: str = "github_api"


class UpdateDevCheckRequest(SessionOpRequest):
    branch: str = "master"
    proxy_url: str = Field(default="", alias="proxyUrl")
    source: str = "github_api"


class UpdateDevInstallRequest(SessionOpRequest):
    target_sha: str = Field(alias="targetSha")
    expected_revision: StrictInt = Field(alias="expectedRevision")
    operation_id: str = Field(alias="operationId")
    branch: str = ""
    allow_unverified_dev: StrictBool = Field(default=False, alias="allowUnverifiedDev")
    proxy_url: str = Field(default="", alias="proxyUrl")


class UpdateGitSyncRequest(SessionOpRequest):
    branch: str = "master"
    run_uv_sync: StrictBool = Field(default=True, alias="runUvSync")
    allow_unverified_dev: StrictBool = Field(default=False, alias="allowUnverifiedDev")
    proxy_url: str = Field(default="", alias="proxyUrl")


# ---- 响应模型 ----------------------------------------------------------------


class OpResponse(BaseModel):
    """开放扩展的响应基类；序列化保留显式 null 与空列表（仅省略未设置字段）。"""

    model_config = ConfigDict(populate_by_name=True, extra="allow")


class AvatarsResponse(OpResponse):
    avatars: dict[str, str | None]


class PermissionUpdateResponse(OpResponse):
    removed: int = 0


class OkResponse(OpResponse):
    ok: bool = True


class FolderEntryResponse(OpResponse):
    name: str
    path: str
    folder: bool


class FoldersResponse(OpResponse):
    path: str
    parent: str
    folders: list[str]
    sep: str
    drives: list[str]


class FolderCreateResponse(OpResponse):
    path: str


class FilesListResponse(OpResponse):
    path: str
    entries: list[FolderEntryResponse]


class FilesSearchHitResponse(OpResponse):
    path: str
    kind: str
    folder: bool


class FilesSearchResponse(OpResponse):
    results: list[FilesSearchHitResponse]
    problem: str


class FilesReadResponse(OpResponse):
    path: str
    stamp: str
    size: int
    truncated: bool
    editable: bool
    kind: str | None = None
    text: str | None = None
    archive: dict[str, Any] | None = None
    libreoffice: bool | None = None


class GitChangeResponse(OpResponse):
    path: str
    status: str


class GitStatusResponse(OpResponse):
    branch: str
    changes: list[GitChangeResponse]


class GitDiffResponse(OpResponse):
    text: str
    truncated: bool


class ProvidersModelsResponse(OpResponse):
    models: list[str]


class SourceTestResponse(OpResponse):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    kind: str
    mode: str
    target_host: str = Field(alias="targetHost")
    billed: bool
    message: str
    error_kind: str = Field(default="", alias="errorKind")
    query: str = ""
    title: str = ""
    domain: str = ""
    empty_result: bool = Field(default=False, alias="emptyResult")


class IdentityPayloadResponse(OpResponse):
    settings_revision: str = Field(alias="settingsRevision")
    user_name: str = Field(alias="userName")
    agent_name: str = Field(alias="agentName")
    user_profile: str = Field(alias="userProfile")
    soul: str
    user_env: str | None = Field(alias="userEnv")
    agent_env: str | None = Field(alias="agentEnv")
    max_chars: int = Field(alias="maxChars")


class WorkspacesStateResponse(OpResponse):
    known: list[Any]
    hidden: list[str]


class SessionTreeEvent(OpResponse):
    id: str
    kind: Literal["turn", "spawn", "decision", "end", "join", "answer", "resume", "apply", "signal"]
    branch: str
    title: str
    parent: str = ""
    child_id: str = Field(default="", alias="childId")
    turn: int = 0
    step: int = 0
    status: str = ""
    model: str = ""
    context: str = ""
    worktree: str = ""
    worktree_origin: str = Field(default="", alias="worktreeOrigin")
    model_label: str = Field(default="", alias="modelLabel")
    run: int = 0
    duration_ms: int = Field(default=0, alias="durationMs")
    attempts: int = 0
    method: str = ""
    summaries: list[str] = Field(default_factory=list)
    summary: str = ""
    sources: list[str] = Field(default_factory=list)
    batch: str = ""


class SessionTreeResponse(OpResponse):
    events: list[SessionTreeEvent]


class WorktreeResponse(OpResponse):
    ok: bool
    action: str
    data: Any


class WorktreeTreeCommitResponse(OpResponse):
    sha: str
    short: str
    subject: str
    ts: int
    is_merge: bool = Field(alias="isMerge")


class WorktreeTreeMainResponse(OpResponse):
    ref: str
    head: str
    detached: bool
    commits: list[WorktreeTreeCommitResponse]


class WorktreeTreeBranchResponse(OpResponse):
    worktree_id: str = Field(alias="worktreeId")
    branch: str
    state: str
    base_commit: str = Field(alias="baseCommit")
    head_commit: str | None = Field(alias="headCommit")
    base_source: str = Field(alias="baseSource")
    base_is_synthetic: bool = Field(alias="baseIsSynthetic")
    fork_point: str | None = Field(alias="forkPoint")
    fork_in_window: bool = Field(alias="forkInWindow")
    dirty: bool
    dirty_files: list[str] = Field(alias="dirtyFiles")
    commits_unavailable: bool = Field(alias="commitsUnavailable")
    omitted_commits: int = Field(alias="omittedCommits")
    commits: list[WorktreeTreeCommitResponse]
    session_id: str | None = Field(alias="sessionId")
    in_current_session: bool = Field(alias="inCurrentSession")
    child_id: str | None = Field(alias="childId")
    task_id: str | None = Field(alias="taskId")
    label: str
    write_scopes: list[str] = Field(alias="writeScopes")
    applied_main_head: str | None = Field(alias="appliedMainHead")
    applied_main_head_inferred: bool = Field(alias="appliedMainHeadInferred")
    applied_checkpoint: dict[str, Any] | None = Field(alias="appliedCheckpoint")
    changed_files: int = Field(alias="changedFiles")
    lines_added: int = Field(alias="linesAdded")
    lines_deleted: int = Field(alias="linesDeleted")
    overlaps: bool
    dirty_overlaps: list[str] = Field(alias="dirtyOverlaps")
    sibling_overlaps: list[str] = Field(alias="siblingOverlaps")
    composition_check: dict[str, Any] | None = Field(default=None, alias="compositionCheck")
    created_at: str = Field(alias="createdAt")


class WorktreeTreeResponse(OpResponse):
    available: bool
    reason: str | None = None
    message: str | None = None
    main: WorktreeTreeMainResponse | None = None
    hidden_count: int = Field(default=0, alias="hiddenCount")
    prune_candidates: int = Field(default=0, alias="pruneCandidates")
    branches: list[WorktreeTreeBranchResponse] = Field(default_factory=list)


class FeedbackResponse(OpResponse):
    item: str
    rating: str


class SessionPinResponse(RootModel[list[str]]):
    pass


class SessionsReorderPinnedResponse(RootModel[list[str]]):
    pass


class WorkspacesReorderResponse(RootModel[list[str]]):
    pass


class SshHostsResponse(RootModel[list[str]]):
    pass


class SettingsModelsResponse(RootModel[list[str]]):
    pass


class ServerRestartResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    restarting: bool = True
    running_sessions: int = Field(default=0, alias="runningSessions")


class SettingsSaveResponse(OpResponse):
    keys: dict[str, str]
    settings_revision: str = Field(alias="settingsRevision")
    operation_id: str | None = Field(default=None, alias="operationId")
    deduplicated: bool = False


class SessionsListResponse(RootModel[list[dict[str, Any]]]):
    pass


class SchedulesResponse(RootModel[list[dict[str, Any]]]):
    pass


class CompleteResponse(RootModel[list[dict[str, str]]]):
    pass


# ---- 服务端推送事件模型 --------------------------------------------------------


class EventBase(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    type: Any = ""
    session: str | None = None
    rev: int | None = None


class ItemEvent(EventBase):
    type: Literal["item"] = "item"
    item: dict[str, Any]


class DeltaEvent(EventBase):
    type: Literal["delta"] = "delta"
    id: str
    text: str


class StateEvent(EventBase):
    type: Literal["status"] = "status"
    status: dict[str, Any]


StatusEvent: TypeAlias = StateEvent  # noqa: UP040


class MetaEvent(EventBase):
    type: Literal["meta"] = "meta"
    meta: dict[str, Any]


class MetricsEvent(EventBase):
    type: Literal["metrics"] = "metrics"
    metrics: dict[str, Any]


class SwitchEvent(EventBase):
    type: Literal["switch"] = "switch"
    from_session: str | None = Field(default=None, alias="from")
    snapshot: dict[str, Any]


class ToastEvent(EventBase):
    type: Literal["toast"] = "toast"
    text: str
    level: str = "info"


class SessionsEvent(EventBase):
    type: Literal["sessions"] = "sessions"


class WorkspacesEvent(EventBase):
    type: Literal["workspaces"] = "workspaces"
    known: list[Any]
    hidden: list[str]


class WorkspaceOrderEvent(EventBase):
    type: Literal["workspaceOrder"] = "workspaceOrder"
    order: list[str]


class PinnedSessionsEvent(EventBase):
    type: Literal["pinnedSessions"] = "pinnedSessions"
    pinned: list[str]


class AvatarsEvent(EventBase):
    type: Literal["avatars"] = "avatars"
    avatars: dict[str, str | None]


class IdentityEvent(EventBase):
    type: Literal["identity"] = "identity"
    user_name: str = Field(alias="userName")
    agent_name: str = Field(alias="agentName")


class KeysEvent(EventBase):
    type: Literal["keys"] = "keys"
    keys: dict[str, str]


class ApprovalEvent(EventBase):
    type: Literal["approval"] = "approval"
    approval: dict[str, Any]


class ApprovalDoneEvent(EventBase):
    type: Literal["approval.done"] = "approval.done"
    id: str


class AskEvent(EventBase):
    type: Literal["ask"] = "ask"
    ask: dict[str, Any]


class AskDoneEvent(EventBase):
    type: Literal["ask.done"] = "ask.done"
    id: str


class SubagentsEvent(EventBase):
    type: Literal["subagents"] = "subagents"
    rows: list[dict[str, Any]]


class TaskStatusEvent(EventBase):
    type: Literal["taskStatus"] = "taskStatus"
    tasks: dict[str, Any]


class ClosedEvent(EventBase):
    type: Literal["closed"] = "closed"
    text: str
    deleted: bool = False


class ProgressEvent(EventBase):
    type: Literal["progress"] = "progress"
    text: str


class SchedulesEvent(EventBase):
    type: Literal["schedules"] = "schedules"
    rows: list[dict[str, Any]]


class WorktreesEvent(EventBase):
    type: Literal["worktrees"] = "worktrees"
    action: str = ""
    rows: list[Any] = Field(default_factory=list)


class PrivacyEvent(EventBase):
    type: Literal[
        "privacy/status",
        "privacy/request_checked",
        "privacy/request_sent",
        "privacy/request_blocked",
        "privacy/tool_restored",
        "privacy/tool_blocked",
        "privacy/scope_reset",
    ] = "privacy/status"
    enabled: bool | None = None
    request_id: str | None = None
    attempt_id: str | None = None
    call_id: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    total_hits: int | None = None
    secret_hits: int | None = None
    project_hits: int | None = None
    restored_count: int | None = None
    processing_ms: float | None = None
    scope_generation: int | None = None
    reason_code: str | None = None


EventUnion: TypeAlias = (  # noqa: UP040
    ItemEvent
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
    | PrivacyEvent
)

EventModel: TypeAlias = Annotated[EventUnion, Field(discriminator="type")]  # noqa: UP040
ServerEvent: TypeAlias = EventModel  # noqa: UP040

EVENT_MODELS: tuple[type[BaseModel], ...] = (
    ItemEvent,
    DeltaEvent,
    StateEvent,
    MetaEvent,
    MetricsEvent,
    SwitchEvent,
    ToastEvent,
    SessionsEvent,
    WorkspacesEvent,
    WorkspaceOrderEvent,
    PinnedSessionsEvent,
    AvatarsEvent,
    IdentityEvent,
    KeysEvent,
    ApprovalEvent,
    ApprovalDoneEvent,
    AskEvent,
    AskDoneEvent,
    SubagentsEvent,
    TaskStatusEvent,
    ClosedEvent,
    ProgressEvent,
    SchedulesEvent,
    WorktreesEvent,
    PrivacyEvent,
)


# ---- 操作注册表与路由 ---------------------------------------------------------


@dataclass(frozen=True)
class OpRegistration:
    name: str
    req_model: type[BaseModel]
    resp_model: type[BaseModel] | None
    handler: Callable[[Any, Any, Any], Awaitable[Any]]


class OpRouter:
    """声明式操作注册表：ops/*.py 在导入时注册，Hub.handle 统一分派。"""

    def __init__(self) -> None:
        self.ops: dict[str, OpRegistration] = {}

    def register(
        self,
        name: str,
        req: type[BaseModel],
        resp: type[BaseModel] | None,
        handler: Callable[[Any, Any, Any], Awaitable[Any]],
    ) -> None:
        if name in self.ops:
            raise RuntimeError(f"重复注册操作：{name}")
        self.ops[name] = OpRegistration(name, req, resp, handler)

    def op(
        self,
        name: str,
        req: type[BaseModel],
        resp: type[BaseModel] | None = None,
    ) -> Callable[[Callable[[Any, Any, Any], Awaitable[Any]]], Callable[..., Any]]:
        def decorator(
            handler: Callable[[Any, Any, Any], Awaitable[Any]],
        ) -> Callable[..., Any]:
            self.register(name, req, resp, handler)
            return handler

        return decorator

    def get(self, name: str) -> OpRegistration | None:
        return self.ops.get(name)

    def names(self) -> list[str]:
        return list(self.ops)

    def __len__(self) -> int:
        return len(self.ops)


# ---- 校验与序列化辅助 ---------------------------------------------------------


_FIELD_MESSAGES = {
    "Field required": "缺少必填项",
    "Input should be a valid string": "必须是字符串",
    "Input should be a valid boolean": "必须是布尔值",
    "Input should be a valid integer": "必须是整数",
    "Input should be a valid list": "必须是列表",
    "Input should be a valid dictionary": "必须是对象",
    "String should have at least 1 character": "不能为空",
}


def format_validation_error(exc: ValidationError) -> str:
    """把 Pydantic 校验错误转成可读中文 HubError 文案（带字段路径）。"""
    parts: list[str] = []
    for item in exc.errors():
        loc = ".".join(str(part) for part in item.get("loc", ()) if part != "__root__")
        raw = str(item.get("msg") or "参数不合法")
        if raw.startswith("Value error, "):
            raw = raw.removeprefix("Value error, ")
        message = _FIELD_MESSAGES.get(raw, raw)
        parts.append(f"参数 {loc} 不合法：{message}" if loc else message)
    return "；".join(parts) or "参数不合法"


def wire_args(req: BaseModel) -> dict[str, Any]:
    """把校验后的请求模型转回兼容旧处理体的参数表（仅含显式提供的字段，别名与字段名都可查）。"""
    args: dict[str, Any] = {}
    model_type = type(req)
    for name in req.model_fields_set:
        value = getattr(req, name)
        field = model_type.model_fields[name]
        alias = field.serialization_alias or field.alias or name
        args[alias] = value
        args[name] = value
    return args


def dump_response(model: BaseModel) -> Any:
    """序列化响应模型：按别名输出，保留显式 null 与空列表（不 exclude_none）。"""
    if isinstance(model, RootModel):
        return model.model_dump(by_alias=True)
    return model.model_dump(by_alias=True, exclude_unset=True)
