"""设计 0028 验证应用服务入口测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from xsgent.agent.verification import (
    CompletedExecution,
    VerificationContext,
    VerificationReport,
    VerificationRequestError,
    VerificationStatus,
    VerifyArgs,
    make_environment,
    make_report,
)
from xsgent.app.verification import (
    build_verification_context,
    collect_changed_files,
    format_verification_run,
    main,
    run_project_verification,
)


class _JsonAdapter:
    name = "ruff"
    level = "L1"

    def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]:
        del args, context
        return ["ruff", "check", "--output-format", "json", "."]

    def parse(
        self, completed: CompletedExecution, context: VerificationContext
    ) -> VerificationReport:
        items = json.loads(completed.stdout or "[]")
        from xsgent.agent.verification import Diagnostic

        diagnostics = tuple(
            Diagnostic(file=str(x.get("filename")), rule=str(x.get("code")), message="x")
            for x in items
        )
        status = VerificationStatus.FAILED if diagnostics else VerificationStatus.PASSED
        return make_report(
            self.name,
            context,
            completed,
            status=status,
            summary=f"ruff: {len(diagnostics)} 处诊断" if diagnostics else "ruff: clean",
            diagnostics=diagnostics,
        )


def _init_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=tmp_path, check=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
    return tmp_path


def test_collect_changed_files_tracks_modified_and_untracked(tmp_path: Path) -> None:
    """changed 范围收集相对 HEAD 的修改文件与未跟踪文件。"""
    repo = _init_repo(tmp_path)
    (repo / "src" / "a.py").write_text("value = 2\n", encoding="utf-8")
    (repo / "src" / "new.py").write_text("x = 1\n", encoding="utf-8")
    changed = collect_changed_files(repo)
    assert changed == ("src/a.py", "src/new.py")


def test_build_context_rejects_unknown_module(tmp_path: Path) -> None:
    """scope=module 时未知或缺失模块返回结构化错误。"""
    repo = _init_repo(tmp_path)
    with pytest.raises(VerificationRequestError) as missing:
        build_verification_context(
            repo, VerifyArgs(level="L1", scope="module", modules=())
        )
    assert missing.value.code == "missing_module"
    with pytest.raises(VerificationRequestError) as unknown:
        build_verification_context(
            repo, VerifyArgs(level="L1", scope="module", modules=("nope",))
        )
    assert unknown.value.code == "unknown_module"


def test_run_project_verification_passes_and_fails(tmp_path: Path) -> None:
    """应用服务按改动文件调用适配器，聚合事实区分 passed/failed 且保留证据。"""
    repo = _init_repo(tmp_path)
    (repo / "src" / "a.py").write_text("value = 2\n", encoding="utf-8")

    def ok_executor(argv: list[str], **kwargs: object) -> CompletedExecution:
        del kwargs
        return CompletedExecution(
            argv=tuple(argv),
            cwd=str(repo),
            exit_code=0,
            stdout="[]",
            stderr="",
            duration_ms=3,
            started_at="2026-12-27T01:00:00+08:00",
            environment=make_environment(str(repo), str(repo)),
        )

    run = run_project_verification(
        repo,
        VerifyArgs(level="L1", scope="changed"),
        executor=ok_executor,
        evidence_dir=repo / "evidence",
        adapters=[_JsonAdapter()],
    )
    assert run.ok is True
    assert run.facts["overall"] == "passed"
    assert run.reports[0].status is VerificationStatus.PASSED
    assert run.reports[0].execution.argv[:2] == ("ruff", "check")
    text = format_verification_run(run)
    assert "overall=passed" in text

    def fail_executor(argv: list[str], **kwargs: object) -> CompletedExecution:
        del kwargs
        return CompletedExecution(
            argv=tuple(argv),
            cwd=str(repo),
            exit_code=1,
            stdout=json.dumps([{"filename": "src/a.py", "code": "F401"}]),
            stderr="",
            duration_ms=3,
            started_at="2026-12-27T01:00:00+08:00",
            environment=make_environment(str(repo), str(repo)),
        )

    failed = run_project_verification(
        repo,
        VerifyArgs(level="L1", scope="changed"),
        executor=fail_executor,
        evidence_dir=repo / "evidence",
        adapters=[_JsonAdapter()],
    )
    assert failed.ok is False
    assert failed.facts["overall"] == "failed"
    assert failed.facts["failing_tools"] == ["ruff"]
    assert "evidence=" in format_verification_run(failed)


def test_main_rejects_background_and_unknown_module(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """脚本入口明确拒绝 background，并对未知模块返回退出码 2。"""
    repo = _init_repo(tmp_path)
    code = main(["--background", "--root", str(repo)])
    assert code == 2
    assert "后台执行" in capsys.readouterr().err

    code = main(["--module", "nope", "--root", str(repo)])
    assert code == 2
    assert "unknown_module" in capsys.readouterr().err


def test_main_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """--json 输出结构化报告（空改动范围时 ruff 跳过，overall=skipped）。"""
    repo = _init_repo(tmp_path)
    code = main(["--level", "L1", "--changed", "--json", "--root", str(repo)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["facts"]["overall"] == "skipped"
    assert payload["reports"][0]["tool"] == "ruff"
    assert payload["reports"][0]["status"] == "skipped"
