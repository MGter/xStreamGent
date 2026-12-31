"""设计 0030 §4 P0-1：分支现场清单（handoff）与只读校验。

清单只保存工作区相对路径、摘要与引用，不复制文件内容、不写源码/命令/密钥。
持久化沿用工作区隔离的 ``.xsgent/handoffs/``：临时文件 + 原子替换，按 run 保留递增 revision。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xsgent.agent.git_state import ensure_excluded, open_repo

HANDOFF_SCHEMA_V = 1
HANDOFF_RELATIVE_DIR = Path(".xsgent") / "handoffs"
MAX_UNTRACKED_FILES = 2000
_TRACKED_ID_RE = re.compile(r"^h-(\d+)$")
_REVISION_RE = re.compile(r"^rev-(\d+)\.json$")


class HandoffError(Exception):
    """交接清单保存/读取失败（磁盘满、权限、损坏等）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message


@dataclass
class HandoffManifest:
    """一次分支 run 的恢复现场清单（字段与设计 0030 示例保持一致）。"""

    handoff_id: str
    run_id: str
    revision: int = 1
    schema_v: int = HANDOFF_SCHEMA_V
    task_id: str | None = None
    worktree_id: str | None = None
    base_commit: str | None = None
    head: str | None = None
    dirty_digest: str | None = None
    changed_paths: list[str] = field(default_factory=list)
    untracked_manifest_ref: str | None = None
    checkpoint_ref: str | None = None
    verification_refs: list[str] = field(default_factory=list)
    pending_acceptance: list[str] = field(default_factory=list)
    inflight_effects: list[str] = field(default_factory=list)
    lease_epoch: int = 0
    elapsed_ms: int = 0
    remaining_ms: int = 0
    settled: bool = False
    pending_settlement: bool = False
    policy_version: int = 1
    saved_at: str | None = None
    limitations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HandoffManifest:
        known = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in known}
        manifest = cls(**filtered)  # type: ignore[arg-type]
        manifest.schema_v = int(manifest.schema_v)
        manifest.revision = max(1, int(manifest.revision))
        return manifest


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_worktree_state(root: Path) -> dict[str, Any]:
    """只读采集工作树 HEAD、脏摘要、改动路径与未跟踪文件清单。"""
    root = root.resolve()
    if not root.is_dir():
        return {
            "supported": False,
            "missing": True,
            "head": None,
            "dirty_digest": None,
            "changed_paths": [],
            "untracked": [],
            "limitations": ["工作树目录不存在"],
        }
    repo = open_repo(root, allow_shadow=False)
    if repo is None:
        return {
            "supported": False,
            "missing": False,
            "head": None,
            "dirty_digest": None,
            "changed_paths": [],
            "untracked": [],
            "limitations": ["非 git 工作树，无法采集提交与脏摘要"],
        }
    head = (
        repo.run("rev-parse", "--verify", "-q", "HEAD", check=False, isolate=True).strip() or None
    )
    status = repo.run("status", "--porcelain=v1", "-uall", check=False, isolate=True)
    changed: list[str] = []
    untracked_paths: list[str] = []
    for line in status.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        raw_path = line[3:]
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        rel = raw_path.strip().strip('"').replace("\\", "/")
        if not rel:
            continue
        if code == "??":
            untracked_paths.append(rel)
        if rel not in changed:
            changed.append(rel)
    untracked: list[dict[str, Any]] = []
    for rel in sorted(untracked_paths):
        path = (root / rel).resolve()
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
            sha = _hash_file(path)
        except OSError:
            continue
        untracked.append({"path": rel, "size": size, "sha256": sha})
        if len(untracked) >= MAX_UNTRACKED_FILES:
            break
    if head:
        diff = repo.run("diff", "HEAD", "--binary", check=False, isolate=True)
    else:
        diff = repo.run("diff", "--cached", "--binary", check=False, isolate=True)
    hasher = hashlib.sha256()
    hasher.update(diff.encode("utf-8", errors="replace"))
    for item in untracked:
        hasher.update(f"\0{item['path']}\0{item['size']}\0{item['sha256']}".encode())
    limitations: list[str] = []
    if len(untracked_paths) > MAX_UNTRACKED_FILES:
        limitations.append(
            f"未跟踪文件超过 {MAX_UNTRACKED_FILES} 项，仅记录前 {MAX_UNTRACKED_FILES} 项"
        )
    return {
        "supported": True,
        "missing": False,
        "head": head,
        "dirty_digest": hasher.hexdigest(),
        "changed_paths": sorted(changed),
        "untracked": untracked,
        "limitations": limitations,
    }


