"""只读 worktree 分支树聚合服务（设计 0027 §4.1 L3）。

把 ``WorktreeStore`` 的元记录、主工作区提交线与 worktree 分支的实时 git 状态聚合成
一份线协议可直接序列化的 camelCase 字典：

- 批量读取主干提交、现存 ``refs/heads/xsgent/*`` 与对象存在性，避免逐条子进程风暴；
- 所有只读 git 子进程均使用 ``isolate=True`` 与 ``check=False``，不抢仓库锁、不抛错；
- 进程内按 ``(repo_root, include_all, main_limit, branch_limit)`` 缓存，指纹由 ``HEAD`` /
  ``refs/heads/xsgent/*`` / 元 JSON stat 组成，快照含 ``active`` 树时额外施加 2 秒 TTL；
- 返回前深拷贝快照，``annotate_branch_tree`` 再按会话浅拷贝标注 ``inCurrentSession``，
  保证共享缓存不被调用方污染。
"""

from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xsgent.agent.git_state import WORKTREE_DIR, Repo, git_available, open_repo
from xsgent.agent.worktrees import WorktreeRecord, WorktreeStore

_COMMIT_FORMAT = "%H%x1f%h%x1f%P%x1f%ct%x1f%s"
_ACTIVE_TTL_SECONDS = 2.0
_MAIN_LIMIT_MIN, _MAIN_LIMIT_MAX = 1, 100
_BRANCH_LIMIT_MIN, _BRANCH_LIMIT_MAX = 1, 200
_HIDDEN_STATES = frozenset({"merged", "discarded"})
_SYNTHETIC_BASE_PREFIX = "xsgent worktree base"
_VALID_OBJECT_TYPES = frozenset({"commit", "tree", "blob", "tag"})
_STATUS_PRIORITY: dict[str, int] = {
    "active": 0,
    "committed": 1,
    "merging": 2,
    "conflict": 3,
    "broken": 4,
    "recovery_required": 1,
    "verify_failed": 2,
    "merged": 5,
    "discarded": 6,
    "creating": 7,
}


@dataclass
class _CacheEntry:
    fingerprint: tuple[Any, ...]
    built_at: float
    has_active: bool
    tree: dict[str, Any]


_CACHE_LOCK = threading.Lock()
_CACHE_MAX_ENTRIES = 64
_CACHE: OrderedDict[tuple[str, bool, int, int], _CacheEntry] = OrderedDict()


def _clamp(value: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = low
    return max(low, min(number, high))


def _unavailable(reason: str, message: str) -> dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "message": message,
        "main": None,
        "hiddenCount": 0,
        "pruneCandidates": 0,
        "branches": [],
    }


def _read_git(repo: Repo, *args: str, input_text: str | None = None) -> str:
    """只读 git 调用统一入口：``check=False`` + ``isolate=True``，任何异常降级为空串。"""
    try:
        return repo.run(*args, check=False, isolate=True, input_text=input_text)
    except Exception:
        return ""


def _parse_commit_output(output: str) -> list[dict[str, Any]]:
    commits: list[dict[str, Any]] = []
    for raw_line in output.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        parts = line.split("\x1f", 4)
        if len(parts) < 5:
            continue
        sha, short, parents_raw, ts_raw, subject = parts
        sha = sha.strip()
        if not sha:
            continue
        parents = [p for p in parents_raw.split() if p]
        try:
            ts = int(ts_raw)
        except ValueError:
            ts = 0
        commits.append(
            {
                "sha": sha,
                "short": short.strip() or sha[:7],
                "subject": subject.rstrip("\r\n"),
                "ts": ts,
                "isMerge": len(parents) > 1,
            }
        )
    return commits


def _parse_branch_heads(output: str) -> dict[str, str]:
    heads: dict[str, str] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if "\t" not in line:
            continue
        name, _, sha = line.partition("\t")
        name = name.strip()
        sha = sha.strip()
        if name and sha:
            heads[name] = sha
    return heads


def _parse_porcelain_files(porcelain: str) -> list[str]:
    files: list[str] = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.rsplit(" -> ", 1)[-1].strip()
        path = path.strip('"')
        if path and path not in files:
            files.append(path)
    return files


def _batch_object_types(repo: Repo, shas: list[str]) -> dict[str, str]:
    unique = list(dict.fromkeys(sha for sha in shas if sha))
    if not unique:
        return {}
    out = _read_git(
        repo,
        "cat-file",
        "--batch-check=%(objecttype)",
        input_text="\n".join(unique) + "\n",
    )
    lines = out.splitlines()
    types: dict[str, str] = {}
    for idx, sha in enumerate(unique):
        line = lines[idx].strip() if idx < len(lines) else ""
        types[sha] = line if line in _VALID_OBJECT_TYPES else "missing"
    return types


