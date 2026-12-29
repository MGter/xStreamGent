"""0036 SEC-1：统一子进程环境白名单策略与防泄漏回归测试。"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.process_environment import (
    build_launcher_env,
    build_target_env,
    is_secret_env_key,
)
from xsgent.agent.sandbox_windows_exec import _environment_block
from xsgent.agent.toolchain.runner import ExecSpec, SandboxedRunner, ToolContext
from xsgent.agent.verification.runner import run_subprocess


def test_secret_key_detection_and_positive_allowlist(tmp_path: Path) -> None:
    """敏感凭据与控制面变量必须被剔除，非敏感 TLS/CA 与 venv 变量必须保留。"""
    source_env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
        "REQUESTS_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
        "VIRTUAL_ENV": str(tmp_path / ".venv"),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "OPENAI_API_KEY": "sk-secret-openai",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "DEEPSEEK_API_KEY": "sk-deepseek-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "GITHUB_TOKEN": "ghp_secret_token",
        "XSGENT_WEB_TOKEN": "web-control-token",
        "CUSTOM_PRIVATE_SECRET": "custom-secret-val",
        "UNLISTED_RANDOM_VAR": "should-not-leak",
    }
    assert is_secret_env_key("OPENAI_API_KEY")
    assert is_secret_env_key("XSGENT_WEB_TOKEN")
    assert is_secret_env_key("CUSTOM_PRIVATE_SECRET")
    assert not is_secret_env_key("SSL_CERT_FILE")
    assert not is_secret_env_key("VIRTUAL_ENV")

    result = build_target_env(
        profile="model_exec",
        base_env=source_env,
        env_tmp_dir=tmp_path / "tmp",
        private_home=tmp_path / "home",
        strict_home=True,
    )
    env = result.env
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-certificates.crt"
    assert env["REQUESTS_CA_BUNDLE"] == "/etc/ssl/certs/ca-certificates.crt"
    assert env["VIRTUAL_ENV"] == str(tmp_path / ".venv")
    assert env["UV_CACHE_DIR"] == str(tmp_path / "uv-cache")

    for forbidden in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "GITHUB_TOKEN",
        "XSGENT_WEB_TOKEN",
        "CUSTOM_PRIVATE_SECRET",
        "UNLISTED_RANDOM_VAR",
    ):
        assert forbidden not in env

    # strict_home 必须隔离宿主 HOME，且 diagnostics 严禁包含任何敏感值
    assert env["HOME"] != str(Path.home())
    diag = str(result.diagnostics())
    for secret_val in (
        "sk-secret-openai",
        "sk-ant-secret",
        "sk-deepseek-secret",
        "aws-secret",
        "ghp_secret_token",
        "web-control-token",
        "custom-secret-val",
    ):
        assert secret_val not in diag


def test_nul_and_windows_case_folding_sanitization(tmp_path: Path) -> None:
    """含 NUL 字节的键/值必须被过滤，Windows 环境块必须按大小写无关去重排序。"""
    source_env = {
        "PATH": "/usr/bin",
        "LANG": "en_US.UTF-8\x00evil",
        "BAD\x00KEY": "val",
    }
    res = build_target_env(
        profile="model_exec",
        base_env=source_env,
        env_tmp_dir=tmp_path / "tmp",
    )
    assert "BAD\x00KEY" not in res.env
    assert "\x00" not in res.env.get("LANG", "")

    block = _environment_block({"Path": "C:\\A", "PATH": "C:\\B", "TEMP": "C:\\Tmp"})
    decoded = "".join(block).rstrip("\x00").split("\x00")
    keys_lower = [entry.split("=", 1)[0].lower() for entry in decoded if "=" in entry]
    assert len(keys_lower) == len(set(keys_lower))
    assert keys_lower == sorted(keys_lower)


def test_launcher_env_strips_secrets() -> None:
    """build_launcher_env 也必须过滤宿主机凭据。"""
    env = build_launcher_env(
        base_env={
            "PATH": "/usr/bin",
            "OPENAI_API_KEY": "sk-launcher-leak",
            "XSGENT_WEB_TOKEN": "tok-launcher-leak",
        }
    )
    assert "OPENAI_API_KEY" not in env
    assert "XSGENT_WEB_TOKEN" not in env
    assert "PATH" in env


@pytest.mark.asyncio
async def test_canary_secret_never_reaches_toolchain_or_verification_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实子进程金丝雀测试：toolchain 与 verification 均不得泄漏宿主 API key。"""
    canary = "canary_secret_value_0036"
    monkeypatch.setenv("XSGENT_CANARY_API_KEY", canary)
    monkeypatch.setenv("OPENAI_API_KEY", canary)

    probe_argv = [
        sys.executable,
        "-c",
        (
            "import os; print(os.environ.get('OPENAI_API_KEY', 'MISSING'), "
            "os.environ.get('XSGENT_CANARY_API_KEY', 'MISSING'))"
        ),
    ]
    runner = SandboxedRunner()
    tc_res = await runner.run(
        ExecSpec(name="canary", source="test", argv=probe_argv, timeout_seconds=10.0),
        ToolContext(root=tmp_path, confine=False),
    )
    assert tc_res.exit_code == 0
    assert canary not in tc_res.stdout
    assert "MISSING MISSING" in tc_res.stdout

    v_res = run_subprocess(probe_argv, cwd=str(tmp_path), timeout_seconds=10)
    assert v_res.exit_code == 0
    assert canary not in v_res.stdout
    assert "MISSING MISSING" in v_res.stdout


def test_model_execution_entrypoints_use_build_target_env_ast_guard() -> None:
    """AST 静态守卫：所有模型执行入口均须通过 build_target_env 构建子进程环境。"""
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "src/xsgent/agent/tools.py",
        repo_root / "src/xsgent/agent/toolchain/runner.py",
        repo_root / "src/xsgent/agent/verification/runner.py",
        repo_root / "src/xsgent/agent/sandbox_windows_exec.py",
        repo_root / "src/xsgent/agent/lsp/client.py",
        repo_root / "src/xsgent/agent/search_tools.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        called_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn: Any = node.func
                if isinstance(fn, ast.Name):
                    called_names.add(fn.id)
                elif isinstance(fn, ast.Attribute):
                    called_names.add(fn.attr)
        assert "build_target_env" in called_names, f"{path.name} 未调用 build_target_env"
