"""扩展层的三项用户可配能力：skill、钩子（hooks）、专家（常驻子代理角色）。

存储都在 xsgent 主目录（与 TUI 设置同一风格的 JSON，原子写入），每回合重新加载，
在设置界面改完下一回合即生效：

- skills：``SKILL.md``（frontmatter: name / description），来源按优先级
  工作区 ``.xsgent/skills/<名>/`` > 用户 ``~/.xsgent/skills/<名>/`` > 内置；
  ``~/.xsgent/skills.json`` 记录被停用的 skill。模型通过 ``skill(name)`` 按需加载正文，
  系统提示词里只放名字和一句话说明（渐进披露，不占上下文）。
  本机其他 agent 的 skill（``DEVICE_SKILL_DIRS`` 与 ``skills.json`` 的 ``extra_dirs``）
  来源记为 device：只在专家的 skill 选择器里出现，被专家选中才加载，不进主代理提示词。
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
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.experts import AgentFeatures, ExpertSpec, HookDecision
from xsgent.agent.tools import Tool, ToolContext, ToolError
from xsgent.config import xsgent_home
from xsgent.logs import get_logger
from xsgent.winconsole import hidden_window_kwargs

_log = get_logger("features")

BUILTIN_SKILLS_DIR = Path(__file__).parent / "builtin" / "skills"
# 其他 agent 约定的 skill 目录：用户级与工作区内各一组，更多目录写在 skills.json 的 extra_dirs
DEVICE_SKILL_DIRS: tuple[str, ...] = ("~/.agents/skills", "~/.claude/skills", "~/.codex/skills")
PROJECT_DEVICE_SKILL_DIRS: tuple[str, ...] = (".agents/skills", ".claude/skills")
SkillSource = Literal["builtin", "user", "project", "device", "plugin"]
SKILL_SOURCE_LABELS: dict[str, str] = {
    "builtin": "内置",
    "user": "用户",
    "project": "项目",
    "device": "本机",
    "plugin": "插件",
}
_BLOCK_SCALARS = frozenset({">", ">-", ">+", "|", "|-", "|+"})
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
    source: SkillSource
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
    lines = text[3:end].splitlines()
    for index, line in enumerate(lines):
        if line[:1] in (" ", "\t"):  # 缩进行属于上一个键（多行说明、嵌套字段）
            continue
        key, sep, value = line.partition(":")
        if not sep or not key.strip():
            continue
        value = value.strip()
        if value in _BLOCK_SCALARS:  # YAML 多行文本：把后面缩进的行接成一句
            block: list[str] = []
            for following in lines[index + 1 :]:
                if following.strip() and following[:1] not in (" ", "\t"):
                    break
                block.append(following.strip())
            value = " ".join(part for part in block if part)
        meta[key.strip()] = value.strip("'\"")
    return meta, text[end + 4 :].lstrip("\n")


def skills_state_path() -> Path:
    return xsgent_home() / "skills.json"


def skill_dirs(root: Path | None) -> list[tuple[SkillSource, Path]]:
    dirs: list[tuple[SkillSource, Path]] = [
        ("builtin", BUILTIN_SKILLS_DIR),
        ("user", xsgent_home() / "skills"),
    ]
    if root is not None:
        dirs.append(("project", root / ".xsgent" / "skills"))
    return dirs


def _scan_skills(source: SkillSource, base: Path, disabled: set[str]) -> list[Skill]:
    """读一个目录下的 ``<名字>/SKILL.md``；目录不存在或读不了时返回空。"""
    skills: list[Skill] = []
    try:
        paths = sorted(base.glob("*/SKILL.md")) if base.is_dir() else []
    except OSError:
        return skills
    for skill_md in paths:
        try:
            meta, _ = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        name = meta.get("name") or skill_md.parent.name
        skills.append(
            Skill(
                name=name,
                description=meta.get("description", "").strip() or "（无说明）",
                path=skill_md,
                source=source,
                enabled=name not in disabled,
            )
        )
    return skills


def discover_skills(root: Path | None) -> list[Skill]:
    """发现 xsgent 自己的 skill（后面的来源覆盖前面的同名 skill），带启用状态。"""
    disabled = set(_read_json(skills_state_path()).get("disabled", []))
    found: dict[str, Skill] = {}
    for source, base in skill_dirs(root):
        for skill in _scan_skills(source, base, disabled):
            found[skill.name] = skill
    return sorted(found.values(), key=lambda skill: skill.name)


def device_skill_dirs(root: Path | None) -> list[Path]:
    """其他 agent 的 skill 目录：约定目录、skills.json 的 extra_dirs、工作区里的约定目录。"""
    extra = _read_json(skills_state_path()).get("extra_dirs", [])
    names = [*DEVICE_SKILL_DIRS, *(d for d in extra if isinstance(d, str) and d.strip())]
    dirs = [Path(name).expanduser() for name in names]
    if root is not None:
        dirs.extend(root / name for name in PROJECT_DEVICE_SKILL_DIRS)
    return list(dict.fromkeys(dirs))


def discover_device_skills(root: Path | None) -> list[Skill]:
    """本机其他 agent 的 skill；同名时靠前的目录优先（用户级先于工作区）。"""
    found: dict[str, Skill] = {}
    for base in device_skill_dirs(root):
        for skill in _scan_skills("device", base, set()):
            found.setdefault(skill.name, skill)
    return sorted(found.values(), key=lambda skill: skill.name)


def skill_choices(root: Path | None) -> list[Skill]:
    """专家可选的全部 skill：xsgent 自己的在前，其后是本机其他 agent 的（同名以前者为准）。"""
    own = discover_skills(root)
    names = {skill.name for skill in own}
    return own + [skill for skill in discover_device_skills(root) if skill.name not in names]


def save_disabled_skills(disabled: set[str]) -> None:
    state = _read_json(skills_state_path())  # 保留 extra_dirs 等其他键
    state["disabled"] = sorted(disabled)
    _atomic_write(skills_state_path(), state)


class SkillArgs(BaseModel):
    name: str = Field(description="skill 名（见系统提示词 Skills 段）")


def skill_tool(skills: dict[str, Skill]) -> Tool:
    async def load(args: SkillArgs, context: ToolContext) -> str:
        skill = skills.get(args.name)
        if skill is None:
            if context.telemetry is not None:
                context.telemetry.skill_used = {
                    "skill_name": args.name,
                    "source": "unknown",
                    "body_chars": 0,
                    "ok": False,
                    "error": f"没有启用的 skill：{args.name}",
                }
            raise ToolError(f"没有启用的 skill：{args.name}；可用：{', '.join(skills) or '无'}")
        body = skill.body()
        if context.telemetry is not None:
            context.telemetry.skill_used = {
                "skill_name": skill.name,
                "source": skill.source,
                "body_chars": len(body),
                "ok": True,
                "error": None,
            }
        return f"# Skill: {skill.name}\n{body}"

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


# 审计修复 #8：强领域技能按仓库特征按需曝光，避免无关仓库白交常驻 Token 税
_DOMAIN_SKILL_PROJECT_MARKERS: dict[str, tuple[str, ...]] = {
    "cpp-build": (
        "CMakeLists.txt", "Makefile", "meson.build", "BUILD.bazel", "*.cpp", "*.cc", "*.c",
    ),
    "gdb": ("CMakeLists.txt", "Makefile", "*.cpp", "*.cc", "*.c", "*.rs"),
    "ffmpeg": ("*.mp4", "*.mkv", "*.mov", "*.ts", "*.m3u8", "*.flv", "*.webm"),
    "terraform-plan-review": ("*.tf", "*.tfvars"),
}


def filter_skills_for_workspace(skills: list[Skill], root: Path | None) -> list[Skill]:
    """过滤掉与当前仓库完全无关的强领域内置技能（项目级技能不受限，所有技能仍可按名加载）。"""
    if root is None or not root.is_dir():
        return skills
    filtered: list[Skill] = []
    for sk in skills:
        markers = _DOMAIN_SKILL_PROJECT_MARKERS.get(sk.name)
        if markers is None or sk.source == "project":
            filtered.append(sk)
            continue
        matched = False
        for pat in markers:
            try:
                if any(root.glob(pat)):
                    matched = True
                    break
            except OSError:
                continue
        if matched:
            filtered.append(sk)
    return filtered


def skills_note(skills: list[Skill], *, root: Path | None = None) -> str | None:
    visible = filter_skills_for_workspace(skills, root) if root is not None else skills
    if not visible:
        return None
    lines = "\n".join(f"- `{skill.name}`: {skill.description}" for skill in visible)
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
    source: str | None = None  # 插件贡献来源（plugin:<名字>）；None 表示用户 hooks.json


# 插件贡献的钩子统一限制单次超时上限，避免拖住回合
PLUGIN_HOOK_TIMEOUT_SECONDS = 5.0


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

    async def _run(
        self, hook: HookConfig, payload: dict[str, Any]
    ) -> tuple[int, str, str, bool, int]:
        started = time.monotonic()
        from xsgent.agent.process_environment import build_target_env

        env = build_target_env(
            profile="hook",
            overrides={"XSGENT_HOOK_EVENT": hook.event, "XSGENT_HOOK_NAME": hook.name},
        ).env
        try:
            proc = await asyncio.create_subprocess_shell(
                hook.command,
                cwd=self.cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **hidden_window_kwargs(),
            )
        except OSError as exc:
            _log.warning("钩子 %s 启动失败：%s", hook.name, exc)
            return -1, "", "", False, round((time.monotonic() - started) * 1000)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        timeout = min(hook.timeout, PLUGIN_HOOK_TIMEOUT_SECONDS) if hook.source else hook.timeout
        try:
            out, err = await asyncio.wait_for(proc.communicate(data), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            _log.warning("钩子 %s 超时（%ss），已忽略", hook.name, timeout)
            return -1, "", "", True, round((time.monotonic() - started) * 1000)
        code = proc.returncode if proc.returncode is not None else -1
        decode = lambda raw: raw.decode("utf-8", "replace").strip()[: self.max_output]  # noqa: E731
        return code, decode(out), decode(err), False, round((time.monotonic() - started) * 1000)

    async def _dispatch(
        self, event: HookEvent, payload: dict[str, Any], tool: str | None = None
    ) -> HookDecision:
        texts: list[str] = []
        records: list[dict[str, object]] = []
        for hook in self._matching(event, tool):
            code, out, err, timed_out, duration_ms = await self._run(
                hook, {"event": event, **payload}
            )
            blocked = code == 2
            records.append(
                {
                    "event": event,
                    "hook_name": hook.name,
                    "tool": tool,
                    "exit_code": code,
                    "blocked": blocked,
                    "timed_out": timed_out,
                    "duration_ms": duration_ms,
                    "output_chars": len(out) + len(err),
                }
            )
            if blocked:
                return HookDecision(
                    block=True,
                    text=err or out or f"钩子 {hook.name} 拦截",
                    records=tuple(records),
                )
            if code == 0 and out:
                texts.append(out)
            elif code not in (0, -1):
                _log.info("钩子 %s 退出码 %s，忽略：%s", hook.name, code, err[:200])
        return HookDecision(text="\n".join(texts), records=tuple(records))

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
        return HookDecision(text=decision.text, records=decision.records)  # post_tool 不拦截

    async def stop(self, session_id: str, answer: str) -> HookDecision:
        return await self._dispatch(
            "stop", {"session_id": session_id, "answer": answer, "cwd": str(self.cwd)}
        )


# ---- experts -----------------------------------------------------------------------

BUILTIN_EXPERTS: tuple[ExpertSpec, ...] = (
    ExpertSpec(
        name="sys-triage",
        title="系统排查专家",
        description=(
            "排查 Linux 设备与服务故障：异常重启/kdump/pstore、OOM/内存与吞吐、"
            "systemd/开机耗时、网络/ethtool/tcpdump、内核驱动/PCIe/温度、远端 SSH 只读取证"
        ),
        persona=(
            "默认只读排查本机或远端设备（优先 ssh_exec），不改配置、不杀进程、不重启服务；"
            "命令带超时与行数上限，结论严格区分已证实、推断和未确认。"
        ),
        skills=("sys-triage",),
        tools="all",
        builtin=True,
    ),
    ExpertSpec(
        name="cpp-expert",
        title="C/C++ 分析与调试专家",
        description=(
            "C/C++ 语义与构建分析、ELF/动态库/符号排查（ldd/readelf/nm/objdump/strings），"
            "以及崩溃、卡死、死锁、内存错误复现与 gdb/sanitizer 取证（默认不改项目源码）"
        ),
        persona=(
            "按证据定位 C/C++ 问题：可运行符号/ELF 工具与构建复现，只写临时脚本和构建产物，"
            "不改项目源码；区分源码事实、编译环境假设与运行实测。"
        ),
        skills=("cpp-triage",),
        tools="all",
        builtin=True,
    ),
    ExpertSpec(
        name="av-expert",
        title="音视频专家",
        description="FFmpeg、编解码、封装、推拉流、PCAP/TS 同步、音画不同步与花屏排查",
        persona="用流参数、帧级时序与抓包负载证据定位问题，保留原始媒体。",
        skills=("av-triage",),
        tools="all",
        builtin=True,
    ),
    ExpertSpec(
        name="explorer",
        title="调研与审查员",
        description=(
            "只读查找实现位置、梳理调用链、复核证据（含只读沙箱命令：git diff/log、python3、"
            "tar/jq/checksum），或审查改动与方案的边界条件、并发风险和逻辑漏洞"
        ),
        persona=(
            "只读追踪调用路径、复核证据或审查回归，只报告可说明触发条件与行号的结论；"
            "可用 run_command 在只读沙箱里执行 git diff/log、python3 离线统计、解压查看归档，"
            "不得修改项目文件。"
        ),
        skills=("trace-code",),
        tools="inspect",
        builtin=True,
    ),
    ExpertSpec(
        name="verifier",
        title="验收员",
        description=(
            "作为意图与熵增守门人独立核对验收标准、diff 契约与结构克制度，"
            "不修改代码、不盲目重跑全量检查"
        ),
        persona=(
            "独立核对验收标准与改动边界：向上检查意图对齐与非目标，向下检查越界、平行实现与熵增；"
            "不修改被验收代码，不重复跑开发分支已报告的同类全量检查，仅对存疑点做定向只读复现。"
        ),
        skills=("verify-task",),
        tools="inspect",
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
    tools: Literal["all", "inspect", "read_only"] = "all"
    model: str | None = None
    reasoning_effort: str | None = None
    timeout_seconds: int | None = None
    isolation: Literal["none", "worktree"] = "none"
    mcp_servers: list[str] = Field(default_factory=list)
    pinned: bool = True

    def to_spec(self, *, builtin: bool = False) -> ExpertSpec:
        if not NAME_RE.match(self.name):
            raise ValueError(f"专家名不合法：{self.name}（小写字母、数字、- 和 _）")
        timeout = self.timeout_seconds
        if timeout is not None and (isinstance(timeout, bool) or timeout < 1 or timeout > 3600):
            raise ValueError(f"专家 {self.name} 的 timeout_seconds 必须在 1-3600 秒之间")
        return ExpertSpec(
            name=self.name,
            title=self.title or self.name,
            description=self.description or self.title or self.name,
            persona=self.persona,
            skills=tuple(s for s in self.skills if s),
            tools=self.tools,
            model=self.model or None,
            reasoning_effort=self.reasoning_effort or None,
            timeout_seconds=timeout,
            isolation=self.isolation,
            mcp_servers=tuple(s.strip() for s in self.mcp_servers if s and s.strip()),
            pinned=self.pinned,
            builtin=builtin,
        )

    @classmethod
    def from_spec(cls, spec: ExpertSpec) -> ExpertConfig:
        data = asdict(spec)
        data.pop("builtin", None)
        data["skills"] = list(spec.skills)
        data["mcp_servers"] = list(spec.mcp_servers)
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


def load_features(
    root: Path,
    *,
    extra_hooks: Iterable[HookConfig] = (),
    extra_skills: Iterable[Skill] = (),
) -> Features:
    """按当前文件状态装配；任何一项读失败都只影响那一项。

    ``extra_hooks`` / ``extra_skills`` 来自当前不可变扩展快照：用户文件式配置优先，
    插件贡献同名冲突时保留文件式版本。
    """
    try:
        own = discover_skills(root)
    except OSError:
        own = []
    skills = [skill for skill in own if skill.enabled]
    own_names = {skill.name for skill in own}
    present_names = {skill.name for skill in skills}
    for extra in extra_skills:
        if not extra.enabled or extra.name in own_names or extra.name in present_names:
            continue
        skills.append(extra)
        present_names.add(extra.name)
    by_name = {skill.name: skill for skill in skills}
    device: dict[str, Skill] | None = None

    def loader(name: str) -> str | None:
        """专家的默认 skill：自己的 skill 被停用就不加载；不是自己的再到本机其他目录找。"""
        nonlocal device
        skill = by_name.get(name)
        if skill is None and name not in own_names:
            if device is None:  # 用到才扫描，平时每回合不多读这些目录
                device = {item.name: item for item in discover_device_skills(root)}
            skill = device.get(name)
        try:
            return skill.body() if skill is not None else None
        except OSError:
            return None

    from xsgent.agent.context import estimate_tokens

    # 内置短手册随专家注入，提示词和遥测只列出公开展示的技能。
    briefs = {name for spec in BUILTIN_EXPERTS for name in spec.skills}
    visible = [s for s in skills if s.source != "builtin" or s.name not in briefs]
    skill_catalog = tuple(
        {
            "name": skill.name,
            "source": skill.source,
            "desc_tokens": estimate_tokens(skill.description),
        }
        for skill in visible
    )
    skill_paths: dict[str, tuple[str, str]] = {}
    for skill in skills:
        try:
            skill_paths[str(skill.path.resolve())] = (skill.name, skill.source)
        except OSError:
            skill_paths[str(skill.path)] = (skill.name, skill.source)

    hooks = [hook for hook in load_hooks() if hook.enabled]
    user_hook_names = {hook.name for hook in hooks}
    for extra_hook in extra_hooks:
        if not extra_hook.enabled or extra_hook.name in user_hook_names:
            continue
        clamped = extra_hook.model_copy(
            update={
                "timeout": min(extra_hook.timeout, PLUGIN_HOOK_TIMEOUT_SECONDS),
                "source": extra_hook.source or "plugin",
            }
        )
        hooks.append(clamped)
        user_hook_names.add(clamped.name)
    agent = AgentFeatures(
        experts=load_experts(),
        skill_loader=loader,
        hooks=ShellHookRunner(hooks, cwd=root) if hooks else None,
        skill_catalog=skill_catalog,
        skill_paths=skill_paths,
    )
    note = skills_note(visible, root=root)
    return Features(
        agent=agent,
        skills=skills,
        notes=[note] if note else [],
        tools=[skill_tool(by_name)] if skills else [],
    )