def _batch_subjects(repo: Repo, shas: list[str]) -> dict[str, str]:
    unique = list(dict.fromkeys(sha for sha in shas if sha))
    if not unique:
        return {}
    out = _read_git(
        repo,
        "log",
        "--no-walk=unsorted",
        "--format=%H%x1f%s",
        "--stdin",
        input_text="\n".join(unique) + "\n",
    )
    subjects: dict[str, str] = {}
    for line in out.splitlines():
        sha, sep, subject = line.partition("\x1f")
        sha = sha.strip()
        if sep and sha:
            subjects[sha] = subject.rstrip("\r\n")
    return subjects


def _meta_stat(meta_dir: Path) -> tuple[tuple[str, int, int], ...]:
    try:
        if not meta_dir.is_dir():
            return ()
        paths = sorted(meta_dir.glob("*.json"), key=lambda p: p.name)
    except OSError:
        return ()
    entries: list[tuple[str, int, int]] = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append((path.name, stat.st_mtime_ns, stat.st_size))
    return tuple(entries)


def _worktree_head(path: Path) -> str | None:
    try:
        if not path.is_dir():
            return None
        out = (
            Repo(path).run("rev-parse", "--verify", "-q", "HEAD", check=False, isolate=True).strip()
        )
        return out or None
    except Exception:
        return None


def _worktree_dirty_files(path: Path) -> list[str]:
    try:
        if not path.is_dir():
            return []
        out = Repo(path).run("status", "--porcelain", "-uall", check=False, isolate=True)
        return _parse_porcelain_files(out)
    except Exception:
        return []


def _is_commit(object_types: dict[str, str], sha: str | None) -> bool:
    return bool(sha) and object_types.get(str(sha)) == "commit"


def _checkpoint_commit(record: WorktreeRecord) -> str:
    checkpoint = record.applied_checkpoint
    if not isinstance(checkpoint, dict):
        return ""
    commit = checkpoint.get("commit")
    return str(commit).strip() if commit else ""


def _owner_text(owner: dict[str, Any], key: str) -> str | None:
    value = owner.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _sort_records(records: list[WorktreeRecord]) -> list[WorktreeRecord]:
    """按状态优先级升序、同状态 ``createdAt`` 降序、再按 ``worktreeId`` 升序。"""
    ordered = sorted(records, key=lambda rec: rec.id)
    ordered.sort(key=lambda rec: rec.created_at or "", reverse=True)
    ordered.sort(key=lambda rec: _STATUS_PRIORITY.get(rec.state, len(_STATUS_PRIORITY)))
    return ordered


def _effective_head(record: WorktreeRecord, branch_heads: dict[str, str]) -> str | None:
    candidate: Any = branch_heads.get(record.branch)
    if not candidate and record.state == "active":
        candidate = _worktree_head(Path(record.path))
    if not candidate:
        candidate = record.head_commit
    if not candidate:
        candidate = record.base_commit
    text = str(candidate).strip() if candidate else ""
    return text or None


