# xStreamGent 内核稳定化与 loop.py 渐进收敛实施手册 v2.0

**状态：可直接实施 PLAN，尚未实施本轮重构**
**代码基准：v0.35.0 / `18ab23137881eaef09f4e9837fbc844db8aa8d69`（2026-12-30）**
**建议归档位置：`docs/designs/loop-core-consolidation-PLAN.md`**（关联原有 0038、0048 48-D、0051-C1；不另占路线图编号。）

本稿替代以 v0.32.1 / 9e8c3fe 为基准的《loop_refactor_implementation_plan.md》。核心原则是以真实状态所有权、运行边界、契约与回归证据为目标，不做机械拆文件。v0.35.0 已推送，原生 CI 4/5，唯一 Linux 失败为通用物理地址脱敏漏网（见审定实施手册 M0），尚未发布正式 Release；不能把本稿视为重构已经完成。

---

## 1. 先确定什么是稳定的内核

xStreamGent 是 Harness，不是通用工作流平台。内核保证“不确定的模型输出在确定的执行边界内运行”。稳定不等于内核代码永远不改，而是对外契约稳定，对内结构可以低成本调整。

### 1.1 五条内核治理铁律

| 原则 | 对 xStreamGent 的实际要求 | 验收手段 |
|---|---|---|
| 稳定对外契约、内部允许重构 | 工具名称、参数、错误码、权限解释、流式事件、会话格式、持久化及 IPC 行为保持兼容；内部普通类/模块不必承诺永久稳定 | 黄金请求、协议契约、历史会话读写、实际客户端 |
| 状态唯一归属 | 每个计数、许可、回合终态、文件版本、分支状态只能有一个有权修改的持有者；UI 只是投影 | 状态机负例、单写者、取消与重启恢复 |
| 机制与策略分离 | Core 提供模型调用、工具运行、审批、预算、持久化与取消的机制；选重轻模型、是否委派、努力档位、自动建议是可选策略 | 默认 direct 路径不激活可选编排；同一机制服务各端 |
| 安全边界失败关闭 | 不能为兼容、性能或 UX 关闭权限检查、沙箱判定、隐私 L1/已签发别名、交付版本检查 | 恶意参数及注入负例、平台矩阵 |
| 数据决定加减法 | E1 前冻结新增庞大机制；有明确性能、成本、解决率或维护摩擦证据再调整 | D0/D1 黄金轨迹、E1 配对、性能统计与回退决策 |

借鉴 Linux 的务实内核观：稳定接口、内部可演进、严格集成和回归，而不是照搬 Linux 的体量、宏内核模型或维护组织。对单人/小团队，治理成本也必须克制，使用现成测试、CI 和发布机制，不再建立一套重量级治理系统。

### 1.2 内核边界：只保护真正的状态所有者

| 状态 | 唯一权威 | 外部允许的行为 | 明确禁止 |
|---|---|---|---|
| 回合重试/计数/终态 | `RoundTransaction`、`RoundSettlement`、`ToolBatchSettlement` | 通过规定入口推进、提交一次 | UI/辅助模块直接改计数或重复结算 |
| 会话消息、验证事实、恢复记录 | Session / SessionStore / 现有持久化 | 写入事件，按版本读快照 | 并列维护另一个消息事实源 |
| 文件版本、读缓存 | WorkspaceState | 通过变更通知失效 | 静默绕开失效、跨版本复用旧结果 |
| 权限、审批、脱敏执行 | PermissionState / SecurityGate / PrivacyExecution | 单次调用的权限/隐私快照与执行前校验 | 跨作用域复用授权、跳过审批或还原未签发别名 |
| 模型调用配置 | 静态 AgentOptions + 运行时实际配置所有者生成的请求快照 | 在调用边界读取当前模型/effort/context | 把初始配置缓存当作当前真实状态 |
| 分支/恢复/预算/生命周期 | BranchEngine（只有实际需要才创建） | 受控协调器命令和查询 | 复制引擎状态；直接从 UI 或 Agent 写内部快照 |
| 模型连接资源 | ModelPool / 调用方明确所有权 | 借用同一池及真实客户端 | 子 Agent 关闭父连接，或每次派生新建并忘记关闭 |
| 流式展示、UI 设定 | 事件投影 / 设置单真源 | 按事件、CAS 更新 | 反向修改 Core 内部状态 |

### 1.3 设计上的 non-goals

- 不设 1500/4400 行等硬 KPI，不创建第二个 Agent 循环、DI 框架、插件总线或万能 Context。
- 不做对外协议破坏性重命名，不顺手调整工具 Schema、系统提示词、模型策略、成本归因。
- 不在本批删除 BranchEngine、WorktreeStore、merge_queue，不强行拆成微服务。
- 不把 direct 等同于永远禁用分支；既有显式分支能力、已有分支恢复及 /swarm 必须保留。真正的严格单 Agent 评测策略是独立概念。
- 不把 fake smoke 或单测通过冒充真实模型 E1 收益，不先做收费模型请求。
- 不在 v0.35.0 仍未完成验收时宣称新的 Release 已稳定。

---

## 2. 当前源码实证、风险和修订后的目标

