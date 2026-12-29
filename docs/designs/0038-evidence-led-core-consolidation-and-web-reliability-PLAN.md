# 0038：证据驱动的内核职责收敛与 Web 稳定性计划

- 复核日期：2026-12-29（UTC+8）
- 实施基准：[edcd9db](https://github.com/MGter/xStreamGent/commit/edcd9db5605ae29eb546a7802d45638c7d6779a7)，v0.23.1
- 状态：待实施，以本计划作为 0038 阶段任务清单；不把计划当作完成事实。
- 前序：[0034 交付正确性审计](0034-delivery-verification-runtime-audit.md)、[0035 核心重构](0035-core-responsibility-refactor-plan.md)、[0036 安全边界](0036-process-environment-and-sandbox-hardening.md)、[0037 首批加固与拆解](0037-next-stage-hardening-and-core-consolidation-PLAN.md)；[内核契约](../architecture/kernel-contract.md)为长期约束。

## 1. 结论：停止扩张，进入收敛期

本阶段双主线：**A. 内核的状态所有权与构造装配真实收敛；B. Web 的状态正确性与真实模型收益验证。** 关键异常、安全边界和文档卫生作为贯穿两条主线的硬门禁。优先证明收益，再决定减法；不以 LOC、模块数、测试数单独评价质量。

沿用 Linux 式务实内核思想：对外稳定且简单的工具、事件和用户操作契约，对内允许受控耦合、重构。LLM 提供不确定的推理，Harness 承担确定性的权限、文件版本、期限、预算和验收证据。**单一事实源比强行正交更重要，安全/交付正确性比减少代码更重要**。已有业务能力不因文件过长而直接删除；没有实测收益的复杂机制不再新增、默认启用或扩大范围。

本阶段不引入 DI 容器、内部 RPC、通用 EventBus、第二套调度/分支引擎、前端框架或全仓 TypeScript 迁移；不新增用户功能。平台严格隔离的诚实声明和失败关闭保留，但 macOS PR1M、Windows/Landlock 全维度 strict 暂缓独立专项，不阻塞主线。发现真实 P0 安全回归则立即停止相关合入并修复，不以“暂缓平台专项”为由延后。

## 2. 双份审查意见交叉印证

### 2.1 事实复核

| 项目 | edcd9db 实测 | 判断与处置 |
|---|---|---|
| Agent / BranchEngine | loop.py 6892 行，Agent.__init__ 88 参数（含 self），_run_round 643、_run_branch_turn 475、_collect_turn_inner 97；engine.py 3516 行，__init__ 24 参数（含 self） | 核心维护热点真实。流式 reducer 已拆，不重复实现；生产入口已经用强类型工厂，工厂仍展开 kwargs，内部尚未真正收敛。 |
| 其他后端热点 | tui/app.py 3730、session.py 3645、cli.py 3158、config.py 2999；aggregate_multi_audits 793、aggregate_tools_and_commands 617、create_app 533、MergeQueue.deliver 158（_prepare_delivery_plan 368） | 已有部分收敛，审计/Web 后端继续按收益分段；不同时改所有超长文件，不将长函数直接认定为 bug。 |
| Web | 20 个 JS 文件、19552 行；chat.js 3064、audit.js 2956、dialogs.js 2673、app.css 5357；tests/js 两文件 | 测试薄弱但已有原生 ES Module、协议 d.ts 生成、node --check / node --test。已有 Playwright 冒烟文件 tests/test_web_e2e_playwright.py，CI 未装 Playwright/Chromium，无强制 E2E 门禁。 |
| 安全 | Linux bwrap 原生 strict 验收通过；Windows/Landlock 缺维度，macOS Seatbelt opt-in/宽 profile true probe | 不宣称跨平台严格隔离；兼容 requested deny 不保证网络被禁。首批内部 Git/环境净化已落地，残余调用点、宿主 Unix socket、硬链接和 TOCTOU 仍需分类处理。 |
| 异常 | src/xsgent AST 直接 except Exception 159、BaseException 22（非所有元组/上下文 suppress） | 计数不是漏洞数量。ipc.py:153–159 的 _invoke 已把业务异常映射为响应；:335 的兜底吞掉协议、序列化、读超时、socket 异常。定向修复错误信封和诊断，不改变取消语义。 |
| 评测 | evals/ 22 个任务；CI 只做 dry-run / fake paired smoke，仓库尚无可核验公开真实模型对比报告 | 真实基线优先，不凭设计复杂性宣称收益。 |
| 分发/许可 | Python >=3.12；已有 hatchling wheel、scripts/package.sh、Windows PyInstaller/NSIS 工程、remote/bundle.py 自动部署可重定位 Python；根无 LICENSE | 不必降级语法或改语言、分发也不是从零开始。冷安装、远端兼容、干净发布产物是后续验证；开源协议作者决定，不自动选择。 |

以上行数为此 SHA 的 AST 或文本统计，非长期 KPI；两份材料一致的部分合并，关于零 E2E、IPC 吞全部异常、无分发机制的表述以上表为准。生产 AST 直接调用 Agent 0 次、Agent.from_runtime 2 次（app/turns.py、Agent._make_child_agent）；BranchEngine 直接调用 0 次、from_runtime 1 次（Agent）。tests/ 中 Agent 直接构造 160 处/工厂 4 处，BranchEngine 54 处/工厂 2 处（仅按名称的静态调用统计，别名/间接调用另查）。因此本轮核心瓶颈不是重复迁生产入口，而是反转 kwargs 映射、迁测试和删除旧装配协议。

### 2.2 已验证基线与不应误判之处

[CI 52442532899](https://github.com/MGter/xStreamGent/actions/runs/52442532899) 四项全绿：Linux 2751 passed / 25 skipped / 4 warnings；Windows 定向 268 passed / 16 skipped；Linux 原生严格 bwrap 单独 1 passed（1.73s，非 skip）；Ruff/Pyright 0 errors、Web 协议声明、JS 及 fake eval 通过。原生 Windows 集成不是全维度 strict 的证据。Web E2E 文件存在不等于实跑。0037 的审计 JSON 0/1/100/1000 合成会话新旧一致，8 条审计路由转换保持行为，交付锁和 pending_delivery 不变量仍须回归。此前本地 9 个环境失败属于 IPC socket 限制及 /tmp 的 Git 祖先污染，不能把 CI 真实回归标作环境跳过；本阶段先在干净工作区和支持环境验证，不在产品代码中适配测试容器缺陷。

## 3. PR 顺序、依赖与停线条件

| 切片 | 优先级 | 交付物 | 依赖 |
|---|---|---|---|
| 38-0 | P0 | 可重现基线、调用方/状态所有权台账、Web 真实浏览器测试门禁、评测任务清单 | 先锁 edcd9db，离线可立即做 |
| 38-A1 | P0 | Agent canonical 构造入口，旧签名只做兼容归一化；强类型字段契约 | 38-0 |
| 38-W1 | P0/P1 | ChatPane 纯状态 reducer、重连/版本与审批/取消回归 | 38-0，可独立于 A1 |
| 38-E1 | P0 验证 | 小规模真实模型配对基线、失败归因、成本/收益决策 | 38-0；需要作者先授权模型和费用；不阻塞离线等价重构 |
| 38-X1 | P1，真实安全回归升 P0 | IPC/序列化/后台结算错误治理、合成探针 | 38-0，可独立小提交 |
| 38-A2 | P1 | 回合执行与结算所有权迁移、取消不变量 | A1 |
| 38-A3 | P1 | BranchEngine 生命周期、路由与验收边界，删旧装配协议 | A1/A2，先迁对应测试 |
| 38-W2 | P1 | audit/dialogs 纯计算、关键 E2E、协议断言 | W1 |
| 38-E2 | P1 | 复测新 SHA；有证据的保留/简化/删除清单 | E1/A2/A3/W2（可阶段性复测） |
| 38-H | P2 | 文档索引、发行冷安装清单、许可决策待办 | 独立；许可由作者选择 |

并行只表示依赖允许，单人小团队优先 38-0 → A1 + W1 → X1 → A2 → A3/W2；E1 获授权后尽早使用**冻结的 edcd9db**，不是等重构结束后才首次评测。每个切片有独立可回退提交，不与行为策略变更混包。若门禁失败、证据缺失、状态机出现双写、真实权限/交付回归，暂停后续相关切片，不靠增加补偿层掩盖。

## 4. 38-0：先建立可复现的尺子（第一个可合入 PR）

### 4.1 后端 golden trace 与所有权清单

- 复用 tests/test_0035_refactor_contracts.py、test_pr2_core_consolidation.py 及 test_branch_integration/engine/recovery_and_settlement.py；记录实际公开事件、工具调用次序/ID、权限、usage、预算、文件摘要、终态、审批/取消。规范化时钟、随机 ID，而非删除有意义的字段。
- 固定 scripted LLM 场景：无工具纯文本；多段推理/文本/工具；两回合 read→edit→verify；工具拒绝/超时；模型流中断与重试；并行工具、用户插话；branch worker/verifier/reject/recovery。保持行为而非只对最终 answer。
- 从 AST 列出直接/间接构造调用、字段读取写入、回调与服务所有权；列出模型/工具的真实入口（CLI、TUI、Web/桌面统一 app/turns、子 Agent）。
- 建立表：字段/状态 → 当前写入者 → 最终唯一写入者 → 谁只读/产生事实 → 持久化边界 → 取消清理责任 → 回归 ID。代码迁移前须更新表，禁止把 Agent 整体作为新模块依赖。
- 基线脚本/pytest 固定输入；环境不允许 IPC 的失败先用能力探测和明确 skip 区分；正式原生 CI 必须实际运行相关用例。禁止全局 skip 或通过修改真实权限来使测试通过。

### 4.2 Web 浏览器门禁先用现有测试

- 在独立 Linux CI job 安装固定版本 Playwright 和 Chromium（单独开发/CI 可选依赖，运行用户不新增必需依赖），真实启动本地 Starlette/uvicorn，随机端口、合成会话、短寿命测试 token、假模型，不使用外部服务。
- 复用 tests/test_web_e2e_playwright.py，明确 CI 模式缺 browser/server/IPC 直接失败，本地可选环境可明确 skip；保留失败 console、DOM/网络诊断，脱敏后才上传。
- 验收：登录、加载、WebSocket 初始连接和基础状态至少实际执行一项，无未捕获 JS 错误；不让 browser E2E 依赖外部模型。node --test、协议 d.ts、Python Web 测试继续保留。

## 5. A 主线：内核真正收敛

### 5.1 A1：反转 Agent 构造适配方向

现状：runtime_config.py 已有 AgentDependencies、AgentOptions、AgentCallbacks、BranchContext 等 typed objects，必需 LLM、Registry、ApprovalService 已校验。Agent.from_runtime → agent_kwargs_from_runtime → Agent.__init__(88 参)；不要增加另一组重叠配置，也不要将 dict[str, Any] 变成永久内部接口。

1. 先固化现有默认值/继承与别名优先级：branch_max_turns/subagent_max_turns、模型及 effort 获取器、预算和 context、回调 no-op、审批与子分支共享资源。按实际值比较 canonical/legacy 装配，不以字段名相似视为等价。
2. 将原 __init__ 的初始化体分段写成唯一 typed 初始化入口；输入现有四类值对象，不依赖整个 kwargs 映射。legacy 只负责把旧关键字/默认值规范化为同一对象，不再持有第二份初始化。canonical 工厂直接走 typed 路径。
3. 保留旧签名过渡；优先迁 tests/test_0035*、kernel、branch、app/turns 以及 fake LLM fixture，按测试文件分组使用真实 ApprovalService 与合成 Session。既有旧签名等价测试保留到 A3 最后一个迁移提交。
4. 禁止新代码引入旧构造调用；用 AST 守卫生产调用和有期限的测试兼容白名单，不误判别名；检查外部可用 API/文档，若已有明确兼容承诺则先发弃用提示，不能为删参数破坏用户使用方式。
5. 验收：canonical 不再展开 87 个 kwargs；所有默认、权限、动态模型/预算、回调语义相同，正常/子分支 run trace 等价；pyright 无新 Any 泄漏，旧适配器只单向归一化。仅将签名改为 **kwargs 不算完成。

### 5.2 A2：回合事务与状态所有权

不建第二个 Agent。优先现有 kernel 中 BudgetController、ContextPipeline、ToolRuntime、SecurityGate、WorkspaceState；纯 stream reducer 已存在。当前 _run_round 仍 643 行，_collect_turn 仍承担请求与取消编排。按下列事务切片，而非按行数切割。

| 状态域 | 唯一写入/所有者目标 | 边界及验证 |
|---|---|---|
| 回合事实/结果 | 回合局部的明确状态与结算入口，Agent 只协调 | 模型开始/结束、工具批次、完成/异常只有一次终态；事件顺序和 session 持久化不变。 |
| 预算/usage | 现有预算控制器/共享账本（跨子分支按既有共享关系） | 调用前准入，返回结算一次；未知价格/usage 按既有策略拒绝；取消后不继续花费。 |
| 上下文/文件版本 | ContextPipeline、WorkspaceState | 保留实际读取证据、裁剪失效、版本绑定，不复制缓存、规则或文件账本。 |
| 权限/审批 | SecurityGate、ApprovalService | 所有工具入口均走现有门禁；不允许回调变成权威权限状态。 |
| 执行/取消 | 当前请求/工具所属的事务协调入口；资源所有者关闭 | pending task 唯一拥有者，子 Agent 不关闭父池/Engine；取消向外传播，完成/恢复无双写。 |
| 会话事实 | Session/Store 持久化 | 日志 append、恢复与快照同源；UI 为投影不写内部状态。 |

顺序：(a) 请求前的 prompt/tools/budget 冻结计划和 guard 判定；(b) 流结束与工具计划，复用 TurnStreamReducer 和 _run_tool_batch；(c) 工具结果、验证、预算与事件结算，session commit 点；(d) /goal 续跑与验证事实连接。优先提纯输入/输出而非引入通用 Controller。跨越 await 的状态不做影子复制。

每个子提交覆盖正常、工具失败、未授权、启动前取消、流已打开、工具可能已执行、commit 前后取消；未知副作用不得自动重试/伪造成功，已发生事实不能被覆盖为取消前的状态。断点恢复后同一 call/result 不重复持久化；验证通过必须仍绑定最新 workspace revision。以 golden trace 和故障注入证明通过才合并。

### 5.3 A3：BranchEngine 生命周期与淘汰旧签名

- 继续利用 _build_branch_notes / _compute_branch_limits 已拆部分，将 _run_branch_turn 的 child session binding、执行与 settlement 分为显式阶段；BranchEngine 仍是分支 id、状态、生命周期、依赖、令牌预算、终态的权威拥有者。
- router/mailbox 提供消息路由，评审/验收 reducer 提供判断和证据，不拥有另一份 handles、graph、状态表；由 Engine 按现有转移规则写回和 persist。先生命周期/恢复，再评审，不同时改变并发算法。
- BranchEngine.from_runtime 用 BranchEngineLimits/ReviewPolicy/RuntimeBindings 作为实际内部输入，保持默认/下限/共享 pool、worktree、预算解析和回调一致；迁移 54 处静态直接测试调用，保留兼容契约，直到确实没有依赖。
- 在 Agent 和 Engine 调用方全部迁移、文档和兼容检查、全量回归合格后，独立一提交收缩 __init__ 为 typed 参数（或按既有 public 承诺保留薄 adapter）；删除失去使用者的 agent_kwargs_from_runtime 与重复默认、过渡测试白名单。若外部兼容尚未确定，暂留薄 adapter，记录删除条件，不伪称已淘汰。
- 验收：spawn/trunk、审批拒绝、timeout、cancel、join、recovery、review reject、验收成功与 worktree 丢失/冲突，均能正确落到唯一终态；重复/乱序消息、重启不产生重复结算。选择性交付不扩范围、pending_delivery 保留、无自动 reset，安全/预算/事件契约不退化。

## 6. B 主线：Web 状态正确性，保持无重型构建链

### 6.1 W1：先 chat.js / api.js 的关键状态

现有 ChatPane.showSnapshot、版本 version / streamRev / openSeq、事件 delta/switch/appendDelta、会话缓存和 RPC 连接管理是优先切口。目标不是移动 DOM 方法，而是把可决定的“是否接受响应、如何推进状态”变成可测纯逻辑。

- 最小模块可命名 chat_state.js（名称服从实际代码），输入 current state + wire event，输出 next state / effects，由 ChatPane 和 api.js 负责网络、DOM、滚动、计时等副作用。沿用 protocol.d.ts，JSDoc 注解关键状态，不引入新传输协议。
- 复用已有 session id、version、streamRev、openSeq、call_id 等真实字段；不臆造不存在的序列号，不声称所有 delta 天然幂等；协议无法判断断流重复时以权威 snapshot 重建，并测试多会话隔离。
- Node 测试至少覆盖：较旧 snapshot 不覆盖新会话、迟到 RPC 不更新另一面板、流文本/推理/工具顺序、完成/取消后的晚事件、重连快照覆盖、重复终态/审批、断网待提交恢复、pendingSubmit 清理、面板关闭后的订阅/计时回收。权限徽标继续如实区分 requested/effective。
- 将纯 reducer 接回 ChatPane 真实处理入口，不能只添加独立未使用的测试模块。实际浏览器负责 DOM、WebSocket、焦点、审批按钮、取消按钮，纯逻辑由 node --test 快速验证。

### 6.2 W2：审计、设置、对话框与浏览器端回归

- audit.js 优先提取 view model、筛选/聚合呈现和缺失/null/0 区分；必须与服务端 audit schema/排序/舍入一致，不在前端重做业务聚合。
- dialogs.js 优先设置草稿、保存状态、电文错误、重复提交、会话切换/权限确认；取消不得写回，失效请求不得覆盖最新设置。保持 keyboard/移动端交互。
- 浏览器用固定合成消息覆盖：登录，正常流式输出/工具卡片，审批允许及拒绝，取消，重连与会话切换，审计页与设置保存，至少桌面和窄屏 smoke。后端使用 fake LLM，不调用真实模型；对危险按钮断言确有服务器拒绝/授权而不只看 UI 标签。
- 最小静态约束：延续原生 ES Module、node --check、node --test、协议脚本；若 JSDoc/checkJs 可局部使用且不制造全仓迁移噪音，逐个模块推进。CSS 只治理明确重复/布局缺陷，不大换风格。

验收：上述场景在 CI 非 skip 成功，未捕获错误为空；稳定的 JSON/事件兼容，失败能定位到具体状态和事件；前端生产逻辑不产生新的全局事实源。不能以测试文件数量替代关键流程覆盖。

## 7. E 主线：真实模型收益基线与减法决策

### 7.1 E1 基线试验设计

先把被测 Harness 锁在 edcd9db 干净树；评测器自身可以是后续仅补计量的独立版本，通过已有 XSGENT_EVAL_CMD 选择冻结 Harness 的可执行入口，预检实际被测版本并分开记录评测器 SHA 与 Harness SHA/源码哈希（若现有 fingerprint 只读取评测器 checkout，先修正，不能标错被测版本）。对照两侧必须使用同一评测器和任务。登记 SHA、源码哈希、task_set_hash、任务原始快照、checker 版本、模型实际 response model、网关/协议、reasoning_effort/temperature/seed（支持时）、预算、权限、超时、策略、运行顺序、环境和价格快照。API 凭据不进入日志/提交；不用用户真实业务文件作试题。真实调用前请作者确定 provider/model、货币与预算硬上限；当前无授权不调用真实 API。费用未知、达到保守上限、模型漂移或任务污染即暂停；客户端预算是准入/熔断，不是账单绝对上限。

先选 10 个任务，覆盖不同难度和价值假设（来自现有 22 个 task id）：

| 组 | 任务 |
|---|---|
| 基本读/修/改 | py-fix-failing-test、py-rename-function、py-bug-from-log |
| 测试与跨文件 | py-write-test、cpp-multifile-refactor |
| 上下文和噪声 | hard-large-output-triage、hard-compaction-long-context |
| 复杂协作与权限 | hard-multifile-symbol-refactor、hard-subagent-parallel-audit、hard-permission-readonly-boundary |

先 dry-run 确认依赖/隐藏 checker 与任务可执行；如 C++ 等依赖缺失，预先选同类别替代并冻结，不事后删除不利样本。绝不把参考解暴露给模型。第一批 2 策略（single、swarm_verified）× 10 任务 × 3 重复 = 60 个任务尝试，分 1–2 个任务试点确认计量，再按预算扩到全批。所有失败也计入；仅在明确批准的预算内增加到 10–20 个任务并按事实考虑 readonly/worktree 独立对照。

**真实运行前的必须补齐项（38-E1-preflight）：** 当前 evals/run.py 已有 --max-cost-usd / --max-tokens / --resume，但 paired_benchmark.py 的真实循环尚无累计预算门禁，报告在运行结束才落盘。绝不能直接启动 60 次长批量。复用既有计量/报告口径，给 paired 增加同名累计限制与原子 checkpoint（每个 attempt 结算后写一次），校验恢复文件 fingerprint、策略与任务集合相同；恢复后按 (attempt, task, strategy) 跳过已结算样本，不重试未知结果。价格/usage 不完整时暂停，不以 0 继续；通过实际 CLI 单次 --max-budget-usd 与已验证的轮次限制控制暴露，不把客户端熔断当成绝对账单限制。先用 fake 注入费用超限、未知用量、保存失败、恢复重复、模型漂移，确认停止并保留已有样本，再开始真实小批。现有 --seed 是 bootstrap/离线随机种子，不能声称 provider 采样可重复；实际模型采样参数必须单独记录。

执行复用 evals/run.py / paired_benchmark.py。示意（**真实命令须等待上述预算与 checkpoint 参数实际实现并通过验收，同时获得模型与费用授权**）：

```bash
uv run python evals/run.py --dry-run
uv run python evals/paired_benchmark.py --fake --repeat 2
# 已批准后，使用冻结基准、明确的模型和任务选择：
uv run python evals/paired_benchmark.py \
  --strategies single,swarm_verified --repeat 3 \
  --filter py-fix-failing-test,py-rename-function,py-bug-from-log,py-write-test,cpp-multifile-refactor,hard-large-output-triage,hard-compaction-long-context,hard-multifile-symbol-refactor,hard-subagent-parallel-audit,hard-permission-readonly-boundary \
  --model "$APPROVED_MODEL" --max-cost-usd "$APPROVED_COST_USD" \
  --max-tokens "$APPROVED_TOKEN_LIMIT" --output "$APPROVED_RESULT_PATH"
```

上述 CLI 现有策略由提示词引导，**不是硬性功能开关**。先观察 strategy_observed / strategy_adhered / telemetry coverage（unknown/no_telemetry 单列）；若策略未遵守，仍保留意向分组的全部结果，另做实际遵守样本描述，不将未遵守样本悄悄剔除。涉及单项机制开/关（过滤、缓存、独立 verifier 等）要求已有真实生效开关、权限不变、单一变量、操控检查；没有独立开关则不能从两策略对照声称其因果贡献，也不为所有机制新建开关。

### 7.2 必采指标及决策

- 以隐藏 checker 独立验收为主：通过率（分难度，置信区间）、未授权/越范围修改、虚假完成声明、任务超时、失败原因；无验证证据不算通过。
- 成本：全部尝试（含失败）的主/子辅助 token、缓存与费用覆盖率；每成功任务总 token/总费用、P50/P95 时延；token 缺失为 unknown，价格未知不伪记零。
- 行为：模型调用数、有效工具调用、重复读取、修改重试、人工介入/审批、分支启动/独立验收/策略遵守率、取消/恢复。与现有审计指标口径一致，无法从日志可靠计算的指标说明缺失，不估算成精确值。
- 报告 raw JSON + 脱敏 Markdown；同任务配对差异及区间，样本量小不宣称显著性/泛化。预注册判别标准：安全/越权为不可妥协门禁；通过率和每成功任务成本、时间需要同时看，阈值按作者预算和任务价值定，不事后挑指标。
- E2 按同一任务集合和配置重新跑新 SHA（允许跨 commit 比较的参数仅将 SHA 视为实验变量；不同模型、权限、任务、网关、策略不可比须显式报告）。若新实现回归或成本上升，先归因，不继续堆机制。
- 输出“保留/简化/限制触发/删除候选/需更多证据”表：明确收益且稳定则保留；仅复杂任务有收益则收敛触发；收益不显著则继续观测，若反复增加成本且无保留兼容需要则删冗余。不能因为尚缺样本删安全和验证机制。

## 8. X1 定向异常、边界与维护治理

### 8.1 IPC 首个切口

- ipc.py _invoke 保持 BranchControlError 信封和错误状态不变；未知业务异常返回稳定 INTERNAL_ERROR，服务端带 op/transport/请求关联 ID 的最小诊断，不输出完整 args、命令、token、私密路径；需要改变错误文字时兼容用户协议。
- _serve_client 区分正常 EOF、超时、连接复位/断管（预期断开可低级别日志）、格式错误（稳定协议响应）、编码/序列化或未知程序错误（有诊断、能安全回信则错误信封，否则关闭连接）。禁止以成功替代失败；writer 关闭/等待在 finally；CancelledError 传播。
- Windows pipe handler 与 Unix socket 返回同一约定，保留停止事件、线程池/future 所有权和清理逻辑。测试：空请求、非法 UTF-8/JSON、handler 已知/未知异常、不可序列化响应、断开、读超时、取消和关闭幂等；原生平台 roundtrip 必须执行，不以模拟全绿替代 real IPC。
- 后续只分类具有实际风险的静默异常：权限/持久化/回滚/验证/后台任务/协议；预期错误精准处理，未知失败标 unknown/recovery_required 或显式报错；最佳努力清理中的 suppress 可有理由保留。新增 BaseException 捕获须说明为什么要覆盖取消，并重新抛出。定向 guard 不追 159→0。

### 8.2 安全维护与延期边界

- 0036/0037 的 strict fail-closed、requested/effective、目标/启动器 env、内部 Git 配置收口、交付事务锁与版本凭据必须保持；每批跑相应原生 strict、Git 合成 marker、工作区、协议测试。
- 剩余 subprocess、repo helper 的清单按真实可达主体、权限和目的核对，不把“无 env 字段”当泄密证据。发现模型/不可信路径能够绕过已有门禁，单独 P0 修复，不等待架构 PR。
- PR1M macOS 原生兼容、Windows/Landlock 全维度 strict、宿主 socket/路径身份进一步闭合保留在 0037，平台需求明确或具备真机时重新排序。不要把实验 Seatbelt 标 verified，不开放宽泛 HOME、系统服务或整条网络来使 strict 测试通过；兼容模式诚实报告不保证断网和宿主读取隔离。

### 8.3 发行与许可（H）

- 先保留 Python 3.12+、uv 开发流程，基于已有 wheel、install.sh、Windows installer、remote bundle 做干净环境的安装/升级/卸载/离线可用性清单；验证 CLI --help、真实启动 Web、远端版本协商、路径和编码（不依赖开发目录）。优先真实需要的平台，不改语言、依赖体系。
- LICENSE 由作者决定后补齐根文件、pyproject 元数据、README 与依赖许可证清单。未决定仍按未授予开源许可说明，不临时自选协议、不以公开 GitHub 等同自由分发。

## 9. 合入与完成定义

所有切片：干净 SHA，任务范围、状态所有者、失败条件、具体回归用例、文档更新和回退说明。基础命令（以仓库当前 CI 为准）：

```bash
uv sync --frozen --dev --extra cpp --extra web --extra langs
uv run ruff check .
uv run pyright
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
uv run pytest -q tests/test_kernel_contracts.py tests/test_architecture_contracts.py tests/test_0035_refactor_contracts.py tests/test_pr2_core_consolidation.py tests/test_pr3_peripheral_segmentation.py tests/test_0034_remediation.py
uv run pytest -q -n auto --dist worksteal
uv run python evals/run.py --dry-run
uv run python evals/paired_benchmark.py --fake --repeat 2
```

新增 CI 浏览器和对应 native test 必须实际运行；Windows 定向清单随变更更新；Linux bwrap 单独正/负例非 skip。CI 失败先归因，保留结果，不趁机弱化权限、验收或测试。所有 PR 在评审、全量回归与原生适用门禁通过后独立合并；正常快进，未经授权不 push、不重写历史。文档写明实际 SHA、CI 运行号、通过/跳过和不支持的能力。代码重构门禁不依赖付费模型授权，但“收益已证明”“删掉功能”必须等待 E1/E2 所需证据。

## 10. 下一次开发的具体指令

先完成 38-0（golden trace、构造/状态台账和浏览器 CI）与 38-A1（反转构造适配），同时可独立做 W1 的纯状态测试；IPC 的小修 X1 随后。E1 在预算确认后用冻结旧 SHA 执行，不花钱等于不具备收益证据，不妨碍其他行为等价修复。A2/A3 不一次性重写整个 loop/engine；先逐回合事务迁移、再分支生命周期、最后删旧装配入口。W2 补实际浏览器关键路径，E2 用可比结果裁决减法。macOS PR1M 等独立平台专项暂缓，许可证等待作者决定。

**阶段结束标准**：状态所有权唯一且初始化真实收口；核心行为与权限/验证/取消/恢复不回归，Web 的关键状态和 E2E 成为必过门禁；收益评测可重现并能支持保留或简化决定。没有证据时如实记录未完成，不用更多抽象或历史绿色 CI 替代现实验证。

## 11. 首批实施记录（38-0 / A1 / W1 / X1）

以 b78f146（文档）/ edcd9db（代码）为基准评审并合并首批四份补丁。以下为已接入的生产路径，非全部 0038 任务完成声明：

| 切片 | 首批落地 | 尚未完成 |
|---|---|---|
| 38-0 | `test_38_0_core_baseline.py` 增加生产直接构造 AST 守卫及 fake LLM 推理/读改验收/权限拒绝/取消黄金轨迹；CI 增加独立 web-e2e，强制环境下缺 Playwright 或 Chromium 失败 | 更完整的事务取消落点、branch 生命周期和恢复黄金轨迹；真实评测预算/续跑 |
| 38-A1 | `Agent.from_runtime` 直接调用唯一内部 `_init_from_runtime(deps, options, callbacks, branch_context)`；旧 88 参数 __init__ 单向归一化到 typed objects；保留别名优先级、回调与资源共享；修正 OnToolCall/context_budget_for 注解 | 旧签名、测试直接调用与过渡 kwargs helper 尚在，BranchEngine 装配与回合/分支状态所有权尚未迁移 |
| 38-W1 | `chat_state.js` 纯 reducer 接入 ChatPane：版本和流修订号、快照、缓存切换、提交去重、关闭；重同步绑定真实会话与打开代次，拒绝 A→B→A 后的旧响应、旧修订、错误会话；远端迟到回复和销毁后的请求同样受代次保护 | 更完整的工具卡片、审批、取消、断线重连、跨面板的真实浏览器 E2E；audit/dialogs 的 W2 |
| 38-X1 | IPC 已知/未知异常及连接超时分类，Unix/pipe 不可序列化响应回退错误信封，日志使用已知协议操作名（不可信 op 不直接输出）、类型与随机请求 ID；避免响应已经开始写出后再发送第二份错误；取消传播及 future 清理回归 | 对其余子进程/后台任务/验证和持久化逐点复核；其他平台 full strict 仍延后 |

E2E 原有测试错误访问 GET /login（实际只有 POST），且定位不存在的 button[type=submit] 属性；修正为 GET / 返回 401 登录表单，按真实按钮语义提交登录并等待 WebSocket hello 响应，只忽略已确认的登录文档预期 401，不忽略登录后错误；不能只断言 DOM 存在。Windows CI 增加本批 IPC/typed 构造回归及原生 IPC roundtrip/异常信封用例。真实模型调用仍未授权，不启动付费任务。

本地评审验证：强制 E2E 使用真实 Playwright 1.52.0 + Chromium（非 skip）1 passed；node --test 10 passed，最终定向 Python 49 passed。本批全量首次回归 2763 passed / 16 skipped / 10 failed（9 项既有 IPC/测试环境 Git 祖先限制，1 项 0.4s 分支阈值测试在并行负载中失败，最终定向复测 observe/enforce 均通过）。后续少量补充回归包含在最终定向结果，不用首次全量结果冒充最终版本官方 CI。

下一步优先进入 A2 回合事务和 A3 分支生命周期，在 W1 基础补 W2；E1-preflight（累计预算/原子 checkpoint/实际被测 SHA）可以独立实现，获得费用授权后再跑真实配对。保留现有安全门禁和原始基线，不以 A1 工厂接线或 W1 单测数宣称核心/前端完整治理结束。

CI 首次复验发现 ubuntu-latest 已变为 26.04，Playwright 1.52.0 不支持其系统依赖安装；将独立 web-e2e runner 固定为 ubuntu-24.04（与固定浏览器版本匹配），不降级测试、不放宽安全门禁。


## 12. 第二批实施记录（A2 / A3 / E1-preflight）

稳定基准 [03c4a79](https://github.com/MGter/xStreamGent/commit/03c4a79546c34c3d85fe820bbdd9e3446d6352ba)，[CI 52449201846](https://github.com/MGter/xStreamGent/actions/runs/52449201846) 五项通过（Linux 2767 passed / 25 skipped；Windows 281 passed / 16 skipped；native bwrap 1 passed；真实 Chromium 1 passed；lint/type/eval smoke 通过）。

- A2：RoundTransaction 持有回合内提示、压缩和重试计数、有效工具调用与并行提示；_run_round 外层统一事务、_run_round_body 继续唯一执行循环。补齐准备阶段取消不保留前一回合终态，异步关闭取消仍复位 freeze context、request_id 和审批窗口。已完成的回合结果不被迟到取消覆盖。内存 settlement 不是持久化交付/Session 结算承诺，后续仍需分离请求、工具、实际持久化边界与状态所有权。
- A3：BranchEngine.from_runtime → _init_from_runtime（limits/review_policy/bindings），旧 24 参数签名单向适配；与 A1 一致。仍保留兼容入口，不宣称已经迁移分支生命周期、信箱和评审状态机，继续按 A3 原计划。
- E1-preflight：真实模式要求明确模型、累计费用与 token 限制、检查点路径。单次美元预算取配置上限与剩余累计预算较小值；累计值仅已知支出，不是账单硬上限。预算/用量覆盖不完整、观测 Harness 或主模型不匹配暂停；每次模型请求前先持久化未结算尝试，结束后原子结算（fsync 文件 + replace），同检查点独占锁。恢复核对完整指纹（包含 hidden checker/参考解哈希）、策略顺序及配置、模式、seed、baseline、记录身份/无重复，未知费用或未结算尝试不自动重试。
- 被测版本预检使用绝对 Python 解释器 + -m xsgent，直接验证该解释器导入的实际干净源码 Git full SHA 和工具 schema hash，分别记录评测器 SHA/源码哈希与被测 Harness SHA，每次出发前复核；尝试后利用实际会话 meta SHA 和主请求 model 遥测再核对（不等于 provider 响应版本已完全证明）。不透明 wrapper 在真实模式拒绝；用户可用 XSGENT_EVAL_CMD 指向冻结 checkout 的解释器入口。已做无模型调用的独立干净 worktree 探测，确认被测全 SHA 为 03c4a79。实际费用、网关/模型配置和真实调用需作者授权，未执行真实付费模型。
- 首次全量本地回归：2783 passed / 16 skipped / 9 failed；9 处均为已知 IPC socket 与测试环境 Git 祖先限制。新增的取消、预算、续跑及指纹测试定向验证 62 passed；追加 hidden checker、fake/live 比较和类型收口验证，不将首次全量结果标为最终候选官方 CI。

_run_round 从 643 行拆为外层 91 行与循环体 564 行，不等于总复杂度降低；继续按实际状态与事务边界收敛。

下一步补 A2/A3 剩余事务状态所有权、迁移测试与旧参数退场，W2 继续；E1 真正跑分前先明确模型、权限、提供方价格和总预算，不借此新增产品能力。


## 13. 第三批实施记录：38-A4a/A4b

- 迁移既有测试对扁平 Agent / BranchEngine 的调用；差异核对时，除专门的构造契约测试外，迁移前后的测试 AST 在构造调用名称和导入归一化后保持一致。
- 删除生产旧构造签名（Agent 87 → 4、BranchEngine 23 → 3，均不计 self），删除无调用者的 agent_kwargs_from_runtime。from_runtime 委托单一 typed __init__，核心初始化逻辑仍为原 _init_from_runtime。未改变状态机、调度规则或预算行为。
- 这是内部 Python 构造 API 变更。仓内生产入口已使用 from_runtime；未发现 README/用户手册对扁平构造的稳定性承诺。外部直接调用旧 API 的代码必须迁移；CLI、配置文件、Web wire 协议按原契约保留。旧设计稿中的构造示例仅为历史记录。
- 测试专用过渡工厂保留扁平参数及历史别名映射，禁止引入生产代码；新增测试优先直接构建 AgentDependencies / AgentOptions / AgentCallbacks / BranchContext、BranchEngineLimits / BranchReviewPolicy / BranchRuntimeBindings。后续随涉及测试逐步删除过渡映射，不机械重写全部测试。
- 下一步：A2/A3 状态所有权和持久化边界继续收敛，W2 Web 核心交互与协议测试，E1 在明确付费预算后执行真实评测。不可将此签名精简当作核心状态迁移完成。

本地审核：生产源码净删 426 行（不含测试及文档），测试过渡工厂新增约 389 行，不能表述为全仓等量减重。首次全量 2792 passed / 16 skipped / 9 failed（与前批相同的 4 个 IPC socket 权限失败与 5 个 /tmp Git 祖先环境失败）；补回构造属性、回调调用及别名优先级断言后的定向测试 21 passed / 1 skipped，Ruff 和 Pyright（0 errors）通过。官方跨平台 CI 仍待本批推送后验证。


## 14. 第四批实施记录：38-R1–R4

基准为本地 A4 提交 3a2518a。按既有契约重构，不引入新框架。

| 模块 | 原函数行数 → 当前 | 内容与边界 |
|---|---:|---|
| R1 multi_audit.aggregate_multi_audits | 793 → 103 | 失败分类、目标/压缩/审批、可靠性、维度聚合 accumulator；保留既有统计公式和输出 schema |
| R2 web.server.create_app | 533 → 133 | auth/files/ws 独立路由，WebAuth 与 cookie 命名、桌面挑战共同归属 auth；同源、IP middleware、文件权限、生命周期仍由应用统一控制 |
| R3 Agent._run_round_body | 564 → 137 | 6 个阶段函数，RoundTransaction 仍是单回合结算及计数权威；测试在实际压缩模块注入，不保留两层测试专用代理 |
| R4 Agent._run_branch_turn | 475 → 88 | 分支准备、监控、交接、等待、清理及结果聚合；父取消先设置 cancelled，按子会话 ID 查询后台写者，有 pending 时不 finish worktree，保存待结算清单。非本次任务启动的兄弟后台任务不参与结算 |

生产源码净增 884 行（新模块及显式上下文对象），不是全仓减法。round_phases / branch_turn_phases 仍分别直接引用 36 / 19 个 Agent 私有成员，属于同层受控耦合的阶段过渡，不能作为状态所有权迁移完成的证据。后续优先清理实际的依赖与持久化事务，避免继续创建只转发的模块；重复取消、嵌套分支写者和跨进程/远端写者边界仍需独立证据。

审查：9 组审计输入（含空输入）对旧版报告逐字段等值校验；审计专项 36 passed。逐个核对提取的 auth/files/ws 路由处理体，差异限于绑定和职责模块移位；没修改鉴权契约。发现并修复跨模块私有 import（WebAuth 收口到 auth 路由模块，保持既有分层守卫而不增白名单）；补了父取消与 owned writer / pending manifest 不提交的两条测试。回合/分支与结算专项 22 passed；压缩/上传注入专项 4 passed；Ruff、Pyright 通过。

下一阶段仍为 A2/A3 状态事务收口、W2 Web 状态和真实浏览器测试、E1 预算确认后的真实模型基线。优先做证据与实测，不扩展产品功能。

最终全量本地回归 2793 passed / 16 skipped / 12 failed；其中 4 个 IPC socket 权限失败、5 个测试目录 Git 祖先环境失败，与既有环境限制一致；另 3 个会话临时工作区隐藏测试因尝试将 pytest 临时目录置于非 /tmp 路径失败，单独回到 /tmp 后通过。Web/分层/取消等定向 119 passed，最终类型检查 0 errors。原生 CI 和真实浏览器验收须在推送后验证；不把本地环境失败写成全绿。


## 15. 状态所有权专项（S1：第一条迁移链）

基准 91dccba。按职责赋予唯一写入口，而不是按目录划线。下表中的“目标”不是对全仓现状的完成声明。

| 状态 / 生命周期 | 权威持有者 | 迁移现状与不变量 |
|---|---|---|
| 单次工具循环：重复守卫、截断/结构化重试、写进展、工具数、终态 | RoundTransaction | RepeatGuard 纳入事务，删除无人读取的 Agent._turns_used；每次 _run_round 创建新实例，跨轮 /goal 仍是不同生命周期，不擅自改变已有重复判定 |
| 单次模型请求的完成事实 | CollectedModelTurn（既有 stream_reducer 模块） | 请求结果、模型 ID、用量、完成原因和计时作为一个显式返回值，删除共享 _last_call_timings / _last_finish_reason；调用中的实时档位、Provider SDK 内部重试仍沿用现有策略 |
| 会话历史、用量、验证事实 | Session / SessionStore | 仅通过既有事件与持久化接口写入；不新增第二套日志。SessionStats 是会话进程内统计投影，一次计算前缀变化同时返回说明和分段供遥测消费，删除重复比对 |
| 工作区文件状态与可见性 | WorkspaceState / FileHintProjector / WorktreeStore | WorkspaceState 与提示投影仍是各自权威持有者；worktree 状态从实际 store 结果投影到 BranchEngine，非执行阶段直接改 snap；剩余缓存失效路径下一切片收敛 |
| 分支生命周期、累计用量、worktree 投影 | BranchEngine | record_phase 只接受当前注册 handle 的当前 run_id 和活跃状态，拒绝已取消/旧 run 的阶段回调；record_usage 必须携带 run_id，取消结算用 reconcile_usage 归入引擎；worktree 状态按 run 身份回填，部分答案仅由引擎发布；仍有其他 handle/信箱/评审写入口待清点 |
| 模型路由和安全配置 | 请求开始时的配置及现有 RuntimePolicy | 先冻结本次调用完成事实的模型标签，避免回调改模型导致已完成调用的账目被改写；不改变当前 live effort 切换策略，不宣称 Provider 请求对象整体不可变 |
| UI | 事件/快照视图 | 子 Agent 的阶段回调先经 Engine 准入，只有接受后才投影到父会话/UI；不将 UI 投影作为分支状态真源 |

本次取消和失败路径仍沿用原 RoundSettlement 单次结算及审批窗口清理，不自动重试未知副作用。回合后三个阶段（用量及预算、无工具回复、工具截断保护）不再接受 Agent 整体对象或访问其私有字段；显式传入现有 Session、ContextPipeline、回调与必要配置。AST 守卫防止重新引入万能 Agent 依赖。跨回合全局 step 序号保留在外层 Agent 调用编排，不误迁到短生命周期 RoundTransaction。

剩余工作顺序：

1. S2：梳理请求装配/压缩/工具批次剩余 31 个 Agent 私有成员引用，先迁实际状态写入口，再减少依赖；优先 WorkspaceState 读缓存与 FileHintProjector 失效、MCP discovery 和工具执行事实。不得新造重复状态容器。
2. S3：梳理 BranchHandle 的生命周期和所有写入口，按 run 身份完善取消、恢复、worktree finish 与跨进程写者结算；核验旧回调不污染新 run，剩余 19 项分支执行阶段私有依赖逐一评估。不得单凭本批阶段/用量回填便宣称完整状态机迁移。
3. S4：冻结基准、用已完成的 E1-preflight 做真实模型单 Agent 与协作验收比较（等待作者指定模型及费用预算），W2 继续，不再仅按文件大小决定减法。

验收证据：119 个回合黄金轨迹/故障注入/工具与统计专项通过；40 个分支专项通过。新增测试覆盖独立事务重复守卫、前缀变化单一来源、模型回调切换后的历史账目、迟到 run 回调及重启恢复、无 Agent 私有状态依赖。真实付费模型未调用。

量化记录：round_phases 直接访问 Agent 私有成员种类 36 → 31；分支阶段针对 snap 的直接字段写入已清零（AST 守卫），不是所有 BranchHandle 可变字段都已迁移。源码净增 65 行用于明确调用结果与 run 身份门禁；不引入新运行时框架或通用 Context。最终全量首轮 2801 passed / 16 skipped / 9 failed（与前批相同的 4 IPC 与 5 Git 祖先环境限制）；随后补齐重启及 AST 守卫专项 8 passed，最终 Ruff、Pyright 0 errors。正式跨平台 CI 待推送。


## 16. 状态所有权专项 S2：工作区证据与批次事实

基准为 0fe564c。本批不改变权限审批/先读后写/远端平台策略，不新增第二套文件账本。

| 原问题 | 已收口的唯一持有者与行为 |
|---|---|
| 同根 Agent 共享 FileStateTracker，原 context_reads 仅以行范围和 call_id 索引 | FileStateTracker 保留唯一磁盘记录和分页缓存；上下文证据改按 session scope + 行范围索引，单文件最多保留 128 条，旧条目安全淘汰。兄弟会话仍共享有效磁盘记录，但不能因复用 call_id 误认为自己看过兄弟的读取结果 |
| 判定读去重时查 Session 完整历史而非模型本次实际可见内容 | ContextPipeline 从实际请求抽取唯一且完整的工具结果 ID；ToolBatchSettlement 冻结可见 ID 并剔除当前批复用的 ID；不再用 Session 历史替代请求视图。裁剪/压缩也按会话 scope 驱逐，磁盘实际修改仍使所有会话中目标路径的读证据失效 |
| Agent/round_phases 分别操作 WorkspaceState 读缓存、FileHintProjector 去重签名 | WorkspaceState 统一接收 context_rebuilt / apply_context_trim 与 render_file_hint；提示投影仍是投影，不持有第二份文件事实。切会话时重置投影签名 |
| ToolRuntime 只在普通写工具返回时失效缓存 | finally 根据真实 changed_paths 精准失效，包括失败/取消前已产生的修改；传统写工具缺少事实时保守按参数失效；远端路径不当本地路径解析。改动进展、验证时序依据真实 changed_paths，不把 no-op 或无证据的成功文本当成已修改 |
| Agent._pending_discovery 与 _spawn_batches 以 call_id 全局传递 | discovery 按调用位置随批次显式传递；batch_id 与实际可见读结果由 ToolBatchSettlement 持有，contextvar 按 session_id 和原始调用身份核验。删除两个跨批映射及 Agent 私有提示投影字段 |
| gather 中某调用/UI 抛错后兄弟协程仍可能在结算后继续 | 失败/取消时先取消并等待同组兄弟调用退出，再从 ToolBatchSettlement 按原顺序补齐持久化工具结果；已确定终态不得被晚回调覆盖。未知副作用保留 unknown，不假定取消等于撤销。后置钩子异常不抹去已知 changed_paths；已注册的非动态工具使用实际 read_only 声明，不因复用旧工具名就推断无副作用 |

验收新增：同根双会话读取 ID 冲突、按 scope 压缩/共享磁盘写失效、实际请求视图与历史不一致、重复 ID/裁剪占位、失败与取消前已提交修改、回调异常并发结算、批次元数据不跨批、后置钩子失败仍保留写事实、旧终态不覆盖、继承 contextvar 身份与被替换的内置工具分类。第一轮全量 2809 passed / 16 skipped / 9 failed，均为前批已确认的环境限制（4 IPC、5 Git 祖先）；最终专项 42 passed，扩展的 Agent/goal/gate 专项 109 passed，Ruff / 定向 Pyright 通过，真实跨平台 CI 待推送。

量化：round_phases 对 Agent 私有成员直接引用种类 31 → 28；Agent 删除 _pending_discovery、_spawn_batches、_file_hints，生产源码净增 141 行用于状态范围、确定性证据与结算防护，不宣称 LOC 减重。剩余请求装配/压缩编排仍耦合 Agent；已有文件记录表未替换，未知 shell/外部进程写入仍由版本/摘要检查发现，不宣称所有外部副作用可精确枚举。嵌套运行/重复取消/远端及后台进程写者的完整持久化结算与恢复仍属于 S3。下一步优先收敛 BranchHandle 生命周期、信箱、评审、pending_settlement 的写入口，不增加通用控制器。


## 17. 状态所有权专项 S3：分支生命周期 / 信箱 / 评审 / 结算恢复

基准 f38037a。目标是控制真实的状态转移及交付前提，不新增调度框架。

| 边界 | 本批实际落地 |
|---|---|
| 分支运行回调与信箱 | Engine 按注册句柄、run_id、活跃/取消/停止状态准入 drain、action、injected、预算/超时提醒，子 Agent 不再直接 append 或跨 run 修改记录；内部提示走 Engine 的信箱持久化，关闭期间拒绝新分支及投递 |
| 停止及恢复 | BranchSnapshot 持有 stopping、pending_settlement、handoff_id；停止偏序先持久化再等待旧任务清理；禁止暂停清理期间提前唤醒、拒绝停止事务重入，等待稳态不忽略 stopping。旧 runner 即使吞掉取消，也不覆盖暂停/终态；崩溃留下 stopping 标记则恢复为待结算而非自动续跑 |
| 评审身份与终态 | 生产 branch_review 通过 submit_run_review 验证真实 verifier 当前 run 与目标的指定 verifier 关系；旧评审回调不复活目标，暂停/终止后不再启动孤儿 verifier。先提交通过但 verifier 随后失败/超时，不能自动放行 |
| 评审恢复 | SavedBranch 保留结构化条目结论与事实摘要；未完整结算的 verifier 在恢复后旧 verdict 失效，须重新逐项举证；目标与 verifier 关系失效则阻塞，不伪造通过 |
| 后台写者与 Git 结算 | 正常完成、超时、取消均核对子会话/后代的后台进程状态（不把兄弟任务算入）；worktree 分支还检查未结算后代。待结算则不 finish、不交付；二次取消期间已知未结算亦先登记。Git finish 线程取消/异常不得报告成功，已知 pending worktree 由 Engine 统一登记并持久化 |
| Handoff 与工作树 | 原子预留 handoff ID，避免同根并发争夺同一编号；工作树新增 pending_settlement 状态，阻断 reopen/finish/apply/rm（含 force），prune 保留现场；只读状态/diff 可用于核对。reopen/finish/rm/prune 和待结算标记共用现有仓库级排他锁 |
| 合并队列 | 当候选明确关联的已登记 worktree 处于 pending_settlement 时，拒绝入队、将已有未交付候选阻塞，并在实际交付前复核；此前通过的候选同样不能绕过待结算标记 |

验收新增：暂停旧任务吞掉取消和并发唤醒、陈旧 run 的提示/阶段回调、停止中断恢复、handoff ID 并发预留、待结算工作树拒绝各类破坏性操作及已通过合并候选、verifier 通过后失败、重启时未结算通过必须重新提交、正常结束/取消/重复取消及后代写者清理。全量首次 2819 passed / 16 skipped / 9 failed（已知 4 IPC 与 5 Git 祖先环境问题）；最终分支、恢复、审查、工作树与合并队列联合专项 80 passed，Ruff/Pyright 通过。官方原生 CI 仍待推送。

真实边界：本批只阻断本进程可见的已知 writer 或已持久化待结算状态；未建立全仓跨进程运行租约，进程崩溃发生在持久化标记之前、远端/脱离进程写者、损坏元数据、同一仓库未关联 worktree ID 的手工提交，以及 drain 与子会话落盘之间的 exactly-once 消费仍需独立证据。待结算状态不提供盲目自动清除；人工必须核验写者退出、候选版本及未提交工作后再重验，不应直接改状态文件绕过门禁。工作树变更锁粒度为仓库级，尚未测性能影响。

本批生产源码净增约 419 行，branch_turn_phases 对 Agent 私有成员引用 19 → 18；所有权收益主要体现在旧回调不能修改新运行、结算事实有可恢复的写入口，而非 LOC 下降。不是完整的分支状态机再造，也不宣称所有生命周期耦合已消除。下一步应停止非证据驱动的拆分，先验证整批提交的官方 CI，再按 E1-preflight 做真实模型配对评测（待作者批准模型与预算），据此决定 S4 减法、W2 前端及剩余风险专项。


## 18. W2 本地候选（2026-12-29）

详见 [0040 W2 实施手册](0040-web-reliability-implementation-PLAN.md)。本批实际应用六个上传补丁（A、B1–B4、C）并审查修复。保持 ESM、原 Web wire、真实 Core 权限与结算，未增加产品运行时依赖。Node 35 项通过，锁定 TypeScript 5.9.3 并加入官方 CI 检查（七个纯状态模块和协议正反样例，Api DOM 编排暂不全量 checkJs）。新增真实 Chromium 与确定性脚本模型，对 E01/E02/E03/E04/E06/E10/E13（双 viewport）实际运行；审批以工作区 marker 文件真实副作用核验，设置以 identity.json、目标 Session 和重新读取验证。

重点审查修复：补丁中未转义的字符串换行导致 dialogs.js 无法解析；fake LLM stream_turn 接口、stop 按钮定位、测试环境辅助请求隔离、同批审批的正常/拒绝路径；设置显式绑定 state.meta.id，单开窗/单飞保存、未知写入不冒充已保存、密钥不可由读回证明、保存后仍有新编辑不得关窗、重启不抢占保存；连接 replacement waiter 清理、hello 代次、legacy done resync 真实调用；审批内容改变需重新展示、unknown 不得重复提交直至权威快照确认；审计 compare 与过期查询保护、子代理 modal/worktree 轮询代次和卸载清理。前端状态投影不得更改后端权限或交付事实。

尚未覆盖 E05、E07–E09、E11–E12 全部浏览器场景，跨标签页/跨进程 CAS、全 Api 类型化及 W2-D CSS/性能暂缓。不得宣称 W2 已完全闭环。0039 cache-aware Micro-Fork 仍为独立 Deferred 候选设计，不实施。真实模型调用未获费用授权，未执行。

本地全量复测 2823 passed / 16 skipped / 10 failed（9 个既有环境失败；另 frozen regex helper 并发超时，独立重跑 1 passed）。Ruff、全量 Pyright、局部 checkJs 通过；Web/架构 44 passed、最后审批/设置真实 Chromium 3 passed。
