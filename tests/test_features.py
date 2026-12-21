"""skill、hooks、专家：扩展层存储与运行。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from xsgent.extensions import features as feat


def _skill(base: Path, name: str, description: str, body: str = "正文") -> None:
    target = base / name
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}\n", encoding="utf-8"
    )


def test_skill_discovery_priority_and_disable(tmp_path: Path) -> None:
    home = Path(feat.xsgent_home())
    _skill(home / "skills", "ffmpeg", "用户版")
    _skill(tmp_path / ".xsgent" / "skills", "proj", "项目 skill", body="项目正文")
    skills = {s.name: s for s in feat.discover_skills(tmp_path)}
    assert skills["ffmpeg"].source == "user" and skills["ffmpeg"].description == "用户版"
    assert "cpp-build" in skills and skills["cpp-build"].source == "builtin"
    assert skills["proj"].source == "project"

    feat.save_disabled_skills({"proj"})
    loaded = feat.load_features(tmp_path)
    names = [s.name for s in loaded.skills]
    assert "proj" not in names and "ffmpeg" in names
    assert loaded.notes and "skill(name)" in loaded.notes[0]
    assert loaded.agent.skill_loader is not None
    assert "正文" in (loaded.agent.skill_loader("ffmpeg") or "")


async def test_skill_tool(tmp_path: Path) -> None:
    from xsgent.agent.tools import build_default_registry

    loaded = feat.load_features(tmp_path)
    registry = build_default_registry(tmp_path).fork(extra=loaded.tools)
    text = await registry.execute("skill", json.dumps({"name": "ffmpeg"}))
    assert text.startswith("# Skill: ffmpeg")


def _hook(event: feat.HookEvent, script: str, matcher: str = "*") -> feat.HookConfig:
    return feat.HookConfig(
        name=event,
        event=event,
        matcher=matcher,
        command=f"{sys.executable} -c {json.dumps(script)}",
    )


async def test_shell_hooks(tmp_path: Path) -> None:
    block = (
        "import sys, json; d = json.load(sys.stdin); "
        "sys.stderr.write('不许删 ' + d['tool']); sys.exit(2 if 'rm' in d['arguments'] else 0)"
    )
    context = "import sys; print('今天是演示环境')"
    stop = "import sys, json; d = json.load(sys.stdin); sys.exit(2 if 'TODO' in d['answer'] else 0)"
    runner = feat.ShellHookRunner(
        [
            _hook("pre_tool", block, matcher="run_command"),
            _hook("user_prompt", context),
            _hook("stop", stop),
            feat.HookConfig(name="off", event="pre_tool", command="exit 2", enabled=False),
        ],
        cwd=tmp_path,
    )
    decision = await runner.pre_tool("s", "run_command", '{"command": "rm -rf /"}')
    assert decision.block and "不许删" in decision.text
    assert not (await runner.pre_tool("s", "run_command", '{"command": "ls"}')).block
    assert not (await runner.pre_tool("s", "read_file", '{"command": "rm"}')).block
    assert (await runner.user_prompt("s", "hi")).text == "今天是演示环境"
    assert (await runner.stop("s", "还有 TODO")).block
    assert not (await runner.stop("s", "完成")).block

    feat.save_hooks(runner.hooks)
    assert [h.event for h in feat.load_hooks()] == ["pre_tool", "user_prompt", "stop", "pre_tool"]


async def test_hook_timeout_is_ignored(tmp_path: Path) -> None:
    hook = _hook("pre_tool", "import time; time.sleep(5)")
    hook.timeout = 0.3
    runner = feat.ShellHookRunner([hook], cwd=tmp_path)
    assert not (await runner.pre_tool("s", "x", "{}")).block


def test_experts_store_roundtrip() -> None:
    experts = feat.load_experts()
    assert {"av-expert", "cpp-expert", "verifier"} <= set(experts)
    assert experts["av-expert"].skills == ("ffmpeg",)
    configs = [feat.ExpertConfig.from_spec(spec) for spec in experts.values()]
    configs = [c for c in configs if c.name != "explorer"]
    for config in configs:
        if config.name == "av-expert":
            config.model = "fast-model"
    configs.append(
        feat.ExpertConfig(name="dsp", title="DSP 专家", description="信号处理", tools="read_only")
    )
    feat.save_experts(configs)
    saved = json.loads(feat.experts_path().read_text(encoding="utf-8"))
    assert saved["removed_builtin"] == ["explorer"]
    assert {item["name"] for item in saved["experts"]} == {"av-expert", "dsp"}
    reloaded = feat.load_experts()
    assert "explorer" not in reloaded and reloaded["av-expert"].model == "fast-model"
    assert reloaded["dsp"].tools == "read_only" and not reloaded["dsp"].builtin
    with pytest.raises(ValueError):
        feat.ExpertConfig(name="Bad Name").to_spec()
