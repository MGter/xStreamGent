"""TUI 模态屏幕：权限审批弹窗（默认拒绝，fail-closed）与快捷键/命令帮助弹窗。"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.geometry import Offset
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Input,
    OptionList,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
    TextArea,
)
from textual.widgets.option_list import Option

from xsgent import model_catalog, persona
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import MAX_CUSTOM_CHARS, AskOutcome, AskRequest, AskResponse
from xsgent.agent.session import Session, SessionError
from xsgent.app import providers as provider_service
from xsgent.app.settings import SettingsSaveRequest, fresh_settings, save_all_settings
from xsgent.app.settings_cas import read_settings_snapshot
from xsgent.app.turns import EFFORT_LABELS
from xsgent.config import (
    API_DEFAULT_BASE_URLS,
    API_KINDS,
    API_LABELS,
    DEFAULT_AGENT_NAME,
    DEFAULT_API_KIND,
    DEFAULT_PROVIDER_ID,
    DEFAULT_USER_NAME,
    SUGGEST_COUNT_MAX,
    ProviderConfig,
    Settings,
    normalize_base_url,
    normalize_reasoning_effort,
    normalize_suggest_count,
)
from xsgent.llm import ToolCall
from xsgent.model_catalog import ModelListError, cache_age, model_choices
from xsgent.tui.feature_settings import ExpertsEditor, HooksEditor, SkillsEditor
from xsgent.tui.formatting import FileChange, diff_line_style, prettify_arguments
from xsgent.tui.keymap import (
    ACTIONS,
    DEFAULT_KEYS,
    FIXED_KEYS,
    key_display,
    load_keymap,
    validate_key,
)
from xsgent.tui.provider_settings import ProvidersEditor, format_provider_test
from xsgent.tui.theme import THEMES
from xsgent.tui.widgets import (
    SLASH_COMMAND_DESCRIPTIONS,
    AssistantMessage,
    ToolResultBlock,
    subagent_state,
    transcript_widgets,
)


class ApprovalScreen(ModalScreen[ApprovalOutcome]):
    """审批弹窗：单层圆角卡片展示工具、升权目标与理由、JSON 参数高亮及文件 diff 预览。

    默认焦点在「拒绝」，键盘 y 允许、n 或 Esc 拒绝；直接关闭弹窗（没有返回值）
    按拒绝处理，符合 fail-closed。
    """

    DEFAULT_CSS = """
    ApprovalScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.58);
    }
    ApprovalScreen > #approval-card {
        width: 88;
        max-width: 94%;
        height: auto;
        max-height: 88%;
        background: $surface;
        border: round $warning;
        padding: 1 2;
    }
    ApprovalScreen #approval-scroll {
        height: auto;
        max-height: 24;
    }
    ApprovalScreen #approval-body {
        height: auto;
    }
    ApprovalScreen #approval-actions {
        height: auto;
        align: right middle;
        margin-top: 1;
        padding-top: 1;
        border-top: solid $panel;
    }
    ApprovalScreen #approval-keys {
        width: 1fr;
        content-align: left middle;
    }
    ApprovalScreen Button {
        min-width: 16;
        height: 1 !important;
        min-height: 1 !important;
        border: none !important;
        padding: 0 2;
        margin-left: 1;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("y", "allow", "允许一次"),
        Binding("a", "allow_session", "本会话始终允许"),
        Binding("n", "reject", "拒绝"),
        Binding("escape", "reject", "拒绝", show=False),
    ]

    def __init__(
        self,
        request: ApprovalRequest,
        call: ToolCall | None = None,
        change: FileChange | None = None,
    ) -> None:
        super().__init__()
        self.request = request
        self.call = call
        self.change = change

    def compose(self) -> ComposeResult:
        dark = self.app.current_theme.dark
        card = Vertical(id="approval-card")
        card.border_title = " ⚠ 需要审批 "
        with card:
            with VerticalScroll(id="approval-scroll"):
                yield Static(self._build_body(dark=dark), id="approval-body")
            with Horizontal(id="approval-actions"):
                keys = "y 允许一次 · n / Esc / Enter（默认焦点）拒绝"
                if self.request.rule is not None:
                    keys = "y 允许一次 · a 本会话始终允许 · n / Esc / Enter（默认焦点）拒绝"
                yield Static(Text(keys, style="dim"), id="approval-keys")
                yield Button("允许一次 (y)", id="allow", variant="success")
                if self.request.rule is not None:
                    yield Button("始终允许 (a)", id="allow-session", variant="primary")
                yield Button("拒绝 (n)", id="reject", variant="error")

    def _build_body(self, *, dark: bool = True) -> RenderableType:
        request = self.request
        header = Text()
        header.append("⚠ 需要审批", style="bold #d29922")
        header.append("  ·  请确认是否放行本次工具调用", style="dim")
        if request.agent and request.agent != "main":
            header.append(f"  [{request.agent}]", style="bold #e5a93c")
        header.append("\n")

        header.append("工具        ", style="dim")
        header.append(request.tool_name, style="bold #6cb6ff")
        header.append("\n")

        if request.requested_roots:
            header.append("申请写目录  ", style="dim")
            header.append("、".join(request.requested_roots), style="bold #f85149")
            header.append("\n")
            reason = request.display_reason or request.reason or "未说明理由"
            header.append("理由        ", style="dim")
            header.append(reason)
        elif request.requested_mode is not None:
            header.append("申请升权到  ", style="dim")
            header.append(request.requested_mode.value, style="bold #f85149")
            header.append("\n")
            reason = request.display_reason or request.reason or "未说明理由"
            header.append("理由        ", style="dim")
            header.append(reason)
        else:
            header.append("动作        ", style="dim")
            header.append("执行该工具")
            if request.display_reason:
                header.append("\n")
                header.append("说明        ", style="dim")
                header.append(request.display_reason)

        if request.rule is not None:
            header.append("\n")
            header.append("始终允许时  ", style="dim")
            header.append(f"本会话内记住「{request.rule}」", style="#8b949e")

        parts: list[RenderableType] = [header]

        if self.call is not None and self.call.name == request.tool_name:
            parts.append(
                Text(
                    "\n── 调用参数 ────────────────────────────────────────",
                    style="dim",
                )
            )
            parts.append(
                Syntax(
                    prettify_arguments(self.call),
                    "json",
                    theme="monokai" if dark else "friendly",
                    line_numbers=False,
                    word_wrap=True,
                    background_color="default",
                )
            )
        if self.change is not None:
            parts.append(self._change_section(self.change))
        return Group(*parts)

    @staticmethod
    def _change_section(change: FileChange) -> RenderableType:
        divider = Text("\n── 文件变更 ────────────────────────────────────────", style="dim")
        summary = Text()
        summary.append("新增文件" if change.new_file else "修改文件", style="bold")
        summary.append(f"  +{change.added} 行", style="bold #3fb950")
        summary.append(f"  -{change.removed} 行", style="bold #f85149")
        summary.append(f"  （原 {change.old_lines} 行 → 新 {change.new_lines} 行）", style="dim")
        lines: list[RenderableType] = [divider, summary]
        if change.diff_lines:
            diff_block = Text()
            for index, raw in enumerate(change.diff_lines):
                if index > 0:
                    diff_block.append("\n")
                diff_block.append("│ ", style="dim")
                diff_block.append(raw, style=diff_line_style(raw) or "dim")
            lines.append(diff_block)
        else:
            lines.append(Text("│ （内容没有变化）", style="dim"))
        if change.truncated:
            lines.append(Text("  …（diff 已截断）", style="dim"))
        return Group(*lines)

    def on_mount(self) -> None:
        self.query_one("#reject", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        outcome = {
            "allow": ApprovalOutcome.ALLOWED_ONCE,
            "allow-session": ApprovalOutcome.ALLOWED_SESSION,
        }.get(event.button.id or "", ApprovalOutcome.REJECTED)
        self.dismiss(outcome)

    def action_allow(self) -> None:
        self.dismiss(ApprovalOutcome.ALLOWED_ONCE)

    def action_allow_session(self) -> None:
        if self.request.rule is not None:
            self.dismiss(ApprovalOutcome.ALLOWED_SESSION)

    def action_reject(self) -> None:
        self.dismiss(ApprovalOutcome.REJECTED)


class AskScreen(ModalScreen[AskResponse]):
    """交互式提问弹窗：题面 + 3–4 个选项（推荐项带 ✦ 推荐 并默认高亮）+ 自定义回答 + 跳过。

    键盘：1–4 直接选择并提交；↑/↓ 移动、Enter 选中当前高亮；o 聚焦自定义输入；Esc 跳过。
    默认高亮推荐项（没有则第一项），不会自动提交。
    """

    DEFAULT_CSS = """
    AskScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.58);
    }
    AskScreen > #ask-card {
        width: 88;
        max-width: 94%;
        height: auto;
        max-height: 88%;
        background: $surface;
        border: round $primary;
        padding: 1 2;
    }
    AskScreen #ask-scroll {
        height: auto;
        max-height: 24;
    }
    AskScreen #ask-question {
        height: auto;
        margin-bottom: 1;
    }
    AskScreen #ask-options {
        height: auto;
        max-height: 12;
        background: $surface;
    }
    AskScreen #ask-desc {
        height: auto;
        min-height: 1;
        margin-top: 1;
    }
    AskScreen #ask-custom {
        margin-top: 1;
    }
    AskScreen #ask-actions {
        height: auto;
        align: right middle;
        margin-top: 1;
        padding-top: 1;
        border-top: solid $panel;
    }
    AskScreen #ask-keys {
        width: 1fr;
        content-align: left middle;
    }
    AskScreen Button {
        min-width: 12;
        height: 1 !important;
        min-height: 1 !important;
        border: none !important;
        padding: 0 2;
        margin-left: 1;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "skip", "跳过"),
        Binding("o", "focus_custom", "其他回答", show=False),
    ]

    def __init__(self, request: AskRequest) -> None:
        super().__init__()
        self.request = request

    def compose(self) -> ComposeResult:
        card = Vertical(id="ask-card")
        card.border_title = (
            f" ❓ {self.request.header} " if self.request.header else " ❓ 需要你的选择 "
        )
        options = [
            Option(
                f"{index}. {option.label}" + ("  ✦ 推荐" if option.recommended else ""),
                id=option.id,
            )
            for index, option in enumerate(self.request.options, start=1)
        ]
        key_parts = ["1–4 直接选择", "↑↓ + Enter"]
        if self.request.allow_custom:
            key_parts.append("o 其他回答")
        if self.request.allow_skip:
            key_parts.append("Esc 跳过")
        keys = " · ".join(key_parts)
        with card:
            with VerticalScroll(id="ask-scroll"):
                yield Static(Text(self.request.question), id="ask-question")
                yield OptionList(*options, id="ask-options")
                yield Static("", id="ask-desc")
                if self.request.allow_custom:
                    yield Input(placeholder="其他回答（输入后 Enter 提交）", id="ask-custom")
            with Horizontal(id="ask-actions"):
                yield Static(Text(keys, style="dim"), id="ask-keys")
                if self.request.allow_skip:
                    yield Button("跳过 (Esc)", id="skip")
                yield Button("提交 (Enter)", id="submit", variant="primary")

    def on_mount(self) -> None:
        picker = self.query_one("#ask-options", OptionList)
        default = next(
            (index for index, option in enumerate(self.request.options) if option.recommended),
            0,
        )
        picker.highlighted = default
        picker.focus()
        self._update_desc(default)

    def _update_desc(self, index: int | None) -> None:
        """在列表下方展示当前高亮选项的序号、推荐标记与说明。"""
        desc = self.query_one("#ask-desc", Static)
        options = self.request.options
        if index is None or not (0 <= index < len(options)):
            desc.update("")
            return
        option = options[index]
        parts = [f"{index + 1}/{len(options)} · {option.label}"]
        if option.recommended:
            parts.append("✦ 推荐")
        if option.description:
            parts.append(option.description)
        desc.update(Text(" · ".join(parts), style="dim"))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_id:
            ids = [option.id for option in self.request.options]
            if event.option_id in ids:
                self._update_desc(ids.index(event.option_id))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id:
            self.dismiss(AskResponse(AskOutcome.ANSWERED, option_id=event.option_id))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "ask-custom":
            event.stop()
            text = event.input.value.strip()
            # 设计 0019 §3.1：自定义输入框空文本按 Enter 不提交并保持弹窗
            if not text or not self.request.allow_custom:
                return
            self.dismiss(AskResponse(AskOutcome.CUSTOM, text=text[:MAX_CUSTOM_CHARS]))

    def _custom_input(self) -> Input | None:
        if not self.request.allow_custom:
            return None
        try:
            return self.query_one("#ask-custom", Input)
        except Exception:
            return None

    def on_key(self, event: events.Key) -> None:
        """数字键 1–4 直接提交对应选项（在自定义输入框里输入时不拦截）。"""
        custom = self._custom_input()
        if custom is not None and self.focused is custom:
            return
        if event.key in ("1", "2", "3", "4"):
            index = int(event.key) - 1
            if index < len(self.request.options):
                event.stop()
                event.prevent_default()
                self.dismiss(
                    AskResponse(AskOutcome.ANSWERED, option_id=self.request.options[index].id)
                )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "skip":
            self.action_skip()
        elif event.button.id == "submit":
            self._submit()

    def _submit(self) -> None:
        """有自定义文本时按自定义回答提交；否则提交当前高亮选项。"""
        custom = self._custom_input()
        if custom is not None:
            text = custom.value.strip()
            if text:
                self.dismiss(AskResponse(AskOutcome.CUSTOM, text=text[:MAX_CUSTOM_CHARS]))
                return
        picker = self.query_one("#ask-options", OptionList)
        index = picker.highlighted
        if index is not None and 0 <= index < len(self.request.options):
            self.dismiss(AskResponse(AskOutcome.ANSWERED, option_id=self.request.options[index].id))

    def action_focus_custom(self) -> None:
        custom = self._custom_input()
        if custom is not None:
            custom.focus()

    def action_skip(self) -> None:
        if self.request.allow_skip:
            self.dismiss(AskResponse(AskOutcome.SKIPPED))


class RenameScreen(ModalScreen[bool]):
    DEFAULT_CSS = """
    RenameScreen { align: center middle; }
    RenameScreen.floating { background: transparent; }
    RenameScreen > Vertical { width: 62; max-width: 94%; height: auto;
        border: round $primary; background: $surface; padding: 1 2; }
    RenameScreen Horizontal { height: 3; align: right middle; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "dismiss", "取消")]

    def __init__(self, session: Session) -> None:
        super().__init__(classes="floating")
        self.session = session

    def compose(self) -> ComposeResult:
        with Vertical() as card:
            card.border_title = "重命名会话"
            yield Input(self.session.title or "", placeholder="输入新标题", id="rename-title")
            with Horizontal():
                yield Button("取消", id="cancel")
                yield Button("保存", variant="primary", id="save")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._save()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self._save()
        else:
            self.dismiss(False)

    def _save(self) -> None:
        try:
            self.session.set_title(self.query_one(Input).value)
        except (SessionError, ValueError) as exc:
            self.notify(str(exc), severity="error")
            return
        self.dismiss(True)


