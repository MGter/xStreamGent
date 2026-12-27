"""PyInstaller 打包入口：桌面端与控制台 CLI 共用同一份脚本。

按 exe 名称分发：
- ``xSgent.exe``：桌面壳、服务子进程（``--serve``）与 Windows 沙箱 helper（``--sandbox-helper``），
  由 ``xsgent.desktop.app.main`` 按参数分发；
- ``xsgent-cli.exe``：控制台命令行（等同开发环境的 ``xsgent`` 命令），由 ``xsgent.cli.main``
  执行。Windows 文件名不区分大小写，不能与 ``xSgent.exe`` 同名，因此加 ``-cli`` 后缀。
- 内部冻结 helper 参数（``--sandbox-helper`` / ``--regex-helper``）优先级高于 exe 名称分流，
  确保 ``xsgent-cli.exe`` 通过 ``sys.executable`` 自调用 helper 时不会误入 Click CLI。
"""

from __future__ import annotations

import sys
from pathlib import PureWindowsPath

CLI_EXE_STEM = "xsgent-cli"


def _is_cli_invocation(executable: str | None = None) -> bool:
    return PureWindowsPath(executable or sys.executable).stem.lower() == CLI_EXE_STEM


def _is_internal_helper(raw: list[str]) -> bool:
    return raw in (["--regex-helper"], ["--ssh-askpass"]) or (
        bool(raw) and raw[0] == "--sandbox-helper"
    )


def dispatch(argv: list[str] | None = None, executable: str | None = None) -> int:
    """按参数与 exe 名称分发到内部 helper、控制台 CLI 或桌面壳。"""
    raw = list(sys.argv[1:] if argv is None else argv)
    if _is_internal_helper(raw):
        from xsgent.desktop.app import main as desktop_main

        return desktop_main(raw)
    if _is_cli_invocation(executable):
        from xsgent.cli import main as cli_main

        result = cli_main() if argv is None else cli_main(args=raw)
        return int(result) if isinstance(result, int) else 0
    from xsgent.desktop.app import main as desktop_main

    return desktop_main(raw)


if __name__ == "__main__":
    raise SystemExit(dispatch())