| 已复核事实（v0.35.0） | 证据定位 | 必须处理 |
|---|---|---|
| loop.py 6239 行；branch/engine.py 3856 行；Agent 已使用 typed 构造器 | `Agent.from_runtime` / `_init_from_runtime` | 不再花力气消灭已经删除的旧 87 参构造器 |
| import loop 即加载 engine 和 router | loop.py:41；branch/__init__.py:8,97；干净进程 sys.modules 实测均为 True | 改 import 链而非仅加局部 import |
| runtime_config.py:27 直接加载 engine 的默认值，且从 branch 包加载 router 默认值 | runtime_config.py:17–27 | 将运行时常量放进轻量叶子或复用现有 models/config，避免多套常量 |
| app/commands.py:26 和 app/turns.py:24 静态导入 engine 的离线读取功能 | 两个 app 入口 | 仅在实际查看历史分支时加载必要功能，或迁出纯读函数；禁止普通入口因审计页面加载运行引擎 |
| 每个主回合直接构造分支引擎，即便没有分支 | loop.py:2688 `_ensure_branch_engine(session)` | 必须修改初始化生命周期。单纯延迟 import 与主循环“零改动”无法同时达到实际执行零加载 |
| `_ensure_branch_engine` 恢复 state、挂 runner/SignalRouter、恢复未结算写者，绑定 session.branch_engine、session.swarm、hard-steer event | loop.py:1972–2073；engine.py:748–862 | 不能把已有恢复延迟到需要第一条新分支工具，否则可能丢失未完成事务/信封 |
| IPC dispatch 启始无条件 ensure engine | loop.py:6140 | 先验证操作是否为受支持 branch/agent 指令；不支持或普通查询不应意外激活可选引擎 |
| 子 Agent 构造已经使用 AgentDependencies/AgentOptions，但依赖当前大量私有属性；effort 可以运行时变化 | loop.py:1849–1970、1448；branch_turn_phases.py:175 | 真实状态所有权迁移，避免冻结初始配置再保留一套可变字段 |
| _next_web_envelope_id、_deliver_web_result、_get_web_async 是 Web 异步工具回投，不是分支协调器私有职责 | loop.py:1774–1808 | 保持 direct 可用，独立信封路径和去重，绝不通过创建 engine 解决普通 Web 结果回传 |
| Prompt 装配含本地文件/项目缓存、远端环境请求、时间与策略快照 | loop.py:797–961、1013–1070 | 不是数学纯函数；迁移不改变 I/O 顺序、缓存条件和字节结果 |

**性能基线注意：** 在 v0.35.0 的开发环境一次干净进程 import loop 约 0.93 秒，engine/router 均加载；该数值仅用于说明实际导入链存在，不是稳定性能门槛或模型延迟结论。PR-0 补测中位数、RSS 和模块列表。

---

## 3. 实施切片与交付顺序

| 阶段 | 独立目标 | 风险 | 准入条件 |
|---|---|---|---|
| PR-0 | 冻结行为证据、失败环境分类、模块/调用路径清单 | 低 | 确认基准 CI 及实际 HEAD |
| PR-1a | 权限解析/请求值对象归位 | 中低（权限敏感） | PR-0；权限负例全绿 |
| PR-1b | Prompt 组装与回调归位，ModelPool 独立资源归属 | 中低 | PR-0；字节级黄金轨迹 |
| PR-2 | 提问、worktree、IPC 桥接归位 | 中 | PR-1；取消/恢复负例 |
| PR-3a | 切断所有常规入口对运行时分支模块的静态导入 | 中低 | PR-2；对入口和构造运行隔离 |
| PR-3b | 真正按需激活引擎，保留恢复、硬转向与权限审批 | 中高 | PR-3a；真实 direct / 首次委派 / 恢复三路径 |
| PR-3c | 迁出子 Agent 派生和分支协调，统一运行时状态来源 | 中 | PR-3b；黄金轨迹与并发结算 |
| PR-4（候选） | 工具执行、审批、遥测回归既有 kernel 模块 | 高 | 以上全绿 + 真实 E1 数据支持 |

优先收益：PR-1/2 减少耦合与阅读噪音；PR-3a/3b 是实际运行时隔离，而不是行数下降。预计净减行数仅供规划，不做验收门槛。

---

## 4. PR-0：冻结能相信的回归基线

**工作项**

1. 在干净工作树记录 `git rev-parse HEAD`、Python/Node、锁文件、平台能力、CI job 结果。v0.35.0 本地全量曾存在 9 个旧基线同样失败的云环境项目（IPC socket 与临时目录 Git），不能将它们当成产品通过；以原生 Linux/Windows job 为最终依据。新回归不能以环境为借口。
2. 建立 AST/运行清单：扫描 Agent、branch、runtime_config、app/turns、app/commands、CLI/TUI/Web 导入链；列所有对 BranchEngine/SignalRouter 的运行时 import、构造、engine.restore_state、close、session.branch_engine、session.swarm、_hard_steer_event 的引用。输出 文件:行号、责任归属、迁移批次。
3. 建立合成黄金轨迹。复用原有 fake model、session fixture、既有测试中的可控模型输出。保存稳定序列：LLM 出站请求（仅模拟数据）；tool_calls/result、审批结论、session/round 终态、持久化版本、运行中插话和分支恢复快照。规范化纯随机请求 ID/时间戳，但不能删掉语义字段。
4. 记录冷启动 import 和真正常规回合的 RSS、elapsed、已加载模块和是否产生非必要分支文件。冷启动每组至少 5 个干净子进程，报告中位/P95、机器与版本，避免一次执行的噪声主导裁决。实际耗时/内存变化先观测；超过同机重复波动区间再归因。
5. 验收夹具覆盖普通读、普通编辑与测试、拒绝、流式取消、硬转向、网络/隐私边界、历史分支恢复和分支启动。固定同一个模拟模型与工具集合，不改 prompt 或 Schema。

