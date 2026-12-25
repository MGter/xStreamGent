"""桌面端（Windows）：后台常驻本地 Web 服务 + 托盘图标 + WebView2 原生窗口。

模块分工：
- ``service``：选端口、拉起/复用/停止 ``xsgent web`` 子进程、健康检查与状态文件。
- ``instance``：单实例互斥量与“再次启动唤起已有窗口”的命名事件。
- ``window``：pywebview（EdgeChromium / WebView2）窗口，关窗口藏到托盘。
- ``tray``：pystray 托盘图标与菜单。
- ``app``：入口，分发桌面壳 / ``--serve`` 服务子进程 / ``--sandbox-helper`` 三种模式。
"""
