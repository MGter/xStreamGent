"""应用服务层：行模式、TUI、Web 三个前端共用、与界面库无关的逻辑。

分层与依赖规则见 ``docs/designs/0008-layered-architecture-guide.md``：这里只依赖内核、扩展与
基础层，不 import 任何前端；前端之间要共用的东西放到这里，而不是互相 import。
"""
