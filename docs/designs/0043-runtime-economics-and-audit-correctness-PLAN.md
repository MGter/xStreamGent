# 0043：真实运行经济性与审计可信度优化实施手册

- 状态：**待实施（设计与验收规范，不是功能完成声明）**。
- 源码复核基准：`7f1e0c9`（代码基准 `e6b2545`）；此前真实运行样本来自更早版本，不作为当前 master 的实测结果。
- 上游：[0042 稳定化与证据闭环](0042-stabilization-and-evidence-closure-PLAN.md)、[0038 证据驱动内核收敛](0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md)、[内核契约](../architecture/kernel-contract.md)。
- 本文整合多份实际交互审计及后续交叉复核意见，作为 0042 的运行效率补充。 审计数据分层导出/词库管理与隐私边界由 [0044 PLAN](0044-scoped-audit-export-and-redaction-PLAN.md) 负责，复用本文统计定义而不重复实现。42-E、W、R、V、D 各切片保持原编号和验收要求；本文不另造执行内核、计费框架、工具总线或第二套 RSI。

> 后续模型画像、编排预设、附件访问与模型窗口/压缩比例的作者最新决定，见 §9；以 §9 细化规则为准。

## 0. 目标与事实边界

核心思想：收敛模型每步承担的不确定性和固定成本，减少没有收益的辅助工作；机制与策略分离，保留安全、审批、验证和恢复等确定性边界。先校准度量，再测量优化，再根据证据做减法。**不可为了令审计绿灯而改弱安全判定。**

### 0.1 脱敏证据摘要

以下仅保留经过归并、舍入的总体信息及可复现源码缺陷。原始审计包、真实用户消息和工具参数、工作目录、会话/回合/请求标识、个人信息、模型服务商/路由及合同价格均不得入库。示例价格、ID、时间线、输入和输出完全合成。

| 信号 | 匿名负载的观测 | 不能据此直接断言 |
|---|---|---|
| 请求与效率 | 数百主模型请求，缓存命中约 87%，非取消型协议失败极少；命令失败约 2% | 任务正确或所有取消、错误都可避免 |
| 固定工具前缀 | 每步常驻数十个工具；估算 Schema 驻留约占报告上下文 token-step 六成（该报告 token-step 口径），与真实 prompt usage、独立模型计价口径不同 | Schema 估算等于模型实际计费，或可直接节省一半账单 |
| 上下文 | 数万“缩短工具输出”消息次，未见丢弃整轮/消息；当前源码混合滚动与硬裁剪 | 数万个独立事实丢失，或滚动压缩本身错误 |
| 成本集中 | 少数长会话占约八成总用量、高价路由占绝大部分已知估算费用；部分路由未定价 | 高价模型性价比一定差，或估算费用就是供应商账单 |
| 长任务 | 一次用户晚取消占数百万 Token；有用户补充、换模型和串行取证 | 每次介入都是纠偏、已做工作全无价值、取消机制失效 |
| 工具/过滤 | shell 是主要工具；存在重复/未消费读取估算、少量超长读、过滤回退 | 复合命令一律不合理，或所有回退均为漏报 |
| 辅助模型 | 一小批建议展示无直接采纳，策略处于 observe 而非 enforce，少量摘要耗时较长 | 建议/摘要/策略全局无用，应无条件删除 |
| 交付与多 Agent | 少量编辑缺少有效验证，真实正确性未知；没有观测到分支/worktree 使用 | 虚报逃逸率 100%，或多 Agent 无收益 |
| 证据缺口 | 原表多数成本未归因；任务类型、动态 Skill、零回合 fork 与取消边界混杂 | 需为了完整率猜测根因成本、把未知填 0 |

补充复核约束：零丢轮/丢消息并不证明 100% 缩短均为 rolling，也不排除已缩短工具正文中的硬截断；旧日志没有拆分字段，不能回填未知分类。首步 system + user 的实际总输入异常大是固定前缀成本的信号，不能由此精确分离工具 Schema 实测 Token。跨模型校准比例必须说明 actual/estimate 或 estimate/actual 的方向、样本数及聚合方法；不得把不同方向的比例混作高估证据。安全回退次数不能当实际漏报数、也不能当不同规则包数量。

本次已在合成历史上复现 R13 重复累加（一个旧工具结果重复组装五次：唯一结果 1、rolling exposure 5、丢轮/丢消息 0）；复核现行默认 registry 的等价 Schema 表示，发现 JSON ASCII 转义与 UTF-8 表示的粗估明显不一致。相关现有 context/audit 测试 29 通过。以上用于制定回归，不表示新的协议、性能优化或真实模型试验已实施。

### 0.2 不能回退的红线

1. 披露工具的 Schema 不是授权机制。工具、快捷入口、直呼及搜索包装必须经过同一执行、参数校验、审批、路径/网络/沙箱与取消链。不能为了节省 Schema 禁用必要的审批、提问、停止、回读或验证能力。
2. 不减少受保护用户输入、权限增量、验证事实的保留；不能通过截尾删报错、伪造成功、扩大网络/文件权限、降低 hard-window 安全余量来达到成本指标。
3. 持久事实优先于从文本启发式重推。SessionStore、RoundTransaction、WorkspaceState、BranchEngine 继续遵守原状态所有权；只加最小事实字段和纯 reducer。Web/TUI/CLI 只是事件投影。
4. 预算未知不是 0；费用估算不是供应商账单。真实模型/价格/单次与总预算没有明确批准前，CI、开发、演练均使用 fake 模型，不发真实请求。
5. 不重放有副作用的工具以获得旧结果，不重试未结算付费调用，不自动切换更贵模型或悄悄压缩用户历史。所有新策略不默认生效，须经对应门禁。
6. 文档、代码、CI artifact 和评测数据均遵循最小化：只保留合成 fixture 与批准发布的匿名汇总。原始内容、私有 URL、tokens/keys、绝对路径、日志、商用价格不得提交，即使把文件扩展名改成 Markdown。

## 1. 总表：18 项任务、6 批开发

| ID | 优先级 | 任务与改动面 | 关键通过条件 | 批次 |
|---|---|---|---|---|
| A01 | P0 | 正常 rolling 与 hard trim 分离、独立对象去重 | 1 对象/5 exposures；仅 rolling 不触发 R13 | 43-1a |
| A02 | P0 | 交付与验证证据同源 | 拦截、证据不足、证实错误、实际逃逸分开；版本/范围一致 | 43-1b |
| A03 | P0 | 按用途延迟低频工具 | 现有能力及安全链不变，首步与稳态 Schema 显著减负 | 43-2b |
| A04 | P0 | Schema/请求估算校准及模型级比例窗口（§9.5） | 语义等价表示一致，估算与预算保护分离 | 43-2a |
| A05 | P0 | 正确计价与切换成本预览 | 真实服务价格/缓存缺失显式 unknown；不自动切换/收费 | 43-1c |
| A06 | P0 | 长任务止损与阶段产出 | 无推进才提醒；无额外模型调用；取消后无新副作用 | 43-4 |
| A07 | P1 | 减少不必要 shell 纯读取，核实附件接线（§9.2） | 合理复合命令保留；减少重复读取和模型往返 | 43-3a |
| A08 | P1 | 确定性输出预算与旧结果回读 | 分页不漏行，旧结果不重跑，权限和版本语义一致 | 43-3a |
| A09 | P1 | 输出过滤可用性 | 保留错误/退出码/引用；区分安全回退与真实漏报 | 43-3b |
| A10 | P1 | 摘要模型与压缩成本 | 内容、协议及引用连续；净成本/时延需独立实测 | 43-5b |
| A11 | P1 | 低收益建议生成 | 支持 off/manual/auto 的既有走线，未启用零调用 | 43-5a |
| A12 | P1 | Skill 动态暴露 | 可发现、加载、权限不回退；常驻与实际加载分开 | 43-2b |
| A13 | P1 | RSI 根因与账本 | 单请求只计一次，未归因独立列示，不强行绑定 | 43-1c |
| A14 | P1 | 全用途用量/耗时统计 | main/aux/combined 可对账；unknown/部分计量显式 | 43-1a |
| A15 | P2 | effort observe/enforce | off 零策略决策；observe 聚合；enforce 单因素评测 | 43-5a |
| A16 | P2 | 审计分类边角 | 零回合、动态 Skill、取消耗时、混合任务不误归类 | 43-1b |
| A17 | P2 | 明确错误恢复语义 | 越界仍拒绝；无盲重试；失败、良性及未知分开 | 43-3b |
| A18 | 待评测 | 模型画像、可选编排预设与真实评测（§9.3–9.6） | 42-E 不变；43-E 独立因果试验及决策 | 43-6 |

### 实施顺序与 0042 关系

六批可各自合入；批内 a/b/c 可逐 PR 合入以缩小回归范围，并非要求合并成巨型提交。43-1a/b/c 与 42-0 可并行，但新评测启用新 schema 时先过 43-1 的合成回放，不能把历史 E1 数据悄悄用新定义重算再与旧报表比较。43-2a 必须先于 43-2b；43-3a 先于 43-3b；43-4 的取消终态依赖 42-W1/R2 的合同和验收；需要跨客户端设置写入的功能按 42-W3 的 CAS 规则实施，CAS 未落地时仅使用现有单字段安全写入或会话级覆盖/离线配置，禁止另建设置存储。43-5 实验开关在付费试验前默认不改变既有行为。43-6 只在明确授权后执行真实评测，未授权不阻塞零成本的 Web、Core、视觉和 fake 回归工作。

42-E 的 60 次（含 12 次 pilot）保持原试验定义与冻结 SHA，不将 43-E 的新工具暴露、摘要、档位干预混入其中。评测器和被测 Harness SHA 分别冻结。若要对最新版本复跑 E1，登记独立试验，不篡改旧结果。43-6 的费用另行审批。0042 仍是总体稳定化主计划。

以下源码路径除明确写出仓库相对路径外，`agent/`、`app/`、`web/`、`tui/`、`protocols/`、`llm.py`、`config.py` 均相对于 `src/xsgent/`；测试名称默认位于 `tests/`。

## 2. 43-1：审计口径先行（A01/A02/A05/A13/A14/A16）

### 2.1 A01：上下文裁剪事件真实分类

定位：
- `src/xsgent/agent/context.py`：`TrimResult`、`_rolling_compact_old_tool_messages`、`_shorten_tool_messages`、`build_request_messages`；
- `agent/kernel/contracts.py`、`kernel/context_pipeline.py` 已有 rolling/hard 语义；`agent/round_phases.py:assemble_round_request` 打包请求事实，`agent/loop.py` 记录 llm/call；
- `app/audit/context_roi.py:analyze_llm_reliability`、`sensors.py:R13`、`rsi.py`、`multi_audit.py`、`charts_text.py`/HTML、Web audit projection。

现状：请求视图不改变原始历史，旧工具结果被每一次装配重复滚动缩短；现有 shortened_tools 包含 rolling 与 hard。不能把累加值当作独立丢失次数。