@dataclass(frozen=True)
class SettingsResult:
    """设置页保存后的结果：模型/网络配置与快捷键。"""

    settings: Settings
    keys: dict[str, str]


class KeyButton(Button):
    """显示一个动作当前按键的按钮；点击后进入录制状态，下一次按键即为新快捷键。"""

    def __init__(self, action_id: str, key: str) -> None:
        super().__init__(key_display(key), id=f"key-{action_id.replace('.', '-')}", compact=True)
        self.action_id = action_id
        self.key = key
        self.capturing = False

    def set_key(self, key: str) -> None:
        self.key = key
        self.capturing = False
        self.label = key_display(key)
        self.remove_class("capturing")

    def start_capture(self) -> None:
        self.capturing = True
        self.label = "请按新快捷键…（Esc 取消）"
        self.add_class("capturing")

    def cancel_capture(self) -> None:
        self.set_key(self.key)

    def on_key(self, event: events.Key) -> None:
        if not self.capturing:
            return
        event.stop()
        event.prevent_default()
        if event.key == "escape":
            self.cancel_capture()
            return
        screen = self.screen
        if isinstance(screen, SettingsScreen):
            screen.assign_key(self, event.key)

    def on_blur(self) -> None:
        if self.capturing:
            self.cancel_capture()


