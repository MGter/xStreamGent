"""基线管理：可比性标识、内容快照、会话内持久化与行号漂移匹配。

基线分两部分：

- **可比性标识**由工具版本、配置指纹、检查范围、工作区/分支身份与协议版本决定；
  只有可比性一致且基线文件完整时才提供增量，否则 ``baseline_available=false`` 且增量留空；
- **内容快照**标识本轮检查的是哪份代码；正常编辑只改变快照，不应使基线失效。

基线文件持久化在会话留底目录（``ToolContext.spill_dir``）下；没有会话目录时不落盘。
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import stat
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter, ValidationError

from xsgent.agent.toolchain.adapters import normalize_message
from xsgent.agent.toolchain.contract import (
    DiagnosticIssue,
    ExecutionCounts,
    Issue,
    IssueChange,
    TestFailureIssue,
)

if TYPE_CHECKING:
    from xsgent.agent.tools import ToolContext

BASELINE_FILENAME = "toolchain-baseline.json"
BASELINE_SCHEMA_VERSION = "execution-result-v2/baseline-2"
CONTRACT_VERSION = "execution-result-v2"
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
        "out",
        ".xsgent",
    }
)
_CONFIG_FILES = (
    "pyproject.toml",
    "ruff.toml",
    ".ruff.toml",
    "pyrightconfig.json",
    "pytest.ini",
    "setup.cfg",
    "tox.ini",
    "mypy.ini",
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock",
    "tsconfig*.json", "jsconfig*.json", "eslint.config.*", ".eslintrc*",
    "go.mod", "go.sum", "go.work", "go.work.sum", "Cargo.toml", "Cargo.lock",
    "rust-toolchain*", "clippy.toml", ".clippy.toml", "CMakeLists.txt",
    "CMakePresets.json", "CMakeUserPresets.json", ".clang-tidy", ".clang-format",
    "compile_commands.json", "uv.lock", "poetry.lock", "requirements*.txt",
    "*.cmake", "Makefile", "CTestTestfile.cmake",
)
_PROJECT_CONFIG_PATHS = (".xsgent/config.toml", ".xsgent/verify.json", ".xsgent/verify.local.json")


def _is_config_file(path: Path) -> bool:
    return any(fnmatch.fnmatchcase(path.name, pattern) for pattern in _CONFIG_FILES)


def _candidate_files(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.is_file() and not path.is_symlink():
                yield path
    for name in _PROJECT_CONFIG_PATHS:
        path = root / name
        if path.is_file() and not path.is_symlink():
            yield path

_MAX_BASELINE_FILE_CHARS = 300_000

_issue_list_adapter: TypeAdapter[list[DiagnosticIssue | TestFailureIssue]] = TypeAdapter(
    list[Issue]
)


@dataclass
class BaselineEntry:
    """持久化的一轮检查结果（用于下一轮增量对比）。"""

    comparability_key: str
    comparability: dict[str, Any]
    snapshot: str
    issues: list[DiagnosticIssue | TestFailureIssue]
    file_contents: dict[str, str] = field(default_factory=dict)
    sources_completed: list[str] = field(default_factory=list)


@dataclass
class DeltaComputation:
    """一次基线对比的结果。"""

    issues: list[DiagnosticIssue | TestFailureIssue]
    counts: ExecutionCounts
    baseline_available: bool
    baseline_snapshot: str | None
    notes: list[str] = field(default_factory=list)
    resolved_issues: list[DiagnosticIssue | TestFailureIssue] = field(default_factory=list)


def _git_head_ref(root: Path) -> str | None:
    """读取 .git/HEAD 的符号引用或提交号，不启动子进程。"""
    git_path = root / ".git"
    if git_path.is_dir():
        git_dir = git_path
    elif git_path.is_file():
        try:
            text = git_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not text.startswith("gitdir:"):
            return None
        target = text.split(":", 1)[1].strip()
        candidate = Path(target)
        if not candidate.is_absolute():
            candidate = root / candidate
        git_dir = candidate.resolve()
    else:
        return None
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head:
        return None
    if head.startswith("ref:"):
        return head.split(":", 1)[1].strip()
    return f"detached:{head[:12]}"


def workspace_identity(root: Path) -> str:
    """工作区身份：根路径 + git 分支/引用（分支切换会使可比性失效）。"""
    resolved = root.resolve()
    head = _git_head_ref(resolved)
    return f"{resolved.as_posix()}|{head or 'no-git'}"


def config_fingerprint(root: Path, adapter_names: Sequence[str]) -> str:
    """配置指纹：相关工具配置文件内容与适配器集合。"""
    parts: list[list[str]] = []
    for path in _candidate_files(root):
        rel = path.relative_to(root).as_posix()
        if not (_is_config_file(path) or rel in _PROJECT_CONFIG_PATHS):
            continue
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            digest = "<unreadable>"
        parts.append([rel, digest])
    parts.sort()
    parts.append(["adapters", ",".join(sorted(adapter_names))])
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def _git_snapshot_files(root: Path) -> list[Path] | None:
    """在 git 仓库中列出全部已跟踪及未忽略文件（含测试数据/夹具），失败返回 None 回退目录遍历。"""
    import subprocess

    if not (root / ".git").exists():
        return None
    from xsgent.agent.git_state import run_internal_git_bytes

    try:
        completed = run_internal_git_bytes(
            root,
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            purpose="internal_query",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    seen: set[Path] = set()
    files: list[Path] = []
    for raw in completed.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="surrogateescape")
        candidate = root / rel
        if candidate not in seen and (candidate.exists() or candidate.is_symlink()):
            seen.add(candidate)
            files.append(candidate)
    for name in _PROJECT_CONFIG_PATHS:
        cfg = root / name
        if cfg not in seen and cfg.is_file() and not cfg.is_symlink():
            seen.add(cfg)
            files.append(cfg)
    return files


def _hash_snapshot_file(path: Path, root: Path, depth: int = 0) -> str:
    try:
        # 不追踪工作区外部文件，也不把不可读输入误认为稳定候选。
        if not path.resolve().is_relative_to(root):
            raise OSError("候选文件位于工作区外")
        if path.is_dir() and not path.is_symlink():
            if depth >= 8:
                raise OSError("子模块嵌套过深")
            children = _git_snapshot_files(path)
            if children is None:
                raise OSError("子模块未初始化或不可读取")
            from xsgent.agent.git_state import run_internal_git_bytes

            head_proc = run_internal_git_bytes(
                path, "rev-parse", "HEAD", purpose="internal_query", timeout=10
            )
            if head_proc.returncode != 0:
                raise OSError("子模块 HEAD 读取失败")
            head = head_proc.stdout
            nested = hashlib.sha256(head)
            for child in sorted(children):
                nested.update(os.fsencode(child.relative_to(path)))
                nested.update(b"\0")
                nested.update(_hash_snapshot_file(child, root, depth + 1).encode("ascii"))
            return nested.hexdigest()
        if not path.is_file():
            raise OSError("候选文件不是普通文件")
        before = path.stat()
        hasher = hashlib.sha256()
        hasher.update(f"{stat.S_IMODE(before.st_mode):o}\0".encode())
        with path.open("rb") as handle:
            while chunk := handle.read(65536):
                hasher.update(chunk)
        after = path.stat()
        if (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_ino, before.st_mode
        ) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino, after.st_mode
        ):
            raise OSError("候选文件在读取时发生变化")
        if path.is_symlink():
            hasher.update(os.fsencode(os.readlink(path)))
        return hasher.hexdigest()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        import uuid

        return f"<unreadable:{uuid.uuid4().hex}>"


def compute_snapshot(root: Path) -> str:
    """计算统一候选快照：覆盖所有已跟踪/未忽略文件（含源码、配置与测试数据文件）。"""
    root_resolved = root.resolve()
    digest = hashlib.sha256()
    entries: list[tuple[str, str]] = []
    git_files = _git_snapshot_files(root_resolved)
    if git_files is None and (root_resolved / ".git").exists():
        import uuid

        return f"candidate-unknown-{uuid.uuid4().hex}"
    candidates = git_files if git_files is not None else list(_candidate_files(root_resolved))
    for path in candidates:
        rel = path.relative_to(root_resolved).as_posix()
        entries.append((rel, _hash_snapshot_file(path, root_resolved)))
    for rel, content_digest in sorted(entries):
        digest.update(rel.encode("utf-8", errors="surrogateescape"))
        digest.update(b"\0")
        digest.update(content_digest.encode("ascii"))
        digest.update(b"\n")
    return f"candidate-{digest.hexdigest()[:12]}"


def build_comparability(
    root: Path,
    *,
    adapters: Sequence[tuple[str, str]],
    scope: str,
) -> dict[str, Any]:
    """构造可比性标识载荷（工具版本、配置、范围、工作区身份）。"""
    sorted_adapters = sorted(adapters, key=lambda pair: pair[0])
    return {
        "schema": BASELINE_SCHEMA_VERSION,
        "workspace": workspace_identity(root),
        "adapters": [{"name": name, "version": version} for name, version in sorted_adapters],
        "config": config_fingerprint(root, [name for name, _ in sorted_adapters]),
        "scope": scope,
    }


def comparability_key(payload: dict[str, Any]) -> str:
    """把可比性载荷哈希成稳定键。"""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def baseline_path(context: ToolContext) -> Path | None:
    """基线文件路径：会话留底目录下的 toolchain-baseline.json；无会话目录返回 None。"""
    if context.spill_dir is None:
        return None
    return context.spill_dir / BASELINE_FILENAME


def load_baseline(context: ToolContext) -> tuple[BaselineEntry | None, str | None]:
    """读取会话基线；不存在/损坏/版本不兼容时返回 (None, 原因)。"""
    path = baseline_path(context)
    if path is None:
        return None, "当前会话没有留底目录，基线不落盘"
    if not path.is_file():
        return None, "尚无基线"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "基线文件损坏或无法读取"
    if not isinstance(data, dict):
        return None, "基线文件格式不合法"
    if data.get("contract") != CONTRACT_VERSION or data.get("schema") != BASELINE_SCHEMA_VERSION:
        return None, "基线协议版本不兼容"
    comparability = data.get("comparability")
    key = data.get("comparability_key")
    snapshot = data.get("snapshot")
    if (
        not isinstance(comparability, dict)
        or not isinstance(key, str)
        or not isinstance(snapshot, str)
    ):
        return None, "基线文件缺少可比性或快照字段"
    raw_issues = data.get("issues")
    if not isinstance(raw_issues, list):
        return None, "基线文件缺少问题列表"
    try:
        issues = _issue_list_adapter.validate_python(raw_issues)
    except ValidationError:
        return None, "基线文件中的问题条目无法解析"
    raw_contents = data.get("file_contents")
    file_contents: dict[str, str] = {}
    if isinstance(raw_contents, dict):
        for file_name, text in raw_contents.items():
            if isinstance(file_name, str) and isinstance(text, str):
                file_contents[file_name] = text
    sources = data.get("sources_completed")
    sources_completed = (
        [item for item in sources if isinstance(item, str)] if isinstance(sources, list) else []
    )
    return (
        BaselineEntry(
            comparability_key=key,
            comparability=comparability,
            snapshot=snapshot,
            issues=issues,
            file_contents=file_contents,
            sources_completed=sources_completed,
        ),
        None,
    )


def collect_file_contents(
    root: Path,
    issues: Sequence[DiagnosticIssue | TestFailureIssue],
) -> dict[str, str]:
    """为有问题的文件保存上一轮文本，供下一轮行号映射与相邻代码匹配。"""
    contents: dict[str, str] = {}
    for issue in issues:
        if not issue.file or issue.file in contents:
            continue
        path = Path(issue.file)
        if not path.is_absolute():
            path = root.resolve() / path
        try:
            if path.stat().st_size > _MAX_BASELINE_FILE_CHARS:
                continue
            contents[issue.file] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return contents


def save_baseline(context: ToolContext, entry: BaselineEntry) -> bool:
    """原子写入会话基线；无会话目录或写入失败时返回 False。"""
    path = baseline_path(context)
    if path is None:
        return False
    payload = {
        "contract": CONTRACT_VERSION,
        "schema": BASELINE_SCHEMA_VERSION,
        "comparability_key": entry.comparability_key,
        "comparability": entry.comparability,
        "snapshot": entry.snapshot,
        "issues": [issue.model_dump(mode="json") for issue in entry.issues],
        "file_contents": entry.file_contents,
        "sources_completed": entry.sources_completed,
    }
    tmp_path = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, path)
        return True
    except OSError:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        return False


def _identity_key(issue: DiagnosticIssue | TestFailureIssue) -> tuple[str, str, str, str]:
    """稳定匹配键：不包含行号。"""
    if isinstance(issue, TestFailureIssue):
        return (issue.source, issue.file or "", issue.rule, normalize_message(issue.test))
    return (issue.source, issue.file, issue.rule or "", normalize_message(issue.message))


def _map_line(old_lines: list[str], new_lines: list[str], old_line: int) -> int | None:
    """用 difflib 把旧行号映射到新行号（1 起）。"""
    if old_line < 1 or old_line > len(old_lines):
        return None
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    index = old_line - 1
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if not (i1 <= index < i2):
            continue
        if tag == "equal":
            offset = index - i1
            if offset < (j2 - j1):
                return j1 + offset + 1
            return None
        if tag == "replace":
            if j2 <= j1:
                return None
            ratio = (index - i1) / max(1, i2 - i1)
            mapped = j1 + min(j2 - j1 - 1, int(ratio * (j2 - j1)))
            return mapped + 1
        return None
    return None


def _find_context_line(new_lines: list[str], context: str | None, old_line: int) -> int | None:
    """在 new_lines 中按相邻代码内容查找唯一位置（1 起）。"""
    if not context:
        return None
    matches = [index + 1 for index, line in enumerate(new_lines) if line.strip()[:240] == context]
    if len(matches) == 1:
        return matches[0]
    if old_line in matches:
        return old_line
    return None


def _read_new_lines(root: Path, file_name: str | None) -> list[str] | None:
    if not file_name:
        return None
    path = Path(file_name)
    if not path.is_absolute():
        path = root.resolve() / path
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def _classify_change(
    old: DiagnosticIssue | TestFailureIssue,
    current: DiagnosticIssue | TestFailureIssue,
    file_contents: dict[str, str],
    root: Path,
) -> IssueChange:
    """判断同一问题在行号漂移后的变化类别：unchanged / moved / uncertain。"""
    if old.file != current.file:
        return IssueChange.UNCERTAIN
    if old.line is None or current.line is None:
        if (
            isinstance(old, TestFailureIssue)
            and isinstance(current, TestFailureIssue)
            and old.test == current.test
            and old.outcome == current.outcome
        ):
            return IssueChange.UNCHANGED
        return IssueChange.UNCERTAIN
    same_line = old.line == current.line
    old_context = old.context
    current_context = current.context
    old_text = file_contents.get(old.file or "")
    new_lines = _read_new_lines(root, current.file)
    old_lines = old_text.splitlines() if old_text is not None else None
    if old_text is not None and new_lines is not None:
        mapped = _map_line(old_lines or [], new_lines, old.line)
        if mapped == current.line:
            if old_context and current_context and old_context != current_context:
                return IssueChange.UNCERTAIN
            return IssueChange.UNCHANGED if same_line else IssueChange.MOVED
        if old_context and new_lines:
            found = _find_context_line(new_lines, old_context, old.line)
            if found == current.line:
                return IssueChange.UNCHANGED if same_line else IssueChange.MOVED
        return IssueChange.UNCERTAIN
    if same_line and (not old_context or not current_context or old_context == current_context):
        return IssueChange.UNCHANGED
    if old_context and current_context and old_context == current_context:
        return IssueChange.MOVED
    return IssueChange.UNCERTAIN


def compute_delta(
    current_issues: Sequence[DiagnosticIssue | TestFailureIssue],
    entry: BaselineEntry | None,
    *,
    root: Path,
    completed_sources: set[str],
    baseline_reason: str | None,
) -> DeltaComputation:
    """与上一轮可比基线对比，计算 new / resolved / unchanged 与每条变化。"""
    if entry is None:
        notes = (
            [f"基线不可用：{baseline_reason}；本次增量留空，不猜测新增/已解决"]
            if baseline_reason
            else []
        )
        issues = [issue.model_copy(update={"change": None}) for issue in current_issues]
        return DeltaComputation(
            issues=issues,
            counts=ExecutionCounts(total=len(issues), new=None, resolved=None, unchanged=None),
            baseline_available=False,
            baseline_snapshot=None,
            notes=notes,
        )

    old_completed = [issue for issue in entry.issues if issue.source in completed_sources]
    old_unverified = [issue for issue in entry.issues if issue.source not in completed_sources]
    candidates: dict[tuple[str, str, str, str], list[int]] = {}
    for index, issue in enumerate(old_completed):
        candidates.setdefault(_identity_key(issue), []).append(index)
    used: set[int] = set()
    updated: list[DiagnosticIssue | TestFailureIssue] = []
    new_count = 0
    uncertain_count = 0

    for issue in current_issues:
        keys = candidates.get(_identity_key(issue), [])
        available = [index for index in keys if index not in used]
        if not available:
            updated.append(issue.model_copy(update={"change": IssueChange.NEW}))
            new_count += 1
            continue
        # 同一稳定键有多条时，优先选行号/上下文最接近的旧条目
        best_index = min(
            available,
            key=lambda idx: (
                0 if old_completed[idx].line == issue.line else 10,
                0
                if not old_completed[idx].context
                or not issue.context
                or old_completed[idx].context == issue.context
                else 5,
                abs((old_completed[idx].line or 0) - (issue.line or 0)),
                idx,
            ),
        )
        used.add(best_index)
        change = _classify_change(old_completed[best_index], issue, entry.file_contents, root)
        if change is IssueChange.UNCERTAIN:
            uncertain_count += 1
        updated.append(issue.model_copy(update={"change": change}))

    resolved_issues = [issue for index, issue in enumerate(old_completed) if index not in used]
    notes: list[str] = []
    if old_unverified:
        sources = sorted({issue.source for issue in old_unverified})
        notes.append(
            f"检查未完成（{'、'.join(sources)}）的 {len(old_unverified)} 条旧问题未计入已解决；"
            "跨轮摘要不把未执行的检查计为已修复"
        )
    if uncertain_count:
        notes.append(f"{uncertain_count} 条问题无法可靠配对，标为 uncertain，不计入新增或已解决")
    counts = ExecutionCounts(
        total=len(updated),
        new=new_count,
        resolved=len(resolved_issues),
        unchanged=len(updated) - new_count,
    )
    return DeltaComputation(
        issues=updated,
        counts=counts,
        baseline_available=True,
        baseline_snapshot=entry.snapshot,
        notes=notes,
        resolved_issues=resolved_issues,
    )
