"""设置页的“模型来源”编辑区：默认来源之外的来源列表与行内表单。

``config.toml`` 里的来源（``source="config"``）只读展示；界面新增、编辑、删除的来源
（``source="ui"``）在内存里修改，``collect()`` 交给 ``parse_providers`` 校验，保存时由
``apply_providers`` 写进 ``providers.json``。密钥只写不读：表单里显示打码预览，留空沿用原值。
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, replace
from typing import Any

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Button, Input, OptionList, Select, Static, Switch, TextArea
from textual.widgets.option_list import Option

from xsgent.app import providers as provider_service
from xsgent.config import (
    API_DEFAULT_BASE_URLS,
    API_KINDS,
    API_LABELS,
    DEFAULT_API_KIND,
    ProviderConfig,
    Settings,
)

FETCH_MODELS_TIMEOUT_SECONDS = 15.0


def format_provider_test(result: Any) -> Text:
    """把 ``ProviderTest`` 渲染成汇总 + 每一步 ✓/✗ + 延迟/模型数的文本。"""
    text = Text()
    text.append("✓ " if result.ok else "✗ ", style="bold #3fb950" if result.ok else "bold #f85149")
    text.append(str(result.summary))
    for step in result.steps:
        text.append("\n")
        style = "#3fb950" if step.startswith("✓") else "#f85149" if step.startswith("✗") else "dim"
        text.append(str(step), style=style)
    extras: list[str] = []
    if result.latency_ms is not None:
        extras.append(f"延迟 {result.latency_ms} ms")
    if result.models is not None:
        extras.append(f"模型 {result.models} 个")
    if result.model:
        extras.append(f"测试模型 {result.model}")
    if extras:
        text.append("\n" + " · ".join(extras), style="dim")
    return text


@dataclass
class _Entry:
    """表单里的一条来源；字符串字段保持用户输入原样，交给后端校验。"""

    id: str
    name: str = ""
    api: str = DEFAULT_API_KIND
    base_url: str = ""
    api_key: str = ""  # 只保留本次新输入的密钥；留空表示沿用已保存的
    api_key_env: str = ""
    models: str = ""  # 逗号或换行分隔，后端会拆开
    max_output_tokens: str = ""
    enabled: bool = True
    readonly: bool = False
    has_key: bool = False
    key_preview: str = ""
    available: int = 0
    source: str = "ui"

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> _Entry:
        return cls(
            id=str(row["id"]),
            name=str(row["name"]),
            api=str(row["api"]),
            base_url=str(row["baseUrl"]),
            api_key_env=str(row.get("apiKeyEnv") or ""),
            models="\n".join(str(model) for model in row["models"]),
            max_output_tokens=""
            if row.get("maxOutputTokens") is None
            else str(row["maxOutputTokens"]),
            enabled=bool(row["enabled"]),
            readonly=bool(row["readonly"]),
            has_key=bool(row["hasKey"]),
            key_preview=str(row["keyPreview"]),
            available=int(row["available"]),
            source=str(row["source"]),
        )

    def form(self) -> dict[str, Any]:
        """``parse_providers`` 期望的驼峰字段；密钥为空时由后端沿用同 id 原值。"""
        return {
            "id": self.id,
            "name": self.name,
            "api": self.api,
            "baseUrl": self.base_url,
            "apiKey": self.api_key,
            "apiKeyEnv": self.api_key_env,
            "models": self.models,
            "maxOutputTokens": self.max_output_tokens,
            "enabled": self.enabled,
        }


class ProvidersEditor(Vertical):
    """默认来源之外的模型来源：左边列表，右边表单；config.toml 里的来源只读。"""

    DEFAULT_CSS = """
    ProvidersEditor { height: auto; }
    ProvidersEditor .providers-body { height: auto; }
    ProvidersEditor #provider-list { width: 34; height: 18; margin-right: 1; }
    ProvidersEditor .provider-form { width: 1fr; height: auto; }
    ProvidersEditor .provider-form Input { margin-bottom: 0; }
    ProvidersEditor .provider-form TextArea { height: 4; }
    ProvidersEditor .provider-buttons { height: 3; }
    ProvidersEditor .provider-buttons Button { margin-right: 1; min-width: 10; }
    ProvidersEditor .provider-label { color: $text-muted; height: 1; margin-top: 1; }
    ProvidersEditor .provider-result { height: auto; max-height: 10; margin-top: 1; }
    """

    prefix = "provider"

    def __init__(self, settings: Settings, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.entries: list[_Entry] = []
        self.index: int | None = None
        self._loading = False
        self.settings = settings
        self.reset(settings, refresh=False)

    def compose(self) -> ComposeResult:
        with Horizontal(classes="providers-body"):
            yield OptionList(id="provider-list")
            with VerticalScroll(classes="provider-form"):
                yield Static("", id="provider-meta", classes="key-note")
                yield Static(
                    "来源 id（模型全名前缀：小写字母/数字/-/_；默认来源不能叫这个）",
                    classes="provider-label",
                )
                yield Input(id="provider-id")
                yield Static("显示名（可空，默认用 id）", classes="provider-label")
                yield Input(id="provider-name")
                yield Static("接口形式", classes="provider-label")
                yield Select(
                    [(item["label"], item["id"]) for item in provider_service.api_kinds()],
                    id="provider-api",
                    allow_blank=False,
                )
                yield Static(
                    "API Base URL（留空用该接口形式的默认地址："
                    f"{API_DEFAULT_BASE_URLS[DEFAULT_API_KIND]} 等）",
                    classes="provider-label",
                )
                yield Input(id="provider-base-url")
                yield Static("API Key（只写不读；已保存的密钥留空沿用）", classes="provider-label")
                yield Input(id="provider-key", password=True)
                yield Static("", id="provider-key-hint", classes="key-note")
                yield Static(
                    "API Key 环境变量名（有值时优先于上面的密钥）", classes="provider-label"
                )
                yield Input(id="provider-key-env")
                yield Static(
                    "手动模型列表（逗号或换行分隔；留空用接口返回的全部）",
                    classes="provider-label",
                )
                yield TextArea(id="provider-models", soft_wrap=True)
                yield Static(
                    "max output tokens（Anthropic 等按需填写；留空用默认）",
                    classes="provider-label",
                )
                yield Input(id="provider-max-tokens")
                with Horizontal(classes="switch-row"):
                    yield Switch(id="provider-enabled")
                    yield Static("启用这个来源（停用的来源不加载模型、不参与路由）")
        with Horizontal(classes="provider-buttons"):
            yield Button("新增来源", id="provider-add", compact=True)
            yield Button("删除来源", id="provider-remove", compact=True, variant="error")
            yield Button("测试", id="provider-test", compact=True)
            yield Button("获取模型", id="provider-fetch", compact=True)
        yield Static("", id="provider-result", classes="provider-result key-note")

    def on_mount(self) -> None:
        self._refresh_list()
        if self.entries:
            self._select(0)
        else:
            self._show_empty()

    # ---- 数据 ---------------------------------------------------------------

    def reset(self, settings: Settings, *, refresh: bool = True) -> None:
        """按给定设置重建列表（恢复默认或首次挂载时使用）。"""
        self.settings = settings
        rows = provider_service.provider_rows(settings)[1:]  # 第一行是默认来源
        self.entries = [_Entry.from_row(row) for row in rows]
        self.index = None
        if not refresh:
            return
        self._refresh_list()
        if self.entries:
            self._select(0)
        else:
            self._show_empty()

    def collect(self) -> list[dict[str, Any]]:
        """提交当前表单并返回界面管理的来源；config.toml 里的只读来源不交出。"""
        self.commit()
        readonly_ids = {entry.id.strip() for entry in self.entries if entry.readonly}
        forms: list[dict[str, Any]] = []
        for entry in self.entries:
            if entry.readonly:
                continue
            if entry.id.strip() in readonly_ids:
                raise ValueError(
                    f"来源 id 与 config.toml 里的只读来源重名：{entry.id.strip()}，请换一个 id"
                )
            forms.append(entry.form())
        return forms

    # ---- 列表与表单 ---------------------------------------------------------

    def _label(self, entry: _Entry) -> str:
        mark = "●" if entry.enabled else "○"
        name = f" · {entry.name}" if entry.name and entry.name != entry.id else ""
        api_label = API_LABELS.get(entry.api, entry.api)
        source = "配置文件·只读" if entry.readonly else "界面"
        return f"{mark} {entry.id}{name} · {api_label} [{source}]"

    def _refresh_list(self) -> None:
        options = self.query_one("#provider-list", OptionList)
        options.clear_options()
        options.add_options([Option(self._label(entry)) for entry in self.entries])
        if self.index is not None and self.entries:
            options.highlighted = min(self.index, len(self.entries) - 1)

    def _select(self, index: int) -> None:
        if index < 0 or index >= len(self.entries):
            return
        self.commit()
        self.index = index
        self._loading = True
        try:
            self._load_form(self.entries[index])
        finally:
            self._loading = False
        options = self.query_one("#provider-list", OptionList)
        if options.highlighted != index:
            options.highlighted = index

    def _set_form_disabled(self, disabled: bool) -> None:
        for selector in (
            "#provider-id",
            "#provider-name",
            "#provider-api",
            "#provider-base-url",
            "#provider-key",
            "#provider-key-env",
            "#provider-models",
            "#provider-max-tokens",
            "#provider-enabled",
        ):
            self.query_one(selector).disabled = disabled

    def _show_empty(self) -> None:
        self.index = None
        self._loading = True
        try:
            self.query_one("#provider-id", Input).value = ""
            self.query_one("#provider-name", Input).value = ""
            self.query_one("#provider-api", Select).value = DEFAULT_API_KIND
            self.query_one("#provider-base-url", Input).value = ""
            self.query_one("#provider-key", Input).value = ""
            self.query_one("#provider-key-env", Input).value = ""
            self.query_one("#provider-models", TextArea).text = ""
            self.query_one("#provider-max-tokens", Input).value = ""
            self.query_one("#provider-enabled", Switch).value = False
        finally:
            self._loading = False
        self._set_form_disabled(True)
        self.query_one("#provider-meta", Static).update(
            "还没有其他来源；点“新增来源”添加，或写进 config.toml（只读展示）。"
        )
        self.query_one("#provider-key-hint", Static).update("")
        self.query_one("#provider-key", Input).placeholder = ""
        self.query_one("#provider-remove", Button).disabled = True

    def _load_form(self, entry: _Entry) -> None:
        self.query_one("#provider-id", Input).value = entry.id
        self.query_one("#provider-name", Input).value = entry.name
        api_select = self.query_one("#provider-api", Select)
        with api_select.prevent(Select.Changed):
            api_select.value = entry.api if entry.api in API_KINDS else DEFAULT_API_KIND
        self.query_one("#provider-base-url", Input).value = entry.base_url
        self.query_one("#provider-key", Input).value = "" if entry.readonly else entry.api_key
        self.query_one("#provider-key-env", Input).value = entry.api_key_env
        self.query_one("#provider-models", TextArea).text = entry.models
        self.query_one("#provider-max-tokens", Input).value = entry.max_output_tokens
        self.query_one("#provider-enabled", Switch).value = entry.enabled

        models_summary = (
            f"手动指定 {len([m for m in entry.models.splitlines() if m.strip()])} 个"
            if entry.models.strip()
            else "用接口返回的全部"
        )
        self._set_form_disabled(entry.readonly)
        key_input = self.query_one("#provider-key", Input)
        key_hint = self.query_one("#provider-key-hint", Static)
        meta = self.query_one("#provider-meta", Static)
        if entry.readonly:
            key_input.placeholder = "配置文件里的来源只读，密钥不在这里显示或修改"
            if entry.has_key:
                state = (
                    f"已配置（{entry.key_preview}）"
                    if entry.key_preview
                    else "已配置（来自环境变量）"
                )
            else:
                state = "未配置"
            hint = Text()
            hint.append(
                f"密钥：{state}；来源：config.toml（只读，修改请编辑配置文件）", style="dim"
            )
            key_hint.update(hint)
            meta.update(
                f"来源：config.toml（只读） · {API_LABELS.get(entry.api, entry.api)} · "
                f"可用模型 {entry.available} 个 · {models_summary}"
            )
        else:
            if entry.has_key:
                key_input.placeholder = f"已保存 {entry.key_preview or '（已配置）'}，留空沿用原值"
                key_hint.update(
                    f"已保存密钥：{entry.key_preview or '（已配置）'}（只显示打码预览，留空沿用）"
                )
            else:
                key_input.placeholder = "未保存密钥：输入新密钥，或填下面的环境变量名"
                key_hint.update("尚未保存密钥（启用的来源必须填密钥或环境变量名）")
            meta.update(
                f"来源：界面管理（providers.json） · {API_LABELS.get(entry.api, entry.api)} · "
                f"可用模型 {entry.available} 个 · {models_summary}"
            )
        self.query_one("#provider-remove", Button).disabled = entry.readonly

    def commit(self) -> None:
        """把表单写回当前条目（切换条目、增删、保存前调用）。"""
        if self.index is None or self.index >= len(self.entries) or self._loading:
            return
        entry = self.entries[self.index]
        if entry.readonly:
            return
        api_value = self.query_one("#provider-api", Select).value
        api = api_value if isinstance(api_value, str) else entry.api
        updated = replace(
            entry,
            id=self.query_one("#provider-id", Input).value.strip(),
            name=self.query_one("#provider-name", Input).value.strip(),
            api=api,
            base_url=self.query_one("#provider-base-url", Input).value.strip(),
            api_key=self.query_one("#provider-key", Input).value,
            api_key_env=self.query_one("#provider-key-env", Input).value.strip(),
            models=self.query_one("#provider-models", TextArea).text,
            max_output_tokens=self.query_one("#provider-max-tokens", Input).value.strip(),
            enabled=self.query_one("#provider-enabled", Switch).value,
        )
        self.entries[self.index] = updated
        options = self.query_one("#provider-list", OptionList)
        if self.index < options.option_count:
            options.replace_option_prompt_at_index(self.index, self._label(updated))

    # ---- 事件 ---------------------------------------------------------------

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == f"{self.prefix}-list" and event.option_index != self.index:
            self._select(event.option_index)

    @on(Button.Pressed, "#provider-add")
    def _add(self, event: Button.Pressed) -> None:
        event.stop()
        self.commit()
        taken = {entry.id for entry in self.entries}
        index = 1
        while f"provider-{index}" in taken:
            index += 1
        self.entries.append(
            _Entry(
                id=f"provider-{index}",
                api=DEFAULT_API_KIND,
                base_url=API_DEFAULT_BASE_URLS[DEFAULT_API_KIND],
            )
        )
        self.index = None
        self._refresh_list()
        self._select(len(self.entries) - 1)

    def _set_result(self, content: Text | str) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#provider-result", Static).update(content)

    def _form_provider(self) -> ProviderConfig:
        """把当前表单（或只读来源）变成可测试的 ``ProviderConfig``；不写任何文件。"""
        if self.index is None or self.index >= len(self.entries):
            raise ValueError("请先选择或新增一个来源")
        entry = self.entries[self.index]
        if entry.readonly:
            existing = next((p for p in self.settings.providers if p.id == entry.id), None)
            if existing is None:
                raise ValueError("找不到这个只读来源当前的配置")
            return existing
        self.commit()
        entry = self.entries[self.index]
        return provider_service.parse_provider(entry.form(), self.settings.providers)

    @on(Button.Pressed, "#provider-test")
    def _test_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        try:
            provider = self._form_provider()
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        self._run_test(provider)

    @work(exclusive=True, group="provider-test")
    async def _run_test(self, provider: ProviderConfig) -> None:
        button = self.query_one("#provider-test", Button)
        button.disabled = True
        button.label = "测试中…"
        self._set_result(Text("正在测试…", style="dim"))
        try:
            result = await provider_service.test_provider(self.settings, provider, model=None)
            self._set_result(format_provider_test(result))
        except Exception as exc:  # 测试失败要显示原因，不能让页面崩
            self._set_result(Text(f"✗ 测试失败：{exc}", style="#f85149"))
        finally:
            with contextlib.suppress(NoMatches):
                button.disabled = False
                button.label = "测试"

    @on(Button.Pressed, "#provider-fetch")
    def _fetch_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        try:
            provider = self._form_provider()
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        self._run_fetch(provider)

    @work(exclusive=True, group="provider-fetch")
    async def _run_fetch(self, provider: ProviderConfig) -> None:
        button = self.query_one("#provider-fetch", Button)
        button.disabled = True
        button.label = "获取中…"
        self._set_result(Text("正在获取模型列表…", style="dim"))
        try:
            models = await asyncio.wait_for(
                provider_service.fetch_models(self.settings, provider),
                timeout=FETCH_MODELS_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            self._set_result(
                Text(
                    f"✗ 获取模型超时（{FETCH_MODELS_TIMEOUT_SECONDS:.0f} 秒内没有响应）",
                    style="#f85149",
                )
            )
        except Exception as exc:
            self._set_result(Text(f"✗ 获取模型失败：{exc}", style="#f85149"))
        else:
            if not models:
                self._set_result(Text("接口返回 0 个模型，请手动填写模型名", style="dim"))
            else:
                shown = ", ".join(models[:12])
                more = " …" if len(models) > 12 else ""
                self._set_result(Text(f"✓ 获取到 {len(models)} 个模型：{shown}{more}"))
        finally:
            with contextlib.suppress(NoMatches):
                button.disabled = False
                button.label = "获取模型"

    @on(Button.Pressed, "#provider-remove")
    def _remove(self, event: Button.Pressed) -> None:
        event.stop()
        if self.index is None or not self.entries:
            return
        entry = self.entries[self.index]
        if entry.readonly:
            self.notify("config.toml 里的来源只读，不能在界面删除", severity="warning")
            return
        removed_at = self.index
        del self.entries[removed_at]
        self.index = None
        self._refresh_list()
        if self.entries:
            self._select(min(removed_at, len(self.entries) - 1))
        else:
            self._show_empty()
