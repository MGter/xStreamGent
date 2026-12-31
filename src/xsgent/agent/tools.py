"""工具注册表与内置工具。

模型不直接碰文件系统或 shell，而是返回“我想调用某个工具”的请求。
这里负责：
1. 描述工具有哪些参数（生成 JSON Schema 发给模型）；
2. 校验模型给的参数；
3. 真正执行工具，并把结果（或错误）变成文本回传给模型。

阶段 2 起，工具按逐调用策略（沙箱模式 + provider）执行：

- ``write_file`` 由路径 fence 约束，工作区内写入不再逐次审批；
- ``run_command`` 必须经过 provider 包装，没有可用后端时 fail-closed；
- 升权参数由 Agent 循环校验并审批，工具层只消费最终的策略。

跨平台说明：POSIX 用 ``bash -c`` 与进程组杀命令；Windows 用 ``cmd.exe /c`` 与
``taskkill /T`` 杀进程树，沙箱后端为受限令牌 + Low 完整性 + NTFS ACL + Job Object
（仅限制写，读与网络不隔离，enforcement 为 partial）。
"""

from __future__ import annotations

import asyncio  # 异步执行 shell 命令、等待超时
import contextlib  # contextlib.suppress：忽略指定的异常
import contextvars  # 跨 asyncio 任务传递单次工具遥测上下文，不破坏 execute 签名兼容
import difflib  # edit_file 返回变更片段
import hashlib  # 文件内容摘要核验（设计 0030 P0-2）
import json  # 解析外部工具（MCP）的原始 JSON 参数
import os  # 平台判断与发送进程组信号
import shlex  # 拆分命令段里的引号与参数
import stat
from collections.abc import Awaitable, Callable, Iterator, Sequence  # 处理函数的类型标注
from dataclasses import dataclass, replace
from pathlib import Path  # 文件路径
from typing import TYPE_CHECKING, Any, Literal  # 任意类型, Literal

from pydantic import BaseModel, Field, ValidationError, model_validator  # 参数校验

from xsgent.agent.file_state import FileRecord as FileRecord
from xsgent.agent.file_state import FileStateTracker as FileStateTracker
from xsgent.agent.permissions import SandboxMode  # 沙箱模式
from xsgent.agent.read_budget import READ_BUDGET_SOFT_CHARS, outline_for, paginate_read
from xsgent.agent.sandbox_linux import (  # 沙箱策略、provider 与失败分类
    ConfinedArgv,
    ConfinedFailure,
    SandboxExecutionPolicy,
    SandboxProvider,
    SandboxUnavailable,
    classify_failure,
    path_has_junction,
    require_strict_capabilities,
    validate_strict_mount_root,
    validated_additional_writable_roots,
    validated_granted_writable_roots,
)
from xsgent.agent.text_codec import (
    TextFileSpec,
    decode_text_bytes,
    detect_newline_profile,
    encode_text_bytes,
    normalize_write_content,
)
from xsgent.errors import ToolError as ToolError
from xsgent.status import classify_verify_level  # 复用已有验证命令分级
from xsgent.winconsole import hidden_window_kwargs

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    # ChatCompletionToolParam 是 OpenAI SDK 里 tools 参数每一项的类型
    from openai.types.chat import ChatCompletionToolParam

    from xsgent.agent.telemetry import ToolExecMeta
    from xsgent.agent.workspace import WorkspaceBackend
    from xsgent.config import WebSearchConfig

# 工具输出最多保留多少字符；超过就截断，避免上下文被撑爆
MAX_OUTPUT_CHARS = 20_000
# shell 命令的默认超时时间（秒）与单次调用允许的最大超时（秒）
COMMAND_TIMEOUT_SECONDS = 120.0
MAX_COMMAND_TIMEOUT_SECONDS = 600.0
# 升权理由的最大长度
MAX_JUSTIFICATION_CHARS = 500
# 是否运行在 Windows 上（决定 shell、进程终止与编码方式）
IS_WINDOWS = os.name == "nt"
# read_file 默认一次最多返回多少行
DEFAULT_READ_LIMIT = 2000
# read_file 单次返回的字符上限（比通用工具输出上限宽，2000 行普通代码能一次读完）
READ_OUTPUT_CHARS = 40_000
# read_file 单次返回的估算 token 上限（按正文估算，2000 行短代码可一次读完；中文宽表/长行自动分页）
READ_OUTPUT_MAX_TOKENS = 8_000
# read_file 单行最多保留多少字符（压缩后的 JS、长 JSON 行）
MAX_LINE_CHARS = 2000
# edit_file 结果里附带的 diff 最多多少行
MAX_EDIT_DIFF_LINES = 80

# Swarm 上下文标记：为 True 时明显的长验证命令自动转后台（主干在 loop.py 中设置与 reset）
SWARM_BACKGROUND: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "xsgent_swarm_background", default=False
)

# 隐私还原后的任意命令必须在实际启动边界再验证严格断网能力。
# 仅由可信的 Agent 运行时绑定，不在工具 JSON schema 中暴露。
REQUIRED_PRIVATE_NETWORK_ISOLATION: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "xsgent_required_private_network_isolation", default=False
)


def truncate_output(text: str) -> str:
    """把过长的输出截断，并注明原始长度。"""
    if len(text) <= MAX_OUTPUT_CHARS:  # 没超长就原样返回
        return text
    # 超长：保留前 MAX_OUTPUT_CHARS 个字符，再附上一句提示
    return text[:MAX_OUTPUT_CHARS] + f"\n...[输出过长，已截断；原始长度 {len(text)} 字符]"


def escalation_hint(mode: SandboxMode, *, tool_name: str) -> str:
    """告诉模型如何为这一次调用申请更宽的权限（优先目录授权，整档升权兜底）。"""
    if mode is SandboxMode.READ_ONLY:
        targets = (
            "workspace-write 或 danger-full-access"
            if tool_name in ("run_command", "ssh_exec")
            else "workspace-write"
        )
    else:
        targets = "danger-full-access"
    if tool_name == "ssh_exec":
        return (
            f"如需继续，可在本次调用中同时提供 sandbox_permissions（{targets}）"
            "与 justification，申请一次性升权。"
        )
    scope_tip = (
        '优先提供 writable_roots（如 ["tmp"] 或具体缓存目录）与 justification 申请单次目录写授权；'
        if tool_name == "run_command"
        else "优先提供 writable_roots（具体目标目录）与 justification 申请单次目录写授权；"
    )
    return (
        f"如需继续，{scope_tip}"
        f"确需更大范围时再提供 sandbox_permissions（{targets}）与 justification。"
    )


class ReadFileArgs(BaseModel):
    """读取工作目录内的文本文件（带行号，可分页）。"""

    path: str = Field(description="文件路径，相对工作目录；也可以写工作目录内的绝对路径")
    offset: int = Field(default=1, ge=1, description="从第几行开始读（1 起）；默认 1")
    limit: int = Field(
        default=DEFAULT_READ_LIMIT,
        ge=1,
        le=DEFAULT_READ_LIMIT,
        description=f"最多读多少行；默认 {DEFAULT_READ_LIMIT}",
    )
    column: int = Field(
        default=1,
        ge=1,
        description="长行续读的列偏移（1 起；仅分页续读时使用）",
    )


class WriteFileArgs(BaseModel):
    """创建或覆盖文件；可选地申请一次性升权。"""

    path: str = Field(description="文件路径，相对工作目录")
    content: str = Field(description="写入文件的完整内容（会覆盖原文件）")
    writable_roots: list[str] | None = Field(
        default=None,
        description=(
            "可选：申请本次调用额外可写的目录列表（最多 4 项，与 sandbox_permissions 互斥，"
            "必须与 justification 成对出现）。"
        ),
    )
    sandbox_permissions: SandboxMode | None = Field(
        default=None,
        description=(
            "仅当需要越过当前沙箱时提供：申请本次调用使用的更宽模式。"
            "必须与 justification 成对出现。"
        ),
    )
    justification: str | None = Field(
        default=None,
        description="申请升权的一句话理由，会展示给用户并写入审计日志。",
    )


class FileEdit(BaseModel):
    """一次精确字符串替换。"""

    old_string: str = Field(
        description=(
            "要被替换的原文，必须与文件内容逐字一致（含缩进与空白）；"
            "不要带上 read_file 输出的行号前缀。默认必须在文件里唯一。"
        )
    )
    new_string: str = Field(description="替换后的新文本，必须与 old_string 不同")
    replace_all: bool = Field(
        default=False, description="为 true 时替换所有匹配；默认 false 要求匹配唯一"
    )


class _EditTarget(BaseModel):
    path: str = Field(description="文件路径，相对工作目录")
    writable_roots: list[str] | None = Field(
        default=None,
        description=(
            "可选：申请本次调用额外可写的目录列表（最多 4 项，与 sandbox_permissions 互斥，"
            "必须与 justification 成对出现）。"
        ),
    )
    sandbox_permissions: SandboxMode | None = Field(
        default=None,
        description=(
            "仅当需要越过当前沙箱时提供：申请本次调用使用的更宽模式。"
            "必须与 justification 成对出现。"
        ),
    )
    justification: str | None = Field(
        default=None,
        description="申请升权的一句话理由，会展示给用户并写入审计日志。",
    )


class EditFileArgs(_EditTarget, FileEdit):
    """在已有文件里做精确字符串替换；可选地申请一次性升权。"""


class MultiEditArgs(_EditTarget):
    """对同一文件按顺序应用替换。"""

    edits: list[FileEdit] = Field(min_length=1, description="每项匹配上一项替换后的内容")


class RunCommandArgs(BaseModel):
    """在工作目录中执行一条 shell 命令（或直接传入 argv 跳过 shell 展开）；可选地申请一次性升权。"""

    command: str | None = Field(default=None, description="要执行的 shell 命令；与 argv 二选一")
    argv: list[str] | None = Field(
        default=None,
        description=(
            "直接以参数数组执行（跳过 shell 展开，经沙箱 confine 与 exec 启动）；"
            "与 command 二选一。"
        ),
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        le=MAX_COMMAND_TIMEOUT_SECONDS,
        description=(
            f"可选：本次命令超时时间（秒），上限 {int(MAX_COMMAND_TIMEOUT_SECONDS)} 秒；"
            "省略时使用默认超时（长构建/全量测试可按需调大，无需手写 timeout 包裹）。"
        ),
    )
    background: bool = Field(
        default=False,
        description=(
            "true 时在后台启动并立即返回 job id（开发服务器、长编译、不会自己结束的命令），"
            "之后用 command_output 读输出、command_kill 结束"
        ),
    )
    description: str | None = Field(
        default=None,
        description="可选：简短任务描述（如“开发服务器”“全量单测”），后台任务列表优先显示它。",
    )
    writable_roots: list[str] | None = Field(
        default=None,
        description=(
            '可选：申请本次调用额外可写的目录列表（最多 4 项，可用别名 "tmp" 表示会话私有临时目录；'
            "与 sandbox_permissions 互斥，必须与 justification 成对出现）。"
        ),
    )
    sandbox_permissions: SandboxMode | None = Field(
        default=None,
        description=(
            "仅当需要越过当前沙箱时提供：申请本次调用使用的更宽模式。"
            "必须与 justification 成对出现。"
        ),
    )
    justification: str | None = Field(
        default=None,
        description="申请升权的一句话理由，会展示给用户并写入审计日志。",
    )

    @model_validator(mode="after")
    def validate_command_source(self) -> RunCommandArgs:
        # 代理开/关都使用同一契约：审批的参数必须与真正执行的参数唯一对应。
        if (self.command is None) == (self.argv is None):
            raise ValueError("run_command 必须且只能提供 command 或 argv 中的一项")
        if self.argv is not None:
            if not self.argv or not self.argv[0].strip():
                raise ValueError("run_command argv 必须是非空参数数组且含程序名")
            if any("\0" in arg for arg in self.argv):
                raise ValueError("run_command argv 不允许 NUL 字符")
        elif self.command is None or not self.command.strip() or "\0" in self.command:
            raise ValueError("run_command command 必须是非空命令且不含 NUL 字符")
        return self

    @property
    def display_command(self) -> str:
        """仅供显示和输出分类；直接 argv 的权限判断不得依赖此 shell 表示。"""
        return self.command if self.command is not None else shlex.join(self.argv or [])


