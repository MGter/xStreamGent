"""Ship only tracked, reviewed evaluation fixtures; never sweep local eval outputs."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

_RUNNERS = {"evals/run.py", "evals/paired_benchmark.py", "evals/checklib.py"}
_MANIFEST = "evals/bundle-files.json"


def _allowed(name: str) -> bool:
    path = PurePosixPath(name)
    return (
        not path.is_absolute()
        and ".." not in path.parts
        and "__pycache__" not in path.parts
        and not name.endswith((".pyc", ".pyo"))
        and (name in _RUNNERS or (len(path.parts) >= 4 and path.parts[:2] == ("evals", "tasks")))
    )


def _files(root: Path) -> dict[str, str]:
    if (root / ".git").exists():
        git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", "evals"],
            capture_output=True, check=True, timeout=15, env=git_env,
        )
        names = {
            name for name in result.stdout.decode("utf-8").split("\0") if _allowed(name)
        }
        expected = None
    else:
        # Wheel built from an official source distribution: use its frozen allowlist.
        manifest = json.loads((root / _MANIFEST).read_text(encoding="utf-8"))
        if manifest.get("schema") != 1 or not isinstance(manifest.get("files"), dict):
            raise ValueError("invalid evaluation bundle manifest")
        expected = manifest["files"]
        names = set(expected)
    if not names >= _RUNNERS or not any(name.startswith("evals/tasks/") for name in names):
        raise ValueError("evaluation bundle missing runner or tasks")
    files = {}
    for name in sorted(names):
        if not _allowed(name):
            raise ValueError("invalid evaluation bundle path")
        path = root / name
        if (
            not path.is_file()
            or path.is_symlink()
            or path.resolve() != path
        ):
            raise ValueError(f"evaluation bundle file missing or not regular: {name}")
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    if expected is not None and files != expected:
        raise ValueError("source distribution evaluation bundle has changed")
    return files


class CustomBuildHook(BuildHookInterface):
    """Hatch hook: frozen file set, no copied repository, no hidden answers in workspaces."""

    def initialize(self, version, build_data):
        if version == "editable" or self.target_name not in ("wheel", "sdist"):
            return
        root = Path(self.root).resolve()
        files = _files(root)
        self._temp = tempfile.TemporaryDirectory(prefix="xsgent-eval-build-")
        manifest = Path(self._temp.name) / "bundle-files.json"
        manifest.write_text(
            json.dumps({"schema": 1, "files": files}, sort_keys=True) + "\n", encoding="utf-8"
        )
        forced = build_data.setdefault("force_include", {})
        if self.target_name == "wheel":
            for name in files:
                forced[str(root / name)] = "xsgent/_evals/" + name.removeprefix("evals/")
            forced[str(manifest)] = "xsgent/_evals/bundle-files.json"
        else:
            # sdist can be consumed without Git; preserve the same vetted set.
            for name in files:
                forced[str(root / name)] = name
            forced[str(manifest)] = _MANIFEST

    def finalize(self, version, build_data, artifact_path):
        if hasattr(self, "_temp"):
            self._temp.cleanup()
