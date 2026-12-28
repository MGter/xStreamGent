# xStreamGent 内核架构契约（7 子系统分层规范）

本文档定义 xStreamGent Coding Agent 内核的硬边界、单向依赖规则与代码准入/淘汰基准。所有合入内核层的改动都必须遵守本契约。

## 1. 设计铁律

1. **内核只管机制，策略放用户态（Mechanism, not policy）**：内核提供与模型代际无关的物理护栏（一致性校验、上下文压缩、预算边界、权限沙箱、结构化交接），不为特定版本模型的短期弱点硬编码复杂微操。
2. **单一真相源（Single Source of Truth）**：每种运行时状态只能归属一个子系统（例如文件读缓存与已读账本统一归属 `WorkspaceVFS`，禁止在 `loop.py` 中维护影子字典）。
3. **严格单向依赖（DAG）**：只有 `1. Scheduler` 可以编排其他子系统；其余 6 个子系统严禁反向导入 `xsgent.agent.loop`、`xsgent.web` 或 `xsgent.cli`（由 `tests/test_kernel_contracts.py` 在 CI 中自动做 AST 检查）。
4. **策略开关生命周期**：任何 `observe` 实验策略观察满 20–30 个真实 session 后，必须用审计数据裁决——有效则转正为默认行为并删掉开关，无效则直接删代码，禁止永久堆叠僵尸开关。

## 2. 三条内核主线与北极星指标

| 主线 | 核心命题 | 硬基准指标 |
| :--- | :--- | :--- |
| **主线一：上下文单调收敛** | 每烧掉 1 个 token 必须换来新信息或向交付推进 | `wasted_read_rate`、单任务有效 token 消耗、`shortened_tools` 生效比例 |
| **主线二：执行闭环自愈与可验证** | 程序能确定的事不让模型猜；宣称完成必须有客观证据 | 一次编辑成功率（`R04_EDIT_FRICTION`）、已验证交付率（`verified_pass / total`） |
| **主线三：计算预算有界且无损收口** | 时间、步数、费用、思考深度、子代理并发皆有界；中断必保中间态 | 沉没成本率（超时/晚取消 token 占比）、子代理有效完成率（`completed / total`） |

## 3. 七大内核子系统与职责边界

| # | 子系统 | 对应包/接口 | 管什么 | 不管什么 |
| :--- | :--- | :--- | :--- | :--- |
| 1 | **Scheduler & Budget** | `loop.py` + `kernel.budget.BudgetController` | 回合状态机、子代理调度、步数/费用上限、思考深度自适应调频、软超时交接 | 消息裁剪细节、文件去重、具体工具执行、审批 UI |
| 2 | **Context Pipeline** | `kernel.context_pipeline.ContextPipeline` | 请求视图组装、旧工具输出滚动压缩、超阈值 Compaction、子代理共享已读摘要 | 原地修改 `session.messages`、网络传输、工具执行 |
| 3 | **VFS & ReadCache** | `kernel.vfs.WorkspaceVFS` | 工作区文件权威账本（mtime/size/SHA-256）、写前校验与锚点快照自愈、同会话重复读/子范围短路、路径级写失效与按 `call_id` 驱逐 | 沙箱越界审批、消息组装 |
| 4 | **Tool Runtime** | `ToolRegistry` + `ToolRuntime` | 工具 Schema 注册、参数校验、只读并发/写串行调度、超时取消、错误分类 | 权限策略裁决、特定 MCP/LSP/Web 驱动业务 |
| 5 | **Security & Approval** | `ApprovalService` + `SecurityGate` | 路径围栏、沙箱执行策略、命令分级、允许规则匹配、越权冒泡审批 | 工具具体实现、离线权限日志挖掘 |
| 6 | **Transport & IPC** | `LLM` / `ModelPool` + `ModelTransport` | Provider 流式传输、重试降级、按次传参的思考强度、用户插话/硬打断、父子信箱 | 提示词拼装、上下文压缩 |
| 7 | **Telemetry & Hooks** | `Session.record_telemetry` + `HookRunner` | 生命周期只读探针事件与外部 Hook 挂载点 | 多会话聚合、诊断打分、UI 报表 |

## 4. 用户态（Userspace）边界

以下能力全部归属用户态，**严禁反向耦合进内核主循环**：
- **应用程序**：Skill、专家角色模板、领域工作流。
- **配置文件（`/etc`）**：`AGENTS.md`、`CLAUDE.md`、`.xsgent/rules/*.md`、`.xsgent/verify.json`。
- **诊断工具（`top` / `perf`）**：`/doctor`、`/skill-doctor`、`/fewer-permission-prompts`、审计导出器。
- **外壳与桌面（Shell / DE）**：CLI 渲染、Web UI、右侧实时 Diff 面板。

## 5. 渐进拆解路线

1. **阶段 1（契约与护栏）**：落地 `docs/architecture/kernel-contract.md`、`src/xsgent/agent/kernel/contracts.py` 与 AST 边界测试。
2. **阶段 2（VFS 统一）**：抽离 `WorkspaceVFS`，消灭 `loop.py` 中的影子 `_read_cache`。
3. **阶段 3（内存与预算抽离）**：抽离 `ContextPipeline` 与 `BudgetController`，把滚动压缩、视觉降级、双向思考调频与超时收口从 `loop.py` 解耦。
4. **阶段 4（无状态传输与工具总线）**：将 `reasoning_effort` 改为 `stream_turn` 每次调用入参，并抽离 `ToolRuntime` 与 `SecurityGate`。
