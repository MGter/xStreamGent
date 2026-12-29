# xStreamGent 0035 核心职责收敛与渐进重构实施方案

> 当前状态（2026-12-29 / d0eea18）：**部分实施**，后续执行以 [0037 PLAN](0037-next-stage-hardening-and-core-consolidation-PLAN.md) 为准。
> 原版本：R1（明确 PR1 canonical 工厂与 PR2 兼容约束）。
> 日期：2026-12-29（UTC+8）
> 复核基准：[master / 965a06c727d3115b15d659c3da433187d13183fe](https://github.com/MGter/xStreamGent/tree/965a06c727d3115b15d659c3da433187d13183fe)
> 基准 CI：[52420006415](https://github.com/MGter/xStreamGent/actions/runs/52420006415)：Linux 2671 passed / 25 skipped；Windows 定向 229 passed / 16 skipped；Ruff、Pyright、eval-smoke 均通过。
> 关联：[内核契约](https://github.com/MGter/xStreamGent/blob/965a06c/docs/architecture/kernel-contract.md)、[0034](https://github.com/MGter/xStreamGent/blob/965a06c/docs/designs/0034-delivery-verification-runtime-audit.md) F10、决策 0044。
> 性质：基于原基准源码、AST 统计、直接调用点和当时测试的设计复核。以下行号、规模及数据均是历史基准，不是当前树统计；原设计阶段未运行付费模型评测。
> 实施优先级：[0036](0036-process-environment-and-sandbox-hardening.md) 的剩余安全闭环（特别是 Git 控制面与实际权限语义）仍优先，避免同时改动安全关键路径与核心重构。

### 实施状态速查（相对原 PR 编号）

| 批次 | d0eea18 实施进度 | 后续 |
|---|---|---|
| PR0 | 行为回归与 fake smoke 基线已建立 | 完整 golden trace / 真实配对评测仍按需验证，不以 fake 代替真实模型 |
| PR1 | Agent/BranchEngine 强类型 from_runtime 工厂、主界面及子分支装配、回调映射已接入 | 原构造签名及 dict 转发兼容层仍保留 |
| PR2 | MultiAgentRoiAccumulator 收敛原 32 参数函数，multi_audit 聚合缩小 | 其他审计域及 tools_audit 尚待收敛 |
| PR3 | 分支配置解析片段已抽出 | 其他配置来源和上下文仍需维护 |
| PR4 | 会话 freeze/unfreeze 路由分组已提取 | create_app 大量路由仍保留 |
| PR5–6 | 评审事实纯函数、goal 无进展护栏、本轮准备与 child session binding 已抽出 | 核心回合、流式 reducer、分支结算尚未完成职责迁移 |
| PR7 | 兼容路径保留 | 必须待生产与测试调用方迁移、行为等价后再收口 |

当前 AST：loop.py 6906 行，_run_round 643、_run_branch_turn 502、_collect_turn 354，multi_audit 聚合 883，create_app 907；以行为契约及维护成本而非行数作为拆分目标。验证见 [当前状态](../current-status.md)。

## 1. 总体判断

问题成立。真正的债务不是六个大文件比内核目录大，而是**装配、生命周期、状态变更、计算规则、展示和传输在同一实现中交织**，一次局部修改必须理解大量无关细节。

不过不能直接用“858 行内核 vs 6809 行 loop”认定契约失败。内核契约本来就规定 Scheduler 由 loop 编排、Transport 在 llm.py、Telemetry 在 Session、文件事实还在 file_state.py。七项是逻辑职责，不是七个独立服务；kernel 目录越大不意味着越好。

本次应采取：

1. 先收构造边界和配置，再移动逻辑。统一装配是收益最高、相对易验证的切入点。
2. 先拆纯规则、确定性计算，再动并发生命周期。审计聚合最适合做低风险重构试验；请求取消、分支结算和主循环最后处理。
3. Agent 仍是执行门面，BranchEngine 仍是分支树运行状态的唯一拥有者，既有内核薄层继续复用，保持进程内受控耦合。
4. 不引入通用 DI 容器、内部 RPC、事件总线、继承式 Controller 体系、没有第二实现的 Protocol，或一个装下 87 个参数的 Any 字典。
5. 结构搬移与改变行为分别提交。发现缺陷时先单独补回归并修复，不能用重构掩盖策略变化。

推荐实施顺序：**PR0 行为基线 → PR1 装配收口 → PR2 审计纯计算 → PR3 配置解析 → PR4 Web 路由 → PR5 Branch 状态与评审 → PR6 运行循环 → PR7 收口。** 每批均能独立合并和回退。

## 2. 最新源码复核

| 文件/函数 | 当前事实 | 主要问题 | 处理优先级 |
|---|---|---|---|
| agent/loop.py | 6809 行，Agent 类 1145–6809；82 个方法；__init__ 1155–1483，87 个关键字参数（不计 self） | 装配、回合、工具、请求、分支及结算交织 | P0 收装配、P1 渐进提取 |
| _run_round | 3715–4371，657 行；AST 有 52 个不同直接 self 成员、17 个 self 方法调用、4 个直接属性赋值名称 | 巨型顺序编排，搬整个函数只会转移依赖 | 后期按阶段提取 |
| _run_branch_turn | 2154–2706，553 行；24 个直接 self 成员、10 个 self 方法调用 | 子会话/工作区/预算/取消/持久化交叉 | 分支结算稳定后处理 |
| _collect_turn | 4982–5335，354 行；另有 _collect_turn_inner 5337–5486（150 行） | 请求预算、流式事件、重试、使用量与前端回调 | 按请求事务提取 |
| agent/branch/engine.py | 3546 行；BranchEngine 543–3267，72 个方法；__init__ 546–634，23 个关键字参数 | 同一对象承载树生命周期、评审、信箱、预算与恢复 | 先策略值对象和纯规则 |
| _handle_verifier_turn_done | 2286–2598，313 行；20 个直接 self 成员、12 个 self 方法调用 | 评审结束涉及 slot 释放、重调度与落盘 | 独立决定，保留 Engine 执行副作用 |
| app/audit/multi_audit.py | 1140 行；aggregate_multi_audits 116–1140（1025 行）；209–736 为主遍历，828–1140 为大字典输出 | 指标累积、分母及序列化混杂 | 高收益纯计算拆分 |
| app/audit/tools_audit.py | 812 行；aggregate_tools_and_commands 22–638（617 行），aggregate_extensions 641–812（172 行） | 事件关联、工具/命令汇总、读证据、发现漏斗混杂 | 优先拆出独立统计域 |
| web/server.py | 1719 行；create_app 211–1132（922 行）；20 HTTP 路由、2 WebSocket、1 静态挂载 | 路由、鉴权、资源与生命周期闭包交织 | 按路由组注册，统一安全上下文 |
| config.py | 2909 行；load_settings 2367–2909（543 行）；Settings 456–547 含 80 个标注字段 | 值来源、兼容键、校验和组装交织 | 先纯解析，保留 Settings 形状 |
| agent/kernel/ | 6 实现模块 + __init__.py，共 858 行（budget 75、context_pipeline 135、contracts 121、security 112、tool_runtime 231、workspace_state 146、__init__ 38） | 已有明确薄层，不应为降低 loop 行数重造 | 复用既有机制 |

注：AST 的 self 成员统计是直接语法引用，不等于真实的间接状态依赖或运行成本。用户原审计行数来自早期基准，0034 后主文件有所增大。评价应以当前 pin 住的源码为依据。

### 2.1 调用点：为什么先收装配又不能一刀切

AST 查找直接名称调用（不包含动态注入、字符串、反射和别名调用）得到：

| 接口 | 正式代码直接调用点 | 测试中的直接调用数 |
|---|---|---:|
| Agent(...) | app/turns.py:727（顶层）；agent/loop.py:1935（_make_child_agent） | 159 |
| BranchEngine(...) | agent/loop.py:2011（_ensure_branch_engine） | 54 |
| aggregate_multi_audits(...) | app/audit/aggregator.py:881 | 3 |
| aggregate_tools_and_commands(...) | app/audit/aggregator.py:589 | 4 |
| create_app(...) | web/server.py:1663 | 9 |
| load_settings(...) | cli.py、desktop/app.py、web/server.py 等直接调用 | 108 |

只有两条正式 Agent 装配路径，是极佳的切口；但测试广泛直接构造旧 API。不能直接删掉 87 个参数，让全部测试迁移后再临时调通，也不能用不受校验的 kwargs 隐藏未知字段。

## 3. 目标架构：不增加新层

沿用 L0–L4。下列模块名仅是建议落点，应优先复用既有模块；不要求全部新增。

    L0  config.py                  Settings、公开加载入口、默认值和兼容契约
        config_parse.py（必要时） 纯解析与校验，不反向依赖 config 门面
    L1  agent/loop.py              Agent 公开门面及唯一回合编排者
        agent/runtime_config.py    构造所需的强类型值对象、参数规范化
        agent/goal.py              复用现有目标模型及评估机制
        agent/turn_request.py      如有需要，单请求收集与边界结果
        agent/branch/              复用 engine、ledger/router/models/review_facts/budget
        agent/kernel/              现有 WorkspaceState/ToolRuntime/SecurityGate/ContextPipeline/BudgetController
    L2  extensions/ remote/ terminal.py（保持既有契约）
    L3  app/turns.py               UI/Settings/服务装配为 Agent 输入
        app/audit/                 事件标准化、统计域和报告输出
    L4  web/server.py              路由/中间件/lifespan 组合
        web/routes/                必要时按 HTTP/WS 域拆分；复用已有 web/ops
        CLI、TUI、Desktop          不增加平行业务逻辑

| 状态域 | 单一责任对象 | 禁止的做法 |
|---|---|---|
| session 消息、审批与验证事件 | Session/Store 既有追加日志；Agent 负责回合时序 | 子控制器维护第二份消息历史或事件序号 |
| 回合预算、步骤、请求 ID、取消、pending tool call | Agent 的单回合状态域；预算裁决委托现有 BudgetController | 上一请求耗时及计数成为全局单例 |
| 文件身份、版本、已读范围、缓存 | WorkspaceState/FileStateTracker | 拆出 ToolController 后建另一套缓存 |
| 分支 handle、槽位、状态及恢复 | BranchEngine，现有 Graph/Ledger/Router/WorktreeStore 边界保持 | 审查模块直接单独写快照或重复启动子任务 |
| 连接池、模型路由、客户端关闭 | ModelPool 与明确 owner. 注入的借用对象不代表拥有 | 子 Agent 关闭共享池、改共享 LLM 请求参数 |
| 权限与鉴权 | SecurityGate / ApprovalService；Web Auth 与统一网络中间件 | 各路由复制登录或绕开批准 |
| 验证报告判定 | verification/reducer.py 既有规则 | 各 UI、审计重复判断成功 |
| 审计统计 | 规范化事件及局部统计累积器 | 另存业务事实、漏分母或将未知作零 |
| Web 资源 | 每 app 实例 Hub/TerminalPool/OfficePdfCache/auth；lifespan 统一关停 | module-level Hub 或关闭借用资源 |

## 4. PR0：冻结行为基线

这是后续重构的第一项实际工程工作。现有 CI 通过不意味着行为等价测试已经足够。

- 基准 SHA、CI、schema 版本、默认配置记录在案。使用脚本模型、一次性仓库、合成/脱敏日志与固定时钟；不把用户私有日志存入仓库。
- 构造兼容矩阵：主/子 Agent、默认值、显式 None/False/0、新旧 branch 键、默认模型/来源优先级、权限模式、可选回调、首次无模型启动。
- 确定性 trace：工具正常/拒绝/重试/无效结构化输出、请求预算、取消/恢复、结构化评审、exact verified set 交付、目标空转与混合验证；比较事件顺序和全部重要字段。仅随机 ID、时钟等明确非确定字段允许归一化。
- 审计 golden：空会话、旧日志、缺 telemetry/部分 token/cached、重复事件、混合币种、分支失败及无验证、截断/缺 scope、读证据变化，对比**完整 JSON**（null、列表顺序、舍入均保留）。
- Web 契约：路径/method/name、状态码、cookie flags、Origin、配对票据重放、HMAC challenge、文件范围、WS frame、lifespan 启动关闭次数。
- 已知本地容器环境失败不能当成新增回归，也不能以删除断言让测试变绿；硬门禁是对应基准的真实 Linux/Windows CI。

验收：PR0 只新增契约/安全回归、夹具及基线；正式代码行为不变。

## 5. PR1：收敛 Agent / BranchEngine 装配签名（最高优先级）

### 5.1 canonical 构造形态

使用普通、冻结的 dataclass，不使用 DI 框架。三组对象要内聚，不能把 87 个参数改为一个 87 字段无类型大包：

| 对象 | 放入字段 | 不能放入 |
|---|---|---|
| AgentDependencies | llm、registry、approval、ask、auto_review、model_pool/factory、compact/judge/clean/digest 客户端及扩展能力 | 本轮 token 计数、当前 session 历史 |
| AgentOptions | TurnLimits（turn/token/usd/parallel/structured 上限），ContextOptions（context/compact/vision），BranchOptions（depth/slots/timeout/context/review/router），既有 RuntimePolicy、checkpoint/worktree 验证及安全规则 | 整个 L0 Settings、UI renderer、共享 mutable 请求状态 |
| AgentCallbacks | on_text/on_reasoning/on_tool_call/on_tool_result/on_usage/on_notice/on_status/on_activity/on_step_* 等现有类型及 no-op 默认值 | 业务状态、权限裁决或统一全局事件 dict |
| BranchContext（可选） | branch_id/role、共享 Engine、信箱/取消信号、执行者特定引用 | 跨会话全局可变状态 |

canonical 形态：PR1 明确选定 `Agent.from_runtime(deps=..., options=..., callbacks=..., branch_context=...)` 与 `BranchEngine.from_runtime(limits=..., review_policy=..., bindings=...)` 作为唯一强类型生产装配入口；原 `__init__` 保持向后兼容转发，避免在单个 `__init__` 上同时堆叠 91 个新旧参数污染 Pyright 与 IDE 签名提示，待调用方迁移完成后再于 PR7 收口。options 只保存静态选项；冻结引用并不等于引用的资源深度不可变。RuntimePolicy 已经存在，复用它，不再增加一份语义重叠的 LoopPolicies。live_effort_getter、context_budget_for 等是实时解析依赖，不能在装配时固化成配置值。

### 5.2 两处生产装配路径

1. app/turns.py:727 把现有 Settings、renderer、会话、模型目录组装为强类型输入。不允许内核反向 import app，亦不把整个 Settings 交给 Agent。
2. loop.py:_make_child_agent（1911 起）使用明确 derive_child_runtime。新旧子分支角色/模型/effort/预算继承、MCP 过滤、approval.child、ask.child、registry、text/status/notice 回调与共享模型池行为不变。禁止 deepcopy 父 Agent。
3. loop.py:_ensure_branch_engine（1996 起）由同源 branch options 派生 Engine 限额/评审/上下文策略，保留懒加载和已恢复 engine。session.branch_engine 与旧 session.swarm 兼容引用指向同一实例。
4. BranchEngine 的 23 个参数归于分支限额与评审策略值对象、BranchRuntimeBindings（root/store/runner/router/notice/event/provider）。不能重复计算已有 branch/budget.py、router.py 的策略。

### 5.3 向后兼容与完成标准

- 先保留原显式签名作为前向适配器，两形态只进入一个初始化实现；两处正式调用切换为 canonical 输入。
- 按域迁移 159 + 54 处测试调用，保留一组真实旧签名契约测试。不能简单把所有测试替换成新构造后丢掉旧行为测试。
- 旧 subagent_max_turns/max_subagent_depth/max_active_subagents/subagent_timeout_seconds/subagent_model/subagent_reasoning_effort/subagent_inherit_mcp 等与新字段优先级做明确矩阵；新旧形态混用冲突需明确拒绝，不能通过 kwargs 静默覆盖。
- 明确共享 ModelPool/BranchEngine、外部注入客户端、自建资源的 owner 标志和关闭时机。子 Agent 不能关闭父级共有服务。
- canonical 生产入口目标 3–5 个有类型的概念参数；不硬要求第一批 PR 删除全部旧签名。确认调用方迁移后，再在单独提交收掉兼容层，避免长期维护两套初始化。

验收：test_agent.py、test_branch_engine.py、test_config.py、test_subagent.py、test_permission_rules_and_mcp_guard.py、test_prompt_snapshot.py、test_goal.py、test_0034_remediation.py、test_branch_budget_and_handoff.py、test_layering.py、test_kernel_contracts.py。新旧输入对比有效配置、权限、模型来源、工具集、事件、关闭行为完全等价。

## 6. PR2：审计聚合先做确定性减法

保留 app/audit/aggregator.py:589,881 公开调用、schema_version、报告字段及下游。不要让 Web 重做统计公式，不建设通用可注册 Metric 插件框架。

### 6.1 tools_audit.py

aggregate_tools_and_commands 主遍历 74–409，411–433 关联输出回读，443–472 处理事件关联，475–514 排序/分位数，516–638 输出 commands/tools/_meta。

三小提交：

- **ReadEditEvidence**：读范围、版本分组、重复读与首次编辑/重试。提取专用纯累积器，保持 dedup_hit 不代表新磁盘读、未知版本不共用事实、同一 turn/目标路径集合的口径。
- **CommandStats / SpillRecallStats**：exit/timeout/masked failure、prefix、pack/recalled ref、raw_chars 及输出预算。保留先写 spill 后回读的关联和原本顺序；缺失记录不得当作已回读。
- **DiscoveryStats / ToolStats**：MCP 搜索漏斗、延迟暴露、符号/原始探索、hooks、错误分类和分位数。由一个主遍历传递必要事实，保留已有必要第二遍，再由 assemble 返回相同三组字段。禁止每个统计类无限次扫描整个日志。

### 6.2 multi_audit.py

209–736 逐会话累积，738–824 组装衍生数据，828–1140 输出字典。按已有报告域分开，不创造重复指标：

| 专域 | 输出形状 | 关键约束 |
|---|---|---|
| OverallTrend | overall、trend、top_reason_codes/top_rules | 有效分母、按日排序、unknown 耗时及 token 覆盖 |
| ModelCohort | by_model、model_details、model_behavior、by_archetype、by_harness_version、by_protocol | 复用已存在 build_model_details/cohort/behavior；不复制模型口径 |
| DeliveryOutcome | outcome_summary、task_metrics、waste_leaderboard | 复用 outcome/metrics/economics；成功成本纳入失败尝试，分币种 |
| ContextAndDiscovery | context_roi_summary、discovery_summary、filter_roi_summary、estimator_calibration | 证据有/无、覆盖率与分母、真实缓存及读范围 |
| CollaborationROI | multi_agent_roi | 兼容旧 swarm/subagent 与新 branch；worktree assigned/used/merged 与 review evidence 分开 |
| ReliabilityAndGuards | llm_reliability_summary、failure_taxonomy_summary、goal_and_compaction_summary、approval_summary、context_attribution_summary | 保留取消、超时、拒绝、不完整证据的独立分类 |
| ExtensionAndRSI | skills、mcp、skill_window、cross_session_findings、failure_registry、rsi_summary | 复用 skill_window_progress / compute_rsi_from_audits，不新增诊断规则 |

先选 CollaborationROI 与 ContextAndDiscovery 等独立域（局部状态、reduce、finalize），同时保留原模块内被测试直接引用的辅助符号再导出，golden 完全一致后继续；可先保留同文件短函数，独立语义和测试确立后才迁出。

验收：test_audit.py、test_audit_correctness_p0.py、test_audit_modular_and_task.py、test_audit_v2.py、test_audit_repairs.py、test_audit_views_wave2.py、test_audit_orthogonal_ia.py、test_paired_benchmark.py、现行 JS 审计视图及 PR0 完整 JSON golden。空统计返回 null/0 语义、舍入顺序、旧记录兼容、排序、聚合分母不能变。1/100/1000 份合成文档测耗时/峰值内存，建议中位数/P95 变化超过 10% 触发分析，而非单凭一次耗时判失败。

## 7. PR3：配置加载拆成来源、解析、校验、组装

保持 load_settings(env=..., path=..., require_model=...) 与 Settings（80 字段）公开契约。第一步在 config.py 内提取纯 parse 函数；确认依赖是单向的才拆到 L0 config_parse.py 或 config_types.py，并同步分层守卫，不同时建立 config.py 与同名 config/。

1. 来源读取：既有 _load_config_file、load_provider_store、身份/UI 设置只读一次。传明确的 ConfigInputs 值对象或映射，不让各解析器再次读 os.environ 与磁盘。
2. 取值优先级：复用 _pick/_pick_int/_pick_nonneg 等。空环境变量、显式 False/0/None、非法字段的含义对照基准。2390 附近实际 default provider store 的 API key 优先于普通 _pick；不能因为文档写“env > file”而在搬移时改动。先对真实行为建立 fixture，再另议优先级修正。
3. 分域：优先提取 branch（2509 起兼容旧别名）及 runtime policy/budget（2694 起），然后模型路由、上下文、工具/结构化验收、目标、搜索/扩展。返回有类型的 fragment，末端 2830–2909 保持一个显式对象组装点。
4. 校验：require_model=False 允许首次没有 key；URL、effort、限额、SecretStr、错误类型与报错文案不变。不得将 SecretStr 变成可打印明文。
5. 写入：保持 app/settings.py:779 save_all_settings 两阶段校验/原子写，不新增配置写入者，不改变冻结快照机制。

验收：test_config.py、test_settings_atomic.py、test_persona.py、test_desktop.py、test_desktop_app.py、test_web_search.py、test_web_search_settings.py、test_model_catalog.py、test_branch_engine.py。覆盖 env/TOML/provider_store/identity/default 冲突、空值、新旧 branch 键和非法值；相同输入得到相同 Settings/错误。配置语义改良独立于重构。

## 8. PR4：Web 服务只组合路由、统一安全与资源管理

create_app(211–1132) 负责 _Auth、PairingTicketVerifier、Desktop instance/challenges、TerminalPool、OfficePdfCache、新文件 mode；20 HTTP、2 WS 与静态挂载、IPAccessControl/SecurityHeaders 中间件及 lifespan。已有 web/ops/{audit,files,remote,schedules,sessions,settings,turns}.py 是 WS 操作域，HTTP 路由无需再复制业务逻辑。

| 域 | 源码区段 | 建议归属 |
|---|---|---|
| 审计只读、traces/choices/compare | 604–776、851–931 | web/routes/audit.py，调用现有 app/audit |
| 审计写入 review/to-eval/export | 778–849、933–977 | 同一安全上下文，写入授权和路径范围不能变 |
| 文件、preview、office PDF、avatar、chat-upload、upload | 324–544 | web/routes/files.py；复用 preview/read_cache/app/downloads |
| 会话 freeze/unfreeze | 578–602 | web/routes/sessions.py；只调用 Hub/Session |
| 配对/login/index 与 health/shutdown | 224–322 | web/routes/auth.py / desktop.py，本机 IP、nonce/HMAC、challenge TTL/单次使用不变 |
| WS control / terminal | 979–1088 | web/routes/ws.py；控制与终端资源、frame、取消、鉴权/Origin 保持 |
| 生命周期 | 1091–1132 | create_app composition root；唯一启动/关闭顺序、中间件与路由表 |

先拆审计只读 HTTP，再写路由、文件、登录/桌面，最后 WS。每组独立，不机械把 27 个 closure 平移进一个巨型 WebAppState。Minimal per-app bindings 只包含必要的 Hub/Auth/policy/具体资源引用，不能给所有路由一个带原始 token 的 Any namespace。保留唯一 create_app 与统一 middleware，禁止新建第二套服务。

验收：test_web.py、test_web_pairing.py、test_web_network_access.py、test_web_contract.py、test_web_chat_controls.py、test_web_preview.py、test_web_live_diff.py、test_web_reliability.py、test_audit_views_wave2.py、test_desktop.py、test_desktop_app.py、test_web_e2e_playwright.py；Web 协议生成脚本和 JS 单测。路由表顺序、path/method/name、状态码与 headers、每 app 一资源实例、身份挑战失败/重放、WS 跨 Origin、文件越界、断连/取消及关停顺序不变，不通过修改浏览器断言来掩盖变化。

## 9. PR5：BranchEngine 保留状态主权，提取规则和映射

已有 models.py、budget.py、continuation.py、handoff.py、ledger.py、review_facts.py、router.py、run_trace.py。不能把生命周期、信箱、路由、评审变成四个各自在修改同一状态的 manager。BranchHandle.persist() 当前还触发 engine.save_state()，正是需对账的状态持久化边界。

1. **只读投影与离线访问**：Engine 类之外 3268–3546 的离线读取/格式化可归入现有 ledger 或独立 projections；保留 branch.__all__ 与 CLI 查询接口。
2. **纯评审规则**：submit_review 2101–2268 的 items/verdict、required ids、具体证据、豁免策略、拒绝原因按 review_facts/models 提取结构化决定。Engine 原位执行 reviewer/target 更新、review_seq、通知及持久化。F6 空证据、遗漏项、非目标、拒绝允许缺项等回归不得退化。
3. **评审完成状态转移**：_handle_verifier_turn_done 2286–2598 构造有限决定（重派发/转态/关闭/待恢复），Engine 执行 _release_slot、_schedule_queued_branches、_notify_async 等副作用，顺序保持。批准/拒绝/不可达/轮次耗尽/token 耗尽/取消分别验证。不要新增另一份“通过”状态。
4. **信箱路由**：复用 router/ledger；无状态过滤、序列化、去重可以提取，但队列、槽位、唤醒、写入与恢复仍由 Engine 独占。
5. **持久化不是第一个移动目标**：save_state/restore_state/resume_after_restore 与后台 task、快照、parent turn 的关联，必须先有恢复等价和故障注入证据，再考虑内部抽取。状态 schema 不随文件改名。

验收：test_branch_engine.py、test_branch_router.py、test_branch_review_phase2.py、test_branch_budget_and_handoff.py、test_branch_trace.py、test_branch_recovery_and_settlement.py、test_branch_integration.py、test_inbox_and_claim_recovery.py、test_swarm_lifecycle.py、test_worktrees.py、test_0034_remediation.py。反例：双重取消、slot 释放一次、并发候选、pending_settlement 未结束不得接管、预算熔断、恢复不重复执行、拒绝评审保留证据。

## 10. PR6：主循环逐段收敛，绝不能把 657 行整段搬进 RoundRunner

### 10.1 先去掉已独立的混杂逻辑

- _run 3190–3436 的目标续跑、进展判定、预算及评价编排，复用现有 goal.py；显式返回 evaluation/progress/continue 或 stop，由 Agent 执行回合与日志。不得复制 GoalState；check-only / check-then-llm、事实头、预算/暂停时点不变。
- _should_block_unverified_claim (1644)、_record_claim_checked (1688) 已使用统一 verification reducer/gate；只提取报告筛选和工作区证据快照，不创建第二套判定器。observe/enforce 的一次纠偏与诚实失败可交付契约保持。
- _emit_tool_telemetry (5674–5797) 的纯 payload 转换可下沉 telemetry.py 或既有 ToolRuntime；Agent 保留真实结算、最后编辑时间、验证报告的准确记账时点。_execute_tool_with_meta (5493)、_execute_tool_inner (5906) 涉及权限、审批、写保护，先提取已经明确的 ToolResult 归约，禁止 ToolRuntime2。

### 10.2 请求收集事务：_collect_turn + _collect_turn_inner

可提取 RequestSpec / CollectedTurn（内部具体不可变值对象）。输入为消息、tool schema/hash、模型路由和 effort、当轮预算、turn/step/request id 及既有流式回调；输出为完成/失败/取消、用量、retry 与阶段耗时。

顺序：先提取纯请求参数和尝试记录组装 → 请求收集器消费实际 LLM.stream_turn → Agent 仍负责会话事件、turn 计数、费用、Live effort 和前端状态。既有 request guard 与 LLM 重试不能叠加新的重试层；已输出可见内容后不重试、半截 JSON 不执行、路由级 fallback 与 usage 合并继续执行 0034 的正确契约。若外部 helper 需要大量写 Agent 私有字段，则边界未找准，退回更小提取。

### 10.3 子分支执行事务：_run_branch_turn

方法先准备子 session/registry/worktree、budget supervision、共享/独立模型及权限，再处理正常退出、超时、中断、交接和 finally 清退。

先提取**只读执行计划**：模型/effort、角色、上下文/工具可见性、worktree 归属（失联不可退回 trunk）、预算上限。再提取**结果结算输入**：真实子会话用量、状态、文件变更摘要构成不可变结果。最终状态、任务停止、资源清理仍由 Agent/Engine 既有责任方原序结算。取消后 pending_settlement、故障恢复和清理顺序不能动。不要把整段变成收 Agent 对象的外部 helper，等同反向依赖。

### 10.4 最后处理 _run_round

3715–4371 包含 system prompt 冻结/动态通知、用户消息落盘、每步压缩/预算、tool schema 缓存、模型收集、assistant/tool pairing、工具批次以及收尾。真正边界如下：

- prepare request context：复用 ContextPipeline、系统快照和消息投影；冻结前缀及裁剪后重投影证据保留，裁剪不是删除会话历史。
- execute request：使用上一节请求收集器；结构化返回预算决策/模型输出/错误。
- settle completed turn / execute tool batch：Agent 与已有 ToolRuntime 控制顺序，保留 ToolCall ID/tool result 配对、审批、重复读、写后失效、验证报告和取消结算。
- 终态：max_turns、结构化输出、claim gate、用户/分支信号及目标续跑，文本与真正完成状态独立。

最终 _run_round 应是**清楚可读的顺序编排**，不是新增通用调度框架。可以接受仍有数百行的“唯一责任方”编排，因为调用顺序是正确性的核心。新 helper 不能 import loop.py 或用传整个 Agent 的方式绕过红线。

验收：test_agent.py、test_goal.py、test_request_budget.py、test_structured.py、test_run_trace_and_claims.py、test_b2_discovery_and_gate.py、test_subagent.py、test_runtime_safety_p0.py、test_kernel_tool_runtime.py、test_kernel_phase4_transport_and_security.py、test_inbox_and_claim_recovery.py、test_prompt_snapshot.py、test_permission_rules_and_mcp_guard.py、test_0034_remediation.py 与现有分层、架构、原生 CI 守卫。必须比较逐事件行为与会话结果，不只比较最终模型文本。

## 11. PR7：收口与真实效果验收

- 生产调用迁移后仍有旧签名兼容测试时，写明兼容状态；根据实际消费者去掉短期别名。删除旧 API 单独决策；保留会话/配置/持久化的真实兼容需求。
- 检查所有新模块存在正式使用者，职责唯一且上游更容易测试理解；删除空壳与转发-only 层。不以重构自动关闭 0034 中 Windows ACL/非沙箱进程等专项问题。
- fake 轨迹与稳定基准通过后，如有必要才用用户批准的预算进行真实 paired benchmark。固定模型/网关、任务、权限、预算、工具、观察器版本，每策略至少 3 次重复，报告全部尝试成本、成功/失败/unknown、覆盖率及耗时。没有真实评测时不得宣称 token 或成功率提升。
- 更新 kernel-contract 的职责图、AGENTS.md、README 与实施记录。已完成机制、待验证、未来建议分列，不将设计目标宣称已实现。

## 12. 统一的 PR 门禁与治理标准

| 门禁 | 必须证明 |
|---|---|
| G1 范围 | 单一职责、原函数/目标模块/状态唯一写入者/调用方清单；无无关功能 |
| G2 等价 | PR0 golden、权限拒绝/取消/恢复反例通过；有意改变行为的独立提交含专门回归 |
| G3 契约 | CLI/斜杠、tool schema/ReasonCode、会话 JSONL、Branch 事件、审计 JSON、Web HTTP/WS、配置兼容不变，负面证据不能变成功 |
| G4 工程 | uv run ruff check .；uv run pyright；uv run pytest -q tests/test_layering.py tests/test_kernel_contracts.py tests/test_architecture_contracts.py；定向测试、完整 CI 四项通过；白名单不得增加 |
| G5 性能 | 无额外不必要遍历/请求/I/O/复制，预算与重试不增；真实收益按证据呈现，明显性能退步须解释或回退 |
| G6 成果 | PR 描述基准/候选 SHA、移动与删除文件、兼容策略、状态归属、回归证据 CI URL、未验证项/回退方法；不把未知标完成 |

每小 PR 先加对照回归，再提取并跑定向测试，检查差异仅包含合理结构迁移，最后跑官方 CI；等合入后再进行下一批。有数据损失、权限弱化、交付错误、状态漂移，应立即停止并修复或 revert 当前独立提交，不积累多个未验收候选。不强推历史。

### 止血红线

- 对当前超大方法记录基准，不继续增加不相关功能；必要故障修复例外须说明。独立解析/纯算法一般建议 50–180 行可测试为参考、编排 150–300 行为软目标。无硬性行数 KPI。
- 不允许 helper(agent: Agent) 或 helper(state: dict) 取代真正接口，也不要在“大上下文对象”里放 self 全部字段。跨边界参数很多意味着还没有找准真实责任，而不一定是缺 dataclass。
- 新模块必须有实际消费者和独立测试收益，复用现有 kernel/app/audit/web/ops/branch 等。提取时删除原逻辑，禁止一份规则或状态双写。
- 数据/event schema 不为文件拆分而改版。外部协议稳定、内部 API 务实演进；所有公共体验与交付结算保持。
- CI 全绿不是完整安全证明；一个丢任务、错误回滚、未经验证成功宣称的 P0 都足以阻断合入。

## 13. 最终验收标准

1. 正式 Agent 两条装配路径已进入唯一强类型 canonical 入口，child 的继承/隔离/借用与关闭规则可解释；BranchEngine 构造与状态唯一主权清晰。
2. 两个审计大函数成为稳定门面，各域累积与输出逻辑可单测且完整 golden 等价；配置解析分域，来源和校验顺序可测。
3. create_app 主要负责路由、中间件与生命周期装配；各路由可独测且不会复制 auth/Hub。
4. 请求、目标、工具结果、分支结算可独立测试，主循环 direct self 依赖面实际下降。主循环仍是一条可追踪的调度顺序，不靠深层跳转才能看懂。
5. 维护分层白名单 0（目前已清零）、无反向 kernel import、无通用 Any bag/转发空壳、真实任务请求和授权行为无回归；行数只用于辅助发现复杂度。

**建议立即实施 PR0 + PR1。** 这是解决 87 参数的核心切口，而且正式装配只有两处，远比先拆 657 行循环安全。之后用 PR2 建立“纯逻辑迁移不改变结果”的工程纪律，再按顺序整理配置、Web、Branch、Agent。若某次提取没有真实调用边界，不能降低认知负担或引入额外状态，就停在已经稳定的边界。Harness 应因整理变得更轻、更容易维护，而不是因治理而成为另一个框架。
