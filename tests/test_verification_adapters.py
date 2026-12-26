"""设计 0028 首批验证适配器解析与固定命令测试。"""

from __future__ import annotations

import json
from pathlib import Path

from xsgent.agent.verification import (
    CompletedExecution,
    VerificationContext,
    VerificationStatus,
    VerifyArgs,
    adapters_for_level,
    get_adapter,
    make_environment,
)
from xsgent.agent.verification.pyright_adapter import PyrightAdapter
from xsgent.agent.verification.pytest_adapter import JUNIT_FILENAME, PytestAdapter
from xsgent.agent.verification.ruff_adapter import RuffAdapter


def _ctx(
    root: Path,
    *,
    scope: str = "all",
    changed: tuple[str, ...] = (),
    modules: tuple[str, ...] = (),
    module_paths: dict[str, str] | None = None,
    artifact_dir: Path | None = None,
) -> VerificationContext:
    return VerificationContext(
        root=root,
        args=VerifyArgs(level="L3", scope=scope, modules=modules),
        changed_files=changed,
        module_paths=module_paths or {},
        artifact_dir=artifact_dir,
    )


def _completed(
    *,
    exit_code: int | None = 0,
    stdout: str = "",
    stderr: str = "",
    argv: tuple[str, ...] = ("tool",),
    cwd: str = ".",
) -> CompletedExecution:
    return CompletedExecution(
        argv=argv,
        cwd=cwd,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=10,
        started_at="2026-12-27T01:00:00+08:00",
        environment=make_environment(cwd, cwd),
    )


# ---------- ruff ----------


def test_ruff_adapter_parses_diagnostics(tmp_path: Path) -> None:
    """ruff JSON 诊断解析为结构化 Diagnostic；退出码 0 但有诊断仍为 failed。"""
    item = {
        "code": "F401",
        "filename": "src/a.py",
        "location": {"row": 3, "column": 8},
        "message": "`os` imported but unused",
        "fix": {"applicability": "safe"},
    }
    report = RuffAdapter().parse(
        _completed(exit_code=0, stdout=json.dumps([item])),
        _ctx(tmp_path),
    )
    assert report.status is VerificationStatus.FAILED
    assert report.diagnostics[0].file == "src/a.py"
    assert report.diagnostics[0].line == 3
    assert report.diagnostics[0].rule == "F401"
    assert report.diagnostics[0].fix


def test_ruff_adapter_clean_and_parse_failed(tmp_path: Path) -> None:
    """空诊断数组且退出码 0 为 passed；非法 JSON 为 parse_failed。"""
    clean = RuffAdapter().parse(_completed(exit_code=0, stdout="[]"), _ctx(tmp_path))
    assert clean.status is VerificationStatus.PASSED
    broken = RuffAdapter().parse(
        _completed(exit_code=1, stdout="not-json"),
        _ctx(tmp_path),
    )
    assert broken.status is VerificationStatus.PARSE_FAILED
    assert broken.raw_evidence_refs == ()


def test_ruff_argv_uses_fixed_json_output(tmp_path: Path) -> None:
    """ruff 固定 --output-format json，不把 shell 字符串交给执行层。"""
    argv = RuffAdapter().build_argv(VerifyArgs(level="L1", scope="all"), _ctx(tmp_path))
    assert "--output-format" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[-1] == "."
    assert isinstance(argv, list)


# ---------- pyright ----------


def test_pyright_adapter_parses_errors_and_warnings(tmp_path: Path) -> None:
    """pyright JSON：错误为 failed，仅警告且退出码 0 为 passed。"""
    payload = {
        "generalDiagnostics": [
            {
                "file": str(tmp_path / "pkg" / "a.py"),
                "severity": "error",
                "message": "Type mismatch",
                "rule": "reportGeneralTypeIssues",
                "range": {"start": {"line": 9, "character": 4}},
            },
            {
                "file": str(tmp_path / "pkg" / "a.py"),
                "severity": "warning",
                "message": "Unused",
                "rule": "reportUnusedImport",
                "range": {"start": {"line": 1, "character": 0}},
            },
        ]
    }
    failed = PyrightAdapter().parse(
        _completed(exit_code=1, stdout=json.dumps(payload)),
        _ctx(tmp_path),
    )
    assert failed.status is VerificationStatus.FAILED
    assert failed.diagnostics[0].file == "pkg/a.py"
    assert failed.diagnostics[0].line == 10
    assert failed.diagnostics[0].column == 5

    warn_only = {"generalDiagnostics": [payload["generalDiagnostics"][1]]}
    passed = PyrightAdapter().parse(
        _completed(exit_code=0, stdout=json.dumps(warn_only)),
        _ctx(tmp_path),
    )
    assert passed.status is VerificationStatus.PASSED
    assert "0 errors" in passed.summary


