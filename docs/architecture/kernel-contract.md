# xStreamGent 模块化内核架构契约（七个逻辑职责）

本文档定义 xStreamGent Coding Agent **进程内模块化内核**的职责边界、依赖红线与评估基准。本契约的定位是**模块化架构约束**，而非微内核插件体系：不引入内部 RPC，不为尚未出现的需求提前造框架，拆分的唯一目的是降低复杂度与提升确定性。

## 1. 设计铁律

1. **内核管机制，策略放用户态**：内核承担与模型代际无关的确定性工作（文件一致性校验、上下文组装与压缩、工具执行与自愈、权限沙箱、无状态模型请求），让模型理解更少规则、获得更强能力。
2. **只按真实多实现抽 Protocol**：仅在确实存在多种实现或需要替换的位置（模型 Provider、`ToolDriver`、预算策略）定义 `Protocol`；其余模块一律使用普通类与不可变值对象。
3. **单一真相源与状态正交**：
   - `WorkspaceState` 统一管理工作区文件状态与读缓存，但**显式区分两个正交状态**：**磁盘快照有效性（`disk_valid`）**与**模型上下文可见性（`in_context`）**——磁盘未变不代表模型仍记得，只有两者同时为真才允许重复读短路。
   - **Telemetry（被动观察、非阻塞、失败静默）** 与 **Hooks（主动控制、可阻塞/改写决策、有超时边界）** 严格分离。
   - **`BudgetController` 不感知文件状态或子代理 `Session`**：预算只输出决策（继续 / 软收口 / 硬终止 / 思考档位），超时交接由调度层执行。
4. **单向依赖红线（DAG）**：`src/xsgent/agent/kernel/` 下任何模块严禁反向导入 `xsgent.agent.loop`、`xsgent.web` 或 `xsgent.cli`（由 `tests/test_kernel_contracts.py` 在 CI 中做 AST 检查）。
5. **策略开关生命周期**：任何 `observe` 实验开关观察满 20–30 个真实 session 后，用审计数据裁决——有效则转正并删开关，无效则直接删代码。

## 2. 衡量基准（结果导向，不追行数 KPI）

不以 `loop.py` 缩到多少行作为衡量标准，只看四项真实运行结果：
- **模型调用次数与有效 Token 消耗**（是否减少无效往返与重复搬运）；
- **重复读取率与无效执行率**（`wasted_read_rate`、`DEDUP_HIT`、`shortened_tools`）；
- **错误恢复确定性**（编辑摩擦一次自愈率、`verified_pass / total_tasks`）；
- **预算沉没成本率**（超时/晚取消白烧 token 占比、子代理有效交接率）。

## 3. 七个逻辑职责与模块取舍

| # | 逻辑职责 | 落地定位 | 职责边界 |
| :--- | :--- | :--- | :--- |
| 1 | **Scheduler & Budget** | `loop.py`（编排）+ `kernel.budget.BudgetController` | 预算作为独立策略输出继续/收口/终止与思考档位；不建独立调度框架，预算不碰文件账本 |
| 2 | **Context Pipeline** | `kernel.context_pipeline.ContextPipeline` | 统一上下文构建、旧工具输出滚动压缩、硬预算裁剪与视觉降级入口（不原地改历史） |
| 3 | **WorkspaceState** | `kernel.workspace_state.WorkspaceState` + `FileStateTracker` | 统一文件状态与读缓存管理，显式分离 `disk_valid` 与 `in_context`；暂不造通用 VFS |
| 4 | **Tool Runtime** | `kernel.tool_runtime.ToolRuntime` + `ToolRegistry` | **重点建设**：统一工具执行、参数/路径校验、自愈闭环、缓存联动与确定性错误分类 |
| 5 | **Security & Approval** | `kernel.security.SecurityGate` + `ApprovalService` | 独立权限规则裁决、审批冒泡与沙箱策略边界，绝不因轻量化而弱化 |
| 6 | **Transport & IPC** | `llm.py`（请求级无状态参数）+ 按需演进的信箱/连接池 | Provider 适配保留，`reasoning_effort` 等参数请求级无状态透传，避免共享可变状态 |
| 7 | **Telemetry & Hooks（分离）** | `Session.record_telemetry`（被动） / `HookRunner`（主动） | 轻量事件接口与独立钩子控制面，不建设复杂事件总线 |

## 4. 用户态（Userspace）边界

以下能力全部留在用户态，不反向耦合进内核主循环：
- **应用程序**：Skill、专家角色、领域工作流；
- **配置文件**：`AGENTS.md`、`CLAUDE.md`、`.xsgent/rules/*.md`、`.xsgent/verify.json`；
- **诊断工具**：`/doctor`、`/skill-doctor`、`/fewer-permission-prompts`、审计导出器；
- **交互外壳**：CLI、Web UI、右侧实时 Diff 面板。

## 5. 第一阶段聚焦三件事

1. **合并重复的文件状态和缓存管理**（`WorkspaceState`，显式分离磁盘有效性与上下文可见性）；
2. **抽离工具执行、校验及权限控制**（`ToolRuntime` + `SecurityGate`）；
3. **模型调用参数请求级无状态化**（`LLM.stream_turn(..., reasoning_effort=...)`）。

## 6. 运行时边界与证据准入

- **读缓存**：先完成参数校验，只有已实际返回且未截断的行范围才能作为上下文证据；磁盘版本与上下文可见性任一失效时重新读取。远端未回传可靠行范围时不启用此优化。
- **模型传输**：每次流启动时冻结模型路由、推理强度和 SDK 重试配置；心跳不会取消在途读取，关闭或取消时回收待处理任务。模型档位的遥测记录实际请求参数。
- **验证证据**：版本探测和正式检查统一走权限沙箱；检查前后候选快照不一致时结论未知、不更新基线。必需 pytest 验收必须报告实际通过的测试（零执行或全部跳过不能自动放行）。
- **费用守卫**：`--max-budget-usd` 是已知 USD 费用的准入与事后熔断阈值，不是服务端账单硬上限。预算账本由本次运行中的模型调用共享；预算模式串行准入，未知用量或价格时停止继续，保留已产生的结果。单次调用、服务端重试、未报告费用等仍可能使实际账单超过阈值。
- **上下文预算**：配置值作为裁剪目标；模型目录已知窗口时计入工具 Schema 和输出预留。不可裁剪输入超限显式报告，不以删掉用户原文伪造预算通过。
