"""扩展层：插件与 MCP 传输。设计见 docs/designs/0005-extensions-and-plugins.md。

依赖方向只能向下：核心（xsgent.agent）不 import 本包；传输层（mcp_client）不认识
任何具体产品；插件只通过 PluginContribution 影响系统。
"""
