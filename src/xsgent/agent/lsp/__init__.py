"""最小 LSP 客户端与基于 clangd 的 C/C++ 语义导航工具（lsp_definition / lsp_references）。

clangd 在 PATH 里时才注册工具；服务器按需启动，每个工作区一个进程，进程退出时关闭。
"""
