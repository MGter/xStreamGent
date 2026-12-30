"""跨回合保留暂停和驻留分支。子会话原文仍由 SessionStore 管理。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from xsgent.agent.branch.models import (
    ACTIVE_STATES,
    DORMANT_STATES,
    TERMINAL_STATES,
    BranchSnapshot,
    BranchSpec,
    ContextMode,
    InboxEnvelope,
    ReviewItemVerdict,
    ReviewReasonClass,
    Signal,
)
from xsgent.agent.session import SESSION_ID_PATTERN

if TYPE_CHECKING:
    from xsgent.agent.branch.engine import BranchHandle


class SavedBranch(BaseModel):
    """仅保存可序列化的调度状态，不能复用旧 Agent 的权限服务或模型客户端。"""

    snapshot: BranchSnapshot
    spec: BranchSpec
    inbox: list[InboxEnvelope]
    pending_resume_prompt: str | None
    reviewer_of: str | None
    verifier_branch_id: str | None
    review_submitted: bool
    last_review_approved: bool | None
    last_review_feedback: str
    review_retry_count: int
    last_review_reason_class: ReviewReasonClass | None = None
    last_review_reran_checks: bool | None = None
    last_review_items: tuple[ReviewItemVerdict, ...] = ()
    last_review_diff_lines: int | None = None
    review_facts: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def capture(cls, handle: BranchHandle) -> SavedBranch:
        assert handle.spawn_spec is not None
        return cls(
            snapshot=handle.snapshot,
            spec=handle.spawn_spec,
            inbox=list(handle.inbox),
            pending_resume_prompt=handle.pending_resume_prompt,
            reviewer_of=handle.reviewer_of,
            verifier_branch_id=handle.verifier_branch_id,
            review_submitted=handle.review_submitted,
            last_review_approved=handle.last_review_approved,
            last_review_feedback=handle.last_review_feedback,
            review_retry_count=handle.review_retry_count,
            last_review_reason_class=handle.last_review_reason_class,
            last_review_reran_checks=handle.last_review_reran_checks,
            last_review_items=handle.last_review_items,
            last_review_diff_lines=handle.last_review_diff_lines,
            review_facts=handle.review_facts,
        )


class Continuation(BaseModel):
    # 未知顶层恢复字段不能被旧版本忽略后重新保存成空状态。
    model_config = ConfigDict(extra="forbid")

    session_id: str
    branches: list[SavedBranch]
    signals: list[Signal]
    messages: list[InboxEnvelope]
    goal: str
    external_tokens: int = Field(ge=0)
    token_usage_unknown: bool = False
    budget: int | None = Field(default=None, ge=1)
    workers: int = Field(ge=1)
    mode_default_context: ContextMode | None = None
    interrupted: bool = False

    @model_validator(mode="after")
    def check_links(self) -> Continuation:
        by_name = {b.snapshot.branch_id: b for b in self.branches}
        ids = {b.snapshot.child_id for b in self.branches}
        if len(by_name) != len(self.branches) or len(ids) != len(self.branches):
            raise ValueError("分支标识重复")
        for branch in self.branches:
            snap = branch.snapshot
            if (
                snap.parent_session_id != self.session_id
                or not SESSION_ID_PATTERN.fullmatch(snap.child_id)
                or snap.child_id == self.session_id
                or snap.state not in TERMINAL_STATES | ACTIVE_STATES | DORMANT_STATES | {"blocked"}
            ):
                raise ValueError("分支身份或状态不一致")
        return self
