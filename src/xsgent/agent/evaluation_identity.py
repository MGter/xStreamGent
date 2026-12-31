"""Verified installed-wheel identity for evaluations; never pretend an artifact is a Git SHA."""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import json
from pathlib import Path, PurePosixPath

from xsgent import __version__


class EvaluationIdentityError(ValueError):
    """Installed evaluator or runtime bytes do not match the packaged file set."""


def package_root() -> Path:
    return Path(__file__).resolve().parents[1]


def installed_evaluation_dir() -> Path | None:
    root = package_root() / "_evals"
    if (
        (root / "bundle-files.json").is_file()
        and (root / "paired_benchmark.py").is_file()
        and (root / "run.py").is_file()
    ):
        return root
    return None


def _generated(path: PurePosixPath) -> bool:
    return "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo")


def verify_installed_artifact() -> str:
    """Validate all installed xsgent files against wheel RECORD and evaluation manifest.

    The signed release/installer authenticates the downloaded bundle separately.
    This locally verified content identity catches accidental drift and incomplete
    installations; it is not a signature or defense against a same-user attacker
    rewriting both package bytes and metadata.
    """
    package = package_root()
    eval_dir = installed_evaluation_dir()
    if eval_dir is None:
        raise EvaluationIdentityError("安装包缺少评测器或题库清单")
    try:
        dist = importlib.metadata.distribution("xsgent")
        installed_init = Path(str(dist.locate_file("xsgent/__init__.py"))).resolve()
        if (
            dist.version != __version__
            or installed_init != package / "__init__.py"
            or dist.files is None
        ):
            raise EvaluationIdentityError("安装版本或 RECORD 不匹配")
        expected: dict[str, tuple[str, int]] = {}
        for entry in dist.files:
            path = PurePosixPath(str(entry).replace("\\", "/"))
            if not path.parts or path.parts[0] != "xsgent" or _generated(path):
                continue
            if ".." in path.parts or path.is_absolute() or len(path.parts) < 2:
                raise EvaluationIdentityError("安装记录含非法包内路径")
            rel = path.relative_to("xsgent").as_posix()
            entry_hash = entry.hash
            size = entry.size
            if (
                rel in expected or entry_hash is None or entry_hash.mode != "sha256"
                or size is None or type(size) is not int or size < 0
            ):
                raise EvaluationIdentityError("安装记录缺少可靠文件摘要")
            file = package / rel
            if not file.is_file() or file.is_symlink() or file.resolve() != file:
                raise EvaluationIdentityError("安装文件缺失或路径已变化")
            content = file.read_bytes()
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
            if len(content) != size or digest != entry_hash.value:
                raise EvaluationIdentityError("安装文件内容已变化")
            expected[rel] = (digest, size)
        actual: set[str] = set()
        for candidate in package.rglob("*"):
            relpath = PurePosixPath(candidate.relative_to(package).as_posix())
            if _generated(relpath):
                continue
            if candidate.is_symlink():
                raise EvaluationIdentityError("安装目录包含未验证链接")
            if candidate.is_file():
                actual.add(relpath.as_posix())
        if not expected or actual != set(expected):
            raise EvaluationIdentityError("安装文件集合与 RECORD 不一致")
        manifest = json.loads((eval_dir / "bundle-files.json").read_text(encoding="utf-8"))
        files = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(files, dict) or manifest.get("schema") != 1:
            raise EvaluationIdentityError("评测题库清单无效")
        manifest_paths = set()
        for name, digest in files.items():
            path = PurePosixPath(name)
            if (
                not path.parts or path.is_absolute() or ".." in path.parts
                or path.parts[0] != "evals"
            ):
                raise EvaluationIdentityError("评测题库清单路径无效")
            rel = path.relative_to("evals").as_posix()
            packaged_path = "_evals/" + rel
            if packaged_path not in expected or not isinstance(digest, str):
                raise EvaluationIdentityError("评测夹具缺失")
            actual_digest = hashlib.sha256((eval_dir / rel).read_bytes()).hexdigest()
            if actual_digest != digest:
                raise EvaluationIdentityError("评测夹具摘要不一致")
            manifest_paths.add(packaged_path)
        if manifest_paths | {"_evals/bundle-files.json"} != {
            path for path in expected if path.startswith("_evals/")
        }:
            raise EvaluationIdentityError("评测夹具与冻结文件集合不一致")
        runners = {"_evals/run.py", "_evals/paired_benchmark.py", "_evals/checklib.py"}
        if not runners <= manifest_paths:
            raise EvaluationIdentityError("评测执行器不完整")
        fingerprint = json.dumps(
            {"version": __version__, "files": expected}, sort_keys=True, separators=(",", ":")
        ).encode()
        return hashlib.sha256(fingerprint).hexdigest()
    except (OSError, importlib.metadata.PackageNotFoundError, TypeError, AttributeError,
            json.JSONDecodeError) as exc:
        raise EvaluationIdentityError("无法验证已安装的评测产物") from exc
