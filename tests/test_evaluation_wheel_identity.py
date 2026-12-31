"""Artifact identity refuses altered files and does not masquerade as a Git commit."""

from __future__ import annotations

import base64
import hashlib
import json
from importlib.metadata import PathDistribution
from pathlib import Path

import pytest

from xsgent import __version__
from xsgent.agent import evaluation_identity


def _package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pkg = tmp_path / "xsgent"
    assets = pkg / "_evals"
    assets.mkdir(parents=True)
    (pkg / "__init__.py").write_text(f"__version__ = {__version__!r}\n")
    fixture = assets / "tasks/demo/task.toml"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("prompt = 'synthetic'\n")
    for name in ("run.py", "paired_benchmark.py", "checklib.py"):
        (assets / name).write_text("# synthetic runner\n")
    manifest = {
        "schema": 1,
        "files": {
            "evals/" + f.relative_to(assets).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in assets.rglob("*") if f.is_file()
        },
    }
    (assets / "bundle-files.json").write_text(json.dumps(manifest))
    dist_info = tmp_path / f"xsgent-{__version__}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(f"Name: xsgent\nVersion: {__version__}\n")
    lines = [
        f"{f.relative_to(tmp_path).as_posix()},sha256="
        f"{base64.urlsafe_b64encode(hashlib.sha256(f.read_bytes()).digest()).decode().rstrip('=')}"
        f",{f.stat().st_size}\n"
        for f in pkg.rglob("*") if f.is_file()
    ]
    (dist_info / "RECORD").write_text("".join(lines))
    monkeypatch.setattr(evaluation_identity, "package_root", lambda: pkg)
    monkeypatch.setattr(
        evaluation_identity.importlib.metadata, "distribution",
        lambda _name: PathDistribution(dist_info),
    )
    return pkg


def test_wheel_identity_exact_and_tamper_rejected(tmp_path, monkeypatch):
    pkg = _package(tmp_path, monkeypatch)
    digest = evaluation_identity.verify_installed_artifact()
    assert len(digest) == 64
    assert evaluation_identity.verify_installed_artifact() == digest
    # Compiled bytecode is an installer/runtime side effect, not source evidence.
    cache = pkg / "__pycache__"
    cache.mkdir()
    (cache / "test.pyc").write_bytes(b"synthetic")
    assert evaluation_identity.verify_installed_artifact() == digest
    (pkg / "_evals/tasks/demo/task.toml").write_text("prompt = 'modified'\n")
    with pytest.raises(evaluation_identity.EvaluationIdentityError, match="内容已变化"):
        evaluation_identity.verify_installed_artifact()


def test_unrecorded_package_file_rejected(tmp_path, monkeypatch):
    pkg = _package(tmp_path, monkeypatch)
    (pkg / "_evals/tasks/demo/extra.py").write_text("# unrecorded\n")
    with pytest.raises(evaluation_identity.EvaluationIdentityError, match="文件集合"):
        evaluation_identity.verify_installed_artifact()
