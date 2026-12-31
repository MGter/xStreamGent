"""任务租约与代次控制（设计 0024 §6 表第 1 行）。

参考 ``session.py`` 的 :class:`SessionLease` 风格，但这里是**任务级租约**：领取任务时分配
``lease_id / holder / epoch / 到期时间``，支持续约与过期后重新分配；重新分配时代次（epoch）
递增。提交候选或写入检查点前必须校验当前租约代次，**拒收失效实例（旧代次 / 已过期）的新写入**。

时间可注入（``clock``），测试无需真实等待即可模拟“子 Agent 退出 → 租约到期 → 重新分配”。
租约状态原子持久化在工作区 ``.xsgent/task-leases.json``，不污染主工作区。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from xsgent.agent.git_state import ensure_excluded, open_repo
from xsgent.agent.worktrees import atomic_write_json

LEASE_SCHEMA_VERSION = 1
LEASE_RELATIVE_PATH = Path(".xsgent") / "task-leases.json"
DEFAULT_LEASE_SECONDS = 300.0

ERR_LEASE_LOAD_FAILED = "LEASE_LOAD_FAILED"
ERR_LEASE_HELD = "LEASE_HELD"
ERR_LEASE_NOT_FOUND = "LEASE_NOT_FOUND"
ERR_LEASE_EXPIRED = "LEASE_EXPIRED"
ERR_LEASE_STALE_EPOCH = "LEASE_STALE_EPOCH"
ERR_LEASE_HOLDER_MISMATCH = "LEASE_HOLDER_MISMATCH"
ERR_LEASE_INVALID = "LEASE_INVALID"

Clock = Callable[[], datetime]


class LeaseError(Exception):
    """任务租约错误：带稳定错误码、恢复建议与结构化数据。"""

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

    def to_tool_message(self) -> str:
        """生成给模型看的紧凑错误文本。"""
        text = f"错误：{self.code}：{self.message}"
        if self.next_action:
            text += f" 建议：{self.next_action}"
        return text


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _parse_iso(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class TaskLease(BaseModel):
    """一次任务领取的租约记录（含代次与到期时间）。"""

    task_id: str
    lease_id: str
    holder: str
    epoch: int = Field(ge=1)
    acquired_at: str
    renewed_at: str
    expires_at: str
    ttl_seconds: float = DEFAULT_LEASE_SECONDS
    released_at: str | None = None
    status: str = "active"

    def is_expired(self, now: datetime) -> bool:
        """在当前时间下是否已过期。"""
        return now >= _parse_iso(self.expires_at)

    def active_at(self, now: datetime) -> bool:
        """是否仍有效（未释放且未过期）。"""
        return self.released_at is None and not self.is_expired(now)

    def to_dict(self) -> dict[str, Any]:
        """导出便于工具输出的字典。"""
        return self.model_dump(mode="json")


class LeaseBook(BaseModel):
    """``.xsgent/task-leases.json`` 的持久化结构。"""

    schema_version: int = LEASE_SCHEMA_VERSION
    leases: dict[str, TaskLease] = Field(default_factory=dict)


class TaskLeaseManager:
    """任务级租约管理：领取、续约、校验、释放与过期后重新分配。"""

    def __init__(
        self,
        root: Path,
        *,
        clock: Clock | None = None,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        path: Path | None = None,
    ) -> None:
        self.root = root.resolve()
        self.clock: Clock = clock or _utc_now
        self.lease_seconds = lease_seconds
        from xsgent.paths import workspace_runtime_dir

        self.path = path or (workspace_runtime_dir(self.root) / "task-leases.json")

    def _now(self, now: datetime | None) -> datetime:
        return (now or self.clock()).astimezone(UTC)

    def _load(self) -> LeaseBook:
        if not self.path.is_file():
            return LeaseBook()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LeaseError(
                ERR_LEASE_LOAD_FAILED,
                f"租约文件损坏或无法读取：{self.path}",
                next_action="检查 .xsgent/task-leases.json，或删除后重新领取任务",
            ) from exc
        if not isinstance(raw, dict):
            raise LeaseError(
                ERR_LEASE_LOAD_FAILED,
                "租约文件格式不合法（应为 JSON 对象）",
                next_action="检查 .xsgent/task-leases.json",
            )
        version = raw.get("schema_version")
        if version != LEASE_SCHEMA_VERSION:
            raise LeaseError(
                ERR_LEASE_LOAD_FAILED,
                f"租约文件版本不兼容：{version!r}",
                next_action="升级或重建租约文件后重试",
            )
        try:
            return LeaseBook.model_validate(raw)
        except Exception as exc:  # pydantic 校验失败统一成稳定错误码
            raise LeaseError(
                ERR_LEASE_LOAD_FAILED,
                f"租约记录无法解析：{exc}",
                next_action="检查 .xsgent/task-leases.json",
            ) from exc

    def _save(self, book: LeaseBook) -> None:
        repo = open_repo(self.root, allow_shadow=False)
        if repo is not None:
            ensure_excluded(repo, "/.xsgent/")
        atomic_write_json(self.path, book.model_dump(mode="json"))

    def acquire(
        self,
        task_id: str,
        holder: str,
        *,
        ttl_seconds: float | None = None,
        now: datetime | None = None,
    ) -> TaskLease:
        """领取任务：已有未过期租约时拒绝；过期/已释放时重新分配并递增代次。"""
        task_id = task_id.strip()
        holder = holder.strip()
        if not task_id or not holder:
            raise LeaseError(
                ERR_LEASE_INVALID,
                "task_id 与 holder 不能为空",
                next_action="提供非空任务 id 与持有者标识",
            )
        ttl = self.lease_seconds if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise LeaseError(
                ERR_LEASE_INVALID,
                f"租约时长必须大于 0：{ttl}",
                next_action="提供正的 ttl_seconds",
            )
        current = self._now(now)
        book = self._load()
        existing = book.leases.get(task_id)
        if existing is not None and existing.active_at(current):
            raise LeaseError(
                ERR_LEASE_HELD,
                f"任务 {task_id} 的租约仍在有效期内（holder={existing.holder}，"
                f"epoch={existing.epoch}，到期 {existing.expires_at}）",
                next_action="等待租约到期/释放，或由当前持有者续约",
                data={"lease": existing.to_dict()},
            )
        epoch = (existing.epoch + 1) if existing is not None else 1
        stamp = _iso(current)
        lease = TaskLease(
            task_id=task_id,
            lease_id=f"lease-{uuid.uuid4().hex[:12]}",
            holder=holder,
            epoch=epoch,
            acquired_at=stamp,
            renewed_at=stamp,
            expires_at=_iso(current + timedelta(seconds=ttl)),
            ttl_seconds=ttl,
            status="active",
        )
        book.leases[task_id] = lease
        self._save(book)
        return lease

    def renew(
        self,
        task_id: str,
        lease_id: str,
        holder: str,
        epoch: int,
        *,
        ttl_seconds: float | None = None,
        now: datetime | None = None,
    ) -> TaskLease:
        """续约：只有当前代次的持有者才能延长租约。"""
        current = self._now(now)
        book = self._load()
        lease = book.leases.get(task_id)
        self._ensure_current(lease, task_id, lease_id, holder, epoch, current)
        assert lease is not None
        ttl = lease.ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise LeaseError(
                ERR_LEASE_INVALID,
                f"租约时长必须大于 0：{ttl}",
                next_action="提供正的 ttl_seconds",
            )
        lease.renewed_at = _iso(current)
        lease.expires_at = _iso(current + timedelta(seconds=ttl))
        lease.ttl_seconds = ttl
        lease.status = "active"
        book.leases[task_id] = lease
        self._save(book)
        return lease

    def validate(
        self,
        task_id: str,
        lease_id: str,
        holder: str,
        epoch: int,
        *,
        now: datetime | None = None,
    ) -> TaskLease:
        """校验写入凭据：必须存在、持有者/租约匹配、代次为当前代次且未过期。"""
        current = self._now(now)
        book = self._load()
        lease = book.leases.get(task_id)
        self._ensure_current(lease, task_id, lease_id, holder, epoch, current)
        assert lease is not None
        return lease

    def release(
        self,
        task_id: str,
        lease_id: str,
        holder: str,
        epoch: int,
        *,
        now: datetime | None = None,
    ) -> TaskLease:
        """主动释放当前租约；释放后下一次领取会递增代次。"""
        current = self._now(now)
        book = self._load()
        lease = book.leases.get(task_id)
        self._ensure_current(lease, task_id, lease_id, holder, epoch, current)
        assert lease is not None
        lease.released_at = _iso(current)
        lease.status = "released"
        book.leases[task_id] = lease
        self._save(book)
        return lease

    def _ensure_current(
        self,
        lease: TaskLease | None,
        task_id: str,
        lease_id: str,
        holder: str,
        epoch: int,
        now: datetime,
    ) -> None:
        if lease is None:
            raise LeaseError(
                ERR_LEASE_NOT_FOUND,
                f"任务 {task_id} 没有租约记录",
                next_action="先领取任务租约",
            )
        if lease.epoch != epoch:
            raise LeaseError(
                ERR_LEASE_STALE_EPOCH,
                f"租约代次已失效：任务 {task_id} 当前 epoch={lease.epoch}"
                f"（holder={lease.holder}），拒绝旧代次 epoch={epoch} 的新写入",
                next_action="重新领取任务或从当前持有者获取最新租约代次",
                data={"lease": lease.to_dict()},
            )
        if lease.lease_id != lease_id or lease.holder != holder:
            raise LeaseError(
                ERR_LEASE_HOLDER_MISMATCH,
                f"租约凭据不匹配：任务 {task_id} 当前 holder={lease.holder}，"
                f"提交的 holder={holder}",
                next_action="使用当前持有者的 lease_id 与 holder",
                data={"lease": lease.to_dict()},
            )
        if lease.released_at is not None:
            raise LeaseError(
                ERR_LEASE_EXPIRED,
                f"任务 {task_id} 的租约已释放（epoch={lease.epoch}）",
                next_action="重新领取任务租约",
                data={"lease": lease.to_dict()},
            )
        if lease.is_expired(now):
            raise LeaseError(
                ERR_LEASE_EXPIRED,
                f"任务 {task_id} 的租约已过期（epoch={lease.epoch}，到期 {lease.expires_at}）",
                next_action="由调度器重新分配任务租约后再写入",
                data={"lease": lease.to_dict()},
            )

    def status(self, task_id: str | None = None, *, now: datetime | None = None) -> dict[str, Any]:
        """查询租约状态；给出 ``now`` 时把过期状态实时标成 ``expired``。"""
        current = self._now(now)
        book = self._load()
        leases: dict[str, TaskLease] = {}
        if task_id is not None:
            lease = book.leases.get(task_id)
            leases = {task_id: lease} if lease is not None else {}
        else:
            leases = dict(book.leases)
        payload: dict[str, Any] = {}
        for key, lease in sorted(leases.items()):
            data = lease.to_dict()
            if lease.released_at is None and lease.is_expired(current):
                data["status"] = "expired"
            payload[key] = data
        return {
            "path": str(self.path),
            "leases": payload,
        }

    def is_current(
        self,
        task_id: str,
        lease_id: str,
        holder: str,
        epoch: int,
        *,
        now: datetime | None = None,
    ) -> bool:
        """布尔版校验（不抛异常），便于调用方先判断再决定写入路径。"""
        try:
            self.validate(task_id, lease_id, holder, epoch, now=now)
        except LeaseError:
            return False
        return True