改动步骤：
1. 在现有 TrimResult/契约内保留旧字段，加最小分类事实。以最终实际送入模型的消息为准：先计算 rolling 候选，后计算硬预算裁剪，移出请求的对象不算 rolling 实际暴露。硬裁剪覆盖 rolling 时，单个对象边界风险按 hard 判定；不要简单相加为独立对象数。
2. 用 turn/message/tool-call 已有的会话范围身份关联；身份缺失时聚合为 unknown，不能用内容散列猜测同一对象。对于硬裁剪导致整个 assistant/tool 配对组消失，保留丢弃组数量，不拆配对。持久事实中不写原文。字段如需跨新旧版本读取，增加 schema_v 并限定列表/计数长度；不得记录完整历史的每条 ID 于每个请求。建议只记录新增受影响的身份（同轮/会话集合有上限），循环累计暴露计数和已知引用覆盖。
3. 在请求结算中使用现有 request_id 防重复记账。重试尝试的实际用量另按 attempt 身份归属；一个请求视图多次重试不增加独立受影响对象，未发出的请求区别 assembled_only。会话重启仍可从 durable events 计算唯一数；如去重缓存上限/旧日志不支持，输出 lower_bound/unknown 而非假精确。
4. 对外 schema 建议（名称待现行协议审核，示例是合成数据）：

```json
{
  "definition_version": "context-trim-v2",
  "coverage": "complete",
  "rolling_exposures": 5,
  "hard_shorten_exposures": 0,
  "hard_drop_turns": 0,
  "hard_drop_messages": 0,
  "unique_changed_outputs": 1,
  "recoverable_outputs": 1,
  "unknown_identity_exposures": 0
}
```

5. R13 只统计硬裁剪危险事实及不可恢复证据损失；正常 rolling 进入上下文 ROI，仍可展示成本/缓存影响。硬裁剪不等于事实错误：分“硬预算压力”和“无法恢复”，不可证实的实际丢失不标为已证实。旧 combined 字段显示 legacy_combined，禁止反推 rolling/hard；definition_version 变化时趋势断线或分组，不能伪造前后下降。

验收：
- 合成历史同一大工具输出 5 次装配、保持原内容：unique=1、rolling=5、hard=0，无 R13；
- 同一次先 rolling 后移除该组：只记实际 hard/dropped；最近 N 条保护和 tool protocol pairing 仍成立；
- history 经 compaction、丢轮、重复 call ID 跨会话、重启、重复 request_id、无 ID 旧事件分别覆盖；
- 超真实 context window 仍保持旧失败路径；原有文件状态失效不弱化；
- 单会话、跨会话、RSI、CLI 与 Web 投影一致。复用 `tests/test_read_dedup_and_rolling_compaction.py`、`test_context_incremental_optimization.py`、`test_audit_modular_and_task.py`、`test_rsi_window.py`；新增建议 `test_audit_context_trim_v2.py`。

### 2.2 A02：证据归约与审计时的真实交付

定位：`agent/verification/claims.py`、`facts.py`、`gate.py` 现有版本/范围归约，`app/audit/verification.py:evaluate_edit_verify_loop/evaluate_false_completions/replay_delivery_gates`；`aggregator.py`、`outcome.py`、`view_model.py`、`multi_audit.py`。

1. 以持久 `harness/claim_checked`、`harness/claim_gate`、`harness/verification_report` 与实际交付事实为首选。通过已有 claim_id/turn_id/workspace revision/scope 和 report refs 关联；gate replay 使用同一 reducer，若原始版本/范围不足，标 unknown，不能默认用当前工作区代替原版本。只有 legacy 无结构化事实时运行旧启发式，并标 estimated/legacy 与置信度；对同一 claim 不重复统计。
2. 区分执行终态、交付终态、验证适用性、证据状态、门禁判定、最终交付文本状态、实际正确性/用户验收。纯分析、非代码文本交付的 test 验证不适用，只有该任务明确要求的验收指标适用；分析结论也不自动视为正确。排障/调研适用 evidence_reference 验收：结论与实际读取的来源/行区间或结果 ref、可复核观测、冲突与未知项对应；来源可信度与主张范围分开，不要求无关 pytest。工程修改混合任务则分解为代码修改验收（相关静态/构建/测试及版本）与分析证据验收；未取得证据只能 insufficient/unknown，不因口头引用或通过任意命令自动 verified。采用已有验收/验证事实通道的 domain/scope，先用 synthetic fixture 映射，不新建“调研评分 Agent”。
3. 证据不足（insufficient/unverified）不等同 verify_failed；gate block_success 是守卫起效，不是证明实际错误已对外宣称成功。真正 escape 需有不可信成功宣称实际交付的证据，且门禁没有拦截（或被绕过）；仅已生成模型草稿、阻断、取消、unknown 不进入逃逸分子。门禁拦截后续是否产生真实完成报告需按消息事实核对。
4. 对外每个比率使用现有 metric envelope，包含 numerator、denominator、evidence_coverage、unknown/non_applicable、definition_version、basis。建议分别展示未验证适用编辑数、证实失败数、拦截数、可核验逃逸数、结果正确性 unknown 数；成功/交付不是同一维度。
5. 没有有效测试证据而模型写“通过”时仍保持 0034/0042 的严格门禁。不要为降低旧虚报率改弱执行 gate。

验收：合成四个任务：(1) pytest 失败后 lint 通过仍 failed；(2) 编辑未验证，gate block，escape=0；(3) 仅解释文本 not_applicable；(4) 已有匹配范围/版本通过且实际交付才算 confirmed。另加两项：纯调研有匹配结果引用及独立 checker 的报告可以被 evidence_reference 验收，没有引用的结论维持 unknown；混合任务的引用验收不得替代代码 test 验收。再测试同范围后续重验、过期版本、未观察到最终交付、重复 claim、验证仍在跑/取消。跨会话汇总保持每个比例的适用分母，不从平均百分比推总百分比；Web/HTML/CLI 值一致。复用 `tests/test_audit_modular_and_task.py`、`test_audit_correctness_p0.py`、`test_audit_v2.py` 与现有 verification/claim gate 测试。

### 2.3 A14：统一全用途用量，A05：定价与切换估算

现状：session usage 和审计的主线、辅助 LLM events、任务账本口径存在差异；推理/缓存 Token 可能包含在总量内。`config.py:ModelPrice/find_model_price/_parse_pricing`、`agent/cost.py:calculate_cost`、`app/audit/economics.py:aggregate_tokens_and_cost/estimate_llm_events_cost/compute_cost_per_successful_task`、`agent/kernel/budget.py` 及 `llm.py` 应作为既有入口（下文无实际供应商或订阅价格）。

**账本合约：**
- 统一以实际 llm/call 与必要的尝试事实为单位，使用已有 request_id/attempt_id/event_id + session/run identity；usage 可能是请求累计快照而非 delta，先核实协议。不得把 usage、llm/attempt、llm/call 和 turn 汇总重复相加。只在计量确实来自互斥用途时求合计。
- purpose = main / suggest / title / compaction / web_digest / branch_review / other（依据现有实际枚举归并，未知归 other/unknown）；主线统计保持兼容。子代理只计一次，树形汇总不要将父中含子用量再加一遍。费用/请求、成功/失败/取消、usage_present、price_present、cache_present 各维度独立，未结算的尝试用量不伪造。
- 对已知输入 I、其中缓存 C、输出 O，若价格 P_i、P_c、P_o 均明确且同币种，估算 C*P_c+(I-C)*P_i+O*P_o（按每百万单位换算）；缓存未知或部分覆盖与 0 不同，明确价格策略（按全价估算属于保守上界，不是实际账单）；不能将 reasoning 重复加到 completion，不能把不同币种直接相加。校验 0≤C≤I、价格有限非负、定价时间/口径。保留部分已知总额与未定价 Token、coverage、unknown 的计量；价格或用量缺失不能解锁新的付费预算。
- 价格映射使用用户授权的 provider/profile/实际响应 model 与配置 model，验证别名适用范围；不从同名模型跨服务商推价，不硬编码私人费率、地址或本地配置。沿用兼容 [pricing] 机制，若同名不同路线无法区分，提议最小 route-scoped lookup（旧配置可用但显示 exact/default/unknown；不暴露凭据）。定义 pricing revision/生效时点，账本冻结所用价格快照匿名标识。
- metric 显示：usage_main、usage_aux_by_purpose、usage_total、cost_by_currency、input_non_cached、input_cached、unknown_cache、unknown_pricing、missing_usage、settlement_unresolved。总量用相等式验证；每回合累计耗时与实际关键路径 wall_ms 分开，并行不能相加当作用户等待。

**模型切换成本预览：**
- 由现有 `app/turns.py` 会话模型切换与 Web/TUI/CLI 入口调用零模型的纯估算 helper；读取目标模型已配置价格与请求视图估算，考虑 schema 及输出预留。只读概览不加载凭据至模型。模型/协议、prefix fingerprint、历史改变时缓存状态 unknown，展示“按未命中估算”而非承诺冷启动费用。
- 建议阈值（可调整、仅提示）：上下文估算 ≥60k 或估算新调用成本显著上升（例如 ≥2 倍）；价目缺失展示“价格未知”，已有预算规则继续 fail-closed。用户选择保留历史并切换、先行压缩后切换、取消。**不默认触发付费摘要、不自动切高价模型**。启用付费操作仍受明确预算与原批准链控制。
- 确认时校验 session/model/revision/request 仍匹配；旧预览、正在运行中不偷偷改请求；压缩失败/取消不得再向目标发送原历史。生效切换只影响后续请求，UI 反馈实际状态，避免迟到预览覆盖新会话。
- 不猜测本日样本的供应商成本、速度与性价比；不同任务分布的模型组不可作为优化因果对照。

验收：合成两个模型路由同名但不同价格；缺 cache price、缺 model price、明确零价、缓存覆盖不全、取消后 usage 到达、并行子任务、跨币种、重复事件和重启不重复计费。构造 main 2 次+suggest 1 次+compaction 1 次，谓词断言 main/aux/all 与唯一请求账本相等；失败只在已知实际计量时入账。预览使用 fake 请求，未确认不产生 API call/compaction/模型变更；冲突拒绝且保持旧状态。扩展 `tests/test_request_budget.py`、`test_audit_v2.py`、`test_audit_correctness_p0.py` 与现有模型切换测试，提议 `test_audit_usage_accounting.py`、`test_model_switch_cost_preview.py`。

### 2.4 A13：RSI 根因与成本榜

定位：`app/audit/root_cause.py:build_root_cause_board/build_cost_leaderboard`、`rsi.py`、`eval_link.py`、`to_eval.py` 与现有 regression registry。

