"""Web settings 域操作（由 hub.py 拆分，Phase 4 / C5）。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import asdict
from typing import Any

from pydantic import SecretStr

from xsgent import model_catalog, persona
from xsgent.app import providers as provider_service
from xsgent.app import sources as source_service
from xsgent.app.orchestration import effective_orchestration_mode
from xsgent.app.settings import SettingsSaveRequest as AppSettingsSaveRequest
from xsgent.app.settings import fresh_settings, save_all_settings, web_search_settings_payload
from xsgent.app.settings_cas import (
    SettingsConflictError,
    SettingsOperationMismatch,
    SettingsRecoveryRequired,
    lookup_committed_operation,
    read_settings_snapshot,
    run_settings_cas_transaction,
)
from xsgent.app.view.keymap import DEFAULT_KEYS, load_keymap
from xsgent.config import (
    ConfigError,
    all_providers,
    load_speech_sources_store,
    load_web_search_sources_store,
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
    load_web_network_config,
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
    SearchTestRequest,
    ServerRestartRequest,
    ServerRestartResponse,
    SettingsGetRequest,
    SettingsModelsRequest,
    SettingsModelsResponse,
    SettingsSaveRequest,
    SettingsSaveResponse,
    SourceTestResponse,
    SpeechTestRequest,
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


def _fresh_identity_payload(hub: Any) -> dict[str, Any]:
    _, current = fresh_settings(hub.base)
    payload = hub.identity_payload()
    payload.update(userName=current.user_name, agentName=current.agent_name)
    return payload


async def handle_identity_load(hub: Any, client: Client, req: IdentityLoadRequest) -> Any:
    del client, req
    async with settings_lock(hub):
        try:
            payload, revision = await asyncio.to_thread(
                read_settings_snapshot, lambda: _fresh_identity_payload(hub)
            )
        except ValueError as exc:
            raise _settings_error(exc) from exc
    return {**payload, "settingsRevision": revision}


async def handle_identity_save(hub: Any, client: Client, req: IdentitySaveRequest) -> Any:
    del client
    async with settings_lock(hub):
        return await _identity_save(hub, req)


async def _identity_save(hub: Any, req: IdentitySaveRequest) -> Any:
    args = wire_args(req)
    if not req.expected_revision:
        raise HubError("请重新加载身份设置后保存", code="SETTINGS_REVISION_REQUIRED")

    def prepare():
        _, live = fresh_settings(hub.base)
        prev_user, prev_agent = live.user_name, live.agent_name
        new_user = (
            prev_user
            if req.user_name is None
            else normalize_display_name(req.user_name, "用户名称")
        )
        new_agent = (
            prev_agent
            if req.agent_name is None
            else normalize_display_name(req.agent_name, "助手名称")
        )

        def write():
            if (new_user, new_agent) != (prev_user, prev_agent):
                persona.save_identity(user_name=new_user, agent_name=new_agent)
            if req.user_profile is not None:
                persona.write_text(persona.user_profile_path(), req.user_profile)
            if req.soul is not None:
                persona.write_text(persona.soul_path(), req.soul)

        return write

    try:
        _, _outcome = await asyncio.to_thread(
            run_settings_cas_transaction,
            lambda: None,
            prepare_fn=prepare,
            expected_revision=req.expected_revision,
            operation_id=req.operation_id,
            request_payload=json.dumps(
                req.model_dump(mode="json", by_alias=True, exclude_unset=True), sort_keys=True
            ),
        )
        payload, revision = await asyncio.to_thread(
            read_settings_snapshot, lambda: _fresh_identity_payload(hub)
        )
    except ValueError as exc:
        raise _settings_error(exc) from exc
    except ConfigError as exc:
        raise HubError("无法读取最新身份设置") from exc
    except OSError as exc:
        raise HubError("身份设置保存失败，请核查", code="SETTINGS_RECOVERY_REQUIRED") from exc

    prev_user, prev_agent = hub.settings.user_name, hub.settings.agent_name
    new_user, new_agent = payload["userName"], payload["agentName"]
    names_changed = (new_user, new_agent) != (prev_user, prev_agent)
    if names_changed:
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

    return {**payload, "settingsRevision": revision}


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


_MAX_SOURCE_PROBES = 2
_MAX_SOURCE_DRAFT_BYTES = 16 * 1024


async def _source_probe(hub: Any, req: SpeechTestRequest | SearchTestRequest) -> Any:
    """Claim a bounded slot, freeze current credentials, never log raw probe errors.

    Shield a started probe from RPC disconnect cancellation: a synchronous HTTP
    transport may still be in flight. Its slot stays reserved until settlement.
    """
    if not req.confirmed:
        raise HubError(
            "请先确认目标服务及可能产生的费用", code="SOURCE_PROBE_CONFIRMATION_REQUIRED"
        )
    try:
        size = len(json.dumps(req.draft, ensure_ascii=False).encode("utf-8"))
    except (ValueError, TypeError, UnicodeError):
        raise HubError("来源测试草稿格式不合法", code="SOURCE_PROBE_INVALID") from None
    if size > _MAX_SOURCE_DRAFT_BYTES:
        raise HubError("来源测试草稿过大", code="SOURCE_PROBE_INVALID")

    active: set[asyncio.Task[Any]] = getattr(hub, "_source_probe_tasks", set())
    hub._source_probe_tasks = active
    if len(active) >= _MAX_SOURCE_PROBES:
        raise HubError("来源测试已达并发上限，请等待结束后重试", code="SOURCE_PROBE_BUSY")

    async def run() -> Any:
        try:
            async with settings_lock(hub):

                def snapshot():
                    _, current = fresh_settings(hub.base)
                    store = (
                        load_speech_sources_store()
                        if isinstance(req, SpeechTestRequest)
                        else load_web_search_sources_store()
                    )
                    return store, all_providers(current, include_disabled=True)

                (store, providers), revision = await asyncio.to_thread(
                    read_settings_snapshot, snapshot
                )
                if revision != req.expected_revision:
                    raise SettingsConflictError(
                        "设置已变更，请重新加载后再测试来源",
                        expected_revision=req.expected_revision,
                        current_revision=revision,
                    )
            if isinstance(req, SpeechTestRequest):
                result = await source_service.test_speech_source(req.draft, store, mode=req.mode)
            else:
                result = await source_service.test_search_source(
                    req.draft, store, model_providers=providers
                )
            return SourceTestResponse.model_validate(result.payload())
        except (SettingsConflictError, SettingsRecoveryRequired) as exc:
            raise _settings_error(exc) from None
        except (ValueError, ConfigError, OSError):
            raise HubError(
                "来源测试配置无效或连接失败，请核查来源设置", code="SOURCE_PROBE_FAILED"
            ) from None
        except Exception:
            # Do not expose arbitrary exception strings or tracebacks; upstream
            # responses and request construction may embed API keys.
            raise HubError("来源测试异常，请核查服务配置", code="SOURCE_PROBE_FAILED") from None

    task = hub.spawn(run(), "source-probe")
    active.add(task)

    def done(completed: asyncio.Task[Any]) -> None:
        active.discard(completed)
        if not completed.cancelled():
            completed.exception()  # retrieve even if original browser disconnected

    task.add_done_callback(done)
    return await asyncio.shield(task)


async def handle_speech_test(hub: Any, client: Client, req: SpeechTestRequest) -> Any:
    del client
    return await _source_probe(hub, req)


async def handle_search_test(hub: Any, client: Client, req: SearchTestRequest) -> Any:
    del client
    return await _source_probe(hub, req)


async def handle_providers_test(hub: Any, client: Client, req: ProvidersTestRequest) -> Any:
    """“测试”：列模型，再用这个来源的接口形式真正说一句话（无需先保存）。"""
    args = wire_args(req)
    del client
    provider = hub.provider_form(args)
    settings = _settings_with_form_proxy(hub, args)
    model = text_arg(args, "model").strip() or None
    return (await provider_service.test_provider(settings, provider, model)).payload()


def _settings_error(exc: ValueError) -> HubError:
    if isinstance(exc, SettingsConflictError):
        return HubError(
            str(exc),
            code=exc.code,
            currentRevision=exc.current_revision,
            expectedRevision=exc.expected_revision,
        )
    if isinstance(exc, (SettingsRecoveryRequired, SettingsOperationMismatch)):
        return HubError(str(exc), code=exc.code)
    return HubError(str(exc))


def settings_lock(hub: Any) -> asyncio.Lock:
    lock = getattr(hub, "_settings_rpc_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        hub._settings_rpc_lock = lock
    return lock


async def handle_settings_get(hub: Any, client: Client, req: SettingsGetRequest) -> Any:
    args = wire_args(req)
    async with settings_lock(hub):
        try:
            payload, revision = await asyncio.to_thread(
                read_settings_snapshot,
                lambda: _settings_payload(hub, client, args),
            )
            payload["settingsRevision"] = revision
            if req.operation_id:
                payload["committedOperation"] = await asyncio.to_thread(
                    lookup_committed_operation,
                    req.operation_id,
                )
            return payload
        except ValueError as exc:
            raise _settings_error(exc) from exc
        except ConfigError as exc:
            raise HubError("无法读取最新设置，请检查配置文件") from exc


def _settings_payload(hub: Any, client: Client, args: dict[str, Any]) -> dict[str, Any]:
    network = load_web_network_config()
    active_hosts = tuple(getattr(hub, "runtime_bind_hosts", ()) or ())
    active_port = getattr(hub, "runtime_port", None)
    client_ip = getattr(client, "client_ip", "") or ""
    view = hub.views.get(text_arg(args, "session"))
    base, current = fresh_settings(hub.base)
    root = view.root if view is not None and workspace_for(view.root) is None else None
    experts = [feat.ExpertConfig.from_spec(spec) for spec in feat.load_experts().values()]
    return {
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
        "speechPresets": source_service.speech_presets(),
        "speechSources": source_service.redacted_speech_sources_payload(
            load_speech_sources_store()
        ),
        "searchPresets": source_service.search_presets(),
        "searchSources": source_service.redacted_search_sources_payload(
            load_web_search_sources_store(), env=os.environ
        ),
        "webNetwork": network.to_payload(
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
        "modelContextProfilesVersion": 1,
        "modelContextProfiles": {
            name: prof.model_dump(mode="json")
            for name, prof in current.model_context_profiles.items()
        },
        "modelContextBaseProfiles": {
            name: prof.model_dump(mode="json")
            for name, prof in base.model_context_profiles.items()
        },
        "modelContextGlobalRatios": (
            asdict(current.context_ratio_profile) if current.context_ratio_profile else None
        ),
        "modelContextGlobalWindow": current.max_context_tokens,
        "orchestrationPreset": current.orchestration.mode,
        "privacyProxy": current.privacy_proxy.model_dump(mode="json"),
        "orchestrationEffectiveMode": effective_orchestration_mode(current),
        "orchestrationImplementedModes": ["direct"],
        "orchestrationCandidateOnly": current.orchestration.mode != "direct",
        "orchestrationModes": [
            "direct",
            "planner_executor",
            "parallel_investigation",
            "rigorous_review",
        ],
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
    """Serialize Hub settings operations while the disk transaction runs off-loop."""
    del client
    async with settings_lock(hub):
        return await _settings_save(hub, req)


async def _settings_save(hub: Any, req: SettingsSaveRequest) -> Any:
    args = wire_args(req)
    expected = req.expected_revision or req.settings_revision
    if not expected or (
        req.expected_revision
        and req.settings_revision
        and req.expected_revision != req.settings_revision
    ):
        raise HubError(
            "请先重新加载设置后保存（缺少或不一致的版本）", code="SETTINGS_REVISION_REQUIRED"
        )
    # Bind duplicate operation IDs to the exact submitted data, without storing secrets.
    payload = json.dumps(
        req.model_dump(mode="json", by_alias=True, exclude_unset=True),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    request_kwargs: dict[str, Any] = {
        "base": hub.base,
        "current": hub.settings,
        "refresh_persisted": True,
        "expected_revision": expected,
        "request_payload": payload,
        "operation_id": req.operation_id,
        "model": text_arg(args, "model") if "model" in args else None,
        "base_url": text_arg(args, "baseUrl") if "baseUrl" in args else None,
        "api_key": text_arg(args, "apiKey"),
        "api_key_name": text_arg(args, "apiKeyName"),
        "proxy": text_arg(args, "proxy") if "proxy" in args else None,
        "judge_model": text_arg(args, "judgeModel") if "judgeModel" in args else None,
        "user_name": text_arg(args, "userName") if "userName" in args else None,
        "agent_name": text_arg(args, "agentName") if "agentName" in args else None,
        "suggest_next": bool(args["suggestNext"]) if "suggestNext" in args else None,
        "experts": args.get("experts"),
        "hooks": args.get("hooks"),
        "keys": args.get("keys"),
        "disabled_skills": args.get("disabledSkills"),
        "soul": text_arg(args, "soul") if "soul" in args else None,
        "user_profile": text_arg(args, "userProfile") if "userProfile" in args else None,
    }
    if "suggestCount" in args:
        request_kwargs["suggest_count"] = args["suggestCount"]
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
    if "speechSources" in args and args["speechSources"] is not None:
        request_kwargs["speech_sources"] = args["speechSources"]
    if "searchSources" in args and args["searchSources"] is not None:
        request_kwargs["search_sources"] = args["searchSources"]
    if "modelContextProfiles" in args:
        request_kwargs["model_context_profiles"] = args["modelContextProfiles"]
    if "orchestrationPreset" in args and args["orchestrationPreset"] is not None:
        request_kwargs["orchestration_preset"] = args["orchestrationPreset"]
    if "privacyProxy" in args and args["privacyProxy"] is not None:
        request_kwargs["privacy_proxy"] = args["privacyProxy"]
    if "worktreePostApplyCmd" in args:
        request_kwargs["worktree_post_apply_cmd"] = text_arg(args, "worktreePostApplyCmd")
    if "policyModes" in args and isinstance(args["policyModes"], dict):
        request_kwargs["policy_modes"] = args["policyModes"]
    if "keys" in args and not isinstance(request_kwargs["keys"], dict):
        raise HubError("快捷键设置不合法")
    validated_network = None
    if "webNetwork" in args and args["webNetwork"] is not None:
        try:
            validated_network = validate_web_network_config(args["webNetwork"])
        except ValueError as exc:
            raise HubError(str(exc)) from exc
    if validated_network is not None:
        network = validated_network
        request_kwargs["extra_write"] = lambda: save_web_network_config(network)
    try:
        result = await asyncio.to_thread(
            save_all_settings, AppSettingsSaveRequest(**request_kwargs)
        )
    except ValueError as exc:
        raise _settings_error(exc) from exc
    except ConfigError as exc:
        raise HubError("无法读取最新设置，请检查配置文件") from exc
    except OSError as exc:
        raise HubError("设置写入失败，请重新读取核查", code="SETTINGS_RECOVERY_REQUIRED") from exc
    committed_revision = result.settings_revision
    policy = getattr(hub, "network_policy", None)
    if policy is not None:
        policy.reload()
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
    return {
        "keys": result.keys,
        "settingsRevision": committed_revision,
        "operationId": req.operation_id,
        "deduplicated": result.deduplicated,
    }


async def handle_server_restart(hub: Any, client: Client, req: ServerRestartRequest) -> Any:
    """触发 Web 服务优雅重启：先返回响应，再延迟退出并原地重新拉起进程。"""
    del client, req
    try:
        await asyncio.to_thread(read_settings_snapshot, lambda: None)
    except ValueError as exc:
        raise _settings_error(exc) from exc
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
    router.register("speech.test", SpeechTestRequest, SourceTestResponse, handle_speech_test)
    router.register("search.test", SearchTestRequest, SourceTestResponse, handle_search_test)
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
