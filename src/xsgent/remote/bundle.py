"""远端宿主的打包与部署（支持 Linux、macOS 与 Windows 远端）。

远端需要三样东西才能跑 ``xsgent.remote.host``：
- Python ≥ 3.12：远端自带就用它；否则上传一份可重定位的 CPython（uv 管理的
  python-build-standalone 构建，按远端系统与架构下载），只传一次；
- xsgent 源码（纯 Python）；
- 第三方依赖：工具层只用 pydantic，按远端系统、Python 版本与架构下载对应 wheel。

源码 + 依赖打成 ``app-<内容哈希>``，运行时打成 ``runtime-<名称>``；本地缓存在
``~/.xsgent/remote/bundles/``，远端放在 ``~/.cache/xsgent-host/``（Windows 放
``%LOCALAPPDATA%\\xsgent-host\\``），已存在（带 .ok 标记）就跳过上传。

平台识别采用与 VS Code Remote-SSH 一致的策略：
- 默认先走 POSIX ``sh`` 探测，可全自动区分 Linux 与 macOS（Darwin）；
- 若远端不是 POSIX shell（典型如 Windows OpenSSH 默认 cmd.exe / PowerShell），
  抛出 ``RemotePlatformRequiredError`` 提示用户选择平台，并按主机记住在
  ``~/.xsgent/remote/platforms.json``，下次直连免选。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.metadata
import json
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import xsgent
from xsgent.config import xsgent_home
from xsgent.remote.protocol import RemoteError, RemotePlatformRequiredError
from xsgent.winconsole import hidden_window_kwargs

RemotePlatform = Literal["linux", "macos", "windows"]
VALID_REMOTE_PLATFORMS: frozenset[str] = frozenset({"linux", "macos", "windows"})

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
    "x64": "x86_64",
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

# POSIX（Linux / macOS）远端探测脚本：架构、系统、可用 Python 与已部署的组件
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

# Windows 远端 PowerShell 探测脚本
WINDOWS_PROBE_PS = r"""$ErrorActionPreference = 'Stop'
$base = Join-Path $env:LOCALAPPDATA 'xsgent-host'
New-Item -ItemType Directory -Force -Path $base | Out-Null
Write-Output ("MACHINE=" + $env:PROCESSOR_ARCHITECTURE)
Write-Output "SYSTEM=Windows"
Write-Output ("BASE=" + $base)
$cands = @()
foreach ($cmd in @('python3.13', 'python3.12', 'python3', 'python')) {
  $found = Get-Command $cmd -ErrorAction SilentlyContinue
  if ($found -and $found.Source -and ($found.Source -notlike '*\WindowsApps\*')) {
    $cands += $found.Source
  }
}
foreach ($p in ($cands | Select-Object -Unique)) {
  try {
    $v = & $p -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>$null
    if ($LASTEXITCODE -eq 0 -and $v) {
      Write-Output ("PY=" + $p + " " + $v.Trim())
    }
  } catch {}
}
Get-ChildItem -Path $base -Directory -ErrorAction SilentlyContinue | ForEach-Object {
  if (Test-Path (Join-Path $_.FullName '.ok')) {
    Write-Output ("HAVE=" + $_.Name)
  }
}
"""

# 用于判断 POSIX sh 探测失败是否因为 SSH 本身认证/网络不通，而非远端非 POSIX shell
_SSH_TRANSPORT_ERROR_MARKERS = (
    "permission denied",
    "connection refused",
    "connection timed out",
    "could not resolve hostname",
    "no route to host",
    "network is unreachable",
    "host key verification failed",
    "authentication failed",
    "connection closed by",
    "connection reset by peer",
    "超时",
    "未在 path 中找到 ssh",
    "无法执行 ssh",
)

SshRunner = Callable[[str, Path | None, float], str]
"""执行一段远端 sh 脚本（可选把本地文件作为 stdin），返回 stdout；失败抛 RemoteError。"""

RawSshRunner = Callable[[str, Path | None, float], str]
"""直接向 ssh 传入远端命令行（不套 ``sh -c``），供 Windows PowerShell 使用。"""


def normalize_platform(value: str | None) -> RemotePlatform | None:
    """将用户或系统给出的平台名规范为 ``linux`` / ``macos`` / ``windows``；空或 auto 返回 None。"""
    text = (value or "").strip().lower()
    if not text or text == "auto":
        return None
    if text in ("linux",):
        return "linux"
    if text in ("macos", "darwin", "osx", "mac"):
        return "macos"
    if text in ("windows", "win", "win32", "nt"):
        return "windows"
    raise RemoteError(f"不支持的远端平台：{value}（支持 linux、macos、windows）")


def _platforms_file() -> Path:
    path = xsgent_home() / "remote"
    path.mkdir(parents=True, exist_ok=True)
    return path / "platforms.json"


def load_remote_platform(origin: str) -> RemotePlatform | None:
    """读取已记住的某台远端主机平台（类似 VS Code remote.SSH.remotePlatform）。"""
    path = _platforms_file()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get(origin)
    if not isinstance(raw, str):
        return None
    try:
        return normalize_platform(raw)
    except RemoteError:
        return None


def save_remote_platform(origin: str, platform_name: RemotePlatform) -> None:
    """按主机 origin 记住远端平台选择。"""
    path = _platforms_file()
    data: dict[str, str] = {}
    if path.is_file():
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = {str(k): str(v) for k, v in loaded.items()}
    data[origin] = platform_name
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _ps_encoded(script: str) -> str:
    """将 PowerShell 脚本编码为 UTF-16LE Base64，规避 cmd.exe 与 ssh 多层引号转义。"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return (
        "powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass "
        f"-EncodedCommand {encoded}"
    )


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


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
                    pythons.append((path.strip(), (int(major), int(minor))))
            elif key == "HAVE":
                have.add(value.strip())
            elif key:
                values[key.strip()] = value.strip()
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
    key = machine.strip().lower()
    try:
        return SUPPORTED_MACHINES[key]
    except KeyError as exc:
        raise RemoteError(f"暂不支持远端架构 {machine}（支持 x86_64、aarch64）") from exc


