"""Wave 2 审计视图统一、CLI bundle 导出、/stats 去重与阈值提醒、/audit 子命令及 Web API 测试。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import json
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
import uvicorn
from click.testing import CliRunner
from pydantic import SecretStr

from xsgent.agent.session import Session, SessionStore
from xsgent.app import commands
from xsgent.app.audit import (
    build_multi_session_audit,
    build_session_audit,
    format_audit_text,
    format_multi_text,
    render_audit_html,
    render_multi_html,
)
from xsgent.app.audit.exporter import export_multi_bundle
from xsgent.app.audit.rsi import compute_rsi_from_audits
from xsgent.app.commands import CommandContext, CompletionContext
from xsgent.app.pairing import create_pairing_ticket
from xsgent.app.turns import session_stats_text
from xsgent.cli import main as cli_main
from xsgent.config import Settings
from xsgent.llm import TokenUsage, UsageSample
from xsgent.web.hub import Hub
from xsgent.web.server import _listen, create_app

_TOKEN = "wave2-test-token-0123456789abcdef"


class _FakeRenderer:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.errors: list[str] = []

    def info(self, text: str, **_: Any) -> None:
        self.infos.append(text)

    def error(self, text: str, **_: Any) -> None:
        self.errors.append(text)

    def warning(self, text: str, **_: Any) -> None:
        self.infos.append(text)


def _seed_session(
    store: SessionStore,
    root: Path,
    *,
    day: str = "2026-12-20",
    version: str = "0.2.0",
    sha: str = "abc1234",
    edited: bool = True,
    with_tool_error: bool = False,
    title: str = "Wave2 测试会话",
) -> Session:
    session = store.create(root)
    session.title = title
    path = store.path_for(session.id)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    rows[0]["created_at"] = f"{day}T10:00:00+00:00"
    rows[0]["title"] = title
    rows[0]["xsgent_version"] = version
    rows[0]["harness_git_sha"] = sha
    rows[0]["model"] = "test-model"
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", "utf-8")
    events: list[dict[str, Any]] = [
        {"type": "turn/started", "turn_id": "t1", "at": f"{day}T10:00:00+00:00"},
        {
            "type": "message",
            "turn_id": "t1",
            "message": {"role": "user", "content": "请修复 bug 并运行测试 sk-SECRETWAVE2999999"},
        },
        {
            "type": "llm/call",
            "turn_id": "t1",
            "purpose": "main",
            "model": "test-model",
            "status": "ok",
            "duration_ms": 1200,
            "ttft_ms": 300,
            "finish_reason": "stop",
            "usage": {
                "prompt_tokens": 2000,
                "cached_tokens": 1200,
                "completion_tokens": 300,
                "total_tokens": 2300,
            },
        },
    ]
    if edited:
        events.append(
            {
                "type": "tool/executed",
                "turn_id": "t1",
                "tool": "edit_file",
                "status": "error" if with_tool_error else "ok",
                "reason_code": "EDIT_NOT_FOUND" if with_tool_error else "OK",
                "exec_ms": 150,
                "output_chars": 400,
                "target_paths": ["src/a.py"],
                "edit": {"added_lines": 5, "removed_lines": 2},
            }
        )
    events.append(
        {
            "type": "turn/completed",
            "turn_id": "t1",
            "status": "completed",
            "timing_ms": {"wall": 2000, "active": 2000, "approval_wait": 0},
        }
    )
    with path.open("a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    return store.load(session.id)


def _settings() -> Settings:
    return Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


def test_export_multi_bundle_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`export_multi_bundle` 与 CLI `--multi --format bundle` 真正导出包含 4 个文件的 zip 包。"""
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(home))
    store = SessionStore(home / "sessions")
    _seed_session(store, root)

    multi_doc = build_multi_session_audit(store, since_days=7.0, cwd=root)
    zip_path = tmp_path / "out.zip"
    res = export_multi_bundle(multi_doc, out_path=zip_path, since_tag="7d")
    assert res["format"] == "bundle"
    assert zip_path.is_file()

    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert names == {"audit-multi.json", "audit-multi.html", "audit-multi.md", "manifest.json"}
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["kind"] == "multi"
        for fname in ("audit-multi.json", "audit-multi.html", "audit-multi.md"):
            expected = hashlib.sha256(zf.read(fname)).hexdigest()
            assert manifest["sha256"][fname] == expected

    # 验证 CLI 默认文件名 audit-multi-{since_tag}.zip
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("xsgent.cli.SessionStore", lambda: store)
    runner = CliRunner()
    result = runner.invoke(
        cli_main, ["audit", "export", "--multi", "--since", "7d", "--format", "bundle"]
    )
    assert result.exit_code == 0, result.output
    default_zip = tmp_path / "audit-multi-7d.zip"
    assert default_zip.is_file()
    with zipfile.ZipFile(default_zip) as zf:
        assert "audit-multi.html" in zf.namelist()
        assert "manifest.json" in zf.namelist()


