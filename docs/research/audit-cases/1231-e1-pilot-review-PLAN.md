# E1 真实试点联合审计与整改实施方案

状态：联合审阅后的实施方案；v0.41.0 已落地 PR A、PR B 共享工作区证据链、PR C 预算等待与逻辑流证据首批切片；独立 worktree 验收、完整因果关键路径仍未完成。PR D 真实 E1-R 尚未运行；暂停原试点续跑，不自动启动付费评测。
证据基线：xStreamGent v0.40.0（1b2a94e），2 道内置合成题、两策略、各重复 3 次。使用同一轻量模型 A，high 档，实际受管安装版。保留原始私有报告，不将其原文、运行 ID、用户模型路由、提供方地址、解释器绝对路径或原始工作区上传仓库。建议归档路径：`docs/research/audit-cases/1231-e1-pilot-review-PLAN.md`。

## 1. 一句话结论

评测、费用、安装包、暂停结算基建已交付首个真实证据；当前不能据此证明多 Agent 或 KV Cache 优化的净收益。任务规范有歧义，分支策略独立验收未闭环。先修测量尺与策略契约，再控制成本、做有因果解释的复测；不要继续原 48 次，也不要因为单日结果新增一套调度器或直接解除预算串行门禁。

## 2. 真实实测与范围

| 指标 | 单 Agent | 分支+独立验收（目标策略，实际未证实合规） | 比值 |
|---|---:|---:|---:|
| 结算次数 | 6 | 6 | — |
| 通过 | 3/6 | 3/6 | — |
| 累计 Token | 1,329,650 | 4,278,865 | 3.22× |
| 已知估价 USD | 0.047393 | 0.211045 | 4.45× |
| 每个成功尝试成本 USD | 0.015798 | 0.070348 | 4.45× |
| P50 时长（秒） | 32.19 | 172.15 | 5.35× |
| 累计尝试耗时（秒） | 207.16 | 1165.74 | 5.63× |
| 计量覆盖 | 6/6 | 6/6 | — |
| 策略合规 | 6/6 | 0/6 | — |
| 观测输入缓存命中（按输入量加权） | 83.29% | 80.16% | -3.13 pp |
| 累计 reasoning tokens | 5,318 | 62,140 | 11.68× |

总 Token 5,608,515；已知模型估价 $0.258438（按本机冻结费率，不是订阅账单）；试点 Token 门禁 12M 的 46.74%，费用门禁 $6 的 4.31%。12 次均可核对、无未结算；在试点边界正常停止。62,140 reasoning tokens 属模型上报的思考量，不另加到总 Token。

配对比较：6 对全部打平，3 对均通过，3 对均失败，无失配样本。只有两道代表题，不具备对十题或所有模型作外推的统计样本量。旧 26/26 免费预检以及 60/60 合成运行只是评测器、任务夹具与结算流程验收；合成通过率和合成费用不得当作模型能力/真实消耗。

| 任务 | 单 Agent 通过/耗时中位 | 分支通过/耗时中位 | 分支 Token/费用比 |
|---|---|---|---|
| py-fix-failing-test | 3/3；20.12s | 3/3；73.76s | 2.31× / 2.94× |
| hard-subagent-parallel-audit | 0/3；48.53s | 0/3；284.72s | 3.88× / 5.19× |

复杂题均值时长：单 Agent 48.71s，对照 314.64s（6.46×），最慢一次 402.18s。复杂题贡献试点估价 76.46%，Token 66.89%，尝试时长 79.40%。18 次分支创建中，子代理累计 2,693,284 Token（占目标分支策略 62.94%），占相比单 Agent 新增 Token 的约 91.32%。主线 Token 本身也增加约 19.25%。高思考成本与子分支驻留负担存在，但不能仅据这些总量量化调度排队时间的贡献。

## 3. 证据分级及联合审查修正

### E1-A 规范歧义：源码与日志确证

复杂题 6 次均在相同判题点停止：cost <= 0 必须抛出 ValueError。原 `task.toml` 仅要求拒绝 cost <= 0，`files/services/quota.py` 的接口返回 bool，未明确异常类型；参考解答和 `check.py` 强制 ValueError。

这已经证明公开规范和判题契约不一致，并非证明模型一定写了 return False；报告不含候选最终源码，可能是其他原因未抛异常。exit_code=0 是进程正常结束，不能等价于任务通过或模型虚报完成。隐藏检查在该点早停，三个子系统及网关剩余要求的正确性仍未知。不得重标旧失败记录为 passed。

### E1-B 策略观测与依从：部分源码确证，具体失败原因待诊断