- 保存最小可核查关联：逻辑 request/turn/tool call 和已知 reason_code、recovery status、证据质量、source/version（仅本地，匿名导出时替换 ID）。从同一请求账本关联直接失败工具、随后的恢复/验证。不能因为在同一回合就把全部 Token 归给某个错误。
- 明确 direct / estimated / unattributed 三种归因；父子树视图可单独展开，不与 direct 总量相加。每个请求的主归因最多一次；多症状可附标签不重复计量；并行工具共有模型输入无法准确拆分则留 unknown。分母为实际可归因测量对象，覆盖率和剩余未归因量必须展示。
- 去重、同一故障链重复恢复与事件晚到通过持久请求/工具身份检查；不同版本规则 definition_version 分组。
- 现有 eval_link 关联回归用例/变更 SHA、测试结果、未关闭 blocker；仅有计划、无复现不得标修复。
- 验收：合成 3 个请求，一项已知失败、两项未归因；每个请求的成本不重复、不超过总账本；跨会话、子树、取消后恢复、价格 unknown 场景保持一致。合成未归因允许 100%，不可为了提升覆盖率假分配。复用 `test_rsi_window.py` 和现有 audit/eval_link 单测。

### 2.5 A16：分类及遥测边角

- `app/audit/events.py:classify_task_archetype` 当前使用确定性优先级，单个 ffmpeg 等信号可能令混合任务落入 media_analysis。保留现有规则但明确 heuristic，增加最小 primary intent / secondary tags / confidence 组合；存在实际用户标记或 eval task ID 优先，缺证据标 mixed/unknown，避免 LLM 再分类成本。
- `agent/session.py`/审计 aggregator：存在结构化 fork/meta 但无 turn 的会话使用 zero_turn_fork，不纳入运行分母；old/legacy 只用于缺少结构化事件的旧格式，不能由零调用推断。无请求的合法会话不自动获得错误率 0% 或健康满分。
- `app/audit/tools_audit.py`、`multi_audit_accumulators.py`：区分 catalog_available / descriptor_exposed / body_loaded / invoked，动态加载不谎称初始暴露；区分会话和请求暴露分母。
- 取消：先核实 `turn/completed.timing_ms.wall/active` 与 `llm/call.duration_ms` 各自有无，已有 wall 的回合不可再说“完全没有耗时”。只对确定起止事件计算 elapsed，使用 monotonic 计时；运行时没有终态用 unknown。用户取消不混入 LLM 故障率。按 trigger 记录正常补充、任务改向、明确纠偏、取消、模型切换（动机 unknown 除非有证据），不由次数猜动机。
- 验收：正常/取消/零回合 fork/legacy/混合任务/动态 Skill 各合成一份，金额与失败率的分母一致；已取消且无 usage 不伪报 0 Token。保留历史格式读兼容。

## 3. 43-2：固定上下文暴露成本（A04/A03/A12）

### 3.1 A04：把估算与硬保护分离

定位：`agent/loop.py:_tools_meta`、`agent/context.py:estimate_tokens`、`agent/kernel/context_pipeline.py:observe_usage/calibrated_estimate/assemble`、`agent/stats.py`、`protocols/` 与实际 `llm.py` 组装路径。

问题：默认 JSON ASCII 转义对于中文等价 schema 粗估偏大；整体实际/估算又可能偏高（例如 provider 特殊序列化、图片、工具 framing），不能简单将系数 <1 直接用于缩小安全预留。当前 max(1,ratio) 是保守政策，**不是未应用校准的 bug**。

实施：
1. 保持现有用于缓存的 schema hash/稳定顺序/序列化逻辑不变，新增 estimate_schema_cost 的纯 helper 或在既有估算模块里收口。语义估算可使用固定 UTF-8 紧凑 canonical 表示；比较 provider 实际 wire 结构是否已含额外说明、JSON 转义、framing、工具 list/header，不假定字节长度就是真实模型 Token。
2. 记录三个值：raw_estimate、calibrated_display_estimate、conservative_budget_estimate；明确 estimator_version/coverage/scope。display 可用低于 1 的足够样本校准；hard budget 保持现行上界下限、校准余量与 output reserve，不允许因调整 display 而扩大真实窗口。若 known_window 未知继续诚实提示，遵循当前分支；遇到 provider context exceeded 按现有失败策略处理，不自动升级模型。
3. scope 用现有 model/provider/protocol/prefix/tool schema fingerprint，切模型/route/schema 改变立即重置或切至隔离样本；不跨模型套系数。校准采用既有 EWMA/clip 的保守边界，避免一次异常或缺 usage 样本影响硬预算。不要在同一个费用账本内把不同 estimator_version 混作等价。
4. 只在模型 usage 支持可比时观察 ratio；带图片、工具 framing、compaction 等分别报告（样本不足 unknown）。真实 Token 账本不依赖粗估，预请求预算只用于准入。
5. 测试 UTF-8/ASCII escapes、JSON 紧凑/空白、中文/英文/emoji/嵌套 Schema、工具顺序、revision、极端值。两份逻辑相同 Schema 的 display 估算一致，existing prefix hash 输入和请求线序完全不变。合成 actual/estimate=0.6，下一步 display 可下降但 conservative 不小于旧门禁；ratio>1 安全扩张余量。模型切换后旧样本不泄漏；已知模型窗口仍拒绝超限。
6. 在合成与 fake trace 中建立校准前后误差（MAE、P50/P95 ratio、超拒/漏拒），实际多模型误差待 43-6。建议 display P95 相对误差比基线改善 ≥20%；若 budget false rejection 或实际溢出增多，不修改默认保护。复用 `tests/test_context.py`、`test_context_incremental_optimization.py`、`test_context_snapshots_and_diff.py`、`test_request_budget.py`。

### 3.2 A03：低频内置能力按需发现，不改变执行权限

现状：`agent/mcp_discovery.py:discovery_registry/DEFERRED_BUILTIN_TOOLS/DEFERRED_TOOL_GROUPS/resolve_mcp_call_with_meta`、`agent/loop.py:_turn_tools`、`agent/tools.py:ToolRegistry` 已支持 discovery wrappers 及内置低频实验；branch/worktree/schedule/ask 等控制面 schema 在 _turn_tools 按 role/depth/状态另行拼装，**不能只把 registry 的几个名字扔进 frozenset 就宣称所有工具已经延迟**。还要检查 builtin toolchain facade、控制面代理、分支角色的实际执行路径。

先构建 inventory（无付费）：实际 registry/schema 在本地、remote、read-only 子分支、正在运行 worktree 等合法场景下的名称、source、角色、估算 size、可发现方式、审批、可变更性、当前 usage 分布。inventory 只输出公共内置工具名及合成环境计数；用户自定义工具/MCP 描述不公开。按 capability group 选择而不是追求固定工具个数。

| 能力组（候选） | 初始策略 A/B | 必须保留 |
|---|---|---|
| 常见文件读/写/搜索、运行命令、编辑 | 常驻；read-only 场景维持合法暴露 | 直接调用及原有 approval/path/sandbox |
| 提问、停止、todo、结果原文回读与基本验证入口 | 常驻或现有角色允许时暴露 | 任何在途任务的恢复、审批/交付必须可达 |
| symbols/analysis/remote/background | 复用现有可配置 deferred group；常用远程任务可独立选 profile | 已有背景任务的 output/kill 不能被藏到无法发现 |
| 高级诊断、checkpoint、delta_debug、bisect、property/differential test、record_replay 等 | 默认对照组保持现状，实验组逐组延迟 | 支持 discovery 取完整参数 schema，实际实现同一个工具；checkpoint 恢复/需要显式破坏性操作仍原审批 |
| queue/worktree/branch | 先 inventory，按任务边界/role/granted capability 验证可达，再做候选 | pending writer、分支控制、review/acceptance、停止与交付闭环永远可达；禁止角色越权 |
| schedule、MCP、扩展 | 复用既有 discovery/权限及真实配置 | 已存在的 scope、安全边界、扩展预/post hook 一致 |

实施：
1. 通过现有 `defer_tool_groups` / runtime config 扩充可判定的内置低频组；实验 profile = baseline / compact，配置冻结在 turn 或更稳定任务边界，不在流中频繁重排。优先只做可直接进入 ToolRegistry 的组，控制面工具如果现有 wrapper 不能承载，则明确列为未迁移、延期，不再创第二套路由。
2. `mcp_search_tools` 返回有界 name/description/required fields，必要时 include_schema 取得准确 JSON；同名精确检索与分页无歧义。关键词 miss 提供确定性备选。`mcp_call_tool` 解析真实工具名后继续走 ToolRegistry+tool executor 原有前置链，直呼延迟工具也须走同一路由并记录 bypass metadata；禁止递归包装、未知 name、schema/role 不匹配、额外字段、隐藏工具越权。模型看到的 discovery 结果不授予新权限。
3. 如果工作树/分支动态状态要求控制面显式可用，生命期内 pin 必要能力；只在 turn/安全同步点根据状态变更冻结新版 schema，旧请求不改；不得为保持 cache 而忘记新的角色限制。扩展注册/禁用、安全策略改变视为合法 prefix 变化，按事实记录。
4. 新增低成本 schema accounting：exposed_count/estimated_tokens/group/hash/availability（仅公共工具名或匿名分类），discovery queries, misses, lookups→calls, bypass, added round trips, actual prompt usage。工具未被暴露或执行权限被拒绝不是同一件事。不要把隐藏每个工具的 estimated tokens 全部计作节省，如果发现调用需要把完整 schema 放进消息应纳入总量。
5. 对照试验保持提示、模型、权限、预算、输出过滤一致。观察 group/swarm 等标识不自动推断分支使用；保持原 42-E 比较。初始目标：精简组估算常驻降幅 ≥25%，12–15 个常驻仅是候选、不作硬指标；首步可减少 50%–65% 为待证假设，不能当承诺。实际成本/TTFT 和正确率需 43-6 真实数据。
6. 渐进采用：先 mock 离线 profile/snapshot，再 explicit opt-in，再小样本真实评测；发现延迟和漏工具导致收益不达标则回滚该组。默认暂不改变，无现有用户强迁移。

验收测试矩阵（扩展 `tests/test_b2_discovery_and_gate.py`、`test_permission_rules_and_mcp_guard.py`、`test_branch_engine.py`、`test_context_snapshots_and_diff.py`）：
- baseline/compact 的每个被隐藏工具通过 discovery 调到同一 handler，参数非法、拒绝审批、只读越界、网络禁止行为相同；
- 直接调与包调同审批一次、工具调用证据/结果留底一次；错误无副作用；
- parent/child/remote/意外重启和 pending branch/worktree 已运行时 query/call/停止/验证均可达且权限一致；未支持的虚拟工具不启用延迟组；
- 在一次 turn 内连续 5 步 schema fingerprint 不变，连同排序与 protocol pairing；权限变化被记录而非忽略；
- 所有 trace 属于正确 session/request，退出控制能力仍可达。零真实 API。

### 3.3 A12：Skill 暴露与加载差分

`agent/loop.py:_emit_context_snapshot/_detect_direct_skill_read`、扩展 features/skill catalog、`app/audit/tools_audit.py`、`sensors.py:skill_window_progress/evaluate_skill_window`。

