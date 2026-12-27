"""远端宿主的打包与部署。

远端需要三样东西才能跑 ``xsgent.remote.host``：
- Python ≥ 3.12：远端自带就用它；否则上传一份可重定位的 CPython（uv 管理的
  python-build-standalone 构建，按远端架构下载），只传一次；
- xsgent 源码（纯 Python）；
- 第三方依赖：工具层只用 pydantic，按远端 Python 版本与架构下载对应 wheel。

源码 + 依赖打成 ``app-<内容哈希>``，运行时打成 ``runtime-<名称>``；本地缓存在
``~/.xsgent/remote/bundles/``，远端放在 ``~/.cache/xsgent-host/``，已存在（带 .ok 标记）就跳过上传。
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import xsgent
from xsgent.config import xsgent_home
from xsgent.remote.protocol import RemoteError
from xsgent.winconsole import hidden_window_kwargs

MIN_PYTHON = (3, 12)
RUNTIME_PYTHON = "3.13"
REMOTE_BASE = "$HOME/.cache/xsgent-host"
KEEP_APP_BUNDLES = 3
OPTIONAL_DISTRIBUTIONS = (
    "tree-sitter",
    "tree-sitter-c",
    "tree-sitter-cpp",
    "tree-sitter-html",
    "tree-sitter-css",
    "tree-sitter-go",
    "tree-sitter-java",
    "tree-sitter-javascript",
    "tree-sitter-rust",
    "tree-sitter-typescript",
    "tree-sitter-language-pack",
)
SUPPORTED_MACHINES = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}
# 运行时里用不到、体积又大的部分
RUNTIME_EXCLUDES = (
    "test",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
    "__pycache__",
    "include",
    "share",
)

# 远端探测脚本：架构、可用 Python 与已部署的组件
PROBE_SCRIPT = f"""set -e
base="{REMOTE_BASE}"
mkdir -p "$base" && chmod 700 "$base"
echo "MACHINE=$(uname -m)"
echo "SYSTEM=$(uname -s)"
echo "BASE=$base"
for p in python3.13 python3.12 python3.14 python3; do
  if command -v "$p" >/dev/null 2>&1; then
    v=$("$p" -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || true)
    [ -n "$v" ] && echo "PY=$(command -v "$p") $v"
  fi
