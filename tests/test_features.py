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


def test_device_skills_are_only_for_experts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """其他 agent 的 skill：进专家的候选、被专家选中才加载，不进主提示词，也不盖过自己的。"""
    codex = tmp_path / "codex-skills"
    extra = tmp_path / "library"
    _skill(codex, "review", "codex 版", body="codex 正文")
    _skill(codex, "ffmpeg", "别人的 ffmpeg")
    (extra / "notes").mkdir(parents=True)
    (extra / "notes" / "SKILL.md").write_text(
        "---\nname: notes\ndescription: >-\n  第一行\n  第二行\n"
        "metadata:\n  name: 嵌套\n---\n笔记正文\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(feat, "DEVICE_SKILL_DIRS", (str(codex),))
    feat.skills_state_path().parent.mkdir(parents=True, exist_ok=True)
    feat.skills_state_path().write_text(json.dumps({"extra_dirs": [str(extra)]}), encoding="utf-8")

    choices = {s.name: s for s in feat.skill_choices(tmp_path)}
    assert choices["review"].source == "device" and choices["ffmpeg"].source == "builtin"
    assert choices["notes"].description == "第一行 第二行"
    names = {s.name for s in feat.discover_skills(tmp_path)}
    assert {"cpp-build", "ffmpeg", "gdb"} <= names
    assert names.isdisjoint({"notes", "review"})

    feat.save_disabled_skills({"ffmpeg"})  # 保存停用列表不丢 extra_dirs
    assert "notes" in {s.name for s in feat.skill_choices(tmp_path)}
    loaded = feat.load_features(tmp_path)
    assert "`review`:" not in loaded.notes[0] and "review" not in [s.name for s in loaded.skills]
    loader = loaded.agent.skill_loader
    assert loader is not None
    assert "codex 正文" in (loader("review") or "") and "笔记正文" in (loader("notes") or "")
    assert loader("ffmpeg") is None  # 自己的被停用：不会改用别人的同名 skill
    assert loader("missing") is None


def test_builtin_experts_load_one_short_skill_each(tmp_path: Path) -> None:
    loaded = feat.load_features(tmp_path)
    loader = loaded.agent.skill_loader
    assert loader is not None
    assert "gdb -batch" in (loader("gdb") or "")
    assert "journalctl" in (loader("linux-triage") or "")
    assert len(feat.BUILTIN_EXPERTS) == 5
    for expert in feat.BUILTIN_EXPERTS:
        (name,) = expert.skills
        # verify-task 新版含架构守卫与 pass/fail/unverifiable 举证条款（设计 0026），上限放宽到 400
        assert 0 < len(loader(name) or "") <= 400
        assert f"`{name}`" not in loaded.notes[0]
    assert loaded.agent.experts["sys-triage"].tools == "all"
    assert loaded.agent.experts["cpp-expert"].tools == "all"
    assert loaded.agent.experts["explorer"].tools == "inspect"
    assert loaded.agent.experts["verifier"].tools == "inspect"


def test_verifier_expert_registry_excludes_write_tools(tmp_path: Path) -> None:
    """verifier 专家使用 inspect 工具集：注册表无写文件工具，仅保留只读工具与定向 run_command。"""
    from xsgent.agent.loop import Agent
    from xsgent.agent.tools import build_default_registry

    loaded = feat.load_features(tmp_path)
    verifier = loaded.agent.experts["verifier"]
    assert verifier.tools == "inspect"
    assert "不盲目重跑" in verifier.description
    registry = build_default_registry(tmp_path)
    filtered = Agent._filter_child_registry(
        Agent.__new__(Agent), registry, spec=verifier, allowed_mcp=None
    )
    names = {tool.name for tool in filtered.list_tools()}
    assert not ({"write_file", "edit_file", "multi_edit", "ssh_exec"} & names)
    assert {"read_file", "run_command", "grep", "list_dir"} <= names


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
    assert experts["av-expert"].skills == ("av-triage",)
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
    with pytest.raises(ValueError):
        feat.ExpertConfig(name="ok", timeout_seconds=0).to_spec()
    with pytest.raises(ValueError):
        feat.ExpertConfig(name="ok", timeout_seconds=9999).to_spec()
    assert feat.ExpertConfig(name="ok", timeout_seconds=300).to_spec().timeout_seconds == 300
