"""专家（常驻子代理角色）与钩子的核心契约。

核心层只认这里的数据结构与协议；专家/skill/钩子的存储、发现与执行在扩展层
（``xsgent.extensions.features``），由 CLI/TUI 每回合装配后传给 Agent。

专家 = 固定的角色设定 + 默认 skill + 工具范围 + 可选模型。主代理用
``branch_spawn(role="<专家名>", ...)`` 委派，专家在独立上下文里研究，只把结论交回，
调查过程不占主会话上下文。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

ToolScope = Literal["all", "inspect", "read_only"]
Isolation = Literal["none", "worktree"]


@dataclass(frozen=True)
class ExpertSpec:
    """一个专家的设定。"""

    name: str  # 唯一名（branch_spawn 的 role 参数），小写字母/数字/连字符
    title: str  # 展示名，例如“音视频专家”
    description: str  # 一句话：什么时候找它（进系统提示词）
    persona: str = ""  # 角色设定（追加到子代理系统提示词）
    skills: tuple[str, ...] = ()  # 默认加载的 skill 名
    tools: ToolScope = "all"  # 工具范围：all、inspect（只读 + 沙箱命令）、read_only
    model: str | None = None  # 指定模型；None 继承全局子代理默认或父级
    reasoning_effort: str | None = None  # 指定思考强度；None 继承全局子代理默认或父级
    timeout_seconds: int | None = None  # 默认超时上限（秒）；None 继承全局默认
    isolation: Isolation = "none"  # 默认隔离方式：可写专家可设 worktree
    mcp_servers: tuple[str, ...] = ()  # 显式需要的 MCP 服务器名；空表示默认不传 MCP
    pinned: bool = True  # 常驻：列进主代理提示词与 /swarm 候选
    builtin: bool = False  # 内置专家（界面里可改，删除即恢复默认）

    def prompt_line(self) -> str:
        if self.tools == "read_only":
            scope = "read-only"
        elif self.tools == "inspect":
            scope = "read-only + sandboxed shell"
        else:
            scope = "read/write"
        skills = f"; skills: {', '.join(self.skills)}" if self.skills else ""
        return f"- `{self.name}` ({self.title}, {scope}{skills}): {self.description}"


@dataclass(frozen=True)
class HookDecision:
    """钩子的结果：block 为 True 时拦截（pre_tool）或要求继续（stop）；text 是附加说明。"""

    block: bool = False
    text: str = ""
    # 执行遥测（设计 0010）：每个匹配执行的钩子明细 dict（hook_name/exit_code/duration_ms/...）
    records: tuple[dict[str, object], ...] = ()


class HookRunner(Protocol):
    """Agent 在关键节点调用的钩子；实现见扩展层。全部失败安全：出错等于没有钩子。"""

    async def user_prompt(self, session_id: str, prompt: str) -> HookDecision: ...

    async def pre_tool(self, session_id: str, tool: str, arguments: str) -> HookDecision: ...

    async def post_tool(
        self, session_id: str, tool: str, arguments: str, result: str
    ) -> HookDecision: ...

    async def stop(self, session_id: str, answer: str) -> HookDecision: ...


@dataclass
class AgentFeatures:
    """每回合装配给 Agent 的扩展能力（全部可选）。"""

    experts: dict[str, ExpertSpec] = field(default_factory=dict)
    skill_loader: Callable[[str], str | None] | None = None  # skill 名 → 正文
    hooks: HookRunner | None = None
    # 遥测元信息（设计 0010）：暴露的 Skill 清单与 SKILL.md 路径映射，用于上下文税与直读检测
    skill_catalog: tuple[dict[str, object], ...] = ()
    skill_paths: dict[str, tuple[str, str]] = field(
        default_factory=dict
    )  # resolved path → (name, source)
    mcp_catalog: tuple[dict[str, object], ...] = ()

    def pinned_experts(self) -> list[ExpertSpec]:
        return [spec for spec in self.experts.values() if spec.pinned]

    def expert_note(self) -> str | None:
        pinned = self.pinned_experts()
        if not pinned:
            return None
        lines = "\n".join(spec.prompt_line() for spec in pinned)
        return (
            "\n\n# Experts\nMatch every delegated branch to an expert below and pass "
            '`branch_spawn(role="<name>", ...)` (same role may be spawned multiple times in '
            "parallel for different hosts, logs, hypotheses or files). Omit `role` only "
            "for general implementation work. Experts run in separate contexts and return "
            "only their conclusions.\n" + lines
        )
