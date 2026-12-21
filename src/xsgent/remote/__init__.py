"""远程工作区：通过 SSH 把工作区工具映射到另一台机器上执行（设计见 docs/designs/0007）。

- ``target``：解析 ``user@host[:port]:/path``。
- ``protocol``：JSON Lines 协议的编码、错误还原与沙箱策略序列化。
- ``host``：在远端运行的工具宿主进程（只依赖 xsgent 本身与 pydantic）。
- ``bundle``：本地打包宿主运行所需的 Python 运行时、xsgent 源码与依赖，并部署到远端。
- ``client``：本地的 ``RemoteWorkspace``，在后台线程里维持一条 SSH 连接。
- ``registry``：把工作区工具的 handler 换成转发到远端的远程注册表。
"""
