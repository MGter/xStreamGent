"""工具链适配器：探测项目工具、构造固定 argv、解析输出为领域条目。

适配器只做三件事：探测可用性 → 拼固定 argv（不走 shell）→ 解析 stdout/stderr。
权限、超时、沙箱包装、证据留底与并发限制统一在 :mod:`xsgent.agent.toolchain.runner`。

支持：
- P0 内置适配器：``ruff``、``pyright``、``pytest``
- P1 多语言内置适配器：``eslint``、``tsc``、``go_vet``、``go_test``、``cargo_clippy``、
  ``cargo_test``、``clang_tidy``、``ctest``
- P3 声明式自定义适配器：``[toolchain.adapters.<name>]``（固定 ``argv`` 数组，支持 ``{files}``
  占位与 ``json`` / ``sarif`` / ``regex`` 三种输出解析，禁止 shell 字符串拼接）
"""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.toolchain.contract import DiagnosticIssue, TestFailureIssue

IssueT = DiagnosticIssue | TestFailureIssue
AdapterKind = Literal["lint", "type", "test"]
CustomOutputFormat = Literal["json", "sarif", "regex"]


@dataclass(frozen=True)
class AdapterSpec:
    """内置适配器的静态信息。"""

    name: str
    kind: AdapterKind  # lint / type / test
    install_hint: str
    executable: str | None = None  # 为 None 时与 name 同名
    suffixes: tuple[str, ...] = ()  # 改动文件过滤后缀（为空表示项目级）


@dataclass(frozen=True)
class CustomAdapterSpec:
    """P3 声明式自定义适配器规格（来自 ``[toolchain.adapters.<name>]``）。"""

    name: str
    argv: tuple[str, ...]
    kind: AdapterKind = "lint"
    format: CustomOutputFormat = "json"
    pattern: str | None = None
    install_hint: str = ""
    suffixes: tuple[str, ...] = ()