建议测试新增 `tests/test_core_import_isolation.py`、`tests/test_core_golden_trajectory.py`；仅包含合成数据。先保留当前已确认的失败断言归因，待相应 PR 修复后转绿；禁止通过新增 skip/白名单宣称完成。

**退出条件**：每个随后 PR 可以单独复现 baseline/after，并明确差异属于预期演进还是回归。无可信基线不进入 PR-3。

---

## 5. PR-1a/1b：权限、Prompt、回调和资源归位

### 5.1 PR-1a 权限与授权请求

迁入 `src/xsgent/agent/grant_requests.py`（或明确属于现有 approval/permissions 的小模块）。保持当前公开名称及 error semantics。

| 原符号 | 新公开符号 | 保留兼容 |
|---|---|---|
| _approval_reason_code | approval_reason_code | 仅旧测试确有依赖时单模块局部别名 |
| approval_denied_message | approval_denied_message | re-export |
| EscalationError / EscalationRequest | 原名 | re-export |
| _is_blocked_grant_dir | is_blocked_grant_dir | 呼叫方使用公开名 |
| WriteGrantRequest / parse_escalation / parse_write_grant | 原名 | re-export |

附带迁移这些函数所需常量（ESCALATION_TOOLS、授权黑名单、justification 长度等）及类型定义；不要把常量复制为两份，也不要误移时间记账 ContextVar。_is_blocked_grant_dir 含平台/环境判断，parse_write_grant 含 root resolve、边界判断；不得改变 Windows 关键目录、联接、只读目录、Temp、缩权 no-op 与互斥参数判定。不能将“抽离”变成新审批机制。

**负例对齐**：空/非法 JSON、成对参数/互斥、不合法 sandbox mode、目录系统黑名单、根路径 traversal、Windows drive 与 reparse point、错误理由、拒绝后无写操作。对原函数和新函数同一输入得到相同结果、错误类型/错误码/消息；跨平台真实测试，不改白名单。

### 5.2 PR-1b Prompt 组装与回调

迁到 `agent/prompt_assembly.py`：project_note、environment_for、workspace_key、sandbox_backend_for、available_tools_for、session_environment、session_instructions、session_persona、session_permission_prompt、compose_system_prompt。保留 `loop.compose_system_prompt` re-export，逐步让 app/commands/turns/Web 调新公开入口。保留原始空值与 _UNSET 哨兵语义，不能在两个模块各定义不同哨兵。

迁到 `agent/callbacks.py`：_ignore_*、_bind_* 公开函数及回调类型别名。迁移 ModelPool 使用既有模型客户端机制，建议 `agent/model_pool.py`（不是无状态 callbacks 模块）。原有 ModelPool 依赖 API re-export；额外工厂创建客户端归池关闭，根客户端不由池关闭，借用父池的子 Agent 不关闭父资源；动态 effort 更新标签保持匹配。

**检查项**
- 同一 input + 模型 provider + 工具列表下，system prompt 及 prefix hash 字节级一致；文件指令删除、persona 改动、手动 compaction、跨轮冻结、不重复读取必须覆盖。
- 远端环境信息失败时保持原有降级行为和日志，不把远端错误误记为本地路径。
- 保持隐私变换在现有模型请求边界，Prompt 模块不额外脱敏或把主密钥放入提示词。
- 保持可选 ModelPool 的工厂、cache key、借用资源关闭顺序；测同模型复用、换 effort、额外模型关闭恰好一次、父子关闭。
- R4 公开契约、模块清单更新；仅保留必要 re-export，不新建多层兼容壳。

---

## 6. PR-2：可选工具桥接归位，不能把耦合搬家

### 6.1 Ask 工具

`_run_ask_user_tool` → 现有 `agent/ask_tool.py` 的公开 `execute_ask_user_tool`，显式传入参数、AskService/handler、回合计数拥有者/结算入口、on_notice、取消状态。优先把 ask_count 留在现有回合状态所有者；若暂用 return (result, updated_count)，必须明确只有调用者在原结算点赋值，异常/取消不会重复增加或遗失。不可把 Agent 整对象传给该函数。

### 6.2 Worktree 桥接

`_run_worktree_tool`、`_close_worktree` → `agent/worktree_bridge.py` 或拥有者已有公开入口。输入仅包含 store、workspace、当前 permission snapshot、执行器、取消/结算回调；输出现有 ToolResult / 状态。WorktreeStore 仍是工作树事实来源；核对 LRO 待结算、lease/generation、失败后回滚、验证失败保留分支，不得为了拆分而改变事务和 cleanup 时序。是否把 store 从 eager 创建改为 lazy 留待后续单独实测，不能让 workspace checkpoint 或已有 worktree 操作变脆。

### 6.3 IPC 桥接

