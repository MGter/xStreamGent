"""会话级任务清单（todo_write 工具）。

模型用它把多步任务拆成条目并随进度更新状态；每次调用整表覆盖。
清单写入会话 JSONL（``todos`` 事件，最近一条生效），恢复会话后沿用。
它和 subagent 一样需要访问会话，所以由 Agent 循环直接处理，不放进 ToolRegistry。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolParam

TODO_TOOL_NAME = "todo_write"
MAX_TODOS = 50
MAX_TODO_CHARS = 300

TodoStatus = Literal["pending", "in_progress", "completed"]
_MARKS: dict[str, str] = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}


class TodoItem(BaseModel):
    """清单里的一项。"""

    content: str = Field(description="这一步要做什么，用祈使句简短描述")
    status: TodoStatus = Field(description="pending / in_progress / completed")

    @field_validator("content")
    @classmethod
    def _clean_content(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("content 不能为空")
        if len(cleaned) > MAX_TODO_CHARS:
            raise ValueError(f"content 不能超过 {MAX_TODO_CHARS} 个字符")
        return cleaned


class TodoWriteArgs(BaseModel):
    """整表覆盖写入任务清单。"""

    todos: list[TodoItem] = Field(
        description="完整的任务清单（覆盖旧清单）；同一时间最多一项 in_progress",
        max_length=MAX_TODOS,
    )

    @model_validator(mode="after")
    def _one_in_progress(self) -> TodoWriteArgs:
        active = sum(1 for item in self.todos if item.status == "in_progress")
        if active > 1:
            raise ValueError("同一时间最多只能有一项 in_progress")
        return self


TODO_TOOL_DESCRIPTION = (
    "维护本会话的任务清单（整表覆盖）。遇到需要 3 步以上的任务时先列清单；"
    "开始某一步前把它标为 in_progress（同一时间只能有一项），做完立刻标为 completed，"
    "发现新步骤就加进去。简单的一两步任务不要用。返回当前清单。"
)


def todo_tool_schema() -> ChatCompletionToolParam:
    """发给模型的 todo_write 工具定义。"""
    return {
        "type": "function",
        "function": {
            "name": TODO_TOOL_NAME,
            "description": TODO_TOOL_DESCRIPTION,
            "parameters": TodoWriteArgs.model_json_schema(),
        },
    }


def parse_todos(raw: object) -> list[TodoItem]:
    """从会话事件里的列表恢复清单；格式不对抛 ValueError。"""
    try:
        return TodoWriteArgs.model_validate({"todos": raw}).todos
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc


def todos_to_dicts(todos: list[TodoItem]) -> list[dict[str, Any]]:
    return [item.model_dump() for item in todos]


def render_todos(todos: list[TodoItem]) -> str:
    """把清单渲染成给模型/用户看的文本。"""
    if not todos:
        return "任务清单已清空。"
    done = sum(1 for item in todos if item.status == "completed")
    lines = [f"任务清单（{done}/{len(todos)} 已完成）："]
    lines += [f"{_MARKS[item.status]} {item.content}" for item in todos]
    return "\n".join(lines)
