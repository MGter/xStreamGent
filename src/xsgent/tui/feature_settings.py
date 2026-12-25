"""设置页里的三个独立分页：专家、Skills、Hooks。

每个编辑器是一个自包含的部件：从扩展层读出当前配置，在内存里编辑，``save()`` 时校验并
写回各自的文件（``experts.json`` / ``skills.json`` / ``hooks.json``）。下一回合生效。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    Input,
    OptionList,
    Select,
    SelectionList,
    Static,
    Switch,
    TextArea,
)
from textual.widgets.option_list import Option
from textual.widgets.selection_list import Selection

from xsgent.extensions import features as feat


class _ListEditor(Vertical):
    """左边列表 + 右边表单的通用编辑器。"""

    DEFAULT_CSS = """
    _ListEditor { height: auto; }
    _ListEditor .editor-body { height: auto; }
    _ListEditor OptionList { width: 24; height: 18; margin-right: 1; }
    _ListEditor .editor-form { width: 1fr; height: auto; }
    _ListEditor .editor-form Input { margin-bottom: 0; }
    _ListEditor .editor-buttons { height: 3; }
    _ListEditor .editor-buttons Button { margin-right: 1; min-width: 8; }
    _ListEditor .field-label { color: $text-muted; height: 1; margin-top: 1; }
    _ListEditor TextArea { height: 6; }
    """

    prefix = "item"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.items: list[Any] = []
        self.index: int | None = None
        self._loading = False

    # 子类实现 ------------------------------------------------------------------
    def label(self, item: Any) -> str:
        raise NotImplementedError

    def new_item(self) -> Any:
        raise NotImplementedError

    def compose_form(self) -> ComposeResult:
        raise NotImplementedError

    def load_form(self, item: Any) -> None:
        raise NotImplementedError

    def read_form(self, item: Any) -> Any:
        raise NotImplementedError

    # 通用逻辑 ------------------------------------------------------------------
    def compose(self) -> ComposeResult:
        with Horizontal(classes="editor-body"):
            yield OptionList(id=f"{self.prefix}-list")
            with VerticalScroll(classes="editor-form"):
                yield from self.compose_form()
        with Horizontal(classes="editor-buttons"):
            yield Button("新增", id=f"{self.prefix}-add", compact=True)
            yield Button("删除", id=f"{self.prefix}-remove", compact=True, variant="error")

    def on_mount(self) -> None:
        self._refresh_list()
        if self.items:
            self._select(0)

    def _refresh_list(self) -> None:
        options = self.query_one(f"#{self.prefix}-list", OptionList)
        options.clear_options()
        options.add_options([Option(self.label(item)) for item in self.items])
        if self.index is not None and self.items:
            options.highlighted = self.index

    def _select(self, index: int) -> None:
        self.commit()
        self.index = index
        self._loading = True
        try:
            self.load_form(self.items[index])
        finally:
            self._loading = False
        options = self.query_one(f"#{self.prefix}-list", OptionList)
        if options.highlighted != index:
            options.highlighted = index

    def commit(self) -> None:
        """把表单写回当前条目（切换条目、保存前调用）。"""
        if self.index is None or self.index >= len(self.items) or self._loading:
            return
        self.items[self.index] = self.read_form(self.items[self.index])
        options = self.query_one(f"#{self.prefix}-list", OptionList)
        if self.index < options.option_count:
            options.replace_option_prompt_at_index(self.index, self.label(self.items[self.index]))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == f"{self.prefix}-list" and event.option_index != self.index:
            self._select(event.option_index)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == f"{self.prefix}-add":
            event.stop()
            self.commit()
            self.items.append(self.new_item())
            self.index = None
            self._refresh_list()
            self._select(len(self.items) - 1)
        elif event.button.id == f"{self.prefix}-remove":
            event.stop()
            if self.index is None or not self.items:
                return
            del self.items[self.index]
            self.index = None
            self._refresh_list()
            if self.items:
                self._select(0)


class ExpertsEditor(_ListEditor):
    """专家（常驻子代理角色）：角色设定、默认 skill、工具范围、模型、隔离、是否常驻。"""

    DEFAULT_CSS = """
    ExpertsEditor #expert-skills { width: 1fr; height: 9; margin-right: 0; }
    """

    prefix = "expert"

    def __init__(self, root: Path | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.items = [feat.ExpertConfig.from_spec(spec) for spec in feat.load_experts().values()]
        self.choices = feat.skill_choices(root)  # 本机能找到的全部 skill
        self._picked: set[str] = set()  # 当前专家选中的 skill（含被筛选隐藏的）

    def label(self, item: feat.ExpertConfig) -> str:
        pin = "★" if item.pinned else "·"
        return f"{pin} {item.title or item.name}"

    def new_item(self) -> feat.ExpertConfig:
        existing = {item.name for item in self.items}
        index = 1
        while f"expert-{index}" in existing:
            index += 1
        return feat.ExpertConfig(name=f"expert-{index}", title="新专家", description="")

    def compose_form(self) -> ComposeResult:
        yield Static("名字（branch_spawn 的 role 参数，小写字母/数字/-）", classes="field-label")
        yield Input(id="expert-name")
        yield Static("显示名", classes="field-label")
        yield Input(id="expert-title")
        yield Static("什么时候找它（一句话，进主代理提示词）", classes="field-label")
        yield Input(id="expert-description")
        yield Static("角色设定（追加到它的系统提示词）", classes="field-label")
        yield TextArea(id="expert-persona", soft_wrap=True)
        yield Static(
            f"默认 skill（共 {len(self.choices)} 个，点一下或按空格勾选；已选的排在最前）",
            classes="field-label",
        )
        yield Input(id="expert-skill-filter", placeholder="筛选：输入 skill 名或说明里的词")
        yield SelectionList[str](id="expert-skills")
        yield Static("工具范围 / 隔离方式", classes="field-label")
        with Horizontal(classes="model-row"):
            yield Select(
                [
                    ("全部工具", "all"),
                    ("只读 + 沙箱命令", "inspect"),
                    ("纯只读工具", "read_only"),
                ],
                id="expert-tools",
                allow_blank=False,
            )
            yield Select(
                [("共享工作区", "none"), ("独立 worktree", "worktree")],
                id="expert-isolation",
                allow_blank=False,
            )
        yield Static("模型（留空继承默认/父代理）", classes="field-label")
        yield Input(id="expert-model")
        yield Static("思考强度（如 low/medium/high，留空继承）", classes="field-label")
        yield Input(id="expert-effort")
        yield Static("超时上限（秒，1-3600，留空继承全局）", classes="field-label")
        yield Input(id="expert-timeout")
        with Horizontal(classes="switch-row"):
            yield Switch(id="expert-pinned")
            yield Static("常驻：列进主代理提示词，/swarm 优先使用")

    def load_form(self, item: feat.ExpertConfig) -> None:
        self.query_one("#expert-name", Input).value = item.name
        self.query_one("#expert-title", Input).value = item.title
        self.query_one("#expert-description", Input).value = item.description
        self.query_one("#expert-persona", TextArea).text = item.persona
        self._picked = set(item.skills)
        skill_filter = self.query_one("#expert-skill-filter", Input)
        with skill_filter.prevent(Input.Changed):
            skill_filter.value = ""
        self._fill_skills()
        self.query_one("#expert-tools", Select).value = item.tools
        self.query_one("#expert-isolation", Select).value = item.isolation
        self.query_one("#expert-model", Input).value = item.model or ""
        self.query_one("#expert-effort", Input).value = item.reasoning_effort or ""
        self.query_one("#expert-timeout", Input).value = (
            str(item.timeout_seconds) if item.timeout_seconds is not None else ""
        )
        self.query_one("#expert-pinned", Switch).value = item.pinned

    def read_form(self, item: feat.ExpertConfig) -> feat.ExpertConfig:
        self._sync_picked()
        kept = [name for name in item.skills if name in self._picked]  # 原有顺序不变
        skills = kept + sorted(self._picked - set(kept))
        raw_timeout = self.query_one("#expert-timeout", Input).value.strip()
        timeout_val = int(raw_timeout) if raw_timeout.isdecimal() else None
        return item.model_copy(
            update={
                "name": self.query_one("#expert-name", Input).value.strip(),
                "title": self.query_one("#expert-title", Input).value.strip(),
                "description": self.query_one("#expert-description", Input).value.strip(),
                "persona": self.query_one("#expert-persona", TextArea).text.strip(),
                "skills": skills,
                "tools": self.query_one("#expert-tools", Select).value,
                "isolation": self.query_one("#expert-isolation", Select).value,
                "model": self.query_one("#expert-model", Input).value.strip() or None,
                "reasoning_effort": self.query_one("#expert-effort", Input).value.strip() or None,
                "timeout_seconds": timeout_val,
                "pinned": self.query_one("#expert-pinned", Switch).value,
            }
        )

    def _fill_skills(self) -> None:
        """按筛选词重画 skill 列表：已选的在前；选了但本机找不到的也列出来，方便取消。"""
        needle = self.query_one("#expert-skill-filter", Input).value.strip().lower()
        known = {skill.name for skill in self.choices}
        rows: list[tuple[str, feat.Skill | None]] = [
            (name, None) for name in sorted(self._picked - known)
        ]
        rows.extend((skill.name, skill) for skill in self.choices)
        if needle:
            rows = [
                (name, skill)
                for name, skill in rows
                if needle in name.lower() or (skill and needle in skill.description.lower())
            ]
        rows.sort(key=lambda row: row[0] not in self._picked)  # 稳定排序：组内顺序不变
        box = self.query_one("#expert-skills", SelectionList)
        box.clear_options()
        box.add_options(
            Selection(_skill_label(name, skill), name, name in self._picked) for name, skill in rows
        )

    def _sync_picked(self) -> None:
        """把列表里看得见的勾选状态并回 _picked（被筛选隐藏的保持原样）。"""
        box = self.query_one("#expert-skills", SelectionList)
        visible = {box.get_option_at_index(i).value for i in range(box.option_count)}
        self._picked = (self._picked - visible) | set(box.selected)

    @on(Input.Changed, "#expert-skill-filter")
    def _filter_skills(self, event: Input.Changed) -> None:
        event.stop()
        self._sync_picked()
        self._fill_skills()

    def collect(self) -> list[feat.ExpertConfig]:
        """提交当前表单内容并返回内存中的专家列表（不写盘）。"""
        self.commit()
        return list(self.items)

    def save(self) -> None:
        items = self.collect()
        feat.check_experts(items)
        feat.save_experts(items)


def _skill_label(name: str, skill: feat.Skill | None) -> Text:
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(name, style="bold")
    if skill is None:
        text.append("  [未找到]", style="dim")
        return text
    text.append(f"  [{feat.SKILL_SOURCE_LABELS[skill.source]}] ", style="dim")
    text.append(skill.description[:80])
    return text


class HooksEditor(_ListEditor):
    """钩子：事件、工具匹配、命令、超时、启用。"""

    prefix = "hook"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.items = feat.load_hooks()

    def label(self, item: feat.HookConfig) -> str:
        mark = "●" if item.enabled else "○"
        return f"{mark} {item.name} · {item.event}"

    def new_item(self) -> feat.HookConfig:
        return feat.HookConfig(name=f"hook-{len(self.items) + 1}")

    def compose_form(self) -> ComposeResult:
        yield Static("名字", classes="field-label")
        yield Input(id="hook-name")
        yield Static("事件", classes="field-label")
        yield Select(
            [(feat.HOOK_EVENT_LABELS[e], e) for e in feat.HOOK_EVENTS],
            id="hook-event",
            allow_blank=False,
        )
        yield Static(
            "工具匹配（pre/post_tool 用，通配符：run_command、mcp__*、*）", classes="field-label"
        )
        yield Input(id="hook-matcher")
        yield Static(
            "命令（stdin 收到 JSON；退出码 2 = 拦截/要求继续，stderr 为原因）",
            classes="field-label",
        )
        yield Input(id="hook-command", placeholder="python ~/.xsgent/hooks/guard.py")
        yield Static("超时（秒）", classes="field-label")
        yield Input(id="hook-timeout")
        with Horizontal(classes="switch-row"):
            yield Switch(id="hook-enabled")
            yield Static("启用")
        yield Static(
            "钩子只读用户级配置（~/.xsgent/hooks.json），不会执行仓库里自带的钩子。",
            classes="key-note",
        )

    def load_form(self, item: feat.HookConfig) -> None:
        self.query_one("#hook-name", Input).value = item.name
        self.query_one("#hook-event", Select).value = item.event
        self.query_one("#hook-matcher", Input).value = item.matcher
        self.query_one("#hook-command", Input).value = item.command
        self.query_one("#hook-timeout", Input).value = f"{item.timeout:g}"
        self.query_one("#hook-enabled", Switch).value = item.enabled

    def read_form(self, item: feat.HookConfig) -> feat.HookConfig:
        try:
            timeout = float(self.query_one("#hook-timeout", Input).value or 30)
        except ValueError:
            timeout = item.timeout
        return feat.HookConfig(
            name=self.query_one("#hook-name", Input).value.strip() or item.name,
            event=self.query_one("#hook-event", Select).value,  # type: ignore[arg-type]
            matcher=self.query_one("#hook-matcher", Input).value.strip() or "*",
            command=self.query_one("#hook-command", Input).value.strip(),
            timeout=max(0.5, min(timeout, 600)),
            enabled=self.query_one("#hook-enabled", Switch).value,
        )

    def collect(self) -> list[feat.HookConfig]:
        """提交当前表单内容并返回内存中的钩子列表（不写盘）。"""
        self.commit()
        return list(self.items)

    def save(self) -> None:
        items = self.collect()
        feat.check_hooks(items)
        feat.save_hooks(items)


class SkillsEditor(Vertical):
    """skill 列表：开关启用；新增 skill 放到目录里即可被发现。"""

    DEFAULT_CSS = """
    SkillsEditor { height: auto; }
    SkillsEditor .skill-row { height: auto; margin-bottom: 1; }
    SkillsEditor .skill-row Static { width: 1fr; padding: 0 0 0 1; }
    """

    def __init__(self, root: Path | None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.root = root
        self.skills = feat.discover_skills(root)

    def compose(self) -> ComposeResult:
        if not self.skills:
            yield Static("还没有 skill。")
        for index, skill in enumerate(self.skills):
            with Horizontal(classes="skill-row"):
                yield Switch(skill.enabled, id=f"skill-{index}")
                text = Text()
                text.append(skill.name, style="bold")
                text.append(f"  [{skill.source}]", style="dim")
                text.append(f"\n{skill.description}", style="")
                yield Static(text)
        dirs = "\n".join(
            f"  {source}: {path}/<名字>/SKILL.md" for source, path in feat.skill_dirs(self.root)
        )
        yield Static(
            "新增 skill：在下列目录建 <名字>/SKILL.md（开头 --- name / description ---），"
            f"同名时后者覆盖前者：\n{dirs}\n"
            "本机其他 agent 的 skill 只在「专家」页供勾选，被专家选中才加载；"
            f'要多扫描几个目录，在 {feat.skills_state_path()} 里加 "extra_dirs": ["目录"]。',
            classes="key-note",
        )

    @on(Switch.Changed)
    def _stop(self, event: Switch.Changed) -> None:
        event.stop()

    def collect(self) -> set[str]:
        """返回当前界面勾选后应停用的 skill 名集合（不写盘）。"""
        return {
            skill.name
            for index, skill in enumerate(self.skills)
            if not self.query_one(f"#skill-{index}", Switch).value
        }

    def save(self) -> None:
        feat.save_disabled_skills(self.collect())
