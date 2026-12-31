# xStreamGent

**一个本地优先、从零实现的 Coding Agent Harness。** 用 Python 为不确定的 LLM 提供确定性的执行、权限、状态、验证与恢复边界，让模型专注于理解和解决问题，而不是重复承担工程控制逻辑。

xStreamGent 不是模型本身，也不是通用多租户 Agent 服务。它可以连接不同模型，在本地或受控的 SSH 工作区中读代码、修改文件、运行工具、委派任务、验证结果，并保留可追溯的会话与证据。

当前代码版本：**v0.38.0**。新增实际传输 attempt 观测与保守本地计价、进程密钥的实际出站 HTTP JSON 结构前缀比较、逐会话 Trace 流式输出和分支协调辅助收敛；尚未完成崩溃可恢复物理账本、供应商前缀命中证明及原子 Epoch 压缩，生产缓存策略不变。Web 左右默认 340px，空间不足时保持等宽或自动隐藏一侧，主动关开复位，自动缩放保留偏好。性能维护：审计逐行读取与分块落盘、导出取消结算、有限缓存及 CLI 延迟加载；不改变 Web 导出整体额度、脱敏规则或内核架构。本地 Slice 1 首批接入：缓存写入/TTL 计量，未知写价停止费用受控调用；本地前缀变化候选归因，离线 context/calls 诊断与默认关闭的 Perfetto 脱敏导出。完整物理 attempt 计价、经最终 adapter/隐私处理的有效 wire 前缀证明与真实模型 E1 尚待验收。预算 Reserve/Reconcile 已加入仅接收可信上界的预留原语、唯一对账回执与取消/恢复护栏；模型请求仍默认串行事后熔断，未接入无法证明上界的并发路由。已退役根目录 Node 开发预览服务，Python Web 为唯一正式入口；Core 权限解析、提示词与回调、模型池、提问/工作树桥接已归位，普通 direct 回合按需激活分支引擎。v0.37.0 原生 CI 已通过 5/5；v0.37.1 原生 CI 已通过 5/5；v0.37.3 原生 CI 已通过 5/5；v0.38.0 原生 CI 与正式签名发行须分别验收。0047-RC 本机 OS 用户级 HMAC 短码、增量脱敏与严格分享合成回归已接入；在线代理仍属实验性、默认关闭，新配置保留内网 IPv4/IPv6，Project 独立开关。详见 [0047-RC 实施记录](docs/designs/privacy-rc-v2.2-implementation.md)。Web UI 首轮按 [UI 设计与交互契约](docs/architecture/web-ui-contract.md) 整治：自适应三栏宽度、移动触控与抽屉键盘隔离、设置六组及工具分区、危险操作一致确认。完整视觉门禁和报告工作区迁移仍待后续。长任务可靠性阶段 LRO-01–18 已接入本地代码，包括封存/解封存事务与分段、取消结算、更新暂存回收、调度真实状态、IPC 回执、评测续跑防混、缓存代际与可续扫描；原生平台与正式发布须独立验收。Web 更新中心增加手动检查的 Stable / Preview / Source 三渠道；完整受管启动器支持独立目录部署与启动失败恢复，旧 bootstrap 需一次性验签刷新。源码工作树不在运行期间原位修改。受管 Linux 可通过 `xsgent update` 进入同一更新中心（CLI 与 Web：共享本机鉴权、事务、监督器）；旧 bootstrap 必须经正式签名验证迁移，完整发行验收另行开展。审计导出支持分阶段、无预设整体额度、真实进度、后台重连/取消、已完成 ZIP 本机留档与手动清理；普通及归档会话的确认删除、受管安装本机代理修复已接入；0047 统一脱敏、可选 LLM 隐私代理（默认关闭）、Project 标题脱敏及 Web 工具统计已在 v0.28.2 交付。非 direct 编排仍处于候选阶段，真实模型评测未执行。下一阶段见 [0048—0051 实施路线图](docs/designs/0048-evidence-first-roadmap-PLAN.md)。

**设计方向（候选）**：建设面向 LLM 特性的确定性执行内核，而非复制传统操作系统。见 [LLM 原生内核第一性设计](docs/designs/event-driven-execution-kernel-PLAN.md)、[loop 收敛](docs/designs/loop-core-consolidation-PLAN.md) 与 [Trace/预算/缓存与极简诊断实施计划](docs/designs/event-driven-trace-cache-implementation-PLAN.md)。实现与验收状态以 [current-status.md](docs/current-status.md) 为准。