先盘点现在常驻的是 description、索引还是全文，不能把“暴露 Skill”直接当作完整文件进入每步。保留短目录与检索契约，对明确请求的 Skill 和已加载当前任务所需指令维持原语义；低频仅保留必要可检索描述，内容按现有加载通道读取。不将不可信 Skill 指令提升到系统权限，不改变禁止绕过工具审批的规则。将 available/exposed/loaded/invoked 四类独立，动态读取和显式 skill 工具归于同一身份；原有短描述非同于正文驻留。记录 chars/tokens 估算、session/window coverage 与是否被消费，不读原文作审计导出。未观测到使用不能删除公共能力；不足既有 30 会话窗口只报告 coverage，不据此自动清理。

验收：合成 3 个 Skill（常驻描述、动态加载、未使用），统计正确；按名称/触发任务可发现，恶意/未授权 Skill 不越界；加载后按原权限，CLI/TUI/Web 显示一致。复用 extension/skill/audit tests。

## 4. 43-3：工具读取和精简可靠性（A07/A08/A09/A17）

### 4.1 A07：专用工具优先但不禁止 Shell

`agent/tools.py:_read_file`、`agent/read_budget.py`，现有 read cache/dedup、`kernel/workspace_state.py`、`app/audit/behavior.py` 与 prompt instructions。

先由合成 trace/脱敏计数区分 simple_read（单文件/纯范围）、search、list、composite_pipeline、build/test、remote、unsupported/unknown。仅前 3 类且内置替代能力等价时，计算“可避免 shell”比率；普通 shell 总比例不是错误。复杂管道/正则、远程独立环境、二进制、系统命令等合理路径继续允许。采用现有工具描述与提示词的一两句确定性指导，不添加自动 shell 拦截/重写器，不隐式改变用户命令或批准内容。对完全等价的重复读取提示已有 result reference/已读范围，避免重复注入本身造成新开销；用户要求指定命令时尊重原执行规则。

验收：fake trace 里单个 cat 等价读取推荐 read_file；grep+sort、远端读取、未支持编码正确保留 shell；不进行未获审批的替代动作。比较 duplicate/unused 估算和有证据的实际缓存命中、误拦率、工具往返；勿把启发式 20% 未消费等同无效。优先用现有读缓存范围/版本检查；编辑后（含 shell 或远端未知变更）依据已有 WorkspaceState 失效协议，不能缓存旧事实。

### 4.2 A08：大输出分页与可追溯引用

`agent/tools.py:ReadFileArgs/_read_file/MAX_READ_FILE_BYTES` 已有软字符预算、分页和 outline；`agent/read_budget.py:paginate_read`、`agent/result_tools.py:_result_read` 与会话原文 store 已有能力。先检查显式 length、超长单行、UTF-8 多字节、CRLF、outline 额外、remote 分支、结果回读是否绕过总响应预算，再集中补真实缺口。建议初始 soft ceiling 12k chars（可配置、含行号/outline/提示）；安全字节/行读取硬上限维持既有，禁止重复插入提示导致越界。需更大结果由用户或模型显式分页，不无声截断。分页使用明确的行或字符坐标并声明单位：

```json
{"source":"result","ref":"out-example","start_line":101,"next_line":141,"eof":false,"truncated":true,"reason":"response_budget"}
```

以上仅合成结构，不要求替换现有工具 SDK 返回格式。超长单行无法仅按行推进时使用已有结果引用的字符分段，断开不会拆 Unicode 字符或回车组合；next_offset 必须严格推进，不制造死循环。文件续读携带版本标识或在续读时核对最新证据；变更后明确 stale，不把新旧页拼成同一快照。读取实时文件与原始已保存工具结果必须区分：旧结果用现有 result_read/result_search，权限/会话所有权检查、脱敏/容量策略复用，过期/不存在显示不可回读。禁止为回读重跑可能带副作用的命令。

滚动压缩：对已经留底且仍合法可读的工具结果保留 stable ref+原大小/省略区间；对之前的小结果没有 artifact 的情况，仅在现有 spool 策略内按需存储，避免复制所有历史。不能通过把 ref 留在文本而省略无法重新取得的必要事实；无可恢复来源按硬损失风险处理。保留原历史不等于模型有回读权限。

验收：`tests/test_read_budget.py`、`test_read_dedup_and_rolling_compaction.py`、`test_context_incremental_optimization.py` 与 result_tools 测试新增长单行/ANSI/CRLF/Unicode/远端 chunk、exact next_offset、file version changed、无 ref/错会话/路径越界、恢复旧结果不触发工具副作用。原 read/edit 前置校验与 hard output limits 不回退。

### 4.3 A09/A17：过滤器和错误恢复

`agent/output_filter.py:FilterResult/_trim_preserving_errors/head_tail` 及现有规则包、`app/audit/tools_audit.py`、`sensors.py:R11/R17`、`root_cause.py`。

每个已知回退样本从本地人工审查后只编写合成复现，不复制生产日志。分类：
- filter_ok / safe_fallback / underreport_suspected / underreport_confirmed / unknown；
- exit_code 与结构化 stderr/错误片段/失败位置必须可见。不支持结构化解析时使用现有保守 head-tail，并保留原文引用；不得为了塞入长度重新解释命令成功。
- 对无法完整保留的关键段保留截断原因、大小、range、ref；多错误分散时有界代表片段+可回读索引。按包信号加入错误中段、尾部、噪声、混合编码、重复标记、无换行、并行输出和超长行等合成 fixture。安全回退有意义，只有实际关键事实被吞且没有可用提示/ref 才确认漏报；未回读重试仍仅嫌疑。
- read_file FILE_NOT_FOUND、PATH_OUT_OF_BOUNDS，及 MCP_TOOL_ERROR/EDIT_NOT_FOUND 等通过原有 reason_code、recoverable、next_action 提供明确限制和安全下一步；权限拒绝保持拒绝，不能提供绕过方法。对幂等只读且确定 transient 情况可沿用既有有界重试，写入/不确定副作用禁止盲重试。grep 未匹配等语义正常的 exit code 按工具语义标 benign，但不能一概把非零降级。
- RSI 与真实错误/耗时的关联保持 A13 合约。过滤规则包回退次数与独立规则包数分开，不从回退总次直接推断缺陷包数量。

回归：扩展 `tests/test_output_filter.py`、`test_read_budget.py`、`test_audit_correctness_p0.py`，合成同一工具每次不同错误位置，输出预算边界、完整 ref 可读取、非零 exit 不变；否定用例验证安全回退不被判已证实漏报，无原文时报告限制。默认压缩可能减少 token，也必须验证下游任务 checker；不要用字符节省宣称账单节省。

## 5. 43-4：长任务进度与止损（A06，与 0042 W1/R2 同边界）

目标只是让用户早知道任务方向，不在正常研究/长编译中强制停机。避免新增一个“自动评估 Agent”。

定位：`agent/loop.py`、`agent/round_phases.py`、`agent/kernel/` 现有 RoundTransaction 和预算、`goal.py`、`app/turns.py`、`web/hub.py` 及 UI events；复用 turn/interjection、cancel intent、待结算恢复和 0040 state reducer。

建议只在回合 owner 维护轻量 typed progress state（非独立持久状态源）；计数由实际结算请求/工具事件推进，不由生成文字猜。新 turn/run 重置。输入：
- 已结算模型步数、新的有效事实/有效读取范围、workspace revision / tests 完成等确定性推进信号；
- 连续纯读步数、重复可证实的读取、最后推进时点、预算/耗时、等待 approval/ask/外部进程/工具状态；
- session/turn/run/revision 与 cancellation intent。

默认试验阈值：连续 6–8 个已结算只读步且可观测有效推进不足，或约 2–3 分钟持续无推进时发**一次**阶段状态；同一停滞窗口 debounce（建议 ≥60s，允许用户控制）；计数是启发式，不能据此断言任务无用。对于新文件/新范围/验证结果/用户补充/用户确认方向等推进事实重置，等待审批/长外部作业与正常增量证据收集不算空转。若没有确定性推进信号，展示“尚未确认阶段产出”，不要强认无价值。

事件示例（合成；优先扩展现有 notice/turn status，不一定新增事件名）：

```json
{"kind":"progress_notice","turn_id":"synthetic-turn","steps":8,"phase":"investigation","facts_observed":2,"last_progress":"no_new_evidence_observed","elapsed_ms":120000,"suggested_action":"continue_or_redirect"}
```

页面只展示可证实的已做工作、等待或阻塞、预算与引导：下一步方向如已有模型显式计划可投影，否则“继续取证/可调整方向”。不伪造模型内部假设、不触发额外模型摘要，不把普通进度事件注入 prompt 更改缓存。若需要暂停确认，必须由用户明确配置/预算硬门禁或现有 stop 请求触发，不默认 8 步强制中断。现有 cancel 支持 stop→drain→terminal，若写者未退出则 durable pending、unknown，不自动重新应用或标取消=已撤销。

### 5.1 补充：长任务只读分支候选（不默认触发）

另一份审计建议在连续自动压缩 ≥2 次或步数/耗时过阈值时，提示可拆只读调查分支。保留为**候选编排策略**，归入 A06/A18，不在 Core 新建调度器。阈值只是触发一次方向审视的候选条件，而非证明发生压缩震荡。若确有可独立调查的子问题、输出接口明晰且 parent 预算/权限允许，现有 BranchEngine 可作为显式选择；否则继续单线或阶段性收口，不凭次数触发强制委派。

- 最小设计：在既有进度投影中展示“可收束或拆分可独立的只读调查”建议，不向系统提示周期性注入重复内容，不创建模型调用。需要真正试验时，在任务起始冻结策略，使用既有 branch API 与 clean/summary 模式，不改 fork 语义、权限、预算及恢复归属；子分支只读、限定 scope、有效结束条件与证据引用，交回可复核的事实和未解决项，不复制所有正文到父。
- 父子总预算、累计用量、取消 propagation 与未结算写者状态仍使用现有契约。只读不等于可读取全宿主或外发数据，不扩展 network/secret 权限。没有授权、能力不可达或依赖强耦合时退回单线。不可自动开分支或由用户停止推定“应该委派”。
- fake 验收：两次 compaction 后若仍有有效推进不强提示；独立只读子问题显示可选方向，未确认不启动子分支；已批准试验仅限所选配置，child 完成/失败/取消/父取消、证据引用与 budget 均正确。对照需计入 parent+child 总成本、额外往返、重读与父端验证，不能只比主分支 Token。先做 42-E 和 43-6 的单因素 A/B 再决定是否启用。0039 仍暂缓。

测试与 42-W1/R2 合流：
- synthetic fake LLM 8 步重复读→一次 notice，10 步持续新证据/长 build→不误触发，空转计数跨必要 /goal 轮次按现有控制器规则持久或显式重置；回退后 no-op；
- 用户插话/改向后状态归位；切会话/断网旧 notice 不污染新会话，取消后不得发新的请求或工具，不得显示未验证完成；
- 用户明确停止时保留有用证据，已花用量正确结算；写者状态未知 fail-closed；不从 user_stop 推断“全部浪费”。
- 输出只读 projection，Web/TUI/CLI 与现有 E05/E06/E07/E08、Core R2 的终态一致。复用现有 `test_goal.py`、`test_fault_injection.py`、`test_branch_budget_and_handoff.py`、`test_web_e2e_playwright.py`。新增 `test_turn_progress_notice.py` 为建议。

