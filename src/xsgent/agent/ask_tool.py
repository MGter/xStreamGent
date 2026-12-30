"""交互式提问工具（ask_user）：参数模型、Schema 与结果文本格式化（设计 0019）。"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, field_validator, model_validator

from xsgent.agent.ask import AskOption, AskOutcome, AskRequest, AskResponse

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolParam

ASK_TOOL_NAME = "ask_user"
MAX_ASKS_PER_TURN = 3
MIN_ASK_OPTIONS = 3
MAX_ASK_OPTIONS = 4
MAX_QUESTION_CHARS = 500
MAX_HEADER_CHARS = 12
MAX_LABEL_CHARS = 40
MAX_DESCRIPTION_CHARS = 200

ASK_SKIPPED_RESULT = (
    "用户跳过了这个问题。请基于现有信息与合理默认自行决定并继续，不要重复提问。"
)
ASK_UNAVAILABLE_RESULT = (
    "错误：当前环境不支持交互式提问（没有可用的回答界面）。请自行做出合理默认并说明假设。"
)
ASK_CANCELLED_RESULT = "错误：用户取消了提问"


class AskOptionArgs(BaseModel):
    """ask_user 的一个选项参数。"""

    label: str = Field(description="用户能直接选的答案内容（非空，≤ 40 字符）")
    description: str = Field(default="", description="一句取舍说明（≤ 200 字符）")
    recommended: bool = Field(default=False, description="是否为推荐项；至多一个选项可标为 true")

    @field_validator("label")
    @classmethod
    def _clean_label(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("label 不能为空")
        if len(cleaned) > MAX_LABEL_CHARS:
            raise ValueError(f"label 不能超过 {MAX_LABEL_CHARS} 个字符")
        return cleaned

    @field_validator("description")
    @classmethod
    def _clean_description(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if len(cleaned) > MAX_DESCRIPTION_CHARS:
            raise ValueError(f"description 不能超过 {MAX_DESCRIPTION_CHARS} 个字符")
        return cleaned


class AskUserArgs(BaseModel):
    """ask_user 工具的参数：一个问题与 3–4 个互斥选项。"""

    question: str = Field(description="一句话说清要用户决定什么（非空，≤ 500 字符）")
    header: str = Field(default="", description="弹窗标题与工具行摘要（可选，≤ 12 字符）")
    options: list[AskOptionArgs] = Field(
        min_length=MIN_ASK_OPTIONS,
        max_length=MAX_ASK_OPTIONS,
        description="3–4 个互斥、具体、可执行的选项",
    )

    @field_validator("question")
    @classmethod
    def _clean_question(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("question 不能为空")
        if len(cleaned) > MAX_QUESTION_CHARS:
            raise ValueError(f"question 不能超过 {MAX_QUESTION_CHARS} 个字符")
        return cleaned

    @field_validator("header")
    @classmethod
    def _clean_header(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if len(cleaned) > MAX_HEADER_CHARS:
            raise ValueError(f"header 不能超过 {MAX_HEADER_CHARS} 个字符")
        return cleaned

    @model_validator(mode="after")
    def _check_options_consistency(self) -> AskUserArgs:
        if sum(1 for option in self.options if option.recommended) > 1:
            raise ValueError("至多一个选项可以标为推荐项")
        seen: set[str] = set()
        for option in self.options:
            key = option.label.casefold()
            if key in seen:
                raise ValueError("选项标签不能重复")
            seen.add(key)
        return self


ASK_TOOL_DESCRIPTION = (
    "向用户提一个选择题（3–4 个互斥选项）。仅在推进任务确实缺少用户才能拍板的信息"
    "（产品取舍、外部约束、偏好），且无法通过读代码/搜索/命令查证时使用。"
    "不要用于确认危险操作（那是审批弹窗），也不要用于问候、闲聊或汇报进度。"
    "选项要互斥、具体、可执行；有明显最优时把该选项放第一位并标 recommended: true。"
    "用户可以在弹窗里选一个，也始终可以自定义回答或跳过；"
    "收到跳过后不要重复提问，基于合理默认继续并在回复里说明假设。"
)


def ask_tool_schema() -> ChatCompletionToolParam:
    """发给模型的 ask_user 工具定义。"""
    return {
        "type": "function",
        "function": {
            "name": ASK_TOOL_NAME,
            "description": ASK_TOOL_DESCRIPTION,
            "parameters": AskUserArgs.model_json_schema(),
        },
    }


def build_ask_options(args: AskUserArgs) -> tuple[AskOption, ...]:
    """按模型给出的顺序生成宿主选项 id ``o1..o4``。"""
    return tuple(
        AskOption(
            id=f"o{index}",
            label=option.label,
            description=option.description,
            recommended=option.recommended,
        )
        for index, option in enumerate(args.options, start=1)
    )


def format_ask_result(request: AskRequest, response: AskResponse) -> str:
    """把提问结果格式化成回传给模型的固定文本。"""
    if response.outcome is AskOutcome.ANSWERED:
        option = next(
            (item for item in request.options if item.id == response.option_id),
            None,
        )
        if option is None:
            return f"用户选择了：{response.option_id or ''}"
        prefix = "用户选择了推荐项：" if option.recommended else "用户选择了："
        text = f"{prefix}{option.label}"
        if option.description:
            text += f"\n{option.description}"
        return text
    if response.outcome is AskOutcome.CUSTOM:
        return f"用户选择了自定义回答：{response.text}"
    if response.outcome is AskOutcome.SKIPPED:
        return ASK_SKIPPED_RESULT
    if response.outcome is AskOutcome.CANCELLED:
        return ASK_CANCELLED_RESULT
    return ASK_UNAVAILABLE_RESULT


def parse_ask_selected_label(result: str | None) -> str | None:
    """从 ask_user 工具结果文本中提取用户选中的预设选项 label；未选中预设项时返回 None。"""
    if not result:
        return None
    first = result.strip().splitlines()[0] if result.strip() else ""
    if first.startswith("用户选择了推荐项："):
        return first.removeprefix("用户选择了推荐项：").strip() or None
    if first.startswith("用户选择了："):
        return first.removeprefix("用户选择了：").strip() or None
    return None


def summarize_ask_result(result: str | None) -> str:
    """把 ask_user 的工具结果压成短回答摘要（供 TUI 与 Web 提问工具行共用）。"""
    if result is None:
        return ""
    first = result.strip().splitlines()[0] if result.strip() else ""
    if first.startswith("用户选择了推荐项："):
        return f"已选择：{first.removeprefix('用户选择了推荐项：')}（推荐）"
    if first.startswith("用户选择了："):
        return f"已选择：{first.removeprefix('用户选择了：')}"
    if first.startswith("用户选择了自定义回答："):
        return f"自定义：{first.removeprefix('用户选择了自定义回答：')}"
    if first.startswith("用户跳过了这个问题"):
        return "已跳过"
    if first.startswith("错误：当前环境不支持交互式提问"):
        return "不可用"
    if first.startswith("错误：用户取消了提问"):
        return "已取消"
    if first.startswith("错误："):
        return first.removeprefix("错误：")
    return first


async def execute_ask_user_tool(
    *,
    ask: Any,
    asks_in_turn: int,
    on_ask_admitted: Callable[[], None],
    agent_label: str,
    call: Any,
    session: Any,
    meta: Any | None,
    active_turn: Any | None,
    ask_intervals: list[tuple[float, float]] | None,
    emit_status: Any,
    emit_tool_activity: Any,
    current_settlement: Any,
) -> str:
    """执行 ask_user 内置工具（PR-2，显式依赖注入，不传递 Agent 整对象）。"""
    import time

    from pydantic import ValidationError

    from xsgent.agent.ask import AskOutcome
    from xsgent.agent.telemetry import ReasonCode, ToolStatus, ms_since
    from xsgent.status import StatusPhase

    if session.depth > 0:
        if meta is not None:
            meta.status = ToolStatus.DENIED
            meta.reason_code = ReasonCode.ASK_UNAVAILABLE
        return "错误：子代理不能向用户提问"
    if ask is None:
        if meta is not None:
            meta.status = ToolStatus.DENIED
            meta.reason_code = ReasonCode.ASK_UNAVAILABLE
        return ASK_UNAVAILABLE_RESULT
    if asks_in_turn >= MAX_ASKS_PER_TURN:
        if meta is not None:
            meta.status = ToolStatus.DENIED
            meta.reason_code = ReasonCode.ASK_LIMIT
        return (
            f"错误：本回合提问次数已达上限（{MAX_ASKS_PER_TURN} 次），"
            "请自行决定并说明假设，不要再调用 ask_user。"
        )
    try:
        args = AskUserArgs.model_validate_json(call.arguments or "{}")
    except ValidationError as exc:
        if meta is not None:
            meta.status = ToolStatus.FAILED
            meta.reason_code = ReasonCode.INVALID_ARGS
        return f"错误：ask_user 的参数不合法：{exc}"

    # 在第一个 await 前登记到唯一所有者；取消/异常不回退已经发起的提问，
    # 并行调用也不能各自从旧计数通过限额。
    on_ask_admitted()
    request = ask.create_request(
        call_id=call.id,
        agent=agent_label,
        header=args.header,
        question=args.question,
        options=build_ask_options(args),
    )
    emit_status(StatusPhase.AWAITING_USER, ASK_TOOL_NAME)
    settle_ctx = current_settlement(session, call)
    if settle_ctx is not None:
        settle_ctx[0].mark_ask_pending(settle_ctx[1])
    if active_turn is not None:
        active_turn.asks_asked += 1
    started = time.monotonic()
    try:
        response = await ask.request(request)
    finally:
        ask_ended = time.monotonic()
        waited = ms_since(started, ask_ended)
        if meta is not None:
            meta.ask_wait_ms += waited
        if ask_intervals is not None:
            ask_intervals.append((started, ask_ended))
        elif active_turn is not None:
            active_turn.ask_wait_ms += waited
    if settle_ctx is not None:
        settle_ctx[0].mark_running(settle_ctx[1])
    emit_status(StatusPhase.TOOL_RUNNING, ASK_TOOL_NAME)
    emit_tool_activity(call)
    if meta is not None:
        if response.outcome in (AskOutcome.ANSWERED, AskOutcome.CUSTOM):
            meta.status = ToolStatus.OK
            meta.reason_code = ReasonCode.OK
        elif response.outcome is AskOutcome.SKIPPED:
            meta.status = ToolStatus.OK
            meta.reason_code = ReasonCode.ASK_SKIPPED
        elif response.outcome is AskOutcome.UNAVAILABLE:
            meta.status = ToolStatus.DENIED
            meta.reason_code = ReasonCode.ASK_UNAVAILABLE
        elif response.outcome is AskOutcome.CANCELLED:
            meta.status = ToolStatus.DENIED
            meta.reason_code = ReasonCode.ASK_CANCELLED
    return format_ask_result(request, response)
