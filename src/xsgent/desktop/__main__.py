"""支持 ``python -m xsgent.desktop``（开发模式下拉起服务子进程用）。"""

from xsgent.desktop.app import main

if __name__ == "__main__":
    raise SystemExit(main())