`_ensure_ipc_server` → 现有 `agent/ipc.py` 的公开 factory（支持真实 IPC 的平台），保留 session ID 与 socket 名、owner 协议、错误码、超时、operation id 和幂等回执、清理顺序。只把连接和分发桥接搬到拥有者；合法 branch action 的 engine 接入由 PR-3b 完成；未知 op 不应触发引擎创建。只读分支查询未来可读离线事实，不默默启动执行器。断线/取消不能误报成功；同操作 ID 重试不得重复执行昂贵副作用。

**退出条件**：三类工具通过真实业务入口的旧/新行为比较，审批、暂停、取消、关闭失败、跨进程写者及重启恢复各有针对性回归。不同客户端调用同一责任模块，不平行复制。

---

## 7. PR-3a：完整静态导入隔离

### 7.1 具体修正清单

1. `branch/__init__.py` 保持既有 `__all__`、既有符号访问路径和类型检查；engine/router 类型及重运行符号用模块级 `__getattr__` 显式映射延迟加载。常量、schema、models 可正常直接导出。映射单一真源，未知属性抛 AttributeError。不要使用 `import *` 触发整包加载。
2. `runtime_config.py:27` 的 `DEFAULT_MAX_REVIEW_ROUNDS` 改从实际轻量定义（models）导入。router 默认值移至轻量叶子常量位置，router 与 runtime_config 同源；不要复制数字或让 models 反向依赖 engine/router。TYPE_CHECKING 中保留必要标注。
3. `loop.py:41–79` 常量、枚举、Pydantic args 直接导入轻量 models/schemas；BranchEngine/BranchHandle/BranchTurnResult/SignalRouter 若仅标注启用 TYPE_CHECKING，真实构造 / 返回值构造只在分支路径局部导入。检查 isinstance、runtime annotation 求值、special exception、对象 constructor 等实际使用，不能仅删 import 后以 Any 遮住。
4. `app/commands.py:26`、`app/turns.py:24` 的 `load_branch_graph_offline`、`load_branch_signals_offline` 等依赖真实实现位于 engine.py。两种合法做法：先移动为对应命令局部导入，仅用户明确查分支时触发；或后续将无需运行引擎的离线读取移至现有 ledger/read-only leaf，以旧公开路径 re-export。读历史分支不启动任务，不实例化引擎。
5. `round_phases.py:25` 的 BRANCH_SPAWN_TOOL 取 schema leaf；`branch_turn_phases.py` 本身仅分支入口按需加载，内部 engine/router 只在真实执行需要时加载。检查 CLI/TUI/Web/desktop 传递导入。
6. 仍保持既有 `_turn_tools` 的工具暴露/schema 字节顺序、不因是否已经初始化 engine 改变同一配置下工具前缀。此阶段只承诺 import 与构造隔离；普通 run 路径目前仍会创建 engine，这是 PR-3b 的独立交付，不混称通过。

### 7.2 新增两档守卫

- **静态 AST**：禁止 `loop.py`、`runtime_config.py` 和常规入口顶层加载 `branch.engine/router`，也禁止从 branch 包静态导入会转而加载 engine 的重符号。分析 import/from import 及所有常规入口依赖，对确实需要分支的模块不要全面禁止。记下允许边界的具体理由。
- **运行守卫**：分别在全新子进程中导入 loop、runtime_config、app/turns、CLI/TUI/Web 常规装配，构造一个最小 direct Agent，断言 `xsgent.agent.branch.engine`、`xsgent.agent.branch.router` 未出现在 sys.modules。每种入口单独启动进程，不能用测试进程中已经被别的测试污染的 sys.modules。合法显式 import BranchEngine 必须仍能成功，`test_branch_package_public_exports_complete` 继续通过。
- **PR-3a 退出**：预先声明导入/构造门禁通过；真实普通回合执行零加载保留为 PR-3b 门禁。既有分支全量测试、Prompt/schema 字节不变。

---

## 8. PR-3b：真实按需激活 BranchEngine（本稿最关键修订）

### 8.1 设计分流与恢复判定

现有 `Agent.run` 会在 session.depth==0 的每一轮执行 `_ensure_branch_engine`，后者还负责 restore_state、Resume、hard steer 与 session 绑定。因此本 PR 允许对该生命周期入口做最小修改，禁止重写回合状态机。

| 触发条件 | 行为 | 备注 |
|---|---|---|
| 全新普通 direct 回合、无分支记录，当前无借用 engine | 不加载、不创建 engine/router；保留 trunk 目标和主线信封能力 | 首次普通 read、write、取消都不激活 |
| 已有活 engine | 重用且设置当前 trunk 目标 | 不另造第二份引擎，生命周期归属不变 |
| 有真实分支恢复数据 | 进入原 restore_state / resume_after_restore；不得因当前 direct 跳过 | 先恢复待结算、写者租约、pending 审批、信封、依赖，不绕过保护 |
| 只有老版本生成的空分支 state.json | 只有验证 session_id/schema、确无 branch/inbox/signal 等待续状态，且原有关键预算/恢复语义可证明不丢，才走不激活路径 | 不能仅以不存在某个文件/空目录判断；损坏或未知状态不得当作全新 |
| 显式 /swarm、合法 branch_spawn/其他确需运行态的 branch 调用 | 在真实授权、参数校验和有效策略后初始化一次；绑定当前 trunk 目标、runner、router、hard-steer | 判断执行合法性不能先意外激活。仅直接查询按原有返回契约 |
| IPC 合法 branch 控制 | 读取已有状态；必要时调用统一激活入口 | 未知 op、纯无分支读取不创建执行器 |
| 子 Agent 借用父 engine | 借用，不拥有或释放父资源 | 保持 _owns_branch_engine 语义，aclose 不关闭父 |
| 任何读取发现 corrupt/权限不确定恢复数据 | 显式告警/拒绝不安全的恢复或进入已有保守恢复路径 | 不静默认定“无分支”或清掉记录 |