class HandoffStore:
    """交接清单持久化：``<root>/.xsgent/handoffs/h-N/rev-R.json``（原子替换）。"""

    def __init__(self, root: Path, *, directory: Path | None = None) -> None:
        self.root = root.resolve()
        from xsgent.paths import workspace_runtime_dir

        self.directory = directory or (workspace_runtime_dir(self.root) / "handoffs")

    def _ensure_excluded(self) -> None:
        repo = open_repo(self.root, allow_shadow=False)
        if repo is not None:
            with contextlib.suppress(Exception):
                ensure_excluded(repo, "/.xsgent/")

    def next_handoff_id(self) -> str:
        max_index = 0
        if self.directory.is_dir():
            for item in self.directory.iterdir():
                if not item.is_dir():
                    continue
                match = _TRACKED_ID_RE.match(item.name)
                if match:
                    max_index = max(max_index, int(match.group(1)))
        return f"h-{max_index + 1}"

    def reserve_handoff_id(self) -> str:
        """Atomically reserve a unique ID even when branches share a root."""
        self.directory.mkdir(parents=True, exist_ok=True)
        self._ensure_excluded()
        while True:
            handoff_id = self.next_handoff_id()
            try:
                self._handoff_dir(handoff_id).mkdir()
                return handoff_id
            except FileExistsError:
                continue

    def _handoff_dir(self, handoff_id: str) -> Path:
        if not re.fullmatch(r"h-\d+", handoff_id):
            raise HandoffError("HANDOFF_INVALID_ID", f"非法 handoff_id：{handoff_id!r}")
        return self.directory / handoff_id

    def revisions(self, handoff_id: str) -> list[int]:
        directory = self._handoff_dir(handoff_id)
        if not directory.is_dir():
            return []
        out: list[int] = []
        for item in directory.glob("rev-*.json"):
            match = _REVISION_RE.match(item.name)
            if match:
                out.append(int(match.group(1)))
        return sorted(out)

    def next_revision(self, handoff_id: str) -> int:
        revs = self.revisions(handoff_id)
        return (revs[-1] + 1) if revs else 1

    def _atomic_write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    def _ref_for(self, path: Path) -> str:
        with contextlib.suppress(ValueError):
            return str(path.relative_to(self.root))
        return str(path)

    def save(
        self,
        manifest: HandoffManifest,
        *,
        untracked: list[dict[str, Any]] | None = None,
    ) -> str:
        """原子保存清单；返回可重新定位的 manifest_ref。失败抛 HandoffError。"""
        self._ensure_excluded()
        manifest.schema_v = HANDOFF_SCHEMA_V
        manifest.revision = max(1, int(manifest.revision))
        manifest.saved_at = datetime.now(UTC).isoformat(timespec="seconds")
        directory = self._handoff_dir(manifest.handoff_id)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if untracked:
                untracked_path = directory / f"rev-{manifest.revision}.untracked.json"
                self._atomic_write_json(untracked_path, {"files": untracked})
                manifest.untracked_manifest_ref = self._ref_for(untracked_path)
            manifest_path = directory / f"rev-{manifest.revision}.json"
            self._atomic_write_json(manifest_path, manifest.to_dict())
        except OSError as exc:
            raise HandoffError("HANDOFF_SAVE_FAILED", str(exc)) from exc
        return self._ref_for(manifest_path)

    def resolve_ref(self, ref: str) -> Path:
        path = Path(ref)
        if not path.is_absolute():
            path = self.root / path
        return path

    def load(self, ref_or_id: str, revision: int | None = None) -> HandoffManifest:
        if ref_or_id.startswith("h-") and "/" not in ref_or_id:
            revs = self.revisions(ref_or_id)
            if not revs:
                raise HandoffError("HANDOFF_NOT_FOUND", f"没有 handoff {ref_or_id}")
            rev = revision if revision is not None else revs[-1]
            path = self._handoff_dir(ref_or_id) / f"rev-{rev}.json"
        else:
            path = self.resolve_ref(ref_or_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HandoffError("HANDOFF_LOAD_FAILED", str(exc)) from exc
        if not isinstance(data, dict):
            raise HandoffError("HANDOFF_INVALID", "清单内容不是 JSON 对象")
        return HandoffManifest.from_dict(data)


def verify_manifest(manifest: HandoffManifest, root: Path) -> dict[str, Any]:
    """只读核对当前工作树与清单：HEAD/脏摘要不符或工作树丢失即 stale。"""
    state = collect_worktree_state(root)
    reasons: list[str] = []
    if state.get("missing"):
        reasons.append("worktree_missing")
    elif not state.get("supported"):
        reasons.append("worktree_unsupported")
    else:
        if manifest.head and state.get("head") != manifest.head:
            reasons.append("head_mismatch")
        if manifest.dirty_digest and state.get("dirty_digest") != manifest.dirty_digest:
            reasons.append("dirty_mismatch")
    return {
        "ok": not reasons,
        "state": "valid" if not reasons else "stale",
        "reasons": reasons,
        "current": state,
    }


def build_manifest(
    *,
    handoff_id: str,
    run_id: str,
    revision: int,
    root: Path,
    task_id: str | None = None,
    worktree_id: str | None = None,
    base_commit: str | None = None,
    checkpoint_ref: str | None = None,
    verification_refs: list[str] | None = None,
    pending_acceptance: list[str] | None = None,
    inflight_effects: list[str] | None = None,
    lease_epoch: int = 0,
    elapsed_ms: int = 0,
    remaining_ms: int = 0,
    settled: bool = False,
    pending_settlement: bool = False,
    policy_version: int = 1,
) -> tuple[HandoffManifest, list[dict[str, Any]]]:
    """只读采集工作树并构造清单（不写任何内容）。"""
    state = collect_worktree_state(root)
    manifest = HandoffManifest(
        handoff_id=handoff_id,
        run_id=run_id,
        revision=revision,
        task_id=task_id,
        worktree_id=worktree_id,
        base_commit=base_commit,
        head=state.get("head"),
        dirty_digest=state.get("dirty_digest"),
        changed_paths=list(state.get("changed_paths") or []),
        checkpoint_ref=checkpoint_ref,
        verification_refs=list(verification_refs or []),
        pending_acceptance=list(pending_acceptance or []),
        inflight_effects=list(inflight_effects or []),
        lease_epoch=lease_epoch,
        elapsed_ms=max(0, int(elapsed_ms)),
        remaining_ms=max(0, int(remaining_ms)),
        settled=settled,
        pending_settlement=pending_settlement,
        policy_version=policy_version,
        limitations=list(state.get("limitations") or []),
    )
    return manifest, list(state.get("untracked") or [])