ADAPTER_SPECS: dict[str, AdapterSpec] = {
    "ruff": AdapterSpec(
        name="ruff",
        kind="lint",
        install_hint=(
            "安装 Ruff：在项目环境执行 `uv sync`，或 `uv add --dev ruff` / `pip install ruff`。"
        ),
        suffixes=(".py", ".pyi"),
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
    "eslint": AdapterSpec(
        name="eslint",
        kind="lint",
        install_hint=(
            "安装 ESLint：在项目目录执行 `npm install --save-dev eslint` 或 `pnpm add -D eslint`。"
        ),
        suffixes=(".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"),
    ),
    "tsc": AdapterSpec(
        name="tsc",
        kind="type",
        install_hint=(
            "安装 TypeScript：在项目目录执行 `npm install --save-dev typescript` 或 "
            "`pnpm add -D typescript`。"
        ),
    ),
    "go_vet": AdapterSpec(
        name="go_vet",
        kind="lint",
        executable="go",
        install_hint="安装 Go 工具链：https://go.dev/dl/ 或通过系统包管理器安装 `go`。",
        suffixes=(".go",),
    ),
    "go_test": AdapterSpec(
        name="go_test",
        kind="test",
        executable="go",
        install_hint="安装 Go 工具链：https://go.dev/dl/ 或通过系统包管理器安装 `go`。",
    ),
    "cargo_clippy": AdapterSpec(
        name="cargo_clippy",
        kind="lint",
        executable="cargo",
        install_hint="安装 Clippy：`rustup component add clippy`。",
        suffixes=(".rs",),
    ),
    "cargo_test": AdapterSpec(
        name="cargo_test",
        kind="test",
        executable="cargo",
        install_hint="安装 Rust / Cargo 工具链：https://rustup.rs/。",
    ),
    "clang_tidy": AdapterSpec(
        name="clang_tidy",
        kind="lint",
        executable="clang-tidy",
        install_hint=(
            "安装 clang-tidy：Debian/Ubuntu `sudo apt install clang-tidy`，"
            "macOS `brew install llvm`。"
        ),
        suffixes=(".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"),
    ),
    "ctest": AdapterSpec(
        name="ctest",
        kind="test",
        executable="ctest",
        install_hint=(
            "安装 CMake / CTest：Debian/Ubuntu `sudo apt install cmake`，"
            "macOS `brew install cmake`。"
        ),
    ),
}

SOURCE_ORDER = (
    "ruff",
    "pyright",
    "pytest",
    "eslint",
    "tsc",
    "go_vet",
    "go_test",
    "cargo_clippy",
    "cargo_test",
    "clang_tidy",
    "ctest",
)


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
    pattern = re.compile(
        r"^\s*(?:async\s+def|def|class|func|fn|function|(?:export\s+)?(?:async\s+)?function)\s+"
        r"([A-Za-z_]\w*)"
    )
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


def parse_custom_adapters_table(raw_table: object) -> dict[str, CustomAdapterSpec]:
    """解析 ``[toolchain.adapters]`` 声明式配置，非法项抛出 ValueError。"""
    if not isinstance(raw_table, Mapping):
        return {}
    specs: dict[str, CustomAdapterSpec] = {}
    for raw_name, entry in raw_table.items():
        if not isinstance(raw_name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", raw_name):
            raise ValueError(f"自定义适配器名称非法：{raw_name!r}")
        if not isinstance(entry, Mapping):
            raise ValueError(f"toolchain.adapters.{raw_name} 必须是表")
        raw_argv = entry.get("argv")
        if (
            not isinstance(raw_argv, list)
            or not raw_argv
            or not all(isinstance(part, str) and part.strip() for part in raw_argv)
        ):
            raise ValueError(
                f"toolchain.adapters.{raw_name}.argv 必须是非空字符串数组（禁止 shell 字符串）"
            )
        raw_kind = str(entry.get("kind") or "lint").strip().lower()
        if raw_kind not in ("lint", "type", "test"):
            raise ValueError(f"toolchain.adapters.{raw_name}.kind 必须是 lint / type / test")
        raw_format = str(entry.get("format") or "json").strip().lower()
        if raw_format not in ("json", "sarif", "regex"):
            raise ValueError(f"toolchain.adapters.{raw_name}.format 必须是 json / sarif / regex")
        pattern = entry.get("pattern")
        if raw_format == "regex":
            if not isinstance(pattern, str) or not pattern.strip():
                raise ValueError(f"toolchain.adapters.{raw_name} 使用 regex 格式时必须提供 pattern")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"toolchain.adapters.{raw_name}.pattern 正则无效：{exc}") from exc
        else:
            pattern = None
        raw_suffixes = entry.get("suffixes")
        suffixes: tuple[str, ...] = ()
        if isinstance(raw_suffixes, list):
            suffixes = tuple(
                str(s) for s in raw_suffixes if isinstance(s, str) and s.startswith(".")
            )
        default_hint = f"请确认可执行文件 `{raw_argv[0]}` 已安装并在 PATH 中。"
        install_hint = str(entry.get("install_hint") or default_hint)
        specs[raw_name] = CustomAdapterSpec(
            name=raw_name,
            argv=tuple(raw_argv),
            kind=raw_kind,  # type: ignore[arg-type]
            format=raw_format,  # type: ignore[arg-type]
            pattern=pattern,
            install_hint=install_hint,
            suffixes=suffixes,
        )
    return specs


def load_custom_adapters(root: Path) -> dict[str, CustomAdapterSpec]:
    """从工作区 ``.xsgent/config.toml``（若存在）读取声明式自定义适配器。"""
    candidate = root / ".xsgent" / "config.toml"
    if not candidate.is_file():
        return {}
    try:
        loaded = tomllib.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    toolchain = loaded.get("toolchain")
    if not isinstance(toolchain, dict):
        return {}
    adapters = toolchain.get("adapters")
    try:
        return parse_custom_adapters_table(adapters)
    except ValueError:
        return {}


def _has_eslint_config(root: Path) -> bool:
    eslint_files = (
        ".eslintrc",
        ".eslintrc.js",
        ".eslintrc.cjs",
        ".eslintrc.json",
        ".eslintrc.yaml",
        ".eslintrc.yml",
        "eslint.config.js",
        "eslint.config.mjs",
        "eslint.config.cjs",
        "eslint.config.ts",
    )
    if any((root / name).is_file() for name in eslint_files):
        return True
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if isinstance(data, dict):
            if "eslintConfig" in data:
                return True
            for section in ("devDependencies", "dependencies"):
                deps = data.get(section)
                if isinstance(deps, dict) and "eslint" in deps:
                    return True
    return False


def detect_adapters(
    root: Path,
    requested: Sequence[str] | None = None,
    *,
    include_tests: bool = True,
    custom_adapters: Mapping[str, CustomAdapterSpec] | None = None,
) -> tuple[list[str], list[str]]:
    """按项目配置探测适配器，返回 ``(已选适配器, 不支持的名称)``。"""
    custom = custom_adapters if custom_adapters is not None else load_custom_adapters(root)
    if requested is not None:
        selected: list[str] = []
        unsupported: list[str] = []
        for name in requested:
            if name in ADAPTER_SPECS or name in custom:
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

    # P1 多语言项目配置探测
    if _has_eslint_config(root):
        configured.add("eslint")
    if (root / "tsconfig.json").is_file():
        configured.add("tsc")
    if (root / "go.mod").is_file():
        configured.add("go_vet")
        configured.add("go_test")
    if (root / "Cargo.toml").is_file():
        configured.add("cargo_clippy")
        configured.add("cargo_test")
    if (
        (root / ".clang-tidy").is_file()
        or (root / "compile_commands.json").is_file()
        or (root / "build" / "compile_commands.json").is_file()
    ):
        configured.add("clang_tidy")
    if (
        (root / "CTestTestfile.cmake").is_file()
        or (root / "build" / "CTestTestfile.cmake").is_file()
    ):
        configured.add("ctest")

    selected = [
        name
        for name in SOURCE_ORDER
        if name in configured and (include_tests or ADAPTER_SPECS[name].kind != "test")
    ]
    for name, spec in custom.items():
        if include_tests or spec.kind != "test":
            selected.append(name)
    return selected, []


def resolve_command(
    root: Path,
    name: str,
    *,
    custom_adapters: Mapping[str, CustomAdapterSpec] | None = None,
) -> list[str] | None:
    """解析项目/环境中的可执行文件；缺失时返回 None（由上层报告 tool_missing）。"""
    binary = name
    if custom_adapters and name in custom_adapters:
        binary = custom_adapters[name].argv[0]
    elif name in ADAPTER_SPECS and ADAPTER_SPECS[name].executable:
        binary = ADAPTER_SPECS[name].executable or name

    candidates = [
        root / ".venv" / "bin" / binary,
        root / ".venv" / "Scripts" / f"{binary}.exe",
        root / ".venv" / "Scripts" / binary,
        root / "node_modules" / ".bin" / binary,
        root / "node_modules" / ".bin" / f"{binary}.cmd",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return [str(candidate)]
    found = shutil.which(binary)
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


def build_eslint_argv(command_prefix: Sequence[str], targets: Sequence[str] | None) -> list[str]:
    """构造 eslint 固定 argv（JSON 输出）。"""
    argv = [*command_prefix, "--format", "json"]
    argv.extend(targets if targets else ["."])
    return argv


def build_tsc_argv(command_prefix: Sequence[str]) -> list[str]:
    """构造 tsc 项目级类型检查固定 argv。"""
    return [*command_prefix, "--noEmit", "--pretty", "false"]


def build_go_vet_argv(command_prefix: Sequence[str], targets: Sequence[str] | None) -> list[str]:
    """构造 go vet 固定 argv。"""
    argv = [*command_prefix, "vet"]
    argv.extend(targets if targets else ["./..."])
    return argv


def build_go_test_argv(command_prefix: Sequence[str], targets: Sequence[str] | None) -> list[str]:
    """构造 go test JSON 流固定 argv。"""
    argv = [*command_prefix, "test", "-json"]
    argv.extend(targets if targets else ["./..."])
    return argv


def build_cargo_clippy_argv(command_prefix: Sequence[str]) -> list[str]:
    """构造 cargo clippy JSON 固定 argv。"""
    return [*command_prefix, "clippy", "--all-targets", "--message-format=json"]


def build_cargo_test_argv(
    command_prefix: Sequence[str], targets: Sequence[str] | None
) -> list[str]:
    """构造 cargo test 固定 argv。"""
    argv = [*command_prefix, "test", "--no-fail-fast"]
    if targets:
        argv.extend(targets)
    return argv


def build_clang_tidy_argv(
    command_prefix: Sequence[str],
    targets: Sequence[str] | None,
    *,
    root: Path | None = None,
) -> list[str]:
    """构造 clang-tidy 固定 argv。"""
    argv = [*command_prefix]
    if root is not None and (root / "build" / "compile_commands.json").is_file():
        argv.extend(["-p", str(root / "build")])
    elif root is not None and (root / "compile_commands.json").is_file():
        argv.extend(["-p", str(root)])
    if targets:
        argv.extend(targets)
    return argv


def build_ctest_argv(
    command_prefix: Sequence[str],
    targets: Sequence[str] | None,
    *,
    root: Path | None = None,
) -> list[str]:
    """构造 ctest 固定 argv。"""
    argv = [*command_prefix, "--output-on-failure"]
    if root is not None and (root / "build" / "CTestTestfile.cmake").is_file():
        argv.extend(["--test-dir", str(root / "build")])
    if targets:
        argv.extend(["-R", "|".join(re.escape(t) for t in targets)])
    return argv


def build_custom_adapter_argv(
    spec: CustomAdapterSpec,
    command_prefix: Sequence[str],
    targets: Sequence[str] | None,
) -> list[str]:
    """把声明式自定义适配器 ``argv`` 模板展开为固定 argv 数组（不走 shell）。"""
    resolved_exe = list(command_prefix) if command_prefix else [spec.argv[0]]
    result: list[str] = [*resolved_exe]
    for token in spec.argv[1:]:
        if token == "{files}":
            if targets:
                result.extend(targets)
        else:
            result.append(token)
    return result


def build_adapter_argv(
    source: str,
    command_prefix: Sequence[str],
    targets: Sequence[str] | None = None,
    *,
    root: Path | None = None,
    custom_spec: CustomAdapterSpec | None = None,
) -> list[str]:
    """按适配器名统一构造固定 argv。"""
    if custom_spec is not None:
        return build_custom_adapter_argv(custom_spec, command_prefix, targets)
    if source == "ruff":
        return build_ruff_argv(command_prefix, targets)
    if source == "pyright":
        return build_pyright_argv(command_prefix)
    if source == "pytest":
        return build_pytest_argv(command_prefix, targets)
    if source == "eslint":
        return build_eslint_argv(command_prefix, targets)
    if source == "tsc":
        return build_tsc_argv(command_prefix)
    if source == "go_vet":
        return build_go_vet_argv(command_prefix, targets)
    if source == "go_test":
        return build_go_test_argv(command_prefix, targets)
    if source == "cargo_clippy":
        return build_cargo_clippy_argv(command_prefix)
    if source == "cargo_test":
        return build_cargo_test_argv(command_prefix, targets)
    if source == "clang_tidy":
        return build_clang_tidy_argv(command_prefix, targets, root=root)
    if source == "ctest":
        return build_ctest_argv(command_prefix, targets, root=root)
    return [*command_prefix, *(targets or [])]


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
    if exit_code == 0 and not issues:
        # 成功退出不等于实际执行了必需测试（全部 skip、空输出或被包装器吞掉摘要）。
        passed_counts = re.findall(r"\b(\d+)\s+passed\b", combined)
        if not any(int(count) > 0 for count in passed_counts):
            return ParseOutcome(
                [], parse_ok=False, error_message="pytest 未报告实际通过的测试用例；验收结论未知"
            )
    return ParseOutcome(
        enrich_issues(issues, root),
        parse_ok=True,
        inconsistent=masked,
    )


def parse_eslint_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``eslint --format json`` 输出。"""
    del stderr, exit_code
    text = stdout.strip()
    if not text:
        return ParseOutcome([], parse_ok=False, error_message="eslint 没有输出可解析的 JSON")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ParseOutcome([], parse_ok=False, error_message=f"eslint JSON 解析失败：{exc}")
    if not isinstance(data, list):
        return ParseOutcome([], parse_ok=False, error_message="eslint JSON 顶层不是数组")
    issues: list[DiagnosticIssue] = []
    for file_entry in data:
        if not isinstance(file_entry, dict):
            return ParseOutcome([], parse_ok=False, error_message="eslint 文件条目不是对象")
        file_path = file_entry.get("filePath")
        if not isinstance(file_path, str) or not file_path:
            continue
        messages = file_entry.get("messages")
        if not isinstance(messages, list):
            continue
        rel = normalize_relative_path(file_path, root)
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            raw_sev = msg.get("severity")
            severity = "error" if raw_sev == 2 else ("warning" if raw_sev == 1 else "info")
            raw_line = msg.get("line")
            line: int = raw_line if isinstance(raw_line, int) else 1
            raw_col = msg.get("column")
            col: int | None = raw_col if isinstance(raw_col, int) else None
            rule = msg.get("ruleId")
            issues.append(
                DiagnosticIssue(
                    source="eslint",
                    file=rel,
                    line=max(1, line),
                    column=max(1, col) if col is not None else None,
                    severity=severity,
                    rule=str(rule) if rule else None,
                    message=normalize_message(str(msg.get("message") or "")),
                    fix_available=isinstance(msg.get("fix"), dict),
                )
            )
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True)


_TSC_DIAG_RE = re.compile(
    r"^(?P<file>[^\n:(]+?)(?:\((?P<line>\d+),(?P<col>\d+)\)|:(?P<line2>\d+):(?P<col2>\d+))"
    r"\s*(?::|-)\s*(?P<severity>error|warning|message)\s+(?P<rule>TS\d+):\s*(?P<msg>.+)$",
    re.MULTILINE,
)


def parse_tsc_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``tsc --noEmit --pretty false`` 输出。"""
    combined = f"{stdout}\n{stderr}"
    issues: list[DiagnosticIssue] = []
    for match in _TSC_DIAG_RE.finditer(combined):
        line = int(match.group("line") or match.group("line2") or 1)
        col = int(match.group("col") or match.group("col2") or 1)
        sev = match.group("severity")
        issues.append(
            DiagnosticIssue(
                source="tsc",
                file=normalize_relative_path(match.group("file"), root),
                line=max(1, line),
                column=max(1, col),
                severity="info" if sev == "message" else sev,
                rule=match.group("rule"),
                message=normalize_message(match.group("msg")),
            )
        )
    masked = exit_code == 0 and any(i.severity == "error" for i in issues)
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True, inconsistent=masked)


_GO_VET_RE = re.compile(
    r"^(?P<file>[^\s:]+\.go):(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?P<msg>.+)$",
    re.MULTILINE,
)


def parse_go_vet_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``go vet`` 文本输出。"""
    combined = f"{stdout}\n{stderr}"
    issues: list[DiagnosticIssue] = []
    for match in _GO_VET_RE.finditer(combined):
        col = int(match.group("col")) if match.group("col") else None
        issues.append(
            DiagnosticIssue(
                source="go_vet",
                file=normalize_relative_path(match.group("file"), root),
                line=max(1, int(match.group("line"))),
                column=max(1, col) if col is not None else None,
                severity="error",
                rule="vet",
                message=normalize_message(match.group("msg")),
            )
        )
    masked = exit_code == 0 and bool(issues)
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True, inconsistent=masked)


def parse_go_test_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``go test -json`` NDJSON 事件流。"""
    del stderr
    outputs: dict[tuple[str, str], list[str]] = {}
    failed: list[tuple[str, str]] = []
    parsed_any = False
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        parsed_any = True
        pkg = str(event.get("Package") or "")
        test = str(event.get("Test") or "")
        action = str(event.get("Action") or "")
        if action == "output" and test:
            text = str(event.get("Output") or "").strip()
            if text and not text.startswith(("=== RUN", "--- FAIL")):
                outputs.setdefault((pkg, test), []).append(text)
        elif action == "fail" and test:
            failed.append((pkg, test))
    if not parsed_any and stdout.strip():
        return ParseOutcome([], parse_ok=False, error_message="go test 输出不是有效的 JSON 事件流")
    issues: list[TestFailureIssue] = []
    for pkg, test in failed:
        lines = outputs.get((pkg, test), [])
        msg = normalize_message(" | ".join(lines[:3])) if lines else f"FAIL {pkg}/{test}"
        file_path: str | None = None
        line_no: int | None = None
        for entry in lines:
            m = re.search(r"([^\s:]+\.go):(\d+):", entry)
            if m:
                file_path = normalize_relative_path(m.group(1), root)
                line_no = int(m.group(2))
                break
        issues.append(
            TestFailureIssue(
                source="go_test",
                file=file_path,
                line=line_no,
                rule="failed",
                message=msg,
                test=f"{pkg}::{test}" if pkg else test,
                outcome="failed",
                artifact=None,
            )
        )
    masked = exit_code == 0 and bool(issues)
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True, inconsistent=masked)


