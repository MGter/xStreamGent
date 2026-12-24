"""规划、一次性委派和任务板共用的任务约定。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, field_validator

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolParam

DEFAULT_WORKERS = 3
MAX_WORKERS = 8

STRATEGY_GUIDE = (
    "并行优先决策：单文件小改或单步确认直接执行；"
    "涉及 ≥2 个独立模块/主机/日志源/根因假设，或“调查 + 修改 + 验证”可解耦时，"
    "在同一回复里用 `todo_write` 拆出波次并并发派发首批 `subagent` 或只读工具"
    "（不要单独占一轮只调 `todo_write`；并行写入必设互不重叠的 "
    "`write_scopes` 与 `isolation=\"worktree\"`，无法隔离则串行）。"
    "含 ≥3 个有依赖（`blocked_by`）子任务、需多专家共享去重事实板（`board_post`）、"
    "或需 `verifier` 独立验收退回时，调用 `swarm_start` 切到任务板。"
)


class TaskSpec(BaseModel):
    """两种执行器共用的分工和验收字段，保留各自原有的标题和正文参数。"""

    role: str | None = Field(default=None, description="专家名，省略时使用通用代理")
    write_scopes: list[str] | None = Field(default=None, description="允许修改的文件或目录范围提示")
    acceptance: str = Field(default="", description="验收条件、验证命令和预期证据")

    @field_validator("write_scopes")
    @classmethod
    def _validate_write_scopes(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        scopes = dict.fromkeys(item.strip() for item in value)
        if "" in scopes:
            raise ValueError("write_scopes 不能包含空路径")
        return list(scopes)

    def instructions(self, body: str) -> str:
        criteria = self.acceptance.strip()
        return f"{body}\n验收标准：{criteria}" if criteria else body


class StartSwarmArgs(BaseModel, extra="forbid"):
    max_workers: int = Field(default=DEFAULT_WORKERS, ge=1, le=MAX_WORKERS, strict=True)
    token_budget: int | None = Field(
        default=None,
        ge=1,
        strict=True,
        description="可选：蜂群总 token 预算上限（跨所有 worker 汇总）；达到后停止派发新任务。",
    )


def swarm_start_schema() -> ChatCompletionToolParam:
    return {
        "type": "function",
        "function": {
            "name": "swarm_start",
            "description": (
                "当任务含 ≥3 个有依赖（blocked_by）的可拆分子任务、需要多专家共享事实板"
                "避免重复采样（如多机/多假设排查），或需要 verifier 反复验收退回时单独调用；"
                "下一轮切换为蜂群任务板。"
            ),
            "parameters": StartSwarmArgs.model_json_schema(),
        },
    }