量化：比较高分位实际等待、迟取消率、每成功任务用量、用户主动纠偏比例；每个阶段 notice 无额外模型调用，且没有增加误暂停/遗漏事实。一天样本不足，先用于受控自用观察；不根据“取消 > 30 秒”推断浪费百分比。

## 6. 43-5：辅助链路收敛（A11/A15/A10）

### 6.1 A11：建议气泡按需触发

已有 `config.py:suggest_next`、`agent/session.py:set_suggest_next`、`agent/suggest.py:suggest_followup_items/generate_structured_suggestions`、`web/hub.py:_suggest/_cancel_suggestions`、`web/ops/sessions.py:handle_session_suggest`、`tui/app.py`。先统一 TUI/Web 局部 override 语义；现有布尔值可表示 auto/off，显式手动调用保留为 independent manual（若已有入口就复用；确需 mode 时仅作为兼容映射，避免另开开关存储）。global/会话 override 优先级与 42-W3 一致，旧设置读取不迁移破坏。

实施：
- off 禁止自动续问调用；manual 只在用户明确触发时生成；auto 现有行为，实验可选择仅需多路决策/提问收尾。保持当前发布默认，先在明确 opt-in 试验默认 off/manual，观察较长窗口再决定全局默认。
- 同一会话、最终消息 revision 与 trigger 对应一次 generation；用户切会话、提交新问题、关闭建议或取消，终止在途并记录 cancelled/obsolete；旧响应不得重新出现。原已花 Token 仍计入 purpose=suggest，隐藏建议不忽略开销。
- 记录 request/create 成功、shown、picked/rewritten/custom/ignored、cancelled/not_shown、usage/elapsed/覆盖率。采纳分母为实际展示且具有用户行为机会，不把生成次数当展示。衡量节省与任务完成体验，而非仅采纳率。
- fake 验收：off 自动 0 请求，manual 仅显式触发 1，auto 仍能生成；连续切换会话/新输入后迟到结果被丢弃；Web/TUI 配置与显示一致；0 采纳时关掉不改变任务执行与审批；复用 `tests/test_suggest.py`、Web/TUI 测试，42-W2 race 守卫。

### 6.2 A15：effort 策略不要计算而不解释

`config.py:effort_policy_mode`、`agent/loop.py:_maybe_record_effort_policy`、现有 policy experiment、`app/audit/telemetry_insights.py`。保留 off/observe/enforce 无需新路由。off 不运行策略、不每步写空事件；observe 仍可给出候选，聚合 hold/降档/升档建议、reason 转移及每回合 coverage，详细事件可在显式 debug 开关保留，需先检查已有 consumers 不依赖逐步 hold。enforce 只是已支持该 provider/模型参数的显式灰度，不支持时标 unsupported 而不是 applied=true。

禁止自动降低安全/验证、用户显式档位优先、未知/复杂阶段保留基础档位；不得在一次在途请求更改。不为节省 telemetry 删除错误和策略转移证据。不开发模型选择器。评测时与 Schema/摘要/策略试验分离。合成 fake LLM 断言 off 不被调用；observe 不改变实际参数，enforce 仅在允许支持时更改，事件记录实际请求，用户显式指定/不支持时不生效；复用 `tests/test_c_p2_experiments.py`、`test_live_effort_switch.py`。

### 6.3 A10：压缩净收益而不是“压得越早越好”

`agent/compaction.py:compact_session/needs_auto_compaction/auto_compact_threshold`、`agent/round_phases.py:maybe_auto_compact_round`、`agent/kernel/context_pipeline.py`、`app/audit/context_roi.py`。

基线记录 before/after 的估算、保留边界、实际 summary request usage、首末耗时、缓存状态、后续 N 请求的真实输入、回读次数及额外工具/时延，比较相同任务。估算节省是快照差，不是账单省量；只有后续实际使用与扣除摘要、回读、冷启动等开销才能判断净收益。若要做低延迟模型/增量摘要，先复用现有模型 override 和 compaction checkpoints（先核实支持；无支持只增加小的可选依赖注入点），不新增持久历史系统。使用已授权的数据边界和价格，不默认引入新的外部服务商。

试验：
1. A 保持现有摘要、B 同模型更小受控窗口或增量摘要（优先单变量），另一个实验才改摘要模型；
2. 任何分支不得丢弃用户目标/权限增量/工具协议/当前文件状态/验证失败/待结算引用；摘要中的 ref 必须可回读，摘要是非权威提炼，不能覆盖真实 SessionStore 事实。
3. 压缩时保存原有合法历史，失败按原规则回退或停止；取消/切模型/版本不匹配不发送过期摘要；报告 skipped/failed，不算节省。
4. 防振荡 guard 先观察两次压缩间是否有实际状态推进、是否达到原阈值和是否再暴涨；不机械延迟硬预算压缩，若不可压缩内容超限继续诚实失败。

fake 验收：保护消息和配对、compaction 保存原文、摘要模型失败/timeout/取消、ref 过期、超预算、连续压缩无推进、切换模型时无自动付费；上下文恢复测试覆盖事实不遗漏。真实试验目标：摘要关键路径 P95 降 ≥20% 且相同 task checker 通过率不下降、净费用/未缓存输入减少才考虑默认；否则保持现状。0039 Cache-aware Micro-Fork 仍 Deferred，不为本项直接修改父前缀或分支引擎。

## 7. 43-6：真实评测、试验契约及减法决策（A18）

### 7.1 先建立可重放预检

复用 0042 的 `evals/run.py`、`evals/paired_benchmark.py`、隐藏 checker、预算/恢复/暂停约束。将 0042 §1 的 SHA、order_hash、task hash、配置或 route/实际 model、schema hash/profile、estimator/version、价格（匿名冻结 ID）、budget、重复次数、授权、独立 ledger 原样作为契约。43-E 只在评测器已支持单因素变体 fingerprint 且 dry-run 能证明组确实不同后运行；现有 CLI 没有的开关视为计划新增，禁止伪造命令或借 prompt 切换代替受控 schema 配置。每次尝试独立 workspace 和会话，隐藏 checker 不进入 prompt，记录缓存是否命中及缺失，不能保证服务端清缓存。

建议扩展 evaluator 以两个明确定义的 profile/config 对照，记录实际曝光工具和使用策略。合成 fake 试验断言 A/B configs 的唯一差异、任务与 checker 相同、固定随机化 AB/BA, ledger 一次结算、12 次 pause/resume、unknown 收费不自动重跑，并复用 42-0 的保护。保留 ITT：工具未遵循、失败、超时、取消、unknown 都保留原分组，不能筛出低成本成功样本再宣布收益。

### 7.2 试验顺序（分别授权，不叠加因素）

| 试验 | 对照 | 约束 | 度量 |
|---|---|---|---|
| 42-E（原） | single / swarm_verified | 原 60 尝试，原冻结 Harness 与预算；策略为提示，不硬开关 | 通过率、真实分支遵从、延迟/Token/费用 |
| 43-E1（首选） | 同最新冻结 SHA、全量现有 vs compact 工具 profile | 先 2 个代表任务各 3×2=12 次 pilot；若批准且满足准入，可续跑 8 个任务得到 60 次；单独账本 | 真实输入、冷/热 cache 分层、额外发现步骤、成功率、错误工具率、cost-per-verified-success |
| 43-E2（候选） | 工具读取/分页/过滤前 vs 单变量优化后 | 指定相同工具与输入；先 fake 大输出/中间错误/混合编码，再获批真实 | 结果事实完整率、重读/引用率、工具次数、实际 Token |
| 43-E3（候选） | 现有建议 auto vs manual/off；单独比较 effort 或 compaction | 一次只改一个因子；建议实验需有用户体验记录，不能用自动任务模拟采纳 | 生成及展示覆盖、等待、实际采纳、质量与成本 |
| 43-E4（候选） | 对应用户任务进度提醒开/关 | 用户介入不是模型 checker 的替代；先真实 UI fake 模型 | 错位提醒、晚取消与重定向、有效交付、误打断 |
| 43-E5（候选） | 长只读调查单线 vs 显式隔离只读分支 | 仅可独立子任务、同一总预算与权限；先 42-E，单变量试验且另行授权 | parent+child 总成本、证据覆盖、合并前的重读和验收、真实取消与终态 |

43-E1 的十个任务沿用 0042 T01–T10（若某能力在本 profile 中需要可发现验证，优先在 pilot 选 T05/T09，试验安排先冻结；新增边界任务须事前明确替换理由并新建 fingerprint）。3 次重复，配对顺序平衡。若只获批 pilot 12 次，结果明确 pilot 而非全量；如 42-0 安全 stop/resume 未实现，必须用独立 12 次试验另算批准预算，不能变更 filter 硬续跑。所需费用基于真实价目/模型与 cap 明确授权，不预设自动收费。未授权前所有命令均 dry-run / fake。

### 7.3 指标与保留/回退门槛（建议冻结于实验前）

| 决策项 | 可进入灰度的建议线 | 必须停线/回退 |
|---|---|---|
| A01/A02/A13/A14 | 合成账本精确可对账，指标重放一致，legacy/unknown 可见 | 漏报硬裁剪、门禁逃逸、重复计费或未知标已确认 |
| Schema 常驻 | 估算减少 ≥25%，实际输入及价格覆盖足够；同任务实际单位已验证成功费用/延迟有改善（建议 ≥15%） | 核心能力、审批、branch/recovery 不可达；频繁 prefix 变更或额外往返抵消收益 |
| 工具读取/过滤 | 重复实际读取与额外请求下降，checker/引用可回读保持 | 中间错误/退出码/路径安全/实际任务质量回退 |
| 进度提醒 | 无额外模型调用，真实等待/晚取消改善；误打断为零（合成关键场景） | 用户补充丢失、误取消写入、状态复活 |
| 自动建议/effort/摘要 | 独立对照净收益；辅助开销下降且重要体验/正确性保持 | 关键交互不可达、未授权收费、正确性恶化或新增冷启动 |
| 分支机制 | 依据 42-E 对照，按 0042 预注册门槛判断真实收益/额外成本 | 不得因为单日零使用就删除；安全校验/交付门禁非减法对象 |

真实评测同时报告分子/分母和覆盖率，失败/未知价格不从分母剔除。样本小只作方向判断，不宣称统计显著或全局推广。对成功率建议补配对差值/置信区间；若 30 对样本出现可解释的正确性退化，默认不改。任何安全回归为零容忍，即使平均成本下降。真实价格缺失或 ledger unresolved 时中止，不能继续比较单位成功成本。收益不清晰时保持实验关闭并记录原因。删能力之前需证明有等价替代、安全合同与用户需求，先减少常驻曝光而非永久删除。

## 8. 公共测试、发布与回滚

### 8.1 开发执行检查单

