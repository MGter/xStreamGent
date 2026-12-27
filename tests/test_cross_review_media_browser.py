"""交叉审阅、图像媒体策略与无头浏览器 MCP 插件测试。"""

from __future__ import annotations

from pathlib import Path

from xsgent.agent.branch.cross_review import (
    ReviewerSpec,
    build_blind_review_prompt,
    parse_reviewer_findings,
    run_cross_review,
)
from xsgent.config import Settings, load_settings
from xsgent.extensions.api import PluginContext
from xsgent.extensions.builtin import builtin_plugins
from xsgent.extensions.builtin.browser import READONLY_BROWSER_TOOLS, BrowserPlugin
from xsgent.media_policy import MediaSettings, evaluate_image_batch, prepare_image_bytes


async def test_cross_review_consensus_blocks_and_single_finding_needs_arbitration() -> None:
    specs = [
        ReviewerSpec(name="claude-sec", model="claude", perspective="security"),
        ReviewerSpec(name="deepseek-cor", model="deepseek", perspective="correctness"),
    ]

    async def invoke(spec: ReviewerSpec, prompt: str) -> str:
        assert "任务目标" in prompt
        assert "Git Diff" in prompt
        if spec.name == "claude-sec":
            return (
                '[{"severity":"high","file":"src/auth.py","line":42,'
                '"category":"auth","claim":"missing token check","evidence":"line 42"},'
                '{"severity":"medium","file":"src/ui.py","line":10,'
                '"category":"ux","claim":"missing empty state","evidence":"line 10"}]'
            )
        return (
            "```json\n"
            '[{"severity":"high","file":"src/auth.py","line":44,'
            '"category":"auth","claim":"unauthenticated route","evidence":"line 44"}]\n'
            "```"
        )

    report = await run_cross_review(
        goal="加固登录路由",
        diff_text="+ def handler(): pass",
        verification_summary="ruff: 0 issues; pytest: 10 passed",
        specs=specs,
        invoke_reviewer=invoke,
    )
    assert report.verdict == "block"
    assert report.blocking_count == 1
    assert report.arbitration_count == 1
    assert len(report.findings) == 2
    consensus_item = report.findings[0]
    assert consensus_item.consensus is True
    assert set(consensus_item.reviewers) == {"claude-sec", "deepseek-cor"}


async def test_cross_review_fail_closed_on_malformed_output() -> None:
    specs = [
        ReviewerSpec(name="rev-a", perspective="correctness"),
        ReviewerSpec(name="rev-b", perspective="security"),
    ]

    async def invoke(spec: ReviewerSpec, prompt: str) -> str:
        del prompt
        return "[]" if spec.name == "rev-a" else "not valid json at all"

    report = await run_cross_review(
        goal="测试畸形输出",
        diff_text="+ x = 1",
        verification_summary="",
        specs=specs,
        invoke_reviewer=invoke,
    )
    assert report.verdict == "needs_arbitration"
    assert len(report.parse_errors) == 1
    assert "rev-b" in report.parse_errors[0]


def test_blind_review_prompt_and_parser() -> None:
    prompt = build_blind_review_prompt("修复缓存", "+ cache = {}", "pytest passed")
    assert "修复缓存" in prompt
    findings, err = parse_reviewer_findings("r1", "[]")
    assert err is None
    assert findings == []


def test_media_settings_validation_and_config_loading(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'api_key = "test-key"\n\n'
        "[media]\n"
        "max_dimension = 1024\n"
        "quality = 75\n"
        'format = "jpeg"\n'
        "max_images_per_turn = 3\n"
        'non_vision_policy = "describe"\n',
        encoding="utf-8",
    )
    settings = load_settings(path=cfg, env={})
    assert isinstance(settings, Settings)
    assert settings.media.max_dimension == 1024
    assert settings.media.quality == 75
    assert settings.media.format == "jpeg"
    assert settings.media.max_images_per_turn == 3
    assert settings.media.non_vision_policy == "describe"

    # 校验批次配额与非视觉降级
    ok = evaluate_image_batch([1000, 2000], settings.media, model_supports_vision=True)
    assert ok.allowed and ok.action == "send"

    too_many = evaluate_image_batch([100] * 4, settings.media, model_supports_vision=True)
    assert not too_many.allowed and too_many.action == "reject"

    desc = evaluate_image_batch([1000], settings.media, model_supports_vision=False)
    assert desc.allowed and desc.action == "describe"

    raw = b"fake-bytes"
    out_bytes, _ = prepare_image_bytes(raw, MediaSettings(format="original"))
    assert out_bytes == raw


def test_browser_plugin_registered_and_read_only_policies(tmp_path: Path) -> None:
    names = [p.name for p in builtin_plugins()]
    assert "browser" in names

    plugin = BrowserPlugin()
    ctx = PluginContext(
        name="browser",
        root=tmp_path,
        home=tmp_path / "home",
        env={},
        options={"headless": True, "browser": "chromium"},
    )
    contrib = plugin.activate(ctx)
    assert len(contrib.mcp_servers) == 1
    spec = contrib.mcp_servers[0]
    assert spec.name == "playwright"
    assert spec.command == "npx"
    assert "--headless" in spec.args
    for tool_name in READONLY_BROWSER_TOOLS:
        assert tool_name in spec.read_only_tools
        assert tool_name in spec.trusted_tools
    assert "browser_click" not in spec.trusted_tools
