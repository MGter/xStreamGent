# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成 dist/windows/xSgent/ 目录。

产物两个 exe 共用同一套 onedir 运行库：
- ``xSgent.exe``：窗口化桌面端（无控制台，双击不弹黑框；``--serve`` 静默运行）；
- ``xsgent-cli.exe``：控制台命令行入口（等同开发环境的 ``xsgent`` 命令，可在 cmd / PowerShell
  中运行；Windows 不区分文件名大小写，不能与 ``xSgent.exe`` 同名）。

一般通过 ``scripts/build-windows.ps1`` 调用，不要直接手改产物。
- 数据文件：``xsgent`` 包内全部源码与资源（远程工作区打包需要纯 Python 源码，以及 Web 静态页、内置 skill、桌面图标）与 pydantic 元数据；
- 隐藏导入：uvicorn 的 loop / protocol 子模块是运行时按字符串选择的，整包收集；
- 排除：TUI 的 textual、测试工具等桌面端用不到的包，减小体积。
"""

import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

ROOT = Path(SPECPATH).resolve().parents[1]  # noqa: F821 - SPECPATH 由 PyInstaller 注入
ASSETS = ROOT / "src" / "xsgent" / "desktop" / "assets"
APP_NAME = "xSgent"
CLI_NAME = "xsgent-cli"


def _version() -> str:
    text = (ROOT / "src" / "xsgent" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    return match.group(1) if match else "0.0.0"


def _version_tuple(version: str) -> tuple[int, int, int, int]:
    numbers = [int(part) for part in re.findall(r"\d+", version)[:3]]
    numbers += [0] * (3 - len(numbers))
    return (numbers[0], numbers[1], numbers[2], 0)


def _version_info(filename: str, description: str) -> VSVersionInfo:
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=_version_tuple(VERSION),
            prodvers=_version_tuple(VERSION),
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "080404B0",  # 简体中文 + Unicode
                        [
                            StringStruct("CompanyName", "xStreamGent"),
                            StringStruct("FileDescription", description),
                            StringStruct("FileVersion", VERSION),
                            StringStruct("InternalName", Path(filename).stem),
                            StringStruct("LegalCopyright", "xStreamGent"),
                            StringStruct("OriginalFilename", filename),
                            StringStruct("ProductName", "xSgent"),
                            StringStruct("ProductVersion", VERSION),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [0x0804, 1200])]),
        ],
    )


VERSION = _version()
VERSION_INFO = _version_info(f"{APP_NAME}.exe", "xSgent 桌面端")
CLI_VERSION_INFO = _version_info(f"{CLI_NAME}.exe", "xSgent 命令行")

a = Analysis(
    [str(ROOT / "packaging" / "windows" / "launcher.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=[
        entry
        for entry in collect_data_files("xsgent", include_py_files=True)
        if "__pycache__" not in Path(entry[0]).parts and Path(entry[0]).suffix not in {".pyc", ".pyo"}
    ]
    + copy_metadata("pydantic")
    + collect_data_files("tzdata"),
    # 托盘和 WebView2 后端按平台动态加载，显式引入以触发对应的 DLL 收集钩子；
    # multiprocessing.connection 承载 Windows 命名管道会话 IPC。
    hiddenimports=collect_submodules("uvicorn")
    + collect_submodules("tzdata")
    + [
        "pystray._win32",
        "webview.platforms.edgechromium",
        "webview.platforms.winforms",
        "pythonnet",
        "clr_loader",
        "multiprocessing.connection",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "textual",
        "pytest",
        "hypothesis",
        "pyright",
        "ruff",
        "IPython",
        "matplotlib",
        "numpy",
        "pandas",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # 窗口化：双击不弹黑框；服务子进程用 --serve 静默运行
    icon=str(ASSETS / "xsgent.ico"),
    version=VERSION_INFO,
    disable_windowed_traceback=False,
)
cli_exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=CLI_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,  # 控制台 cli：cmd / PowerShell 都能直接运行
    icon=str(ASSETS / "xsgent.ico"),
    version=CLI_VERSION_INFO,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    cli_exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)
