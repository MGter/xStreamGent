"""升权与单次目录写授权请求解析（PR-1a，从 loop.py 原样归位）。"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from xsgent.agent.approval import ApprovalOutcome
from xsgent.agent.permissions import SandboxMode, is_wider_mode
from xsgent.agent.telemetry import ReasonCode
from xsgent.agent.tools import MAX_JUSTIFICATION_CHARS


def _approval_reason_code(outcome: ApprovalOutcome) -> ReasonCode:
    if outcome is ApprovalOutcome.REJECTED:
        return ReasonCode.APPROVAL_REJECTED
    if outcome is ApprovalOutcome.CANCELLED:
        return ReasonCode.APPROVAL_CANCELLED
    return ReasonCode.APPROVAL_UNAVAILABLE


def approval_denied_message(tool_name: str, outcome: ApprovalOutcome) -> str:
    """把非 allowed-once 的审批结果变成回传给模型的错误文本。"""
    if outcome is ApprovalOutcome.REJECTED:
        return f"错误：审批被拒绝（rejected），{tool_name} 没有执行。请停止并解释，不要绕路重试。"
    if outcome is ApprovalOutcome.CANCELLED:
        return f"错误：审批被取消（cancelled），{tool_name} 没有执行。请停止并解释，不要绕路重试。"
    return (
        f"错误：审批通道不可用（unavailable），{tool_name} 没有执行。请停止并解释，不要绕路重试。"
    )


class EscalationError(ValueError):
    """升权参数不合法：不弹审批，直接作为工具错误回传给模型。"""


class EscalationRequest:
    """一次经过校验的升权申请。"""

    __slots__ = ("justification", "target")

    def __init__(self, target: SandboxMode, justification: str) -> None:
        self.target = target
        self.justification = justification


ESCALATION_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "run_command", "ssh_exec"})
WRITE_GRANT_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "run_command"})
MAX_WRITE_GRANT_ROOTS = 4
MAX_WRITE_GRANT_PATH_CHARS = 512
_BLOCKED_GRANT_DIRS = frozenset(
    {
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/var",
        "/home",
        "/root",
        "/opt",
        "/System",
        "/Library",
    }
)
_WINDOWS_BLOCKED_TOP_DIRS = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "users",
        "recovery",
        "system volume information",
    }
)


def _is_blocked_grant_dir(resolved: Path) -> bool:
    """判断路径是否命中 POSIX 或 Windows 系统关键目录黑名单。"""
    raw = str(resolved)
    # WindowsPath("/etc") 会渲染成 "\\etc"；比较 POSIX 黑名单前统一分隔符。
    if raw in _BLOCKED_GRANT_DIRS or raw.replace("\\", "/") in _BLOCKED_GRANT_DIRS:
        return True
    # 兼容 Windows 路径（包括测试环境传入的 PureWindowsPath 或原生 nt 路径）
    norm = raw.replace("/", "\\").rstrip("\\")
    lower = norm.casefold()
    if len(norm) >= 3 and norm[1:3] == ":\\":
        rel = lower[3:]
        top = rel.split("\\", 1)[0]
        if top in _WINDOWS_BLOCKED_TOP_DIRS and (
            "\\" not in rel or rel in {"windows\\system32", "windows\\syswow64"}
        ):
            return True
    if os.name == "nt":
        for env_key in (
            "SYSTEMROOT",
            "WINDIR",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "PROGRAMDATA",
        ):
            val = os.environ.get(env_key, "").strip().replace("/", "\\").rstrip("\\").casefold()
            if val and (lower == val or lower == f"{val}\\system32"):
                return True
    return False


@dataclass(frozen=True)
class WriteGrantRequest:
    """一次经过校验的单次目录写授权申请（设计 0025）。"""

    roots: tuple[Path, ...]
    display_roots: tuple[str, ...]
    justification: str
    uses_tmp: bool = False


def parse_escalation(
    tool_name: str,
    arguments: str,
    current: SandboxMode,
) -> EscalationRequest | None:
    """解析并校验成对的升权参数；不需要升权（no-op）时返回 None。"""
    if tool_name not in ESCALATION_TOOLS:
        return None
    try:
        payload = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None  # 让注册表按普通参数错误报告
    if not isinstance(payload, dict):
        return None

    raw_mode = payload.get("sandbox_permissions")
    raw_roots = payload.get("writable_roots")
    raw_reason = payload.get("justification")
    has_mode = raw_mode is not None
    has_roots = raw_roots is not None
    has_reason = raw_reason is not None
    if has_mode and has_roots:
        raise EscalationError("sandbox_permissions 和 writable_roots 不能同时出现，工具没有执行。")
    if has_roots:
        return None  # 交由 parse_write_grant 校验
    if not has_mode and not has_reason:
        return None
    if has_mode != has_reason:
        raise EscalationError("sandbox_permissions 和 justification 必须成对出现，工具没有执行。")
    if not isinstance(raw_mode, str):
        raise EscalationError(f"sandbox_permissions 不合法：{raw_mode!r}，工具没有执行。")
    try:
        target = SandboxMode(raw_mode)
    except ValueError as exc:
        raise EscalationError(f"sandbox_permissions 不合法：{raw_mode!r}，工具没有执行。") from exc
    if not isinstance(raw_reason, str):
        raise EscalationError("justification 必须是字符串，工具没有执行。")
    justification = raw_reason.strip()
    if not justification:
        raise EscalationError("justification 不能为空，工具没有执行。")
    if len(justification) > MAX_JUSTIFICATION_CHARS:
        raise EscalationError(
            f"justification 不能超过 {MAX_JUSTIFICATION_CHARS} 个字符，工具没有执行。"
        )
    if not is_wider_mode(target, current):
        return None  # 当前模式或更窄模式：no-op，不审批也不缩权
    return EscalationRequest(target, justification)


def parse_write_grant(
    tool_name: str,
    arguments: str,
    current: SandboxMode,
    *,
    workspace_root: Path,
    additional_roots: tuple[Path, ...] = (),
    session_tmp_fn: Callable[[], Path | None] | None = None,
) -> WriteGrantRequest | None:
    """解析并校验成对的目录写授权参数（writable_roots + justification，设计 0025）。"""
    if tool_name not in WRITE_GRANT_TOOLS:
        return None
    try:
        payload = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    raw_roots = payload.get("writable_roots")
    raw_mode = payload.get("sandbox_permissions")
    raw_reason = payload.get("justification")
    if raw_roots is None:
        return None
    if raw_mode is not None:
        raise EscalationError("sandbox_permissions 和 writable_roots 不能同时出现，工具没有执行。")
    if raw_reason is None:
        raise EscalationError("writable_roots 和 justification 必须成对出现，工具没有执行。")
    if not isinstance(raw_reason, str):
        raise EscalationError("justification 必须是字符串，工具没有执行。")
    justification = raw_reason.strip()
    if not justification:
        raise EscalationError("justification 不能为空，工具没有执行。")
    if len(justification) > MAX_JUSTIFICATION_CHARS:
        raise EscalationError(
            f"justification 不能超过 {MAX_JUSTIFICATION_CHARS} 个字符，工具没有执行。"
        )
    if not isinstance(raw_roots, list) or not raw_roots:
        raise EscalationError("writable_roots 必须是非空字符串列表，工具没有执行。")
    if len(raw_roots) > MAX_WRITE_GRANT_ROOTS:
        raise EscalationError(
            f"writable_roots 最多允许 {MAX_WRITE_GRANT_ROOTS} 个目录，工具没有执行。"
        )
    if current is SandboxMode.DANGER_FULL_ACCESS:
        return None  # danger-full-access 下为 no-op，不审批也不缩权

    ws_resolved = workspace_root.resolve()
    home_resolved = Path.home().resolve()
    existing_writable: list[Path] = []
    if current is SandboxMode.WORKSPACE_WRITE:
        existing_writable.append(ws_resolved)
        for extra in additional_roots:
            with contextlib.suppress(OSError):
                existing_writable.append(extra.resolve())

    roots: list[Path] = []
    display_roots: list[str] = []
    seen: set[Path] = set()
    uses_tmp = False

    for item in raw_roots:
        if not isinstance(item, str) or not item.strip():
            raise EscalationError("writable_roots 中的每一项都必须是非空字符串，工具没有执行。")
        raw_entry = item.strip()
        if len(raw_entry) > MAX_WRITE_GRANT_PATH_CHARS:
            raise EscalationError(
                f"writable_roots 路径长度不能超过 {MAX_WRITE_GRANT_PATH_CHARS} 字符，工具没有执行。"
            )
        if raw_entry.lower() == "tmp":
            if tool_name != "run_command":
                raise EscalationError(
                    'writable_roots 别名 "tmp" 仅支持 run_command，工具没有执行。'
                )
            tmp_dir = session_tmp_fn() if session_tmp_fn is not None else None
            if tmp_dir is None:
                raise EscalationError("当前会话没有可用的私有临时目录，无法解析 tmp 别名。")
            resolved = tmp_dir.resolve()
            uses_tmp = True
            if resolved not in seen:
                seen.add(resolved)
                roots.append(resolved)
                display_roots.append(f"tmp ({resolved})")
            continue

        expanded = os.path.expanduser(raw_entry)
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = ws_resolved / candidate
        abs_path = Path(os.path.abspath(candidate))
        if abs_path.is_symlink() or abs_path.is_junction():
            raise EscalationError(
                f"writable_roots 不能是符号链接或目录联接：{raw_entry}，工具没有执行。"
            )
        if not abs_path.exists():
            raise EscalationError(f"writable_roots 目录不存在：{raw_entry}，工具没有执行。")
        if not abs_path.is_dir():
            raise EscalationError(f"writable_roots 不是目录：{raw_entry}，工具没有执行。")
        resolved = abs_path.resolve()
        if resolved == resolved.parent:
            raise EscalationError(f"writable_roots 禁止授权根目录：{raw_entry}，工具没有执行。")
        if resolved == home_resolved:
            raise EscalationError(
                f"writable_roots 禁止授权用户主目录本身：{raw_entry}，工具没有执行。"
            )
        if _is_blocked_grant_dir(resolved):
            raise EscalationError(
                f"writable_roots 禁止授权系统关键目录：{raw_entry}，工具没有执行。"
            )
        if ws_resolved == resolved or ws_resolved.is_relative_to(resolved):
            raise EscalationError(
                f"writable_roots 不能是工作区根或其祖先目录：{raw_entry}，工具没有执行。"
            )
        if any(resolved.is_relative_to(w) for w in existing_writable):
            continue  # 已在当前可写范围内，跳过冗余申请
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
            display_roots.append(str(resolved))

    if not roots:
        return None
    return WriteGrantRequest(
        roots=tuple(roots),
        display_roots=tuple(display_roots),
        justification=justification,
        uses_tmp=uses_tmp,
    )


approval_reason_code = _approval_reason_code
is_blocked_grant_dir = _is_blocked_grant_dir
