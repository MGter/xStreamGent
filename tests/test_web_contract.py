"""Web 单一契约源守卫：前端调用覆盖、无裸 op_*、.d.ts 同步与参数校验回归。"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.config import Settings
from xsgent.web.hub import Client, Hub, HubError
from xsgent.web.ops import build_router

_ROOT = Path(__file__).resolve().parents[1]
_JS_DIR = _ROOT / "src" / "xsgent" / "web" / "static" / "js"
_DTS = _JS_DIR / "protocol.d.ts"
_GENERATOR = _ROOT / "scripts" / "gen_web_protocol_dts.py"

_CALL_RE = re.compile(
    r"""(?:api\.call|callHere|[A-Za-z_$][\w$]*\.call)\(\s*["']([^"']+)["']""",
)


def _load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_web_protocol_dts", _GENERATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frontend_literal_ops_are_all_registered() -> None:
    """所有前端静态字面量操作名都必须在 OpRouter 注册表内，避免拼写漂移。"""
    router = build_router()
    registered = set(router.ops)
    used: set[str] = set()
    for path in sorted(_JS_DIR.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        for match in _CALL_RE.finditer(text):
            op = match.group(1)
            if op == "op":  # api.call(op, ...) 的动态透传自身不是具体操作名
                continue
            used.add(op)
    assert used, "未扫描到任何前端操作调用"
    unknown = sorted(used - registered)
    assert not unknown, f"前端调用了未注册的操作：{unknown}"
    assert {"hello", "input", "session.open", "staged.inject"} <= used


def test_hub_has_no_naked_op_methods() -> None:
    """拆分后 Hub 上不再残留绕过 OpRouter 的裸 op_* 方法。"""
    naked = sorted(name for name in dir(Hub) if name.startswith("op_"))
    assert naked == [], f"发现未走 OpRouter 的裸操作方法：{naked}"
    router = build_router()
    assert len(router) == 84  # Update-center ops (incl. dev_branches); git_sync fails closed.
    assert router.get("session.delete") is not None
    from pydantic import ValidationError

    from xsgent.web.protocol import UpdateDevInstallRequest, UpdateSwitchRequest

    with pytest.raises(ValidationError):
        UpdateDevInstallRequest.model_validate(
            {
                "targetSha": "a" * 40,
                "operationId": "fixture",
                "expectedRevision": 1,
                "allowUnverifiedDev": "true",
            }
        )
    with pytest.raises(ValidationError):
        UpdateSwitchRequest.model_validate(
            {
                "targetDir": "fixture",
                "operationId": "fixture",
                "expectedRevision": 1,
                "allowIncompatible": "true",
            }
        )


def test_protocol_dts_matches_generator() -> None:
    """.d.ts 必须与 protocol.py 契约源严格一致，防止手改或漏生成。"""
    module = _load_generator()
    rendered = module.render_protocol_dts()
    assert _DTS.exists(), "缺少 protocol.d.ts，请运行 uv run python scripts/gen_web_protocol_dts.py"
    assert _DTS.read_text(encoding="utf-8") == rendered, (
        "protocol.d.ts 与契约源不一致，请运行 `uv run python scripts/gen_web_protocol_dts.py`"
    )
    text = rendered
    assert "export interface OpRequestMap" in text
    assert "export interface OpResponseMap" in text
    assert "export type ServerEvent" in text
    assert '"input": InputRequest;' in text
    assert '"session.open": SessionOpenRequest;' in text


async def test_invalid_op_args_return_friendly_hub_error(tmp_path: Path) -> None:
    """未知操作、非法类型、多余字段与缺必填项都返回可读 HubError，而非裸异常。"""
    settings = Settings(
        api_key=SecretStr("secret-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    root = tmp_path / "work"
    root.mkdir()
    hub = Hub(settings=settings, root=root, store=SessionStore(tmp_path / "sessions"))
    client = Client()
    try:
        with pytest.raises(HubError, match="未知操作"):
            await hub.handle(client, "no.such.op", {})
        with pytest.raises(HubError, match="参数 order"):
            await hub.handle(client, "sessions.reorder_pinned", {"order": "not-a-list"})
        with pytest.raises(HubError, match="参数 text"):
            await hub.handle(client, "input", {"session": "", "text": 123})
        with pytest.raises(HubError, match="bogus"):
            await hub.handle(client, "hello", {"bogus": 1})
        with pytest.raises(HubError, match="缺少必填项"):
            await hub.handle(client, "panels.save", {})
        with pytest.raises(HubError, match="缺少必填项"):
            await hub.handle(client, "schedules.save", {})
    finally:
        await hub.aclose()


def test_js_h_helper_does_not_use_hash_id_syntax() -> None:
    """util.js 的 h() 只解析 tag.class，不解析 #id；防止生成非法 HTMLUnknownElement。"""
    pattern = re.compile(r"""\bh\(\s*["'][^"']*#""")
    offenders: list[str] = []
    for path in sorted(_JS_DIR.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        if pattern.search(text):
            offenders.append(path.name)
    assert offenders == [], f"h() 不支持 tag#id 语法，请改用 props.id：{offenders}"