def validate_run_command_payload(arguments: str) -> RunCommandArgs:
    """在权限门控与执行器共用同一解析过程；拒绝重复 JSON 键和歧义参数。"""

    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("run_command 参数含重复 JSON 键")
            result[key] = value
        return result

    return RunCommandArgs.model_validate(
        json.loads(arguments or "{}", object_pairs_hook=unique_pairs)
    )


@dataclass(frozen=True)
class ToolContext:
    """工具执行时的环境：工作目录、逐调用策略与后端。"""

    root: Path  # 已经 resolve 过的工作目录绝对路径
    confine: bool = True  # True=只允许访问工作目录内；False=允许任意路径
    policy: SandboxExecutionPolicy | None = None
    readonly_roots: tuple[Path, ...] = ()  # 仅放行只读工具的附加根（如会话上传附件目录）
    provider: SandboxProvider | None = None
    files: FileStateTracker | None = None  # 读写状态跟踪；None 表示不检查
    read_budget_mode: str = "off"  # 设计 0030 P0-3：off / observe / enforce
    spill_dir: Path | None = None  # 长输出留底目录（会话目录）；None 用本进程临时目录
    telemetry: ToolExecMeta | None = None  # 单次工具执行的结构化元信息收集器（设计 0010）
    on_bg_job_exit: Callable[[Any], None] | None = None  # 后台命令退出时的遥测回调
    user_prompt: str | None = None  # 当前真实用户输入（仅 depth==0 真实用户回合注入）
    web_digest: Any | None = None  # web_digest Micro-Fork 运行时（LLM 客户端与记账回调）
    web_async: Any | None = None  # 异步网页任务回注运行时（WebAsyncContext）
    session_id: str | None = None  # 所属会话 ID（用于会话冻结时登记子进程 PID）

    def record_file(
        self,
        path: Path,
        *,
        ranges: list[tuple[int, int | None]] | None = None,
        partial: bool = False,
        text: str | None = None,
        source: str = "read_file",
        total_lines: int | None = None,
        stale: bool = False,
        edited: bool = False,
        merge_ranges: bool = False,
        digest: str | None = None,
        cached_text: str | None = None,
        cached_lines: list[str] | None = None,
        observed_version: tuple[int, int, int | None, int | None] | None = None,
    ) -> None:
        if self.files is not None:
            self.files.record(
                path,
                root=self.root,
                ranges=ranges,
                partial=partial,
                text=text,
                source=source,
                total_lines=total_lines,
                stale=stale,
                edited=edited,
                merge_ranges=merge_ranges,
                digest=digest,
                cached_text=cached_text,
                cached_lines=cached_lines,
                observed_version=observed_version,
            )

    def check_writable(self, path: Path, raw_path: str) -> None:
        if self.files is not None:
            try:
                self.files.check_writable(path, raw_path, root=self.root)
            except ToolError:
                if self.telemetry is not None:
                    self.telemetry.pre_mutation_failure = True
                raise

    def display_path(self, path: Path) -> Path:
        """工作区内显示相对路径，工作区外显示绝对路径。"""
        try:
            return path.relative_to(self.root)
        except ValueError:
            return path

    @property
    def effective_policy(self) -> SandboxExecutionPolicy:
        """没有显式策略时，按 confine 开关推导默认策略（兼容直接调用）。"""
        if self.policy is not None:
            return self.policy
        mode = SandboxMode.WORKSPACE_WRITE if self.confine else SandboxMode.DANGER_FULL_ACCESS
        return SandboxExecutionPolicy(mode=mode, workspace_root=self.root)

    def resolve_path(self, raw_path: str, *, for_write: bool = False) -> Path:
        """把用户/模型给的路径解析成绝对路径，必要时检查是否越界。"""
        candidate = Path(raw_path)  # 把字符串变成 Path 对象
        if not candidate.is_absolute():  # 相对路径：以工作目录为基准
            candidate = self.root / candidate  # “/” 拼接路径
        if self.confine:
            # 不在检查前折叠 .. 或 resolve，以免隐藏 junction 分量。
            try:
                if path_has_junction(candidate):
                    raise ToolError(f"路径包含不支持的目录联接（junction）：{raw_path}")
            except OSError as exc:
                raise ToolError(f"无法检查目录联接：{raw_path}") from exc
        resolved = candidate.resolve()  # 规范化路径：处理 ..、符号链接等
        if self.effective_policy.strict_isolation:
            try:
                validate_strict_mount_root(resolved, label="文件工具路径")
            except SandboxUnavailable as exc:
                raise ToolError(str(exc)) from exc
        if not self.confine:
            return resolved

        allowed = [self.root]
        policy = self.effective_policy
        try:
            granted = validated_granted_writable_roots(policy)
        except SandboxUnavailable as exc:
            raise ToolError(str(exc)) from exc
        allowed.extend(granted)
        if for_write:
            if policy.mode is SandboxMode.WORKSPACE_WRITE:
                try:
                    extra = validated_additional_writable_roots(policy)
                except SandboxUnavailable as exc:
                    raise ToolError(str(exc)) from exc
                allowed.extend(root.resolve() for root in extra)
        elif policy.additional_writable_roots:
            # 额外目录在只读模式下仍可读取（与既有行为一致），但同样要校验真实目录
            for raw_root in policy.additional_writable_roots:
                root = Path(os.path.abspath(raw_root))
                if root.is_symlink() or path_has_junction(root):
                    raise ToolError(f"额外的可写根不能是符号链接或目录联接：{raw_root}")
                if not root.exists():
                    raise ToolError(f"额外的可写根不存在：{raw_root}")
                if not root.is_dir():
                    raise ToolError(f"额外的可写根不是目录：{raw_root}")
                allowed.append(root.resolve())
        if not for_write and self.readonly_roots:
            for raw_root in self.readonly_roots:
                root = Path(os.path.abspath(raw_root))
                if (
                    root.is_symlink()
                    or path_has_junction(root)
                    or not root.exists()
                    or not root.is_dir()
                ):
                    continue
                allowed.append(root.resolve())
        if not any(resolved.is_relative_to(root) for root in allowed):
            raise ToolError(f"路径越界：{raw_path}，只能访问工作目录 {self.root} 内的文件")
        return resolved


# 工具处理函数的统一形状：接收校验后的参数和工具上下文，返回一段文本（异步）
ToolHandler = Callable[[Any, ToolContext], Awaitable[str]]


@dataclass(frozen=True)
class Tool:
    """一个工具的全部信息。

    内置工具用 Pydantic 模型（``args_model``）校验参数并生成 Schema；外部工具（MCP）
    没有 Pydantic 模型，``args_model`` 为 None，改用 ``parameters`` 里的原始 JSON
    Schema，处理函数收到解析后的参数字典，由外部服务器自己校验。
    """

    name: str  # 工具名，模型调用时用这个名字
    description: str  # 给模型看的说明：这个工具做什么
    args_model: type[BaseModel] | None  # Pydantic 模型；None 表示用 parameters
    handler: ToolHandler  # 真正干活儿的异步函数
    parameters: dict[str, Any] | None = None  # 原始 JSON Schema（args_model 为 None 时）
    source: str = "builtin"  # 来源：builtin 或 mcp:<服务器名>
    requires_approval: bool = False  # 非 danger 模式下每次调用前是否需要审批
    approval_reason: str | None = None  # 审批时展示的说明
    read_only: bool = False  # 只读、无副作用：同一回复里相邻的只读调用可以并发执行

    @property
    def capabilities(self) -> ToolCapabilities:
        """工具能力声明（设计 0028 §12 Phase 4）：评审/审批/验证路由消费。"""
        return ToolCapabilities(
            read_only=self.read_only,
            external_side_effect=self.source != "builtin",
            requires_approval=self.requires_approval,
            structured_output=False,
            long_running=self.name in _LONG_RUNNING_TOOLS,
        )

    def parameters_schema(self) -> dict[str, Any]:
        """发给模型的参数 JSON Schema。"""
        if self.args_model is not None:
            # model_json_schema() 会根据 Pydantic 模型自动生成参数说明
            return self.args_model.model_json_schema()
        if self.parameters is not None:
            return dict(self.parameters)
        return {"type": "object", "properties": {}}


# 可能长时间运行的工具（供能力模型/后台调度参考）
_LONG_RUNNING_TOOLS: frozenset[str] = frozenset(
    {"run_command", "ssh_exec", "branch_spawn", "branch_wait"}
)


@dataclass(frozen=True)
class ToolCapabilities:
    """工具能力模型：替代只看 ``read_only`` 的粗略判断（设计 0028 §12 Phase 4）。"""

    read_only: bool = False
    external_side_effect: bool = False
    requires_approval: bool = False
    structured_output: bool = False
    long_running: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "read_only": self.read_only,
            "external_side_effect": self.external_side_effect,
            "requires_approval": self.requires_approval,
            "structured_output": self.structured_output,
            "long_running": self.long_running,
        }


def shell_argv(command: str) -> list[str]:
    """把一条 shell 命令包装成当前平台 shell 的 argv。

    POSIX 用 ``bash -c``；Windows 用 ``%COMSPEC% /d /s /c``（默认 cmd.exe）。
    注意 Windows 上直接执行带复杂引号的命令时走 ``create_subprocess_shell``，
    这里返回的 argv 用于语义描述、沙箱包装和测试断言。
    """
    if IS_WINDOWS:
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command]
    return ["bash", "-c", command]


def _spawn_options() -> dict[str, Any]:
    """不同平台上创建独立进程组的参数。"""
    if IS_WINDOWS:
        # Windows 没有 POSIX 会话：用新进程组隔离 Ctrl+C，超时用 taskkill /T 杀整棵树；
        # CREATE_NO_WINDOW 避免 GUI 桌面端的命令子进程弹出控制台窗口。
        return hidden_window_kwargs(new_process_group=True)
    # POSIX：新会话让命令和它启动的子进程组成独立进程组，方便整组杀掉
    return {"start_new_session": True}


MAX_READ_FILE_BYTES = 16 * 1024 * 1024  # read_file 单文件确定性上限（16 MiB）
_READ_CHUNK_BYTES = 64 * 1024
MAX_SUBPROCESS_CAPTURE_BYTES = 4 * 1024 * 1024  # 单个子进程流在内存中的保留上限（4 MiB）
MAX_SUBPROCESS_TOTAL_OUTPUT_BYTES = 16 * 1024 * 1024  # 无限输出进程强制终止阈值（16 MiB）