1. 每批从最新已通过基线建立独立 PR，冻结旧行为及 synthetic fixtures；列出受影响入口和消费者（CLI/Web/TUI、远端、branch、审计 JSON/HTML/Markdown/JS），不全仓格式化。提交中只含相应切片。
2. 新字段 additive 且读兼容；涉及 Web RPC/类型的变更更新生成器和 schema guard、`npm run check:web`，不因增加字段复制状态所有权。界面快照与协议生成必须跟随真实后端，未知值区分 null/0。
3. 每批先定向回归，再全量；沿用仓库 CI（Linux、Windows、native strict Linux、真实 Chromium、lint/type/JS、fake eval），不降低沙箱、绕过 checker 或把真实浏览器测试改 mock。环境不具备时区分环境跳过、失败、未测。
4. synthetic fixture 使用明确的生成/构造代码，而非改名私有数据：合成 ID、时间、目录、模型、价格、错误文本；不含真实日志、原始输出、服务端 endpoint 或配置文件。匿名汇报仅公开总量/比例和公开源码定位；内部真实性材料留本地专用权限。
5. 每批报告：文件/合同/字段变化、影响面、测试实际结果、灰度默认值、已知边界、可回退方式、尚需真实授权的实验。更新 README/current-status 与实施记录，避免把本 PLAN 当完成状态。
6. CI 不允许真实模型访问。真实实验仅独立授权后用隔离工作区与单独账本运行，未经批准不使用生产项目或真实用户内容。

现有建议本地命令（按当前项目依赖环境执行）：

```bash
uv sync --locked --dev --extra cpp --extra web --extra langs
uv run --no-sync ruff check .
uv run --no-sync pytest -q tests/test_architecture_contracts.py
uv run --no-sync pytest -q tests/test_context_incremental_optimization.py tests/test_read_dedup_and_rolling_compaction.py tests/test_audit_modular_and_task.py tests/test_audit_correctness_p0.py
uv run --no-sync pytest -q tests/test_context_snapshots_and_diff.py tests/test_b2_discovery_and_gate.py tests/test_permission_rules_and_mcp_guard.py tests/test_request_budget.py
uv run --no-sync pytest -q tests/test_read_budget.py tests/test_output_filter.py tests/test_suggest.py tests/test_c_p2_experiments.py tests/test_rsi_window.py
node --test tests/js/*.test.mjs
npm run check:web
uv run --no-sync python scripts/gen_web_protocol_dts.py --check
uv run --no-sync pytest -q
```

新增建议用例名称为实施目标、不是现存文件，开发时创建后纳入。实际 Chromium、Windows、bwrap 按 0042 与既有 CI 流程。真实模型命令不在此自动执行；先确认 42-0 前置与批准。

### 8.2 回滚及数据迁移

- 对实验 profile/aux/effort/摘要仅通过已存配置或 feature flag 恢复基线；新一回合生效，不篡改已在途的请求、账本或历史。单一事实源不允许降级为旧 UI 直接写状态。已有在途任务按原取消和恢复门禁结算。
- 纯审计改进 additive/v2；回滚时仍可读取旧 combined 字段，新的风险分类不能被旧聚合当作零。保留原始历史数据与旧定义，不在发布中批量重写日志或执行历史清理。
- 价格变更不覆盖已结算历史的 pricing revision；未计价须明确显示后续重估独立版本，不自动补造已支付账单。
- 代码版本回滚使用正常 revert，不 force push，不清除真实会话、检查点、工作树或用户配置。若回退后发现兼容问题或不可验证状态，停止新写入并按 0042 恢复流程处理。

### 8.3 完成定义

- 18 项均有对应实施/延期记录和合成回归证据；真实任务收益只能在获批实验后标实测。
- 每次审计能解释真实硬裁剪、已阻止的未经验证宣称、辅助消耗和未归因成本，不再由噪音主导优化排序。
- 核心常驻界面与工具可发现性在真实任务中得到验证，用户必要能力和权限边界完整；在证据支持的范围内缩减固定暴露与无收益辅助链。
- 0042 的 Web/Core/视觉/分发待办不因本计划改写为已完成。仍以强边界、务实实现与真实收益为唯一准入，而非 LOC、模块数、工具数漂亮。

## 9. 补充实施规范：模型画像、编排预设、按比例上下文窗口

本节整合后续模型行为复核、附件访问核验、重轻模型协同和模型级上下文额度的作者决策。它是 A03/A04/A06/A07/A08/A10/A15/A18 的细化，不再增加平行 Core、第二套模型配置或另一个自动编排引擎。依旧仅设计，尚无生产代码或真实付费试验。优先级：43-2a 配额/校准与 43-3a 附件提示一致性先行；43-2b 工具暴露；43-4 进度事实与编排候选；43-5 受控档位/压缩；43-6 独立 A/B。

### 9.1 证据应如何被解释

匿名观测显示，某低成本路线更多使用短 shell 命令、并行取证、快速开始、较少播报和主动委派；另一条路线更常用多行脚本批量处理、清单与阶段汇报。相同型号的不同路线/effort 也呈现明显差异。这是特定任务、网关、参数、Harness 版本的相关性，而非已证实的模型天性、训练奖励机制、任务通过率或价格优势。不得将模型路由标签直接断言为供应商实际响应模型；不同任务的单次工具均价不能直接推导每个正确完成任务的性价比。用户补充/切模型也不全部等于救场。

补充上下文行为：对某路线数百次有用量成功响应重新核对，主线与辅助请求不能混算；该路线已观察 prompt 最大量约 229K。样本内，<50K、50K–100K、≥100K 的平均推理量、时长呈上升趋势，中段复杂步骤及较长上下文的个别请求出现长考，初步定位、用户提供清晰方向后的行动较快。此结论只是候选画像；100K 不是已证实的因果性能拐点，复杂任务、工具类型和阶段可能混杂。早期请求思考本来就少，降低 effort 的边际节省也可能很小。最大成功 prompt 是已观测下界，不是服务真实 context capacity、也不含输出预留。旧 runtime 的样本不能作为当前版本行为声明。公开文件仅保留舍入/匿名统计；真实 model route、成本、原始会话 ID/路径/正文不入 Git。

### 9.2 附件可读、写入受限与提示一致性（43-3a）

真实源码核验：
- agent/tools.py 的 ToolContext.resolve_path 已支持 readonly_roots，ToolRegistry 和 kernel security 传递读根；web/hub.py、tui/app.py 在构建 registry 时已接入当前会话上传目录，旧样本对应版本亦有该接线。现有 tests/test_vision_and_attachments.py:test_readonly_roots_allows_reading_uploads_but_denies_writing 已覆盖核心语义。原始两次 PATH_OUT_OF_BOUNDS 不是附件上传根中的目标，不能当作附件接线缺失的证据。
- prompt.py 的兼容模式文字仍将 read_file 描述成仅限 workspace，实际又有合法附加只读根。先修真实能力投影而不是扩大读权限。attachments.py 已有上传、展示与构造附件输入的逻辑；文本文件可由专用工具读取，二进制或归档需要合适的受限解析工具，不硬禁 Shell。
- prompt.py 已要求多步骤 todo 与实际读/搜索/修改工具同批，已优先建议专用工具、不建议单轮只写 todo。行为差异不能简单归因于该条软引导，更不能靠重复长篇提示解决。

实施：
1. 列出 CLI/TUI/Web、子分支、fork/resume、remote 的上传入口及实际 registry/执行环境；仅允许当前会话**明确授权**的附件只读访问，禁止整个上传根或其他会话、HOME、宿主全盘可读。branch/fork 仅使用已有合法继承/明确复制；remote 使用真实目标端授权文件，需传输时另走已有授权，不直接把本机路径解释为远端，不暗中上传。
2. 维持 readonly_roots 作为只读机制，不把附件根变成 writable_roots。使用现有路径与安全校验，覆盖 symlink/junction、hardlink/特殊文件、TOCTOU、删除/替换；无可证明的合法根则拒绝。编辑、命令和归档展开不能写源附件，合法临时展开走现有授权工作区/沙箱，禁止路径逃逸与无界展开。
3. Prompt 由已冻结 registry/policy/capabilities 生成简洁事实：“使用专用工具读取工作区与已授权的本会话只读附件；二进制/复合分析使用合法工具；路径拒绝时不能改宿主 Shell 绕过权限”。对真正限制的入口明确解释；不把绝对敏感目录写入固定系统前缀，不重复注入每步提示，权限/工具变化沿现有增量语义；兼容模式宿主读取剩余风险仍诚实显示。
4. 以 simple read/search/list 与 composite/build/remote/binary/unknown 分桶衡量 Shell 替代。优先专用 read_file/grep/glob/list_dir、结果 ref 与并行只读取证；复杂脚本批处理的实际往返和成本可能更少，不按命令行数评优，禁止为了提高“结构化工具比例”自动重写用户命令或降低审批。
5. 结构化任务按实际复杂度给出可检查的目标、证据来源、假设、范围、验收与停止条件。调查结论应区分已证实/待证实/证伪，并附合法结果 ref、文件行号或实际检查证据；没有实测不宣称通过。简单任务正常直接执行，不强制额外 todo/规划调用；阶段进度使用现有 43-4 projection 而不是新增轮次。

验收：扩展 test_vision_and_attachments.py、test_p0_strict_sandbox_and_env.py、test_context_snapshots_and_diff.py，fake 真入口测试本会话上传可读、其他会话/未授予路径、写入、失效路径拒绝，符号链接/Windows junction、fork/child/remote/重启不越授权。校验模型实际看到的权限描述与 ToolContext.resolve_path 一致。只针对实锤缺口修改接线；不新建开放路径机制。实际收益用 43-E2/E7 对照验证，不承诺 Shell 次数必降。

### 9.3 模型性质：区分配置、画像、角色、预设

| 层 | 字段与所有权 | 约束 |
|---|---|---|
| ModelConfig（模型配置） | 现有 provider/settings/model catalog 中的 route/model ref、协议、窗口、输出限制、支持的 effort/工具/多模态、授权价目引用 | 用户配置与实际 provider 能力是唯一真源；不另建模型容量表/计价系统 |
| ModelProfile（行为画像） | 从现有审计/evals 对指定 cohort 统计：任务类别、样本 n、通过率/未知覆盖、规划可执行性、验收覆盖、工具选择与有效 batching/发现转化、纠错、进度、TTFT、wall P50/P95、缓存/输入/输出/推理 Token、单位已验证成功成本及长上下文行为曲线 | 主线与辅助分开、同模型不同路由/effort 分 cohort；可比性与定义版本、观测期明确；缺失 null/unknown，不自动评分推导权限 |
| RoleBinding（角色绑定） | planner / executor / reviewer 指向现有 model_ref 与 effort；角色有效 scope/预算/批准 | 同模型可以任不同角色；用户配置优先。权限由任务合同及原执行链决定，不由画像分数决定 |
| OrchestrationPreset（编排预设） | direct、planner_executor、parallel_investigation、rigorous_review 等少量可选组合，映射至既有 typed runtime 配置/BranchSpec | 策略而非新内核。以显式用户选择为准，不自动付费或跨服务商切换 |

