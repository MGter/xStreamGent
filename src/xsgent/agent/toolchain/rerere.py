"""Git rerere 封装：记录冲突解决方式并在隔离环境复用（设计 0024 §5 表第 7 行）。

- 在仓库中启用 ``rerere.enabled``，通过 ``git rerere`` 缓存某次冲突的解决方式（``rr-cache``）；
- 在隔离的临时 worktree 中重现同类冲突（``git -c rerere.enabled=true merge``），检测哪些冲突
  路径已被 rerere 自动套用历史解决方式，返回复用内容、证据（``git rerere status/diff`` 输出）
  并明确提示：**旧选择是否仍符合当前语义需要模型/用户确认，本工具不自动宣布语义正确**；
- 不支持 rerere 或状态异常（不是 git 仓库、git rerere 不可用、未生成缓存等）时明确报错，
  绝不静默成功；临时 worktree 用完即回收，不修改共享主线。
"""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.git_state import ensure_excluded, open_repo

RERERE_WORK_RELATIVE_DIR = Path(".xsgent") / "analysis" / "rerere" / "worktrees"
RERERE_NOTE = (
    "rerere 只是复用历史上已记录的冲突解决方式；旧选择是否仍符合当前语义需由模型/用户确认，"
    "本工具不自动宣布语义正确。"
)
MAX_EVIDENCE_CHARS = 600
MAX_RESOLUTION_PREVIEW = 1000

ERR_RERERE_NOT_GIT = "RERERE_NOT_GIT_REPO"
ERR_RERERE_UNSUPPORTED = "RERERE_UNSUPPORTED"
ERR_RERERE_CONFIG_FAILED = "RERERE_CONFIG_FAILED"
ERR_RERERE_RECORD_FAILED = "RERERE_RECORD_FAILED"
ERR_RERERE_BAD_REVISION = "RERERE_BAD_REVISION"
ERR_RERERE_WORKTREE_FAILED = "RERERE_WORKTREE_FAILED"
ERR_RERERE_INVALID = "RERERE_INVALID"
ERR_RERERE_STATE_INVALID = "RERERE_STATE_INVALID"

_CONFLICT_MARKERS = ("<<<<<<<", "=======", ">>>>>>>")