def _read_regular_file_bytes(
    path: Path,
    *,
    display_path: str,
    max_bytes: int | None = None,
) -> tuple[bytes, str]:
    """安全流式读取普通文件原始字节与 SHA-256 摘要，拒绝特殊文件与超限大文件。"""
    limit_bytes = MAX_READ_FILE_BYTES if max_bytes is None else max_bytes
    try:
        st = path.stat()
    except FileNotFoundError as exc:
        raise ToolError(f"文件不存在：{display_path}") from exc
    except OSError as exc:
        raise ToolError(f"读取文件失败：{exc}") from exc
    if stat.S_ISDIR(st.st_mode):
        raise ToolError(f"目标是目录，不是文件：{display_path}")
    if not stat.S_ISREG(st.st_mode):
        raise ToolError(f"目标不是普通文件（拒绝读取管道/设备/套接字等特殊文件）：{display_path}")
    if st.st_size > limit_bytes:
        raise ToolError(
            f"文件过大（{st.st_size:,} 字节，超过 read_file 上限 {limit_bytes:,} 字节）："
            "请改用 grep 或命令分段定位。"
        )
    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    try:
        # O_NONBLOCK 防止 stat 与 open 之间被替换为 FIFO 后挂死。
        fd = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0),
        )
        with os.fdopen(fd, "rb") as stream:
            fst = os.fstat(stream.fileno())
            if stat.S_ISDIR(fst.st_mode):
                raise ToolError(f"目标是目录，不是文件：{display_path}")
            if not stat.S_ISREG(fst.st_mode):
                raise ToolError(
                    f"目标不是普通文件（拒绝读取管道/设备/套接字等特殊文件）：{display_path}"
                )
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit_bytes:
                    raise ToolError(
                        f"文件读取超过上限（>{limit_bytes:,} 字节）：请改用 grep 或命令分段定位。"
                    )
                hasher.update(chunk)
                chunks.append(chunk)
    except ToolError:
        raise
    except FileNotFoundError as exc:
        raise ToolError(f"文件不存在：{display_path}") from exc
    except IsADirectoryError as exc:
        raise ToolError(f"目标是目录，不是文件：{display_path}") from exc
    except OSError as exc:
        raise ToolError(f"读取文件失败：{exc}") from exc
    raw = b"".join(chunks)
    chunks.clear()
    return raw, hasher.hexdigest()


def _read_regular_file_spec(
    path: Path,
    *,
    display_path: str,
    max_bytes: int | None = None,
    normalize_newlines: bool = True,
) -> tuple[str, str, TextFileSpec, bytes]:
    """按 XP-03 严格解码普通文本文件，返回 ``(text, sha256, spec, raw_bytes)``。"""
    raw, digest = _read_regular_file_bytes(path, display_path=display_path, max_bytes=max_bytes)
    try:
        text, spec = decode_text_bytes(raw)
    except UnicodeDecodeError as exc:
        raise ToolError(f"文件不是可无损解码的文本（UTF-8 / BOM）：{display_path}") from exc
    if normalize_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, digest, spec, raw


def _read_regular_file_bounded(
    path: Path,
    *,
    display_path: str,
    max_bytes: int | None = None,
    normalize_newlines: bool = True,
) -> tuple[str, str]:
    """安全读取普通文本文件：拒绝 FIFO/设备/套接字等特殊文件，并按确定性字节上限流式读取。"""
    text, digest, _spec, _raw = _read_regular_file_spec(
        path,
        display_path=display_path,
        max_bytes=max_bytes,
        normalize_newlines=normalize_newlines,
    )
    return text, digest


async def read_process_streams_bounded(
    proc: asyncio.subprocess.Process,
    *,
    timeout: float | None,
    max_bytes: int = MAX_SUBPROCESS_CAPTURE_BYTES,
    hard_limit_bytes: int = MAX_SUBPROCESS_TOTAL_OUTPUT_BYTES,
) -> tuple[bytes, bytes, bool]:
    """流式有界读取子进程 stdout/stderr，防止无限输出耗尽内存；超硬上限时终止进程树。

    返回 ``(stdout_bytes, stderr_bytes, output_truncated)``。
    """
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    total_drained = 0
    truncated = False
    killed_for_flood = False

    async def _drain(stream: asyncio.StreamReader | None, target: bytearray) -> None:
        nonlocal total_drained, truncated, killed_for_flood
        if stream is None:
            return
        while True:
            chunk = await stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total_drained += len(chunk)
            remaining = max_bytes - len(target)
            if remaining > 0:
                target.extend(chunk[:remaining])
            if len(chunk) > max(remaining, 0):
                truncated = True
            if total_drained > hard_limit_bytes and not killed_for_flood:
                killed_for_flood = True
                truncated = True
                await _terminate_process_tree(proc)
                # 继续排空管道，避免 asyncio Process.wait 因缓冲区满而挂起。

    async def _collect() -> None:
        out_task = asyncio.create_task(_drain(proc.stdout, stdout_buf))
        err_task = asyncio.create_task(_drain(proc.stderr, stderr_buf))
        try:
            await asyncio.gather(out_task, err_task)
            await proc.wait()
        except BaseException:
            out_task.cancel()
            err_task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(out_task, err_task, return_exceptions=True)
            raise

    await asyncio.wait_for(_collect(), timeout=timeout)
    if killed_for_flood:
        note = (f"\n[输出超过上限 {hard_limit_bytes:,} 字节，进程已终止以保护内存]\n").encode()
        stderr_buf.extend(note)
    return bytes(stdout_buf), bytes(stderr_buf), truncated


async def _read_file(args: ReadFileArgs, context: ToolContext) -> str:
    """read_file 工具的实现：带行号、按 offset/limit/column 分页，并记录实际返回范围。"""
    path = context.resolve_path(args.path)  # 解析路径；confine 模式下做越界检查
    try:
        st_pre = path.stat()
    except FileNotFoundError as exc:
        raise ToolError(f"文件不存在：{args.path}") from exc
    except OSError as exc:
        raise ToolError(f"读取文件失败：{exc}") from exc
    if stat.S_ISDIR(st_pre.st_mode):  # Windows 对目录 open() 报 PermissionError，统一先按目录处理
        raise ToolError(f"目标是目录，不是文件：{args.path}")
    if not stat.S_ISREG(st_pre.st_mode):
        raise ToolError(f"目标不是普通文件（拒绝读取管道/设备/套接字等特殊文件）：{args.path}")
    budget_mode = context.read_budget_mode
    existing = context.files.lookup(path, root=context.root) if context.files is not None else None
    try:
        before_version = FileStateTracker._version(path)
        before = before_version[:2]
    except OSError:
        before_version = before = None
    cached = (
        context.files.get_cached_content(path, root=context.root, stamp=before)
        if context.files is not None and before is not None
        else None
    )
    if cached is not None:
        text, lines, content_digest = cached
        try:
            after_version = FileStateTracker._version(path)
        except OSError:
            after_version = None
    else:
        text, content_digest = _read_regular_file_bounded(path, display_path=args.path)
        try:
            after_version = FileStateTracker._version(path)
        except OSError:
            after_version = None
        lines = text.splitlines()
    after = after_version[:2] if after_version is not None else None
    stale_read = before_version is None or after_version is None or before_version != after_version
    if lines and args.offset > len(lines):
        raise ToolError(f"offset={args.offset} 超出文件总行数 {len(lines)}")
    if existing is not None and existing.partial and (args.offset > 1 or args.column > 1):
        changed = (
            existing.stale
            or before is None
            or after is None
            or before_version != existing.disk_version
            or after_version != existing.disk_version
        )
        if not changed and existing.digest is not None and content_digest is not None:
            changed = content_digest != existing.digest
        if changed:
            raise ToolError(
                "文件在分页之间发生变化（版本不一致），已拒绝拼接；请从 offset=1 重新读取。"
            )
    version = f"{after[0]}:{after[1]}" if after is not None else ""
    outline = ""
    next_col: int | None = None
    page_ref: str | None = None
    soft_limited = False
    if budget_mode == "off":
        result, total, end, truncated = _format_numbered_lines_meta(
            text, offset=args.offset, limit=args.limit, lines=lines
        )
        range_start = args.offset if total else 1
        range_end = end if end >= range_start else range_start
        partial = bool(truncated or range_start > 1 or end < total)
        next_line = end + 1 if end < total else None
        page_ref = f"offset={end + 1}" if end < total else None
        read_kind = "range" if args.offset > 1 or args.limit != DEFAULT_READ_LIMIT else "full"
    elif budget_mode == "enforce":
        show_outline = args.offset == 1 and args.column == 1 and args.limit == DEFAULT_READ_LIMIT
        if show_outline:
            outline = outline_for(path, text)
        soft_budget = READ_BUDGET_SOFT_CHARS - (len(outline) + 2 if outline else 0)
        page = paginate_read(
            lines,
            offset=args.offset,
            limit=args.limit,
            column=args.column,
            soft_chars=max(1000, soft_budget),
            max_line_chars=MAX_LINE_CHARS,
            hard_chars=READ_OUTPUT_CHARS,
            hard_tokens=READ_OUTPUT_MAX_TOKENS,
            version=version,
        )
        total = page.total_lines
        range_start, range_end = page.range_start, page.range_end
        if total == 0:
            range_start = range_end = 1
        partial = page.partial
        next_line, next_col = page.next_line, page.next_column
        page_ref = page.continuation_ref
        soft_limited = page.soft_limited
        truncated = page.truncated
        result = outline + "\n---\n" + page.text if (outline and page.truncated) else page.text
        if next_col is not None and next_col > 1:
            read_kind = "column"
        elif args.offset > 1 or args.column > 1 or args.limit != DEFAULT_READ_LIMIT:
            read_kind = "range"
        else:
            read_kind = "full"
    else:
        # observe：输出保持旧行为，并在截断时附带轻量符号导航引导使用 read_symbol
        result, total, end, truncated = _format_numbered_lines_meta(
            text, offset=args.offset, limit=args.limit, lines=lines
        )
        if truncated and args.offset == 1 and args.limit == DEFAULT_READ_LIMIT:
            outline_hint = outline_for(path, text)
            if outline_hint:
                result = (
                    result
                    + "\n\n[符号导航 · 建议改用 read_symbol 或 read_file(offset, limit) 精准读取]\n"
                    + outline_hint
                )
        range_start = args.offset if total else 1
        range_end = end if end >= range_start else range_start
        partial = bool(truncated or range_start > 1 or end < total)
        page = paginate_read(
            lines,
            offset=args.offset,
            limit=args.limit,
            column=args.column,
            soft_chars=READ_BUDGET_SOFT_CHARS,
            max_line_chars=MAX_LINE_CHARS,
            hard_chars=READ_OUTPUT_CHARS,
            hard_tokens=READ_OUTPUT_MAX_TOKENS,
            version=version,
        )
        next_line, next_col = page.next_line, page.next_column
        page_ref = page.continuation_ref
        soft_limited = page.soft_limited
        read_kind = "range" if args.offset > 1 or args.limit != DEFAULT_READ_LIMIT else "full"
    context.record_file(
        path,
        ranges=[(range_start, range_end)],
        partial=partial,
        text=None,
        total_lines=total,
        source="read_file",
        stale=stale_read,
        merge_ranges=(args.offset > 1 or args.column > 1),
        digest=content_digest,
        cached_text=text,
        cached_lines=lines,
        observed_version=before_version,
    )
    if context.telemetry is not None:
        from xsgent.agent.context import estimate_tokens

        context.telemetry.add_target_path(context.display_path(path).as_posix())
        context.telemetry.read_meta = {
            "file_version": version or None,
            "read_content_digest": content_digest if not stale_read else None,
            "range_start": range_start,
            "range_end": range_end,
            "total_lines": total,
            # legacy/observe 会截断长行；enforce 会给出列续读。均不得宣称整行完整。
            "complete_lines": (
                not stale_read
                and args.column == 1
                and next_col is None
                and "…[本行共 " not in result
                and "...[输出过长，已截断" not in result
            ),
            "delivered_chars": len(result),
            "sent_tokens_est": estimate_tokens(result),
            "truncated": bool(truncated),
            "continuation_ref": page_ref,
            "read_kind": read_kind,
            "next_line": next_line,
            "column_offset": args.column,
            "next_column": next_col,
            "soft_budget_chars": READ_BUDGET_SOFT_CHARS,
            "soft_limited": bool(soft_limited),
            "budget_mode": budget_mode,
            "outline_included": bool(outline and budget_mode == "enforce" and truncated),
        }
    return result


