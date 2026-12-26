"""设计 0028 §7.2/§7.4：确定性 review_facts 与退回收敛评估测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from xsgent.agent.branch.review_facts import (
    collect_review_facts,
    evaluate_review_convergence,
    format_convergence_hint,
    format_review_facts,
)
from xsgent.agent.worktrees import WorktreeStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "src" / "xsgent" / "agent" / "branch").mkdir(parents=True)
    (repo / "src" / "xsgent" / "agent" / "branch" / "a.py").write_text(
        "value = 1\n", encoding="utf-8"
    )
    (repo / "src" / "xsgent" / "__init__.py").write_text(
        '__version__ = "1.0.0"\n', encoding="utf-8"
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (repo / "docs" / "designs").mkdir(parents=True)
    (repo / "docs" / "designs" / "0001-a.md").write_text("a\n", encoding="utf-8")
    (repo / "docs" / "harness").mkdir(parents=True)
    (repo / "docs" / "harness" / "module-map.toml").write_text(
        '[module.agent_branch]\n'
        'path = "src/xsgent/agent/branch"\n'
        'layer = "L1"\n'
        "shared_core = true\n"
        'guards = ["tests/test_layering.py"]\n'
        'verify = ["uv run pytest -q tests/test_layering.py"]\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_layering.py").write_text(
        "KNOWN_R4_DEBT = frozenset(\n"
        "    {\n"
        '        ("agent/a.py", "xsgent.agent.b", "_x"),\n'
        "    }\n"
        ")\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".xsgent/\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def test_collect_review_facts_and_constraints(tmp_path: Path) -> None:
    """worktree 事实包含 diff 规模、共享层命中、撞号、版本冲突与白名单增量。"""
    repo = _init_repo(tmp_path)
    store = WorktreeStore(repo)
    rec = store.create("wt-review", task_id="task-1", write_scopes=["src/xsgent/agent/branch"])
    wt = Path(rec.path)
    (wt / "src" / "xsgent" / "agent" / "branch" / "a.py").write_text(
        "value = 2\nvalue2 = 3\n", encoding="utf-8"
    )
    (wt / "docs" / "designs" / "0001-b.md").write_text("撞号文档\n", encoding="utf-8")
    (wt / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.1"\n', encoding="utf-8"
    )
    (wt / "tests" / "test_layering.py").write_text(
        "KNOWN_R4_DEBT = frozenset(\n"
        "    {\n"
        '        ("agent/a.py", "xsgent.agent.b", "_x"),\n'
        '        ("agent/new.py", "xsgent.agent.c", "_new"),\n'
        "    }\n"
        ")\n",
        encoding="utf-8",
    )
    store.finish(rec.id, "done")

    facts: dict[str, Any] = collect_review_facts(
        root=repo, worktree_store=store, worktree_id=rec.id
    )
    assert "src/xsgent/agent/branch/a.py" in facts["changed_files"]
    assert facts["diff_lines_total"] > 0
    assert facts["shared_layer_hits"] == ["agent_branch"]
    assert facts["design_number_conflicts"] == ["docs/designs/0001-b.md"]
    assert facts["version_conflict"] is True
    assert facts["debt_whitelist_added"] == ["agent/new.py::xsgent.agent.c::_new"]
    assert facts["behind_main_commits"] == 0
    assert facts["errors"] == []

    text = format_review_facts(facts)
    assert "shared_layer_hits: agent_branch" in text
    assert "version_conflict: True" in text
    assert "debt_whitelist_added: agent/new.py::xsgent.agent.c::_new" in text


def test_collect_review_facts_handles_missing_worktree(tmp_path: Path) -> None:
    """worktree 状态无法解析时记录字段级错误而不是抛异常。"""
    repo = _init_repo(tmp_path)
    store = WorktreeStore(repo)
    facts = collect_review_facts(root=repo, worktree_store=store, worktree_id="wt-missing")
    assert facts["errors"]
    assert facts["changed_files"] == []
    assert facts["applicable"] is None


def test_format_review_facts_truncates() -> None:
    """事实文本严格受字符上限约束。"""
    facts = {"changed_files": [f"src/f{i}.py" for i in range(200)], "diff_lines_total": 1}
    text = format_review_facts(facts, max_chars=300)
    assert len(text) <= 300


def test_evaluate_review_convergence() -> None:
    """连续同因退回与 diff 膨胀分别触发收敛，单个退回/已通过轮次不触发。"""
    same_reason = [
        {"approve": False, "reason_class": "missing_item", "diff_lines_total": 10},
        {"approve": False, "reason_class": "missing_item", "diff_lines_total": 15},
    ]
    conv = evaluate_review_convergence(same_reason)
    assert conv["trigger"] == "same_reason_repeat"
    assert conv["reason_class"] == "missing_item"
    assert conv["suggest_clean_restart"] is True

    bloat = [
        {"approve": False, "reason_class": "missing_item", "diff_lines_total": 10},
        {"approve": False, "reason_class": "scope_creep", "diff_lines_total": 30},
    ]
    conv = evaluate_review_convergence(bloat)
    assert conv["trigger"] == "diff_bloat"
    assert conv["prev_diff_lines"] == 10 and conv["curr_diff_lines"] == 30

    both = [
        {"approve": False, "reason_class": "scope_creep", "diff_lines_total": 10},
        {"approve": False, "reason_class": "scope_creep", "diff_lines_total": 40},
    ]
    assert evaluate_review_convergence(both)["trigger"] == "both"

    single = [{"approve": False, "reason_class": "missing_item", "diff_lines_total": 10}]
    assert evaluate_review_convergence(single)["trigger"] is None

    with_approval = [
        {"approve": False, "reason_class": "missing_item", "diff_lines_total": 10},
        {"approve": True, "reason_class": None, "diff_lines_total": 12},
    ]
    assert evaluate_review_convergence(with_approval)["trigger"] is None

    invalid = [
        {"approve": False, "reason_class": "missing_item", "diff_lines_total": 10},
        {"approve": False, "reason_class": "missing_item", "invalid": True, "diff_lines_total": 50},
    ]
    assert evaluate_review_convergence(invalid)["trigger"] is None


def test_format_convergence_hint() -> None:
    """收敛提示包含原因与 diff 变化；无触发返回空串。"""
    assert format_convergence_hint({"trigger": None}) == ""
    hint = format_convergence_hint(
        {
            "trigger": "both",
            "reason_class": "missing_item",
            "prev_diff_lines": 10,
            "curr_diff_lines": 40,
            "suggest_clean_restart": True,
        }
    )
    assert "收敛提示" in hint
    assert "missing_item" in hint
    assert "10" in hint and "40" in hint
    assert "重开干净分支" in hint