画像按实际 provider/profile/requested model/response model（若可得）/protocol/effort/Harness SHA/Schema profile/任务类别/预设与测量版本分层。固定模型配置能力（context window、功能支持）与推导行为数据严格分开。未知响应版本标 unknown，不用同名冒充同一模型。实际 n/分子/分母、样本偏差、未定价比例同时展示；user_stop 不作模型失败；工具次均价格只是运营统计。使用 0043 reducer 与 0044 的安全投影，图片/分析等可按任务适用性标 N/A，私有路线、价格、含正文的日志/错误不外发。

画像应包括上下文区间（候选 <50K/50K–100K/≥100K，也可采用当前生效窗口的百分位桶）和步骤阶段的 reasoning_tokens、reasoning_ms、TTFT、请求实际 duration、cache 覆盖和真实验收，以证据判断哪种阈值和档位适合任务。不同模型/路由还可能缺少 reasoning usage，显示 unknown 不猜。工具风格如短命令/多行脚本、有效并行批次、播报、todo、委派可作描述性维度，不能代替质量指标。只以同任务同配置对照估计差异。

先从现有审计做只读画像，不加数据库或模型推断调用；如需持久角色预设，仅在现有模型设置中加最小、明确用户选择，使用 42-W3 CAS、现有运行时 snapshot；默认 direct，未配置时沿用现状。不得自动依据一次画像推送全体用户的阈值、切换或提升档位；有建议值只供用户选择。路由、模型、effort、Schema 等变化后旧画像另开 cohort。

### 9.4 可选的重轻模型编排（43-4/43-6 候选）