def _format_numbered_lines_meta(
    text: str,
    *,
    offset: int = 1,
    limit: int = DEFAULT_READ_LIMIT,
    lines: list[str] | None = None,
) -> tuple[str, int, int, bool]:
    """返回 (带行号文本, 总行数, 实际结束行, 是否截断)。"""
    from xsgent.agent.context import estimate_tokens

    if lines is None:
        lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return "（空文件）", 0, 0, False
    if offset > total:
        raise ToolError(f"offset={offset} 超出文件总行数 {total}")
    out: list[str] = []
    used = 0
    used_tokens = 0
    budget = max(READ_OUTPUT_CHARS - 200, 0)  # 给末尾的分页提示留出空间
    token_budget = max(READ_OUTPUT_MAX_TOKENS - 60, 0)  # 给末尾分页提示留出余量
    end = offset - 1
    truncated_line = False
    for number in range(offset, min(total, offset - 1 + limit) + 1):
        line = lines[number - 1]
        if len(line) > MAX_LINE_CHARS:
            truncated_line = True
            line = line[:MAX_LINE_CHARS] + f"…[本行共 {len(lines[number - 1])} 字符，已截断]"
        rendered = f"{number:>6}\t{line}"
        line_tokens = estimate_tokens(line)
        if out and (used + len(rendered) + 1 > budget or used_tokens + line_tokens > token_budget):
            break
        out.append(rendered)
        used += len(rendered) + 1
        used_tokens += line_tokens
        end = number
    result = "\n".join(out)
    if end < total:
        result += (
            f"\n...[文件共 {total} 行，本次显示第 {offset}-{end} 行；继续读取请传 offset={end + 1}]"
        )
    if len(result) > READ_OUTPUT_CHARS:  # 单行仍超长（或上限被调小）时兜底
        result = (
            result[:READ_OUTPUT_CHARS] + f"\n...[输出过长，已截断；原始长度 {len(result)} 字符]"
        )
        truncated_line = True
    return result, total, end, bool(end < total or truncated_line)


def format_numbered_lines(text: str, *, offset: int = 1, limit: int = DEFAULT_READ_LIMIT) -> str:
    """把文本按 ``cat -n`` 风格加行号，取 [offset, offset+limit) 行，受字符与估算 token 约束。"""
    return _format_numbered_lines_meta(text, offset=offset, limit=limit)[0]


def _resolve_write_target(context: ToolContext, raw_path: str, tool_name: str) -> Path:
    """解析写目标；越界时返回带 sandbox 标记与升权提示的错误。"""
    policy = context.effective_policy
    try:
        return context.resolve_path(raw_path, for_write=True)
    except ToolError as exc:
        if context.confine and policy.mode is not SandboxMode.DANGER_FULL_ACCESS:
            raise ToolError(
                f"[sandbox: file-write denied under {policy.mode.value} mode] {raw_path}。{exc}"
                + escalation_hint(policy.mode, tool_name=tool_name)
            ) from exc
        raise


def _atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    context: ToolContext,
    raw_path: str,
    expected_version: tuple[int, int, int, int] | None,
) -> None:
    """临时文件写入 + 提交前复核版本/摘要 + 原子替换，防止写前校验与落盘之间的外部竞态覆盖。"""
    import stat as _stat
    import tempfile as _tempfile

    existing_mode: int | None = None
    if expected_version is not None:
        with contextlib.suppress(OSError):
            existing_mode = _stat.S_IMODE(path.stat().st_mode)

    tmp_path: Path | None = None
    try:
        if context.resolve_path(raw_path, for_write=True) != path:
            raise ToolError(f"写入路径已变化：{raw_path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with _tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".xsgent.tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)

        # 提交前最后一次核对磁盘版本/摘要：若外部进程修改或新建了文件，中止并清理临时文件
        if context.resolve_path(raw_path, for_write=True) != path:
            raise ToolError(f"写入路径已变化：{raw_path}")
        if expected_version is not None:
            context.check_writable(path, raw_path)
            if not path.is_file() or FileStateTracker._version(path) != expected_version:
                if context.telemetry is not None:
                    context.telemetry.pre_mutation_failure = True
                raise ToolError(f"{raw_path} 在提交前被修改过，请重新 read_file。")
        elif path.exists() or path.is_symlink():
            raise ToolError(
                f"{raw_path} 在写入提交前被外部进程创建，已中止覆盖；请先 read_file 检查内容。"
            )

        if expected_version is None:
            # 同目录临时文件已经同步。只使用真正 no-clobber 的原子发布；
            # 不支持的文件系统直接失败，不暴露未写完的目标文件。
            try:
                if os.name == "nt":
                    os.rename(tmp_path, path)
                    tmp_path = None
                else:
                    os.link(tmp_path, path)
            except FileExistsError as exc:
                raise ToolError(
                    f"{raw_path} 在写入提交前被外部进程创建，已中止覆盖；请先 read_file 检查内容。"
                ) from exc
        else:
            # 覆盖已有文件：Windows 共享冲突（杀软/编辑器瞬时占用）有限重试，每次重验版本与路径
            import time as _time

            backoffs = (0.02, 0.05, 0.1)
            for attempt in range(len(backoffs) + 1):
                try:
                    os.replace(tmp_path, path)
                    tmp_path = None
                    break
                except PermissionError as exc:
                    winerr = getattr(exc, "winerror", None)
                    retryable = IS_WINDOWS and winerr in (32, 33)
                    if not retryable or attempt >= len(backoffs):
                        raise
                    _time.sleep(backoffs[attempt])
                    if context.resolve_path(raw_path, for_write=True) != path:
                        raise ToolError(f"写入路径已变化：{raw_path}") from exc
                    context.check_writable(path, raw_path)
                    if not path.is_file() or FileStateTracker._version(path) != expected_version:
                        if context.telemetry is not None:
                            context.telemetry.pre_mutation_failure = True
                        raise ToolError(f"{raw_path} 在提交前被修改过，请重新 read_file。") from exc
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(f"写入文件失败：{exc}") from exc
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


async def _write_file(args: WriteFileArgs, context: ToolContext) -> str:
    """write_file 工具的实现。"""
    policy = context.effective_policy
    # 先做路径 fence（解析 .. 与符号链接），再按沙箱模式判断
    path = _resolve_write_target(context, args.path, "write_file")
    if policy.mode is SandboxMode.READ_ONLY and not any(
        path.is_relative_to(root) for root in validated_granted_writable_roots(policy)
    ):
        raise ToolError(
            f"[sandbox: file-write denied under read-only mode] {args.path}。"
            + escalation_hint(policy.mode, tool_name="write_file")
        )
    if path.is_dir():
        raise ToolError(f"目标是目录，不是文件：{args.path}")
    shown = context.display_path(path)
    if context.telemetry is not None:
        context.telemetry.add_target_path(shown.as_posix())
    if path.exists() and not path.is_file():
        raise ToolError(f"目标不是普通文件：{args.path}")
    expected_version = FileStateTracker._version(path) if path.exists() else None
    context.check_writable(path, args.path)
    version_before = (
        f"{expected_version[0]}:{expected_version[1]}" if expected_version is not None else None
    )
    previous: str | None = None
    prev_text = ""
    existing_spec: TextFileSpec | None = None
    existing_raw: bytes | None = None
    if path.is_file():  # 覆盖已有文件：保留既有编码/BOM/换行，不可解码时拒绝静默覆盖
        prev_text, _prev_digest, existing_spec, existing_raw = _read_regular_file_spec(
            path, display_path=args.path, normalize_newlines=False
        )
        previous = prev_text.replace("\r\n", "\n").replace("\r", "\n")
    final_text, target_spec = normalize_write_content(args.content, existing_spec=existing_spec)
    if existing_spec is not None and existing_spec.newline == "mixed":
        if args.content.replace("\r\n", "\n").replace("\r", "\n") == previous:
            # read_file 展示为 LF；逻辑内容不变时仍保留原始混合换行。
            final_text = prev_text
        else:
            raise ToolError("文件使用混合换行，无法无损整体覆盖；请使用局部 edit_file。")
    try:
        payload = encode_text_bytes(final_text, target_spec)
    except UnicodeEncodeError as exc:
        raise ToolError(
            f"内容包含目标编码 {target_spec.encoding} 无法表示的字符：{args.path}"
        ) from exc
    changed = existing_raw is None or payload != existing_raw
    if changed:
        _atomic_write_bytes(
            path,
            payload,
            context=context,
            raw_path=args.path,
            expected_version=expected_version,
        )
    else:
        # 无变化不触碰磁盘，也不能把并发修改误报为成功。
        context.check_writable(path, args.path)
        if FileStateTracker._version(path) != expected_version:
            raise ToolError(f"{args.path} 在写入核验前被修改过，请重新 read_file。")
    if context.telemetry is not None and changed:
        context.telemetry.changed_paths.append(shown.as_posix())
    line_count = len(args.content.splitlines())
    context.record_file(
        path,
        ranges=[(1, line_count)],
        partial=False,
        text=final_text,
        source="write_file",
        total_lines=line_count,
        edited=changed,
    )
    if context.telemetry is not None:
        version_after: str | None = None
        with contextlib.suppress(OSError):
            st_after = path.stat()
            version_after = f"{st_after.st_mtime_ns}:{st_after.st_size}"
        context.telemetry.write_meta = {
            "precondition": "read_verified" if previous is not None else "new_file",
            "version_before": version_before,
            "version_after": version_after,
        }
    # 显示相对路径更短；danger 模式下文件可能在根目录之外，这时直接显示绝对路径
    from xsgent.agent.syntax_check import syntax_note

    if context.telemetry is not None:
        added, removed = _count_diff_lines(previous or "", args.content)
        context.telemetry.edit_lines_added = added
        context.telemetry.edit_lines_removed = removed
    note = syntax_note(path, args.content)
    if context.telemetry is not None and note:
        context.telemetry.syntax_error_detected = True
    if previous is None:
        return f"已写入 {shown}（{len(args.content)} 字符）" + note
    if previous == args.content:
        return f"已写入 {shown}（{len(args.content)} 字符，内容与原文件相同）" + note
    diff = _edit_diff(previous, args.content, shown.as_posix())
    return f"已写入 {shown}（{len(args.content)} 字符，覆盖原文件）\n{diff}" + note


def _count_diff_lines(old_text: str, new_text: str) -> tuple[int, int]:
    """按行 diff 精确统计增删行数（不受展示截断上限影响）。"""
    if old_text == new_text:
        return 0, 0
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines).get_opcodes():
        if tag in ("insert", "replace"):
            added += j2 - j1
        if tag in ("delete", "replace"):
            removed += i2 - i1
    return added, removed


def _edit_diff(old_text: str, new_text: str, shown: str) -> str:
    """生成带 3 行上下文的 unified diff；过长时截断。"""
    diff = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{shown}",
            tofile=f"b/{shown}",
            lineterm="",
            n=3,
        )
    )
    if len(diff) > MAX_EDIT_DIFF_LINES:
        omitted = len(diff) - MAX_EDIT_DIFF_LINES
        diff = [*diff[:MAX_EDIT_DIFF_LINES], f"...[diff 还有 {omitted} 行未显示]"]
    return "\n".join(diff)