def parse_cargo_clippy_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``cargo clippy --message-format=json`` NDJSON 输出。"""
    del stderr, exit_code
    issues: list[DiagnosticIssue] = []
    parsed_any = False
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        parsed_any = True
        if event.get("reason") != "compiler-message":
            continue
        msg = event.get("message")
        if not isinstance(msg, dict):
            continue
        level = str(msg.get("level") or "warning")
        if level not in ("error", "warning", "note", "help"):
            continue
        spans = msg.get("spans")
        if not isinstance(spans, list) or not spans:
            continue
        primary = next((s for s in spans if isinstance(s, dict) and s.get("is_primary")), spans[0])
        if not isinstance(primary, dict):
            continue
        filename = primary.get("file_name")
        if not isinstance(filename, str) or not filename:
            continue
        code_obj = msg.get("code")
        rule = code_obj.get("code") if isinstance(code_obj, dict) else None
        issues.append(
            DiagnosticIssue(
                source="cargo_clippy",
                file=normalize_relative_path(filename, root),
                line=max(1, int(primary.get("line_start") or 1)),
                column=max(1, int(primary.get("column_start") or 1)),
                severity="info" if level == "help" else level,
                rule=str(rule) if rule else None,
                message=normalize_message(str(msg.get("message") or "")),
            )
        )
    if not parsed_any and stdout.strip():
        return ParseOutcome([], parse_ok=False, error_message="cargo clippy 输出不是有效的 JSON 流")
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True)


_CARGO_TEST_FAIL_RE = re.compile(r"^test\s+(?P<name>\S+)\s+\.\.\.\s+FAILED$", re.MULTILINE)


def parse_cargo_test_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``cargo test`` 输出。"""
    combined = f"{stdout}\n{stderr}"
    issues: list[TestFailureIssue] = []
    for match in _CARGO_TEST_FAIL_RE.finditer(combined):
        name = match.group("name")
        issues.append(
            TestFailureIssue(
                source="cargo_test",
                rule="failed",
                message=f"FAILED {name}",
                test=name,
                outcome="failed",
                artifact=None,
            )
        )
    masked = exit_code == 0 and bool(issues)
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True, inconsistent=masked)