公开参照：[Google Antigravity 模型文档](https://antigravity.google/docs/models/)说明 Orchestrator 将规划和执行交给不同模型，按进展交接和返工，不等于把整轮入口一次路由给某一模型或 Swarm；[Claude Code 模型配置](https://code.claude.com/docs/en/model-config)也有 opusplan 规划/执行角色组合；[DeepSeek Super-agent 官方研究原型](https://github.com/deepseek-ai/dsh-superagent-prototype)展示控制-执行分离方向，不能据未核对的原文章实验认定特定模型 RL 习性或 xStreamGent 收益。只借鉴概念，不接入外部服务、不承诺外部产品细节或能力复制。

| 预设 | 任务场景 | 行为 |
|---|---|---|
| direct（默认） | 简单、有明确范围的单步骤/局部任务 | 现有单模型执行、验证；无额外规划与分支 |
| planner_executor（候选 Orchestrator） | 跨模块、长程排障、存在多种假设与设计取舍 | 显式配置强规划模型与执行模型/档位；先只读制定任务契约，经确认后执行，有事实冲突才返规划 |
| parallel_investigation（候选） | 有可独立完成及验收的子问题 | 已有 BranchEngine 按依赖/预算运行只读调查或受限 worktree；主线汇总证据 |
| rigorous_review（候选） | 高风险交付、验收证据不充分或冲突 | 先确定性 checker/verification gate；有语义判断需求时再按授权绑定 reviewer，不默认付费审阅每次动作 |

现有 /plan 是真实只读计划回合：app/turns.py 过滤 registry，max_branch_depth=0，禁 checkpoint；app/commands.py:_prompt_plan 已要求当需要拆分时明确依赖波次、write_scopes 与确认后委派。需要注意只读能力声明、MCP/外部 wrapper/远程后端真实权限是否一致，不宣称这是全维度 OS 隔离。已有 branch_model、BranchSpec(description,prompt,hypothesis,context,depends_on,write_scopes,acceptance,acceptance_items,isolation,verify,model,reasoning_effort,timeout_seconds) 可承载大部分契约。第一版为显式阶段交接，不在 in-flight 同一 Agent 强行热换 provider；真实收益成立才考虑同任务内自动阶段切换。当前 Core 有能力基础，未声称现有完整 Orchestrator 已实现。

建议配置示意（完全合成，字段仅为设计，不是现存 CLI/JSON）：

~~~json
{
  "mode": "planner_executor",
  "planner": {"model_ref": "synthetic-planner", "effort": "high"},
  "executor": {"model_ref": "synthetic-executor", "effort": "medium"},
  "reviewer": null,
  "plan_confirmation": "explicit",
  "replan_limit": 1,
  "budget_ref": "synthetic-approved-budget"
}
~~~

reviewer=null 不代表免验证；初始 replan_limit=1 仅为试验默认，可由用户在批准预算内调整。阶段是现有持久运行事实上的投影（不新建万能 Context 或并行状态 owner）：

1. PLAN：用户选择预设后调用既有只读 /plan 或等价 explicit read_only_turn。复杂排查按需要提出 2–3 条可证伪假设、证据位置、验证动作、任务边界、依赖与验收；计划中未知明确标注。只有用户指定/批准模型和预算才启动相应付费模型。不得将任务计划解释为对任何权限扩大或额外费用的授权。
2. AWAITING_CONFIRMATION：展示当前模型绑定、范围、工作区/只读、总预算、风险、acceptance_items、下一步。使用已有 BranchSpec 与 acceptance_items 作为计划的提交接口，用户确认后冻结 plan revision。用户改向、前提变化、目标路径/权限冲突时旧契约失效；旧 plan 不自动恢复写作业。
3. EXECUTE：简单任务可继续原模式；选双模型时在已结算安全边界进入执行 turn，或使用现有 BranchEngine 创建受限 worker（只有子问题独立才并行，写入遵循 worktree、scope、合并队列）。必要模型/effort、能力组在任务边界冻结，不能由模型自动切换提供商/扩大权限。交接仅传获得授权的目标、验收、必要摘要与稳定回读 ref，避免把整份父上下文重送给高价模型；计量所有父子、摘要、复审与冷启动，不能只看 executor。取消/待结算、scope / version 和 cross-process writer 沿 0042 R1–R3；0039 Cache-aware Micro-Fork 继续 deferred。
4. VERIFY：优先确定性 checker 和现有 verification reducer，当前版本/范围证据匹配才 confirmed。失败或不充分不写通过；复杂冲突才交复核角色，批准总预算不能被重计划重置。
5. REPLAN_REQUIRED：允许一个有界规划反馈，候选条件为原始事实与计划冲突、关键验收连续两次未通过且无实质推进、必须改变已授权范围、用户明确改向、连续无有效证据增长加压缩震荡。只是候选条件，普通长编译、取证持续推进、用户普通补充、单次工具错误不自动改变模型。计划外扩权、未知写者、真实预算不足必须 pause/fail-closed 取得用户新批准，不以返工为由绕过。
6. COMPLETE/STOP：使用现有 stop→drain→terminal 及 durable pending，终态之后不追加请求/写操作；已发生的副作用不谎称撤销。阶段报告已证实/证伪、待确认、下一步和证据 refs。43-4 的进度 notice 以连续 6–8 已结算只读步骤且没有有效推进为候选，只投影任务事实，不每 8 步调用规划器或注入重复系统提示。阈值可调，累计总预算与明确 user_stop 优先。

回归：扩展 tests/test_commands.py:test_plan_command_registration_and_prompt、test_cli_commands.py:test_run_agent_turn_read_only_strips_write_and_subagent_tools、test_branch_engine.py、test_branch_budget_and_handoff.py、test_38_a1_agent_runtime_inversion.py、test_live_effort_switch.py。建议新 test_orchestration_preset.py：direct 实际调用/能力保持不变；planner 无写、Shell/委派/隐藏工具越权路径，旧 confirm 或 workspace revision 拒绝；role identity/effort/能力符合用户选择、未知模型/费用无暗自切换、用户未确认无付费调用、重规划限额不无限交接、并行独立 scope/预算/验收、取消/重连不复活、父子账本无重复。非 Web 设置变更走相同配置，Web 与 TUI 显示真实状态。

### 9.5 上下文额度：用户模型配置为上限，全部比例可配置

**作者最新决策：新增模型默认 256,000 Token；实际可用窗口小于该值则向下调整，支持更大时用户可主动上调。** 256K 指十进制 256,000，而不是 262,144。不是模型每次必定发送 256K，更不是根据一次请求观察值“证明窗口容量”。此处取代本手册前文任何把某固定绝对 80K/100K/256K 当通用模型上限的候选解释。旧用户显式额度、旧压缩保留量优先保留，不在升级时无声覆盖；未显式配置者在模型配置 UI 呈现新默认及实际生效值，必要时明确一次迁移说明。此项是待开发行为，当前项目未实现新默认。

现有 xStreamGent 实现（基准代码）：config.py DEFAULT_MAX_CONTEXT_TOKENS=128000；model_catalog.py effective_context_budget 优先显式配置、模型目录，其后兜底；round_phases.py assemble_round_request 对已知窗口取 min 并预留输出，ContextPipeline 将估算 Schema 与消息纳入窗口，使用保守校准。compaction.py AUTO_COMPACT_TRIGGER_RATIO=0.8；提前阶段边界 max(96000,0.35×window)、非边界 max(160000,0.50×window)，另有工具批闭合与输出量/收益门禁。model_catalog.py 的默认原文保留约 15% 且最多 48000，并设原文上限 25% 与保守校准调整。这些是**历史原文保留预算**，不是“压缩后完整输入等于 15%”。已有 context_soft_limit 可用于分支早压缩；已有 /compact 手动有效。发现绝对下限与保护性校准需有意区分，不做机械替换。

公开机制复核（2026-12-29，原理而非永久版本承诺）：

| 系统 | 公开的基数/触发规则 | 借鉴边界 |
|---|---|---|
| Codex | [ModelInfo 源码](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/openai_models.rs)：通用 effective_context_window_percent 默认 95，resolved window 的 90% 作普通 auto-compact 上界，显式 token limit 可以更早触发；[context_window.rs](https://github.com/openai/codex/blob/main/codex-rs/core/src/session/context_window.rs) 还区分 total 与 body_after_prefix scope 及 full cap | 若 raw=272000，usable=258400、普通 threshold=244800，解释接近 256K 的 UI 现象；非所有模型固定该窗口，scope/override 决定实际触发 |
| Claude Code | [模型配置](https://code.claude.com/docs/en/model-config#context-window-and-auto-compaction)明确容量与 auto-compact window 分离；支持 /autocompact auto 或自定 tokens；[环境变量](https://code.claude.com/docs/en/env-vars) CLAUDE_AUTOCOMPACT_PCT_OVERRIDE 可在适用情况下提前到指定百分比；部分 1M 模型具有更小默认工作窗口 | 不固定一个跨模型压缩百分比，/compact 可手动提前；保留实际额度与调优窗口两个概念 |
| Google Antigravity | [上下文说明](https://antigravity.google/docs/learn/context-and-tokens/)在接近限制时自动 checkpoint 并提供 /compact；[SDK](https://antigravity.google/docs/sdk/sessions/) CompactionConfig(token_threshold) 可配置阈值，lightweight preset 给 65536 | 未公开客户端统一百分比，不能把 SDK 预设说成所有客户端默认触发/压缩比例 |

**结论：按模型配置为基数依次递减，允许提前压缩。** 不再要求每个模型的用户手工计算多个裸 Token 数，不需要硬编码模型人格。保留每模型明确的模型容量 + 最小一组可调百分比。

#### 配额计算契约（43-2a / 43-5b）

- W_user：模型配置的上下文额度（新增默认 256000，可编辑）；W_provider：模型目录/已验证 provider 的真实窗口（可 unknown）。C=min(W_user,W_provider)（已知时）；unknown 时 W_user 作为保守配置上限并标“提供方限制未知”，不得宣称真实容量，收到实际 context overflow 按现有失败恢复而非盲增窗口/切模型。模型身份与有效输入/输出限制冻结在每次请求；代理路线实际 model 变化时重新解析，UI 显示来源及裁剪理由。
- 输出 R 取现有模型/调用配置预留，不得借比例减少真实输出 headroom；S/F 为本次 schema + system/受保护事实等实际固定占用估算；估算校准遵守 A04。定义 usable input cap I=min(模型独立输入上限若有, C-R)，再把所有非输入预算所需的协议/估算安全余量按既有 ContextPipeline 计入一次，不双重扣减、不遗漏。**触发比例按同一个明确基数 C（配置与已知真实窗口较小值）计算**，用实际已观测 prompt usage + 新增消息/Schema 变动估算对比；实际请求必须受 I、conservative_estimate、协议硬门禁保护，即使比例较大也不越界。用户希望全按百分比输入；旧绝对 tokens override 仅兼容，明确显示优先级，不把同一字段在不同模式混用。
- 对未配置 tuning 的模型，目标兼容默认自动压缩 80%、原文保留 15%；原 35%/50% 提前规则须保留 boundary/输出阈值行为及旧兼容绝对下限，不能凭更改 UI 立即改变已有模型行为。提供 explicit ratio profile；当用户启用按比例控制时，所有用于调优的触发/保留阈值（warning、soft/阶段、normal、原文）以 C 为基数而不是固定 96000/160000 等；安全系统硬上限（输出预留、解析/存储限额、保护的完整工具协议）仍能限定结果，必须显示实际值。若已存在显式 keep_tokens，迁移时由用户明确转换/取消 override，不覆盖。
- 示例策略（数字仅候选，UI 可自己设置）：window=256000，phase_boundary=35%，ordinary_early=50%，warning=70%，auto_compact=80%，keep_recent=15%，自动保留上限 25% 维持保护；不启用 phase/ordinary 条件时仍支持单独 warning→auto。对应 89600 / 128000 / 179200 / 204800 / 38400 原文预算，实际受 I/校准等限制。另一个用户自选早压缩 profile 可设 warning 30%、trigger 40%、recent keep 12.5%（窗口 256K → 76.8K/102.4K/32K），不用修改原始模型容量达成早压缩；若需要更小工作窗，可下调比例或模型额度。模型额度 128000 时完全相同的 80%/15% → 102400/19200。模型支持 1M 且用户设 512000 时 → 409600/76800（实际保守/系统保留限制应界面显示）。
- 警告阈值不是自动压缩、阶段提前触发不是硬压力：设比例应满足合法有限数值、0≤early/soft≤normal≤100、phase≤ordinary（若两者启用）、warning≤normal，原文 keep 比例允许 0 的手动/摘要场景并依合同保护必要事实，默认 ≤25%，明显不可能容纳固定 S/F+预留输出时拒绝该策略或提示不可达到目标。所有比率转换为整数 Token 后检查最小差值，防循环；过小模型不会因为基数压缩到负值或整数下溢发送请求。若检测到固定前缀已超过建议早压缩阈值但不超硬窗口，报告无法靠历史压缩达成、不要反复摘要，优先调整工具暴露/工作目标；真实硬窗口不足继续 fail-closed。
- 压缩后的完整输入并非固定 keep_recent 比例，摘要、固定系统/Schema、保护用户/权限/验证/待结算事实、最近完整 tool-call group、输出 reserve 共同构成后续输入。可显示压缩后估算与实际值、建议目标，不承诺精准 64K；不能为满足目标损失必需事实。若一次压缩收益太低、重复无进展、刚压缩立即 refill，应记录原因并靠 cooldown/hysteresis 和已有 early_compact_failed guard 停止震荡；手动 /compact 与用户较早自动触发合法，硬预算仍禁止发送超限请求。不能因降比例而增加大量付费摘要；总成本/质量独立实测。

设置契约建议（以现有模型设置项为依托，不另建画像配置表）：
- model context_token_limit（沿用现有 ModelLimits/context_window 与用户 override 区分）；UI 添加/编辑模型额度默认 256000，provider 已知窗口只读提示，对超出允许容量的配置校验和显示 clamp，低于256K自动取已知真实上限，高于256K需用户主动修改。已设置的模型显式额度兼容且来源 clear。
- 调优比例模式配置 warning_pct/auto_compact_pct/keep_recent_pct 及可选 phase_early_pct/ordinary_early_pct；auto_compact off/手动仍可用；模型级 override > 全局比例默认；旧 absolute keep/trigger override 若存在单独显示。不要为每个字段引入独立的状态所有者或模型路由器。与 42-W3 设置 CAS、model_catalog 与现有 ContextOptions snapshot 连通；CLI/Web/TUI 均显示 declared/configured/effective/usable/trigger/keep 与 source，不被陈旧 UI 或并发保存覆盖。调参仅下一安全边界生效，不改变 in-flight 请求；由现有 session/Agent 生命周期接收新配置。
- 如已有 manifest/model provider 字段或同义 option，尽量复用，不机械照抄上述建议名称；标注 config_version 与迁移（显式 override 原样保持，旧默认 128K→新增模型 256K 不隐式扩大既有 route 的明确值；未上报容量的现有模型可按新策略提示/选择，不宣称已知支持）。
- 计量输出采用 A01/A04 definition_version：分别记录 configured/known cap/used/estimated/trigger/keep、calibration、reason、before/after、aux cost、fallback/unknown；不暴露真实私有 route 与未脱敏日志，不把压缩前后估算差当已计费节省。

验收：纯 resolver 对 64K/128K/200K/256K/1M，实际模型容量更小/未知/用户手动大/小值、旧显式值、无模型目录、独立 input/output cap、输出预留与 Schema 固定过大、边界合法性、0/NaN/Inf/负数、跨模型切换、重启/config revision、整数取整；同一比例在不同模型按 C 缩放。compatibility 80% 与旧 keep 可以复现实测配置，profile 切换只在安全点；用户提前 40% 压缩触发、但压缩后无可降部分/摘要失败/取消/重复退化不忙循环，旧原文可依授权回读，工具配对与权限/版本事实保持；fake provider 证明 hard window 不放宽，预算 unknown 不假设容量或定价。目标数值/实际结果 UI 一致、同一回归不额外 LLM。建议扩展 test_context.py、test_context_incremental_optimization.py、test_request_budget.py、test_context_snapshots_and_diff.py、模型目录/config/compaction/多角色上下文测试。

### 9.6 独立试验、画像校准以及实施门禁

原 42-E 60 次保持原定义、SHA 与预算不变；以下新的 43-E 需要各自授权，计入全部实际尝试（包括失败、取消、unknown），不能挪用原试验预算。先离线 fake/合成通过，冻结模型/路线/实际响应身份、effort、窗口和比例、工具 profile、任务/checker、价格快照、调度顺序、总预算与版本，依据 §7 / 0042 的账本/恢复保护执行配对。试验采用单变量策略：

| 候选试验 | 独立变量 | 实测证据 |
|---|---|---|
| 43-E6 | 相同冻结任务 direct vs planner_executor，必要时另设轻直/强直/混合三组 | 总通过与正确性、全部角色总 Token/费用、实际进度/重规划、P50/P95、未结算失败和人工介入。三组 2 task×3 repeat×3=18 pilot，不在原 60 次中隐含增加 |
| 43-E7 | 相同模型/路线/effort 的提示 A/B；另一次只改路由或只改 effort | 文本附件/二进制/非附件分桶，专用工具与合理 Shell 使用/错误、脚本 batch 与短命令、可证实重复读、实际质量。无确认不换模型/档位 |
| 43-E8 | 相同模型/策略/任务/Schema，固定 C 对照自动压缩比例（比如 40%/60%/80%；其他变量固定）；不同 C 的同一比例另立试验 | 实际 prompt 分桶、reasoning tokens/ms、TTFT、缓存、摘要/回读/冷启动辅助成本、总费用、覆盖正确性、同任务逃逸、压缩次数及低收益/震荡 |

E8 只能把相关性变成经过对照的证据：需记录 actual input bins（如 <50K、50K–100K、≥100K 或按比例）和阶段、是否发生用户改向、复杂读/构建或工具失败分组，明确辅助样本和主线分开；重点关注未缓存输入与总费用而非只看固定前缀估算或者思考 token。高档/低档的测试不与窗口、模型、Schema 同时变动；现有 effort_policy 模式是 off/observe/enforce（不是 apply），早期定位降档只在模型实际支持、用户显式启用下单独灰度，不根据高思考时长强制全局降档，不牺牲验证。观察 actual request 参数，不能只看 applied 事件。若正确性/权限/证据任一退化，先回退；无净收益保持 direct、原配置或原默认，不能用日常样本的 0 次委派、每个工具均价或晚取消次数直接推出多模型必优。

完成要求：本节不另建第十九项 Core 功能。43-2a 补配额 resolver/估算测试与配置 UI（冻结/先兼容），43-3a 修附件描述及入口，43-4 保留只读 Plan→明确确认→受限 Execute→Verify→Replan/Stop 候选能力，43-5 对档位/比例和低成本压缩做可重复实验，43-6 决策编排预设可否成为日常选项。真实模型未授权前仅实现可选、mock/fake 流程，原 direct 使用不受影响。0044 使用相同匿名画像/统计定义，不上传原始材料。


## 工程治理补充：真实失败案例沉淀

执行入口见 [真实审计案例库](../research/audit-cases/README.md)。只发布脱敏最小复现与测试/评测关联；
复用现有 CI、遥测和 Evals，不新增运行时子系统。原计划及 E1 固定任务集不变，真实收益仍须配对实验。

### 收尾补充的代码验收边界

[0043/0044 收尾审查与修复记录](../research/0043-0044-closure-review.md) 已区分局部实现与真实入口：
模型窗口/比例 Web 画像经 CAS 独立保存，实际请求仍受已知模型窗口上限及固定前缀约束；
自动 effort 仅在明确能力、可验证 Chat wire 和无状态覆盖可用时试点，`applied` 是所选请求覆盖而非厂商履约；
建议开关维持现有用户配置，过期/不可见请求不覆盖新视图。价格快照统一消费、缺失分项不假定为零。
非 direct 仅配置与纯候选契约，实际调用仍 direct，真实角色调度、授权及预算状态持久化未接线。
E1/43-E 系列真实评测仍待用户明确授权，未改变其冻结任务集。
