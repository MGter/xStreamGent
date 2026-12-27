"""设计 0022 P1–P3 离线契约测试：多语言适配器/LSP、Docker Compose 安全红线、CI 脱敏摘要、
声明式自定义适配器、Terraform plan-json、Kubernetes 只读白名单与 /diagnose /verify 入口。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.lsp.tools import (
    LANGUAGE_SERVERS,
    LspPositionArgs,
    LspTools,
    detect_lsp_servers,
    register_lsp_tools,
)
from xsgent.agent.toolchain.adapters import (
    build_adapter_argv,
    build_custom_adapter_argv,
    detect_adapters,
    load_custom_adapters,
    parse_check_output,
    parse_custom_adapters_table,
)
from xsgent.agent.toolchain.contract import DiagnosticIssue, TestFailureIssue
from xsgent.agent.toolchain.integrations import (
    parse_k8s_resource_json,
    parse_terraform_plan_json,
    redact_secrets,
    summarize_ci_failure_log,
    validate_k8s_readonly_request,
)
from xsgent.agent.tools import ToolContext, ToolError, ToolRegistry
from xsgent.app.commands import (
    COMMANDS,
    parse_diagnose_command_args,
    parse_verify_command_args,
)
from xsgent.extensions.api import PluginContext, PluginError
from xsgent.extensions.builtin import builtin_plugins
from xsgent.extensions.builtin.container import (
    ComposeUpArgs,
    ContainerPlugin,
    ContainerTools,
    parse_compose_ps_json,
    validate_compose_config,
)

# ---------------------------------------------------------------------------
# P1: 多语言适配器探测与离线解析
# ---------------------------------------------------------------------------


def test_p1_detect_multilang_adapters(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"devDependencies": {"eslint": "^9.0.0"}}), encoding="utf-8"
    )
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    (tmp_path / "go.mod").write_text("module example.com/app\n", encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    (tmp_path / ".clang-tidy").write_text("Checks: '*'\n", encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "CTestTestfile.cmake").write_text("# ctest\n", encoding="utf-8")

    diag_selected, unsupported = detect_adapters(tmp_path, include_tests=False)
    assert unsupported == []
    assert diag_selected == ["eslint", "tsc", "go_vet", "cargo_clippy", "clang_tidy"]

    verify_selected, _ = detect_adapters(tmp_path, include_tests=True)
    assert set(verify_selected) == {
        "eslint",
        "tsc",
        "go_vet",
        "go_test",
        "cargo_clippy",
        "cargo_test",
        "clang_tidy",
        "ctest",
    }


def test_p1_parse_eslint_json(tmp_path: Path) -> None:
    payload = json.dumps(
        [
            {
                "filePath": str(tmp_path / "src" / "app.ts"),
                "messages": [
                    {
                        "ruleId": "no-unused-vars",
                        "severity": 2,
                        "message": "'x' is assigned a value but never used.",
                        "line": 4,
                        "column": 7,
                        "fix": {"range": [0, 1], "text": ""},
                    }
                ],
            }
        ]
    )
    out = parse_check_output("eslint", payload, "", 1, tmp_path)
    assert out.parse_ok is True
    assert len(out.issues) == 1
    issue = out.issues[0]
    assert isinstance(issue, DiagnosticIssue)
    assert issue.source == "eslint"
    assert issue.file == "src/app.ts"
    assert issue.line == 4 and issue.column == 7
    assert issue.rule == "no-unused-vars"
    assert issue.fix_available is True


def test_p1_parse_tsc_and_inconsistent_exit(tmp_path: Path) -> None:
    stdout = "src/index.ts(12,5): error TS2322: Type 'string' is not assignable to type 'number'.\n"
    out = parse_check_output("tsc", stdout, "", 0, tmp_path)
    assert out.parse_ok is True
    assert out.inconsistent is True
    assert len(out.issues) == 1
    issue = out.issues[0]
    assert isinstance(issue, DiagnosticIssue)
    assert issue.file == "src/index.ts"
    assert issue.rule == "TS2322"


def test_p1_parse_go_vet_and_go_test_json(tmp_path: Path) -> None:
    vet_out = parse_check_output(
        "go_vet",
        "",
        "pkg/server.go:22:10: Printf format %d has arg s of wrong type string\n",
        1,
        tmp_path,
    )
    assert vet_out.parse_ok and len(vet_out.issues) == 1
    assert vet_out.issues[0].file == "pkg/server.go"

    events = "\n".join(
        [
            json.dumps({"Action": "run", "Package": "demo/pkg", "Test": "TestAdd"}),
            json.dumps(
                {
                    "Action": "output",
                    "Package": "demo/pkg",
                    "Test": "TestAdd",
                    "Output": "    math_test.go:15: expected 4 got 5\n",
                }
            ),
            json.dumps({"Action": "fail", "Package": "demo/pkg", "Test": "TestAdd"}),
        ]
    )
    test_out = parse_check_output("go_test", events, "", 1, tmp_path)
    assert test_out.parse_ok and len(test_out.issues) == 1
    issue = test_out.issues[0]
    assert isinstance(issue, TestFailureIssue)
    assert issue.test == "demo/pkg::TestAdd"
    assert issue.file == "math_test.go" and issue.line == 15


def test_p1_parse_cargo_clippy_and_cargo_test(tmp_path: Path) -> None:
    clippy_ndjson = json.dumps(
        {
            "reason": "compiler-message",
            "message": {
                "level": "warning",
                "message": "unused variable: `foo`",
                "code": {"code": "unused_variables"},
                "spans": [
                    {
                        "file_name": "src/main.rs",
                        "line_start": 8,
                        "column_start": 9,
                        "is_primary": True,
                    }
                ],
            },
        }
    )
    c_out = parse_check_output("cargo_clippy", clippy_ndjson, "", 0, tmp_path)
    assert c_out.parse_ok and len(c_out.issues) == 1
    assert c_out.issues[0].rule == "unused_variables"

    test_stdout = (
        "running 2 tests\ntest math::tests::works ... ok\ntest math::tests::fails ... FAILED\n"
    )
    t_out = parse_check_output("cargo_test", test_stdout, "", 101, tmp_path)
    assert t_out.parse_ok and len(t_out.issues) == 1
    assert isinstance(t_out.issues[0], TestFailureIssue)
    assert t_out.issues[0].test == "math::tests::fails"


def test_p1_parse_clang_tidy_and_ctest(tmp_path: Path) -> None:
    tidy_out = parse_check_output(
        "clang_tidy",
        "src/core.cpp:42:3: warning: use nullptr [modernize-use-nullptr]\n",
        "",
        0,
        tmp_path,
    )
    assert tidy_out.parse_ok and len(tidy_out.issues) == 1
    assert tidy_out.issues[0].rule == "modernize-use-nullptr"

    ctest_stdout = (
        "1/2 Test #1: unit_ok ....   Passed    0.01 sec\n"
        "2/2 Test #2: unit_bad ...***Failed    0.02 sec\n"
    )
    ct_out = parse_check_output("ctest", ctest_stdout, "", 8, tmp_path)
    assert ct_out.parse_ok and len(ct_out.issues) == 1
    assert isinstance(ct_out.issues[0], TestFailureIssue)
    assert ct_out.issues[0].test == "unit_bad"


def test_p1_build_adapter_argv_no_shell(tmp_path: Path) -> None:
    argv = build_adapter_argv("eslint", ["/usr/bin/eslint"], ["src/a.ts"])
    assert argv == ["/usr/bin/eslint", "--format", "json", "src/a.ts"]
    assert build_adapter_argv("tsc", ["tsc"]) == ["tsc", "--noEmit", "--pretty", "false"]
    assert build_adapter_argv("go_test", ["go"], ["./pkg/..."]) == [
        "go",
        "test",
        "-json",
        "./pkg/...",
    ]


# ---------------------------------------------------------------------------
# P1: 多语言 LSP 探测与注册
# ---------------------------------------------------------------------------


def test_p1_multilang_lsp_detection_and_zero_pollution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for spec in LANGUAGE_SERVERS:
        monkeypatch.setenv(spec.env_var, "off")
    statuses = detect_lsp_servers(tmp_path)
    assert len(statuses) == 5
    assert all(not s.available and s.install_hint for s in statuses)

    registry = ToolRegistry(tmp_path)
    assert register_lsp_tools(registry, root=tmp_path) is False
    assert registry.get("lsp_definition") is None

    # 仅启用 pyright-langserver 时应注册工具，且查询未安装的 go 文件给出安装提示
    monkeypatch.delenv("XSGENT_PYRIGHT_LANGSERVER", raising=False)
    monkeypatch.setattr(
        "xsgent.agent.lsp.tools.shutil.which",
        lambda name: "/usr/bin/pyright-langserver" if name == "pyright-langserver" else None,
    )
    assert register_lsp_tools(registry, root=tmp_path) is True
    assert registry.get("lsp_definition") is not None

    go_file = tmp_path / "main.go"
    go_file.write_text("package main\nfunc main() {}\n", encoding="utf-8")
    tools = LspTools(
        None,
        manager=None,  # type: ignore[arg-type]
        factories_by_language={
            "python": ("pyright-langserver", lambda _r: ["pyright-langserver", "--stdio"])
        },
    )
    ctx = ToolContext(root=tmp_path)
    with pytest.raises(ToolError, match="gopls"):
        import asyncio

        asyncio.run(tools.definition(LspPositionArgs(path="main.go", line=1, column=1), ctx))


# ---------------------------------------------------------------------------
# P2: Docker Compose 受控插件与安全红线
# ---------------------------------------------------------------------------


def test_p2_compose_security_redlines(tmp_path: Path) -> None:
    safe_cfg = {
        "services": {
            "app": {
                "image": "python:3.12",
                "volumes": [
                    {"type": "bind", "source": str(tmp_path / "src"), "target": "/app/src"},
                    {"type": "volume", "source": "pgdata", "target": "/data"},
                ],
            }
        }
    }
    assert validate_compose_config(safe_cfg, tmp_path) == []

    unsafe_cfg = {
        "services": {
            "evil": {
                "privileged": True,
                "network_mode": "host",
                "pid": "host",
                "ipc": "host",
                "cap_add": ["SYS_ADMIN"],
                "devices": ["/dev/sda:/dev/sda"],
                "volumes": [
                    "/var/run/docker.sock:/var/run/docker.sock",
                    "/etc/passwd:/host_passwd:ro",
                ],
            }
        }
    }
    violations = validate_compose_config(unsafe_cfg, tmp_path)
    joined = "\n".join(violations)
    assert "privileged" in joined
    assert "network_mode" in joined
    assert "pid" in joined
    assert "ipc" in joined
    assert "cap_add" in joined
    assert "devices" in joined
    assert "docker.sock" in joined
    assert "/etc/passwd" in joined


def test_p2_compose_ps_and_plugin_activation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ndjson = (
        '{"Service":"api","Name":"proj-api-1","State":"running","Health":"healthy",'
        '"Publishers":[{"PublishedPort":8000,"TargetPort":8000}]}\n'
        '{"Service":"db","Name":"proj-db-1","State":"exited","ExitCode":1}\n'
    )
    statuses = parse_compose_ps_json(ndjson)
    assert len(statuses) == 2
    assert statuses[0].service == "api" and statuses[0].ports == ["8000->8000"]
    assert statuses[1].exit_code == 1

    # 内置插件注册表包含 container
    assert any(p.name == "container" for p in builtin_plugins())

    plugin = ContainerPlugin()
    contrib = plugin.activate(
        PluginContext(
            name="container",
            options={"allowed_services": ["api"]},
            root=tmp_path,
            home=tmp_path,
            env={},
        )
    )
    tool_names = {t.name for t in contrib.tools}
    assert tool_names == {
        "compose_status",
        "compose_logs",
        "compose_up",
        "compose_down",
        "compose_exec",
    }

    with pytest.raises(PluginError):
        plugin.activate(
            PluginContext(
                name="container",
                options={"unknown_key": 1},
                root=tmp_path,
                home=tmp_path,
                env={},
            )
        )

    # compose_up 在生效配置不安全时拒绝执行
    async def fake_run(argv: list[str], cwd: Path, timeout: float) -> tuple[int, bytes, bytes]:
        del cwd, timeout
        if "config" in argv:
            bad = json.dumps({"services": {"api": {"privileged": True}}})
            return 0, bad.encode("utf-8"), b""
        raise AssertionError("unsafe compose_up should never reach `up`")

    monkeypatch.setattr(
        "xsgent.extensions.builtin.container.shutil.which", lambda _x: "/usr/bin/docker"
    )
    monkeypatch.setattr("xsgent.extensions.builtin.container.run_process", fake_run)
    tools = ContainerTools(allowed_services=("api",))
    import asyncio

    with pytest.raises(ToolError, match="安全校验"):
        asyncio.run(tools.up(ComposeUpArgs(services=["api"]), ToolContext(root=tmp_path)))


# ---------------------------------------------------------------------------
# P2: CI 失败归因脱敏摘要与内置 skill
# ---------------------------------------------------------------------------


def test_p2_ci_failure_summary_and_redaction() -> None:
    raw = (
        "\x1b[31m2026-12-26T10:00:00Z Run pytest -q\x1b[0m\n"
        "2026-12-26T10:00:01Z token=ghp_1234567890abcdefghij1234567890\n"
        "2026-12-26T10:00:02Z Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9\n"
        "2026-12-26T10:00:03Z FAILED tests/test_auth.py::test_login - AssertionError: 401 != 200\n"
    )
    redacted, count = redact_secrets(raw)
    assert count >= 2
    assert "ghp_1234567890" not in redacted
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted

    summary = summarize_ci_failure_log(
        raw, provider="github", run_id="9981", workflow="CI", failed_jobs=["test-py312"]
    )
    assert summary.redacted_count >= 2
    assert summary.conclusion == "failure"
    assert "pytest" in summary.suggested_checks
    assert any("test_auth.py" in line for line in summary.error_excerpts)

    skill_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "xsgent"
        / "extensions"
        / "builtin"
        / "skills"
        / "ci-failure-triage"
        / "SKILL.md"
    )
    assert skill_path.is_file()
    assert "name: ci-failure-triage" in skill_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# P3: 声明式自定义适配器、Terraform plan-json、K8s 只读白名单、/diagnose /verify
# ---------------------------------------------------------------------------


def test_p3_declarative_custom_adapters_json_sarif_regex(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="字符串数组"):
        parse_custom_adapters_table({"bad": {"argv": "my-linter --all"}})

    cfg_dir = tmp_path / ".xsgent"
    cfg_dir.mkdir()
    (cfg_dir / "config.toml").write_text(
        "[toolchain.adapters.my_sarif]\n"
        'argv = ["my-sec", "--sarif", "{files}"]\n'
        'kind = "lint"\n'
        'format = "sarif"\n'
        "[toolchain.adapters.my_regex]\n"
        'argv = ["my-check", "{files}"]\n'
        'format = "regex"\n'
        'pattern = "^(?P<file>[^:]+):(?P<line>\\\\d+): (?P<message>.+)$"\n',
        encoding="utf-8",
    )
    loaded = load_custom_adapters(tmp_path)
    assert set(loaded.keys()) == {"my_sarif", "my_regex"}
    assert build_custom_adapter_argv(loaded["my_sarif"], ["/bin/my-sec"], ["a.py", "b.py"]) == [
        "/bin/my-sec",
        "--sarif",
        "a.py",
        "b.py",
    ]

    sarif_json = json.dumps(
        {
            "version": "2.1.0",
            "runs": [
                {
                    "results": [
                        {
                            "ruleId": "SEC001",
                            "level": "error",
                            "message": {"text": "Hardcoded secret"},
                            "locations": [
                                {
                                    "physicalLocation": {
                                        "artifactLocation": {"uri": "src/cfg.py"},
                                        "region": {"startLine": 19, "startColumn": 4},
                                    }
                                }
                            ],
                        }
                    ]
                }
            ],
        }
    )
    s_out = parse_check_output(
        "my_sarif", sarif_json, "", 1, tmp_path, custom_spec=loaded["my_sarif"]
    )
    assert s_out.parse_ok and len(s_out.issues) == 1
    assert s_out.issues[0].rule == "SEC001" and s_out.issues[0].file == "src/cfg.py"

    r_out = parse_check_output(
        "my_regex", "src/a.py:7: bad naming\n", "", 1, tmp_path, custom_spec=loaded["my_regex"]
    )
    assert r_out.parse_ok and len(r_out.issues) == 1
    assert r_out.issues[0].line == 7


def test_p3_terraform_plan_summary_and_skill() -> None:
    plan_json = json.dumps(
        {
            "terraform_version": "1.9.5",
            "resource_changes": [
                {
                    "address": "aws_db_instance.main",
                    "type": "aws_db_instance",
                    "change": {"actions": ["delete", "create"]},
                },
                {
                    "address": "aws_s3_bucket.logs",
                    "type": "aws_s3_bucket",
                    "change": {"actions": ["delete"]},
                },
                {
                    "address": "aws_security_group.web",
                    "type": "aws_security_group",
                    "change": {"actions": ["update"]},
                },
                {
                    "address": "aws_cloudwatch_log_group.app",
                    "type": "aws_cloudwatch_log_group",
                    "change": {"actions": ["create"]},
                },
                {
                    "address": "aws_iam_role.unchanged",
                    "type": "aws_iam_role",
                    "change": {"actions": ["no-op"]},
                },
            ],
        }
    )
    summary = parse_terraform_plan_json(plan_json)
    assert summary.add == 1
    assert summary.change == 1
    assert summary.destroy == 1
    assert summary.replace == 1
    assert summary.no_op == 1
    assert len(summary.high_risk_changes) == 2
    assert summary.warnings

    skill_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "xsgent"
        / "extensions"
        / "builtin"
        / "skills"
        / "terraform-plan-review"
        / "SKILL.md"
    )
    assert skill_path.is_file()
    assert "name: terraform-plan-review" in skill_path.read_text(encoding="utf-8")


def test_p3_k8s_readonly_whitelist_and_parser() -> None:
    argv = validate_k8s_readonly_request(
        "get", "pods", namespace="staging", allowed_namespaces=["staging", "dev"]
    )
    assert argv == ["kubectl", "get", "pods", "-n", "staging", "-o", "json"]

    for forbidden in ("apply", "delete", "exec", "port-forward", "patch"):
        with pytest.raises(ValueError, match="拒绝操作"):
            validate_k8s_readonly_request(forbidden, "pods", namespace="staging")

    with pytest.raises(ValueError, match="Secret"):
        validate_k8s_readonly_request("get", "secrets", namespace="staging")

    with pytest.raises(ValueError, match="白名单"):
        validate_k8s_readonly_request(
            "get", "pods", namespace="prod", allowed_namespaces=["staging"]
        )

    k8s_list: dict[str, Any] = {
        "kind": "List",
        "items": [
            {
                "kind": "Pod",
                "metadata": {"name": "web-0", "namespace": "staging"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [
                        {
                            "ready": False,
                            "restartCount": 4,
                            "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                        }
                    ],
                },
            }
        ],
    }
    parsed = parse_k8s_resource_json(json.dumps(k8s_list))
    assert len(parsed) == 1
    assert parsed[0].name == "web-0"
    assert parsed[0].status == "CrashLoopBackOff"
    assert parsed[0].restarts == 4


def test_p3_slash_commands_diagnose_and_verify() -> None:
    assert "/diagnose" in COMMANDS
    assert "/verify" in COMMANDS

    all_flag, detail, adapters, targets = parse_diagnose_command_args(
        "--all --brief --adapter ruff -a pyright src/xsgent"
    )
    assert all_flag is True
    assert detail == "brief"
    assert adapters == ["ruff", "pyright"]
    assert targets == ["src/xsgent"]

    v_detail, checks, v_targets = parse_verify_command_args(
        "--full --check=pytest tests/test_lsp.py"
    )
    assert v_detail == "full"
    assert checks == ["pytest"]
    assert v_targets == ["tests/test_lsp.py"]