def _fuzzy_near_match_snippet(text: str, old: str, *, context_lines: int = 4) -> str:
    """当 old_string 未命中时，用行级相似度定位最相近片段并附带行号，减少整文件重读。"""
    file_lines = text.splitlines()
    needle_lines = [ln.strip() for ln in old.splitlines() if ln.strip()]
    if not file_lines or not needle_lines:
        return ""
    anchor = needle_lines[0]
    best_idx = -1
    best_ratio = 0.0
    for idx, line in enumerate(file_lines):
        cand = line.strip()
        if not cand:
            continue
        ratio = difflib.SequenceMatcher(None, anchor, cand).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_idx = idx
    if best_idx < 0 or best_ratio < 0.55:
        return ""
    start = max(0, best_idx - context_lines)
    end = min(len(file_lines), best_idx + max(len(needle_lines), 1) + context_lines)
    excerpt = [f"{i + 1:>6}\t{file_lines[i][:240]}" for i in range(start, end)]
    return "\n最相近内容参考（带行号）：\n" + "\n".join(excerpt)


def _apply_edit(text: str, path: str, args: FileEdit) -> tuple[str, int]:
    if args.old_string == "":
        raise ToolError("old_string 不能为空；新建或整体重写文件请用 write_file")
    if args.old_string == args.new_string:
        raise ToolError("old_string 与 new_string 相同，没有需要修改的内容")
    old, new = args.old_string, args.new_string
    profile = detect_newline_profile(text)
    if profile in ("\r\n", "\n", "\r"):
        # 即使单行 old 已直接命中，插入多行 new 也遵守文件的既有换行。
        old = old.replace("\r\n", "\n").replace("\r", "\n").replace("\n", profile)
        new = new.replace("\r\n", "\n").replace("\r", "\n").replace("\n", profile)
    elif profile == "mixed" and any(ch in old or ch in new for ch in "\r\n"):
        raise ToolError("文件使用混合换行，跨行替换无法可靠映射；请改用单行局部修改。")
    if old == new:
        raise ToolError("old_string 与 new_string 在原文件换行风格下相同，没有需要修改的内容")
    count = text.count(old)
    if count == 0:
        near = _fuzzy_near_match_snippet(text, old)
        raise ToolError(
            f"在 {path} 里没有找到 old_string。请确认缩进、空白与文件完全一致"
            f"（read_file 输出的行号前缀不属于文件内容），必要时重新 read_file。{near}"
        )
    if count > 1 and not args.replace_all:
        line_nums: list[str] = []
        pos = 0
        while len(line_nums) < 8:
            found = text.find(old, pos)
            if found < 0:
                break
            line_nums.append(f"L{text.count(chr(10), 0, found) + 1}")
            pos = found + len(old)
        loc_hint = (
            f"（位置：{', '.join(line_nums)}{' 等' if count > len(line_nums) else ''}）"
            if line_nums
            else ""
        )
        raise ToolError(
            f"old_string 在 {path} 里匹配到 {count} 处{loc_hint}：加入更多上下文使其唯一，"
            "或设置 replace_all=true 全部替换。"
        )
    updated = text.replace(old, new) if args.replace_all else text.replace(old, new, 1)
    return updated, count


async def _edit_file(args: EditFileArgs | MultiEditArgs, context: ToolContext) -> str:
    """在内存中依次替换，全部成功后写一次并生成最终差异。"""
    multi = isinstance(args, MultiEditArgs)
    policy = context.effective_policy
    path = _resolve_write_target(context, args.path, "multi_edit" if multi else "edit_file")
    if policy.mode is SandboxMode.READ_ONLY and not any(
        path.is_relative_to(root) for root in validated_granted_writable_roots(policy)
    ):
        raise ToolError(
            f"[sandbox: file-write denied under read-only mode] {args.path}。"
            + escalation_hint(policy.mode, tool_name="multi_edit" if multi else "edit_file")
        )
    if path.is_dir():
        raise ToolError(f"目标是目录，不是文件：{args.path}")
    shown = context.display_path(path).as_posix()
    if context.telemetry is not None:
        context.telemetry.add_target_path(shown)
    if not path.exists():
        raise ToolError(f"文件不存在：{args.path}；新建文件请用 write_file")
    if path.exists() and not path.is_file():
        raise ToolError(f"目标不是普通文件：{args.path}")
    expected_version = FileStateTracker._version(path) if path.exists() else None
    context.check_writable(path, args.path)
    version_before = (
        f"{expected_version[0]}:{expected_version[1]}" if expected_version is not None else None
    )
    # 有界安全读取普通文件并保留原文件的编码、BOM 与 \r\n / \r 等换行风格
    text, _digest, file_spec, _raw = _read_regular_file_spec(
        path, display_path=args.path, normalize_newlines=False
    )

    updated = text
    replaced = 0
    edits = args.edits if isinstance(args, MultiEditArgs) else [args]
    for index, edit in enumerate(edits, 1):
        try:
            updated, count = _apply_edit(updated, args.path, edit)
        except ToolError as exc:
            if context.telemetry is not None:
                context.telemetry.pre_mutation_failure = True
            if multi:
                raise ToolError(f"第 {index} 项替换失败，未写入文件：{exc}") from exc
            raise
        replaced += count
    try:
        encoded = encode_text_bytes(updated, file_spec)
    except UnicodeEncodeError as exc:
        raise ToolError(
            f"替换结果包含原编码 {file_spec.encoding} 无法表示的字符：{args.path}"
        ) from exc
    changed = encoded != _raw
    if changed:
        _atomic_write_bytes(
            path,
            encoded,
            context=context,
            raw_path=args.path,
            expected_version=expected_version,
        )
    else:
        context.check_writable(path, args.path)
        if FileStateTracker._version(path) != expected_version:
            raise ToolError(f"{args.path} 在编辑核验前被修改过，请重新 read_file。")
    if context.telemetry is not None and changed:
        context.telemetry.changed_paths.append(Path(shown).as_posix())
    updated_lines = len(updated.splitlines())
    context.record_file(
        path,
        ranges=[(1, updated_lines)],
        partial=False,
        text=updated,
        source="multi_edit" if multi else "edit_file",
        total_lines=updated_lines,
        edited=changed,
    )
    if context.telemetry is not None:
        version_after: str | None = None
        with contextlib.suppress(OSError):
            st_after = path.stat()
            version_after = f"{st_after.st_mtime_ns}:{st_after.st_size}"
        context.telemetry.write_meta = {
            "precondition": "read_verified",
            "version_before": version_before,
            "version_after": version_after,
        }
    from xsgent.agent.syntax_check import syntax_note

    if context.telemetry is not None:
        added, removed = _count_diff_lines(text, updated)
        context.telemetry.edit_lines_added = added
        context.telemetry.edit_lines_removed = removed
    diff = _edit_diff(text, updated, shown)
    note = syntax_note(path, updated)
    if context.telemetry is not None and note:
        context.telemetry.syntax_error_detected = True
    return f"已编辑 {shown}（替换 {replaced} 处）\n{diff}" + note


def _windows_oem_encoding() -> str:
    """Windows 控制台程序（cmd 等）输出使用的 OEM 代码页，例如中文系统为 cp936。"""
    from xsgent.agent.text_codec import windows_oem_encoding

    return windows_oem_encoding()


def _decode(data: bytes | None) -> str:
    """把子进程输出解码成文本；委托 process_runtime 统一处理。"""
    from xsgent.agent.process_runtime import decode_process_output

    return decode_process_output(data, is_windows=IS_WINDOWS, oem_encoding_fn=_windows_oem_encoding)


def _combine_output(stdout: str, stderr: str) -> str:
    """合并标准输出和标准错误，保持各自原有顺序。"""
    if stdout and stderr and not stdout.endswith("\n"):
        return f"{stdout}\n{stderr}"
    return f"{stdout}{stderr}"


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    """超时后终止命令及其子进程；委托 process_runtime 统一处理。"""
    from xsgent.agent.process_runtime import terminate_process_tree

    await terminate_process_tree(proc, is_windows=IS_WINDOWS)


async def _spawn_command(
    command: str,
    exec_argv: list[str] | None,
    context: ToolContext,
) -> asyncio.subprocess.Process:
    """启动命令子进程。

    ``exec_argv`` 为 None 表示不经过沙箱直接执行原始命令：Windows 下走
    ``create_subprocess_shell`` 交给 cmd.exe，避免 ``list2cmdline`` 破坏命令里的引号；
    POSIX 及经过沙箱包装的命令仍用 ``create_subprocess_exec``。
    """
    common: dict[str, Any] = {
        "cwd": context.root,  # 子进程的当前目录 = 工作目录
        "stdin": asyncio.subprocess.DEVNULL,  # 不给子进程输入，防止它卡在等输入
        "stdout": asyncio.subprocess.PIPE,  # 捕获标准输出
        "stderr": asyncio.subprocess.PIPE,  # 单独捕获标准错误，用于失败分类
        **_spawn_options(),
    }
    from xsgent.agent.process_environment import build_launcher_env, build_target_env

    policy = context.effective_policy
    if exec_argv is not None and policy.strict_isolation and not IS_WINDOWS:
        # 严格模式下外层启动器用最小 launcher 环境，目标环境由 bwrap --clearenv 注入
        common["env"] = build_launcher_env(profile="launcher", is_windows=False)
    else:
        env_result = build_target_env(
            profile="model_exec",
            env_tmp_dir=policy.env_tmp_dir,
            strict_home=bool(policy.strict_isolation),
            private_home=policy.env_tmp_dir if policy.strict_isolation else None,
            is_windows=IS_WINDOWS,
        )
        common["env"] = env_result.env
    if exec_argv is None and IS_WINDOWS:
        return await asyncio.create_subprocess_shell(command, **common)
    argv = exec_argv if exec_argv is not None else shell_argv(command)
    return await asyncio.create_subprocess_exec(*argv, **common)


def _restore_windows_labels(context: ToolContext) -> None:
    """helper 被超时强杀后，父进程尽力把 Windows 可写根与单次授权目录的 Low 标签恢复为 Medium。"""
    policy = context.effective_policy
    if policy.mode is SandboxMode.DANGER_FULL_ACCESS:
        return
    try:
        from xsgent.agent.sandbox_windows_exec import restore_labels
    except ImportError:
        return
    roots: list[Path] = []
    if policy.mode is SandboxMode.WORKSPACE_WRITE:
        roots.append(policy.workspace_root.resolve())
        with contextlib.suppress(SandboxUnavailable):
            roots.extend(validated_additional_writable_roots(policy))
    with contextlib.suppress(SandboxUnavailable):
        for granted in validated_granted_writable_roots(policy):
            if granted not in roots:
                roots.append(granted)
    if roots:
        restore_labels(roots)


def _compact_command_output(text: str, command: str, context: ToolContext) -> str:
    """长输出精简为摘要（全部脱敏），完整原文留底并附上回读提示。"""
    # 延迟导入：result_tools 依赖本模块的 Tool 等类型
    from xsgent.agent.output_filter import compact_output, redact
    from xsgent.agent.result_tools import save_spill, spill_notice

    result = compact_output(text, command=command)
    cmd = context.telemetry.cmd if context.telemetry is not None else None
    if cmd is not None:
        cmd.output_raw_chars = result.original_chars
        cmd.output_compacted = result.compacted
        cmd.output_compacted_chars = len(result.text)
        cmd.filter_pack = result.pack
        cmd.filter_fallback_reason = result.fallback_reason
    if not result.compacted:
        return result.text
    try:
        ref = save_spill(context, redact(text))
    except OSError:  # 留底失败不影响结果
        return result.text
    if cmd is not None:
        cmd.spill_ref = ref
    return f"{result.text}\n{spill_notice(ref, result.original_lines)}"


