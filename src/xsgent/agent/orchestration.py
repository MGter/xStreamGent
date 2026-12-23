"""规划、一次性委派和任务板共用的任务约定。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, field_validator

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolParam

DEFAULT_WORKERS = 3
MAX_WORKERS = 8

STRATEGY_GUIDE = (
    "简单或紧耦合任务直接执行。独立、一次可交付的任务用 `subagent`。"
    "需要多轮依赖调度、复用常驻成员或反复验收退回时才考虑蜂群。"
    "每项任务注明目标、依赖、`role`、`write_scopes` 和验收标准 `acceptance`。"
    "并行写入使用互不重叠的范围和独立 worktree，无法隔离时串行执行。"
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


def swarm_start_schema() -> ChatCompletionToolParam:
    return {
        "type": "function",
        "function": {
            "name": "swarm_start",
            "description": "需要持续调度时单独调用，下一轮切换为蜂群任务板。",
            "parameters": StartSwarmArgs.model_json_schema(),
        },
    }