class SettingsScreen(ModalScreen[SettingsResult]):
    """设置弹窗：按分页组织，新增设置项时加一个 TabPane 或在现有分页里加一行即可。"""

    DEFAULT_CSS = """
    SettingsScreen { align: center middle; }
    SettingsScreen.floating { background: transparent; }
    SettingsScreen > Vertical { width: 96; max-width: 96%; height: 34; max-height: 96%;
        border: round $primary; background: $surface; padding: 0 2; }
    SettingsScreen TabbedContent { height: 1fr; }
    SettingsScreen TabPane { padding: 0; }
    SettingsScreen #settings-buttons { height: 3; align: right middle; }
    SettingsScreen #settings-buttons Button { min-width: 10; margin-left: 1; }
    SettingsScreen Static { height: auto; }
    SettingsScreen .key-row { height: 1; margin-bottom: 1; }
    SettingsScreen .key-name { width: 14; text-style: bold; }
    SettingsScreen .key-desc { width: 1fr; color: $text-muted; }
    SettingsScreen KeyButton { width: 30; }
    SettingsScreen KeyButton.capturing { background: $warning 40%; }
    SettingsScreen .model-row { height: auto; }
    SettingsScreen #model-pick { width: 1fr; }
    SettingsScreen #refresh-models { width: auto; margin: 1 0 0 1; }
    SettingsScreen .models-status { height: 1; }
    SettingsScreen .key-note { color: $text-muted; margin-top: 1; }
    SettingsScreen .persona-label { margin-top: 1; }
    SettingsScreen TextArea { height: 8; }
    SettingsScreen .switch-row { height: auto; margin-top: 1; }
    SettingsScreen .switch-row Static { width: 1fr; padding: 1 0 0 1; }
    SettingsScreen #default-test { width: auto; margin-top: 1; }
    SettingsScreen .provider-default-buttons { height: 3; }
    SettingsScreen #api, SettingsScreen #reasoning-effort { margin-bottom: 1; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        ("escape", "dismiss", "取消"),
        ("ctrl+s", "save", "保存"),
    ]

    def __init__(
        self,
        base: Settings,
        current: Settings,
        override: str | None,
        keys: Mapping[str, str] | None = None,
        *,
        title: str = "Alt+P",
        root: Path | None = None,
    ) -> None:
        super().__init__(classes="floating")
        self.root = root
        # Cross-client settings editing must start with a coherent disk snapshot.
        (self.base, self.current, self.keys), self.settings_revision = read_settings_snapshot(
            lambda: (*fresh_settings(base), load_keymap())
        )
        self.override = override
        self.title_key = title
        self._last_api = self.current.api if self.current.api in API_KINDS else DEFAULT_API_KIND

    @property
    def capturing_key(self) -> bool:
        """正在录制快捷键时，App 暂停全局快捷键，让按键交给录制按钮。"""
        return any(button.capturing for button in self.query(KeyButton))

    def compose(self) -> ComposeResult:
        with Vertical() as card:
            card.border_title = f"{self.title_key} · TUI 设置"
            card.border_subtitle = "Ctrl+S 保存 · Esc 取消"
            with TabbedContent(id="settings-tabs"):
                with TabPane("模型与网络", id="tab-model"), VerticalScroll():
                    yield from self._compose_model()
                with TabPane("模型来源", id="tab-providers"), VerticalScroll():
                    yield Static("", id="default-summary", classes="key-note")
                    with Horizontal(classes="provider-default-buttons"):
                        yield Button("测试默认来源", id="default-test", compact=True)
                    yield Static("", id="default-test-result", classes="key-note")
                    yield ProvidersEditor(self.current, id="providers-editor")
                with TabPane("对话", id="tab-chat"), VerticalScroll():
                    yield from self._compose_chat()
                with TabPane("身份", id="tab-identity"), VerticalScroll():
                    yield from self._compose_identity()
                with TabPane("快捷键", id="tab-keys"), VerticalScroll():
                    yield from self._compose_keys()
                with TabPane("专家", id="tab-experts"), VerticalScroll():
                    yield Static(
                        "常驻分支专家角色：branch_spawn(role=名字) 委派，"
                        "在独立上下文里研究，只交回结论。",
                        classes="key-note",
                    )
                    yield ExpertsEditor(self.root, id="experts-editor")
                with TabPane("Skills", id="tab-skills"), VerticalScroll():
                    yield SkillsEditor(self.root, id="skills-editor")
                with TabPane("Hooks", id="tab-hooks"), VerticalScroll():
                    yield HooksEditor(id="hooks-editor")
            with Horizontal(id="settings-buttons"):
                yield Button("恢复默认", id="reset")
                yield Button("取消", id="cancel")
                yield Button("保存", variant="primary", id="save")

    def _compose_model(self) -> ComposeResult:
        if self.override:
            note = f"本会话指定了 {self.override}，/model default 可跟随默认值"
            yield Static(Text(note, style="#d29922"))
        yield Static("默认模型 · 从列表选择，或直接输入")
        with Horizontal(classes="model-row"):
            yield Select[str]([], prompt="从接口获取的模型…", id="model-pick")
            yield Button("↻ 刷新列表", id="refresh-models", compact=True)
        yield Input(self.current.model, id="model")
        yield Static("", id="models-status", classes="models-status")
        yield Static("默认来源接口形式 · 也显示在“模型来源”页的默认来源摘要里")
        api_value = self.current.api if self.current.api in API_KINDS else DEFAULT_API_KIND
        yield Select(
            [(API_LABELS[kind], kind) for kind in API_KINDS],
            value=api_value,
            id="api",
            allow_blank=False,
        )
        yield Static("API Base URL · 请求会携带当前 API Key，请只填可信地址")
        yield Input(self.current.base_url, id="base-url")
        yield Static("思考强度 · auto 表示不发送任何思考参数，由服务端决定")
        effort_value = normalize_reasoning_effort(self.current.reasoning_effort) or "auto"
        effort_keys: list[str] = [
            "auto",
            *model_catalog.model_reasoning_efforts(self.current, self.current.model),
        ]
        if effort_value not in effort_keys:
            effort_keys.append(effort_value)
        yield Select(
            [(f"{key} · {EFFORT_LABELS.get(key, key)}", key) for key in effort_keys],
            value=effort_value,
            id="reasoning-effort",
            allow_blank=False,
        )
        yield Static("HTTP(S) 代理 · 留空使用系统代理")
        yield Input(self.current.proxy or "", placeholder="http://127.0.0.1:7890", id="proxy")
        yield Static("目标评估模型 · 留空跟随主模型")
        yield Select[str]([], prompt="跟随主模型", id="judge-pick")
        yield Input(self.current.judge_model or "", id="judge-model")

    def _compose_chat(self) -> ComposeResult:
        with Horizontal(classes="switch-row"):
            yield Switch(self.current.privacy_proxy.enabled, id="privacy-proxy")
            yield Static("模型请求脱敏 · 实验性，默认关闭；可能影响性能和 LLM 理解")
        with Horizontal(classes="switch-row"):
            yield Switch(self.current.privacy_proxy.mask_project_titles, id="privacy-project")
            yield Static("Project 标题脱敏 · 仅开启代理后生效")
        with Horizontal(classes="switch-row"):
            yield Switch(
                self.current.privacy_proxy.mask_private_ipv4 is not False, id="privacy-ipv4"
            )
            yield Static("脱敏内网 IPv4（RFC1918）")
        with Horizontal(classes="switch-row"):
            yield Switch(
                self.current.privacy_proxy.mask_private_ipv6 is not False, id="privacy-ipv6"
            )
            yield Static("脱敏内网 IPv6（ULA）")
        with Horizontal(classes="switch-row"):
            yield Switch(self.current.suggest_next, id="suggest-next")
            yield Static("下一问建议 · 每次回答后额外请求一次模型，生成可能的后续提问")
        yield Static("每次生成条数（默认 3，1-5 条）")
        yield Select(
            [(f"{count} 条", str(count)) for count in range(1, SUGGEST_COUNT_MAX + 1)],
            value=str(normalize_suggest_count(self.current.suggest_count)),
            id="suggest-count",
            allow_blank=False,
        )
        yield Static(
            "建议显示在输入框上方：输入框为空时按 Tab 依次填入，或直接点击；会多消耗少量 Token。",
            classes="key-note",
        )
        with Horizontal(classes="switch-row"):
            yield Switch(self.current.animate_status, id="animate-status")
            yield Static("活动状态栏动画 · 关闭后只显示静态符号（减少动态效果 / 无动画）")
        yield Static(
            "关闭动画不影响计时与 token；TERM=dumb 或终端编码不支持 Unicode 时也会退回静态符号。",
            classes="key-note",
        )

    def _compose_identity(self) -> ComposeResult:
        yield Static("你的名字 · 欢迎卡片和对话里的称呼，新会话默认使用")
        yield Input(self.current.user_name, placeholder=DEFAULT_USER_NAME, id="user-name")
        yield Static("助手名字")
        yield Input(self.current.agent_name, placeholder=DEFAULT_AGENT_NAME, id="agent-name")
        yield Static(
            f"SOUL.md · 助手的人设、语气与习惯（{persona.soul_path()}）", classes="persona-label"
        )
        yield TextArea(persona.read_text(persona.soul_path()), soft_wrap=True, id="soul")
        yield Static(
            f"USER.md · 关于你的信息与偏好（{persona.user_profile_path()}）",
            classes="persona-label",
        )
        yield TextArea(persona.read_text(persona.user_profile_path()), soft_wrap=True, id="user-md")
        yield Static(
            "名字全局保存到 identity.json；两份 Markdown 每轮注入系统提示词，留空即不设置。",
            classes="key-note",
        )

    # ---- 模型列表 -----------------------------------------------------------

    def on_mount(self) -> None:
        base_url = self.current.base_url
        self._fill_model_options(model_choices(self.current, base_url))
        age = cache_age(base_url)
        if age is None or age > 600:  # 没有缓存或超过 10 分钟：后台刷新一次
            self._load_models(base_url, self.current.proxy or "")
        else:
            self._set_models_status(
                f"{len(model_choices(self.current, base_url))} 个可选模型（缓存）"
            )
        self._refresh_default_summary()

    def _refresh_default_summary(self) -> None:
        """默认来源摘要：与“模型与网络”页的接口形式、Base URL 同一数据源。"""
        with contextlib.suppress(Exception):
            api_widget = self.query_one("#api", Select).value
            api = (
                api_widget
                if isinstance(api_widget, str) and api_widget in API_KINDS
                else DEFAULT_API_KIND
            )
            raw_url = self.query_one("#base-url", Input).value.strip()
            url = raw_url or API_DEFAULT_BASE_URLS.get(api, "")
            has_key = bool(self.current.api_key.get_secret_value())
            key_state = "已配置（只写不读）" if has_key else "未配置"
            self.query_one("#default-summary", Static).update(
                Text(
                    f"默认来源 default（顶层配置） · 接口 {API_LABELS.get(api, api)} · "
                    f"地址 {url} · 密钥 {key_state}\n"
                    "接口形式、地址与思考强度在“模型与网络”页修改，这里同步显示。",
                    style="dim",
                )
            )

    @on(Input.Changed, "#base-url")
    def _base_url_changed(self, event: Input.Changed) -> None:
        if event.input.id == "base-url":
            self._refresh_default_summary()

    @on(Select.Changed, "#api")
    def _api_changed(self, event: Select.Changed) -> None:
        api = event.value if isinstance(event.value, str) and event.value in API_KINDS else None
        if api is None:
            return
        base_input = self.query_one("#base-url", Input)
        current_url = base_input.value.strip()
        default_urls = set(API_DEFAULT_BASE_URLS.values())
        old_default = API_DEFAULT_BASE_URLS.get(self._last_api)
        # 空地址或仍是某个接口形式的默认地址时换成新接口形式的默认地址；用户手填的不覆盖
        if not current_url or current_url == old_default or current_url.rstrip("/") in default_urls:
            base_input.value = API_DEFAULT_BASE_URLS.get(api, "")
        self._last_api = api
        self._refresh_default_summary()

    def _fill_model_options(self, models: list[str]) -> None:
        current = self.query_one("#model", Input).value.strip()
        judge = self.query_one("#judge-model", Input).value.strip()
        pick = self.query_one("#model-pick", Select)
        judge_pick = self.query_one("#judge-pick", Select)
        labels = {opt.model: opt.label for opt in self.current.model_picker}

        def label(model: str) -> str:
            text = labels.get(model)
            return f"{text} · {model}" if text and text != model else model

        pick.set_options((label(m), m) for m in models)
        judge_pick.set_options((label(m), m) for m in models)
        for select, value in ((pick, current), (judge_pick, judge)):
            with select.prevent(Select.Changed):
                if value in models:
                    select.value = value
                else:
                    select.clear()

    def _set_models_status(self, text: str, *, error: bool = False) -> None:
        self.query_one("#models-status", Static).update(
            Text(text, style="#d29922" if error else "dim")
        )

    @work(exclusive=True, group="models")
    async def _load_models(self, base_url: str, proxy: str) -> None:
        """请求 /models（用页面上正在编辑的地址与代理），完成后刷新下拉框。"""
        self._set_models_status("正在获取模型列表…")
        try:
            await model_catalog.fetch_models(self.base, base_url=base_url, proxy=proxy)
        except ModelListError as exc:
            self._set_models_status(f"获取模型列表失败：{exc}；可直接输入模型名", error=True)
            return
        models = model_choices(self.current, base_url)
        self._fill_model_options(models)
        self._set_models_status(f"{len(models)} 个可选模型")

    @on(Select.Changed, "#model-pick")
    def _model_picked(self, event: Select.Changed) -> None:
        if isinstance(event.value, str):
            self.query_one("#model", Input).value = event.value

    @on(Select.Changed, "#judge-pick")
    def _judge_picked(self, event: Select.Changed) -> None:
        self.query_one("#judge-model", Input).value = (
            event.value if isinstance(event.value, str) else ""
        )

    def _compose_keys(self) -> ComposeResult:
        for action in ACTIONS:
            with Horizontal(classes="key-row"):
                yield Static(action.label, classes="key-name")
                yield Static(action.description, classes="key-desc")
                yield KeyButton(action.id, self.keys[action.id])
        fixed = " · ".join(f"{key_display(k)} {v}" for k, v in FIXED_KEYS.items())
        yield Static(
            "点击按键后直接按下新的组合键；只能用 Alt / Ctrl 组合键或 F 键。\n"
            f"固定键不可修改：{fixed}",
            classes="key-note",
        )

    def assign_key(self, button: KeyButton, key: str) -> None:
        """录制到新按键：校验可用性和冲突，通过后写入按钮（保存时才真正生效）。"""
        try:
            validate_key(key)
        except ValueError as exc:
            self.notify(str(exc), severity="warning")
            return  # 保持录制状态，让用户换一个键
        for other in self.query(KeyButton):
            if other is not button and other.key == key:
                label = next(a.label for a in ACTIONS if a.id == other.action_id)
                self.notify(f"{key_display(key)} 已分配给「{label}」", severity="warning")
                return
        button.set_key(key)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.focus_next()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if isinstance(event.button, KeyButton):
            event.stop()
            for other in self.query(KeyButton):
                if other is not event.button and other.capturing:
                    other.cancel_capture()
            event.button.start_capture()
        elif event.button.id == "refresh-models":
            base_url = self.query_one("#base-url", Input).value.strip()
            if not base_url.startswith(("http://", "https://")):
                self._set_models_status("请先填写有效的 API Base URL", error=True)
                return
            self._load_models(base_url, self.query_one("#proxy", Input).value.strip())
        elif event.button.id == "default-test":
            self._start_default_test()
        elif event.button.id == "reset":
            self._reset_active_tab()
        elif event.button.id == "save":
            self.action_save()
        else:
            self.dismiss()

    def _reset_active_tab(self) -> None:
        active = self.query_one(TabbedContent).active
        if active == "tab-chat":
            self.query_one("#privacy-proxy", Switch).value = self.base.privacy_proxy.enabled
            self.query_one(
                "#privacy-project", Switch
            ).value = self.base.privacy_proxy.mask_project_titles
            self.query_one("#privacy-ipv4", Switch).value = (
                self.base.privacy_proxy.mask_private_ipv4 is not False
            )
            self.query_one("#privacy-ipv6", Switch).value = (
                self.base.privacy_proxy.mask_private_ipv6 is not False
            )
            self.query_one("#suggest-next", Switch).value = self.base.suggest_next
            with self.query_one("#suggest-count", Select).prevent(Select.Changed):
                self.query_one("#suggest-count", Select).value = str(
                    normalize_suggest_count(self.base.suggest_count)
                )
            self.query_one("#animate-status", Switch).value = self.base.animate_status
            return
        if active == "tab-identity":
            # 只重置名字；人设文本不自动清空，避免误删
            self.query_one("#user-name", Input).value = DEFAULT_USER_NAME
            self.query_one("#agent-name", Input).value = DEFAULT_AGENT_NAME
            return
        if active == "tab-keys":
            for button in self.query(KeyButton):
                button.set_key(DEFAULT_KEYS[button.action_id])
            return
        if active == "tab-providers":
            self.query_one(ProvidersEditor).reset(self.base)
            self.query_one("#default-test-result", Static).update("")
            return
        self.query_one("#model", Input).value = self.base.model
        self.query_one("#base-url", Input).value = self.base.base_url
        self.query_one("#proxy", Input).value = self.base.proxy or ""
        self.query_one("#judge-model", Input).value = self.base.judge_model or ""
        api_value = self.base.api if self.base.api in API_KINDS else DEFAULT_API_KIND
        with self.query_one("#api", Select).prevent(Select.Changed):
            self.query_one("#api", Select).value = api_value
        self._last_api = api_value
        effort_value = normalize_reasoning_effort(self.base.reasoning_effort) or "auto"
        with self.query_one("#reasoning-effort", Select).prevent(Select.Changed):
            self.query_one("#reasoning-effort", Select).value = effort_value
        self._refresh_default_summary()

    def _start_default_test(self) -> None:
        api_widget = self.query_one("#api", Select).value
        api = (
            api_widget
            if isinstance(api_widget, str) and api_widget in API_KINDS
            else DEFAULT_API_KIND
        )
        raw_url = self.query_one("#base-url", Input).value.strip() or API_DEFAULT_BASE_URLS.get(
            api, ""
        )
        try:
            base_url = normalize_base_url(raw_url, "默认来源地址")
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        has_key = bool(self.current.api_key.get_secret_value())
        provider = ProviderConfig(
            id=DEFAULT_PROVIDER_ID,
            name="默认",
            api=api,
            base_url=base_url,
            api_key=self.current.api_key if has_key else None,
            source="config",
        )
        self._run_default_test(provider)

    @work(exclusive=True, group="default-test")
    async def _run_default_test(self, provider: ProviderConfig) -> None:
        button = self.query_one("#default-test", Button)
        result_widget = self.query_one("#default-test-result", Static)
        button.disabled = True
        button.label = "测试中…"
        result_widget.update(Text("正在测试默认来源…", style="dim"))
        try:
            result = await provider_service.test_provider(self.current, provider, model=None)
            result_widget.update(format_provider_test(result))
        except Exception as exc:  # 测试失败显示原因，不崩页面
            result_widget.update(Text(f"✗ 测试失败：{exc}", style="#f85149"))
        finally:
            with contextlib.suppress(NoMatches):
                button.disabled = False
                button.label = "测试默认来源"

    def action_save(self) -> None:
        keys = {button.action_id: button.key for button in self.query(KeyButton)}
        try:
            api_widget = self.query_one("#api", Select).value
            api = (
                api_widget
                if isinstance(api_widget, str) and api_widget in API_KINDS
                else DEFAULT_API_KIND
            )
            effort_widget = self.query_one("#reasoning-effort", Select).value
            effort = effort_widget if isinstance(effort_widget, str) else "auto"
            forms = self.query_one(ProvidersEditor).collect()
            experts = self.query_one(ExpertsEditor).collect()
            disabled_skills = self.query_one(SkillsEditor).collect()
            hooks = self.query_one(HooksEditor).collect()
            result = save_all_settings(
                SettingsSaveRequest(
                    base=self.base,
                    current=self.current,
                    expected_revision=self.settings_revision,
                    refresh_persisted=True,
                    model=self.query_one("#model", Input).value,
                    base_url=self.query_one("#base-url", Input).value,
                    proxy=self.query_one("#proxy", Input).value,
                    judge_model=self.query_one("#judge-model", Input).value,
                    api=api,
                    reasoning_effort=effort,
                    providers=forms,
                    provider_existing=self.base.providers,
                    user_name=self.query_one("#user-name", Input).value,
                    agent_name=self.query_one("#agent-name", Input).value,
                    suggest_next=self.query_one("#suggest-next", Switch).value,
                    privacy_proxy={
                        "enabled": self.query_one("#privacy-proxy", Switch).value,
                        "mask_project_titles": self.query_one("#privacy-project", Switch).value,
                        "mask_private_ipv4": self.query_one("#privacy-ipv4", Switch).value,
                        "mask_private_ipv6": self.query_one("#privacy-ipv6", Switch).value,
                    },
                    suggest_count=self.query_one("#suggest-count", Select).value,
                    animate_status=self.query_one("#animate-status", Switch).value,
                    experts=experts,
                    hooks=hooks,
                    keys=keys,
                    disabled_skills=disabled_skills,
                    soul=self.query_one("#soul", TextArea).text,
                    user_profile=self.query_one("#user-md", TextArea).text,
                )
            )
        except (ValueError, OSError) as exc:
            self.notify(str(exc), severity="error")
            return
        self.dismiss(SettingsResult(result.settings, result.keys))


MESSAGE_MENU_ACTIONS: dict[str, dict[str, str]] = {
    "assistant": {
        "copy": "复制",
        "quote": "引用到输入框",
        "fork": "从这里分支新会话",
    },
    "user": {
        "copy": "复制",
        "paste": "填回输入框",
        "fork": "从这里分支（重新提问）",
    },
}


class MessageMenu(ModalScreen[str | None]):
    """对话消息的右键菜单：在鼠标位置弹出，返回所选动作 id；Esc 或点外面取消。"""

    DEFAULT_CSS = """
    MessageMenu { background: transparent; }
    MessageMenu > OptionList {
        width: auto;
        min-width: 22;
        height: auto;
        border: round $primary;
        background: $surface;
        padding: 0;
    }
    """
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "dismiss(None)", "取消")]

    def __init__(self, kind: str, at: Offset) -> None:
        super().__init__()
        self.kind = kind
        self.at = at

    def compose(self) -> ComposeResult:
        actions = MESSAGE_MENU_ACTIONS[self.kind]
        yield OptionList(*(Option(label, id=key) for key, label in actions.items()))

    def on_mount(self) -> None:
        menu = self.query_one(OptionList)
        menu.highlighted = 0
        menu.focus()
        size = self.app.size
        width, height = 26, len(MESSAGE_MENU_ACTIONS[self.kind]) + 2
        x = max(0, min(self.at.x, size.width - width))
        y = max(0, min(self.at.y, size.height - height))
        menu.styles.offset = (x, y)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option_id)

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:  # 点到菜单外面
            self.dismiss(None)


class ThemeScreen(ModalScreen[str]):
    """配色选择：移动高亮即时预览，Enter / 点击确定，Esc 还原。返回最终使用的主题名。"""

    DEFAULT_CSS = """
    ThemeScreen { align: right top; background: transparent; }
    ThemeScreen > OptionList {
        width: 38; height: auto; max-height: 90%; margin: 1 1 0 0;
        background: $surface; border: round $primary; padding: 0 1;
        border-subtitle-color: $text-muted;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [("escape", "cancel", "取消")]

    def __init__(self, current: str) -> None:
        super().__init__(classes="floating")  # 不压暗：要看得见预览效果
        self.original = current

    def compose(self) -> ComposeResult:
        options: list[Option] = []
        for theme in THEMES:
            label = Text("● " if theme.name == self.original else "  ")
            label.append(f"{theme.name:<18}")
            colors = (theme.primary, theme.success, theme.warning, theme.error, theme.secondary)
            for color in colors:  # 色样必须是主题自己的颜色：用背景色画，不经过前景色的换色
                label.append(" ", style=f"on {color}")
            options.append(Option(label, id=theme.name))
        picker = OptionList(*options)
        picker.border_title = "配色"
        picker.border_subtitle = "↑↓ 预览 · Enter 确定 · Esc 取消"
        yield picker

    def on_mount(self) -> None:
        names = [theme.name for theme in THEMES]
        picker = self.query_one(OptionList)
        picker.highlighted = names.index(self.original) if self.original in names else 0
        picker.focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_id:
            self.app.theme = event.option_id

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_id or self.original)

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:  # 点到弹窗外面（含再点一次打开它的按钮）
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(self.original)


