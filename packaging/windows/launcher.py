"""PyInstaller 打包入口：桌面端与控制台 CLI 共用同一份脚本。

按 exe 名称分发：
- ``xSgent.exe``：桌面壳、服务子进程（``--serve``）与 Windows 沙箱 helper（``--sandbox-helper``），
  由 ``xsgent.desktop.app.main`` 按参数分发；
- ``xsgent-cli.exe``：控制台命令行（等同开发环境的 ``xsgent`` 命令），由 ``xsgent.cli.main``
  执行。Windows 文件名不区分大小写，不能与 ``xSgent.exe`` 同名，因此加 ``-cli`` 后缀。
"""

import sys
from pathlib import Path

CLI_EXE_STEM = "xsgent-cli"


def _is_cli_invocation() -> bool:
    return Path(sys.executable).stem.lower() == CLI_EXE_STEM


if __name__ == "__main__":
    if _is_cli_invocation():
        from xsgent.cli import main as cli_main

        raise SystemExit(cli_main())
    from xsgent.desktop.app import main as desktop_main

    raise SystemExit(desktop_main())