**判定细节**：
- 已有状态文件由 `session.path.with_suffix("") / "branches" / "state.json"` 表示；读取/验证 use 现有 `Continuation` 类型，检查这个类型的导入路径不反向加载 engine。非阻塞读取（线程卸载）仅在需要探测时使用。
- 判断依据不能只是目录存在，因为旧版每回合可能创建空 state。检查 `Continuation.branches/signals/messages`、预算/worker/mode/恢复标记及历史 graph/lease 证据，若无完整证据，不擅自省略恢复。先保守地“存在非空、损坏或未知状态就走恢复”，优化空历史另给测试证据。
- 对具有未结算写者/审批的恢复场景严格复用原 recovery 逻辑；不实现另一份“简化引擎”。

### 8.2 生命周期最小调整示意（接口名可随既有边界调整）

```python
# 伪代码：在原始 run 的初始化位置最小改动，不新增第二个回合循环
remember_current_trunk_goal(question)
if borrowed_or_existing_engine:
    rebind_with_current_goal()
elif prior_state_requires_existing_recovery(session) or explicit_swarm:
    ensure_branch_engine(session)  # 保持原恢复与绑定语义
else:
    keep_branch_engine_uninitialized()

# 真正合法的 branch 工具进入执行点时
# 先按已有权限体系验证，避免非法调用/未知 IPC 激活
engine = ensure_branch_engine(session, current_goal=current_turn_goal)
```

- `_ensure_branch_engine` 仍是唯一创建/绑定入口；需要保证同一 session、同一 owner 不重复构造。异步准备/锁不跨运行回合随意持有，实际证明并发安全；现有同步构造在单事件循环不可打断，若引入 await 必须加单飞或显式互斥并处理失败。
- 原引擎 restore_state 先恢复旧 goal，之后设当前 trunk goal；首次合法 lazy 调用也应设置当前原问题（不是已拼上编排提示的字符串）。保留 swarm 配置保存/恢复的 finally 配对。
- `session.branch_engine` / `session.swarm` 仅在真实激活后绑定同一个对象，原读取方继续接受 None。不要增加第二份状态表或空 engine 对象假装真实。
- 主线硬转向必须可用：当前事件由 engine 初始化时绑定，先验证普通用户插话、hard steer、Web 异步结果回投是否依赖 event 存在。必要时把 trunk event 所有权移至 Agent 回合/会话信号边界，并在首次引擎构造借用同一 event；不得让两份事件竞争。原 _next_web_envelope_id / _deliver_web_result 路径在无 engine 时必须继续工作；激活瞬间已发信封 ID、request_id 和排序不发生冲突。
- 工具列表和权限语义不变：full 模式仍可以出现 branch_spawn。只有评测定义的“严格单 Agent 策略”显式禁止委派；不要偷偷删除 branch 工具避免测试红灯。
- Session 存储、预算、文件验证、审批、取消、轮次结算和 0047-RC 脱敏机制保持原位。更换引擎生命周期不意味着可以省略安全检查。

### 8.3 必须通过的真实模拟用例（新增运行时门禁）

| ID | 场景 | 断言 |
|---|---|---|
| D01 | 干净进程，从 CLI 常规入口 fake model → 读工具 → stop | engine/router 未加载、_branch_engine None，无不必要 branch state，消息持久化与基线等价 |
| D02 | Web/TUI 真实常规会话读写与取消，含权限拒绝 | 同等审批/结果与回合结算；引擎未加载；Web 流式 UI 无回归 |
| D03 | 在 ordinary direct 中首次合法 branch_spawn | 加载并创建恰好一次；trunk goal/共享权限/模型池/预算/风控正确；返回现有 schema |
| D04 | 两个并发调用同时触发激活（branch_spawn + 合法 IPC 或双工具） | 单实例、单 runner/router；没有重复状态、写者或 callback |
| D05 | /swarm preset，多分支、验证、取消 | 配置只作用本轮、finally 恢复；原生命周期、预算、结果及事件保持 |
| D06 | 已存在运行/暂停/待审批/待结算/依赖的历史分支，服务重启 | 原恢复行为保持，旧写者不能冒充已停止，需重新验收的 verifier 不复用旧 verdict |
| D07 | 老版空 continuation + 正常/损坏 JSON + 路径权限异常 | 经验证确实无状态才不加载；未知情况下明确告警，绝不静默清空分支事务 |
| D08 | direct 进行 Web 回投、普通插话、硬转向后首次激活 | request_id/信封去重/顺序/时间、interrupt 状态不丢失，取消不遗留孤儿 |
| D09 | 子 Agent 关闭及父 Agent 关闭（包含 pending 工作树 settlement） | 子不关闭父；父遵循原排空/暂停顺序，释放一次 |
| D10 | 未知/非法 branch IPC、越权分支操作、隐私别名含敏感数据 | 无副作用或越权激活，错误码保持；不破坏现有审批/隐私安全 |