## 快速开始

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/MGter/xStreamGent.git
cd xStreamGent
uv sync --locked
uv run xsgent --help
```

配置模型（以下使用 OpenAI 兼容接口示例；密钥仅保存在本机，不提交到仓库）：

```toml
# ~/.xsgent/config.toml
api = "openai-chat"
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini"
```

通过环境变量 `XSGENT_API_KEY` 提供密钥，也可以使用本地配置文件或设置界面管理模型来源。支持 OpenAI Chat Completions、OpenAI Responses、Anthropic 和 Gemini 接口形式；具体能力仍取决于选择的模型与网关。

```bash
uv run xsgent run --permission read-only "理解这个仓库的架构"
uv run xsgent chat
uv run xsgent tui
uv run xsgent web
```

若希望在任意项目目录使用命令：

```bash
uv tool install --editable .
xsgent --help
```

安装完成后进入目标项目目录运行 `xsgent`。修改依赖或入口后执行 `uv tool install --reinstall --editable .`。

详细安装、配置、模型来源、快捷键与部署方式见[使用手册](docs/usage.md)。

## 现有能力

| 领域 | 当前能力 |
|---|---|
| 执行内核 | 自实现流式 Agent 循环、结构化工具调用、有限重试和预算、工具异常分类、后台任务与取消 |
| 工作区 | 文件读写/精确编辑、搜索、文件状态与版本检查、符号导航和可选 LSP、SSH 远程执行 |
| 状态与恢复 | JSONL 会话、上下文压缩、项目指令快照、Git checkpoint/worktree、显式恢复与对账 |
| 权限与约束 | 文件工具路径检查、系统写入沙箱、审批与作用域写授权；可显式请求严格隔离与独立网络控制，能力不足拒绝执行 |
| 分支协作 | 统一 Branch Engine、任务派发、上下文隔离、信号/分支树、独立评审、组合验收与合并队列 |
| 交付验证 | 项目检查、测试与结构化验收证据、成功宣称门禁、失败复现、可选变异测试 / bisect / ddmin 等工具链 |
| 扩展 | MCP、skills、插件、hooks、按需加载的开发工具适配 |
| 观察与评估 | 审计、用量/费用估算、回合统计、可重复评测及失败回归 |

不是每次任务都需要分支、搜索、审计、变异测试或完整验证流程。核心机制保证边界；简单任务默认走短链路，复杂机制按需要启用。

## 四种使用入口，共用一套内核

| 入口 | 适用方式 |
|---|---|
| `xsgent run "任务"` / `xsgent chat` | 命令行单次任务与交互；支持脚本集成、标准 JSON 输出 |
| `xsgent tui` | Textual 全屏终端，可浏览会话、文件、Git、终端与分支状态 |
| `xsgent web` | 浏览器操作同一个 Harness；默认本机地址 `127.0.0.1:5080`，通过配对票据或令牌鉴权 |
| `xsgent-desktop` | Windows 桌面启动器、托盘和本地 Web 服务；可构建安装包 |

```bash
xsgent chat -c                            # 继续当前目录最近会话
xsgent resume <session-id>                 # 恢复指定会话
git diff | xsgent run --permission read-only "审查改动" -
xsgent run --output-format json "总结项目" # stdout 为单个 JSON 对象
xsgent run --output-schema schema.json "生成结构化结果"
xsgent remote check user@host:~/repo       # SSH 连接及只读自检
xsgent run --remote user@host:~/repo "查看测试失败原因"
```

Web 外观：顶栏皮肤菜单或身份头像弹窗中的「管理外观预设」支持 JSON 皮肤与 ZIP 头像组导入、导出、删除自定义包，也可以从本地图片创建头像组。预设存放在 `XSGENT_HOME/presets/{skins,avatars}/<id>/`，无需修改前端代码；删除预设不删除当前已选头像。详见[使用手册](docs/usage.md#web-界面)。

其他控制面：`xsgent sessions`、`xsgent branch --help`、`xsgent worktree --help`、`xsgent audit --help`、`xsgent schedule --help`、`xsgent plugins --help`、`xsgent langs`。

交互模式中的常用命令：

- `/help`、`/tools`：查看实际可用的命令和工具。
- `/permission`、`/model`、`/providers`、`/effort`：权限、模型来源和推理强度。
- `/compact`、`/session`、`/stats`、`/jobs`：上下文、会话、统计与后台任务。
- `/plan <目标>`：只读方案规划。
- `/branch`：分支树与信号；`/swarm <目标>` 是统一分支引擎的多分支协作预设，不是另一套引擎。
- `/goal <条件>`：长任务推进，可暂停、恢复、设置预算；`/goal <条件> --check "<命令>"` 使用确定性验收，`--verify-mode check-then-llm`（放在 `--check` 前）增加语义复核。
- `/checkpoints`、`/history`、`/rewind`：检查点与恢复；使用前确认恢复范围。

## 架构与设计原则

```text
L4   CLI / TUI / Web / Windows Desktop     前端
                       ↓
