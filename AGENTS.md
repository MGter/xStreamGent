# AGENTS.md

## 项目
`xsgent`：从零实现的命令行编码 agent（Python ≥ 3.12，src 布局）。入口 `xsgent.cli:main`（`pyproject.toml` 的 `[project.scripts]`）。正式 Web 为 `xsgent web`；独立 HTTP 练习服务已退役（决策 0044），不新增游离于 Harness 的发布入口。

## 架构红线与改动对应表
- **稳定契约、内部务实演进**：遵循 `docs/architecture/kernel-contract.md`；公开工具语义、权限及持久化/事件契约保持兼容，内部普通类可重构。以明确状态归属、安全不变量和配对评测约束优化，不为形式正交引入框架。
- **模型可见接口以 LLM 的理解与执行为出发点**：脱敏短码、工具 schema/返回、错误提示、上下文快照与协议反馈均优先使用可验证的清晰语义并保留安全语法骨架，优化 token 与工具参数复述准确率，而非按人类缩写习惯设计；隐私、安全权限、协议合法性与 Core 确定性是不可突破的前置约束。
- **LLM 原生内核而非复制 OS**：设计须从模型的不确定性、有效上下文、缓存前缀、Token/USD 成本、远程流式 I/O 和工具副作用等真实规律推导；安全、正确性及任务通过率是硬门禁，预算与缓存是性能裁判。参见 [第一性设计](docs/designs/event-driven-execution-kernel-PLAN.md) 和 [审定实施手册](docs/designs/event-driven-trace-cache-implementation-PLAN.md)；候选设计不自动获得实施授权。
- **分层单向依赖（L0 → L1 → L2 → L3 → L4）**：L0（`paths`/`config`/`llm` 等）不得 import L1+；`agent/`（L1）不得 import `app/`/`extensions/`/`cli`/`tui`/`web`；`app/`（L3）不得 import UI 层；`tui/` 与 `web/` 不得互相导入。
- **UI 设计契约（必读）**：新增或修改 Web/Desktop 界面前必须阅读 [Web UI 设计与交互契约](docs/architecture/web-ui-contract.md)，先选择正确入口、容器与操作层级，复用组件/语义 token，验证桌面与移动、键盘、皮肤及异步状态；PR 按第 10 节验收，禁止新增无依据的样式和交互例外。
- **单一数据源**：核心会话/命令/设置/权限/分支逻辑归属 L1/L3，CLI / TUI / Web / Desktop 四端不各自实现平行业务逻辑。
- **债务白名单只减不增**：`tests/test_layering.py` 中 `KNOWN_R1_DEBT` / `KNOWN_R3_DEBT` / `KNOWN_R4_DEBT` 严禁新增条目；清除存量依赖后须同步删条目。
- **改动 → 必跑守卫**：
  - 改 `src/xsgent/app/`、`agent/`、`tui/`、`web/`、`config.py`、`persona.py` → 必跑 `uv run pytest -q tests/test_layering.py`
  - 改 `permissions.py`、`settings.py`、`renderer.py`、`agent/branch/engine.py` 等共享核心层 → 改前先列下游消费点与受影响测试；并行委派时默认开 `branch_spawn(verify=true, acceptance=...)`
  - 改版本号或新增 `docs/designs/` / `docs/decisions/` → 同步核对 `pyproject.toml` 与 `src/xsgent/__init__.py`，且编号不得撞车

## 目录
- `src/xsgent/paths.py`：L0 基础路径（`xsgent_home()`）与身份环境变量常量（打破 `config ↔ persona` 循环依赖）。
- `src/xsgent/app/`：L3 应用服务层，供 CLI/TUI/Web 共用（`turns.py` 回合编排、`commands.py` 斜杠命令、`branch_tree.py` 只读 worktree 分支树聚合、`git_graph.py` Git 历史泳道、`settings.py` 两阶段原子设置保存、`preferences.py` 界面偏好、`providers.py` 模型来源、`renderer.py` 渲染协议、`scheduler.py` 调度、`audit/` 审计、`view/` 无 UI 依赖的展示辅助含 `stats_view.py`）。
- `src/xsgent/cli.py`：CLI 入口与行模式交互循环（斜杠命令与回合编排委托 `xsgent.app`）。
- `src/xsgent/agent/`：L1 内核（`loop.py`、`tools.py`、`workspace.py` `WorkspaceBackend` 协议、`search_tools.py`、会话、权限/沙箱、统一分支协作、目标验收、压缩、统计等）。
- `src/xsgent/tui/`：Textual TUI（`app.py`、`widgets.py`、`screens.py`、`renderer.py` …）。
- `src/xsgent/desktop/`：Windows 桌面端（`app.py` 入口含 `--serve`/`--sandbox-helper`、`service.py` 后台服务管理、`instance.py` 单实例、`tray.py` 托盘、`window.py` 可选 WebView2 窗口）。
- `packaging/windows/`：PyInstaller spec、NSIS 安装脚本与图标生成脚本（`scripts/build-windows.ps1` 构建）。
- `src/xsgent/web/`：`xsgent web` 浏览器界面（`server.py` 认证与传输、`hub.py` 会话与操作、`static/` 无构建步骤的前端，`static/vendor/` 是第三方库，不手改）。
- `src/xsgent/terminal.py`：TUI 与 Web 共用的 PTY 终端后端。
- `src/xsgent/extensions/`：扩展层（插件、skill、hooks、MCP 客户端）。
- `src/xsgent/remote/`：`--remote` 经 SSH 映射远端工作区。
- `tests/`：pytest 测试（`test_tui.py` 以无头 Textual `run_test` 驱动 TUI，`test_layering.py` 静态分层守卫，`test_architecture_contracts.py` 版本/文档编号/branch 包导出单源契约，`test_settings_atomic.py` 原子设置测试）。
- `scripts/`：`package.sh` 打包、`install.sh` 随包分发的安装脚本。
- `evals/`：评测任务与运行脚本 `evals/run.py`。
- `docs/`：需求、架构总览（`architecture/`）、决策（`decisions/`）、设计（`designs/`）、调研（`research/`）。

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
- 架构/行为决策记录在 `docs/decisions/`（编号递增）与 `docs/designs/`。 功能与权限行为变更必须同步更新 `README.md`、`docs/usage.md` 及 `docs/current-status.md` 的相关事实与验证基准；历史审核和决策不覆盖原始证据，未实施事项记录于计划，原生 skip 不得当作通过。
- 版本号采用 SemVer 维护：`pyproject.toml` 与 `src/xsgent/__init__.py`（`__version__`）保持同步，功能升级递进 minor、修复与打磨递进 patch。
- 修改共享层/公共协议前，先用 `explorer` 或符号工具枚举下游消费点、调用链与受影响测试，避免局部通过而破坏下游。
- **大文件止血**：不继续向超长文件（`agent/loop.py`、`agent/session.py`、`agent/output_filter.py`、`agent/tools.py`）堆叠新特性，新能力拆入独立模块；编辑超长文件优先用 `outline` / `read_symbol` 定位。

- **长任务工程门禁**：新增/修改长耗时、有副作用或不可廉价重试的任务，先明确工作单元、阶段进度、唯一权威提交点、取消后真实结算、断点/幂等恢复，以及过程文件所有权与清理；分别注入中断/异常/重启/并发写者验证。短小纯读取保持直接调用，不为形式统一建任务系统。详见 `docs/research/audit-cases/1230-long-running-operation-reliability.md`。
