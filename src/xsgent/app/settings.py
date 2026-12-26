"""统一原子设置校验与保存服务（TUI 与 Web 共用）。

两阶段提交：
1. **纯内存校验**（零磁盘写入）：完整校验基础设置、模型来源、显示名称、建议条数、
   子代理配置、专家、钩子、快捷键、停用 skill 等；任意一项失败立即抛 ``ValueError``，
   磁盘上任何文件都不会被创建或修改。
2. **原子写盘**：全部校验通过后，依次调用各模块已有的原子写函数（临时文件 + ``os.replace``）
   落盘，并返回更新后的 ``Settings`` / ``base`` 与合并后的快捷键表。
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from xsgent import persona
from xsgent.app import providers as provider_service
from xsgent.app.preferences import edited_settings, save_settings
from xsgent.app.view.keymap import DEFAULT_KEYS, load_keymap, save_keymap, validate_keymap
from xsgent.config import (
    API_KINDS,
    MCP_SERVER_NAME_PATTERN,
    SUGGEST_COUNT_MAX,
    SUGGEST_COUNT_MIN,
    AuxModelsConfig,
    ProviderConfig,
    Settings,
    config_path,
    normalize_display_name,
    normalize_model_name,
    normalize_reasoning_effort,
)
from xsgent.extensions import features as feat
from xsgent.extensions.snapshot import normalize_workspace

_AUX_MODEL_KEYS = ("title", "suggest", "compaction", "judge", "instructions_clean")
_SENTINEL: Any = object()


@dataclass(frozen=True)
class SettingsSaveRequest:
    """一次设置保存的完整输入（未传的可选字段保持原样、不写入对应文件）。"""

    base: Settings
    model: str
    base_url: str
    proxy: str
    judge_model: str
    user_name: str
    agent_name: str
    current: Settings | None = None
    api: Any = _SENTINEL
    reasoning_effort: Any = _SENTINEL
    reasoning_off_value: Any = _SENTINEL
    aux_models: Mapping[str, Any] | AuxModelsConfig | None = None
    additional_dirs: str | Sequence[str | Path] | None = None
    providers: Any = _SENTINEL
    provider_existing: Sequence[ProviderConfig] | None = None
    suggest_next: bool | None = None
    suggest_count: Any = _SENTINEL
    animate_status: bool | None = None
    subagent_model: Any = _SENTINEL
    subagent_reasoning_effort: Any = _SENTINEL
    subagent_timeout_seconds: Any = _SENTINEL
    max_subagent_depth: Any = _SENTINEL
    max_active_subagents: Any = _SENTINEL
    subagent_inherit_mcp: bool | None = None
    experts: Sequence[feat.ExpertConfig | Mapping[str, Any]] | None = None
    hooks: Sequence[feat.HookConfig | Mapping[str, Any]] | None = None
    keys: Mapping[str, str] | None = None
    disabled_skills: Iterable[str] | None = None
    soul: str | None = None
    user_profile: str | None = None
    api_key: str = field(default="", repr=False)
    api_key_name: str = ""


@dataclass(frozen=True)
class SettingsSaveResult:
    """原子保存成功后的结果，供前端刷新内存状态与广播通知。"""

    settings: Settings
    base: Settings
    keys: dict[str, str]
    names_changed: bool
    refresh_models: bool


def _parse_int_range(
    value: Any,
    *,
    label: str,
    low: int,
    high: int,
    type_error: str,
    range_error: str,
) -> int:
    if isinstance(value, bool):
        raise ValueError(type_error)
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(type_error) from exc
    if not low <= parsed <= high:
        raise ValueError(range_error or f"{label}必须在 {low}-{high} 之间")
    return parsed


def _parse_additional_dirs(raw_dirs: str | Sequence[str | Path]) -> tuple[Path, ...]:
    if isinstance(raw_dirs, str):
        lines = [part.strip() for part in raw_dirs.splitlines() if part.strip()]
    elif isinstance(raw_dirs, (list, tuple)):
        lines = [str(part).strip() for part in raw_dirs if str(part).strip()]
    else:
        raise ValueError("额外工作区目录必须是字符串列表或换行分隔文本")
    parsed_dirs: list[Path] = []
    for item in lines:
        path = Path(os.path.abspath(os.path.expanduser(item)))
        if path not in parsed_dirs:
            parsed_dirs.append(path)
    return tuple(parsed_dirs)


def _parse_aux_models(
    base_aux: AuxModelsConfig, raw_aux: Mapping[str, Any] | AuxModelsConfig
) -> tuple[AuxModelsConfig, dict[str, str | None]]:
    if isinstance(raw_aux, AuxModelsConfig):
        updates = raw_aux.model_dump()
    elif isinstance(raw_aux, Mapping):
        updates = {key: raw_aux[key] for key in _AUX_MODEL_KEYS if key in raw_aux}
    else:
        raise ValueError("辅助模型配置必须是对象")
    aux_updates: dict[str, str | None] = {}
    for key, raw_val in updates.items():
        if raw_val is None or str(raw_val).strip() == "":
            aux_updates[key] = None
        else:
            aux_updates[key] = normalize_model_name(str(raw_val).strip(), f"aux_models.{key}")
    if not aux_updates:
        return base_aux, {}
    merged = base_aux.model_copy(update=aux_updates)
    return merged, aux_updates


def _validate_experts(
    items: Sequence[feat.ExpertConfig | Mapping[str, Any]],
) -> list[feat.ExpertConfig]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise ValueError("专家配置必须是列表")
    experts = [
        item if isinstance(item, feat.ExpertConfig) else feat.ExpertConfig.model_validate(item)
        for item in items
    ]
    feat.check_experts(experts)
    return experts


def _validate_hooks(
    items: Sequence[feat.HookConfig | Mapping[str, Any]],
) -> list[feat.HookConfig]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise ValueError("钩子配置必须是列表")
    hooks = [
        item if isinstance(item, feat.HookConfig) else feat.HookConfig.model_validate(item)
        for item in items
    ]
    feat.check_hooks(hooks)
    return hooks


def _validate_keys(raw_keys: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(raw_keys, Mapping):
        raise ValueError("快捷键设置不合法")
    merged = {**DEFAULT_KEYS, **raw_keys}
    for action_id, key in merged.items():
        if not isinstance(action_id, str) or not isinstance(key, str):
            raise ValueError("快捷键设置不合法")
    validate_keymap(merged)
    return merged


def _validate_disabled_skills(raw: Iterable[str]) -> set[str]:
    if isinstance(raw, (str, bytes)):
        raise ValueError("停用 skill 列表不合法")
    return {str(name) for name in raw}


def save_all_settings(request: SettingsSaveRequest) -> SettingsSaveResult:
    """两阶段校验并原子保存全部设置；任何校验失败都保证零磁盘写入。"""
    base = request.base
    current = request.current if request.current is not None else base

    # ---- 阶段 1：纯内存校验（零磁盘写入） --------------------------------------
    settings = edited_settings(
        base,
        request.model,
        request.base_url,
        request.proxy,
        request.judge_model,
    )
    api_key = SecretStr(request.api_key.strip()) if request.api_key.strip() else None
    api_key_name = request.api_key_name.strip()
    credentials = {
        "api_key": api_key or current.api_key,
        "api_key_name": api_key_name or current.api_key_name,
    }
    choices: dict[str, Any] = dict(credentials)

    if request.api is not _SENTINEL:
        if request.api not in API_KINDS:
            raise ValueError("默认来源的接口形式不合法")
        choices["api"] = request.api

    if request.reasoning_effort is not _SENTINEL:
        choices["reasoning_effort"] = normalize_reasoning_effort(request.reasoning_effort)

    if request.reasoning_off_value is not _SENTINEL:
        raw_off = request.reasoning_off_value
        choices["reasoning_off_value"] = (
            raw_off.strip() if isinstance(raw_off, str) and raw_off.strip() else None
        )

    if request.aux_models is not None:
        merged_aux, aux_updates = _parse_aux_models(current.aux_models, request.aux_models)
        if aux_updates:
            choices["aux_models"] = merged_aux
            if "judge" in aux_updates:
                choices["judge_model"] = aux_updates["judge"]
            if "instructions_clean" in aux_updates:
                choices["instructions_clean_model"] = aux_updates["instructions_clean"]

    if request.additional_dirs is not None:
        choices["additional_dirs"] = _parse_additional_dirs(request.additional_dirs)

    managed: tuple[ProviderConfig, ...] | None = None
    if request.providers is not _SENTINEL:
        existing = (
            request.provider_existing
            if request.provider_existing is not None
            else current.providers
        )
        managed = provider_service.parse_providers(request.providers, existing)

    user_name = normalize_display_name(request.user_name, "用户名称")
    agent_name = normalize_display_name(request.agent_name, "助手名称")
    choices["user_name"] = user_name
    choices["agent_name"] = agent_name

    if request.suggest_next is not None:
        choices["suggest_next"] = bool(request.suggest_next)
    if request.animate_status is not None:
        choices["animate_status"] = bool(request.animate_status)

    if request.suggest_count is not _SENTINEL:
        choices["suggest_count"] = _parse_int_range(
            request.suggest_count,
            label="下一问建议条数",
            low=SUGGEST_COUNT_MIN,
            high=SUGGEST_COUNT_MAX,
            type_error="下一问建议条数不合法",
            range_error=f"下一问建议条数必须在 {SUGGEST_COUNT_MIN}-{SUGGEST_COUNT_MAX} 之间",
        )

    if request.subagent_model is not _SENTINEL:
        raw_sm = str(request.subagent_model or "").strip()
        choices["subagent_model"] = (
            normalize_model_name(raw_sm, "subagent_model") if raw_sm else None
        )

    if request.subagent_reasoning_effort is not _SENTINEL:
        raw_se = str(request.subagent_reasoning_effort or "").strip().lower()
        choices["subagent_reasoning_effort"] = (
            None
            if raw_se in ("", "inherit", "auto", "default")
            else normalize_reasoning_effort(raw_se)
        )

    if request.subagent_timeout_seconds is not _SENTINEL:
        choices["subagent_timeout_seconds"] = _parse_int_range(
            request.subagent_timeout_seconds,
            label="子代理超时",
            low=1,
            high=3600,
            type_error="子代理超时必须是正整数（秒）",
            range_error="子代理超时必须在 1-3600 秒之间",
        )

    if request.max_subagent_depth is not _SENTINEL:
        choices["max_subagent_depth"] = _parse_int_range(
            request.max_subagent_depth,
            label="子代理最大深度",
            low=0,
            high=5,
            type_error="子代理最大深度必须是非负整数",
            range_error="子代理最大深度必须在 0-5 之间",
        )

    if request.max_active_subagents is not _SENTINEL:
        choices["max_active_subagents"] = _parse_int_range(
            request.max_active_subagents,
            label="子代理最大并发数",
            low=1,
            high=32,
            type_error="子代理最大并发数必须是正整数",
            range_error="子代理最大并发数必须在 1-32 之间",
        )

    if request.subagent_inherit_mcp is not None:
        choices["subagent_inherit_mcp"] = bool(request.subagent_inherit_mcp)

    validated_experts = _validate_experts(request.experts) if request.experts is not None else None
    validated_hooks = _validate_hooks(request.hooks) if request.hooks is not None else None
    validated_keys = _validate_keys(request.keys) if request.keys is not None else None
    validated_disabled_skills = (
        _validate_disabled_skills(request.disabled_skills)
        if request.disabled_skills is not None
        else None
    )

    if request.soul is not None and not isinstance(request.soul, str):
        raise ValueError("SOUL.md 内容必须是文本")
    if request.user_profile is not None and not isinstance(request.user_profile, str):
        raise ValueError("USER.md 内容必须是文本")

    settings = settings.model_copy(update=choices)

    # ---- 阶段 2：校验全部通过后依次原子落盘 -------------------------------------
    if validated_keys is not None:
        save_keymap(validated_keys)
    if validated_experts is not None:
        feat.save_experts(validated_experts)
    if validated_hooks is not None:
        feat.save_hooks(validated_hooks)
    if validated_disabled_skills is not None:
        feat.save_disabled_skills(validated_disabled_skills)

    base = base.model_copy(update=credentials)
    if managed is None and (api_key or api_key_name):
        managed = tuple(p for p in current.providers if p.source == "ui")
    if managed is not None:
        new_base = provider_service.apply_providers(
            base, managed, api_key=api_key, api_key_name=api_key_name
        )
        settings = settings.model_copy(update={"providers": new_base.providers})
    else:
        new_base = base
        settings = settings.model_copy(update={"providers": current.providers})

    save_settings(new_base, settings)

    names_changed = (user_name, agent_name) != (current.user_name, current.agent_name)
    if names_changed:
        persona.save_identity(user_name=user_name, agent_name=agent_name)

    if request.soul is not None:
        persona.write_text(persona.soul_path(), request.soul)
    if request.user_profile is not None:
        persona.write_text(persona.user_profile_path(), request.user_profile)

    refresh_models = (settings.base_url, settings.api_key, settings.providers) != (
        current.base_url,
        current.api_key,
        current.providers,
    )
    merged_keys = load_keymap() if validated_keys is not None else dict(DEFAULT_KEYS)
    return SettingsSaveResult(
        settings=settings,
        base=new_base,
        keys=merged_keys,
        names_changed=names_changed,
        refresh_models=refresh_models,
    )


def _plugin_header_matches(line: str, name: str) -> bool:
    stripped = line.strip()
    return stripped in (f"[plugins.{name}]", f'[plugins."{name}"]')


def _set_section_key(lines: list[str], start: int, end: int, key: str, literal: str) -> int:
    """在 [start, end) 小节内设置 key = literal，返回新结束下标。"""
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for index in range(start + 1, end):
        if pattern.match(lines[index]):
            lines[index] = f"{key} = {literal}"
            return end
    lines.insert(end, f"{key} = {literal}")
    return end + 1


def set_plugin_enabled(
    name: str,
    enabled: bool,
    *,
    workspace: str | Path | None = None,
    path: Path | None = None,
) -> Path:
    """原子更新 config.toml 里 [plugins.<name>] 的 enabled（可选绑定项目工作区）。"""
    if not MCP_SERVER_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"插件名不合法：{name!r}")
    target = config_path() if path is None else path
    try:
        text = target.read_text(encoding="utf-8") if target.exists() else ""
    except OSError as exc:
        raise ValueError(f"无法读取配置文件 {target}：{exc}") from exc
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if _plugin_header_matches(line, name)), None)
    literal = "true" if enabled else "false"
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend([f"[plugins.{name}]", f"enabled = {literal}"])
        end = len(lines)
    else:
        end = len(lines)
        for i in range(start + 1, len(lines)):
            stripped = lines[i].strip()
            if stripped.startswith("[") and not stripped.startswith("#"):
                end = i
                break
        end = _set_section_key(lines, start, end, "enabled", literal)
    if enabled and workspace is not None:
        if start is None:
            lines.append(f"project_workspace = {json_literal(normalize_workspace(workspace))}")
        else:
            end = _set_section_key(
                lines, start, end, "project_workspace", json_literal(normalize_workspace(workspace))
            )
    content = "\n".join(lines).rstrip("\n") + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=target.parent, mode="w", encoding="utf-8", delete=False
    ) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    os.replace(temp, target)
    return target


def json_literal(value: str) -> str:
    """把字符串写成 TOML/JSON 兼容的双引号字面量（转义反斜杠与引号）。"""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
