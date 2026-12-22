# AGENTS.md

## 项目
`xsgent`：从零实现的命令行编码 agent（Python ≥ 3.12，src 布局）。入口 `xsgent.cli:main`（`pyproject.toml` 的 `[project.scripts]`）。

## 目录
- `src/xsgent/cli.py`：CLI 入口与斜杠命令表 `SLASH_COMMANDS`、参数候选 `_slash_candidates`。
- `src/xsgent/agent/`：agent 循环（`loop.py`）、工具（`tools.py`、`search_tools.py`）、会话、权限/沙箱、子代理、蜂群、目标验收、压缩等。
- `src/xsgent/tui/`：Textual TUI（`app.py`、`widgets.py`、`screens.py`、`renderer.py` …）。
- `src/xsgent/web/`：`xsgent web` 浏览器界面（`server.py` 认证与传输、`hub.py` 会话与操作、`static/` 无构建步骤的前端，`static/vendor/` 是第三方库，不手改）。
- `src/xsgent/terminal.py`：TUI 与 Web 共用的 PTY 终端后端。
- `src/xsgent/extensions/`：扩展层（插件、skill、hooks、MCP 客户端）。
- `src/xsgent/remote/`：`--remote` 经 SSH 映射远端工作区。
- `tests/`：pytest 测试（`test_tui.py` 以无头 Textual `run_test` 驱动 TUI）。
- `scripts/`：`package.sh` 打包、`install.sh` 随包分发的安装脚本。
- `evals/`：评测任务与运行脚本 `evals/run.py`。
- `docs/`：需求、决策（`decisions/`）、设计（`designs/`）、调研（`research/`）。

## 常用命令（在仓库根目录，uv 环境）
- 测试：`uv run pytest`（可加文件/用例，如 `uv run pytest tests/test_tui.py`）
- Lint：`uv run ruff check .`
- 类型检查：`uv run pyright`
- 运行：`uv run xsgent run "..."`
- 评测：`uv run python evals/run.py`

## 约定
- 格式化/检查以 `pyproject.toml` 为准：ruff `line-length = 100`，规则 `E,F,I,UP,B,SIM,RUF`（忽略中文标点相关的 `RUF001-003`）；pyright `standard` 模式，覆盖 `src` 与 `tests`。
- pytest 配置 `asyncio_mode = "auto"`，异步测试无需 `@pytest.mark.asyncio`。
- 代码与测试普遍使用完整 type hints，文件开头常带 `from __future__ import annotations`。
- 注释、docstring、用户可见文案用中文；测试命名描述行为，`test_tui` 中用例常带中文 docstring。
- 架构/行为决策记录在 `docs/decisions/`（编号递增）与 `docs/designs/`。