done
for d in "$base"/*/; do [ -f "$d.ok" ] && echo "HAVE=$(basename "$d")"; done
true
"""

SshRunner = Callable[[str, Path | None, float], str]
"""执行一段远端 sh 脚本（可选把本地文件作为 stdin），返回 stdout；失败抛 RemoteError。"""


@dataclass
class Probe:
    machine: str
    system: str
    base: str
    pythons: list[tuple[str, tuple[int, int]]] = field(default_factory=list)
    have: set[str] = field(default_factory=set)

    @classmethod
    def parse(cls, text: str) -> Probe:
        values: dict[str, str] = {}
        pythons: list[tuple[str, tuple[int, int]]] = []
        have: set[str] = set()
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if key == "PY":
                path, _, version = value.rpartition(" ")
                major, _, minor = version.partition(".")
                if major.isdigit() and minor.isdigit():
                    pythons.append((path, (int(major), int(minor))))
            elif key == "HAVE":
                have.add(value.strip())
            elif key:
                values[key] = value.strip()
        if "MACHINE" not in values or "BASE" not in values:
            raise RemoteError(f"远端探测失败，输出：{text.strip()[:500]}")
        return cls(values["MACHINE"], values.get("SYSTEM", ""), values["BASE"], pythons, have)

    def usable_python(self) -> tuple[str, tuple[int, int]] | None:
        for path, version in self.pythons:
            if version >= MIN_PYTHON:
                return path, version
        return None


def bundle_cache_dir() -> Path:
    path = xsgent_home() / "remote" / "bundles"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _uv() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise RemoteError("准备远端运行环境需要本机安装 uv（https://docs.astral.sh/uv/）")
    return uv


def _run_local(argv: list[str], timeout: float = 600) -> str:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **hidden_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemoteError(f"执行 {argv[0]} 失败：{exc}") from exc
    if result.returncode != 0:
        raise RemoteError(
            f"{' '.join(argv[:4])} … 失败：{(result.stderr or result.stdout).strip()[-800:]}"
        )
    return result.stdout


def normalized_machine(machine: str) -> str:
    try:
        return SUPPORTED_MACHINES[machine]
    except KeyError as exc:
        raise RemoteError(f"暂不支持远端架构 {machine}（支持 x86_64、aarch64）") from exc


_REQUIRED_BUNDLE_FILES = ("xsgent/__init__.py", "xsgent/remote/host.py")


def _package_files() -> list[tuple[Path, str]]:
    package = Path(xsgent.__file__).resolve().parent
    files: list[tuple[Path, str]] = []
    for path in sorted(package.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        files.append((path, "xsgent/" + path.relative_to(package).as_posix()))
    names = {arcname for _, arcname in files}
    missing = [req for req in _REQUIRED_BUNDLE_FILES if req not in names]
    if missing:
        raise RemoteError(
            "当前运行环境缺少 xsgent 源码文件（"
            + "、".join(missing)
            + "），无法打包远端宿主；请重新构建包含源码的安装包或从源码环境启动"
        )
    return files


def optional_requirements() -> list[str]:
    """本机装了的可选语言依赖（tree-sitter 系列），按同一版本带到远端：远端能力与本机一致。"""
    found: list[str] = []
    for name in OPTIONAL_DISTRIBUTIONS:
        try:
            found.append(f"{name}=={importlib.metadata.version(name)}")
        except importlib.metadata.PackageNotFoundError:
            continue
    return found


def _install_target(
    target: Path, requirements: list[str], python_version: tuple[int, int], arch: str
) -> None:
    _run_local(
        [
            _uv(),
            "pip",
            "install",
            "--quiet",
            "--target",
            str(target),
            "--python-platform",
            f"{arch}-unknown-linux-gnu",
            "--python-version",
            f"{python_version[0]}.{python_version[1]}",
            *requirements,
        ]
    )


def app_bundle(python_version: tuple[int, int], machine: str) -> tuple[str, Path]:
    """xsgent 源码 + 目标平台的依赖（pydantic 必需，tree-sitter 等按本机已装的可选）；
    返回 (组件名, 本地 tar.gz 路径)。"""
    arch = normalized_machine(machine)
    try:
        pydantic_version = importlib.metadata.version("pydantic")
    except importlib.metadata.PackageNotFoundError as exc:
        raise RemoteError("当前运行环境缺少 pydantic 元数据，无法打包远端宿主依赖") from exc
    required = [f"pydantic=={pydantic_version}"]
    optional = optional_requirements()
    digest = hashlib.sha256()
    digest.update(f"{python_version}|{arch}|{required}|{optional}".encode())
    files = _package_files()
    for path, name in files:
        digest.update(name.encode())
        digest.update(path.read_bytes())
    name = f"app-{digest.hexdigest()[:16]}"
    archive = bundle_cache_dir() / f"{name}.tar.gz"
    if archive.exists():
        return name, archive
    with tempfile.TemporaryDirectory(prefix="xsgent-bundle-") as tmp:
        deps = Path(tmp) / "deps"
        _install_target(deps, required, python_version, arch)
        if optional:
            # 可选依赖没有目标平台的 wheel 时不阻塞连接：远端退回 grep + read_file
            with contextlib.suppress(RemoteError):
                _install_target(deps, optional, python_version, arch)
        partial = archive.with_suffix(".partial")
        with tarfile.open(partial, "w:gz") as tar:
            for path, arcname in files:
                tar.add(path, arcname=arcname)
            tar.add(deps, arcname="deps", filter=_drop_pycache)
        partial.replace(archive)
    return name, archive


def _drop_pycache(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    return None if "__pycache__" in info.name.split("/") else info


def runtime_bundle(machine: str) -> tuple[str, Path]:
    """可重定位的 CPython 运行时（uv 管理的 python-build-standalone）。"""
    arch = normalized_machine(machine)
    key = f"cpython-{RUNTIME_PYTHON}-linux-{arch}-gnu"
    name = f"runtime-{key}"
    archive = bundle_cache_dir() / f"{name}.tar.gz"
    if archive.exists():
        return name, archive
    uv = _uv()
    _run_local([uv, "python", "install", key])
    executable = Path(_run_local([uv, "python", "find", key]).strip())
    root = executable.resolve().parent.parent
    if not (root / "bin").is_dir() or not (root / "lib").is_dir():
        raise RemoteError(f"找不到 {key} 的安装目录（{executable}）")
    lib_prefix = f"lib/python{RUNTIME_PYTHON}/"

    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        relative = info.name.removeprefix("./")
        parts = relative.split("/")
        if parts[0] in {"include", "share"} or "__pycache__" in parts:
            return None
        if relative.startswith(lib_prefix) and len(parts) > 2 and parts[2] in RUNTIME_EXCLUDES:
            return None
        if (
            parts[0] == "lib"
            and len(parts) == 2
            and parts[1].startswith(("libtcl", "libtk", "tcl", "tk"))
        ):
            return None
        return info

    partial = archive.with_suffix(".partial")
    with tarfile.open(partial, "w:gz") as tar:
        tar.add(root, arcname=".", filter=keep)
    partial.replace(archive)
    return name, archive


def _upload(ssh: SshRunner, probe: Probe, name: str, archive: Path) -> None:
    final = f"{probe.base}/{name}"
    script = (
        "set -e\n"
        f'tmp=$(mktemp -d "{probe.base}/.upload.XXXXXX")\n'
        'tar xzf - -C "$tmp"\n'
        'touch "$tmp/.ok"\n'
        f"rm -rf {shlex.quote(final)}\n"
        f'mv "$tmp" {shlex.quote(final)}\n'
        # 源码每次变化都会产生新的 app 目录：只保留最近的几个
        f'ls -dt "{probe.base}"/app-* 2>/dev/null | tail -n +{KEEP_APP_BUNDLES + 1} '
        "| xargs -r rm -rf\n"
    )
    ssh(script, archive, 900)
    probe.have.add(name)


@dataclass(frozen=True)
class Deployment:
    python: str  # 远端 Python 解释器路径
    app_dir: str  # 远端 app 目录
    uploaded: tuple[str, ...]  # 本次上传了哪些组件（缓存命中时为空）

    def host_command(self, root: str) -> str:
        """启动宿主的远端 shell 命令；root 里的 ~ 留给宿主展开。"""
        pythonpath = f"{self.app_dir}:{self.app_dir}/deps"
        return (
            f"PYTHONPATH={shlex.quote(pythonpath)} PYTHONNOUSERSITE=1 PYTHONSAFEPATH=1 "
            f"exec {shlex.quote(self.python)} -P -m xsgent.remote.host --root {shlex.quote(root)}"
        )


def deploy(ssh: SshRunner, *, notice: Callable[[str], None] | None = None) -> Deployment:
    """探测远端 → 按需准备并上传运行时与 app → 返回启动信息。"""
    probe = Probe.parse(ssh(PROBE_SCRIPT, None, 30))
    if probe.system and probe.system != "Linux":
        raise RemoteError(f"暂不支持远端系统 {probe.system}（目前只支持 Linux）")
    uploaded: list[str] = []
    found = probe.usable_python()
    if found is not None:
        python, version = found
    else:
        name, archive = runtime_bundle(probe.machine)
        if name not in probe.have:
            if notice is not None:
                notice(
                    "远端没有 Python ≥3.12，上传独立 Python 运行时"
                    f"（{archive.stat().st_size // 1_000_000} MB，仅首次）…"
                )
            _upload(ssh, probe, name, archive)
            uploaded.append(name)
        python = f"{probe.base}/{name}/bin/python3"
        major, _, minor = RUNTIME_PYTHON.partition(".")
        version = (int(major), int(minor))
    name, archive = app_bundle(version, probe.machine)
    if name not in probe.have:
        if notice is not None:
            notice("上传 xsgent 远端宿主…")
        _upload(ssh, probe, name, archive)
        uploaded.append(name)
    return Deployment(python=python, app_dir=f"{probe.base}/{name}", uploaded=tuple(uploaded))
