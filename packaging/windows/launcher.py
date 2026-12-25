"""PyInstaller 打包入口：等同于 `xsgent-desktop` 命令。

桌面壳、服务子进程（``--serve``）与 Windows 沙箱 helper（``--sandbox-helper``）都是这个 exe，
由 ``xsgent.desktop.app.main`` 按参数分发。
"""

from xsgent.desktop.app import main

if __name__ == "__main__":
    raise SystemExit(main())