class HelpScreen(ModalScreen[None]):
    """快捷键与斜杠命令速查弹窗（默认 Alt+H 打开/关闭，可改键；Esc / Enter / q 关闭）。"""

    DEFAULT_CSS = """
    HelpScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.58);
    }
    HelpScreen > #help-card {
        width: 84;
        max-width: 94%;
        height: auto;
        max-height: 88%;
        background: $surface;
        border: round $primary;
        padding: 1 2;
    }
    HelpScreen #help-scroll {
        height: auto;
        max-height: 24;
    }
    HelpScreen #help-footer {
        height: auto;
        margin-top: 1;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close", "关闭", show=False),
        Binding("enter", "close", "关闭", show=False),
        Binding("q", "close", "关闭", show=False),
    ]

    def __init__(self, keys: Mapping[str, str] | None = None) -> None:
        super().__init__()
        self.keys = dict(keys or DEFAULT_KEYS)

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:  # 点到弹窗外面（含再点一次打开它的按钮）
            self.dismiss()

    def compose(self) -> ComposeResult:
        card = Vertical(id="help-card")
        card.border_title = " ✦ 快捷键与命令速查 "
        help_key = key_display(self.keys["help"])
        with card:
            with VerticalScroll(id="help-scroll"):
                yield Static(self._build_content(self.keys))
            yield Static(
                Text(f"── 按 Esc / Enter / {help_key} / q 关闭 ──", style="dim"),
                id="help-footer",
            )

    @staticmethod
    def _build_content(keys: Mapping[str, str] | None = None) -> Text:
        current = dict(keys or DEFAULT_KEYS)
        hotkeys = [
            ("Enter", "发送消息或执行当前斜杠命令"),
            ("Esc 再按 f", "给看得见的按钮和列表贴字母，按字母跳转；i 回到输入框"),
            *((key_display(current[a.id]), a.description) for a in ACTIONS),
            ("r / s", "目录与 Git 面板：刷新 / 切换暂存区"),
            ("L", "Git 面板：切换提交历史，f 切换范围（业务/当前/全部），Enter 查看"),
            ("j k g G / Ctrl+D Ctrl+U", "文件面板与预览中移动、翻页"),
            ("v", "用 $VISUAL / $EDITOR（默认 vim）编辑文件"),
            ("Tab", "接受幽灵补全，或在斜杠命令/参数候选之间循环"),
            ("↑ / ↓", "浏览已发送的输入历史"),
            ("点击工具行", "展开或收起执行详情"),
            ("子代理面板 点击 / Enter", "查看该子代理的内部调用（运行中实时刷新）"),
            ("Ctrl+C", "运行中中断当前回合；空闲清空草稿；空输入双击退出"),
            ("Ctrl+Q", "立即退出 xSgent"),
        ]
        body = Text()
        body.append("键盘与交互\n", style="bold #d97757")
        key_width = max(cell_len(key) for key, _ in hotkeys) + 3
        for key, desc in hotkeys:
            pad = " " * max(1, key_width - cell_len(key))
            body.append(f"  {key}{pad}", style="bold #e5a93c")
            body.append(f"{desc}\n", style="dim")

        body.append("\n斜杠命令\n", style="bold #d97757")
        cmd_rows = [
            (f"{cmd} {usage}".strip(), desc)
            for cmd, (usage, desc) in SLASH_COMMAND_DESCRIPTIONS.items()
        ]
        cmd_width = max(cell_len(label) for label, _ in cmd_rows) + 3
        for index, (label, desc) in enumerate(cmd_rows):
            if index > 0:
                body.append("\n")
            pad = " " * max(1, cmd_width - cell_len(label))
            body.append(f"  {label}{pad}", style="bold #6cb6ff")
            body.append(desc, style="dim")
        return body

    def action_close(self) -> None:
        self.dismiss(None)


class SubagentDetailScreen(ModalScreen[None]):
    """子代理内部调用详情：回放子会话消息，运行中实时追加并逐字显示生成中的回复（Esc / q 关闭）。"""

    DEFAULT_CSS = """
    SubagentDetailScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.58);
    }
    SubagentDetailScreen > #subagent-card {
        width: 90%;
        height: 90%;
        background: $background;
        border: round $primary;
        padding: 0 1;
    }
    SubagentDetailScreen #subagent-header { height: auto; padding-bottom: 1; }
    SubagentDetailScreen #subagent-log { height: 1fr; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close", "关闭", show=False),
        Binding("q", "close", "关闭", show=False),
    ]

    def __init__(
        self,
        child_id: str,
        *,
        record: Callable[[], dict[str, Any] | None],
        load: Callable[[], Session | None],
    ) -> None:
        super().__init__()
        self.child_id = child_id
        self._record = record  # 父会话里该子代理的最新记录（状态、阶段、用量）
        self._load = load  # 取子会话：运行中是内存里的同一个对象，否则从磁盘加载
        self._session: Session | None = None
        self._messages: list[Any] | None = None  # 已回放的消息列表对象（压缩后会换新）
        self._shown = 0
        self._pending: dict[str, ToolResultBlock] = {}
        self._draft: AssistantMessage | None = None  # 正在逐字生成的回复
        self._draft_text = ""

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:  # 点到弹窗外面（含再点一次打开它的按钮）
            self.dismiss()

    def compose(self) -> ComposeResult:
        card = Vertical(id="subagent-card")
        row = self._record() or {}
        card.border_title = f" ✦ {row.get('label') or '子代理'} 内部调用 "
        card.border_subtitle = " Esc / q 关闭 · 点击工具行展开结果 "
        with card:
            yield Static(markup=False, id="subagent-header")
            yield VerticalScroll(id="subagent-log")

    async def on_mount(self) -> None:
        await self._refresh()
        self.query_one("#subagent-log").focus()
        self.set_interval(0.1, self._refresh)  # 10Hz：逐字文本足够顺滑

    def _child_running(self) -> bool:
        row = self._record()
        return bool(row) and row.get("status") == "running"

    async def _refresh(self) -> None:
        row = self._record() or {}
        running = self._child_running()
        header = Text()
        label, color = subagent_state(row)
        header.append(f"● {label}  ", style=color)
        header.append(str(row.get("description", "")), style="bold")
        if row.get("model"):
            header.append(f"  {row['model']}", style="dim")
        if self._session is None:
            try:
                self._session = self._load()
            except SessionError as exc:
                header.append(f"\n无法读取子会话：{exc}", style="#f85149")
        log = self.query_one("#subagent-log", VerticalScroll)
        session = self._session
        if session is None:
            self._set_header(header)
            return
        usage = session.usage.total_tokens or (row.get("usage") or {}).get("total_tokens", 0)
        header.append(f" · {len(session.messages)} 条消息 · {usage} tokens", style="dim")
        self._set_header(header)
        messages = session.messages
        agent_name = str(row.get("label") or session.label or "subagent")
        if messages is not self._messages or len(messages) < self._shown:
            await log.remove_children()  # 首次或子会话压缩后换了消息列表：整体重建
            self._messages, self._shown, self._pending, self._draft = messages, 0, {}, None
        at_bottom = log.scroll_y >= log.max_scroll_y - 1
        new: list[Any] = []
        for message in messages[self._shown :]:
            new.extend(
                transcript_widgets(
                    message,
                    self._pending,
                    user_name="委派任务",
                    agent_name=agent_name,
                    running=running,
                )
            )
        self._shown = len(messages)
        if not running:  # 子代理已结束：仍没结果的调用不再显示执行中
            for block in self._pending.values():
                block.mark_finished("（没有记录到结果）")
            self._pending = {}
        if new:
            await log.mount_all(new, before=self._draft)  # 正式消息排在草稿前
        changed = bool(new) or await self._update_draft(log, row, running, agent_name)
        if changed and at_bottom:
            log.scroll_end(animate=False)

    async def _update_draft(
        self, log: VerticalScroll, row: dict[str, Any], running: bool, agent_name: str
    ) -> bool:
        """正在生成的回复显示为草稿块；整条落入子会话（消息数变化）后移除。"""
        stream = row.get("stream")
        text = ""
        if running and isinstance(stream, tuple) and stream[0] == self._shown:
            text = str(stream[1])
        if not text:
            if self._draft is None:
                return False
            await self._draft.remove()
            self._draft, self._draft_text = None, ""
            return True
        if text == self._draft_text:
            return False
        if self._draft is None:
            self._draft = AssistantMessage(agent_name)
            await log.mount(self._draft)
        self._draft_text = text
        await self._draft.markdown.update(text)
        return True

    def _set_header(self, header: Text) -> None:
        widget = self.query_one("#subagent-header", Static)
        if widget.content != header:
            widget.update(header)

    def action_close(self) -> None:
        self.dismiss(None)