L3   app/                             应用服务、回合与展示
                       ↓
L2   extensions/ / remote/ / terminal.py   扩展与适配
                       ↓
L1   agent/                           Agent 内核、状态、运行时与验证
                       ↓
L0   config / llm / protocols / paths      基础能力
```

- **对外稳定、对内务实。** 工具语义、权限、会话和事件契约优先稳定；内部实现按工程收益调整，不为形式正交引入内部 RPC、通用 DI 框架或重复状态机。
- **机制与策略分离。** 文件身份、执行结算、状态恢复和证据归约由代码负责；任务判断由模型和用户策略负责。
- **能力按需加载。** 多端共享应用服务和内核，平台差异收敛到适配边界；没有实际消费者的能力退出正式发行。
- **证据优先。** 通过测试不意味着任何交付都通过；交付集合、验证范围、代码版本和状态须一致。安全能力缺失或结果不确定时应明确阻断或降级。
- **克制演进。** 不做 SaaS 多租户平台、独立模型服务或插件市场；不为尚未解决的假设问题增加新的通用内核层。不按代码行数决定拆分。

参见[架构总览](docs/architecture/00-总览.md)、[内核架构契约](docs/architecture/kernel-contract.md)、[可信 Harness 工程](docs/designs/0028-trustworthy-harness-engineering.md)。

## 权限与平台边界

默认预设为 `workspace-write`，会话恢复时继承其已保存权限。

| 模式 | 含义 |
|---|---|
| `read-only` | 文件工具不写入；受约束命令可运行但写入被沙箱拒绝 |
| `workspace-write` | 工作区与平台允许的临时目录可写；越界需受控授权 |
| `danger-full-access` | 不使用沙箱和审批，仅用于明确可信的执行环境 |
| `auto` | 可选实验性 LLM 风险评审，默认关闭；并非 OS 沙箱，不等价于安全隔离 |

**兼容写隔离是默认行为，不等同于禁网或宿主数据保密。** Linux 默认 bwrap / Landlock 提供写入约束，Windows 受限令牌、ACL 与 Job Object 为部分强制执行。默认的 `network_mode=deny` 字段不代表兼容模式已阻断网络。

需要严格隔离时：

```bash
xsgent run --permission strict-on "审查这个仓库"
```

交互模式执行 `/permission strict-on`（strict 默认禁网）；`/permission network-allow` 或 `network-deny` 调整网络意图；`/permission strict-off` 明确返回兼容模式。隔离状态随会话保存，普通权限预设切换不会清除 strict。

- Linux bwrap 的严格 profile 已接入实际执行入口并通过原生 CI 测试；能力不足时明确拒绝，不能自动升至 `danger-full-access`。
- Landlock、Windows 受限令牌与实验性 macOS Seatbelt 未验证完整严格隔离，不能执行 strict 请求。macOS 仅显式实验开关启用，未通过真机可用性验收；没有可用后端时受约束命令 fail-closed。
- SSH 远端严格请求须经客户端和宿主的版本与能力校验；旧远端不能满足则拒绝。MCP、用户终端与容器/SSH 启动器有独立信任边界，不由本地 shell 沙箱背书。
- Web 登录者具有实际命令执行能力，默认仅本机监听；对其他设备开放时使用受控网络或 HTTPS，不公开长期令牌。
- 会话日志与审计资料可能含项目敏感信息；运行数据默认存于 `~/.xsgent/`（可由 `XSGENT_HOME` 覆盖）。

当前能力/验证界限见[当前状态](docs/current-status.md)；详细使用、各后端限制与迁移说明见[使用手册](docs/usage.md)和[0036 安全边界](docs/designs/0036-process-environment-and-sandbox-hardening.md)。

## 开发与验证

```bash
uv sync --locked --dev --extra cpp --extra web --extra langs
uv run pytest -q -n auto --dist worksteal
uv run ruff check .
uv run pyright
uv run pytest -q tests/test_layering.py tests/test_architecture_contracts.py
uv run python evals/run.py --dry-run
```

`scripts/verify` 提供 Git 变更感知的增量校验，pytest-testmon 亦可用于本地反馈；二者不能替代合入前全量测试。真实模型评测和 fake/dry-run 区分，不以 mock 结果宣称模型效果。GitHub Actions 校验 Linux 全量与原生 strict 探针、Windows 定向、静态检查和评测 smoke；实际验证范围、测试计数与剩余边界统一记录于[当前状态](docs/current-status.md)。

主要路径：

- `src/xsgent/agent/`：执行内核、工具、状态、Branch Engine、验证与恢复。
- `src/xsgent/app/`：各前端共享的业务逻辑与审计。
- `src/xsgent/{cli.py,tui/,web/,desktop/}`：入口与交互适配。
- `src/xsgent/{extensions/,remote/,protocols/}`：能力扩展与协议适配。
- `tests/`、`evals/`、`scripts/`：回归、评估及构建/验证。

## 文档与维护

- [使用手册](docs/usage.md)：安装、模型来源、配置、权限与入口说明。
- [当前状态](docs/current-status.md)：已实施能力、检验基线、待验证边界与文档地图。
- [需求台账](docs/requirements.md)、[设计决策](docs/decisions/)、[专题设计](docs/designs/)：记录为什么以及怎么实现；早期材料是历史记录，不是当前功能清单。
- [0033](docs/designs/0033-cross-platform-implementation-review.md)、[0034](docs/designs/0034-delivery-verification-runtime-audit.md)：平台与交付质量的未关闭边界。
- [0035 核心职责收敛与渐进重构](docs/designs/0035-core-responsibility-refactor-plan.md)、[0036 安全与沙箱加固](docs/designs/0036-process-environment-and-sandbox-hardening.md)：已部分实施，严格策略主要接线及 Linux 原生验收已通过；兼容/严格语义及首批内部 Git 收口已实施，完整安全边界和核心职责仍待完善。
- [0037 加固与拆解阶段记录](docs/designs/0037-next-stage-hardening-and-core-consolidation-PLAN.md)：网络状态、内部 Git、首批内核与外围拆解已落地。
- [0042 稳定化与证据闭环 PLAN](docs/designs/0042-stabilization-and-evidence-closure-PLAN.md)：真实模型评测、Web 并发及 CAS、Core 恢复、视觉和性能验收；设置 CAS 与受控 Core 恢复已进入生产链路。
- [0043 真实运行经济性与审计可信度 PLAN](docs/designs/0043-runtime-economics-and-audit-correctness-PLAN.md)：脱敏审计驱动的 A01–A18 实施路线，修正计量、缩减固定 Schema、长任务止损、可配模型窗口与编排预设及单因素评测；窗口、工具递延、进度通知及裁剪统计已接线，编排与真实评测仍待验证。
- [真实审计案例库](docs/research/audit-cases/README.md)：0042/0043 工程治理补充，脱敏失败形态、现有与新增回归、评测契约；不保存真实会话。
- [0044 审计分层导出与统一脱敏 PLAN](docs/designs/0044-scoped-audit-export-and-redaction-PLAN.md)：限定会话/时间范围、统计白名单、包内一致别名、统一导出与本机规则管理；安全作用域导出及 Web 预审下载已接线，RSI/choices/traces 专用统计和默认关闭的费用估算开关已接入；v0.31.1 收紧分享脱敏、下载互斥、模型与计量覆盖口径；v0.32.0 支持分阶段后台导出和持久档案。
- [0045 语音与搜索来源管理 PLAN](docs/designs/0045-speech-and-search-sources-PLAN.md)：Web 多账号来源、CAS 保存、显式测试、实时语音听写与草稿保护；真实厂商、实体设备和部分桌面环境仍待专项验收。
- [0046 正式发布、安装器与在线升级 PLAN](docs/designs/0046-release-distribution-and-self-update-PLAN.md)：Linux 受管启动器、签名候选与 Web 升级/回滚；首次正式发布 v0.27.1 已验证，后续版本须独立发布。
- [0047 统一结构化脱敏与隐私代理 PLAN](docs/designs/0047-unified-redaction-engine-and-llm-privacy-proxy-PLAN.md)：运行时默认关闭；启用后模型出口脱敏、本地受控恢复、Project 标题类别与工具面板统计。非文本和未覆盖路径拒绝，不宣称匿名化。
- [0038 Core 收敛 PLAN](docs/designs/0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md)：证据驱动的核心职责收敛、Web 稳定性与真实模型对照基线。
- [0044 练习服务退役](docs/decisions/0044-retire-reference-http-service.md)：此前独立的 HTTP/SSE 练习服务及其部署不再随正式 Harness 发行。Web/Desktop 的正式入口不受影响。

- [长任务工程可靠性复审](docs/research/audit-cases/1230-long-running-operation-reliability.md)：14 个关键执行路径、两项故障注入实证、优先级与回归门禁。

授权：本仓库目前未提供 LICENSE；不要将其视为已经采用某种开源许可证。