新增测试文件建议 `tests/test_core_direct_branch_activation.py`。D01/D02 必须走真实运行入口并使用本地模拟模型，而不是只调用 mock 方法；运行时断言在干净子进程中执行，不能已加载 engine 的进程再用 monkeypatch 删除 sys.modules 伪造隔离。D03-D10 联合现有分支、工作树、IPC、取消和隐私回归。

---

## 9. PR-3c：真正收敛子 Agent 派生与 BranchCoordinator

### 9.1 分离低耦合与高耦合职责

- 复用 `branch_turn_phases.py` 已完成的 4 阶段拆分，而不是再建一套平行状态机。
- 可迁入 `branch/coordinator.py` 的低耦合职责：extract_partial_branch_result、worktree_trace_fields、branch_budget_ms、resolve_or_create_branch_session、build_branch_notes、compute_branch_limits、run_branch_turn 各阶段编排、record_branch_receipt、run_branch_tool 参数解析/分发/错误归一化。
- 将 _child_model_settings、_make_child_agent、_ensure_branch_engine 的实际业务放回合理所有者；Agent 只保留现有生命周期入口的窄委托。注意属于跨回合状态的 engine 仍由唯一 owner 掌握。Coordinator 不是第二个 BranchEngine，不保存平行状态机。
- `branch_turn_phases.prepare_branch_turn` 现在直接读 Agent 私有字段（包括 _features、_make_child_agent 等），迁移为显式服务、typed 参数及公开方法。不要把整个 Agent 当万能 host 传递进去；暂时保留薄委托以兼容存量测试，不能长期让测试依赖私有实现。

### 9.2 配置真源与子调用快照

**先列状态表，再迁代码。** Agent 已将 AgentOptions/AgentDependencies 拆散到大量字段，运行时 _reasoning_effort 等仍可变化。不能简单新增 self._runtime_options 初始值与 self._runtime_deps，继续保留会被写的散装字段，形成双真源。

| 实际语义 | 新读取来源 | 允许变化 |
|---|---|---|
| 静态 limits/options | 既有 typed options 的真实持有者 | 构造/请求边界显式更新；不得两份并存 |
| 当前 effort/model、上下文策略 | 当前实际模型请求快照，context_policy_for resolver | 运行时合法切换后派生子 Agent 取最新值 |
| 读写/沙箱/审批 | session.permission 与 SecurityGate；approval.child(child) / ask.child(child) | 受控继承，有 cap，不扩大权限 |
| 模型池与外部服务 | 借用现有 ModelPool、judge/compact LLM、registry、features | 子不关闭父，故障和取消计数保持 |
| 分支配额、验收策略、上下文 fork | BranchOptions 静态上限 + BranchEngine 当前实际配额 | /swarm 覆盖仅本轮；子快照按真实限制计算 |
| 提示词/工具映射 | 当前已有组装函数、mcp notes、role filter | 不泄露隐藏工具，不改变现有 schema 的稳定性 |
| 隐私 receiver scope | 原 session 绑定与接收方授权流程，身份同 OS 用户稳定 | 子会话和新模型不继承未经该接收方签发的 grant |

推荐实现为窄公开 `build_child_runtime_config(...)` 或有明确边界的 typed factory。例如基于当前真实状态生成 `(AgentDependencies, AgentOptions, AgentCallbacks, BranchContext)`。使用现有 dataclass、必要的 `replace(...)`。不新建万能 BranchHostContext，不持有全部 Agent 私有字段。所有动态项在派生时取最新实际值，生成后本次请求不再跨线程原地修改。处理 ModelPool.update_default_effort 和配置切换时的时序：不依赖旧标签，也不复用错误客户端。

### 9.3 兼容策略

先统一 Agent/Coordinator/BranchEngine 的单一 engine 引用与 owner 标志，存量 `Agent._branch_engine`（28 个测试文件访问）必要时用薄代理短期过渡。不能允许多个 setter 分别持有不同引擎，或让一个字段代表 parent engine 另一个代表 child engine。明确哪些现有公开 API 仍提供，哪些测试应迁到公共行为断言；测试可以有意义地更新，不以“所有旧私有断言一字不改”作为硬目标。

**退出条件**：
- 不向协调器传整个 Agent，不新增 R4 违例和架构依赖反转；代码已迁移的状态无双份写者。
- 子模型/effort 切换、权限拒绝、子上下文降级、预算、读取缓存、privacy 作用域、关闭顺序均有实测。
- D01–D10 与 BranchEngine 既有 3-阶段恢复、结算、验证用例继续绿；Linux/Windows 和真实 Chromium 入口均复验。直接流程没有新增工具 schema 税。
- 删除兼容代理安排单独小提交，先清点所有生产和测试使用，再删；禁止 保留/废弃 两个引擎生命周期长期并存。

---

## 10. PR-4：候选，真实 E1 数据回来再决定

保持 `kernel/tool_runtime.py`、round_state、context_pipeline、SecurityGate 为现有所有者，先查清当前已有逻辑，不建立第二套 executor。