def test_pyright_adapter_parse_failed_and_argv(tmp_path: Path) -> None:
    """pyright 非 JSON 输出为 parse_failed；argv 固定 --outputjson。"""
    broken = PyrightAdapter().parse(_completed(exit_code=1, stdout="oops"), _ctx(tmp_path))
    assert broken.status is VerificationStatus.PARSE_FAILED
    argv = PyrightAdapter().build_argv(VerifyArgs(level="L2", scope="all"), _ctx(tmp_path))
    assert "--outputjson" in argv


# ---------- pytest ----------


def _write_junit(path: Path, body: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / JUNIT_FILENAME).write_text(body, encoding="utf-8")


def test_pytest_adapter_parses_failures_from_junit(tmp_path: Path) -> None:
    """pytest JUnit XML 失败用例解析为 Failure，并保留计数摘要。"""
    xml = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="3" failures="1" errors="0" skipped="1">
    <testcase classname="tests.test_a" name="test_ok"/>
    <testcase classname="tests.test_a" name="test_bad">
      <failure message="assert 1 == 2">AssertionError: 1 != 2</failure>
    </testcase>
    <testcase classname="tests.test_a" name="test_skip"><skipped/></testcase>
  </testsuite>
</testsuites>
"""
    _write_junit(tmp_path, xml)
    report = PytestAdapter().parse(
        _completed(exit_code=1),
        _ctx(tmp_path, artifact_dir=tmp_path),
    )
    assert report.status is VerificationStatus.FAILED
    assert len(report.failures) == 1
    assert report.failures[0].case == "tests.test_a::test_bad"
    assert "assert 1 == 2" in report.failures[0].message
    assert "3 tests" in report.summary
    assert "1 failed" in report.summary


def test_pytest_adapter_passes_and_handles_missing_xml(tmp_path: Path) -> None:
    """全通过 XML 为 passed；无 XML 时按退出码区分 skipped/parse_failed。"""
    ok_xml = """<testsuite tests="1" failures="0" errors="0" skipped="0">
      <testcase classname="tests.test_a" name="test_ok"/>
    </testsuite>"""
    _write_junit(tmp_path, ok_xml)
    passed = PytestAdapter().parse(
        _completed(exit_code=0), _ctx(tmp_path, artifact_dir=tmp_path)
    )
    assert passed.status is VerificationStatus.PASSED

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    skipped = PytestAdapter().parse(
        _completed(exit_code=5, stderr="no tests ran"),
        _ctx(empty_dir, artifact_dir=empty_dir),
    )
    assert skipped.status is VerificationStatus.SKIPPED

    broken = PytestAdapter().parse(
        _completed(exit_code=1, stderr="collection error"),
        _ctx(empty_dir, artifact_dir=empty_dir),
    )
    assert broken.status is VerificationStatus.PARSE_FAILED


def test_pytest_argv_uses_junitxml(tmp_path: Path) -> None:
    """pytest 适配器固定 --junitxml 参数并把目标交给 pytest 参数列表。"""
    (tmp_path / "tests").mkdir()
    argv = PytestAdapter().build_argv(
        VerifyArgs(level="L3", scope="all"), _ctx(tmp_path, artifact_dir=tmp_path)
    )
    assert any(arg.startswith("--junitxml=") for arg in argv)
    assert argv[-1] == "tests"


# ---------- registry ----------


def test_adapters_for_level_accumulates() -> None:
    """L1=ruff，L2=ruff+pyright，L3=ruff+pyright+pytest。"""
    assert [a.name for a in adapters_for_level("L1")] == ["ruff"]
    assert [a.name for a in adapters_for_level("L2")] == ["ruff", "pyright"]
    assert [a.name for a in adapters_for_level("L3")] == ["ruff", "pyright", "pytest"]
    assert get_adapter("PYTEST") is not None
    assert get_adapter("nope") is None