def _build_branch_entry(
    repo: Repo,
    record: WorktreeRecord,
    *,
    head_commit: str | None,
    object_types: dict[str, str],
    subjects: dict[str, str],
    main_head: str,
    main_shas: set[str],
    row: dict[str, Any],
    branch_limit: int,
) -> dict[str, Any]:
    base_commit = str(record.base_commit or "")
    base_is_commit = _is_commit(object_types, base_commit)
    head_is_commit = _is_commit(object_types, head_commit)
    base_is_synthetic = base_is_commit and subjects.get(base_commit, "").startswith(
        _SYNTHETIC_BASE_PREFIX
    )

    fork_point: str | None = None
    if head_is_commit and head_commit:
        fork_point = _read_git(repo, "merge-base", main_head, head_commit).strip() or None
    if fork_point is None and base_is_commit:
        if base_is_synthetic:
            parent = _read_git(repo, "rev-parse", "--verify", "-q", f"{base_commit}^").strip()
            fork_point = parent or base_commit
        else:
            fork_point = base_commit
    commits_unavailable = fork_point is None
    fork_in_window = fork_point is not None and fork_point in main_shas

    commits: list[dict[str, Any]] = []
    omitted_commits = 0
    if base_is_commit and head_is_commit and base_commit and head_commit:
        if head_commit == base_commit:
            commits = []
        else:
            total_out = _read_git(
                repo, "rev-list", "--count", f"{base_commit}..{head_commit}"
            ).strip()
            try:
                total = int(total_out)
            except ValueError:
                total = 0
            commits = _parse_commit_output(
                _read_git(
                    repo,
                    "log",
                    "--topo-order",
                    "--no-color",
                    f"-n{branch_limit}",
                    f"--format={_COMMIT_FORMAT}",
                    f"{base_commit}..{head_commit}",
                )
            )
            omitted_commits = max(0, total - len(commits))
    else:
        commits = []
        omitted_commits = 0
        commits_unavailable = True

    dirty_files: list[str] = []
    if record.state == "active":
        dirty_files = _worktree_dirty_files(Path(record.path))

    applied_checkpoint = (
        record.applied_checkpoint if isinstance(record.applied_checkpoint, dict) else None
    )
    applied_main_head: str | None = None
    applied_main_head_inferred = False
    if record.applied_main_head:
        applied_main_head = str(record.applied_main_head)
    elif record.state == "merged" and applied_checkpoint is not None:
        checkpoint_commit = str(applied_checkpoint.get("commit") or "").strip()
        if checkpoint_commit and _is_commit(object_types, checkpoint_commit):
            parent = _read_git(repo, "rev-parse", "--verify", "-q", f"{checkpoint_commit}^").strip()
            if parent:
                applied_main_head = parent
                applied_main_head_inferred = True

    owner = record.owner if isinstance(record.owner, dict) else {}
    label = _owner_text(owner, "label") or record.id

    return {
        "worktreeId": record.id,
        "branch": record.branch,
        "state": record.state,
        "baseCommit": record.base_commit,
        "headCommit": head_commit,
        "baseSource": record.base_source,
        "baseIsSynthetic": base_is_synthetic,
        "forkPoint": fork_point,
        "forkInWindow": fork_in_window,
        "dirty": bool(dirty_files),
        "dirtyFiles": dirty_files,
        "commitsUnavailable": commits_unavailable,
        "omittedCommits": omitted_commits,
        "commits": commits,
        "sessionId": _owner_text(owner, "session_id"),
        "inCurrentSession": False,
        "childId": _owner_text(owner, "child_id"),
        "taskId": _owner_text(owner, "task_id"),
        "label": label,
        "writeScopes": list(record.write_scopes or []),
        "appliedMainHead": applied_main_head,
        "appliedMainHeadInferred": applied_main_head_inferred,
        "appliedCheckpoint": applied_checkpoint,
        "changedFiles": _safe_int(row.get("changed_count")),
        "linesAdded": _safe_int(row.get("lines_added")),
        "linesDeleted": _safe_int(row.get("lines_deleted")),
        "overlaps": bool(row.get("overlaps", False)),
        "dirtyOverlaps": list(row.get("dirty_overlaps") or []),
        "siblingOverlaps": list(row.get("sibling_overlaps") or []),
        "compositionCheck": dict(record.composition_check)
        if isinstance(record.composition_check, dict)
        else None,
        "createdAt": record.created_at or "",
    }