# uv run 需要跳过带值的选项，避免误把选项值当成实际命令
_UV_RUN_FLAGS_WITH_VAL = frozenset(
    {"--package", "-p", "--directory", "--project", "--python", "--with", "--extra", "--group"}
)


def _is_long_verify_command(command: str) -> bool:
    """单条明显长验证命令（测试/构建/类型检查）判断，复用 status 的验证分级。

    拒绝复合、管道、重定向等 shell 语法，避免改变混合脚本的副作用时序。
    """
    if any(ch in command for ch in ";&|<>`\n") or "$(" in command:
        return False
    try:
        tokens = shlex.split(command, posix=not IS_WINDOWS)
    except ValueError:
        return False
    if not tokens:
        return False

    def _exe_stem(raw: str) -> str:
        name = raw.replace("\\", "/").rsplit("/", 1)[-1]
        low = name.casefold()
        for ext in (".exe", ".cmd", ".bat"):
            if low.endswith(ext):
                return name[: -len(ext)]
        return name

    exe = _exe_stem(tokens[0]).casefold()
    if exe == "uv" and tokens[1:2] == ["run"]:
        idx = 2
        while idx < len(tokens) and tokens[idx].startswith("-"):
            idx += 2 if tokens[idx] in _UV_RUN_FLAGS_WITH_VAL else 1
        tokens = tokens[idx:]
    if not tokens or any(t in ("--version", "-V", "--help", "-h") for t in tokens[1:]):
        return False
    tokens[0] = _exe_stem(tokens[0])
    return classify_verify_level(" ".join(tokens)) in {"L2", "L3", "L4"}


_SHELL_UNSAFE_TOKENS = ("|", ">", "<", "&&", "||", ";", "`", "$(", "\n")


def _exe_stem(raw: str) -> str:
    """提取命令可执行文件主名（剥离路径与 Windows 扩展名）。"""
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    low = name.casefold()
    for ext in (".exe", ".cmd", ".bat"):
        if low.endswith(ext):
            return name[: -len(ext)]
    return name


def _sync_readonly_shell_file_read(command: str, context: ToolContext) -> None:
    """对确定性的单文件只读 Shell 读取（cat/head/tail/sed -n）同步登记已读状态，降低编辑摩擦。"""
    cmd = command.strip()
    if not cmd or any(tok in cmd for tok in _SHELL_UNSAFE_TOKENS):
        return
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return
    if len(tokens) < 2:
        return
    prog = _exe_stem(tokens[0])
    target: str | None = None
    if prog in ("cat", "head", "tail"):
        non_flags = [t for t in tokens[1:] if not t.startswith("-")]
        if len(non_flags) == 1:
            target = non_flags[0]
    elif prog == "sed" and "-n" in tokens[1:] and "-i" not in tokens[1:]:
        non_flags = [t for t in tokens[1:] if not t.startswith("-")]
        if len(non_flags) == 2:
            target = non_flags[1]
    if not target:
        return
    try:
        candidate = (context.root / target).resolve(strict=False)
        root_resolved = context.root.resolve(strict=False)
        if not candidate.is_file() or not candidate.is_relative_to(root_resolved):
            return
        if context.files is not None:
            existing = context.files.lookup(candidate, root=context.root)
            if existing is None or existing.stale:
                context.files.record(
                    candidate,
                    root=context.root,
                    partial=(prog != "cat"),
                    source="shell_read",
                )
    except OSError:
        return


def _polling_shell_hint(command: str) -> str:
    """审计修复 #9：识别低效的 sleep/date 轮询，提示改用原生等待工具。"""
    cmd = command.strip()
    if not cmd:
        return ""
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return ""
    if not tokens:
        return ""
    prog = _exe_stem(tokens[0]).casefold()
    if prog in ("sleep", "date") and len(tokens) <= 3:
        from xsgent.agent.background import JOBS

        has_active_jobs = any(
            getattr(j, "status", None) == "running" or getattr(j, "returncode", None) is None
            for j in JOBS.jobs.values()
        )
        if has_active_jobs or prog == "sleep":
            return (
                "\n[提示] 避免在 run_command 里反复用 sleep/date 轮询；"
                "等待后台命令请用 command_output(job_id=..., wait_seconds=...)，"
                "等待子代理请用 branch_wait，短等待请用内置 sleep 工具。"
            )
    return ""


def _should_auto_background(args: RunCommandArgs) -> bool:
    """Swarm 上下文且未显式指定 background 时，明显的长验证命令自动转后台。"""
    return (
        SWARM_BACKGROUND.get()
        and "background" not in args.model_fields_set
        and _is_long_verify_command(args.display_command)
    )


async def _run_command(args: RunCommandArgs, context: ToolContext, timeout: float) -> str:
    """run_command 工具的实现：沙箱包装、超时杀进程树、输出分类。"""
    from xsgent.agent.telemetry import ReasonCode, ToolStatus

    policy = context.effective_policy
    if REQUIRED_PRIVATE_NETWORK_ISOLATION.get():
        backend = context.provider.describe() if context.provider is not None else None
        if (
            not policy.strict_isolation
            or policy.network_mode != "deny"
            or policy.mode is SandboxMode.DANGER_FULL_ACCESS
            or backend is None
            or backend.capabilities is None
            or backend.capabilities.network != "verified"
        ):
            raise ToolError("PRIVACY_EGRESS_BLOCKED：命令执行时没有已验证的严格断网隔离")
        try:
            require_strict_capabilities(policy, backend)
        except SandboxUnavailable as exc:
            raise ToolError("PRIVACY_EGRESS_BLOCKED：严格隔离能力不满足") from exc
    meta = context.telemetry
    display_command = args.display_command
    auto_background = _should_auto_background(args)
    use_background = args.background or auto_background
    # 审计修复 #7：主会话中未显式传超时的长验证命令自动抬升默认超时下限至 180s
    if (
        not use_background
        and "timeout_seconds" not in args.model_fields_set
        and _is_long_verify_command(display_command)
    ):
        timeout = max(timeout, 180.0)
    cmd = meta.ensure_cmd(display_command, timeout_seconds=timeout) if meta is not None else None
    if cmd is not None:
        cmd.sandbox_mode = policy.mode.value
        cmd.escalated = args.sandbox_permissions is not None or bool(args.writable_roots)
        cmd.background = use_background
    direct_argv = list(args.argv) if args.argv is not None else None
    confined: ConfinedArgv | None = None
    exec_argv: list[str] | None = direct_argv
    if policy.mode is not SandboxMode.DANGER_FULL_ACCESS:
        provider = context.provider
        if provider is None:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.SANDBOX_UNAVAILABLE
            raise ToolError(
                f"[sandbox: unavailable under {policy.mode.value}] "
                "没有可用的沙箱后端（bwrap/Landlock/Windows ACL），命令未执行。"
                + escalation_hint(policy.mode, tool_name="run_command")
            )
        try:
            target_argv = direct_argv if direct_argv is not None else shell_argv(display_command)
            confined = provider.confine(target_argv, policy)
        except SandboxUnavailable as exc:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.SANDBOX_UNAVAILABLE
            raise ToolError(
                f"[sandbox: unavailable under {policy.mode.value}] {exc}。"
                + escalation_hint(policy.mode, tool_name="run_command")
            ) from exc
        exec_argv = confined.argv

    try:
        proc = await _spawn_command(display_command, exec_argv, context)
    except OSError as exc:  # 无法启动进程
        if meta is not None:
            meta.status = ToolStatus.FAILED
            meta.reason_code = ReasonCode.TOOL_EXCEPTION
        raise ToolError(f"无法启动命令：{exc}") from exc

    from xsgent.agent.freeze import CURRENT_FREEZE_SESSION_ID, DEFAULT_FREEZE_REGISTRY

    freeze_sid = (
        context.session_id or context.effective_policy.session_id or CURRENT_FREEZE_SESSION_ID.get()
    )
    if proc.pid is not None:
        DEFAULT_FREEZE_REGISTRY.register_pid(freeze_sid, proc.pid)

    if use_background:
        from xsgent.agent.background import JOBS

        try:
            bg_cleanup = (
                (lambda: _restore_windows_labels(context))
                if IS_WINDOWS and context.provider is not None
                else None
            )
            job = await JOBS.start(
                display_command,
                proc,
                description=(args.description or "").strip(),
                on_exit=context.on_bg_job_exit,
                cleanup=bg_cleanup,
                timeout=timeout if auto_background else None,
                session_id=freeze_sid,
                workspace_root=context.root,
            )
        except RuntimeError as exc:
            if proc.pid is not None:
                DEFAULT_FREEZE_REGISTRY.unregister_pid(freeze_sid, proc.pid)
            raise ToolError(str(exc)) from exc
        if cmd is not None:
            cmd.job_id = job.id
        shown = f"{job.description}（{display_command}）" if job.description else display_command
        auto_note = f"，长验证命令自动转后台，保留超时 {timeout:g} 秒" if auto_background else ""
        return (
            f"已在后台启动 {job.id}（pid {proc.pid}{auto_note}）：{shown}\n"
            f'用 command_output(job_id="{job.id}", wait_seconds=10) 查看输出，'
            f'command_kill(job_id="{job.id}") 结束。'
        )

    try:
        # 流式有界读取输出，避免无限输出或超大输出耗尽内存；超时/取消会终止进程树
        raw_stdout, raw_stderr, truncated = await read_process_streams_bounded(
            proc, timeout=timeout
        )
    except TimeoutError as exc:
        await _terminate_process_tree(proc)
        with contextlib.suppress(ProcessLookupError, TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
        if cmd is not None:
            cmd.timed_out = True
        if meta is not None:
            meta.status = ToolStatus.TIMEOUT
            meta.reason_code = ReasonCode.COMMAND_TIMEOUT
        hint = ""
        if "git status" in display_command:
            hint = "（若为大仓库或锁文件阻塞，可检查 .git/index.lock 或加 --untracked-files=no）"
        elif _is_long_verify_command(display_command):
            hint = "（长测试/构建建议传 background=true 或调大 timeout_seconds）"
        settlement = "已终止" if proc.returncode is not None else "终止请求已发出，退出尚未确认"
        raise ToolError(f"命令执行超时（{timeout:g} 秒），{settlement}{hint}") from exc
    except BaseException:
        # 取消（CancelledError）或任意异常退出时同样终止进程树并回收，绝不遗留孤儿进程
        await _terminate_process_tree(proc)
        with contextlib.suppress(ProcessLookupError, TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
        raise
    finally:
        if proc.returncode is not None and IS_WINDOWS and context.provider is not None:
            _restore_windows_labels(context)
        if proc.pid is not None:
            DEFAULT_FREEZE_REGISTRY.unregister_pid(freeze_sid, proc.pid)

    stdout = _decode(raw_stdout)
    stderr = _decode(raw_stderr)
    combined = _combine_output(stdout, stderr)
    if cmd is not None and cmd.is_verify and not truncated:
        # 在输出折叠、脱敏及 PostToolUse 钩子之前采集原始执行事实。
        from xsgent.agent.branch.review_facts import (
            ctest_output_ran_tests,
            is_independent_test_command,
        )

        cmd.independent_test_executed = (
            is_independent_test_command(display_command)
            and ctest_output_ran_tests(display_command, combined)
        )
    output = await asyncio.to_thread(_compact_command_output, combined, display_command, context)
    returncode = proc.returncode if proc.returncode is not None else 1
    if cmd is not None:
        cmd.exit_code = returncode

    if returncode != 0 and confined is not None:
        # Windows 的 cmd 会把重定向失败等拒绝信息打到 stdout，分类时合并两路输出
        detail_text = combined if IS_WINDOWS else stderr
        failure = classify_failure(confined, returncode, detail_text)
        if failure is ConfinedFailure.RUNNER_FAILURE:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.SANDBOX_RUNNER_FAILURE
            detail = stderr.strip() or f"退出码 {returncode}"
            raise ToolError(f"沙箱启动失败，命令未执行：{detail}")
        if failure is ConfinedFailure.DENIED:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.SANDBOX_DENIED
            raise ToolError(
                f"[sandbox: command-write-denied under {policy.mode.value}] "
                f"退出码：{returncode}\n{output}\n"
                + escalation_hint(policy.mode, tool_name="run_command")
            )

    masked_failure: str | None = None
    if returncode == 0 and cmd is not None and cmd.is_verify:
        from xsgent.agent.telemetry import detect_masked_verify_failure

        masked_failure = detect_masked_verify_failure(display_command, combined)
        if masked_failure is not None:
            cmd.masked_failure = masked_failure
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.NONZERO_EXIT

    if truncated:
        output += "\n[输出已截断，不能据此确认完整验证结果]"
        if returncode == 0 and meta is not None and meta.status is ToolStatus.OK:
            meta.status = ToolStatus.UNKNOWN
            meta.reason_code = ReasonCode.TOOL_EXCEPTION

    if returncode == 0 and not truncated and context.files is not None:
        _sync_readonly_shell_file_read(display_command, context)

    if returncode != 0 and meta is not None:
        meta.status = ToolStatus.FAILED
        meta.reason_code = ReasonCode.NONZERO_EXIT

    note = (
        f"\n[提示] 命令退出码为 0，但输出检测到验证失败（可能被管道掩盖）：{masked_failure}"
        if masked_failure is not None
        else ""
    )
    poll_note = _polling_shell_hint(display_command) if returncode == 0 else ""
    if output:
        return f"退出码：{returncode}\n{output}{note}{poll_note}"
    return f"退出码：{returncode}（无输出）{note}{poll_note}"


def _prune_unused_defs(schema: dict[str, Any]) -> None:
    """删掉删除属性后不再被引用的 $defs，保持 Schema 干净。"""
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return
    used: set[str] = set()

    def scan(value: object) -> None:
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                used.add(ref.rsplit("/", 1)[-1])
            for child in value.values():
                scan(child)
        elif isinstance(value, list):
            for child in value:
                scan(child)

    scan({key: value for key, value in schema.items() if key != "$defs"})
    for name in list(defs):
        if name not in used:
            del defs[name]
    if not defs:
        schema.pop("$defs", None)


ESCALATION_FIELDS = ("sandbox_permissions", "writable_roots", "justification")
ESCALATION_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "run_command", "ssh_exec"})


