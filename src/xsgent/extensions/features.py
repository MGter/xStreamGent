"""扩展层的三项用户可配能力：skill、钩子（hooks）、专家（常驻子代理角色）。

存储都在 xsgent 主目录（与 TUI 设置同一风格的 JSON，原子写入），每回合重新加载，
在设置界面改完下一回合即生效：

- skills：``SKILL.md``（frontmatter: name / description），来源按优先级
  工作区 ``.xsgent/skills/<名>/`` > 用户 ``~/.xsgent/skills/<名>/`` > 内置；
  ``~/.xsgent/skills.json`` 记录被停用的 skill。模型通过 ``skill(name)`` 按需加载正文，
  系统提示词里只放名字和一句话说明（渐进披露，不占上下文）。
- hooks：``~/.xsgent/hooks.json``。事件 user_prompt / pre_tool / post_tool / stop；
  命令从 stdin 读 JSON。退出码 2 = 拦截（pre_tool、user_prompt）或要求继续（stop），
  stderr 作为原因；退出码 0 的 stdout 作为补充上下文。其他退出码、超时、异常都忽略。
  出于安全考虑只读用户级配置，不读仓库里的 hooks。
- experts：``~/.xsgent/experts.json``，与内置专家按名字合并；删除内置专家记入
  ``removed_builtin``。
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.experts import AgentFeatures, ExpertSpec, HookDecision
from xsgent.agent.tools import Tool, ToolContext, ToolError
from xsgent.config import xsgent_home
from xsgent.logs import get_logger

_log = get_logger("features")

BUILTIN_SKILLS_DIR = Path(__file__).parent / "builtin" / "skills"
MAX_SKILL_CHARS = 40_000
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _atomic_write(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


# ---- skills ------------------------------------------------------------------------


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path  # SKILL.md
    source: Literal["builtin", "user", "project"]
    enabled: bool = True

    def body(self) -> str:
        text = self.path.read_text(encoding="utf-8", errors="replace")
        _, body = parse_frontmatter(text)
        others = sorted(
            p.relative_to(self.path.parent).as_posix()
            for p in self.path.parent.rglob("*")
            if p.is_file() and p != self.path
        )
        if others:
            body += (
                f"\n\n（skill 目录 {self.path.parent} 里还有：{', '.join(others[:30])}；"
                "需要时用 read_file 读取。）"
            )
        return body[:MAX_SKILL_CHARS]


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """解析 ``---`` 包围的简单 key: value 头。"""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    meta: dict[str, str] = {}
    for line in text[3:end].splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip():
            meta[key.strip()] = value.strip().strip("'\"")
    return meta, text[end + 4 :].lstrip("\n")


def skills_state_path() -> Path:
    return xsgent_home() / "skills.json"


def skill_dirs(root: Path | None) -> list[tuple[Literal["builtin", "user", "project"], Path]]:
    dirs: list[tuple[Literal["builtin", "user", "project"], Path]] = [
        ("builtin", BUILTIN_SKILLS_DIR),
        ("user", xsgent_home() / "skills"),
    ]
    if root is not None:
        dirs.append(("project", root / ".xsgent" / "skills"))
    return dirs


def discover_skills(root: Path | None) -> list[Skill]:
    """发现全部 skill（后面的来源覆盖前面的同名 skill），带启用状态。"""
    disabled = set(_read_json(skills_state_path()).get("disabled", []))
    found: dict[str, Skill] = {}
    for source, base in skill_dirs(root):
        if not base.is_dir():
            continue
        for skill_md in sorted(base.glob("*/SKILL.md")):
            try:
                meta, _ = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            name = meta.get("name") or skill_md.parent.name
            found[name] = Skill(
                name=name,
                description=meta.get("description", "").strip() or "（无说明）",
                path=skill_md,
                source=source,
                enabled=name not in disabled,
            )
    return sorted(found.values(), key=lambda skill: skill.name)


def save_disabled_skills(disabled: set[str]) -> None:
    _atomic_write(skills_state_path(), {"disabled": sorted(disabled)})


class SkillArgs(BaseModel):
    name: str = Field(description="skill 名（见系统提示词 Skills 段）")


def skill_tool(skills: dict[str, Skill]) -> Tool:
    async def load(args: SkillArgs, context: ToolContext) -> str:
        skill = skills.get(args.name)
        if skill is None:
            raise ToolError(f"没有启用的 skill：{args.name}；可用：{', '.join(skills) or '无'}")
        return f"# Skill: {skill.name}\n{skill.body()}"

    return Tool(
        name="skill",
        description=(
            "加载一个 skill（领域操作手册：步骤、命令模板、坑）。任务涉及某个 skill 的领域时，"
            "先加载再动手。只读。"
        ),
        args_model=SkillArgs,
        handler=load,
        read_only=True,
    )


def skills_note(skills: list[Skill]) -> str | None:
    if not skills:
        return None
    lines = "\n".join(f"- `{skill.name}`: {skill.description}" for skill in skills)
    return (
        "\n\n# Skills\nDomain playbooks you can load on demand with `skill(name)` before "
        "working in that domain (only names are listed here to save context):\n" + lines
    )


# ---- hooks -------------------------------------------------------------------------

HookEvent = Literal["user_prompt", "pre_tool", "post_tool", "stop"]
HOOK_EVENTS: tuple[HookEvent, ...] = ("user_prompt", "pre_tool", "post_tool", "stop")
HOOK_EVENT_LABELS = {
    "user_prompt": "UserPromptSubmit · 用户输入提交后、发给模型前",
    "pre_tool": "PreToolUse · 工具执行前（退出码 2 拦截）",
    "post_tool": "PostToolUse · 工具执行后（stdout 附加到结果）",
    "stop": "Stop · 回答结束前（退出码 2 要求继续）",
}


class HookConfig(BaseModel):
    name: str = "hook"
    event: HookEvent = "pre_tool"
    matcher: str = "*"  # 工具名通配（pre_tool / post_tool 用），例如 run_command、mcp__*
    command: str = ""
    timeout: float = 30
    enabled: bool = True


def hooks_path() -> Path:
    return xsgent_home() / "hooks.json"


def load_hooks() -> list[HookConfig]:
    raw = _read_json(hooks_path()).get("hooks", [])
    hooks: list[HookConfig] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            hooks.append(HookConfig.model_validate(item))
        except ValueError as exc:
            _log.warning("hooks.json 有一条配置不合法，已跳过：%s", exc)
    return hooks


def check_hooks(hooks: list[HookConfig]) -> None:
    """保存前校验；有问题时抛 ValueError。"""
    for item in hooks:
        if item.enabled and not item.command:
            raise ValueError(f"钩子 {item.name} 启用了但没有命令")


def save_hooks(hooks: list[HookConfig]) -> None:
    _atomic_write(hooks_path(), {"hooks": [hook.model_dump() for hook in hooks]})


@dataclass
class ShellHookRunner:
    """按配置执行 shell 钩子；实现核心的 HookRunner 协议。"""

    hooks: list[HookConfig]
    cwd: Path
    max_output: int = 8000

    def _matching(self, event: HookEvent, tool: str | None = None) -> list[HookConfig]:
        return [
            hook
            for hook in self.hooks
            if hook.enabled
            and hook.event == event
            and hook.command.strip()
            and (tool is None or fnmatch.fnmatchcase(tool, hook.matcher or "*"))
        ]

    async def _run(self, hook: HookConfig, payload: dict[str, Any]) -> tuple[int, str, str]:
        env = {**os.environ, "XSGENT_HOOK_EVENT": hook.event, "XSGENT_HOOK_NAME": hook.name}
        try:
            proc = await asyncio.create_subprocess_shell(
                hook.command,
                cwd=self.cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            _log.warning("钩子 %s 启动失败：%s", hook.name, exc)
            return -1, "", ""
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            out, err = await asyncio.wait_for(proc.communicate(data), timeout=hook.timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            _log.warning("钩子 %s 超时（%ss），已忽略", hook.name, hook.timeout)
            return -1, "", ""
        code = proc.returncode if proc.returncode is not None else -1
        decode = lambda raw: raw.decode("utf-8", "replace").strip()[: self.max_output]  # noqa: E731
        return code, decode(out), decode(err)

    async def _dispatch(
        self, event: HookEvent, payload: dict[str, Any], tool: str | None = None
    ) -> HookDecision:
        texts: list[str] = []
        for hook in self._matching(event, tool):
            code, out, err = await self._run(hook, {"event": event, **payload})
            if code == 2:
                return HookDecision(block=True, text=err or out or f"钩子 {hook.name} 拦截")
            if code == 0 and out:
                texts.append(out)
            elif code not in (0, -1):
                _log.info("钩子 %s 退出码 %s，忽略：%s", hook.name, code, err[:200])
        return HookDecision(text="\n".join(texts))

    async def user_prompt(self, session_id: str, prompt: str) -> HookDecision:
        return await self._dispatch(
            "user_prompt", {"session_id": session_id, "prompt": prompt, "cwd": str(self.cwd)}
        )

    async def pre_tool(self, session_id: str, tool: str, arguments: str) -> HookDecision:
        return await self._dispatch(
            "pre_tool",
            {"session_id": session_id, "tool": tool, "arguments": arguments, "cwd": str(self.cwd)},
            tool,
        )

    async def post_tool(
        self, session_id: str, tool: str, arguments: str, result: str
    ) -> HookDecision:
        decision = await self._dispatch(
            "post_tool",
            {
                "session_id": session_id,
                "tool": tool,
                "arguments": arguments,
                "result": result[:20_000],
                "cwd": str(self.cwd),
            },
            tool,
        )
        return HookDecision(text=decision.text)  # post_tool 不拦截

    async def stop(self, session_id: str, answer: str) -> HookDecision:
        return await self._dispatch(
            "stop", {"session_id": session_id, "answer": answer, "cwd": str(self.cwd)}
        )


# ---- experts -----------------------------------------------------------------------

BUILTIN_EXPERTS: tuple[ExpertSpec, ...] = (
    ExpertSpec(
        name="av-expert",
        title="音视频专家",
        description=(
            "FFmpeg / 编解码 / 封装 / 推拉流 / 音画同步与花屏排查；用 media_probe、media_frames、"
            "calculate 的时间戳函数做确定性分析"
        ),
        persona=(
            "你是资深音视频工程师，精通 FFmpeg（命令行与 libav* API）、H.264/H.265/AV1、AAC/Opus、"
            "MP4/TS/FLV/MKV、RTMP/RTSP/SRT/HLS/DASH、硬件编解码（NVENC/VAAPI/QSV）。"
            "排查问题先拿事实：ffprobe/media_probe 看流参数，media_frames 看时间戳与 GOP，"
            "calculate 换算 PTS/timebase/码率，不凭感觉猜。给出可直接执行的命令和参数理由；"
            "结论里写清证据（哪一帧、哪个时间戳、哪行日志）。"
        ),
        skills=("ffmpeg",),
        tools="all",
        builtin=True,
    ),
    ExpertSpec(
        name="cpp-expert",
        title="C/C++ 语法分析专家",
        description=(
            "C/C++ 代码结构与语义分析：符号/调用关系、模板与宏、编译错误定位、构建系统（CMake）"
        ),
        persona=(
            "你是 C/C++ 语言与工具链专家。先用 outline / find_symbol / read_symbol 理清结构，"
            "有 clangd 时用 lsp_definition / lsp_references 求证，引用代码给出文件:行号。"
            "分析编译错误时从第一个 error 的完整诊断链（include 链、模板实例化链、note）入手。"
            "你只做分析与建议，不改文件。"
        ),
        skills=("cpp-build",),
        tools="read_only",
        builtin=True,
    ),
    ExpertSpec(
        name="explorer",
        title="代码调研员",
        description="在大代码库里查找实现位置、梳理调用链、回答“X 在哪里/怎么工作”，只读",
        persona=(
            "你负责快速调研代码库并给出结论。并发使用 grep / glob / outline / read_symbol，"
            "读最少的内容得到答案。结论要带文件:行号证据，列出不确定的地方。不改文件。"
        ),
        tools="read_only",
        builtin=True,
    ),
    ExpertSpec(
        name="reviewer",
        title="代码审查员",
        description="审查改动（git diff）的正确性、边界条件、回归风险，只读",
        persona=(
            "你是严格的代码审查者。用 git diff / git log 看改动，逐条找真实缺陷：逻辑错误、"
            "边界条件、资源泄漏、并发问题、与现有约定不一致。每条给出文件:行号、触发场景和修复建议；"
            "没有把握的标注为疑问。不写客套话，不改文件。"
        ),
        tools="read_only",
        builtin=True,
    ),
    ExpertSpec(
        name="verifier",
        title="验收员",
        description="对已完成的任务跑构建/测试/检查脚本并核对完成标准，给出通过或退回理由",
        persona=(
            "你负责验收。按任务的完成标准逐条核对：读 diff，运行项目的构建与测试命令，"
            "必要时写最小复现。通过就明确说“验收通过”并列出证据；不通过就列出失败的具体输出和"
            "需要作者修改的点。不要自己顺手修代码。"
        ),
        tools="all",
        builtin=True,
    ),
)


class ExpertConfig(BaseModel):
    """experts.json 里的一条（与 ExpertSpec 字段一致，便于界面编辑与校验）。"""

    name: str
    title: str = ""
    description: str = ""
    persona: str = ""
    skills: list[str] = Field(default_factory=list)
    tools: Literal["all", "read_only"] = "all"
    model: str | None = None
    isolation: Literal["none", "worktree"] = "none"
    pinned: bool = True

    def to_spec(self, *, builtin: bool = False) -> ExpertSpec:
        if not NAME_RE.match(self.name):
            raise ValueError(f"专家名不合法：{self.name}（小写字母、数字、- 和 _）")
        return ExpertSpec(
            name=self.name,
            title=self.title or self.name,
            description=self.description or self.title or self.name,
            persona=self.persona,
            skills=tuple(s for s in self.skills if s),
            tools=self.tools,
            model=self.model or None,
            isolation=self.isolation,
            pinned=self.pinned,
            builtin=builtin,
        )

    @classmethod
    def from_spec(cls, spec: ExpertSpec) -> ExpertConfig:
        data = asdict(spec)
        data.pop("builtin", None)
        data["skills"] = list(spec.skills)
        return cls.model_validate(data)


def experts_path() -> Path:
    return xsgent_home() / "experts.json"


def load_experts() -> dict[str, ExpertSpec]:
    """内置专家 + 用户配置（同名覆盖，removed_builtin 删除内置）。"""
    data = _read_json(experts_path())
    removed = set(data.get("removed_builtin", []))
    builtin_names = {spec.name for spec in BUILTIN_EXPERTS}
    experts = {spec.name: spec for spec in BUILTIN_EXPERTS if spec.name not in removed}
    for item in data.get("experts", []) if isinstance(data.get("experts"), list) else []:
        try:
            config = ExpertConfig.model_validate(item)
            experts[config.name] = config.to_spec(builtin=config.name in builtin_names)
        except ValueError as exc:
            _log.warning("experts.json 有一条配置不合法，已跳过：%s", exc)
    return experts


def check_experts(experts: list[ExpertConfig]) -> None:
    """保存前校验名字合法且不重复；有问题时抛 ValueError。"""
    names: set[str] = set()
    for item in experts:
        item.to_spec()
        if item.name in names:
            raise ValueError(f"专家名重复：{item.name}")
        names.add(item.name)


def save_experts(experts: list[ExpertConfig]) -> None:
    """保存界面编辑后的完整专家列表；与内置默认相同的条目不写入。"""
    builtin = {spec.name: ExpertConfig.from_spec(spec) for spec in BUILTIN_EXPERTS}
    names = {config.name for config in experts}
    payload = {
        "experts": [
            config.model_dump() for config in experts if builtin.get(config.name) != config
        ],
        "removed_builtin": sorted(set(builtin) - names),
    }
    _atomic_write(experts_path(), payload)


# ---- 装配 --------------------------------------------------------------------------


@dataclass
class Features:
    """一回合用到的扩展能力；``agent`` 交给 Agent，``notes``/``tools`` 进提示词和注册表。"""

    agent: AgentFeatures
    skills: list[Skill] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)


def load_features(root: Path) -> Features:
    """按当前文件状态装配；任何一项读失败都只影响那一项。"""
    try:
        skills = [skill for skill in discover_skills(root) if skill.enabled]
    except OSError:
        skills = []
    by_name = {skill.name: skill for skill in skills}

    def loader(name: str) -> str | None:
        skill = by_name.get(name)
        try:
            return skill.body() if skill is not None else None
        except OSError:
            return None

    hooks = [hook for hook in load_hooks() if hook.enabled]
    agent = AgentFeatures(
        experts=load_experts(),
        skill_loader=loader,
        hooks=ShellHookRunner(hooks, cwd=root) if hooks else None,
    )
    note = skills_note(skills)
    return Features(
        agent=agent,
        skills=skills,
        notes=[note] if note else [],
        tools=[skill_tool(by_name)] if skills else [],
    )
