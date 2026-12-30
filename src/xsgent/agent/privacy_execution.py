"""Prepare a single local tool call before its ordinary permission/approval gate.

Only aliases explicitly issued by the request that produced this call may be
resolved. Native argv is the sole representation of a restored shell command;
an uncertain command or egress target is blocked, never silently unmasked.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import stat
import time
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xsgent.agent.sandbox_linux import path_has_junction
from xsgent.agent.tools import validate_run_command_payload
from xsgent.llm import ToolCall
from xsgent.privacy_proxy import PrivacyPolicySnapshot, PrivacyScope

_TYPES = r"WS|PATH|USER|HOST|IP|EMAIL|URL|SSH|TERM|KEY"
_RE_ALIAS = re.compile(
    rf"\{{\{{(?:(?:{_TYPES})_[a-z2-7]{{12}}|Project_[a-z2-7]{{12}})\}}\}}"
    r"|(?<![\w{])Project_[a-z2-7]{12}(?![\w}])"
)
_RE_L1 = re.compile(r"<REDACTED(?::|>)", re.I)
# Catch recognizable malformed/truncated/unwrapped placeholders. Do not treat
# ordinary source-code identifiers such as WS_ROOT as secret references.
_RE_ALIAS_LIKE = re.compile(
    r"\{{1,2}(?:" + _TYPES + r"|Project)_|(?<!\w)(?:" + _TYPES + r"|Project)_[a-z2-7]{8,}",
    re.I,
)
_ROOT_PATH_KINDS = frozenset({"WS", "PATH", "USER"})
_PATH_KINDS = frozenset({"WS", "PATH", "USER", "TERM"})
_DATA_KINDS = frozenset(
    {"WS", "PATH", "USER", "HOST", "IP", "EMAIL", "URL", "SSH", "TERM", "PROJECT"}
)
_PASSTHROUGH_LOCAL_TOOLS = frozenset({"todo_write"})
_TERM_FILENAME_NEIGHBOR = re.compile(r"^[\w .()/\\\[\]-]$")
# Native argv is not shell source. Keep ambiguous command syntax blocked for
# TERM fragments, but allow normal filename punctuation and native separators.
_TERM_ARGV_META = re.compile(r"[$`;&|<>*?{}~!#=\r\n\x00]")

_PATH_FIELDS = frozenset({"path", "paths"})
_CONTROL_FIELDS = frozenset(
    {
        "sandbox_permissions",
        "writable_roots",
        "justification",
        "background",
        "timeout_seconds",
        "approval",
        "strict_host_key",
        "port",
    }
)
_FIELDS: Mapping[str, frozenset[str]] = {
    "read_file": frozenset({"path"}),
    "list_dir": frozenset({"path"}),
    "glob": frozenset({"path", "pattern"}),
    "grep": frozenset({"path", "paths", "pattern", "glob"}),
    "write_file": frozenset({"path"}),
    "edit_file": frozenset({"path", "old_string"}),
    "multi_edit": frozenset({"path", "edits"}),
    "run_command": frozenset({"command", "argv", "description"}),
    "result_search": frozenset({"pattern"}),
}
# Commands that reinterpret shell/program text. Block aliases in them outright,
# even on a network-isolated host, rather than guessing the executable grammar.
_SCRIPT_PROGRAMS = frozenset(
    {
        "eval",
        "exec",
        "source",
        ".",
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "fish",
        "cmd",
        "powershell",
        "pwsh",
        "awk",
        "gawk",
        "mawk",
        "sed",
        "find",
        "xargs",
        "env",
        "sudo",
        "doas",
        "timeout",
        "nohup",
        "nice",
        "ionice",
        "chroot",
    }
)
_SCRIPT_FLAGS: Mapping[str, frozenset[str]] = {
    "python": frozenset({"-c", "-m"}),
    "python3": frozenset({"-c", "-m"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "perl": frozenset({"-e", "-E"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
}
# No attempt is made to enumerate network-capable binaries. Only the small
# local-reader grammar below can restore without verified network isolation.
_LOCAL_OPTIONS: Mapping[str, frozenset[str]] = {
    "ls": frozenset({"-a", "-A", "-l", "-h", "-d", "-1", "-F", "-p"}),
    "cat": frozenset({"-n", "-b", "-s", "-T", "-E", "-A", "-v"}),
    "wc": frozenset({"-l", "-w", "-c", "-m", "-L"}),
    "grep": frozenset({"-n", "-i", "-v", "-F", "-E", "-H", "-h", "-c", "-l", "-L", "-w", "-x"}),
}
_META = re.compile(r"[\$\x60;&|<>*?\[\]{}()~!#\\\r\n\x00]")
_REGEX_META = re.compile(r"([.\^$*+?{}\[\]\\|()])")


class PrivacyExecutionError(ValueError):
    """Safe, source-text-free tool preparation error."""

    def __init__(self, message: str, *, code: str = "PRIVACY_EXECUTION_BLOCKED") -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class PreparedToolCall:
    call_id: str
    tool_name: str
    original_arguments: str = field(repr=False)
    restored_arguments: str = field(repr=False)
    restored_call: ToolCall = field(repr=False)
    restored_fields: tuple[str, ...]
    restored_count: int
    scope_generation: int
    compiled_to_argv: bool
    safe_event: dict[str, Any] | None
    requires_network_isolation: bool = False


def _has_marker(text: str) -> bool:
    return bool(_RE_ALIAS.search(text) or _RE_ALIAS_LIKE.search(text) or _RE_L1.search(text))


def _contains_marker(value: Any) -> bool:
    if isinstance(value, str):
        return _has_marker(value)
    if isinstance(value, list):
        return any(_contains_marker(item) for item in value)
    if isinstance(value, dict):
        return any(_has_marker(k) or _contains_marker(v) for k, v in value.items())
    return False


def _parse_arguments(raw: str) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, val in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = val
        return result

    try:
        value = json.loads(raw or "{}", object_pairs_hook=unique)
    except (ValueError, TypeError) as exc:
        raise PrivacyExecutionError(
            "工具参数不是无歧义的合法 JSON。",
            code="PRIVACY_INVALID_ARGS",
        ) from exc
    if not isinstance(value, dict):
        raise PrivacyExecutionError("工具参数必须是 JSON 对象。", code="PRIVACY_INVALID_ARGS")
    return value


def _alias_kind(token: str) -> str:
    return token.removeprefix("{{").split("_", 1)[0].upper()


def _validate_path_term_value(value: str) -> None:
    """路径上下文中的 TERM 还原值仅允许单个安全路径段，禁止分隔符、盘符与穿越段。"""
    if (
        not value
        or value in (".", "..")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        or "/" in value
        or "\\" in value
        or ":" in value
    ):
        raise PrivacyExecutionError(
            "路径中的词条别名还原值包含非法路径字符，已阻止执行。",
            code="PRIVACY_FIELD_UNSUPPORTED",
        )


def _collect_allowed_path_roots(
    workspace_root: Path | None,
    additional_roots: tuple[Path, ...],
) -> tuple[Path, ...]:
    """Use execution roots, not the privacy vocabulary, as authority."""
    raw_roots = (() if workspace_root is None else (workspace_root,)) + additional_roots
    roots: list[Path] = []
    for candidate in raw_roots:
        try:
            if not candidate.is_absolute() or not candidate.is_dir():
                continue
            if candidate.is_symlink() or path_has_junction(candidate):
                continue
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def _validate_restored_path_boundary(
    restored_path: str,
    *,
    workspace_root: Path | None,
    allowed_roots: tuple[Path, ...],
) -> None:
    """对含 TERM 还原的路径强制执行工作区边界与反符号链接逃逸校验。"""
    if not restored_path or any(ord(ch) < 32 or ord(ch) == 127 for ch in restored_path):
        raise PrivacyExecutionError(
            "路径别名包含不可安全展示的控制字符。",
            code="PRIVACY_FIELD_UNSUPPORTED",
        )
    cand = Path(restored_path)
    if not allowed_roots or (not cand.is_absolute() and workspace_root is None):
        raise PrivacyExecutionError(
            "缺少可验证的本地工作区根目录；请使用已授权的本地文件工具路径。",
            code="PRIVACY_PATH_OUT_OF_BOUNDS",
        )
    if cand.is_absolute():
        raw_abs = cand
    else:
        assert workspace_root is not None
        try:
            anchor = workspace_root.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            raise PrivacyExecutionError(
                "无法验证本地工作区根目录。",
                code="PRIVACY_PATH_OUT_OF_BOUNDS",
            ) from None
        if anchor not in allowed_roots:
            raise PrivacyExecutionError(
                "无法验证本地工作区根目录。",
                code="PRIVACY_PATH_OUT_OF_BOUNDS",
            )
        raw_abs = anchor / cand

    # 相对路径按工作区锚定，含 TERM 还原时一律禁止相对穿越段以防叠加符号链接绕过
    if ".." in cand.parts:
        raise PrivacyExecutionError(
            "还原后的路径包含非法相对穿越段，已阻止执行；请使用工作区内的相对路径。",
            code="PRIVACY_PATH_OUT_OF_BOUNDS",
        )
    norm_abs = Path(os.path.normpath(str(raw_abs)))
    if not any(norm_abs.is_relative_to(root) for root in allowed_roots):
        raise PrivacyExecutionError(
            "还原后的路径超出已授权工作区边界，已阻止执行；请使用工作区内的相对路径。",
            code="PRIVACY_PATH_OUT_OF_BOUNDS",
        )

    # Inspect actual ancestors before resolving a target. A broken link, junction
    # or inaccessible filesystem cannot establish the local privacy boundary.
    try:
        if path_has_junction(raw_abs):
            raise OSError("junction")
        probe = norm_abs
        while not (probe.exists() or probe.is_symlink()):
            parent = probe.parent
            if parent == probe:
                raise OSError("missing ancestor")
            probe = parent
        resolved_probe = probe.resolve(strict=True)
        if not any(resolved_probe.is_relative_to(root) for root in allowed_roots):
            raise OSError("out of bounds")
    except (OSError, RuntimeError, ValueError):
        raise PrivacyExecutionError(
            "还原后的路径包含不可解析或越界的符号链接，已阻止执行。",
            code="PRIVACY_PATH_OUT_OF_BOUNDS",
        ) from None


def _restore_string(
    text: str,
    *,
    scope: PrivacyScope,
    generation: int,
    issued: AbstractSet[str],
    kinds: AbstractSet[str] = _DATA_KINDS,
    escape: str = "",
) -> tuple[str, int, set[str]]:
    if _RE_L1.search(text):
        raise PrivacyExecutionError(
            "工具参数包含不可逆凭据占位符，已阻止执行。",
            code="PRIVACY_L1_IRREVERSIBLE",
        )
    # Test only original non-alias segments for malformed placeholders. A
    # restored raw value can itself contain ordinary brace characters.
    if _RE_ALIAS_LIKE.search(_RE_ALIAS.sub("", text)):
        raise PrivacyExecutionError(
            "工具参数包含不完整或无效的脱敏别名；请仅复用当前对话最新返回中的完整别名，不要手写或截断。",
            code="PRIVACY_ALIAS_UNRESOLVED",
        )
    count = 0
    restored_kinds: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        nonlocal count
        token = match.group(0)
        kind = _alias_kind(token)
        if kind == "PROJECT" and kind not in kinds:
            raise PrivacyExecutionError(
                "Project 标题短码不能作为路径或命令参数。",
                code="PRIVACY_PROJECT_NOT_PATH",
            )
        if kind not in kinds:
            raise PrivacyExecutionError(
                "该字段不支持此类脱敏别名；访问文件请使用 read_file / list_dir / glob / grep "
                "并传入已签发的路径或词条别名。",
                code="PRIVACY_ALIAS_UNRESOLVED",
            )
        if token not in issued:
            raise PrivacyExecutionError(
                "工具参数包含未签发或已过期的脱敏别名；请仅复用当前对话最新返回中的完整别名，不要手写、拼改或截断。",
                code="PRIVACY_ALIAS_UNRESOLVED",
            )
        value = scope.resolve_alias(token, expected_generation=generation)
        if value is None:
            raise PrivacyExecutionError(
                "工具参数包含未知或过期脱敏别名；请仅复用当前对话最新返回中的完整别名。",
                code="PRIVACY_ALIAS_UNRESOLVED",
            )
        if kinds == _PATH_KINDS:
            if kind == "TERM":
                _validate_path_term_value(value)
            elif any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise PrivacyExecutionError(
                    "路径别名包含不可安全展示的控制字符。",
                    code="PRIVACY_FIELD_UNSUPPORTED",
                )
        count += 1
        restored_kinds.add(kind)
        if escape == "regex":
            return _REGEX_META.sub(r"\\\1", value)
        if escape == "glob":
            return glob.escape(value)
        return value

    return _RE_ALIAS.sub(replace, text), count, restored_kinds


def _program_name(program: str) -> str:
    return program.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def _trusted_local_binary(name: str) -> str | None:
    """POSIX system binary only; PATH entries and workspace binaries are untrusted."""
    if os.name != "posix":
        return None
    for base in (Path("/usr/bin"), Path("/bin")):
        try:
            resolved = (base / name).resolve(strict=True)
            if not any(resolved.is_relative_to(root) for root in (Path("/usr/bin"), Path("/bin"))):
                continue
            info = resolved.stat()
            if not stat.S_ISREG(info.st_mode):
                continue
            # Ensure the executable and every ancestor is owned by root and
            # cannot be changed by an ordinary workspace process.
            if any(
                p.stat().st_uid != 0 or p.stat().st_mode & 0o022
                for p in (resolved, *resolved.parents)
            ):
                continue
            return str(resolved)
        except OSError:
            continue
    return None


def _bounded_path(arg: str, root: Path, *, regular: bool) -> bool:
    if not arg or arg == "-" or arg.startswith(("//", "\\\\")) or "\x00" in arg:
        return False
    try:
        root = root.resolve(strict=True)
        candidate = Path(arg)
        if not candidate.is_absolute():
            candidate = root / candidate
        # No symlink traversal: local reader arguments refer to real local
        # workspace entries directly; special files and indirect targets fail.
        if not candidate.is_relative_to(root) or any(
            part in ("..",) for part in candidate.relative_to(root).parts
        ):
            return False
        if candidate.resolve(strict=True) != candidate or not candidate.is_relative_to(root):
            return False
        mode = candidate.stat().st_mode
        return stat.S_ISREG(mode) if regular else (stat.S_ISREG(mode) or stat.S_ISDIR(mode))
    except (OSError, ValueError, RuntimeError):
        return False


def _bounded_local_argv(
    original: list[str],
    restored: list[str],
    workspace_root: Path | None,
) -> list[str] | None:
    # Only literal stdout writers and simple local readers. Bind a trusted
    # system executable so a PATH shadow binary cannot receive restored data.
    prog = original[0]
    name = _program_name(prog)
    if prog != name:
        return None  # never silently replace a requested custom executable
    if name not in _LOCAL_OPTIONS and name not in {"echo", "printf"}:
        return None
    executable = _trusted_local_binary(name)
    if executable is None:
        return None
    if name in {"echo", "printf"}:
        # Format/control words cannot be restored, only literal data args.
        if name == "printf" and (len(original) < 2 or _has_marker(original[1])):
            return None
        return [executable, *restored[1:]]
    if workspace_root is None:
        return None
    allow_options = True
    operands: list[str] = []
    original_operands: list[str] = []
    for supplied, actual in zip(original[1:], restored[1:], strict=True):
        if allow_options and supplied == "--":
            allow_options = False
            continue
        if allow_options and supplied.startswith("-"):
            if _has_marker(supplied):
                return None
            valid = _LOCAL_OPTIONS[name]
            # Only explicit short options or their character-wise combinations.
            if supplied not in valid and not (
                len(supplied) > 2 and all(f"-{ch}" in valid for ch in supplied[1:])
            ):
                return None
            continue
        operands.append(actual)
        original_operands.append(supplied)
        allow_options = False
    if name == "grep":
        if len(operands) < 2 or _has_marker(original_operands[0]):
            return None
        operands = operands[1:]
    if not operands:
        return None
    # After operands start, reject option-shaped filenames entirely: GNU
    # getopt can still interpret flags following an operand absent "--".
    if any(
        item.startswith("-") or not _bounded_path(item, workspace_root, regular=name != "ls")
        for item in operands
    ):
        return None
    return [executable, *restored[1:]]


def _restore_argv(
    tokens: list[str],
    *,
    scope: PrivacyScope,
    generation: int,
    issued: AbstractSet[str],
    network_isolated: bool,
    workspace_root: Path | None,
    allowed_roots: tuple[Path, ...] = (),
) -> tuple[list[str], int, bool]:
    if not tokens or not tokens[0].strip() or _has_marker(tokens[0]):
        raise PrivacyExecutionError(
            "脱敏别名不能作为可执行程序名。",
            code="PRIVACY_CMD_UNSUPPORTED",
        )
    prog = _program_name(tokens[0])
    if prog in _SCRIPT_PROGRAMS or prog.endswith((".bat", ".cmd", ".ps1")):
        raise PrivacyExecutionError(
            "隐私代理不支持含别名的脚本解释器或动态命令（如 bash/sh/find/awk/sed/eval）；"
            "读文件、列目录或搜索请直接改用 read_file / list_dir / glob / grep。",
            code="PRIVACY_CMD_UNSUPPORTED",
        )
    # Also recognize versioned Python executable names and short/combined
    # script options such as -Ic, -cCODE or --eval=CODE.
    script_flags = _SCRIPT_FLAGS.get(prog, frozenset())
    if re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", prog):
        script_flags = _SCRIPT_FLAGS["python"]
    for token in tokens[1:]:
        if any(
            token == flag
            or token.startswith(flag + "=")
            or (
                len(flag) == 2
                and flag.startswith("-")
                and not flag.startswith("--")
                and token.startswith("-")
                and not token.startswith("--")
                and flag[1] in token[1:]
            )
            for flag in script_flags
        ):
            raise PrivacyExecutionError(
                "隐私代理不支持将脱敏别名注入内联脚本（如 python -c / node -e）；"
                "读文件或搜索请直接改用 read_file / list_dir / glob / grep。",
                code="PRIVACY_CMD_UNSUPPORTED",
            )
    restored = [tokens[0]]
    count = 0
    for index, token in enumerate(tokens[1:], start=1):
        if not _has_marker(token):
            restored.append(token)
            continue
        # Don't restore option/control words, or interpolate into source code.
        if token.startswith("-") or token.startswith("/-"):
            raise PrivacyExecutionError(
                "脱敏别名不能作为命令选项或控制参数。",
                code="PRIVACY_CMD_UNSUPPORTED",
            )
        matches = list(_RE_ALIAS.finditer(token))
        is_mixed_path = bool(matches and not _RE_ALIAS.fullmatch(token))
        if is_mixed_path:
            stripped = _RE_ALIAS.sub("", token)
            has_term = any(_alias_kind(m.group(0)) == "TERM" for m in matches)
            if has_term and (
                _TERM_ARGV_META.search(stripped)
                or (os.name != "nt" and "\\" in stripped)
            ):
                raise PrivacyExecutionError(
                    "仅允许完整数据别名或明确的路径字面量；不恢复脚本片段。",
                    code="PRIVACY_CMD_UNSUPPORTED",
                )
            for m in matches:
                kind = _alias_kind(m.group(0))
                if kind not in _PATH_KINDS:
                    raise PrivacyExecutionError(
                        "仅允许完整数据别名或明确的路径字面量；不恢复脚本片段。",
                        code="PRIVACY_CMD_UNSUPPORTED",
                    )
                if kind in _ROOT_PATH_KINDS:
                    if (m.start() and token[m.start() - 1] not in "/\\") or (
                        m.end() < len(token) and token[m.end()] not in "/\\"
                    ):
                        raise PrivacyExecutionError(
                            "仅允许完整数据别名或明确的路径字面量；不恢复脚本片段。",
                            code="PRIVACY_CMD_UNSUPPORTED",
                        )
                elif (
                    m.start() and not _TERM_FILENAME_NEIGHBOR.match(token[m.start() - 1])
                ) or (
                    m.end() < len(token) and not _TERM_FILENAME_NEIGHBOR.match(token[m.end()])
                ):
                    raise PrivacyExecutionError(
                        "仅允许完整数据别名或明确的路径字面量；不恢复脚本片段。",
                        code="PRIVACY_CMD_UNSUPPORTED",
                    )
        # A standalone TERM is normally data, but these known positions are
        # path operands even without a slash. Keep echo/printf/search data
        # separate from paths, and don't try to infer arbitrary CLI grammars.
        standalone_path = bool(
            _RE_ALIAS.fullmatch(token)
            and _alias_kind(token) == "TERM"
            and (prog in {"ls", "cat", "wc"} or (prog == "git" and tokens[index - 1] == "-C"))
        )
        path_operand = is_mixed_path or standalone_path
        raw, n, restored_kinds = _restore_string(
            token,
            scope=scope,
            generation=generation,
            issued=issued,
            kinds=_PATH_KINDS if path_operand else (_DATA_KINDS - {"PROJECT"}),
        )
        if n and (raw.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)):
            raise PrivacyExecutionError(
                "恢复后的参数可能改变选项或显示语义，已阻止执行。",
                code="PRIVACY_CMD_UNSUPPORTED",
            )
        if path_operand and "TERM" in restored_kinds:
            _validate_restored_path_boundary(
                raw,
                workspace_root=workspace_root,
                allowed_roots=allowed_roots,
            )
        count += n
        restored.append(raw)

    # The scoped no-network capability is checked again immediately before
    # actual process spawn. For normal sandbox modes, use only bounded local
    # readers, not an incomplete list of prohibited egress programs.
    if count and network_isolated:
        return restored, count, True
    if count:
        bounded = _bounded_local_argv(tokens, restored, workspace_root)
        if bounded is None:
            raise PrivacyExecutionError(
                "当前非严格断网模式，含脱敏别名的命令仅允许本地只读程序（ls/cat/wc/grep）；"
                "文件读写/搜索请直接改用 read_file / list_dir / glob / grep，或开启严格断网沙箱。",
                code="PRIVACY_EGRESS_BLOCKED",
            )
        return bounded, count, False
    return restored, count, False


def compile_static_posix_command(
    command: str,
    *,
    scope: PrivacyScope,
    expected_generation: int,
    issued_aliases: AbstractSet[str],
    network_isolated: bool = False,
    workspace_root: Path | None = None,
    allowed_roots: tuple[Path, ...] = (),
) -> tuple[list[str], int, bool]:
    """Recognize only static single-command POSIX literals; never emulate a shell."""
    if (
        os.name != "posix"
        or _META.search(_RE_ALIAS.sub("", command))
        or re.search(r"%[A-Za-z0-9_]+%", command)
    ):
        raise PrivacyExecutionError(
            "隐私代理不支持含别名的复合 shell、重定向或脚本命令；"
            "读文件/列目录/搜索请直接改用 read_file / list_dir / glob / grep，"
            "单条简单命令请改用 argv 数组。",
            code="PRIVACY_CMD_UNSUPPORTED",
        )
    if _RE_L1.search(command):
        raise PrivacyExecutionError(
            "命令包含不可逆凭据占位符。",
            code="PRIVACY_L1_IRREVERSIBLE",
        )
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError as exc:
        raise PrivacyExecutionError(
            "命令引用不完整，请改用 argv。",
            code="PRIVACY_CMD_UNSUPPORTED",
        ) from exc
    if not tokens or "=" in tokens[0]:
        raise PrivacyExecutionError(
            "无法静态编译空命令或环境赋值；请改用本地文件工具或 argv 数组。",
            code="PRIVACY_CMD_UNSUPPORTED",
        )
    return _restore_argv(
        tokens,
        scope=scope,
        generation=expected_generation,
        issued=issued_aliases,
        network_isolated=network_isolated,
        workspace_root=workspace_root,
        allowed_roots=allowed_roots,
    )


class PrivacyExecution:
    @staticmethod
    def prepare(
        call: ToolCall,
        *,
        policy: PrivacyPolicySnapshot | None,
        scope: PrivacyScope | None,
        issued_aliases: AbstractSet[str] | None = None,
        expected_generation: int | None = None,
        network_isolated: bool = False,
        workspace_root: Path | None = None,
        local_target: bool = True,
        additional_path_roots: tuple[Path, ...] = (),
    ) -> PreparedToolCall:
        """Prepare exactly once before hooks, permission rules and approval."""
        raw = call.arguments or "{}"
        gen = scope.generation if scope is not None else 0

        def unchanged() -> PreparedToolCall:
            return PreparedToolCall(call.id, call.name, raw, raw, call, (), 0, gen, False, None)

        if policy is None or not policy.enabled:
            return unchanged()

        # Parse before inspecting strings so escaped JSON cannot bypass checks.
        parsed = _parse_arguments(raw)
        if not _contains_marker(parsed):
            return unchanged()

        if not local_target or call.name == "ssh_exec":
            raise PrivacyExecutionError(
                "未授权将本地脱敏别名恢复并发送至远端；请使用真实目标的显式授权。",
                code="PRIVACY_EGRESS_BLOCKED",
            )
        if call.name in _PASSTHROUGH_LOCAL_TOOLS:
            return unchanged()
        if scope is None or issued_aliases is None or expected_generation != gen:
            raise PrivacyExecutionError(
                "当前工具调用缺少有效的请求别名快照。",
                code="PRIVACY_ALIAS_UNRESOLVED",
            )
        issued = issued_aliases
        allowed = _FIELDS.get(call.name)
        if allowed is None:
            raise PrivacyExecutionError(
                "该本地工具不支持自动还原脱敏别名；请改用支持隐私还原的本地文件工具，"
                "或避免在该工具参数中依赖敏感原文。",
                code="PRIVACY_TOOL_UNSUPPORTED",
            )
        for key, value in parsed.items():
            if _has_marker(key):
                raise PrivacyExecutionError(
                    "脱敏别名不能作为 JSON 键。",
                    code="PRIVACY_CONTROL_FIELD_BLOCKED",
                )
            if _contains_marker(value) and key not in allowed:
                code = (
                    "PRIVACY_CONTROL_FIELD_BLOCKED"
                    if key in _CONTROL_FIELDS
                    else "PRIVACY_FIELD_UNSUPPORTED"
                )
                if key in {"content", "new_string"} and _RE_L1.search(str(value)):
                    code = "PRIVACY_L1_IRREVERSIBLE"
                raise PrivacyExecutionError("该字段不允许恢复脱敏别名。", code=code)

        restored = dict(parsed)
        fields: list[str] = []
        count = 0
        compiled = False
        requires_network = False
        allowed_roots = _collect_allowed_path_roots(workspace_root, additional_path_roots)

        def restore_value(text: Any, key: str, *, escape: str = "") -> tuple[str, int]:
            if not isinstance(text, str):
                raise PrivacyExecutionError(
                    "恢复字段必须为字符串。",
                    code="PRIVACY_FIELD_UNSUPPORTED",
                )
            val, n, restored_kinds = _restore_string(
                text,
                scope=scope,
                generation=gen,
                issued=issued,
                kinds=_PATH_KINDS if key in _PATH_FIELDS else _DATA_KINDS,
                escape=escape,
            )
            if key in _PATH_FIELDS and "TERM" in restored_kinds:
                _validate_restored_path_boundary(
                    val,
                    workspace_root=workspace_root,
                    allowed_roots=allowed_roots,
                )
            return val, n

        if call.name == "run_command":
            try:
                args = validate_run_command_payload(raw)
            except ValueError as exc:
                raise PrivacyExecutionError(
                    "run_command 参数非法：command 与 argv 必须二选一。",
                    code="PRIVACY_INVALID_ARGS",
                ) from exc
            if args.argv is not None and _contains_marker(args.argv):
                argv, n, requires_network = _restore_argv(
                    args.argv,
                    scope=scope,
                    generation=gen,
                    issued=issued,
                    network_isolated=network_isolated,
                    workspace_root=workspace_root,
                    allowed_roots=allowed_roots,
                )
                restored["argv"] = argv
                restored.pop("command", None)
                fields.append("argv")
                count += n
            elif args.command is not None and _has_marker(args.command):
                argv, n, requires_network = compile_static_posix_command(
                    args.command,
                    scope=scope,
                    expected_generation=gen,
                    issued_aliases=issued,
                    network_isolated=network_isolated,
                    workspace_root=workspace_root,
                    allowed_roots=allowed_roots,
                )
                restored["argv"] = argv
                restored.pop("command", None)
                compiled = True
                fields.append("command->argv")
                count += n
            # Description is a local display label; keep it masked. No
            # automatic restore into user/model-visible metadata.
            if _contains_marker(parsed.get("description")) and not isinstance(
                parsed["description"], str
            ):
                raise PrivacyExecutionError(
                    "描述字段必须为字符串。", code="PRIVACY_FIELD_UNSUPPORTED"
                )
            # Restore paths only in commands; a description is not a tool
            # argument used by the subprocess, so no map lookup is needed.
            if _has_marker(str(parsed.get("description") or "")):
                restored["description"] = "隐私代理命令"
        else:
            for key, value in parsed.items():
                if not _contains_marker(value):
                    continue
                if key == "edits" and isinstance(value, list):
                    new_edits: list[dict[str, Any]] = []
                    n = 0
                    for item in value:
                        if not isinstance(item, dict):
                            raise PrivacyExecutionError(
                                "编辑参数非法。", code="PRIVACY_INVALID_ARGS"
                            )
                        new_item = dict(item)
                        for subkey, subvalue in item.items():
                            if _has_marker(subkey):
                                raise PrivacyExecutionError(
                                    "编辑参数键不能含别名。",
                                    code="PRIVACY_CONTROL_FIELD_BLOCKED",
                                )
                            if _contains_marker(subvalue):
                                if subkey != "old_string":
                                    raise PrivacyExecutionError(
                                        "不自动恢复写入内容；须单独确认实际文本。",
                                        code="PRIVACY_FIELD_UNSUPPORTED",
                                    )
                                new_item[subkey], subcount = restore_value(subvalue, subkey)
                                n += subcount
                        new_edits.append(new_item)
                    restored[key] = new_edits
                elif key == "paths" and isinstance(value, list):
                    paths = [restore_value(item, key) for item in value]
                    restored[key] = [v for v, _ in paths]
                    n = sum(c for _, c in paths)
                else:
                    escape = (
                        "regex"
                        if key == "pattern" and call.name in {"grep", "result_search"}
                        else "glob"
                        if key == "glob" or (key == "pattern" and call.name == "glob")
                        else ""
                    )
                    restored[key], n = restore_value(value, key, escape=escape)
                if n:
                    count += n
                    fields.append(key)

        if scope.generation != gen:
            raise PrivacyExecutionError(
                "别名作用域在工具准备阶段发生变化。",
                code="PRIVACY_ALIAS_UNRESOLVED",
            )
        result_json = json.dumps(restored, ensure_ascii=False)
        if call.name == "run_command":
            try:
                validate_run_command_payload(result_json)
            except ValueError as exc:
                raise PrivacyExecutionError(
                    "恢复后的命令参数非法。",
                    code="PRIVACY_INVALID_ARGS",
                ) from exc
        event = (
            {
                "type": "privacy/tool_restored",
                "call_id": call.id,
                "tool_name": call.name,
                "restored_fields": fields,
                "restored_count": count,
                "compiled_to_argv": compiled,
                "scope_generation": gen,
                "timestamp": time.time(),
            }
            if count and policy.keep_safe_stats
            else None
        )
        return PreparedToolCall(
            call_id=call.id,
            tool_name=call.name,
            original_arguments=raw,
            restored_arguments=result_json,
            restored_call=ToolCall(id=call.id, name=call.name, arguments=result_json),
            restored_fields=tuple(fields),
            restored_count=count,
            scope_generation=gen,
            compiled_to_argv=compiled,
            safe_event=event,
            requires_network_isolation=requires_network,
        )
