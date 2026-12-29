"""Web settings 域操作（由 hub.py 拆分，Phase 4 / C5）。"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

from pydantic import SecretStr

from xsgent import model_catalog, persona
from xsgent.app import providers as provider_service
from xsgent.app.settings import SettingsSaveRequest as AppSettingsSaveRequest
from xsgent.app.settings import save_all_settings, web_search_settings_payload
from xsgent.app.settings_cas import (
    SettingsConflictError,
    bump_settings_revision,
    compute_settings_revision,
)
from xsgent.app.view.keymap import DEFAULT_KEYS, load_keymap
from xsgent.config import (
    normalize_display_name,
)
from xsgent.extensions import features as feat
from xsgent.logs import get_logger
from xsgent.protocols._convert import parse_data_uri
from xsgent.remote.active import (
    workspace_for,
)
from xsgent.web.hub_types import (
    Client,
    HubError,
    text_arg,
)
from xsgent.web.network import (
    WebNetworkPolicy,
    save_web_network_config,
    validate_web_network_config,
)
from xsgent.web.protocol import (
    AvatarClearRequest,
    AvatarSetRequest,
    AvatarsResponse,
    IdentityLoadRequest,
    IdentityPayloadResponse,
    IdentitySaveRequest,
    OpRouter,
    ProvidersModelsRequest,
    ProvidersModelsResponse,
    ProvidersTestRequest,
    ServerRestartRequest,
    ServerRestartResponse,
    SettingsGetRequest,
    SettingsModelsRequest,
    SettingsModelsResponse,
    SettingsSaveRequest,
    SettingsSaveResponse,
    wire_args,
)

_log = get_logger(__name__)


async def handle_avatar_clear(hub: Any, client: Client, req: AvatarClearRequest) -> Any:
    """清除用户或助手头像并广播给所有已连接浏览器。"""
    args = wire_args(req)
    del client
    role = text_arg(args, "role").strip()
    if role not in persona.AVATAR_ROLES:
        raise HubError(f"非法的头像角色：{role}（仅支持 user / agent）")
    await asyncio.to_thread(persona.delete_avatar, role)
    urls = await asyncio.to_thread(persona.avatar_urls)
    hub.broadcast({"type": "avatars", "avatars": urls})
    return {"avatars": urls}


async def handle_avatar_set(hub: Any, client: Client, req: AvatarSetRequest) -> Any:
    """保存用户或助手头像并广播给所有已连接浏览器。"""
    args = wire_args(req)
    del client
    role = text_arg(args, "role").strip()
    if role not in persona.AVATAR_ROLES:
        raise HubError(f"非法的头像角色：{role}（仅支持 user / agent）")
    data_url = text_arg(args, "dataUrl").strip()
    parsed = parse_data_uri(data_url)
    if parsed is None:
        raise HubError("头像数据格式不合法，需要 base64 data URI")
    declared_type, b64_payload = parsed
    try:
        raw = base64.b64decode(b64_payload, validate=False)
    except Exception as exc:
        raise HubError("头像 base64 解码失败") from exc
    try:
        await asyncio.to_thread(persona.save_avatar, role, raw, declared_type)
    except ValueError as exc:
        raise HubError(str(exc)) from exc
    urls = await asyncio.to_thread(persona.avatar_urls)
    hub.broadcast({"type": "avatars", "avatars": urls})
    return {"avatars": urls}


async def handle_identity_load(hub: Any, client: Client, req: IdentityLoadRequest) -> Any:
    """读取全局身份名称与人设文件（USER.md / SOUL.md）及环境变量覆盖信息。"""
    del client
    return await asyncio.to_thread(hub.identity_payload)


async def handle_identity_save(hub: Any, client: Client, req: IdentitySaveRequest) -> Any:
    """校验并保存全局身份名称与人设文件，并同步更新已打开会话与广播。"""
    args = wire_args(req)
    del client
    prev_user = hub.settings.user_name
    prev_agent = hub.settings.agent_name
    raw_user = args.get("userName")
    raw_agent = args.get("agentName")
    try:
        new_user = (
            prev_user if raw_user is None else normalize_display_name(str(raw_user), "用户名称")
        )
        new_agent = (
            prev_agent if raw_agent is None else normalize_display_name(str(raw_agent), "助手名称")
        )
    except ValueError as exc:
        raise HubError(str(exc)) from exc

    names_changed = new_user != prev_user or new_agent != prev_agent
    if names_changed:
        await asyncio.to_thread(persona.save_identity, user_name=new_user, agent_name=new_agent)
        hub.base = hub.base.model_copy(update={"user_name": new_user, "agent_name": new_agent})
        hub.settings = hub.settings.model_copy(
            update={"user_name": new_user, "agent_name": new_agent}
        )
        target_sid = text_arg(args, "session").strip()
        for sid, view in list(hub.views.items()):
            update_user = sid == target_sid or view.session.user_name == prev_user
            update_agent = sid == target_sid or view.session.agent_name == prev_agent
            if not update_user and not update_agent:
                continue
            u_val = new_user if update_user else None
            a_val = new_agent if update_agent else None
            view.session.set_names(user_name=u_val, agent_name=a_val)
            view.renderer.set_names(user_name=u_val, agent_name=a_val)
            for item in view.renderer.items:
                if item.kind == "user" and u_val is not None:
                    item.data["name"] = u_val
                elif item.kind == "assistant" and a_val is not None:
                    item.data["name"] = a_val
            view.bump_version()
            hub.synced(view.session)
            hub.changed(view)
        hub.broadcast({"type": "identity", "userName": new_user, "agentName": new_agent})

    user_profile = args.get("userProfile")
    if isinstance(user_profile, str):
        await asyncio.to_thread(persona.write_text, persona.user_profile_path(), user_profile)
    soul = args.get("soul")
    if isinstance(soul, str):
        await asyncio.to_thread(persona.write_text, persona.soul_path(), soul)

    return await asyncio.to_thread(hub.identity_payload)


def _settings_with_form_proxy(hub: Any, args: dict[str, Any]) -> Any:
    form = args.get("provider")
    if not isinstance(form, dict) or "globalProxy" not in form:
        return hub.settings
    raw = str(form.get("globalProxy") or "").strip()
    if not raw:
        return hub.settings.model_copy(update={"proxy": None})
    from xsgent.config import normalize_proxy_url

    return hub.settings.model_copy(update={"proxy": normalize_proxy_url(raw, "全局代理地址")})


async def handle_providers_models(hub: Any, client: Client, req: ProvidersModelsRequest) -> Any:
    """“获取模型”：用表单里当前的值向这个来源要模型列表（无需先保存）。"""
    args = wire_args(req)
    del client
    provider = hub.provider_form(args)
    settings = _settings_with_form_proxy(hub, args)
    return {"models": await provider_service.fetch_models(settings, provider)}


async def handle_providers_test(hub: Any, client: Client, req: ProvidersTestRequest) -> Any:
    """“测试”：列模型，再用这个来源的接口形式真正说一句话（无需先保存）。"""
    args = wire_args(req)
    del client
    provider = hub.provider_form(args)
    settings = _settings_with_form_proxy(hub, args)
    model = text_arg(args, "model").strip() or None
    return (await provider_service.test_provider(settings, provider, model)).payload()


async def handle_settings_get(hub: Any, client: Client, req: SettingsGetRequest) -> Any:
    args = wire_args(req)
    policy = getattr(hub, "network_policy", None) or WebNetworkPolicy()
    active_hosts = tuple(getattr(hub, "runtime_bind_hosts", ()) or ())
    active_port = getattr(hub, "runtime_port", None)
    client_ip = getattr(client, "client_ip", "") or ""
    view = hub.views.get(text_arg(args, "session"))
    current = hub.settings
    root = view.root if view is not None and workspace_for(view.root) is None else None
    experts = [feat.ExpertConfig.from_spec(spec) for spec in feat.load_experts().values()]
    return {
        "settingsRevision": compute_settings_revision(),
        "model": current.model,
        "baseUrl": current.base_url,
        "proxy": current.proxy or "",
        "judgeModel": current.judge_model or "",
        "auxModels": {
            "title": current.aux_models.title or "",
            "suggest": current.aux_models.suggest or "",
            "compaction": current.aux_models.compaction or "",
            "judge": current.aux_models.judge or current.judge_model or "",
            "instructions_clean": (
                current.aux_models.instructions_clean or current.instructions_clean_model or ""
            ),
            "web_digest": current.aux_models.web_digest or "",
            "auto_review": current.aux_models.auto_review or "",
        },
        "webSearch": web_search_settings_payload(current),
        "webNetwork": policy.config.to_payload(
            active_hosts=active_hosts,
            active_port=active_port,
            client_ip=client_ip,
        ),
        "serverControl": {
            "canRestart": callable(getattr(hub, "request_restart", None)),
            "runningSessions": sum(1 for item in hub.views.values() if item.running),
        },
        "additionalDirs": "\n".join(str(p) for p in current.additional_dirs),
        "reasoningOffValue": current.reasoning_off_value or "",
        # 模型来源：默认来源（上面的地址）之外可以再加，密钥只回传“有没有”与打码预览
        "api": current.api,
        "apiKinds": provider_service.api_kinds(),
        "providerPresets": provider_service.provider_presets(),
        "providers": provider_service.provider_rows(current),
        "reasoningEffort": current.reasoning_effort or "auto",
        "efforts": list(
            dict.fromkeys(
                [
                    "auto",
                    *model_catalog.model_reasoning_efforts(current, current.model),
                    *([current.reasoning_effort] if current.reasoning_effort else []),
                ]
            )
        ),
        "suggestNext": current.suggest_next,
        "suggestCount": current.suggest_count,
        "subagentModel": current.subagent_model or "",
        "subagentReasoningEffort": current.subagent_reasoning_effort or "inherit",
        "subagentTimeoutSeconds": current.subagent_timeout_seconds,
        "maxSubagentDepth": current.max_subagent_depth,
        "maxActiveSubagents": current.max_active_subagents,
        "subagentInheritMcp": current.subagent_inherit_mcp,
        "worktreePostApplyCmd": current.worktree_post_apply_cmd or "",
        "policyModes": {
            "branch_budget_mode": current.branch_budget_mode,
            "file_hint_mode": current.file_hint_mode,
            "read_budget_mode": current.read_budget_mode,
            "request_guard_mode": current.request_guard_mode,
            "claim_gate_mode": current.claim_gate_mode,
            "effort_policy_mode": current.effort_policy_mode,
        },
        "subagentEfforts": list(
            dict.fromkeys(
                [
                    "inherit",
                    *model_catalog.model_reasoning_efforts(
                        current, current.subagent_model or current.model
                    ),
                    *(
                        [current.subagent_reasoning_effort]
                        if current.subagent_reasoning_effort
                        else []
                    ),
                ]
            )
        ),
        "userName": current.user_name,
        "agentName": current.agent_name,
        "soul": persona.read_text(persona.soul_path()),
        "userProfile": persona.read_text(persona.user_profile_path()),
        "override": view.session.model if view is not None else None,
        "models": model_catalog.model_choices(current),
        "keys": load_keymap(),
        "defaultKeys": DEFAULT_KEYS,
        "experts": [item.model_dump() for item in experts],
        "hooks": [item.model_dump() for item in feat.load_hooks()],
        "hookEvents": feat.HOOK_EVENT_LABELS,
        "skills": [
            {
                "name": skill.name,
                "description": skill.description,
                "source": skill.source,
                "enabled": skill.enabled,
            }
            for skill in feat.discover_skills(root)
        ],
        "skillChoices": [
            {
                "name": skill.name,
                "description": skill.description[:200],
                "source": feat.SKILL_SOURCE_LABELS[skill.source],
            }
            for skill in feat.skill_choices(root)
        ],
        "skillDirs": [
            f"{source}: {path}/<名字>/SKILL.md" for source, path in feat.skill_dirs(root)
        ],
    }


async def handle_settings_models(hub: Any, client: Client, req: SettingsModelsRequest) -> Any:
    """用设置页上正在编辑的地址与代理刷新模型列表。"""
    args = wire_args(req)
    del client
    base_url = text_arg(args, "baseUrl").strip()
    if not base_url.startswith(("http://", "https://")):
        raise HubError("请先填写有效的 API Base URL")
    trial = hub.settings
    if key := text_arg(args, "apiKey").strip():
        trial = trial.model_copy(update={"api_key": SecretStr(key)})
    await model_catalog.fetch_models(
        trial, base_url=base_url, proxy=text_arg(args, "proxy").strip()
    )
    return model_catalog.model_choices(hub.settings, base_url)


async def handle_settings_save(hub: Any, client: Client, req: SettingsSaveRequest) -> Any:
    """委托统一原子设置服务：先完整校验再落盘，任意一处不合法都零写入。"""
    args = wire_args(req)
    del client
    request_kwargs: dict[str, Any] = {
        "base": hub.base,
        "current": hub.settings,
        "model": text_arg(args, "model"),
        "base_url": text_arg(args, "baseUrl"),
        "api_key": text_arg(args, "apiKey"),
        "api_key_name": text_arg(args, "apiKeyName"),
        "proxy": text_arg(args, "proxy"),
        "judge_model": text_arg(args, "judgeModel"),
        "user_name": text_arg(args, "userName"),
        "agent_name": text_arg(args, "agentName"),
        "suggest_next": bool(args.get("suggestNext")),
        "suggest_count": args.get("suggestCount", hub.settings.suggest_count),
        "experts": args.get("experts", []),
        "hooks": args.get("hooks", []),
        "keys": args.get("keys"),
        "disabled_skills": args.get("disabledSkills", []),
        "soul": text_arg(args, "soul"),
        "user_profile": text_arg(args, "userProfile"),
    }
    if "api" in args:
        request_kwargs["api"] = args["api"]
    if "reasoningEffort" in args:
        request_kwargs["reasoning_effort"] = args["reasoningEffort"]
    if "reasoningOffValue" in args:
        request_kwargs["reasoning_off_value"] = args["reasoningOffValue"]
    if "auxModels" in args and isinstance(args["auxModels"], dict):
        request_kwargs["aux_models"] = args["auxModels"]
    if "additionalDirs" in args:
        request_kwargs["additional_dirs"] = args["additionalDirs"]
    if "providers" in args:
        request_kwargs["providers"] = args["providers"]
        request_kwargs["provider_existing"] = hub.settings.providers
    if "subagentModel" in args:
        request_kwargs["subagent_model"] = text_arg(args, "subagentModel")
    if "subagentReasoningEffort" in args:
        request_kwargs["subagent_reasoning_effort"] = text_arg(args, "subagentReasoningEffort")
    if "subagentTimeoutSeconds" in args:
        request_kwargs["subagent_timeout_seconds"] = args["subagentTimeoutSeconds"]
    if "maxSubagentDepth" in args:
        request_kwargs["max_subagent_depth"] = args["maxSubagentDepth"]
    if "maxActiveSubagents" in args:
        request_kwargs["max_active_subagents"] = args["maxActiveSubagents"]
    if "subagentInheritMcp" in args:
        request_kwargs["subagent_inherit_mcp"] = bool(args["subagentInheritMcp"])
    if "webSearch" in args and args["webSearch"] is not None:
        request_kwargs["web_search"] = args["webSearch"]
    if "worktreePostApplyCmd" in args:
        request_kwargs["worktree_post_apply_cmd"] = text_arg(args, "worktreePostApplyCmd")
    if "policyModes" in args and isinstance(args["policyModes"], dict):
        request_kwargs["policy_modes"] = args["policyModes"]
    if "expectedRevision" in args and args["expectedRevision"] is not None:
        request_kwargs["expected_revision"] = str(args["expectedRevision"])
    if "operationId" in args and args["operationId"] is not None:
        request_kwargs["operation_id"] = str(args["operationId"])
    if not isinstance(request_kwargs["keys"], dict):
        raise HubError("快捷键设置不合法")
    validated_network = None
    if "webNetwork" in args and args["webNetwork"] is not None:
        try:
            validated_network = validate_web_network_config(args["webNetwork"])
        except ValueError as exc:
            raise HubError(str(exc)) from exc
    try:
        result = save_all_settings(AppSettingsSaveRequest(**request_kwargs))
    except SettingsConflictError as exc:
        raise HubError(
            str(exc),
            code=exc.code,
            currentRevision=exc.current_revision,
            expectedRevision=exc.expected_revision,
        ) from exc
    except ValueError as exc:
        raise HubError(str(exc)) from exc
    committed_revision = result.settings_revision
    if validated_network is not None and not result.deduplicated:
        save_web_network_config(validated_network)
        committed_revision = bump_settings_revision()
        policy = getattr(hub, "network_policy", None)
        if policy is not None:
            policy.update(validated_network)
    hub.base = result.base
    hub.settings = result.settings
    hub.refresh_extensions()
    view = hub.views.get(text_arg(args, "session"))
    if result.names_changed and view is not None:  # 与 TUI 一致：当前会话跟着改名
        view.session.set_names(
            user_name=hub.settings.user_name,
            agent_name=hub.settings.agent_name,
        )
        view.renderer.set_names(
            user_name=hub.settings.user_name,
            agent_name=hub.settings.agent_name,
        )
        hub.synced(view.session)
    if result.refresh_models:
        hub.spawn(model_catalog.refresh_in_background(hub.settings), "models")
    for item in hub.views.values():
        if not hub.suggest_enabled(item):
            hub.cancel_suggestions(item)
        hub.publish(item, {"type": "meta", "meta": hub.meta_payload(item)})
    hub.broadcast({"type": "keys", "keys": result.keys, "settingsRevision": committed_revision})
    return result.keys


async def handle_server_restart(hub: Any, client: Client, req: ServerRestartRequest) -> Any:
    """触发 Web 服务优雅重启：先返回响应，再延迟退出并原地重新拉起进程。"""
    del client, req
    callback = getattr(hub, "request_restart", None)
    if not callable(callback):
        raise HubError("当前运行环境不支持从网页重启服务，请在终端手动重启。")
    running = sum(1 for item in hub.views.values() if item.running)
    _log.info("收到网页端重启服务请求（活跃会话=%d）", running)
    callback()
    return {"restarting": True, "runningSessions": running}


def register(router: OpRouter) -> None:
    router.register("avatar.clear", AvatarClearRequest, AvatarsResponse, handle_avatar_clear)
    router.register("avatar.set", AvatarSetRequest, AvatarsResponse, handle_avatar_set)
    router.register(
        "identity.load", IdentityLoadRequest, IdentityPayloadResponse, handle_identity_load
    )
    router.register(
        "identity.save", IdentitySaveRequest, IdentityPayloadResponse, handle_identity_save
    )
    router.register(
        "providers.models", ProvidersModelsRequest, ProvidersModelsResponse, handle_providers_models
    )
    router.register("providers.test", ProvidersTestRequest, None, handle_providers_test)
    router.register("settings.get", SettingsGetRequest, None, handle_settings_get)
    router.register(
        "settings.models", SettingsModelsRequest, SettingsModelsResponse, handle_settings_models
    )
    router.register(
        "settings.save", SettingsSaveRequest, SettingsSaveResponse, handle_settings_save
    )
    router.register(
        "server.restart", ServerRestartRequest, ServerRestartResponse, handle_server_restart
    )
