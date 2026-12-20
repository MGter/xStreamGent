"""Agent 主循环：反复调用模型、执行工具，直到模型给出最终文本回答。"""

from __future__ import annotations

from collections.abc import Callable  # 回调函数的类型标注

# 消息和工具参数在 OpenAI SDK 里的类型
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from gent.agent.permissions import (  # 权限预设与单次调用的处理决定
    PermissionDecision,
    PermissionMode,
    decide_permission,
)
from gent.agent.tools import ToolError, ToolRegistry  # 工具注册表与工具错误
from gent.llm import (  # 模型客户端和流式事件类型
    LLM,
    AssistantTurn,
    TextDelta,
    ToolCall,
    TurnComplete,
)
from gent.prompt import build_system_prompt  # 系统提示词（含当前权限模式说明）

# 审批回调：输入工具调用，返回是否允许执行
ApprovalCallback = Callable[[ToolCall], bool]
# 文本增量回调：模型每输出一段文字就调用一次
OnText = Callable[[str], None]
# 工具调用开始时的回调（用于展示给用户）
OnToolCall = Callable[[ToolCall], None]
# 工具执行结束时的回调（用于展示结果）
OnToolResult = Callable[[ToolCall, str], None]


def _ignore_text(text: str) -> None:
    """默认的文本回调：什么都不做。"""


def _ignore_tool_call(call: ToolCall) -> None:
    """默认的工具调用回调：什么都不做。"""


def _ignore_tool_result(call: ToolCall, result: str) -> None:
    """默认的工具结果回调：什么都不做。"""


class AgentError(RuntimeError):
    """Agent 循环无法继续时抛出的错误，例如达到最大轮数。"""


def assistant_message(turn: AssistantTurn) -> ChatCompletionMessageParam:
    """把模型这一轮的回复转成要追加回 messages 的 assistant 消息。"""
    if turn.tool_calls:
        # 带工具调用的 assistant 消息：把每个调用按 OpenAI 要求的格式放进去
        return {
            "role": "assistant",
            "content": turn.content or None,  # 没有文本时按规范填 None
            "tool_calls": [
                {
                    "id": call.id,  # 工具调用的唯一 id，工具结果要用它对应回来
                    "type": "function",  # 目前只有函数调用这一种类型
                    "function": {
                        "name": call.name,  # 工具名
                        "arguments": call.arguments,  # 原始 JSON 字符串
                    },
                }
                for call in turn.tool_calls
            ],
        }
    # 普通文本回复
    return {"role": "assistant", "content": turn.content}


class Agent:
    """多轮工具调用循环。

    每一轮：
    1. 把当前 messages 发给模型，流式接收文本和工具调用请求；
    2. 把 assistant 回复追加进 messages；
    3. 如果没有工具调用，说明模型给出了最终回答，循环结束；
    4. 否则逐个执行工具，把结果作为 tool 消息追加进 messages，进入下一轮。
    """

    def __init__(
        self,
        *,
        llm: LLM,  # 模型客户端（测试时可换成假对象）
        registry: ToolRegistry,  # 工具注册表
        approve: ApprovalCallback,  # 审批回调：是否允许执行某个工具
        permission_mode: PermissionMode = PermissionMode.WORKSPACE_WRITE,  # 权限预设
        max_turns: int = 20,  # 最多调用模型多少轮，防止无限循环
        on_text: OnText = _ignore_text,  # 流式文本回调
        on_tool_call: OnToolCall = _ignore_tool_call,  # 工具调用展示回调
        on_tool_result: OnToolResult = _ignore_tool_result,  # 工具结果展示回调
    ) -> None:
        # 开头的 * 表示后面的参数都必须按名字传（如 Agent(llm=..., registry=...)）
        self._llm = llm
        self._registry = registry
        self._approve = approve
        self._permission_mode = permission_mode
        self._max_turns = max_turns
        self._on_text = on_text
        self._on_tool_call = on_tool_call
        self._on_tool_result = on_tool_result

    async def run(self, question: str) -> str:
        """运行完整任务，返回模型的最终文本回答。"""
        # messages 是发给模型的完整对话历史，每轮都会变长
        messages: list[ChatCompletionMessageParam] = [
            # 告诉模型它是谁、能用什么工具，以及当前权限模式允许做什么
            {"role": "system", "content": build_system_prompt(self._permission_mode)},
            {"role": "user", "content": question},  # 用户这次的任务
        ]
        tools: list[ChatCompletionToolParam] = self._registry.schemas()  # 工具描述，发给模型

        # range(n) 产生 n 个轮次编号；这里最多循环 max_turns 次
        for _ in range(self._max_turns):
            turn = await self._collect_turn(messages, tools)  # 请求模型并收齐这一轮结果
            messages.append(assistant_message(turn))  # 把模型回复记入对话历史

            if not turn.tool_calls:  # 没有工具调用 = 模型给出了最终回答
                return turn.content  # 结束循环，把最终文本交给调用方

            # 按模型给出的顺序逐个执行工具（审批也在其中进行）
            for call in turn.tool_calls:
                self._on_tool_call(call)  # 先展示“要调用什么”
                result = await self._execute_tool(call)  # 审批 + 执行，返回文本结果或错误
                self._on_tool_result(call, result)  # 展示结果
                # 工具结果作为 role=tool 的消息追加，tool_call_id 用来和上面的调用对应
                messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": result}
                )

        # 循环跑满 max_turns 仍未得到最终回答：停下来并明确报错
        raise AgentError(f"已达到最大轮数 {self._max_turns}，停止执行。")

    async def _collect_turn(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam],
    ) -> AssistantTurn:
        """请求一轮模型回复：文本边收边通过回调输出，最后返回拼装好的回复。"""
        complete: AssistantTurn | None = None  # 保存最终结果
        # stream_turn 产出两种事件：文本增量、轮次完成
        async for event in self._llm.stream_turn(messages, tools=tools):
            if isinstance(event, TextDelta):  # 文本增量
                self._on_text(event.text)  # 交给回调立即打印
            elif isinstance(event, TurnComplete):  # 这一轮结束
                complete = event.turn
        if complete is None:  # 正常不应发生：流结束却没有完整结果
            raise AgentError("模型响应意外结束：没有收到完整结果")
        return complete

    async def _execute_tool(self, call: ToolCall) -> str:
        """执行一次工具调用，返回要回传给模型的文本；异常都转成错误文本。"""
        # 先按当前权限模式和工具本身的性质，决定 允许 / 询问 / 拒绝
        decision = decide_permission(
            self._permission_mode,
            requires_approval=self._registry.requires_approval(call.name),
        )
        if decision is PermissionDecision.DENY:
            # 当前模式不允许：不询问用户，直接把拒绝原因告诉模型
            return (
                f"错误：当前权限模式 {self._permission_mode.value} "
                f"不允许执行 {call.name}，工具没有执行。"
            )
        # 需要询问时再问用户；用户拒绝时工具不执行，但循环继续（把拒绝告诉模型）
        if decision is PermissionDecision.ASK and not self._approve(call):
            return "错误：用户拒绝了这次工具调用，工具没有执行。"

        try:
            return await self._registry.execute(call.name, call.arguments)
        except ToolError as exc:  # 工具可预期的失败（路径越界、文件不存在等）
            return f"错误：{exc}"
        except Exception as exc:  # 工具实现里的意外 bug 也不能让整个 Agent 崩掉
            return f"错误：工具执行时出现异常（{type(exc).__name__}）：{exc}"