def _build_with_repo(
    repo: Repo, *, include_all: bool, main_limit: int, branch_limit: int
) -> dict[str, Any]:
    main_head = _read_git(repo, "rev-parse", "--verify", "-q", "HEAD").strip()
    if not main_head:
        return _unavailable("empty_repo", "仓库还没有任何提交，无法生成分支树")
    branch_heads = _parse_branch_heads(
        _read_git(
            repo,
            "for-each-ref",
            "refs/heads/xsgent/",
            "--format=%(refname:short)%09%(objectname)",
        )
    )
    meta_stat = _meta_stat(Path(repo.root) / WORKTREE_DIR)
    key = (str(repo.root), include_all, main_limit, branch_limit)
    fingerprint = (main_head, tuple(sorted(branch_heads.items())), meta_stat)
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if (
            entry is not None
            and entry.fingerprint == fingerprint
            and (not entry.has_active or time.monotonic() < entry.built_at + _ACTIVE_TTL_SECONDS)
        ):
            _CACHE.move_to_end(key)
            return copy.deepcopy(entry.tree)

    ref_name = _read_git(repo, "symbolic-ref", "--short", "-q", "HEAD").strip()
    ref = ref_name or "HEAD"
    detached = not ref_name
    main_commits = _parse_commit_output(
        _read_git(
            repo,
            "log",
            "--topo-order",
            "--no-color",
            f"-n{main_limit}",
            f"--format={_COMMIT_FORMAT}",
            "HEAD",
        )
    )
    main_shas = {str(commit["sha"]) for commit in main_commits}

    store = WorktreeStore(repo.root)
    try:
        records = store.list_records()
    except Exception:
        records = []
    try:
        rows = store.list(include_all=True)
    except Exception:
        rows = []
    rows_by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("id") is not None:
            rows_by_id[str(row["id"])] = row

    visible = (
        list(records)
        if include_all
        else [rec for rec in records if rec.state not in _HIDDEN_STATES]
    )
    hidden_count = 0 if include_all else len(records) - len(visible)
    # 统计可安全清理的工作树（已合入/已丢弃/失联记录 + 无元数据的孤儿目录）
    known_ids = {rec.id for rec in records}
    prune_candidates = sum(1 for rec in records if rec.state in ("merged", "discarded", "broken"))
    wt_base = Path(repo.root) / WORKTREE_DIR
    if wt_base.is_dir():
        try:
            for child in wt_base.iterdir():
                if child.is_dir() and child.name not in known_ids:
                    prune_candidates += 1
        except OSError:
            pass
    ordered = _sort_records(visible)

    heads: dict[str, str | None] = {}
    shas: list[str] = []
    for record in ordered:
        head = _effective_head(record, branch_heads)
        heads[record.id] = head
        for candidate in (record.base_commit, head, _checkpoint_commit(record)):
            if candidate:
                shas.append(str(candidate))
    object_types = _batch_object_types(repo, shas)
    subjects = _batch_subjects(
        repo,
        [str(rec.base_commit) for rec in ordered if _is_commit(object_types, rec.base_commit)],
    )
    branches = [
        _build_branch_entry(
            repo,
            record,
            head_commit=heads[record.id],
            object_types=object_types,
            subjects=subjects,
            main_head=main_head,
            main_shas=main_shas,
            row=rows_by_id.get(record.id) or {},
            branch_limit=branch_limit,
        )
        for record in ordered
    ]

    tree: dict[str, Any] = {
        "available": True,
        "reason": None,
        "message": None,
        "main": {
            "ref": ref,
            "head": main_head,
            "detached": detached,
            "commits": main_commits,
        },
        "hiddenCount": hidden_count,
        "pruneCandidates": prune_candidates,
        "branches": branches,
    }
    has_active = any(branch["state"] == "active" for branch in branches)
    built_at = time.monotonic()
    with _CACHE_LOCK:
        _CACHE[key] = _CacheEntry(
            fingerprint=fingerprint,
            built_at=built_at,
            has_active=has_active,
            tree=tree,
        )
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX_ENTRIES:
            _CACHE.popitem(last=False)
    return copy.deepcopy(tree)


def build_branch_tree(
    root: Path | str,
    *,
    include_all: bool = False,
    main_limit: int = 20,
    branch_limit: int = 50,
) -> dict[str, Any]:
    """构建只读 worktree 分支树（返回线协议 camelCase 字典；不污染 ``inCurrentSession``）。"""
    include_all = bool(include_all)
    main_limit = _clamp(main_limit, _MAIN_LIMIT_MIN, _MAIN_LIMIT_MAX)
    branch_limit = _clamp(branch_limit, _BRANCH_LIMIT_MIN, _BRANCH_LIMIT_MAX)
    try:
        if not git_available():
            return _unavailable("git_unavailable", "未找到 git，无法读取分支树")
        repo = open_repo(Path(root), allow_shadow=False)
        if repo is None:
            return _unavailable("not_git_repo", "当前工作区不是 git 仓库，无法生成分支树")
        return _build_with_repo(
            repo,
            include_all=include_all,
            main_limit=main_limit,
            branch_limit=branch_limit,
        )
    except Exception as exc:  # 兜底：分支树视图任何情况下都不应抛异常
        return _unavailable("internal_error", f"构建分支树失败：{exc}")


def annotate_branch_tree(tree: dict[str, Any], session_id: str) -> dict[str, Any]:
    """浅拷贝 tree 与每个 branch，把 ``inCurrentSession`` 标为 ``sessionId == session_id``。"""
    annotated = dict(tree)
    branches: list[dict[str, Any]] = []
    for branch in tree.get("branches") or []:
        if not isinstance(branch, dict):
            continue
        copied = dict(branch)
        copied["inCurrentSession"] = copied.get("sessionId") == session_id
        branches.append(copied)
    annotated["branches"] = branches
    return annotated


def clear_branch_tree_cache() -> None:
    """清空进程内缓存（测试用）。"""
    with _CACHE_LOCK:
        _CACHE.clear()