_CURRENT_TELEMETRY: contextvars.ContextVar[ToolExecMeta | None] = contextvars.ContextVar(
    "xsgent_current_telemetry", default=None
)
_CURRENT_BG_EXIT: contextvars.ContextVar[Callable[[Any], None] | None] = contextvars.ContextVar(
    "xsgent_current_bg_exit", default=None
)
_CURRENT_USER_PROMPT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "xsgent_current_user_prompt", default=None
)
_CURRENT_WEB_DIGEST: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "xsgent_current_web_digest", default=None
)
_CURRENT_WEB_ASYNC: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "xsgent_current_web_async", default=None
)


@contextlib.contextmanager
def bind_user_prompt(prompt: str | None) -> Iterator[None]:
    """在当前异步上下文绑定真实用户输入，供 ToolContext.user_prompt 读取。"""
    token = _CURRENT_USER_PROMPT.set(prompt)
    try:
        yield
    finally:
        _CURRENT_USER_PROMPT.reset(token)


@contextlib.contextmanager
def bind_web_digest(runtime: Any | None) -> Iterator[None]:
    """在当前异步上下文绑定 web_digest 运行时，供 ToolContext.web_digest 读取。"""
    token = _CURRENT_WEB_DIGEST.set(runtime)
    try:
        yield
    finally:
        _CURRENT_WEB_DIGEST.reset(token)


@contextlib.contextmanager
def bind_web_async(runtime: Any | None) -> Iterator[None]:
    """在当前异步上下文绑定异步网页回注运行时，供 ToolContext.web_async 读取。"""
    token = _CURRENT_WEB_ASYNC.set(runtime)
    try:
        yield
    finally:
        _CURRENT_WEB_ASYNC.reset(token)


class ToolRegistry:
    """管理所有可用工具：注册、生成 Schema、执行。"""

    def __init__(
        self,
        root: Path,
        *,
        confine_to_root: bool = True,
        provider: SandboxProvider | None = None,
        additional_roots: tuple[Path, ...] = (),
        readonly_roots: tuple[Path, ...] = (),
        resolve_root: bool = True,
        strict_isolation: bool = False,
        network_mode: Literal["deny", "allow"] = "deny",
    ) -> None:
        # 固定工作目录和路径限制开关；远端工作区跳过本机 Path.resolve() 防止路径被本地化污染
        self.root = root.resolve() if resolve_root else root
        # 保留原始绝对路径（不 resolve）：符号链接额外根要由校验函数拒绝
        self.additional_roots = tuple(Path(os.path.abspath(r)) for r in additional_roots)
        self.readonly_roots = tuple(Path(os.path.abspath(r)) for r in readonly_roots)
        self._strict_isolation = bool(strict_isolation)
        self._network_mode: Literal["deny", "allow"] = (
            "allow" if network_mode == "allow" else "deny"
        )
        self.files = FileStateTracker()  # 读写状态跟踪（同一注册表内共享）
        self.context = ToolContext(
            root=self.root,
            confine=confine_to_root,
            policy=SandboxExecutionPolicy(
                mode=(
                    SandboxMode.WORKSPACE_WRITE
                    if confine_to_root
                    else SandboxMode.DANGER_FULL_ACCESS
                ),
                workspace_root=self.root,
                additional_writable_roots=self.additional_roots,
                network_mode=self._network_mode,
                strict_isolation=self._strict_isolation,
                read_only_roots=self.readonly_roots,
            ),
            readonly_roots=self.readonly_roots,
            files=self.files,
        )
        self.provider = provider
        self._confine_to_root = confine_to_root
        self._tools: dict[str, Tool] = {}  # 工具名 → 工具对象
        # 远程工作区后端（满足 WorkspaceBackend 协议）；None 表示工作区在本机
        self.remote: WorkspaceBackend | None = None

    def register(self, tool: Tool) -> None:
        """注册一个工具；名字重复说明代码有问题，直接报错。"""
        if tool.name in self._tools:
            raise ValueError(f"工具重复注册：{tool.name}")
        self._tools[tool.name] = tool

    def replace_tools(self, tools: dict[str, Tool]) -> None:
        """整体替换工具表（远程注册表把 handler 换成转发时用）。"""
        self._tools = dict(tools)

    def fork(
        self,
        *,
        root: Path | None = None,
        include: Callable[[Tool], bool] | None = None,
        extra: Sequence[Tool] = (),
    ) -> ToolRegistry:
        """派生一个注册表：可换工作区根（worktree）、按条件保留工具（只读专家）、追加工具。

        工具对象共享；换了根时文件读写状态重新跟踪，否则沿用（同一份文件的读后写校验）。
        """
        new_root = (root or self.root).resolve()
        clone = ToolRegistry(
            new_root,
            confine_to_root=self._confine_to_root,
            provider=self.provider,
            additional_roots=self.additional_roots,
            readonly_roots=self.readonly_roots,
            strict_isolation=self._strict_isolation,
            network_mode=self._network_mode,
        )
        if new_root == self.root:
            clone.files = self.files
        clone.remote = self.remote
        clone.context = replace(self.context, root=new_root, files=clone.files)
        clone._tools = {
            name: tool for name, tool in self._tools.items() if include is None or include(tool)
        }
        for tool in extra:
            clone._tools[tool.name] = tool
        return clone

    def get(self, name: str) -> Tool | None:
        """按名字取工具；不存在返回 None。"""
        return self._tools.get(name)

    def list_tools(self) -> list[Tool]:
        """按注册顺序返回所有工具（用于 /tools 命令展示）。"""
        return list(self._tools.values())

    def schemas(self, *, include_escalation: bool = False) -> list[ChatCompletionToolParam]:
        """生成发给模型的 tools 参数（JSON Schema）。

        当前模式不是 danger 时才需要公布升权字段；直接调用默认不公布。
        """
        result: list[ChatCompletionToolParam] = []
        for tool in self._tools.values():
            schema = tool.parameters_schema()
            if (
                not include_escalation
                and tool.name in ESCALATION_TOOLS
                and isinstance(schema.get("properties"), dict)
            ):
                for field in ESCALATION_FIELDS:
                    schema["properties"].pop(field, None)
                _prune_unused_defs(schema)
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": schema,
                    },
                }
            )
        return result

    def default_policy(self) -> SandboxExecutionPolicy:
        """直接调用工具且未传策略时使用的默认策略。"""
        return SandboxExecutionPolicy(
            mode=(
                SandboxMode.WORKSPACE_WRITE
                if self._confine_to_root
                else SandboxMode.DANGER_FULL_ACCESS
            ),
            workspace_root=self.root,
            additional_writable_roots=self.additional_roots,
            network_mode=self._network_mode,
            strict_isolation=self._strict_isolation,
            read_only_roots=self.readonly_roots,
        )

    async def execute(
        self,
        name: str,
        arguments: str,
        *,
        policy: SandboxExecutionPolicy | None = None,
        telemetry: ToolExecMeta | None = None,
        on_bg_job_exit: Callable[[Any], None] | None = None,
    ) -> str:
        """按模型给出的 JSON 参数执行工具。失败抛出 ToolError。"""
        from xsgent.agent.telemetry import ReasonCode, ToolStatus

        telemetry = telemetry if telemetry is not None else _CURRENT_TELEMETRY.get()
        tool = self._tools.get(name)
        if tool is None:
            if telemetry is not None:
                telemetry.status = ToolStatus.FAILED
                telemetry.reason_code = ReasonCode.INVALID_ARGS
            raise ToolError(f"未知工具：{name}")
        if telemetry is not None:
            telemetry.source = tool.source
        args: Any
        if tool.args_model is not None:
            try:
                # 把模型给的 JSON 字符串解析并校验成对应的 Pydantic 对象
                args = (
                    validate_run_command_payload(arguments)
                    if name == "run_command" and tool.args_model is RunCommandArgs
                    else tool.args_model.model_validate_json(arguments or "{}")
                )
            except (ValidationError, ValueError) as exc:
                if telemetry is not None:
                    telemetry.status = ToolStatus.FAILED
                    telemetry.reason_code = ReasonCode.INVALID_ARGS
                    telemetry.pre_mutation_failure = True
                if name == "run_command":
                    raise ToolError(
                        "run_command 参数非法：command 与 argv 必须二选一，且内容有效"
                    ) from exc
                raise ToolError(f"工具 {name} 的参数不合法：{exc}") from exc
        else:
            try:
                args = json.loads(arguments or "{}")
            except json.JSONDecodeError as exc:
                if telemetry is not None:
                    telemetry.status = ToolStatus.FAILED
                    telemetry.reason_code = ReasonCode.INVALID_ARGS
                    telemetry.pre_mutation_failure = True
                raise ToolError(f"工具 {name} 的参数不是合法 JSON：{exc}") from exc
            if not isinstance(args, dict):
                if telemetry is not None:
                    telemetry.status = ToolStatus.FAILED
                    telemetry.reason_code = ReasonCode.INVALID_ARGS
                    telemetry.pre_mutation_failure = True
                raise ToolError(f"工具 {name} 的参数必须是 JSON 对象")
        effective = policy if policy is not None else self.default_policy()
        if effective.strict_isolation:
            try:
                backend = self.provider.describe() if self.provider is not None else None
                require_strict_capabilities(effective, backend)
                # 仅明确审计过的本地文件操作及沙箱命令；未接入隔离的扩展须拒绝。
                if tool.source != "builtin" or name not in {
                    "read_file",
                    "write_file",
                    "edit_file",
                    "multi_edit",
                    "run_command",
                    "command_output",
                    "command_kill",
                    "calculate",
                }:
                    raise SandboxUnavailable("POLICY_UNAVAILABLE：该工具尚未接入严格隔离")
                if self.remote is None:
                    validate_strict_mount_root(effective.workspace_root, label="工作区")
                    for root in (
                        *effective.additional_writable_roots,
                        *effective.read_only_roots,
                        *effective.granted_writable_roots,
                    ):
                        validate_strict_mount_root(root, label="额外挂载根")
            except SandboxUnavailable as exc:
                if telemetry is not None:
                    telemetry.status = ToolStatus.DENIED
                    telemetry.reason_code = ReasonCode.SANDBOX_UNAVAILABLE
                    telemetry.pre_mutation_failure = True
                raise ToolError(str(exc)) from exc
        effective_telemetry = telemetry if telemetry is not None else _CURRENT_TELEMETRY.get()
        effective_bg_exit = on_bg_job_exit if on_bg_job_exit is not None else _CURRENT_BG_EXIT.get()
        if effective_telemetry is not None:
            effective_telemetry.source = tool.source
        context = replace(
            self.context,
            confine=effective.mode is not SandboxMode.DANGER_FULL_ACCESS,
            policy=effective,
            provider=self.provider,
            telemetry=effective_telemetry,
            on_bg_job_exit=effective_bg_exit,
            user_prompt=_CURRENT_USER_PROMPT.get(),
            web_digest=_CURRENT_WEB_DIGEST.get() or self.context.web_digest,
            web_async=_CURRENT_WEB_ASYNC.get() or self.context.web_async,
        )
        return await tool.handler(args, context)