- 低风险候选：_emit_context_snapshot、_compute_git_net_diff、_emit_tool_telemetry 的真实状态/事件归位。统计单位、覆盖率、预算、主/辅助线路与缓存前缀必须等价。
- 高风险候选：_request_tool_approval、_execute_tool_with_meta、_execute_tool_inner。若确有收益，一次只迁一个职责，覆盖 tool args validation、permission snapshot/审批二次校验、privacy 执行还原、SHA-256 写前校验、取消结算及过程文件清理。不以机械函数搬运为指标。
- E1 配对评测固定同模型、10 个任务、两种策略、每种重复 3 次（先 12 次试点、后 48 次）；比较通过率、费用覆盖、Token、缓存、TTFT/端到端延迟、工具失败、用户干预、取消浪费。如果复杂机制无实证收益，优先收窄或关掉实验性策略，而非继续维护冗余编排。真实费用需用户另行授权。

---

## 11. 每个 PR 的可执行验收与发布门禁

所有 PR 先跑专项，再走 GitHub Actions 完整 job。以下已有文件在本次 HEAD 已核对；新增测试文件为实施任务，不假称当前存在。

```bash
# A. 每个 PR 基础契约
uv sync --frozen --dev
uv run ruff check .
uv run pyright
uv run pytest -q tests/test_layering.py tests/test_kernel_contracts.py tests/test_architecture_contracts.py
uv run pytest -q tests/test_38_0_core_baseline.py tests/test_38_a1_agent_runtime_inversion.py tests/test_38_state_ownership.py tests/test_38_a2_round_settlement.py tests/test_38_s2_workspace_and_batch_ownership.py

# B. PR1：提示词、权限、资源
uv run pytest -q tests/test_prompt.py tests/test_prompt_snapshot.py tests/test_prompt_delta.py tests/test_approval.py tests/test_approval_memory.py tests/test_loop_status.py tests/test_38_a1_agent_runtime_inversion.py

# C. PR2：工作区与 IPC、长操作
uv run pytest -q tests/test_worktrees.py tests/test_freeze_worktree_takeover_dashboard.py tests/test_branch_recovery_and_settlement.py tests/test_38_x1_ipc_diagnostics.py tests/test_lro_ipc.py tests/test_lro_tool_cancellation.py tests/test_lro_cross_thread_cancellation.py

# D. PR3 特定新增用例在各 PR 正式加入后执行
uv run pytest -q tests/test_core_import_isolation.py tests/test_core_golden_trajectory.py tests/test_core_direct_branch_activation.py
uv run pytest -q tests/test_branch_*.py tests/test_38_a3_branch_runtime_inversion.py tests/test_38_r4_branch_turn_phases.py tests/test_38_s3_branch_lifecycle.py tests/test_38_state_ownership.py
uv run python -c "import sys; from xsgent.agent import loop; assert 'xsgent.agent.branch.engine' not in sys.modules; assert 'xsgent.agent.branch.router' not in sys.modules"

# E. 安全硬门禁：不得缺失
uv run pytest -q tests/test_0047_*.py tests/test_strict_sharing_canaries.py tests/test_audit_redaction_contract.py tests/test_lro_cross_thread_cancellation.py tests/test_lro_web_shutdown.py
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs

# F. 原生完整 CI：Linux / Windows / Chromium / lint-type / eval-smoke
# 本地完整 Python 测试（原生 IPC/硬沙箱由相应 CI job 核验）
uv run pytest -n auto --dist worksteal -q
# 已安装 Chromium 和 playwright 的环境，按现有 CI 固定版本执行
XSGENT_E2E_REQUIRE=1 uv run --with playwright==1.52.0 pytest -q tests/test_web_e2e_playwright.py tests/test_web_audit_export_e2e.py tests/test_web_speech_e2e.py
```

**测试门禁的执行口径**
- 任何新增失败均不合入下一片。原环境失败必须证明同版本、同输入、独立 baseline 同样失败；正式原生 CI 不得跳过相应能力。原生 Windows ACL、编码、路径、进程树与 Linux 沙箱各自验证，不能由 mock 替代。
- 有意内部 API 变化可修测试适配，但必须保留原本的行为/负例断言；禁止减少测试数量和放松约束来绿灯。
- 逐片对照黄金轨迹，允许确证的内部 import 路径、日志模块名或非语义耗时变化，禁止协议、权限、授权计数、结算、前缀和工具参数变化（除独立提案批准的变更）。
- 安全、持久化、恢复、权限、IPC、模型协议的任何 schema 扩展必须先提供旧版本读取/降级兼容验证。原则上本轮不产生持久化迁移、不改变对外 ABI。
- `git diff --check`、锁文件校验、版本号及 docs/current-status 同步；CI 记录真实 commit SHA。每个 PR 单一职责、普通 fast-forward 合入，避免不必要的 force push。

---

## 12. 稳定内核的长期维护制度（一次建好，长期执行）

### 12.1 轻量级维护矩阵

在现有 `docs/architecture/kernel-contract.md` 与 `AGENTS.md` 补维护规则，复用现有模块地图和 CI，不另造庞大治理子系统。核心责任面建议设为：