class UploadAttachmentScreen(ModalScreen[Path | None]):
    """选择要附加到消息的图片或文件：支持浏览目录、快捷目录与直接粘贴路径。"""

    DEFAULT_CSS = """
    UploadAttachmentScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.58);
    }
    UploadAttachmentScreen > #upload-card {
        width: 82;
        max-width: 94%;
        height: 28;
        max-height: 88%;
        background: $surface;
        border: round $primary;
        padding: 1 2;
    }
    UploadAttachmentScreen #upload-title {
        text-style: bold;
        margin-bottom: 1;
    }
    UploadAttachmentScreen #upload-path-row {
        height: auto;
        margin-bottom: 1;
    }
    UploadAttachmentScreen #upload-path-input {
        width: 1fr;
    }
    UploadAttachmentScreen #upload-add-btn {
        min-width: 10;
        margin-left: 1;
    }
    UploadAttachmentScreen #upload-quick-row {
        height: auto;
        margin-bottom: 1;
    }
    UploadAttachmentScreen .upload-quick-btn {
        min-width: 8;
        margin-right: 1;
        height: 1;
    }
    UploadAttachmentScreen #upload-dir-label {
        height: 1;
        color: $text-muted;
    }
    UploadAttachmentScreen #upload-list {
        height: 1fr;
        border: round $panel;
        margin: 0 0 1 0;
    }
    UploadAttachmentScreen #upload-error {
        height: auto;
        color: $error;
        margin-bottom: 1;
    }
    UploadAttachmentScreen #upload-actions {
        height: auto;
        align: right middle;
    }
    UploadAttachmentScreen #upload-cancel-btn {
        min-width: 10;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "取消", show=False),
    ]

    def __init__(self, root: Path, *, allow_hidden: bool = False) -> None:
        super().__init__()
        self._root = root.expanduser().resolve()
        self._folder = self._root
        self._allow_hidden = allow_hidden
        self._entries: list[Path | None] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="upload-card"):
            yield Static("↑ 上传图片或文件", id="upload-title")
            with Horizontal(id="upload-path-row"):
                yield Input(
                    placeholder="输入或粘贴本机图片/文件路径（支持 ~ 或相对路径）",
                    id="upload-path-input",
                )
                yield Button("添加", variant="primary", id="upload-add-btn")
            with Horizontal(id="upload-quick-row"):
                for btn_id, label, target in self._quick_targets():
                    del target
                    yield Button(label, id=btn_id, classes="upload-quick-btn")
            yield Static("", markup=False, id="upload-dir-label")
            yield OptionList(id="upload-list")
            yield Static("", markup=False, id="upload-error")
            with Horizontal(id="upload-actions"):
                yield Static(
                    "Enter 选择目录/添加文件 · Esc 取消",
                    id="upload-hint",
                    classes="dim",
                )
                yield Button("取消", id="upload-cancel-btn")

    def _quick_targets(self) -> list[tuple[str, str, Path]]:
        home = Path.home()
        candidates: list[tuple[str, str, Path]] = [
            ("upload-q-ws", "工作区", self._root),
            ("upload-q-home", "主目录", home),
            ("upload-q-dl", "下载", home / "Downloads"),
            ("upload-q-desk", "桌面", home / "Desktop"),
        ]
        return [item for item in candidates if item[2].exists() and item[2].is_dir()]

    def on_mount(self) -> None:
        self._reload_list()
        self.query_one("#upload-path-input", Input).focus()

    def _reload_list(self) -> None:
        from xsgent.attachments import format_size, is_image_path

        self._entries = []
        listing = self.query_one("#upload-list", OptionList)
        listing.clear_options()
        self.query_one("#upload-dir-label", Static).update(f"当前目录：{self._folder}")
        self.query_one("#upload-error", Static).update("")
        if self._folder.parent != self._folder:
            self._entries.append(self._folder.parent)
            listing.add_option(Option(f"..{os.sep}", id="parent"))
        try:
            children = sorted(
                self._folder.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.casefold()),
            )
        except OSError as exc:
            self.query_one("#upload-error", Static).update(f"无法读取目录：{exc}")
            return
        for child in children:
            if not self._allow_hidden and child.name.startswith("."):
                continue
            try:
                is_dir = child.is_dir()
                size = 0 if is_dir else child.stat().st_size
            except OSError:
                continue
            self._entries.append(child)
            if is_dir:
                label = Text(f"📁 {child.name}{os.sep}", style="bold #6cb6ff")
            elif is_image_path(child):
                label = Text(f"🖼 {child.name}  ({format_size(size)})", style="#3fb950")
            else:
                label = Text(f"📄 {child.name}  ({format_size(size)})")
            listing.add_option(Option(label))
        if self._entries:
            listing.highlighted = 0

    def _resolve_input(self, raw: str) -> Path | None:
        text = raw.strip().strip('"').strip("'")
        if not text:
            return None
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = self._root / candidate
        return candidate

    def _submit_path(self, candidate: Path | None) -> None:
        err = self.query_one("#upload-error", Static)
        if candidate is None:
            err.update("请输入文件路径，或在下方列表选择文件")
            return
        if not candidate.exists():
            err.update(f"文件或目录不存在：{candidate}")
            return
        if candidate.is_dir():
            self._folder = candidate.resolve()
            self._reload_list()
            return
        if not candidate.is_file():
            err.update(f"不是普通文件：{candidate}")
            return
        self.dismiss(candidate.resolve())

    @on(Input.Submitted, "#upload-path-input")
    def _input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._submit_path(self._resolve_input(event.value))

    @on(OptionList.OptionSelected, "#upload-list")
    def _option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_index < len(self._entries):
            target = self._entries[event.option_index]
            if target is not None:
                self._submit_path(target)

    @on(Button.Pressed)
    def _button_pressed(self, event: Button.Pressed) -> None:
        btn_id = event.button.id or ""
        if btn_id == "upload-cancel-btn":
            self.dismiss(None)
        elif btn_id == "upload-add-btn":
            raw = self.query_one("#upload-path-input", Input).value
            self._submit_path(self._resolve_input(raw))
        elif btn_id.startswith("upload-q-"):
            for qid, _label, target in self._quick_targets():
                if qid == btn_id:
                    self._folder = target.resolve()
                    self._reload_list()
                    break

    def action_cancel(self) -> None:
        self.dismiss(None)