def test_charts_text_html_none_zero_and_partial_cost(tmp_path: Path) -> None:
    """修复健康分 None bug、保留 0 分、附注（部分未计价）、渲染 view_model 与 TOOL_ERROR 文案。"""
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "work"
    root.mkdir()
    sess = _seed_session(store, root, edited=True, with_tool_error=True)

    doc = build_session_audit(store, sess.id)
    # 注入完整 view_model 测试数据与部分未计价状态
    doc["tokens_and_cost"]["cost"] = {"currency": "USD", "total_cost": 1.2345}
    doc["tokens_and_cost"]["cost_coverage"] = {"complete": False}
    doc["tasks"]["summary"].update(
        {
            "total_tasks": 2,
            "successful_tasks": 1,
            "verified_successful_tasks": 1,
            "first_time_resolution_rate": {"value": 0.5},
            "cost_per_successful_task": {"value": 1.2345, "currency": "USD", "partial": True},
            "false_completion_rate": {"value": 0.0},
        }
    )
    doc["context_and_cache"]["attribution"].update(
        {
            "system_prompt_token_steps": 5000,
            "tools_schema_token_steps": 2500,
            "prefix_change_events": 1,
            "cold_start_tokens_attributed": 800,
            "cold_start_by_section": [{"section": "tools", "count": 1, "uncached_tokens": 800}],
        }
    )
    doc["failure_taxonomy"]["llm"]["by_http_status"] = {"500": 1}
    doc["failure_taxonomy"]["llm"]["param_fallback_count"] = 2
    doc["failure_taxonomy"]["llm"]["cancelled_calls"] = 1
    doc["failure_taxonomy"]["turns"]["unaccounted_ms_total"] = 300
    doc["failure_taxonomy"]["turns"]["context_assembly_ms_total"] = 120

    txt = format_audit_text(doc)
    assert "（部分未计价）" in txt
    assert "任务成果与成本效率" in txt
    assert "一次解决率 50.0%" in txt
    assert "虚报完成率 0.0%" in txt
    assert "损耗排行榜（Top 5）" in txt
    assert "上下文驻留与冷启动归因" in txt
    assert "失败分类学" in txt
    assert "HTTP 状态：500×1" in txt
    assert "unaccounted" in txt
    assert "context_assembly" in txt

    html_out = render_audit_html(doc)
    assert "（部分未计价）" in html_out
    assert "任务成果与成本效率" in html_out
    assert "损耗排行榜（Top 5）" in html_out
    assert "上下文驻留与冷启动归因" in html_out
    assert "失败分类学" in html_out

    # 跨会话：健康分为 None 显示 —，健康分为 0 显示 0（不被吞掉）
    multi = build_multi_session_audit(store, since_days=None, cwd=root)
    multi["overall"]["health_score_avg"] = None
    multi["by_archetype"] = {
        "none_arch": {"sessions": 1, "health_score_avg": None},
        "zero_arch": {"sessions": 1, "health_score_avg": 0},
    }
    multi["by_harness_version"] = {
        "0.2.0@abc1234": {"sessions": 1, "health_score_avg": 0.0},
    }
    multi["overall"]["costs_by_currency"] = {"USD": 0.5}
    multi["model_details"] = {"m1": {"cost": None, "calls": 1}}
    multi_txt = format_multi_text(multi)
    assert "健康 None" not in multi_txt
    assert "none_arch" in multi_txt and "健康 —" in multi_txt
    assert "zero_arch" in multi_txt and "健康 0" in multi_txt
    assert "健康 0.0" in multi_txt
    assert "（部分未计价）" in multi_txt

    multi_html = render_multi_html(multi)
    assert "（部分未计价）" in multi_html

    # RSI TOOL_ERROR 文案修复：工具 `edit_file` 而非 命令 `edit_file`
    rsi = compute_rsi_from_audits([doc])
    tool_items = [it for it in rsi["failure_registry"] if it["rule_id"] == "TOOL_ERROR"]
    assert tool_items
    assert "工具 `edit_file`" in tool_items[0]["summary"]
    assert "命令 `edit_file`" not in tool_items[0]["summary"]