| 责任面 | 代码与契约 | 修改前不可跳过 |
|---|---|---|
| Turn / State | loop、round_phases、kernel/round_state、settlement | 黄金轨迹、取消注入、重复结算/重启恢复 |
| Security / Privacy | permissions、SecurityGate、sandbox、privacy_proxy、privacy_execution | 安全负例、原生平台、已签发 grant、无明文泄露 |
| Session / Workspace | session、storage、worktrees、workspace state | 持久化版本、读写一致、lease/CAS、取消/故障注入 |
| Protocol / LLM | llm、protocols、上下文 pipeline | SSE/流式分片、tool_calls 配对、前缀稳定、模型切换 |
| Optional Branch | branch、merge_queue、协调入口 | direct 隔离、分支恢复、交付边界、预算与状态原子性 |
| UI / App adapters | CLI/TUI/Web/Desktop、事件投影 | 端到端功能入口、设置 CAS、UI 契约及零绕过内核 |

单人项目不需要真的设置六个维护者，重要的是每次 patch 明确责任域、状态影响、需验收的契约。一个 PR 跨多个责任域不必拒绝，但必须说明原因与验证边界。

### 12.2 日常开发与发版节奏

保留现有 master：提交允许频繁、必须小且有独立验证；稳定 Release 仅在明确窗口、CI 全绿、签名与受管升级/回滚都通过后按需发，不因每次 git push 自动发包。Preview/source 仍由用户主动检查，保留事务回滚，禁止自动覆盖活跃任务。

设计冻结原则：一旦进入修复/验收阶段，仅收安全漏洞、真实回归、兼容修复，不同时间塞入大功能。必要时隔离稳定修复与下一阶段设计。正式发版前验证至少上一个已发布稳定版本跨版本升级、老 session 历史读取、崩溃后的恢复，签名包与代码提交 SHA、一致版本、回滚入口均可证明。

### 12.3 真实故障如何沉淀成回归

每遇到一次审计缺陷，按固定流程：
1. 记录问题 ID、受影响 SHA、用户看到的现象、可证实根因及边界，不提交真实日志或私人数据。
2. 生成最小的合成 sample、fake provider、异常注入或持久化夹具，保持触发机制而不是原始敏感内容。
3. 在修复前重现失败，修复后转绿；写明预期不变量与负例。对无法确定的真实模型行为沉淀到 evals 候选，不勉强伪装成确定性单测。
4. 测试按最接近所有者放入 tests，样本放 tests/fixtures，脱敏复核报告放 docs/research/audit-cases，无需重复保存同一失败的整段对话。
5. 扫描旧回归是否失效、是否仍代表真实契约；能复用就复用，避免没有决策价值的遥测与架构守卫膨胀。

### 12.4 回滚与变更决策

每片合入前写一条回滚条件，例如：普通 direct 加载引擎、工具 schema hash 意外变化、安全负例失败、持久化无法读取、重复执行副作用、取消遗留进程、预算结算漂移。发现任何一个先冻结后续片，保存脱敏证据，在独立提交修复或 `git revert <commit>` 回退；不因目标架构漂亮扩大事故面。

只有在本轮确实未改写持久化或外部协议，且无已经发生不可逆行为后果时，才可称单提交 revert 是低摩擦；对已经升级的用户或历史数据状态，必须独立验证兼容性。

---

## 13. 建议开发者开始执行的第一张工单

**PR-0 → PR-1a**。首先确认最新 master CI 的实际状态，建立上述测试与导入/构造证据；权限纯搬迁单独提交，不修改内核/分支控制流程。在得到第一批完整原生 CI 后再做 Prompt + ModelPool，再做桥接。PR-3a/3b/3c 各自独立推进，并且 PR-3b 必须证明普通 direct 实际运行未加载引擎、合法首次委派正常、历史分支恢复正确。

无需先问“还要拆多少个文件”。真正的完成标准是普通单 Agent 的执行路径更短、状态拥有者更少、可选能力需要时可靠加载、故障可以被测试复现与定位，且持续演进仍不破坏外部契约。


## v0.36.0 合并核对（2026-12-31）

本地集成 8 个外部补丁，并修复审查发现的遗漏；以下为源码完成度，不等同于正式 CI 或 Release。

| 批次 | 状态 | 实际证据或缺口 |
|---|---|---|
| PR-0 | 部分完成 | 已增加导入隔离、grant 解析与 ModelPool 黄金断言；完整请求字节轨迹/基准、性能中位数、多平台证据仍须沉淀 |
| PR-1a | 已接入 | grant_requests.py 从 loop 归位，测试同步改用新拥有者；原权限约束保留 |
| PR-1b | 已接入 | callbacks、model_pool、prompt_assembly 归位；现有 _UNSET 同一真源；实际模型收益不因此确认 |
| PR-2 | 部分完成 | ask_tool 与 worktree_bridge 已接入，修复提问在 await 前占用计数，取消不得退回已发额度；IPC 分发仍在 loop，尚未迁入公开窄 bridge |
| PR-3a | 已接入 | branch PEP 562 lazy exports、轻量默认值、六个常规入口干净进程隔离；修复仅 TYPE_CHECKING 导入被实际调用的问题 |
| PR-3b | 已接入，待完整原生验收 | 普通 direct 不创建/导入引擎，真实 fake-model 回合证实；显式 swarm 可激活；未知 IPC 与新鲜空查询不激活；完整快照契约判定、孤立或损坏恢复资料 fail-closed 保留，硬转向事件与主干生命周期解耦；实际多平台 IPC、并发与恢复组合仍需验证 |
| PR-3c | 未实施 | 真正迁出子 Agent 派生配置与状态所有权；不机械拆文件 |
| PR-4 | 候选冻结 | E1 后按实际证据决定 |
