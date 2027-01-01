# xStreamGent

**本地优先的 Coding Agent Harness：让 LLM 负责判断，让内核负责可靠执行。**

连接你选择的模型，在本地或 SSH 远程工作区中阅读代码、排查问题、修改文件、运行测试，并保留可审查的执行证据。CLI、TUI、Web 和 Windows Desktop 共用一套执行内核。

[快速开始](#快速开始) · [核心能力](#核心能力) · [安全边界](#安全边界) · [使用手册](docs/usage.md) · [当前状态](docs/current-status.md)

| 版本 | 状态 |
| --- | --- |
| [v0.30.0 正式 Release](https://github.com/MGter/xStreamGent/releases/latest) | 已发布的稳定安装包 |
| **v0.43.4** 开发主线 | 移动端消息滚动/输入区分离、实时统计胶囊与触控边界；真实评测模型锁定、隔离运行时过程文件、失败归因及策略比较门禁； 移动端输入区紧凑布局与触控、权限状态改进； 新增十题日志与系统排障专项（共 46 题）；C++ 评测隔离、严格独立验收回执与证据诊断，尚未正式发布；上一评测基线 [v0.40.0 CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52894039760) |

## 快速开始

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。下面是从源码体验开发主线的最短路径。

```bash
git clone https://github.com/MGter/xStreamGent.git
cd xStreamGent
uv sync --locked
uv run xsgent web
```

Web 默认监听本机 `127.0.0.1:5080`，首次可在设置中添加模型来源。也可直接使用 CLI：在本机安全设置 `XSGENT_API_KEY`，按需设置 `XSGENT_BASE_URL` 和 `XSGENT_MODEL`，再运行：

```bash
uv run xsgent run --permission read-only "解释这个仓库的架构"
uv run xsgent chat
uv run xsgent tui
```

模型接口支持 OpenAI Chat Completions、OpenAI Responses、Anthropic 和 Gemini；实际能力取决于所选模型和网关。密钥不要写入仓库。

在其他项目目录使用时，可在本仓库根目录执行 `uv tool install --editable .`，然后进入目标项目运行 `xsgent`。正式安装包与受管 Linux 更新、Windows 安装、模型配置和系统依赖详见[使用手册](docs/usage.md#安装与分发)。

## 核心能力

| 能力 | 为什么有用 |
| --- | --- |
| **确定性执行** | 流式工具调用、审批、工作区边界、取消和失败恢复由内核处理，不依赖模型记得每条工程规则。 |
| **可信交付** | 文件版本与 Git 检查点、项目测试、结构化验收证据、成功宣称核对；验证范围和代码状态可追溯。 |
| **本地隐私** | 审计导出支持统一脱敏、明确会话与时间范围；可选 LLM 隐私代理在本地遮盖与受控还原，默认关闭。 |
| **可观测性** | 区分上下文窗口与累计 Token，观察缓存命中、缓存写入价、物理请求与费用覆盖率，支持离线诊断及 Trace 导出。 |
| **复杂任务协作** | 可选 Branch Engine、上下文隔离、Git worktree、信号、评审和合并队列；简单任务默认 direct，不为每次对话激活多 Agent。 |
| **扩展与远程工作** | MCP、Skills、插件、Hooks、符号导航、可选 LSP 和 SSH 工作区适配，按需使用开发工具链。 |

更完整的性能、经济性、平台及恢复验收以[当前状态](docs/current-status.md)为准。不以测试通过或机制数量代替真实任务解决率。

## 一套内核，四种入口

| 入口 | 适合 |
| --- | --- |
| `xsgent run "任务"` / `xsgent chat` | 单次任务、持续对话、脚本与结构化输出 |
| `xsgent tui` | 全屏终端工作台 |
| `xsgent web` | 浏览器内对话、文件、Git、工具、会话和审计面板 |
| `xsgent-desktop` | Windows 桌面启动器、托盘与本地 Web 工作台 |

Web 支持响应式布局、可导入导出的皮肤与头像预设、审批、工具统计及可恢复审计导出中心。源码及 Python wheel 受管安装可在 Project 列表下方进入独立[评测 Session](docs/usage.md#web-评测-session)，免费预检或显式批准有预算的真实 E1 试点；不会定时自动跑分。四端共用核心语义；生产 Web 不需要 Node 构建链。

一些常用入口：

```bash
xsgent chat -c
xsgent resume <session-id>
xsgent remote check user@host:~/repo
xsgent audit inspect context --session SESSION_ID --format json
xsgent audit inspect calls --session SESSION_ID
xsgent audit bundle --session SESSION_ID --execution-trace --out audit.zip
```

交互模式下使用 `/help` 查看命令；`/plan` 做只读规划，`/goal` 执行有验收条件的长任务。工具与权限的完整说明见[使用手册](docs/usage.md)。

## 架构：机制与策略分离

```text
CLI / TUI / Web / Desktop        L4 交互
            ↓
app/                             L3 应用服务、审计
            ↓
extensions/ / remote/            L2 扩展与适配
            ↓
agent/                           L1 执行、状态、权限、验证
            ↓
config / llm / protocols / paths L0 基础能力
```

设计借鉴操作系统的工程思路，但从 LLM 的不确定性、有限上下文、远程流式 I/O、缓存前缀、Token/USD 成本和工具副作用出发，而不是复制 Linux。对外契约稳定，对内务实演进；状态有明确归属，安全边界不靠提示词，候选机制先测效果再默认化。

[架构总览](docs/architecture/00-总览.md) · [内核契约](docs/architecture/kernel-contract.md) · [UI 契约](docs/architecture/web-ui-contract.md)

## 安全边界

- 默认 `workspace-write` 是兼容写隔离，不等于宿主读隔离或禁网；`read-only`、`danger-full-access` 有不同执行边界。
- `xsgent run --permission strict-on "审查这个仓库"` 显式申请严格隔离。Linux bwrap 严格能力已通过原生 CI；能力不足拒绝执行，不静默降级。Windows、Landlock 和实验性 macOS 后端不能宣称完整 strict。
- SSH、MCP、用户终端等拥有独立信任边界。Web 登录者具备实际执行能力，不要暴露长期令牌或把管理界面公开到不可信网络。
- 模型代理脱敏默认关闭；分享日志应使用受控脱敏导出，但不承诺完全匿名化。会话和配置默认保存在 `~/.xsgent/`（可用 `XSGENT_HOME` 覆盖）。
- 当前费用门禁是串行事后熔断与缺失计价时的拒绝，不是任意模型请求的绝对美元硬上限。

详细说明见[权限与平台限制](docs/usage.md#权限预设)及[0036 安全边界](docs/designs/0036-process-environment-and-sandbox-hardening.md)。

## 当前优先事项

1. **证据闭环**：冻结 E1 真实模型配对评测基线，按任务通过率、每成功任务费用、Token、耗时和失败类型决定做减法。真实 E1 尚未执行，mock / dry-run 不是实际模型效果。
2. **计量和上下文**：补齐崩溃可恢复物理账本；对前缀稳定性和缓存策略独立消融。当前实际出站 JSON HMAC 只提供本地结构证据，不证明服务商实际 KV Cache 命中；生产压缩策略暂不改变。
3. **渐进收敛**：按状态所有权和真实使用频率治理核心与 Web，不追求机械减少行数；多 Agent 新机制、Auto-Memory、网络白名单、MCP/ACP 等按各自证据和需求解锁。

[实施路线图](docs/designs/0048-evidence-first-roadmap-PLAN.md) · [LLM 原生内核设计](docs/designs/event-driven-execution-kernel-PLAN.md) · [Trace 与缓存/预算实施计划](docs/designs/event-driven-trace-cache-implementation-PLAN.md) · [脱敏审计案例库](docs/research/audit-cases/README.md)

## 开发与文档

```bash
uv sync --locked --dev --extra cpp --extra web --extra langs
uv run ruff check .
uv run pyright
uv run pytest -q -n auto --dist worksteal
uv run python evals/run.py --dry-run
```

GitHub Actions 覆盖 Linux、Windows 定向测试、Chromium、静态检查和假模型评测冒烟。增量校验可用 `scripts/verify`，但不能替代全量回归。

- [使用手册](docs/usage.md)：安装、更新、配置、模型、权限及操作。
- [当前状态与版本实施记录](docs/current-status.md)：实际完成、测试基线、历史变更和待办。
- [需求](docs/requirements.md) / [决策](docs/decisions/) / [设计](docs/designs/)：技术演进与取舍，历史设计不代表现有功能。

## 授权状态

本仓库目前未提供 LICENSE，不应将其视为已经采用任何开源许可证。许可证由项目所有者明确决定。