`evals/paired_benchmark.py` 的 `_observe_strategy_from_session` 对普通 branch/spawned 统计子分支数，对旧 swarm/*、swarm_* 识别 swarm 标志。现代分支机制与旧 swarm 命名确有观测语义差别。

但 `_strategy_adherence` 已将分支+独立验收判定定义为 (swarm_used OR subagents_spawned > 0) AND verifier_used。因此直接把所有 branch/spawned 标为 swarm_used 并不能让本轮合规，且会把普通只读子代理错误归类，破坏 subagent_readonly 识别。应分别标记 branch_used、legacy_swarm_used 与 verified_review 状态，不能用一个模糊布尔量覆盖不同策略。

v0.40.0 源码生成的 branch/spawned 事件含 role、reviewer_of，branch/reviewed 含 reviewer、approve、invalid、reran_checks、review_items_waived。观测器已有配对约束。这证明必要事件字段存在于发射路径，不证明实际会话事件齐全。6/6 未证明有效独立 review；verify_coverage_rate=0.0 是另一口径，不能独立证明 verifier 从未启动。需读取脱敏的角色创建、检查调用/回执、review、主线消费/交付事实，区分未启动、未检查、拒绝后未重验、评审未传播、观测漏算。

### E1-C 耗时因果：串行机制源码确证，耗时归因待直接测量

v0.40.0 `llm.py:SpendBudget.serial_admission` 在预算作用域内串行准入模型流；当前真实请求路径在 ACTIVE_SPEND_BUDGET 非空时使用该门禁。共享预算的子分支确实受此约束。试点 per_attempt_budget_usd=0.5。安全串行是有意保护，不是简单 bug。

现有 ledger 缺少每个分支的预算等待时长和水位、LLM 请求实际开始及结束和并行重叠区间；不能称 314 秒全部由排队造成。并发运行开销、思考、复制/预热上下文、工具与合并、依赖等待均可能贡献。已有数据直接证实 Token、思考与端到端耗时倍率明显偏高。

### E1-D 缓存：有正信号，不能偷换为因果证明

12 个样本 prefix_breaks 均为 0，单样本 cache_hit_rate 76.8%–87.1%。这是已观测遥测正信号，不是证明此前稳定化方案使实际 KV Cache 命中提升的受控对照；也不保证所有物理发送、子分支及跨进程前缀无断裂。实际服务端缓存按其用量观测，物理 wire 前缀、TTL、模型切换及分叉复用仍要单独测量。暂不因此开启未经验证的默认缓存策略。

## 4. 分批实施（先修测量，再做性能）

### PR A（P0）题目契约与判题证据
- 将 `hard-subagent-parallel-audit/task.toml` 明确为：cost <= 0 必须抛 ValueError，且任何失败不得改变余额；余额不足返回 False，合法且足额返回 True。初始接口 docstring 可同步，保留不可修改 gateway 契约。
- 公开任务约束与隐藏判题断言一致；参考解答通过。增加 cost=0、cost<0、余额不足、正常扣减与跨模块集成负向 canary；检测失败原因时逐项报告（不把隐蔽检查实现或答案暴露给被测模型）。
- 原报告冻结为旧任务集，新版本 task/prompt/check digest 变化；拒绝跨 digest 续跑和拼接。记录原失败，不修改历史成绩。
- 验收：26 道严格预检及免费 60 次合成流程通过；确认显式异常契约、reference pass、错误候选分别失败，以及旧 checkpoint 拒绝续跑。

### PR B（P0）观测器和独立验收闭环
- 复用现有事件与 branch/review 原语；区分普通 branch、worktree、旧 swarm、有效 verifier review，不混淆。兼容历史格式，以明确 schema/version、覆盖率、unknown 处理缺失损坏事件。
- 报告字段建议：worker 数量、verifier 创建数、review_target 匹配数、实测检查回执、有效 approve/reject、未重验、waived、父主线是否消费结果及最终交付。严格核实结果属于正确工作区和最新版本，不能只信 `reran_checks=True` 的模型自报；必要时关联真实 check attempt 与版本证据。
- 在 E1 策略提示与现有分支能力中明确生命周期：创建 worker→明确 reviewer_of→运行可证伪检查→branch_review→失败补救→新版本再验→主线消费。模型负责实施判定，Harness 对有效验收证据作确定性判定，不伪造审核成功。
- 仅实验侧约束，不默认改变所有普通单 Agent 行为，不创建新调度器。结果同时保留 intention-to-treat（按分配策略）和合规子集；不偷偷丢弃失败或不依从样本。
- 验收：至少合成 ordinary branch、worktree、legacy swarm、有效现代 verifier、缺 reviewer、错 target、旧 workspace revision、仅声明没实测、reject 无复验、缺遥测等用例；策略状态由独立证据判定。验证 observer 不将只读分支误判成 swarm。实际付费重试前先确保假模型/本地测试闭环。

### PR C（P1）工程剖析，不改变预算安全语义
- 复用现有审计/Trace 事件，在模型准入等待开始/取得/发送/结束/结算处记录单调时间、执行单元/调用/父跨度 ID、等待原因；按 wall-time 合并区间，分开累计 busy-time 与关键路径。
- 统计预算等待、API 首字、推理和流输出、工具时间、依赖与 join、分支开销、输入/输出/缓存写读/未知价格覆盖。记录 per-unit 模型和档位、上下文最后一次窗口 gauge、累计 tokens counter、tok·step（不能把累计输入当窗口占用）。
- 优先复用 audit inspect / trace 及现有导出；对评测提供窄化脱敏证据包（只含 task contract digest、判定类别、计量、事件拓扑和稳定匿名 ID，不上传原始日志、命令、凭据或绝对路径）。
- 验收：注入 serial two workers 和 mock concurrent intervals，区分等待与执行；取消/超时/未知结算/重启真实记录，不把同一段并发耗时重复算进 wall-time；模拟导出 canary 检查，无外部调用。

### PR D（P1/P2）真实 E1-R 复测与减法裁决（用户单独授权）
1. A/B/C 合入后冻结新源码/安装产物、任务 digest、模型路由、价格、effort、预算和调度 seed。重新免费预检/模拟，预算提示，任何模型调用不得在用户确认前发生。
2. 先跑一组复杂题 AB，核对 verifier 真正创建、运行独立检查并结算；若策略未依从、费用/身份不明，立即暂停并报告，不自动追加试次。接着按固定计划完成 2 个任务 × 2 策略 × 3 重复的新 12 次试点。
3. 记录任务通过率、合规率、单成功任务成本、计量覆盖、P50/P90、父/子 Token 与关键路径。新旧报告不拼接；试点样本小，不以过拟合统计置信区间作定论。
4. 如通过率、成本或耗时明确呈劣势，生产默认保持 single；仅有明确并行收益且验收独立的任务才选分支。简单题不委派是一条生产路由政策，不能悄悄改掉固定策略 E1 的对照条件；另做 single vs adaptive policy 实验。
5. 单独开展低/中档 worker 与 high 编排者的配对实验，固定其他变量，只看获得同等质量的实际成本与时间。Cache-aware fork 另做独立前缀观测与命中实验，不与 effort/P3 同时默认打开。
6. P3 可信并发预留：只复用已存在预算原语；启用前需覆盖全部物理尝试、重试、缓存读写价格与严格输出上界，以及共享 LLM 客户端并发隔离、取消时结算、供应商不完整观测。无法证明上界继续 serial_admission；严禁为缩短试点耗时直接去锁。先回环/仿真压力，真实付费并发另行授权。

## 5. 交付门禁与不做事项

- A/B/C 任一有失败，不把 E1-R 当作已就绪；真实结果人工核对后才考虑后续 48 次。
- 不对未明确完成、计量覆盖不足、策略不依从补写成功，不对历史原始报告做人工改标。
- 所有测试夹具均合成，导出报告仅保留必要指标、规范化任务和匿名身份；数据分析不需要真实机器路径/提供方地址。
- 不用本轮 6 对结果否定全部多 Agent，也不新增调度器、强制编排工具、额外状态库或机械拆文件。
- 实施计划阶段不执行真实模型试点、不发布、不推送原始结果。代码与测试修改、GitHub 合并及真实付费复测分别按用户指令执行。

## 6. 主要核对入口

- v0.40.0：`evals/paired_benchmark.py`（STRATEGIES、_observe_strategy_from_session、_strategy_adherence）
- `evals/tasks/hard-subagent-parallel-audit/{task.toml,check.py,files/services/quota.py,solution/services/quota.py}`
- `src/xsgent/agent/branch/engine.py`（branch/spawned 与 branch/reviewed 的事件契约）
- `src/xsgent/llm.py`（SpendBudget.serial_admission、verified_reservation、实际模型流式准入）
- `docs/designs/event-driven-trace-cache-implementation-PLAN.md`（既有 Trace/物理前缀/预算安全约束）

数据来源为 v0.40.0 第一批真实试点的原始私有 ZIP 与对应版本公开源码。此材料只保存聚合结果和合成测试任务的证据，不包含原始会话或用户环境标识。