def register_background_tools(registry: ToolRegistry) -> None:
    """后台命令的读取与结束工具（启动走 run_command 的 background=true）。"""
    from xsgent.agent.background import JOBS, CommandKillArgs, CommandOutputArgs

    def owned(job_id: str, context: ToolContext) -> None:
        from xsgent.agent.freeze import CURRENT_FREEZE_SESSION_ID

        sid = (
            context.session_id
            or context.effective_policy.session_id
            or CURRENT_FREEZE_SESSION_ID.get()
        )
        JOBS.get_owned(job_id, sid, context.root)

    async def output(args: CommandOutputArgs, context: ToolContext) -> str:
        try:
            owned(args.job_id, context)
            return await JOBS.output(
                args.job_id,
                since=max(0, args.since),
                wait=max(0.0, min(args.wait_seconds, 120.0)),
                tail=max(1, min(args.tail, 2000)),
            )
        except KeyError as exc:
            raise ToolError(str(exc.args[0])) from exc

    async def kill(args: CommandKillArgs, context: ToolContext) -> str:
        try:
            owned(args.job_id, context)
            return await JOBS.kill(args.job_id)
        except KeyError as exc:
            raise ToolError(str(exc.args[0])) from exc

    registry.register(
        Tool(
            name="command_output",
            description="读取后台命令（run_command background=true）的输出；支持增量与等待。只读。",
            args_model=CommandOutputArgs,
            handler=output,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="command_kill",
            description="结束一个后台命令（连同它的子进程）。",
            args_model=CommandKillArgs,
            handler=kill,
        )
    )


def build_default_registry(
    root: Path,
    command_timeout: float = COMMAND_TIMEOUT_SECONDS,
    *,
    confine_to_root: bool = True,
    provider: SandboxProvider | None = None,
    web_search: WebSearchConfig | None = None,
    additional_roots: tuple[Path, ...] = (),
    readonly_roots: tuple[Path, ...] = (),
    target_os: str | None = None,
    resolve_root: bool = True,
    strict_isolation: bool = False,
    network_mode: Literal["deny", "allow"] = "deny",
) -> ToolRegistry:
    """创建带内置工具（读/写/编辑/命令/搜索）的注册表。

    confine_to_root=False 时允许访问工作目录外；远端注册表传入 ``target_os`` 与
    ``resolve_root=False`` 以保持远端路径域与 shell 方言一致。
    """
    registry = ToolRegistry(
        root,
        confine_to_root=confine_to_root,
        provider=provider,
        additional_roots=additional_roots,
        readonly_roots=readonly_roots,
        resolve_root=resolve_root,
        strict_isolation=strict_isolation,
        network_mode=network_mode,
    )

    registry.register(
        Tool(
            name="read_file",
            description=(
                "读取 UTF-8 文本文件，返回带行号的内容"
                "（格式：行号 + Tab + 原文，行号不属于文件内容）。"
                f"默认从第 1 行起最多 {DEFAULT_READ_LIMIT} 行；大文件用 offset/limit 分页。"
                "读本地文本文件时优先用它而不是 run_command 里的 cat/sed -n/head/tail。"
                "修改已有文件前必须先读过它。读操作限制在活跃工作区内"
                "（danger-full-access 除外），不需要审批。"
            ),
            args_model=ReadFileArgs,
            handler=_read_file,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            name="write_file",
            description=(
                "创建新文件或整体覆盖文件，返回写入结果；content 必须是完整文件内容。"
                "覆盖已有文件前必须先 read_file；局部修改请用 edit_file。"
                "workspace-write 下工作区（及额外可写根）内直接写入，不再询问；"
                "read-only 或越界写入被拒绝并返回 "
                "[sandbox: file-write denied under <mode> mode] 标记。"
                "需要越权时同时提供 sandbox_permissions 与 justification 申请一次性升权。"
            ),
            args_model=WriteFileArgs,
            handler=_write_file,
        )
    )
    registry.register(
        Tool(
            name="edit_file",
            description=(
                "在已有文件里把 old_string 精确替换为 new_string，返回替换次数和 diff。"
                "修改已有文件时优先用它而不是 write_file。old_string 必须与文件内容逐字一致且唯一"
                "（或设置 replace_all=true）；调用前必须先 read_file 读过该文件。"
                "沙箱规则与 write_file 相同（普通写不再询问；read-only 写入被拒绝）。"
            ),
            args_model=EditFileArgs,
            handler=_edit_file,
        )
    )

    registry.register(
        Tool(
            name="multi_edit",
            description=(
                "先 read_file 读取文件，再按 edits 顺序对同一文件做精确替换。"
                "每项默认必须唯一，可设 replace_all=true。全部成功才写入一次，"
                "返回总替换次数和合并 diff。沙箱规则与 edit_file 相同。"
            ),
            args_model=MultiEditArgs,
            handler=_edit_file,
        )
    )

    # run_command 需要超时参数，用一个闭包把它固定下来（单次调用可通过 timeout_seconds 覆盖）
    async def run_command_handler(args: RunCommandArgs, context: ToolContext) -> str:
        effective = args.timeout_seconds if args.timeout_seconds is not None else command_timeout
        return await _run_command(args, context, effective)

    target_is_windows = (target_os == "windows") if target_os is not None else IS_WINDOWS
    if target_is_windows:
        shell_label = "cmd.exe /c"
        sandbox_desc = (
            "workspace-write 下可写工作区、额外可写根与私有临时目录，普通写不再询问；"
            "read-only 下命令仍可执行但写入被拒绝（Windows ACL 沙箱，部分强制执行）。"
            "shell 读取不受沙箱限制，read_file 仍限制在工作区内；网络不在沙箱范围内。"
        )
    else:
        shell_label = "bash -c"
        sandbox_desc = (
            "workspace-write 下普通写不再询问：写工作区与 /tmp 由沙箱放行（bwrap 的 /tmp 是私有 "
            "tmpfs，命令退出即消失；Landlock 放行宿主 /tmp），其他路径写入被内核拒绝；"
            "read-only 下命令仍可执行但写入被拒绝，不授予 /tmp 写权限。"
            "shell 读取不受沙箱限制，read_file 仍限制在工作区内；网络不在沙箱范围内。"
        )

    registry.register(
        Tool(
            name="run_command",
            description=(
                f"执行一条 shell 命令（{shell_label}）或直接传 argv 字面量参数数组"
                "（不经 shell 展开），两者二选一，返回退出码和输出。"
                "读/搜/列本地文件优先用 read_file/grep/glob/list_dir；"
                "连接远端主机执行命令优先用 ssh_exec（内置连接复用）。"
                + sandbox_desc
                + "需要越权时同时提供 sandbox_permissions 与 justification 申请一次性升权。"
                + f"默认超过 {command_timeout:g} 秒会被终止"
                + f"（可通过 timeout_seconds 调整，最长 {MAX_COMMAND_TIMEOUT_SECONDS:g} 秒；"
                + "长期运行任务用 background=true）。"
            ),
            args_model=RunCommandArgs,
            handler=run_command_handler,
        )
    )
    # grep / glob 在单独模块里（它依赖本模块的 Tool 等类型），这里延迟导入避免循环
    from xsgent.agent.calc_tool import register_calc_tool
    from xsgent.agent.data_tool import register_data_tool
    from xsgent.agent.lsp.tools import register_lsp_tools
    from xsgent.agent.result_tools import register_result_tools
    from xsgent.agent.search_tools import register_search_tools
    from xsgent.agent.ssh_tool import register_ssh_tool
    from xsgent.agent.symbols.tools import register_symbol_tools
    from xsgent.agent.toolchain.analysis_tools import register_analysis_tools
    from xsgent.agent.toolchain.localize_tools import register_localize_tools
    from xsgent.agent.toolchain.queue_tools import register_queue_tools
    from xsgent.agent.toolchain.recovery_tools import register_recovery_tools
    from xsgent.agent.toolchain.tools import register_toolchain_tools

    register_ssh_tool(registry, command_timeout=command_timeout)
    register_search_tools(registry)
    register_symbol_tools(registry)
    register_calc_tool(registry)
    register_data_tool(registry)
    register_result_tools(registry)
    register_background_tools(registry)
    register_lsp_tools(registry)  # 只有 PATH 里有 clangd 时才注册
    register_toolchain_tools(registry)
    register_queue_tools(registry)
    register_recovery_tools(registry)
    register_localize_tools(registry)
    register_analysis_tools(registry)
    if web_search is not None:
        from xsgent.agent.web_search import register_web_tools

        register_web_tools(registry, web_search)
    return registry


# 供同层/上层模块复用的公开别名（消除跨模块私有符号导入，对照 0008 R4）
CURRENT_BG_EXIT = _CURRENT_BG_EXIT
CURRENT_TELEMETRY = _CURRENT_TELEMETRY
apply_edit = _apply_edit
combine_output = _combine_output
compact_command_output = _compact_command_output
decode_process_output = _decode
restore_windows_labels = _restore_windows_labels
spawn_options = _spawn_options
terminate_process_tree = _terminate_process_tree
