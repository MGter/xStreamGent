"""工具链适配器：探测项目工具、构造固定 argv、解析输出为领域条目。

适配器只做三件事：探测可用性 → 拼固定 argv（不走 shell）→ 解析 stdout/stderr。
权限、超时、沙箱包装、证据留底与并发限制统一在 :mod:`xsgent.agent.toolchain.runner`。
"""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from xsgent.agent.toolchain.contract import DiagnosticIssue, TestFailureIssue

IssueT = DiagnosticIssue | TestFailureIssue


@dataclass(frozen=True)
class AdapterSpec:
    """内置适配器的静态信息。"""

    name: str
    kind: str  # lint / type / test
    install_hint: str


ADAPTER_SPECS: dict[str, AdapterSpec] = {
    "ruff": AdapterSpec(
        name="ruff",
        kind="lint",
        install_hint=(
            "安装 Ruff：在项目环境执行 `uv sync`，或 `uv add --dev ruff` / `pip install ruff`。"
        ),
    ),
    "pyright": AdapterSpec(
        name="pyright",
        kind="type",
        install_hint=(
            "安装 Pyright：在项目环境执行 `uv sync`，或 `uv add --dev pyright` / "
            "`npm install -g pyright`。"
        ),
    ),
    "pytest": AdapterSpec(
        name="pytest",
        kind="test",
        install_hint=(
            "安装 pytest：在项目环境执行 `uv sync`，或 `uv add --dev pytest` / "
            "`pip install pytest`。"
        ),
    ),
}

SOURCE_ORDER = ("ruff", "pyright", "pytest")


@dataclass
class ParseOutcome:
    """一次适配器输出解析结果。"""

    issues: list[IssueT]
    parse_ok: bool = True
    error_message: str | None = None
    inconsistent: bool = False


def normalize_message(message: str) -> str:
    """折叠空白，保证同一消息在不同输出格式下可比。"""
    return " ".join(message.split())


def normalize_relative_path(raw: str, root: Path) -> str:
    """把工具输出的路径统一成相对工作区的 POSIX 路径。"""
    text = raw.strip()
    if text.startswith("file://"):
        text = text[7:]
    path = Path(text)
    root_resolved = root.resolve()
    if not path.is_absolute():
        path = root_resolved / path
    try:
        return path.resolve().relative_to(root_resolved).as_posix()
    except (OSError, ValueError):
        return text.replace("\\", "/")


def _enclosing_symbol(lines: list[str], line: int) -> str | None:
    """向上查找所在函数/类定义，作为诊断条目的符号线索。"""
    pattern = re.compile(r"^\s*(?:async\s+def|def|class)\s+([A-Za-z_]\w*)")
    for index in range(min(line, len(lines)) - 1, max(-1, line - 120), -1):
        if index < 0:
            break
        match = pattern.match(lines[index])
        if match:
            return match.group(1)
    return None


def enrich_issue_context(issue: IssueT, root: Path) -> IssueT:
    """为条目补充相邻行文本与符号，供行号漂移匹配与展示使用。"""
    if not issue.file or not issue.line:
        return issue
    path = Path(issue.file)
    if not path.is_absolute():
        path = root.resolve() / path
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return issue
    if issue.line < 1 or issue.line > len(lines):
        return issue
    context = lines[issue.line - 1].strip()[:240]
    symbol = _enclosing_symbol(lines, issue.line)
    return issue.model_copy(update={"context": context, "symbol": symbol})


def enrich_issues(issues: Sequence[IssueT], root: Path) -> list[IssueT]:
    """批量补充条目上下文。"""
    return [enrich_issue_context(issue, root) for issue in issues]