def _uv_python_platform(target_os: RemotePlatform, arch: str) -> str:
    if target_os == "linux":
        return f"{arch}-unknown-linux-gnu"
    if target_os == "macos":
        return f"{arch}-apple-darwin"
    return f"{arch}-pc-windows-msvc"


def _uv_runtime_key(target_os: RemotePlatform, arch: str) -> str:
    if target_os == "linux":
        return f"cpython-{RUNTIME_PYTHON}-linux-{arch}-gnu"
    if target_os == "macos":
        return f"cpython-{RUNTIME_PYTHON}-macos-{arch}-none"
    return f"cpython-{RUNTIME_PYTHON}-windows-{arch}-msvc"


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
    target: Path,
    requirements: list[str],
    python_version: tuple[int, int],
    arch: str,
    target_os: RemotePlatform = "linux",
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
            _uv_python_platform(target_os, arch),
            "--python-version",
            f"{python_version[0]}.{python_version[1]}",
            *requirements,
        ]
    )


def _write_zip_from_files(archive_path: Path, files: list[tuple[Path, str]], deps: Path) -> None:
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, arcname in files:
            zf.write(path, arcname=arcname)
        for path in sorted(deps.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            zf.write(path, arcname="deps/" + path.relative_to(deps).as_posix())


def app_bundle(
    python_version: tuple[int, int],
    machine: str,
    *,
    target_os: RemotePlatform = "linux",
) -> tuple[str, Path]:
    """xsgent 源码 + 目标平台的依赖（pydantic 必需，tree-sitter 等按本机已装的可选）；
    返回 (组件名, 本地压缩包路径)。"""
    arch = normalized_machine(machine)
    try:
        pydantic_version = importlib.metadata.version("pydantic")
    except importlib.metadata.PackageNotFoundError as exc:
        raise RemoteError("当前运行环境缺少 pydantic 元数据，无法打包远端宿主依赖") from exc
    required = [f"pydantic=={pydantic_version}"]
    optional = optional_requirements()
    digest = hashlib.sha256()
    digest.update(f"{target_os}|{python_version}|{arch}|{required}|{optional}".encode())
    files = _package_files()
    for path, name in files:
        digest.update(name.encode())
        digest.update(path.read_bytes())
    name = f"app-{digest.hexdigest()[:16]}"
    ext = ".zip" if target_os == "windows" else ".tar.gz"
    archive = bundle_cache_dir() / f"{name}{ext}"
    if archive.exists():
        return name, archive
    with tempfile.TemporaryDirectory(prefix="xsgent-bundle-") as tmp:
        deps = Path(tmp) / "deps"
        _install_target(deps, required, python_version, arch, target_os)
        if optional:
            # 可选依赖没有目标平台的 wheel 时不阻塞连接：远端退回 grep + read_file
            with contextlib.suppress(RemoteError):
                _install_target(deps, optional, python_version, arch, target_os)
        partial = archive.with_suffix(".partial")
        if target_os == "windows":
            _write_zip_from_files(partial, files, deps)
        else:
            with tarfile.open(partial, "w:gz") as tar:
                for path, arcname in files:
                    tar.add(path, arcname=arcname)
                tar.add(deps, arcname="deps", filter=_drop_pycache)
        partial.replace(archive)
    return name, archive


def _drop_pycache(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    return None if "__pycache__" in info.name.split("/") else info


def runtime_bundle(machine: str, *, target_os: RemotePlatform = "linux") -> tuple[str, Path]:
    """可重定位的 CPython 运行时（uv 管理的 python-build-standalone）。"""
    arch = normalized_machine(machine)
    key = _uv_runtime_key(target_os, arch)
    name = f"runtime-{key}"
    ext = ".zip" if target_os == "windows" else ".tar.gz"
    archive = bundle_cache_dir() / f"{name}{ext}"
    if archive.exists():
        return name, archive
    uv = _uv()
    _run_local([uv, "python", "install", key])
    executable = Path(_run_local([uv, "python", "find", key]).strip())
    resolved_exe = executable.resolve()
    root = resolved_exe.parent if target_os == "windows" else resolved_exe.parent.parent
    if target_os != "windows" and (not (root / "bin").is_dir() or not (root / "lib").is_dir()):
        raise RemoteError(f"找不到 {key} 的安装目录（{executable}）")
    if target_os == "windows" and not (root / "python.exe").is_file():
        raise RemoteError(f"找不到 {key} 的安装目录（{executable}）")
    lib_prefix = f"lib/python{RUNTIME_PYTHON}/"

    def _skip_parts(parts: list[str], relative: str) -> bool:
        if parts[0] in {"include", "share"} or "__pycache__" in parts:
            return True
        if (
            target_os != "windows"
            and relative.startswith(lib_prefix)
            and len(parts) > 2
            and parts[2] in RUNTIME_EXCLUDES
        ):
            return True
        if (
            target_os == "windows"
            and len(parts) > 1
            and parts[0].lower() == "lib"
            and parts[1] in RUNTIME_EXCLUDES
        ):
            return True
        return (
            parts[0] == "lib"
            and len(parts) == 2
            and parts[1].startswith(("libtcl", "libtk", "tcl", "tk"))
        )

    partial = archive.with_suffix(".partial")
    if target_os == "windows":
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(root).as_posix()
                if _skip_parts(rel.split("/"), rel):
                    continue
                zf.write(path, arcname=rel)
    else:
        def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
            relative = info.name.removeprefix("./")
            parts = relative.split("/")
            return None if _skip_parts(parts, relative) else info

        with tarfile.open(partial, "w:gz") as tar:
            tar.add(root, arcname=".", filter=keep)
    partial.replace(archive)
    return name, archive


def _upload_posix(ssh: SshRunner, probe: Probe, name: str, archive: Path) -> None:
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


def _upload_windows(raw_ssh: RawSshRunner, probe: Probe, name: str, archive: Path) -> None:
    final = f"{probe.base}\\{name}"
    ps = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$base = {_ps_quote(probe.base)}\n"
        f"$final = {_ps_quote(final)}\n"
        "$gid = [System.Guid]::NewGuid().ToString('N').Substring(0,8)\n"
        "$tmp = Join-Path $base ('.upload.' + $gid)\n"
        "$zip = $tmp + '.zip'\n"
        "New-Item -ItemType Directory -Force -Path $tmp | Out-Null\n"
        "$in = [System.Console]::OpenStandardInput()\n"
        "$out = [System.IO.File]::Create($zip)\n"
        "try { $in.CopyTo($out) } finally { $out.Close() }\n"
        "Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force\n"
        "Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue\n"
        "New-Item -ItemType File -Force -Path (Join-Path $tmp '.ok') | Out-Null\n"
        "if (Test-Path -LiteralPath $final) { Remove-Item -LiteralPath $final -Recurse -Force }\n"
        "Move-Item -LiteralPath $tmp -Destination $final\n"
        "Get-ChildItem -Path $base -Directory -Filter 'app-*' "
        "| Sort-Object LastWriteTime -Descending "
        f"| Select-Object -Skip {KEEP_APP_BUNDLES} "
        "| Remove-Item -Recurse -Force -ErrorAction SilentlyContinue\n"
    )
    raw_ssh(_ps_encoded(ps), archive, 900)
    probe.have.add(name)


def _looks_like_transport_failure(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _SSH_TRANSPORT_ERROR_MARKERS)


@dataclass(frozen=True)
class Deployment:
    python: str  # 远端 Python 解释器路径
    app_dir: str  # 远端 app 目录
    uploaded: tuple[str, ...]  # 本次上传了哪些组件（缓存命中时为空）
    target_os: RemotePlatform = "linux"

    def host_command(self, root: str) -> str:
        """启动宿主的远端命令；root 里的 ~ 留给宿主展开。"""
        if self.target_os == "windows":
            pythonpath = f"{self.app_dir};{self.app_dir}\\deps"
            ps = (
                "$ErrorActionPreference = 'Stop'\n"
                f"$env:PYTHONPATH = {_ps_quote(pythonpath)}\n"
                "$env:PYTHONNOUSERSITE = '1'\n"
                "$env:PYTHONSAFEPATH = '1'\n"
                "$env:PYTHONUTF8 = '1'\n"
                f"& {_ps_quote(self.python)} -P -m xsgent.remote.host --root {_ps_quote(root)}\n"
            )
            return _ps_encoded(ps)
        pythonpath = f"{self.app_dir}:{self.app_dir}/deps"
        return (
            f"PYTHONPATH={shlex.quote(pythonpath)} PYTHONNOUSERSITE=1 PYTHONSAFEPATH=1 "
            f"exec {shlex.quote(self.python)} -P -m xsgent.remote.host --root {shlex.quote(root)}"
        )


def deploy(
    ssh: SshRunner,
    *,
    notice: Callable[[str], None] | None = None,
    platform: RemotePlatform | None = None,
    raw_ssh: RawSshRunner | None = None,
    origin: str = "",
    host_display: str = "",
) -> Deployment:
    """探测远端 → 按需准备并上传运行时与 app → 返回启动信息。"""
    if platform == "windows":
        if raw_ssh is None:
            raise RemoteError("连接 Windows 远端需要原始 SSH 执行器")
        probe = Probe.parse(raw_ssh(_ps_encoded(WINDOWS_PROBE_PS), None, 30))
        target_os: RemotePlatform = "windows"
    else:
        try:
            probe = Probe.parse(ssh(PROBE_SCRIPT, None, 30))
        except RemoteError as exc:
            if platform is None and not _looks_like_transport_failure(str(exc)):
                raise RemotePlatformRequiredError(
                    "SSH 已连通，但无法通过 POSIX sh 自动识别远端系统"
                    "（对端可能是 Windows）；请选择远端操作系统。",
                    host=host_display or origin,
                    origin=origin,
                ) from exc
            raise
        detected = normalize_platform(probe.system) if probe.system else "linux"
        if detected not in ("linux", "macos"):
            if platform is None:
                raise RemotePlatformRequiredError(
                    f"检测到远端系统为 {probe.system}，请确认远端操作系统。",
                    host=host_display or origin,
                    origin=origin,
                )
            target_os = platform
        else:
            target_os = platform or detected

    uploaded: list[str] = []
    found = probe.usable_python()
    if found is not None:
        python, version = found
    else:
        name, archive = runtime_bundle(probe.machine, target_os=target_os)
        if name not in probe.have:
            if notice is not None:
                notice(
                    "远端没有 Python ≥3.12，上传独立 Python 运行时"
                    f"（{archive.stat().st_size // 1_000_000} MB，仅首次）…"
                )
            if target_os == "windows":
                assert raw_ssh is not None
                _upload_windows(raw_ssh, probe, name, archive)
            else:
                _upload_posix(ssh, probe, name, archive)
            uploaded.append(name)
        python = (
            f"{probe.base}\\{name}\\python.exe"
            if target_os == "windows"
            else f"{probe.base}/{name}/bin/python3"
        )
        major, _, minor = RUNTIME_PYTHON.partition(".")
        version = (int(major), int(minor))
    name, archive = app_bundle(version, probe.machine, target_os=target_os)
    if name not in probe.have:
        if notice is not None:
            notice("上传 xsgent 远端宿主…")
        if target_os == "windows":
            assert raw_ssh is not None
            _upload_windows(raw_ssh, probe, name, archive)
        else:
            _upload_posix(ssh, probe, name, archive)
        uploaded.append(name)
    app_dir = f"{probe.base}\\{name}" if target_os == "windows" else f"{probe.base}/{name}"
    return Deployment(
        python=python,
        app_dir=app_dir,
        uploaded=tuple(uploaded),
        target_os=target_os,
    )
