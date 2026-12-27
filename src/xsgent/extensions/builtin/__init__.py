"""随 xsgent 发布的内置插件。新增内置插件时在 builtin_plugins() 里登记。"""

from __future__ import annotations

from xsgent.extensions.api import Plugin
from xsgent.extensions.builtin.browser import BrowserPlugin
from xsgent.extensions.builtin.container import ContainerPlugin
from xsgent.extensions.builtin.media import MediaPlugin
from xsgent.extensions.builtin.openviking import OpenVikingPlugin


def builtin_plugins() -> list[Plugin]:
    """所有内置插件实例（发现不等于启用：只有配置里写了才会激活）。"""
    return [MediaPlugin(), OpenVikingPlugin(), ContainerPlugin(), BrowserPlugin()]