_CLANG_TIDY_RE = re.compile(
    r"^(?P<file>[^\n:]+):(?P<line>\d+):(?P<col>\d+):\s*(?P<severity>error|warning|note):\s*"
    r"(?P<msg>.+?)(?:\s+\[(?P<rule>[^\]]+)\])?$",
    re.MULTILINE,
)


def parse_clang_tidy_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``clang-tidy`` 诊断输出。"""
    combined = f"{stdout}\n{stderr}"
    issues: list[DiagnosticIssue] = []
    for match in _CLANG_TIDY_RE.finditer(combined):
        sev = match.group("severity")
        if sev == "note":
            continue
        issues.append(
            DiagnosticIssue(
                source="clang_tidy",
                file=normalize_relative_path(match.group("file"), root),
                line=max(1, int(match.group("line"))),
                column=max(1, int(match.group("col"))),
                severity=sev,
                rule=match.group("rule"),
                message=normalize_message(match.group("msg")),
            )
        )
    masked = exit_code == 0 and any(i.severity == "error" for i in issues)
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True, inconsistent=masked)


_CTEST_FAIL_RE = re.compile(
    r"^\s*\d+/\d+\s+Test\s+#\d+:\s+(?P<name>\S+)\s+\.+\*+(?P<outcome>Failed|Timeout|Not Run)",
    re.MULTILINE,
)


def parse_ctest_output(stdout: str, stderr: str, exit_code: int, root: Path) -> ParseOutcome:
    """解析 ``ctest --output-on-failure`` 输出。"""
    combined = f"{stdout}\n{stderr}"
    issues: list[TestFailureIssue] = []
    for match in _CTEST_FAIL_RE.finditer(combined):
        name = match.group("name")
        outcome = match.group("outcome").lower()
        issues.append(
            TestFailureIssue(
                source="ctest",
                rule=outcome.replace(" ", "_"),
                message=f"CTest {name}: {match.group('outcome')}",
                test=name,
                outcome=outcome,
                artifact=None,
            )
        )
    masked = exit_code == 0 and bool(issues)
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True, inconsistent=masked)


def parse_sarif_output(source: str, stdout: str, root: Path) -> ParseOutcome:
    """解析标准 SARIF 2.1.0 JSON 输出（供声明式自定义适配器复用）。"""
    text = stdout.strip()
    if not text:
        return ParseOutcome([], parse_ok=False, error_message=f"{source} 没有输出可解析的 SARIF")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ParseOutcome([], parse_ok=False, error_message=f"{source} SARIF 解析失败：{exc}")
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        return ParseOutcome([], parse_ok=False, error_message=f"{source} SARIF 缺少 runs 数组")
    issues: list[DiagnosticIssue] = []
    for run in data["runs"]:
        if not isinstance(run, dict):
            continue
        results = run.get("results")
        if not isinstance(results, list):
            continue
        for res in results:
            if not isinstance(res, dict):
                continue
            level = str(res.get("level") or "warning")
            severity = {"error": "error", "warning": "warning", "note": "note"}.get(
                level, "warning"
            )
            msg_obj = res.get("message")
            message = msg_obj.get("text") if isinstance(msg_obj, dict) else str(msg_obj or "")
            rule = res.get("ruleId")
            file_path = "<unknown>"
            line = 1
            col: int | None = None
            locations = res.get("locations")
            if isinstance(locations, list) and locations:
                phys = (
                    locations[0].get("physicalLocation")
                    if isinstance(locations[0], dict)
                    else None
                )
                if isinstance(phys, dict):
                    artifact = phys.get("artifactLocation")
                    if isinstance(artifact, dict) and isinstance(artifact.get("uri"), str):
                        file_path = normalize_relative_path(artifact["uri"], root)
                    region = phys.get("region")
                    if isinstance(region, dict):
                        if isinstance(region.get("startLine"), int):
                            line = max(1, region["startLine"])
                        if isinstance(region.get("startColumn"), int):
                            col = max(1, region["startColumn"])
            issues.append(
                DiagnosticIssue(
                    source=source,
                    file=file_path,
                    line=line,
                    column=col,
                    severity=severity,
                    rule=str(rule) if rule else None,
                    message=normalize_message(str(message or "")),
                )
            )
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True)


def parse_custom_json_output(source: str, stdout: str, root: Path) -> ParseOutcome:
    """解析自定义 JSON 数组（每条含 file/line/message，可选 column/severity/rule）。"""
    text = stdout.strip()
    if not text:
        return ParseOutcome([], parse_ok=False, error_message=f"{source} 没有输出可解析的 JSON")
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        return ParseOutcome([], parse_ok=False, error_message=f"{source} JSON 解析失败：{exc}")
    if isinstance(data, dict) and isinstance(data.get("issues"), list):
        data = data["issues"]
    if not isinstance(data, list):
        return ParseOutcome([], parse_ok=False, error_message=f"{source} JSON 顶层必须是数组")
    issues: list[DiagnosticIssue] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        file_raw = item.get("file") or item.get("path") or item.get("filename")
        if not isinstance(file_raw, str) or not file_raw:
            continue
        raw_line = item.get("line", 1)
        raw_col = item.get("column")
        issues.append(
            DiagnosticIssue(
                source=source,
                file=normalize_relative_path(file_raw, root),
                line=max(1, int(raw_line)) if isinstance(raw_line, int) else 1,
                column=max(1, int(raw_col)) if isinstance(raw_col, int) else None,
                severity=str(item.get("severity") or "error"),
                rule=str(item.get("rule")) if item.get("rule") else None,
                message=normalize_message(str(item.get("message") or "")),
            )
        )
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True)


def parse_custom_regex_output(
    source: str,
    pattern: str,
    stdout: str,
    stderr: str,
    root: Path,
) -> ParseOutcome:
    """按命名分组正则（file/line/column/severity/rule/message）解析自定义适配器输出。"""
    try:
        compiled = re.compile(pattern, re.MULTILINE)
    except re.error as exc:
        return ParseOutcome([], parse_ok=False, error_message=f"{source} 正则无效：{exc}")
    combined = f"{stdout}\n{stderr}"
    issues: list[DiagnosticIssue] = []
    for match in compiled.finditer(combined):
        groups = match.groupdict()
        file_raw = groups.get("file") or "<unknown>"
        line_raw = groups.get("line")
        col_raw = groups.get("column")
        issues.append(
            DiagnosticIssue(
                source=source,
                file=(
                    normalize_relative_path(file_raw, root)
                    if file_raw != "<unknown>"
                    else file_raw
                ),
                line=max(1, int(line_raw)) if line_raw and line_raw.isdigit() else 1,
                column=max(1, int(col_raw)) if col_raw and col_raw.isdigit() else None,
                severity=(groups.get("severity") or "error").lower(),
                rule=groups.get("rule") or None,
                message=normalize_message(groups.get("message") or match.group(0)),
            )
        )
    return ParseOutcome(enrich_issues(issues, root), parse_ok=True)


def parse_custom_adapter_output(
    spec: CustomAdapterSpec,
    stdout: str,
    stderr: str,
    exit_code: int,
    root: Path,
) -> ParseOutcome:
    """按声明式自定义适配器的 format 分发解析。"""
    del exit_code
    if spec.format == "sarif":
        return parse_sarif_output(spec.name, stdout, root)
    if spec.format == "regex":
        if not spec.pattern:
            return ParseOutcome([], parse_ok=False, error_message=f"{spec.name} 缺少 regex pattern")
        return parse_custom_regex_output(spec.name, spec.pattern, stdout, stderr, root)
    return parse_custom_json_output(spec.name, stdout, root)


def parse_check_output(
    source: str,
    stdout: str,
    stderr: str,
    exit_code: int,
    root: Path,
    *,
    custom_spec: CustomAdapterSpec | None = None,
) -> ParseOutcome:
    """按来源分发解析。"""
    if custom_spec is not None:
        return parse_custom_adapter_output(custom_spec, stdout, stderr, exit_code, root)
    if source == "ruff":
        return parse_ruff_output(stdout, stderr, exit_code, root)
    if source == "pyright":
        return parse_pyright_output(stdout, stderr, exit_code, root)
    if source == "pytest":
        return parse_pytest_output(stdout, stderr, exit_code, root)
    if source == "eslint":
        return parse_eslint_output(stdout, stderr, exit_code, root)
    if source == "tsc":
        return parse_tsc_output(stdout, stderr, exit_code, root)
    if source == "go_vet":
        return parse_go_vet_output(stdout, stderr, exit_code, root)
    if source == "go_test":
        return parse_go_test_output(stdout, stderr, exit_code, root)
    if source == "cargo_clippy":
        return parse_cargo_clippy_output(stdout, stderr, exit_code, root)
    if source == "cargo_test":
        return parse_cargo_test_output(stdout, stderr, exit_code, root)
    if source == "clang_tidy":
        return parse_clang_tidy_output(stdout, stderr, exit_code, root)
    if source == "ctest":
        return parse_ctest_output(stdout, stderr, exit_code, root)
    return ParseOutcome([], parse_ok=False, error_message=f"没有适配器能解析来源 {source}")
