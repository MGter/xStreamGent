"""Tests for Web UI live diff backend: untracked unified diff & handle_git_diff."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from xsgent.web.hub_types import Client
from xsgent.web.ops.files import _untracked_unified_diff, handle_git_diff
from xsgent.web.protocol import GitDiffRequest


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=root,
        check=True,
        capture_output=True,
    )


def test_untracked_unified_diff_text_and_truncation(tmp_path: Path) -> None:
    f = tmp_path / "hello.py"
    f.write_text("line1\nline2\nline3\n", encoding="utf-8")
    text, truncated = _untracked_unified_diff(f, "hello.py", limit=1024)
    assert not truncated
    assert text.startswith("--- /dev/null\n+++ b/hello.py\n@@ -0,0 +1,3 @@\n")
    assert "+line1\n+line2\n+line3" in text

    short_text, short_trunc = _untracked_unified_diff(f, "hello.py", limit=8)
    assert short_trunc
    assert "+line1" in short_text


def test_untracked_unified_diff_binary(tmp_path: Path) -> None:
    f = tmp_path / "blob.bin"
    f.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    text, truncated = _untracked_unified_diff(f, "blob.bin", limit=1024)
    assert not truncated
    assert "+++ b/blob.bin" in text
    assert "二进制文件" in text


@pytest.mark.asyncio
async def test_handle_git_diff_tracked_and_untracked(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    tracked = tmp_path / "app.py"
    tracked.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    # Modify tracked file
    tracked.write_text("x = 2\n", encoding="utf-8")
    # Create untracked file
    untracked = tmp_path / "new_file.txt"
    untracked.write_text("alpha\nbeta\n", encoding="utf-8")

    class _FakeHub:
        async def ensure_view(self, args: dict) -> SimpleNamespace:
            del args
            return SimpleNamespace(root=tmp_path)

        def workspace_path(self, view: SimpleNamespace, args: dict) -> Path:
            return (view.root / args["path"]).resolve()

    hub = _FakeHub()
    client = Client()

    res_tracked = await handle_git_diff(hub, client, GitDiffRequest(path="app.py"))
    assert "-x = 1" in res_tracked["text"]
    assert "+x = 2" in res_tracked["text"]
    assert res_tracked["truncated"] is False

    res_untracked = await handle_git_diff(hub, client, GitDiffRequest(path="new_file.txt"))
    assert "--- /dev/null" in res_untracked["text"]
    assert "+++ b/new_file.txt" in res_untracked["text"]
    assert "+alpha" in res_untracked["text"]
    assert "+beta" in res_untracked["text"]
    assert res_untracked["truncated"] is False
