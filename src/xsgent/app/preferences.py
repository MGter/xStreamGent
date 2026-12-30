"""界面设置与按工作区保存的恢复状态（TUI 与 Web 共用，不依赖 Textual）。"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, ValidationError

from xsgent.agent.session import Session, SessionError, SessionStore
from xsgent.config import (
    API_KINDS,
    DEFAULT_MAX_SUBAGENT_DEPTH,
    DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
    AuxModelsConfig,
    Settings,
    load_provider_store,
    merge_providers,
    normalize_model_name,
    normalize_reasoning_effort,
    normalize_suggest_count,
    parse_model_context_profiles,
    parse_orchestration,
    parse_privacy_proxy,
    xsgent_home,
)
from xsgent.remote.active import origin_for


def _write(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


write_json = _write  # 原子写入 JSON（先写临时文件再替换），供其他界面设置复用


def _state_path(root: Path) -> Path:
    key = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()
    return xsgent_home() / "tui" / f"{key}.json"


class WorkspaceState(BaseModel):
    session_id: str = ""
    panels: list[str] = Field(default_factory=lambda: ["sessions"])
    chat_visible: bool = True
    session_view: str = "active"
    session_sort: str = "workspace"
    right_last: str = "files"
    folders: dict[str, str] = Field(default_factory=dict)
    staged: bool = False
    drafts: dict[str, str] = Field(default_factory=dict)
    widths: dict[str, int] = Field(default_factory=dict)

    @classmethod
    def load(cls, root: Path) -> WorkspaceState:
        try:
            return cls.model_validate_json(_state_path(root).read_bytes())
        except (OSError, ValidationError):
            return cls()

    def save(self, root: Path) -> None:
        _write(_state_path(root), self.model_dump())


def _collapsed_path() -> Path:
    return xsgent_home() / "tui" / "collapsed-workspaces.json"


def load_collapsed_workspaces() -> set[str]:
    """会话列表按工作区分组时折叠起来的工作区（全局，跨工作区共享）。"""
    try:
        data = json.loads(_collapsed_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {item for item in data if isinstance(item, str)}


def save_collapsed_workspaces(collapsed: set[str]) -> None:
    _write(_collapsed_path(), sorted(collapsed))


def _known_workspaces_path() -> Path:
    return xsgent_home() / "tui" / "known-workspaces.json"


def _hidden_workspaces_path() -> Path:
    return xsgent_home() / "tui" / "hidden-workspaces.json"


def load_known_workspaces() -> list[dict[str, str | None]]:
    """记录曾创建或使用过的非临时项目工作区，避免清空/归档会话后项目消失。"""
    try:
        data = json.loads(_known_workspaces_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    seen: set[str] = set()
    entries: list[dict[str, str | None]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        workspace = item.get("workspace")
        place = item.get("place")
        remote = item.get("remote")
        if not isinstance(workspace, str) or not workspace or workspace in seen:
            continue
        seen.add(workspace)
        entries.append(
            {
                "workspace": workspace,
                "place": place if isinstance(place, str) and place else workspace,
                "remote": remote if isinstance(remote, str) and remote else None,
            }
        )
    return entries


def save_known_workspaces(entries: list[dict[str, str | None]]) -> None:
    seen: set[str] = set()
    cleaned: list[dict[str, str | None]] = []
    for item in entries:
        workspace = item.get("workspace")
        if not isinstance(workspace, str) or not workspace or workspace in seen:
            continue
        seen.add(workspace)
        place = item.get("place")
        remote = item.get("remote")
        cleaned.append(
            {
                "workspace": workspace,
                "place": place if isinstance(place, str) and place else workspace,
                "remote": remote if isinstance(remote, str) and remote else None,
            }
        )
    _write(_known_workspaces_path(), cleaned)


def merge_known_workspaces(
    incoming: Iterable[dict[str, str | None]],
) -> tuple[list[dict[str, str | None]], bool]:
    """合并新发现的工作区到已知项目清单；返回 (合并后的列表, 是否发生了变化)。"""
    current = load_known_workspaces()
    by_key = {str(item["workspace"]): item for item in current}
    changed = False
    for raw in incoming:
        workspace = raw.get("workspace")
        if not isinstance(workspace, str) or not workspace:
            continue
        place = raw.get("place")
        remote = raw.get("remote")
        normalized: dict[str, str | None] = {
            "workspace": workspace,
            "place": place if isinstance(place, str) and place else workspace,
            "remote": remote if isinstance(remote, str) and remote else None,
        }
        existing = by_key.get(workspace)
        if existing is None:
            current.append(normalized)
            by_key[workspace] = normalized
            changed = True
        elif existing != normalized:
            existing.update(normalized)
            changed = True
    if changed:
        save_known_workspaces(current)
    return current, changed


def load_hidden_workspaces() -> set[str]:
    """用户手动隐藏的项目工作区集合（全局，TUI/Web 共享）。"""
    try:
        data = json.loads(_hidden_workspaces_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {item for item in data if isinstance(item, str) and item}


def save_hidden_workspaces(hidden: set[str]) -> None:
    _write(_hidden_workspaces_path(), sorted(hidden))


def set_workspace_hidden(workspace: str, hidden: bool) -> tuple[set[str], bool]:
    """隐藏或恢复指定工作区；返回 (最新集合, 是否发生变化)。"""
    current = load_hidden_workspaces()
    had = workspace in current
    if hidden:
        current.add(workspace)
    else:
        current.discard(workspace)
    changed = (workspace in current) != had
    if changed:
        save_hidden_workspaces(current)
    return current, changed


def _workspace_order_path() -> Path:
    return xsgent_home() / "tui" / "workspace-order.json"


def load_workspace_order() -> list[str]:
    """按工作区分组时记住的项目顺序（全局，TUI 与 Web 共享）。"""
    try:
        data = json.loads(_workspace_order_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return list(dict.fromkeys(item for item in data if isinstance(item, str) and item))


def save_workspace_order(order: list[str]) -> None:
    _write(_workspace_order_path(), list(dict.fromkeys(item for item in order if item)))


def order_workspaces(keys: Iterable[str], saved: list[str]) -> list[str]:
    """按保存的顺序排工作区；未记录的新工作区按名称排在后面，不随最新任务日期跳动。"""
    present = set(keys)
    ordered = [key for key in saved if key in present]
    seen = set(ordered)
    ordered.extend(sorted(present - seen))
    return ordered


def _merge_ordered_ids(saved: list[str], visible_order: list[str]) -> list[str]:
    """用新排好的可见子集更新全局顺序；当前没显示的项留在原槽位。"""
    deduped = list(dict.fromkeys(item for item in visible_order if item))
    visible = set(deduped)
    base = list(dict.fromkeys([*saved, *deduped]))
    slots = iter(deduped)
    return [next(slots) if key in visible else key for key in base]


def merge_workspace_order(saved: list[str], visible_order: list[str]) -> list[str]:
    """用新排好的可见子集更新全局顺序；当前没显示的工作区留在原槽位。"""
    return _merge_ordered_ids(saved, visible_order)


def move_workspace_order(
    saved: list[str], visible_order: list[str], target: str, delta: int
) -> list[str] | None:
    """在可见工作区列表里把 target 移动 delta 格（-1 上移 / +1 下移），保留不可见项原位。"""
    if target not in visible_order:
        return None
    index = visible_order.index(target)
    other = index + delta
    if not (0 <= other < len(visible_order)):
        return None
    reordered = list(visible_order)
    reordered[index], reordered[other] = reordered[other], reordered[index]
    return merge_workspace_order(saved, reordered)


def _pinned_sessions_path() -> Path:
    return xsgent_home() / "tui" / "pinned-sessions.json"


def load_pinned_sessions() -> list[str]:
    """置顶会话有序 ID 列表（全局持久化，新置顶追加在末尾）。"""
    try:
        data = json.loads(_pinned_sessions_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return list(dict.fromkeys(item for item in data if isinstance(item, str) and item))


def save_pinned_sessions(pinned: list[str]) -> list[str]:
    cleaned = list(dict.fromkeys(item for item in pinned if isinstance(item, str) and item))
    _write(_pinned_sessions_path(), cleaned)
    return cleaned


def set_session_pinned(session_id: str, pinned: bool) -> tuple[list[str], bool]:
    """置顶或取消置顶指定会话；新置顶项放到末尾，返回 (最新列表, 是否发生变化)。"""
    current = load_pinned_sessions()
    had = session_id in current
    if pinned:
        if had:
            return current, False
        current.append(session_id)
    else:
        if not had:
            return current, False
        current = [item for item in current if item != session_id]
    save_pinned_sessions(current)
    return current, True


def merge_pinned_sessions(saved: list[str], visible_order: list[str]) -> list[str]:
    """用拖动后的可见置顶列表更新全局置顶顺序；不可见（如已归档/被过滤）项保留原槽位。"""
    return _merge_ordered_ids(saved, visible_order)


def _theme_path() -> Path:
    return xsgent_home() / "tui" / "theme.json"


def load_theme() -> str | None:
    """上次选的 TUI 主题名；没选过或文件无效时返回 None。"""
    try:
        data = json.loads(_theme_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    name = data.get("theme") if isinstance(data, dict) else None
    return name if isinstance(name, str) else None


def save_theme(name: str) -> None:
    _write(_theme_path(), {"theme": name})


WEB_PANELS_LIMIT = 200


def _web_panels_path() -> Path:
    return xsgent_home() / "web-panels.json"


def load_web_panels() -> dict[str, dict[str, Any]]:
    """读取各会话保存的 Web 右侧面板布局；文件缺失或损坏时返回空字典。"""
    try:
        data = json.loads(_web_panels_path().read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: value
        for key, value in data.items()
        if isinstance(key, str) and key and isinstance(value, dict)
    }


def save_web_panel(session_id: str, state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """更新单个会话的 Web 右侧面板布局并按数量上限裁剪最旧记录。"""
    panels = load_web_panels()
    panels[session_id] = {**state, "updatedAt": time.time()}
    if len(panels) > WEB_PANELS_LIMIT:
        ordered = sorted(
            panels.items(),
            key=lambda item: (
                float(item[1].get("updatedAt", 0.0))
                if isinstance(item[1].get("updatedAt"), int | float)
                else 0.0
            ),
            reverse=True,
        )
        panels = dict(ordered[:WEB_PANELS_LIMIT])
    _write(_web_panels_path(), panels)
    return panels


def delete_web_panel(session_id: str) -> None:
    panels = load_web_panels()
    if session_id in panels:
        panels.pop(session_id)
        _write(_web_panels_path(), panels)


def last_session(store: SessionStore, root: Path) -> Session | None:
    session_id = WorkspaceState.load(root).session_id
    if session_id:
        try:
            session = store.load(session_id)
            same_root = Path(session.cwd).resolve() == root.resolve()
            # 本机与远端目录可能同名：机器也要一致
            if same_root and session.remote == origin_for(root) and session.parent_id is None:
                return session
        except (SessionError, OSError):
            pass
    return None


def _address(value: str, *, proxy: bool = False) -> str:
    error = "请输入有效的 HTTP(S) 代理地址" if proxy else "请输入有效的 HTTP(S) API 地址"
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.port == 0
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or any(ch.isspace() or ord(ch) < 32 for ch in value)
            or (proxy and parsed.path not in ("", "/"))
        ):
            raise ValueError(error)
    except ValueError as exc:
        raise ValueError(error) from exc
    return value


def edited_settings(
    base: Settings, model: str, base_url: str, proxy: str, judge_model: str
) -> Settings:
    return base.model_copy(
        update={
            "model": normalize_model_name(model),
            "base_url": _address(base_url.strip()),
            "proxy": _address(proxy.strip(), proxy=True) if proxy.strip() else None,
            "judge_model": normalize_model_name(judge_model) if judge_model.strip() else None,
        }
    )


_BOOL_FIELDS = (
    "suggest_next",
    "animate_status",
    "subagent_inherit_mcp",
    "branch_inherit_mcp",
    "branch_router_enabled",
    "branch_require_review_items",
)  # 开关类设置
_POLICY_MODE_FIELDS = (
    "branch_budget_mode",
    "file_hint_mode",
    "read_budget_mode",
    "request_guard_mode",
    "claim_gate_mode",
    "effort_policy_mode",
)  # 0030 治理策略模式（off / observe / enforce）
_CHOICE_FIELDS = (
    "api",
    "reasoning_effort",
    "subagent_reasoning_effort",
    "branch_reasoning_effort",
    "branch_router_effort",
    "branch_default_context",
    "branch_prune_policy",
    *_POLICY_MODE_FIELDS,
)  # 选择项
_INT_FIELDS = (
    "suggest_count",
    "subagent_timeout_seconds",
    "max_subagent_depth",
    "max_active_subagents",
    "branch_timeout_seconds",
    "branch_max_turns",
    "branch_verifier_timeout_seconds",
    "branch_verifier_max_turns",
    "max_branch_depth",
    "max_active_branches",
    "max_idle_branches",
    "branch_max_active_routers",
    "branch_router_debounce_ms",
)  # 整数设置
_OPTIONAL_MODEL_FIELDS = ("subagent_model", "branch_model", "branch_router_model")  # 可选模型名


def save_settings(base: Settings, settings: Settings) -> None:
    fields = (
        "model",
        "base_url",
        "proxy",
        "judge_model",
        "reasoning_off_value",
        "worktree_post_apply_cmd",
        *_OPTIONAL_MODEL_FIELDS,
        *_CHOICE_FIELDS,
        *_BOOL_FIELDS,
        *_INT_FIELDS,
    )
    changes: dict[str, Any] = {
        k: getattr(settings, k) for k in fields if getattr(settings, k) != getattr(base, k)
    }
    if settings.aux_models != base.aux_models:
        changes["aux_models"] = settings.aux_models.model_dump()
    if settings.additional_dirs != base.additional_dirs:
        changes["additional_dirs"] = [str(p) for p in settings.additional_dirs]
    if settings.model_context_profiles != base.model_context_profiles:
        changes["model_context_profiles"] = {
            name: prof.model_dump(mode="json")
            for name, prof in settings.model_context_profiles.items()
        }
    if settings.orchestration != base.orchestration:
        changes["orchestration"] = settings.orchestration.model_dump(mode="json", exclude_none=True)
    if settings.privacy_proxy != base.privacy_proxy:
        changes["privacy_proxy"] = settings.privacy_proxy.model_dump(mode="json", exclude_none=True)
    _write(xsgent_home() / "tui-settings.json", changes)


def _with_saved_providers(settings: Settings) -> Settings:
    """用 providers.json 里的界面来源覆盖设置中的 UI 来源；config.toml 里的来源保留。"""
    default, saved = load_provider_store()
    if default:
        settings = settings.model_copy(
            update={
                "api_key": SecretStr(default["api_key"])
                if "api_key" in default
                else settings.api_key,
                "api_key_name": default.get("api_key_name", settings.api_key_name),
            }
        )
    if not saved and not (xsgent_home() / "providers.json").exists():
        return settings
    fixed = tuple(provider for provider in settings.providers if provider.source == "config")
    return settings.model_copy(update={"providers": merge_providers(fixed, saved)})


def load_tui_settings(base: Settings) -> Settings:
    try:
        data = json.loads((xsgent_home() / "tui-settings.json").read_text(encoding="utf8"))
        if not isinstance(data, dict) or not data:
            return _with_saved_providers(base)
        aux_raw = data.pop("aux_models", None)
        dirs_raw = data.pop("additional_dirs", None)
        profiles_raw = data.pop("model_context_profiles", None)
        orchestration_raw = data.pop("orchestration", None)
        privacy_proxy_raw = data.pop("privacy_proxy", None)
        flags = {k: data.pop(k) for k in _BOOL_FIELDS if k in data}
        choices = {k: data.pop(k) for k in _CHOICE_FIELDS if k in data}
        ints = {k: data.pop(k) for k in _INT_FIELDS if k in data}
        if "api" in choices and choices["api"] not in API_KINDS:
            return _with_saved_providers(base)
        for pkey in _POLICY_MODE_FIELDS:
            if pkey in choices and choices[pkey] not in ("off", "observe", "enforce"):
                choices.pop(pkey, None)
        if "worktree_post_apply_cmd" in data:
            raw_cmd = data.pop("worktree_post_apply_cmd")
            if raw_cmd is None or raw_cmd == "":
                flags["worktree_post_apply_cmd"] = None
            elif isinstance(raw_cmd, str):
                flags["worktree_post_apply_cmd"] = raw_cmd.strip() or None
        for eff_key in (
            "reasoning_effort",
            "subagent_reasoning_effort",
            "branch_reasoning_effort",
            "branch_router_effort",
        ):
            if eff_key in choices:
                choices[eff_key] = normalize_reasoning_effort(choices[eff_key])
        if any(not isinstance(value, int) or isinstance(value, bool) for value in ints.values()):
            return _with_saved_providers(base)
        optional_models: dict[str, str | None] = {}
        for key in _OPTIONAL_MODEL_FIELDS:
            if key in data:
                raw_model = data.pop(key)
                if raw_model is None or raw_model == "":
                    optional_models[key] = None
                elif isinstance(raw_model, str):
                    optional_models[key] = normalize_model_name(raw_model, key)
                else:
                    return _with_saved_providers(base)
        flags.update(choices)
        flags.update(optional_models)
        if "suggest_count" in ints:
            flags["suggest_count"] = normalize_suggest_count(ints["suggest_count"])
        if "subagent_timeout_seconds" in ints:
            val = ints["subagent_timeout_seconds"]
            flags["subagent_timeout_seconds"] = (
                val if 1 <= val <= 3600 else DEFAULT_SUBAGENT_TIMEOUT_SECONDS
            )
        if "max_subagent_depth" in ints:
            val = ints["max_subagent_depth"]
            flags["max_subagent_depth"] = val if 0 <= val <= 5 else DEFAULT_MAX_SUBAGENT_DEPTH
        if "max_active_subagents" in ints:
            val = ints["max_active_subagents"]
            flags["max_active_subagents"] = val if 1 <= val <= 32 else base.max_active_subagents
        if "branch_timeout_seconds" in ints:
            val = ints["branch_timeout_seconds"]
            flags["branch_timeout_seconds"] = (
                val if 1 <= val <= 3600 else base.branch_timeout_seconds
            )
        if "branch_max_turns" in ints:
            val = ints["branch_max_turns"]
            flags["branch_max_turns"] = val if 1 <= val <= 1000 else base.branch_max_turns
        if "branch_verifier_timeout_seconds" in ints:
            val = ints["branch_verifier_timeout_seconds"]
            flags["branch_verifier_timeout_seconds"] = (
                val if 1 <= val <= 3600 else base.branch_verifier_timeout_seconds
            )
        if "branch_verifier_max_turns" in ints:
            val = ints["branch_verifier_max_turns"]
            flags["branch_verifier_max_turns"] = (
                val if 1 <= val <= 100 else base.branch_verifier_max_turns
            )
        if "max_branch_depth" in ints:
            val = ints["max_branch_depth"]
            flags["max_branch_depth"] = val if 0 <= val <= 5 else base.max_branch_depth
        if "max_active_branches" in ints:
            val = ints["max_active_branches"]
            flags["max_active_branches"] = val if 1 <= val <= 32 else base.max_active_branches
        if "max_idle_branches" in ints:
            val = ints["max_idle_branches"]
            flags["max_idle_branches"] = val if 1 <= val <= 64 else base.max_idle_branches
        if "branch_max_active_routers" in ints:
            val = ints["branch_max_active_routers"]
            flags["branch_max_active_routers"] = (
                val if 1 <= val <= 16 else base.branch_max_active_routers
            )
        if "branch_router_debounce_ms" in ints:
            val = ints["branch_router_debounce_ms"]
            flags["branch_router_debounce_ms"] = (
                val if 0 <= val <= 10_000 else base.branch_router_debounce_ms
            )
        if isinstance(aux_raw, dict):
            aux_updates: dict[str, str | None] = {}
            for task_key in (
                "title",
                "suggest",
                "compaction",
                "judge",
                "instructions_clean",
                "web_digest",
                "auto_review",
            ):
                if task_key in aux_raw:
                    raw_val = aux_raw[task_key]
                    if raw_val is None or raw_val == "":
                        aux_updates[task_key] = None
                    elif isinstance(raw_val, str):
                        aux_updates[task_key] = normalize_model_name(
                            raw_val, f"aux_models.{task_key}"
                        )
            if aux_updates:
                flags["aux_models"] = base.aux_models.model_copy(update=aux_updates)
        if isinstance(dirs_raw, list) and all(isinstance(item, str) for item in dirs_raw):
            flags["additional_dirs"] = tuple(
                Path(os.path.abspath(os.path.expanduser(item.strip())))
                for item in dirs_raw
                if item.strip()
            )
        if "reasoning_off_value" in data:
            raw_off = data.pop("reasoning_off_value")
            if raw_off is None or isinstance(raw_off, str):
                flags["reasoning_off_value"] = raw_off.strip() if isinstance(raw_off, str) else None
        if isinstance(profiles_raw, dict):
            # The saved map is a complete override, not a per-key overlay.
            # In particular {} explicitly removes TOML profiles; omitting the
            # field (or null) restores the TOML base.
            flags["model_context_profiles"] = parse_model_context_profiles(profiles_raw)
        if orchestration_raw is not None:
            flags["orchestration"] = parse_orchestration(orchestration_raw)
        if privacy_proxy_raw is not None:
            flags["privacy_proxy"] = parse_privacy_proxy(privacy_proxy_raw)
        if any(not isinstance(flags[k], bool) for k in _BOOL_FIELDS if k in flags) or any(
            v is not None and not isinstance(v, str) for v in data.values()
        ):
            return _with_saved_providers(base)
        settings = edited_settings(
            base,
            data.get("model", base.model) or "",
            data.get("base_url", base.base_url) or "",
            data.get("proxy", base.proxy) or "",
            data.get("judge_model", base.judge_model) or "",
        )
        if isinstance(flags.get("aux_models"), AuxModelsConfig):
            aux = flags["aux_models"]
            if aux.judge and not settings.judge_model:
                settings = settings.model_copy(update={"judge_model": aux.judge})
        settings = _with_saved_providers(settings)
        return settings.model_copy(update=flags) if flags else settings
    except (ValueError, OSError):
        return _with_saved_providers(base)
