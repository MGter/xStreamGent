"""0046 U5-C：Click CLI 交互菜单与非交互更新子命令测试。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from click.testing import CliRunner

from xsgent import update_cli
from xsgent.app.update import EXIT_BUSY, EXIT_OK, EXIT_UPDATE_AVAILABLE, EXIT_VERIFY_FAILED
from xsgent.app.update_client import (
    EXIT_INTERRUPTED,
    EXIT_UNKNOWN,
    OutcomeVerdict,
    UpdateClientError,
    validate_loopback_url,
)
from xsgent.cli import main as cli_main


class _FakeRpcClient:
    def __init__(self, responses: dict[str, Any], url: str = "http://127.0.0.1:5080") -> None:
        self.endpoint = validate_loopback_url(url)
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def call(
        self,
        op: str,
        args: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        is_mutation: bool = False,
    ) -> dict[str, Any]:
        del timeout, is_mutation
        self.calls.append((op, dict(args or {})))
        val = self.responses.get(op)
        if isinstance(val, Exception):
            raise val
        if callable(val):
            res: Any = val(args or {})
            return dict(res)
        return dict(val or {})

    async def close(self) -> None:
        self.closed = True


def _base_status(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "install": {
            "installMode": "managed",
            "updateSupported": True,
            "version": "0.32.1",
            "managedRoot": "/tmp/managed",
            "currentDir": "/tmp/managed/versions/0.32.1-aaa",
            "executable": "/tmp/managed/versions/0.32.1-aaa/.venv/bin/python",
            "channel": "stable",
            "reason": "",
        },
        "state": "idle",
        "stateRevision": 4,
        "operationId": "",
        "pendingAction": "",
        "cancelRequested": False,
        "supportsCancelIntent": True,
        "candidate": None,
        "lastError": None,
        "maintenance": {"active": False},
        "hasPrevious": True,
        "rollbackSafe": True,
        "currentChannel": "stable",
        "currentCommit": "1" * 40,
        "installedVersions": [
            {
                "dir": "0.32.1-aaa",
                "version": "0.32.1",
                "channel": "stable",
                "isCurrent": True,
                "switchSafe": True,
            },
            {
                "dir": "0.32.0-bbb",
                "version": "0.32.0",
                "channel": "stable",
                "isCurrent": False,
                "switchSafe": True,
            },
            {
                "dir": "0.31.0-ccc",
                "version": "0.31.0",
                "channel": "dev",
                "isCurrent": False,
                "switchSafe": False,
            },
        ],
        "canMutate": True,
        "mutationBlockedReason": "",
    }
    data.update(overrides)
    return data


def _patch_client(
    monkeypatch: pytest.MonkeyPatch,
    responses: dict[str, Any],
    *,
    interactive: bool = False,
) -> _FakeRpcClient:
    fake = _FakeRpcClient(responses)

    async def _fake_discover(**kwargs: Any) -> tuple[_FakeRpcClient, dict[str, Any]]:
        del kwargs
        st = responses.get("update.status", _base_status())
        return fake, dict(st)

    monkeypatch.setattr(update_cli, "discover_and_connect", _fake_discover)
    monkeypatch.setattr(update_cli, "_is_interactive_tty", lambda: interactive)
    monkeypatch.setattr(update_cli, "check_cli_protocol_capability", lambda: (True, ""))
    return fake


def test_non_tty_update_defaults_to_status_and_offline_degrades_c01(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _offline(**kwargs: Any) -> Any:
        del kwargs
        raise UpdateClientError("Web 未运行", code="offline", exit_code=1)

    monkeypatch.setattr(update_cli, "discover_and_connect", _offline)
    monkeypatch.setattr(update_cli, "_is_interactive_tty", lambda: False)

    runner = CliRunner()
    res = runner.invoke(cli_main, ["update", "status", "--json"])
    assert res.exit_code == 0
    payload = json.loads(res.output)
    assert payload["webOnline"] is False
    assert payload["readOnlyOffline"] is True
    assert "xsgent web --no-open" in payload["startHints"]

    # 无子命令非 TTY 等价 status，不阻塞 stdin
    res2 = runner.invoke(cli_main, ["update"])
    assert res2.exit_code == 0
    assert "xsgent web --no-open" in res2.output


def test_check_exit_codes_10_0_and_21_c01_c02(monkeypatch: pytest.MonkeyPatch) -> None:
    # 有更新 -> 10
    _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(),
            "update.check": {
                "updateAvailable": True,
                "releaseFound": True,
                "stateRevision": 5,
                "candidate": {"version": "0.33.0", "tag": "v0.33.0", "commit": "a" * 40},
            },
        },
    )
    runner = CliRunner()
    res = runner.invoke(cli_main, ["update", "check", "--channel", "stable", "--json"])
    assert res.exit_code == EXIT_UPDATE_AVAILABLE
    assert json.loads(res.output)["updateAvailable"] is True

    # 无正式 Release -> 0
    _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(),
            "update.check": {
                "updateAvailable": False,
                "releaseFound": False,
                "install": {"version": "0.32.1"},
            },
        },
    )
    res2 = runner.invoke(cli_main, ["update", "check"])
    assert res2.exit_code == EXIT_OK
    assert "尚未找到" in res2.output

    # 验签失败 -> 21
    _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(),
            "update.check": UpdateClientError(
                "签名无效", code="verify_failed", exit_code=EXIT_VERIFY_FAILED
            ),
        },
    )
    res3 = runner.invoke(cli_main, ["update", "check", "--json"])
    assert res3.exit_code == EXIT_VERIFY_FAILED
    assert json.loads(res3.output)["code"] == "verify_failed"


def test_no_systemd_explicitly_refused_d06(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _patch_client(monkeypatch, {"update.status": _base_status()})
    runner = CliRunner()

    res1 = runner.invoke(cli_main, ["update", "install", "--no-systemd", "--yes", "--json"])
    assert res1.exit_code == 2
    assert json.loads(res1.output)["code"] == "unsupported_option"

    res2 = runner.invoke(cli_main, ["update", "rollback", "--no-systemd", "--yes", "--json"])
    assert res2.exit_code == 2
    assert json.loads(res2.output)["code"] == "unsupported_option"
    assert fake.calls == []


def test_source_channel_requires_explicit_opt_in_and_sha_match_c03(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha_ok = "a" * 40
    sha_other = "b" * 40
    fake = _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(),
            "update.dev_check": {
                "stateRevision": 6,
                "currentCommit": "c" * 40,
                "devCandidate": {"branch": "master", "sha": sha_ok, "verified": False},
            },
            "update.dev_install": lambda args: {
                "operationId": args["operationId"],
                "state": "preparing",
            },
        },
    )
    runner = CliRunner()

    # --yes 不能隐式替代 --allow-unverified-dev
    r_no_opt = runner.invoke(
        cli_main, ["update", "install", "--channel", "source", "--yes", "--json"]
    )
    assert r_no_opt.exit_code == 2
    assert json.loads(r_no_opt.output)["code"] == "risk_opt_in_required"

    # --sha 不匹配服务端候选 -> 拒绝提交
    r_bad_sha = runner.invoke(
        cli_main,
        [
            "update",
            "install",
            "--channel",
            "source",
            "--sha",
            sha_other,
            "--yes",
            "--allow-unverified-dev",
            "--json",
        ],
    )
    assert r_bad_sha.exit_code == 2
    assert json.loads(r_bad_sha.output)["code"] == "candidate_mismatch"

    # 显式 --yes --allow-unverified-dev 且 SHA 匹配 -> 正常提交
    r_ok = runner.invoke(
        cli_main,
        [
            "update",
            "install",
            "--channel",
            "source",
            "--sha",
            sha_ok,
            "--operation-id",
            "op-source-1234",
            "--yes",
            "--allow-unverified-dev",
            "--json",
        ],
    )
    assert r_ok.exit_code == 0
    out = json.loads(r_ok.output)
    assert out["accepted"] is True
    assert out["operationId"] == "op-source-1234"
    install_calls = [c for c in fake.calls if c[0] == "update.dev_install"]
    assert len(install_calls) == 1
    assert install_calls[0][1]["expectedRevision"] == 6
    assert install_calls[0][1]["allowUnverifiedDev"] is True


def test_switch_and_rollback_safety_guards_c04(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(hasPrevious=True, rollbackSafe=False),
            "update.switch": lambda args: {
                "operationId": args["operationId"],
                "state": "preparing",
            },
        },
    )
    runner = CliRunner()

    # 未知目录 -> 拒绝
    r_unknown = runner.invoke(
        cli_main, ["update", "switch", "--dir", "unknown-dir", "--yes", "--json"]
    )
    assert r_unknown.exit_code == 2
    assert json.loads(r_unknown.output)["code"] == "invalid_target"

    # 当前版本和安全版本必须按真实服务端字段判定。
    r_current = runner.invoke(
        cli_main, ["update", "switch", "--dir", "0.32.1-aaa", "--yes", "--json"]
    )
    assert r_current.exit_code == 1
    assert json.loads(r_current.output)["code"] == "already_current"
    r_safe = runner.invoke(
        cli_main, ["update", "switch", "--dir", "0.32.0-bbb", "--yes", "--json"]
    )
    assert r_safe.exit_code == 0
    assert any(
        op == "update.switch" and args["allowIncompatible"] is False for op, args in fake.calls
    )

    # 不兼容目录无 --allow-incompatible -> 拒绝
    r_incompat = runner.invoke(
        cli_main, ["update", "switch", "--dir", "0.31.0-ccc", "--yes", "--json"]
    )
    assert r_incompat.exit_code == 2
    assert json.loads(r_incompat.output)["code"] == "incompatible_data"

    # 显式 --allow-incompatible -> 提交
    r_ok = runner.invoke(
        cli_main,
        ["update", "switch", "--dir", "0.31.0-ccc", "--allow-incompatible", "--yes", "--json"],
    )
    assert r_ok.exit_code == 0
    assert any(
        op == "update.switch" and args["allowIncompatible"] is True for op, args in fake.calls
    )

    # rollbackSafe=False -> 拒绝回滚
    r_rb = runner.invoke(cli_main, ["update", "rollback", "--yes", "--json"])
    assert r_rb.exit_code == 1
    assert json.loads(r_rb.output)["code"] == "rollback_unsafe"


def test_conflict_and_request_unknown_no_retry_c05(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(),
            "update.check": {
                "updateAvailable": True,
                "stateRevision": 5,
                "candidate": {"version": "0.33.0", "tag": "v0.33.0", "commit": "a" * 40},
            },
            "update.install": UpdateClientError(
                "版本冲突", code="revision_conflict", exit_code=EXIT_BUSY
            ),
        },
    )
    runner = CliRunner()
    r_busy = runner.invoke(cli_main, ["update", "install", "--yes", "--json"])
    assert r_busy.exit_code == EXIT_BUSY
    assert sum(1 for op, _ in fake.calls if op == "update.install") == 1

    fake2 = _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(),
            "update.check": {
                "updateAvailable": True,
                "stateRevision": 5,
                "candidate": {"version": "0.33.0", "tag": "v0.33.0", "commit": "a" * 40},
            },
            "update.install": UpdateClientError(
                "响应遗失", code="request_unknown", exit_code=EXIT_UNKNOWN
            ),
        },
    )
    r_unk = runner.invoke(cli_main, ["update", "install", "--yes", "--json"])
    assert r_unk.exit_code == EXIT_UNKNOWN
    assert sum(1 for op, _ in fake2.calls if op == "update.install") == 1


def test_wait_interrupt_and_cancel_rules_c07(monkeypatch: pytest.MonkeyPatch) -> None:
    # Ctrl+C 仅退出本地等待（130），不调用 update.cancel
    fake = _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(
                state="downloading", operationId="op-active-1", pendingAction="install"
            )
        },
    )

    async def _raise_kb(**kwargs: Any) -> OutcomeVerdict:
        del kwargs
        raise KeyboardInterrupt()

    monkeypatch.setattr(update_cli, "wait_for_operation", _raise_kb)
    runner = CliRunner()
    r_int = runner.invoke(cli_main, ["update", "wait", "--json"])
    assert r_int.exit_code == EXIT_INTERRUPTED
    assert not any(op == "update.cancel" for op, _ in fake.calls)

    # switching 阶段拒绝 cancel -> 20
    _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(
                state="switching", operationId="op-active-1", pendingAction="install"
            )
        },
    )
    r_sw = runner.invoke(cli_main, ["update", "cancel", "--yes", "--json"])
    assert r_sw.exit_code == EXIT_BUSY
    assert json.loads(r_sw.output)["code"] == "cannot_cancel"

    # operationId 不匹配 -> 2
    _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(
                state="downloading", operationId="op-active-1", pendingAction="install"
            )
        },
    )
    r_mis = runner.invoke(
        cli_main, ["update", "cancel", "--operation-id", "op-other", "--yes", "--json"]
    )
    assert r_mis.exit_code == 2
    assert json.loads(r_mis.output)["code"] == "operation_mismatch"


def test_interactive_tty_menu_renders_and_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_client(monkeypatch, {"update.status": _base_status()}, interactive=True)
    runner = CliRunner()
    res = runner.invoke(cli_main, ["update"], input="7\n")
    assert res.exit_code == 0
    assert "xsgent 更新中心" in res.output
    assert "1. Stable 检查并安装" in res.output
    assert "7. 退出" in res.output


def test_update_branches_and_custom_branch_source_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    branch = "feat/windows-desktop-packaging"
    sha_ok = "d" * 40
    fake = _patch_client(
        monkeypatch,
        {
            "update.status": _base_status(),
            "update.dev_branches": {
                "branches": [
                    {"name": "master", "sha": "a" * 40, "shortSha": "aaaaaaa", "protected": True},
                    {"name": branch, "sha": sha_ok, "shortSha": "ddddddd", "protected": False},
                ],
                "source": "git_ls_remote",
                "defaultBranch": "master",
            },
            "update.dev_check": {
                "stateRevision": 9,
                "currentCommit": "c" * 40,
                "devCandidate": {
                    "branch": branch,
                    "sha": sha_ok,
                    "shortSha": "ddddddd",
                    "verified": False,
                    "source": "git_ls_remote",
                },
            },
            "update.dev_install": lambda args: {
                "operationId": args["operationId"],
                "state": "preparing",
            },
        },
    )
    runner = CliRunner()

    r_br = runner.invoke(
        cli_main, ["update", "branches", "--source", "git_ls_remote", "--json"]
    )
    assert r_br.exit_code == 0
    br_out = json.loads(r_br.output)
    assert [b["name"] for b in br_out["branches"]] == ["master", branch]

    r_chk = runner.invoke(
        cli_main,
        [
            "update",
            "check",
            "--channel",
            "source",
            "--branch",
            branch,
            "--source",
            "git_ls_remote",
            "--json",
        ],
    )
    assert r_chk.exit_code == 10
    chk_calls = [c for c in fake.calls if c[0] == "update.dev_check"]
    assert chk_calls[-1][1]["branch"] == branch
    assert chk_calls[-1][1]["source"] == "git_ls_remote"

    r_bad = runner.invoke(
        cli_main, ["update", "check", "--channel", "stable", "--branch", branch, "--json"]
    )
    assert r_bad.exit_code == 2
    assert json.loads(r_bad.output)["code"] == "invalid_argument"

    r_inst = runner.invoke(
        cli_main,
        [
            "update",
            "install",
            "--channel",
            "source",
            "--branch",
            branch,
            "--source",
            "git_ls_remote",
            "--operation-id",
            "op-branch-1234",
            "--yes",
            "--allow-unverified-dev",
            "--json",
        ],
    )
    assert r_inst.exit_code == 0
    inst_calls = [c for c in fake.calls if c[0] == "update.dev_install"]
    assert len(inst_calls) == 1
    assert inst_calls[0][1]["branch"] == branch
    assert inst_calls[0][1]["targetSha"] == sha_ok
