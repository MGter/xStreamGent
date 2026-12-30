"""H2 项目上下文：AGENTS.md / XSGENT.md 发现与环境信息。"""

from __future__ import annotations

import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from xsgent import project_context
from xsgent.project_context import (
    environment_note,
    find_instruction_files,
    project_instructions_note,
)


def test_instruction_files_ordered_global_root_then_nested(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "AGENTS.md").write_text("global rules", "utf-8")
    repo = tmp_path / "repo"
    sub = repo / "pkg" / "mod"
    sub.mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "AGENTS.md").write_text("root rules", "utf-8")
    (repo / "pkg" / "XSGENT.md").write_text("pkg rules", "utf-8")
    (sub / "AGENTS.md").write_text("mod rules", "utf-8")
    (tmp_path / "AGENTS.md").write_text("outside repo: ignored", "utf-8")

    files = find_instruction_files(sub, home)
    assert [f.text for f in files] == ["global rules", "root rules", "pkg rules", "mod rules"]

    note = project_instructions_note(sub, home)
    assert note is not None and note.index("root rules") < note.index("mod rules")
    assert "outside repo" not in note


def test_instruction_files_without_git_only_use_workspace(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / "AGENTS.md").write_text("parent", "utf-8")
    (ws / "AGENTS.md").write_text("here", "utf-8")
    assert [f.text for f in find_instruction_files(ws, tmp_path / "nohome")] == ["here"]
    assert project_instructions_note(tmp_path / "nohome-ws", tmp_path / "nohome") is None


def test_instruction_files_are_truncated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(project_context, "MAX_INSTRUCTION_FILE_CHARS", 10)
    (tmp_path / "AGENTS.md").write_text("x" * 50, "utf-8")
    files = find_instruction_files(tmp_path, tmp_path / "nohome")
    assert files[0].truncated and len(files[0].text) == 10
    note = project_instructions_note(tmp_path, tmp_path / "nohome")
    assert note is not None and "[truncated]" in note


def test_environment_note_without_git(tmp_path: Path) -> None:
    note = environment_note(tmp_path, today=date(2026, 12, 21))
    assert "- Date: 2026-12-21 (Monday)" in note
    assert "- Local time at session start:" in note
    assert f"- Workspace root: {tmp_path.resolve()}" in note
    assert "- Git repository: no" in note


@pytest.mark.skipif(shutil.which("git") is None, reason="没有 git")
def test_environment_note_with_git(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git(
        "-c",
        "user.email=t@example.com",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "first commit",
    )
    (tmp_path / "new.txt").write_text("x", "utf-8")
    note = environment_note(tmp_path)
    assert "- Git repository: yes" in note
    assert "- Current branch: main" in note
    assert "?? new.txt" in note
    assert "first commit" in note


def test_fingerprint_cmake_and_python(tmp_path: Path) -> None:
    from xsgent.agent.fingerprint import detect_project

    (tmp_path / "CMakeLists.txt").write_text("project(x)\nenable_testing()\n", encoding="utf-8")
    (tmp_path / ".clang-format").write_text("BasedOnStyle: LLVM\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    text = "\n".join(detect_project(tmp_path).lines())
    assert "CMake (C/C++)" in text and "Python" in text
    assert "ctest --test-dir build" in text
    assert "clang-format -i" in text and "uv run ruff format" in text
    note = environment_note(tmp_path)
    assert "- Build:" in note


def test_fingerprint_empty(tmp_path: Path) -> None:
    from xsgent.agent.fingerprint import detect_project

    assert detect_project(tmp_path).lines() == []


def test_agents_md_bootstrap_note_only_when_missing(tmp_path: Path) -> None:
    from xsgent.project_context import agents_md_bootstrap_note

    repo = tmp_path / "repo"
    sub = repo / "pkg"
    sub.mkdir(parents=True)
    (repo / ".git").mkdir()
    note = agents_md_bootstrap_note(sub)
    assert note is not None and str(repo / "AGENTS.md") in note  # 写到仓库根
    (sub / "XSGENT.md").write_text("rules", "utf-8")
    assert agents_md_bootstrap_note(sub) is None


def test_bootstrap_note_skipped_outside_git_repo(tmp_path: Path) -> None:
    """在多个项目的上级目录（不是 git 仓库）启动时不要求创建 AGENTS.md，免得写错位置。"""
    from xsgent.project_context import agents_md_bootstrap_note

    (tmp_path / "proj" / ".git").mkdir(parents=True)
    assert agents_md_bootstrap_note(tmp_path) is None


def test_bootstrap_note_only_for_top_level_agent(tmp_path: Path) -> None:
    from xsgent.agent.prompt_assembly import project_note as _project_note

    (tmp_path / ".git").mkdir()
    top = _project_note(tmp_path, 0) or ""
    child = _project_note(tmp_path, 1) or ""
    assert "AGENTS.md first" in top
    assert "AGENTS.md first" not in child