class RerereError(Exception):
    """rerere 操作错误：带稳定错误码、恢复建议与可选证据。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_action: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message
        self.next_action = next_action
        self.data = data or {}

    def to_dict(self) -> dict[str, Any]:
        """导出结构化错误信息。"""
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
            "data": self.data,
        }


@dataclass(frozen=True)
class GitResult:
    """一次 git 子命令的执行结果。"""

    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return "\n".join(part for part in (self.stdout, self.stderr) if part).strip()


def _run_git(cwd: Path, *args: str) -> GitResult:
    """在指定目录执行 git 并捕获 stdout/stderr（不抛异常，由调用方分类）。"""
    from xsgent.agent.git_state import run_internal_git

    try:
        proc = run_internal_git(
            cwd,
            *args,
            purpose="internal_mutation",
            timeout=60,
            include_author=True,
            disable_filters=True,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return GitResult(127, "", f"执行 git 失败：{exc}")
    return GitResult(proc.returncode, proc.stdout, proc.stderr)


def _clip(text: str, limit: int = MAX_EVIDENCE_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "…"


def _has_conflict_markers(text: str) -> bool:
    return any(
        line.startswith(marker) for line in text.splitlines() for marker in _CONFLICT_MARKERS
    )


class RerereRecordResult(BaseModel):
    """记录冲突解决方式的结果。"""

    recorded: bool
    paths: list[str] = Field(default_factory=list)
    cache_entries_before: int = 0
    cache_entries_after: int = 0
    rr_cache: str = ""
    rerere_status: list[str] = Field(default_factory=list)
    rerere_diff: str = ""
    note: str = ""


class RerereResolution(BaseModel):
    """一条被 rerere 复用的解决方式内容。"""

    path: str
    content_preview: str


class RerereReuseReport(BaseModel):
    """隔离 worktree 中尝试复用 rerere 缓存的结果。"""

    status: Literal["reused", "partial", "conflict_unresolved", "no_conflict"]
    into: str
    incoming: str
    into_sha: str
    incoming_sha: str
    conflicted_paths: list[str] = Field(default_factory=list)
    reused_paths: list[str] = Field(default_factory=list)
    unresolved_paths: list[str] = Field(default_factory=list)
    resolutions: list[RerereResolution] = Field(default_factory=list)
    cache_entries: int = 0
    evidence: dict[str, Any] = Field(default_factory=dict)
    note: str = RERERE_NOTE


class RerereManager:
    """封装 git rerere 的启用、记录与隔离复用。"""

    def __init__(self, root: Path, *, work_dir: Path | None = None) -> None:
        self.root = root.resolve()
        self.work_dir = work_dir

    def _require_git(self) -> None:
        probe = _run_git(self.root, "rev-parse", "--git-dir")
        if probe.returncode != 0:
            raise RerereError(
                ERR_RERERE_NOT_GIT,
                f"目录不是 git 仓库：{self.root}",
                next_action="在 git 仓库内使用 rerere 功能",
                data={"git_output": _clip(probe.output)},
            )

    def support_probe(self) -> dict[str, Any]:
        """探测当前 git 是否支持 rerere；不支持或状态异常时明确报错。"""
        self._require_git()
        probe = _run_git(self.root, "rerere", "status")
        if probe.returncode != 0:
            raise RerereError(
                ERR_RERERE_UNSUPPORTED,
                "当前 git 不支持或无法使用 rerere（git rerere status 失败）",
                next_action="使用支持 rerere 的 git 版本，或改由人工解决冲突",
                data={"git_output": _clip(probe.output)},
            )
        return {"supported": True, "status_output": _clip(probe.stdout)}

    def rr_cache_dir(self) -> Path:
        """返回 rr-cache 目录（在 worktree 下解析到共享 common dir）。"""
        result = _run_git(self.root, "rev-parse", "--git-path", "rr-cache")
        if result.returncode != 0:
            raise RerereError(
                ERR_RERERE_STATE_INVALID,
                "无法定位 rr-cache 目录",
                data={"git_output": _clip(result.output)},
            )
        raw = result.stdout.strip()
        path = Path(raw)
        if not path.is_absolute():
            path = self.root / path
        return path.resolve()

    def cache_entries(self, repo_root: Path | None = None) -> list[str]:
        """列出 rr-cache 中已缓存的冲突解决条目（含 preimage + postimage）。"""
        base = repo_root.resolve() if repo_root is not None else self.root
        result = _run_git(base, "rev-parse", "--git-path", "rr-cache")
        if result.returncode != 0:
            return []
        raw = result.stdout.strip()
        cache = Path(raw)
        if not cache.is_absolute():
            cache = base / cache
        if not cache.is_dir():
            return []
        entries: list[str] = []
        for child in sorted(cache.iterdir()):
            if child.is_dir() and (child / "preimage").exists() and (child / "postimage").exists():
                entries.append(child.name)
        return entries

    def cached_postimages(self, repo_root: Path | None = None) -> set[str]:
        """读取 rr-cache 中全部 postimage 文本，用于核对复用内容来源。"""
        base = repo_root.resolve() if repo_root is not None else self.root
        result = _run_git(base, "rev-parse", "--git-path", "rr-cache")
        if result.returncode != 0:
            return set()
        raw = result.stdout.strip()
        cache = Path(raw)
        if not cache.is_absolute():
            cache = base / cache
        if not cache.is_dir():
            return set()
        images: set[str] = set()
        for child in sorted(cache.iterdir()):
            post = child / "postimage"
            if post.is_file():
                with contextlib.suppress(OSError):
                    images.add(post.read_text(encoding="utf-8"))
        return images

    def is_enabled(self) -> bool:
        result = _run_git(self.root, "config", "--bool", "--get", "rerere.enabled")
        return result.returncode == 0 and result.stdout.strip() == "true"

    def enable(self) -> dict[str, Any]:
        """在仓库本地配置启用 rerere.enabled（先探测支持）。"""
        self.support_probe()
        result = _run_git(self.root, "config", "--local", "rerere.enabled", "true")
        if result.returncode != 0:
            raise RerereError(
                ERR_RERERE_CONFIG_FAILED,
                "启用 rerere.enabled 失败",
                next_action="检查仓库 .git/config 是否可写",
                data={"git_output": _clip(result.output)},
            )
        return {
            "enabled": self.is_enabled(),
            "rr_cache": str(self.rr_cache_dir()),
            "cache_entries": len(self.cache_entries()),
        }

    def conflicted_paths(self, repo_root: Path | None = None) -> list[str]:
        """列出当前未合并（UU 等）冲突路径。"""
        base = repo_root.resolve() if repo_root is not None else self.root
        result = _run_git(base, "diff", "--name-only", "--diff-filter=U")
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def rerere_status(self, repo_root: Path | None = None) -> list[str]:
        """返回 ``git rerere status`` 列出的待处理冲突路径。"""
        base = repo_root.resolve() if repo_root is not None else self.root
        result = _run_git(base, "rerere", "status")
        if result.returncode != 0:
            raise RerereError(
                ERR_RERERE_STATE_INVALID,
                "git rerere status 执行失败",
                data={"git_output": _clip(result.output)},
            )
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def rerere_diff(self, repo_root: Path | None = None) -> str:
        """返回 ``git rerere diff`` 输出（当前冲突与解决差异）。"""
        base = repo_root.resolve() if repo_root is not None else self.root
        result = _run_git(base, "rerere", "diff")
        if result.returncode != 0:
            raise RerereError(
                ERR_RERERE_STATE_INVALID,
                "git rerere diff 执行失败",
                data={"git_output": _clip(result.output)},
            )
        return result.stdout

    def _check_rel_path(self, raw: str) -> str:
        candidate = Path(raw)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise RerereError(
                ERR_RERERE_INVALID,
                f"冲突路径必须是仓库内相对路径：{raw!r}",
            )
        return candidate.as_posix()

    def record_resolved(
        self,
        resolutions: Mapping[str, str],
        *,
        repo_root: Path | None = None,
        stage: bool = True,
    ) -> RerereRecordResult:
        """把已解决的冲突文件写入并运行 ``git rerere`` 记录解决方式。"""
        base = repo_root.resolve() if repo_root is not None else self.root
        self.support_probe()
        if not resolutions:
            raise RerereError(
                ERR_RERERE_INVALID,
                "必须提供至少一个冲突路径的解决内容",
                next_action="提供 {冲突相对路径: 解决后内容} 映射",
            )
        before = self.cache_entries(base)
        normalized: list[str] = []
        for raw_path, content in resolutions.items():
            rel = self._check_rel_path(raw_path)
            target = (base / rel).resolve()
            try:
                target.relative_to(base)
            except ValueError as exc:
                raise RerereError(
                    ERR_RERERE_INVALID, f"冲突路径越出仓库：{raw_path!r}"
                ) from exc
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            normalized.append(rel)
        if stage:
            add = _run_git(base, "add", "--", *normalized)
            if add.returncode != 0:
                raise RerereError(
                    ERR_RERERE_RECORD_FAILED,
                    "暂存冲突解决结果失败",
                    data={"git_output": _clip(add.output)},
                )
        record = _run_git(base, "rerere")
        if record.returncode != 0:
            raise RerereError(
                ERR_RERERE_RECORD_FAILED,
                "git rerere 记录解决方式失败",
                next_action="确认冲突路径已解决并暂存后再运行记录",
                data={"git_output": _clip(record.output)},
            )
        after = self.cache_entries(base)
        if len(after) <= len(before):
            raise RerereError(
                ERR_RERERE_RECORD_FAILED,
                "git rerere 未生成新的 rr-cache 记录（状态异常，不视为记录成功）",
                next_action="确认当前存在未提交的冲突解决且 rr-cache 目录可写",
                data={
                    "git_output": _clip(record.output),
                    "cache_entries_before": len(before),
                    "cache_entries_after": len(after),
                },
            )
        return RerereRecordResult(
            recorded=True,
            paths=normalized,
            cache_entries_before=len(before),
            cache_entries_after=len(after),
            rr_cache=str(self.rr_cache_dir()),
            rerere_status=self.rerere_status(base),
            rerere_diff=_clip(self.rerere_diff(base)),
            note="解决方式已记入 rr-cache；后续相同冲突会在隔离环境中尝试复用，"
            "旧选择是否仍符合当前语义仍需模型/用户确认。",
        )

    def resolve_with_strategy(
        self,
        strategy: Literal["ours", "theirs"],
        *,
        repo_root: Path | None = None,
    ) -> RerereRecordResult:
        """按 ours/theirs 解决当前全部冲突并记录（便于演示与确定性测试）。"""
        base = repo_root.resolve() if repo_root is not None else self.root
        paths = self.conflicted_paths(base)
        if not paths:
            raise RerereError(
                ERR_RERERE_STATE_INVALID,
                "当前没有可解决的冲突路径",
                next_action="先制造合并冲突再调用记录",
            )
        resolutions: dict[str, str] = {}
        for path in paths:
            checkout = _run_git(base, "checkout", f"--{strategy}", "--", path)
            if checkout.returncode != 0:
                raise RerereError(
                    ERR_RERERE_RECORD_FAILED,
                    f"按 {strategy} 解决冲突 {path} 失败",
                    data={"git_output": _clip(checkout.output)},
                )
            file_path = base / path
            content = file_path.read_text(encoding="utf-8", errors="replace")
            resolutions[path] = content
        return self.record_resolved(resolutions, repo_root=base)

    def _resolve_sha(self, ref: str) -> str:
        if not ref.strip():
            raise RerereError(ERR_RERERE_BAD_REVISION, "引用为空")
        result = _run_git(self.root, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if result.returncode != 0 or not result.stdout.strip():
            raise RerereError(
                ERR_RERERE_BAD_REVISION,
                f"无法解析引用：{ref}",
                next_action="确认 into/incoming 引用存在且为提交",
                data={"git_output": _clip(result.output)},
            )
        return result.stdout.strip()

    def reuse_merge(
        self,
        into: str,
        incoming: str,
    ) -> RerereReuseReport:
        """在隔离临时 worktree 中合并 incoming 到 into，检测 rerere 缓存复用。"""
        self.support_probe()
        into_sha = self._resolve_sha(into)
        incoming_sha = self._resolve_sha(incoming)
        repo = open_repo(self.root, allow_shadow=False)
        if repo is not None:
            ensure_excluded(repo, "/.xsgent/")
        parent = self.work_dir or (self.root / RERERE_WORK_RELATIVE_DIR)
        parent.mkdir(parents=True, exist_ok=True)
        worktree = parent / f"rerere-{uuid.uuid4().hex[:8]}"
        add = _run_git(self.root, "worktree", "add", "--detach", str(worktree), into_sha)
        if add.returncode != 0:
            raise RerereError(
                ERR_RERERE_WORKTREE_FAILED,
                "创建隔离 worktree 失败",
                next_action="检查 git worktree 状态后重试",
                data={"git_output": _clip(add.output)},
            )
        try:
            merge = _run_git(
                worktree,
                "-c",
                "rerere.enabled=true",
                "merge",
                "--no-edit",
                incoming_sha,
            )
            conflicted = self.conflicted_paths(worktree)
            if merge.returncode == 0:
                return RerereReuseReport(
                    status="no_conflict",
                    into=into,
                    incoming=incoming,
                    into_sha=into_sha,
                    incoming_sha=incoming_sha,
                    cache_entries=len(self.cache_entries(self.root)),
                    evidence={"merge_exit_code": 0, "merge_output": _clip(merge.output)},
                    note="合并没有冲突，无需复用 rerere 缓存。" + RERERE_NOTE,
                )
            if not conflicted:
                raise RerereError(
                    ERR_RERERE_STATE_INVALID,
                    "合并失败但未产生冲突路径（状态异常，不视为可复用成功）",
                    next_action="检查合并失败原因（如无关历史或工作区脏状态）",
                    data={
                        "merge_exit_code": merge.returncode,
                        "git_output": _clip(merge.output),
                    },
                )
            postimages = self.cached_postimages(self.root)
            reused: list[str] = []
            unresolved: list[str] = []
            resolutions: list[RerereResolution] = []
            matched_paths: list[str] = []
            for path in conflicted:
                target = worktree / path
                if not target.is_file():
                    unresolved.append(path)
                    continue
                content = target.read_text(encoding="utf-8", errors="replace")
                if _has_conflict_markers(content):
                    unresolved.append(path)
                    continue
                reused.append(path)
                if content in postimages:
                    matched_paths.append(path)
                resolutions.append(
                    RerereResolution(
                        path=path, content_preview=content[:MAX_RESOLUTION_PREVIEW]
                    )
                )
            status: Literal["reused", "partial", "conflict_unresolved", "no_conflict"]
            if reused and not unresolved:
                status = "reused"
                status_note = (
                    f"已在隔离 worktree 中复用 rerere 记录的解决方式（{reused}）；"
                    "请确认旧选择仍符合当前语义。"
                )
            elif reused and unresolved:
                status = "partial"
                status_note = (
                    f"部分冲突已由 rerere 复用（{reused}），仍有未解决冲突（{unresolved}）"
                    "需要模型/用户处理。"
                )
            else:
                status = "conflict_unresolved"
                status_note = (
                    f"未找到可复用的已记录解决方式，冲突路径 {unresolved} 仍需模型/用户解决。"
                )
            return RerereReuseReport(
                status=status,
                into=into,
                incoming=incoming,
                into_sha=into_sha,
                incoming_sha=incoming_sha,
                conflicted_paths=conflicted,
                reused_paths=reused,
                unresolved_paths=unresolved,
                resolutions=resolutions,
                cache_entries=len(self.cache_entries(self.root)),
                evidence={
                    "merge_exit_code": merge.returncode,
                    "merge_output": _clip(merge.output),
                    "rerere_status": self.rerere_status(worktree),
                    "rerere_diff": _clip(self.rerere_diff(worktree)),
                    "cache_postimage_matched": matched_paths,
                },
                note=status_note + RERERE_NOTE,
            )
        finally:
            _run_git(self.root, "worktree", "remove", "--force", str(worktree))
            _run_git(self.root, "worktree", "prune")
            if worktree.exists():
                shutil.rmtree(worktree, ignore_errors=True)