def test_stats_dedup_thresholds_and_multi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`/stats` 去重、80%/90% 阈值告警以及 `/stats multi` 跨会话摘要。"""
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "work"
    root.mkdir()
    sess = _seed_session(store, root, edited=True, with_tool_error=True)
    settings = _settings()

    # 普通 /stats：上下文构成只出现一次，且包含审计增量摘要
    out = session_stats_text(settings, sess, root, provider=None, extensions=None)
    assert out.count("上下文构成（估算 tokens）") == 1
    assert "审计增量摘要" in out
    assert "高频出错工具：edit_file×1" in out

    # 80% 阈值提醒
    monkeypatch.setattr(
        "xsgent.model_catalog.effective_context_budget", lambda *_a, **_kw: (100_000, "test")
    )
    sess.usage = TokenUsage(prompt_tokens=85_000, cached_tokens=0, completion_tokens=100)
    sess.usage_history = [
        UsageSample(
            prompt_tokens=85_000,
            completion_tokens=100,
            total_tokens=85_100,
            cached_tokens=0,
            duration_ms=500,
        )
    ]
    out_80 = session_stats_text(settings, sess, root, provider=None, extensions=None)
    assert "≥ 80%" in out_80 and "≥ 90%" not in out_80

    # 90% 高危提醒
    sess.usage = TokenUsage(prompt_tokens=92_000, cached_tokens=0, completion_tokens=100)
    sess.usage_history = [
        UsageSample(
            prompt_tokens=92_000,
            completion_tokens=100,
            total_tokens=92_100,
            cached_tokens=0,
            duration_ms=500,
        )
    ]
    out_90 = session_stats_text(settings, sess, root, provider=None, extensions=None)
    assert "≥ 90%" in out_90 and "高危告警" in out_90

    # /stats multi 与 /stats --multi
    for arg in ("multi", "--multi"):
        out_m = session_stats_text(
            settings, sess, root, provider=None, extensions=None, argument=arg
        )
        assert "跨会话审计总览" in out_m


async def test_audit_slash_subcommands_and_completions(tmp_path: Path) -> None:
    """`/audit` 补齐 multi / compare / review / to-eval 与参数补全。"""
    store = SessionStore(tmp_path / "sessions")
    root = tmp_path / "work"
    root.mkdir()
    _seed_session(store, root, day="2026-12-01", edited=True)
    sess = _seed_session(store, root, day="2026-12-20", edited=True)

    renderer = _FakeRenderer()
    ctx = CommandContext(
        settings=_settings(),
        session=sess,
        store=store,
        root=root,
        renderer=cast(Any, renderer),
    )

    # 补全候选
    cctx = CompletionContext(settings=_settings(), session=sess, store=store, root=root)
    assert {"multi", "compare", "review", "to-eval"}.issubset(
        set(commands.candidates("/audit ", cctx))
    )
    assert "--since" in commands.candidates("/audit multi --", cctx)
    assert "--split-date" in commands.candidates("/audit compare --", cctx)
    assert "--approve" in commands.candidates("/audit review --", cctx)
    assert "--dry-run" in commands.candidates("/audit to-eval --", cctx)
    assert "--check-cmd" in commands.candidates("/audit to-eval --", cctx)

    # multi
    await commands._handle_audit(ctx, "multi --since all --by-model")
    assert "跨会话审计总览" in renderer.infos[-1]

    # compare
    await commands._handle_audit(ctx, "compare --split-date 2026-12-15")
    assert "2026-12-15" in renderer.infos[-1] or "Before" in renderer.infos[-1]

    # review
    await commands._handle_audit(
        ctx, 'review --flag "需要补测试" --tag wave2 --linked-commit deadbeef'
    )
    assert "已记录审核结论" in renderer.infos[-1]
    await commands._handle_audit(ctx, "review --show")
    shown = json.loads(renderer.infos[-1])
    assert shown["status"] == "flagged"
    assert shown["entries"][-1]["linked_commit"] == "deadbeef"

    # to-eval --dry-run 不落盘；ctx.root 存在 evals/tasks 时优先写入该目录并透传 --check-cmd
    (root / "evals" / "tasks").mkdir(parents=True)
    await commands._handle_audit(ctx, "to-eval --name wave2-case --dry-run")
    assert "预审（未写盘）" in renderer.infos[-1]
    assert not (root / "evals" / "tasks" / "wave2-case").exists()

    # to-eval 实际写盘（含 --check-cmd）
    await commands._handle_audit(ctx, 'to-eval --name wave2-case --check-cmd "pytest -q"')
    assert "已生成" in renderer.infos[-1]
    check_py = root / "evals" / "tasks" / "wave2-case" / "check.py"
    assert (root / "evals" / "tasks" / "wave2-case" / "task.toml").is_file()
    assert check_py.is_file() and "pytest -q" in check_py.read_text(encoding="utf-8")


class _WebSite:
    def __init__(self, hub: Hub, port: int, root: Path, cookie: str) -> None:
        self.hub = hub
        self.port = port
        self.root = root
        self.cookie = cookie

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _req(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        signed_in: bool = True,
        same_origin: bool = False,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs: dict[str, str] = {"cookie": self.cookie} if signed_in else {}
        if same_origin:
            hdrs["origin"] = self.origin
        if headers:
            hdrs.update(headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    async def http(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, str], bytes]:
        return await asyncio.to_thread(self._req, *args, **kwargs)


@pytest.fixture
async def web_site(tmp_path: Path) -> AsyncIterator[_WebSite]:
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    hub = Hub(settings=_settings(), root=root, store=store)
    listener = _listen("127.0.0.1", 0)
    config = uvicorn.Config(
        create_app(hub, _TOKEN), log_level="warning", ws="websockets-sansio", access_log=False
    )
    server = uvicorn.Server(config)
    server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve(sockets=[listener]))
    while not server.started:
        await asyncio.sleep(0.01)
    port = listener.getsockname()[1]
    site = _WebSite(hub, port, root, "")
    status, hdrs, _ = await site.http(
        "GET", f"/?ticket={create_pairing_ticket(_TOKEN)}", signed_in=False
    )
    assert status == 303
    site.cookie = hdrs["set-cookie"].split(";")[0]
    try:
        yield site
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)


async def test_web_audit_historical_review_and_to_eval(
    web_site: _WebSite, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Web 审计 API：历史会话下钻、路径穿越拒绝、multi 字段、review 与 to-eval。"""
    hist = _seed_session(web_site.hub.store, web_site.root, title="历史会话", edited=True)

    # 1. /api/audit/data 可查看任意未在 hub.views 打开的历史会话并返回 view_model
    st, _, body = await web_site.http("GET", f"/api/audit/data?session_id={hist.id}")
    assert st == 200
    data = json.loads(body.decode("utf-8"))
    assert data["session"]["id"] == hist.id
    assert "view_model" in data and "tasks_summary" in data["view_model"]
    assert "sk-SECRETWAVE2999999" not in body.decode("utf-8")

    # 路径穿越 / 非法 session_id 拒绝
    st, _, _ = await web_site.http("GET", "/api/audit/data?session_id=../../etc/passwd")
    assert st == 400
    st, _, _ = await web_site.http("GET", "/api/audit/data?session_id=nonexistent_session_xyz")
    assert st == 404

    # 2. /api/audit/multi 返回 view_model 且会话列表带 session_id
    st, _, body = await web_site.http("GET", "/api/audit/multi?since=all")
    assert st == 200
    multi = json.loads(body.decode("utf-8"))
    assert "view_model" in multi and "cards" in multi["view_model"]
    assert multi["sessions"] and multi["sessions"][0]["session_id"] == hist.id

    # 3. POST /api/audit/review 登录态 + 同源 + 写留痕
    payload = json.dumps(
        {
            "session_id": hist.id,
            "verdict": "approved",
            "note": "看起来不错",
            "tags": ["web", "wave2"],
            "linked_commit": "abc1234",
            "linked_eval_task": "task-1",
        }
    ).encode("utf-8")
    st, _, _ = await web_site.http(
        "POST", "/api/audit/review", body=payload, signed_in=False, same_origin=True
    )
    assert st == 401
    st, _, body = await web_site.http(
        "POST",
        "/api/audit/review",
        body=payload,
        same_origin=True,
        headers={"content-type": "application/json"},
    )
    assert st == 200
    rev = json.loads(body.decode("utf-8"))
    assert rev["review"]["status"] == "approved"
    assert rev["review"]["entries"][-1]["linked_eval_task"] == "task-1"

    # 4. POST /api/audit/to-eval（验证 dry_run、hub.root out_root 与 check_command）
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    (web_site.root / "evals" / "tasks").mkdir(parents=True)
    ev_dry = json.dumps(
        {"session_id": hist.id, "name": "web-ev", "turn_id": "t1", "dry_run": True}
    ).encode("utf-8")
    st, _, _ = await web_site.http(
        "POST", "/api/audit/to-eval", body=ev_dry, signed_in=False, same_origin=True
    )
    assert st == 401
    st, _, body = await web_site.http(
        "POST",
        "/api/audit/to-eval",
        body=ev_dry,
        same_origin=True,
        headers={"content-type": "application/json"},
    )
    assert st == 200
    res_dry = json.loads(body.decode("utf-8"))
    assert res_dry["dry_run"] is True and res_dry["written"] is False
    assert res_dry["redaction"]["profile"] == "strict"
    assert Path(res_dry["task_dir"]) == web_site.root / "evals" / "tasks" / "web-ev"

    ev_write = json.dumps(
        {
            "session_id": hist.id,
            "name": "web-ev",
            "turn_id": "t1",
            "dry_run": False,
            "check_command": "pytest tests/test_smoke.py",
        }
    ).encode("utf-8")
    st, _, body = await web_site.http(
        "POST",
        "/api/audit/to-eval",
        body=ev_write,
        same_origin=True,
        headers={"content-type": "application/json"},
    )
    assert st == 200
    res_write = json.loads(body.decode("utf-8"))
    assert res_write["written"] is True
    task_dir = web_site.root / "evals" / "tasks" / "web-ev"
    assert (task_dir / "task.toml").is_file()
    assert not (other_cwd / "evals" / "tasks" / "web-ev").exists()
    assert "pytest tests/test_smoke.py" in (task_dir / "check.py").read_text(encoding="utf-8")