def detect_adapters(
    root: Path,
    requested: Sequence[str] | None = None,
    *,
    include_tests: bool = True,
) -> tuple[list[str], list[str]]:
    """按项目配置探测适配器，返回 ``(已选适配器, 不支持的名称)``。"""
    if requested is not None:
        selected: list[str] = []
        unsupported: list[str] = []
        for name in requested:
            if name in ADAPTER_SPECS:
                if name not in selected:
                    selected.append(name)
            else:
                unsupported.append(name)
        return selected, unsupported

    configured: set[str] = set()
    pyproject = root / "pyproject.toml"
    data: dict[str, object] = {}
    if pyproject.is_file():
        try:
            loaded = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
    tool = data.get("tool")
    tool_map = tool if isinstance(tool, dict) else {}
    if "ruff" in tool_map or (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file():
        configured.add("ruff")
    if "pyright" in tool_map or (root / "pyrightconfig.json").is_file():
        configured.add("pyright")
    text = json.dumps(data, ensure_ascii=False) if data else ""
    if (
        "pytest" in tool_map
        or (root / "tests").is_dir()
        or (root / "pytest.ini").is_file()
        or "pytest" in text
    ):
        configured.add("pytest")
    selected = [
        name for name in SOURCE_ORDER if name in configured and (include_tests or name != "pytest")
    ]
    return selected, []


def resolve_command(root: Path, name: str) -> list[str] | None:
    """解析项目/环境中的可执行文件；缺失时返回 None（由上层报告 tool_missing）。"""
    candidates = [
        root / ".venv" / "bin" / name,
        root / ".venv" / "Scripts" / f"{name}.exe",
        root / ".venv" / "Scripts" / name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return [str(candidate)]
    found = shutil.which(name)
    if found:
        return [found]
    return None


def build_ruff_argv(command_prefix: Sequence[str], targets: Sequence[str] | None) -> list[str]:
    """构造 ruff 固定 argv（JSON 输出）。"""
    argv = [*command_prefix, "check", "--output-format", "json"]
    if targets:
        argv.extend(targets)
    return argv


def build_pyright_argv(command_prefix: Sequence[str]) -> list[str]:
    """构造 pyright 项目级固定 argv（JSON 输出）。"""
    return [*command_prefix, "--outputjson"]


def build_pytest_argv(command_prefix: Sequence[str], targets: Sequence[str] | None) -> list[str]:
    """构造 pytest 固定 argv（简洁摘要输出，便于解析失败用例）。"""
    argv = [*command_prefix, "-q"]
    if targets:
        argv.extend(targets)
    return argv


def parse_ruff_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``ruff check --output-format json`` 输出。"""
    del stderr, exit_code
    text = stdout.strip()
    if not text:
        return ParseOutcome([], parse_ok=False, error_message="ruff 没有输出可解析的 JSON")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ParseOutcome([], parse_ok=False, error_message=f"ruff JSON 解析失败：{exc}")
    if not isinstance(data, list):
        return ParseOutcome([], parse_ok=False, error_message="ruff JSON 顶层不是数组")
    issues: list[DiagnosticIssue] = []
    for item in data:
        if not isinstance(item, dict):
            return ParseOutcome([], parse_ok=False, error_message="ruff JSON 条目不是对象")
        filename = item.get("filename")
        if not isinstance(filename, str) or not filename:
            return ParseOutcome([], parse_ok=False, error_message="ruff JSON 条目缺少 filename")
        location = item.get("location")
        row = 1
        column: int | None = None
        if isinstance(location, dict):
            raw_row = location.get("row")
            raw_col = location.get("column")
            if isinstance(raw_row, int):
                row = max(1, raw_row)
            if isinstance(raw_col, int):
                column = max(1, raw_col)
        code = item.get("code")
        fix = item.get("fix")
        fix_available = (
            isinstance(fix, dict)
            and fix.get("applicability") == "safe"
            and bool(fix.get("edits", True))
        )
        issues.append(
            DiagnosticIssue(
                source="ruff",
                file=normalize_relative_path(filename, root),
                line=row,
                column=column,
                severity="error",
                rule=str(code) if code else None,
                message=normalize_message(str(item.get("message") or "")),
                fix_available=fix_available,
            )
        )
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True)


def parse_pyright_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``pyright --outputjson`` 输出。"""
    del stderr, exit_code
    text = stdout.strip()
    if not text:
        return ParseOutcome([], parse_ok=False, error_message="pyright 没有输出可解析的 JSON")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ParseOutcome([], parse_ok=False, error_message=f"pyright JSON 解析失败：{exc}")
    if not isinstance(data, dict) or not isinstance(data.get("generalDiagnostics"), list):
        return ParseOutcome(
            [], parse_ok=False, error_message="pyright JSON 缺少 generalDiagnostics 数组"
        )
    issues: list[DiagnosticIssue] = []
    for item in data["generalDiagnostics"]:
        if not isinstance(item, dict):
            return ParseOutcome([], parse_ok=False, error_message="pyright 诊断条目不是对象")
        filename = item.get("file")
        if not isinstance(filename, str) or not filename:
            return ParseOutcome([], parse_ok=False, error_message="pyright 诊断条目缺少 file")
        raw_severity = str(item.get("severity") or "error")
        severity = {
            "error": "error",
            "warning": "warning",
            "information": "info",
            "info": "info",
            "note": "note",
        }.get(raw_severity, "error")
        rng = item.get("range")
        start = rng.get("start") if isinstance(rng, dict) else None
        line = 1
        column: int | None = None
        if isinstance(start, dict):
            raw_line = start.get("line")
            raw_char = start.get("character")
            if isinstance(raw_line, int):
                line = max(1, raw_line + 1)
            if isinstance(raw_char, int):
                column = max(1, raw_char + 1)
        rule = item.get("rule")
        issues.append(
            DiagnosticIssue(
                source="pyright",
                file=normalize_relative_path(filename, root),
                line=line,
                column=column,
                severity=severity,
                rule=str(rule) if rule else None,
                message=normalize_message(str(item.get("message") or "")),
            )
        )
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True)


_PYTEST_FAILURE_LINE_RE = re.compile(
    r"^(?P<kind>FAILED|ERROR)\s+(?P<target>\S+)(?:\s+-\s+(?P<message>.*))?$",
    re.MULTILINE,
)
_PYTEST_FAILURE_SUMMARY_RE = re.compile(
    r"\b\d+\s+(?:failed|errors?)\b|={3,}\s+.*\b(?:FAILURES?|ERRORS?)\b"
)
_PYTEST_FAILURE_HEADER_RE = re.compile(r"={3,}\s+FAILURES?\s+={3,}")
_PYTEST_FAILED_COUNT_RE = re.compile(r"\b(?P<count>\d+)\s+failed\b")


def _pytest_line_for(stdout: str, file_path: str | None) -> int | None:
    """从 traceback 中尽量提取失败文件对应的首个行号。"""
    if not file_path:
        return None
    match = re.search(rf"{re.escape(file_path)}:(\d+):", stdout)
    if match:
        return int(match.group(1))
    return None


def parse_pytest_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 pytest 文本摘要；退出码为 0 但输出报告失败时标记状态不一致。"""
    text = stdout
    combined = f"{stdout}\n{stderr}"
    issues: list[TestFailureIssue] = []
    for match in _PYTEST_FAILURE_LINE_RE.finditer(text):
        kind = match.group("kind")
        target = match.group("target")
        message = normalize_message(match.group("message") or "")
        file_part = target.split("::", 1)[0] if "::" in target else target
        file_path: str | None = None
        if file_part.endswith(".py"):
            file_path = normalize_relative_path(file_part, root)
        line = _pytest_line_for(text, file_path)
        rule = "error" if kind == "ERROR" else "failed"
        issues.append(
            TestFailureIssue(
                source="pytest",
                file=file_path,
                line=line,
                rule=rule,
                message=message or f"{kind} {target}",
                test=target,
                outcome="error" if kind == "ERROR" else "failed",
                artifact=None,
            )
        )
    masked = exit_code == 0 and bool(
        issues or _PYTEST_FAILED_COUNT_RE.search(combined) or _PYTEST_FAILURE_HEADER_RE.search(text)
    )
    if not issues and (masked or _PYTEST_FAILURE_SUMMARY_RE.search(combined)):
        # 输出明确有失败摘要但没有 FAILED/ERROR 行：合成失败条目，绝不报 clean
        summary_line = ""
        for line in text.splitlines():
            if _PYTEST_FAILED_COUNT_RE.search(line) or _PYTEST_FAILURE_HEADER_RE.search(line):
                summary_line = normalize_message(line)
                break
        issues.append(
            TestFailureIssue(
                source="pytest",
                rule="failure_summary",
                message=summary_line or "pytest 输出包含失败摘要但缺少逐用例失败行",
                test="pytest",
                outcome="failed",
                artifact=None,
            )
        )
    return ParseOutcome(
        enrich_issues(issues, root),
        parse_ok=True,
        inconsistent=masked,
    )


def parse_check_output(
    source: str,
    stdout: str,
    stderr: str,
    exit_code: int,
    root: Path,
) -> ParseOutcome:
    """按来源分发解析。"""
    if source == "ruff":
        return parse_ruff_output(stdout, stderr, exit_code, root)
    if source == "pyright":
        return parse_pyright_output(stdout, stderr, exit_code, root)
    if source == "pytest":
        return parse_pytest_output(stdout, stderr, exit_code, root)
    return ParseOutcome([], parse_ok=False, error_message=f"没有适配器能解析来源 {source}")
