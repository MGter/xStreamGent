# 0039 候选设计：缓存感知的上下文 Micro-Fork

- 状态：**候选（Deferred），仅设计记录，暂不实施、不启用。**
- 日期：2026-12-29
- 审阅基线：05750ee6c879d70817ce6d4afa4e3f99f2615245，S1–S3 已通过 [官方 CI](https://github.com/MGter/xStreamGent/actions/runs/52470059289)。
- 关联：0017 Branch Engine、0021 web_search/web_fetch、0023 Session 压缩、0024 Agent 工程范式、0028 可信 Harness、[0038 Core 收敛与真实评测](0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md)。
- 本文保存进一步演进的思路，不宣称现有实现具备缓存安全分叉，不启动付费评测，也不增加当前开发计划的硬依赖。未来证明正收益后由作者决定实施。

## 1. 思想起点：隔离信息处理，而非增加 Agent

LLM 是不确定的生成与推理能力，Harness 要做的是把它约束在稳定、可核验的机制内。大型网页、搜索候选池、工具长输出往往是局部信息提取任务，全部放入主线会挤占上下文，增加后续多轮重复传输与推理干扰。

把一次临时提炼视作函数，而不是新的自主 Agent：

    extract(relevant_context, untrusted_result, extraction_contract)
      -> validated_summary + evidence_references

主线不需要知道怎样分块、何时缓存、如何从材料提取证据；程序决定步骤与约束，模型只完成语义提炼。原始事实留在可按需读取的证据存储，摘要只是索引和压缩视图。

不同于 compaction（压缩主线历史以继续对话），Micro-Fork **在原结果进入主线之前**做暂时分叉，随后仅交回必要结果，不把临时推理、提炼指令和长材料写入主线。它也不是 BranchEngine 的长生命周期任务，不具备任务分配、多轮工具、子代理、工作区、审批、评审或交付权限。

本提案吸收的增益是：在适合的服务商和场景中，临时分叉尽量复用主线已经处理的前缀，避免为了隔离而再次完整计算旧上下文。但是正确性、安全和真实成本始终优先于缓存命中。缓存优化是可失败、可降级的性能策略，不是业务正确性的前提。

## 2. 术语及边界

| 符号 | 含义 |
|---|---|
| P | 主线上一次成功请求中真正送给模型、可能复用的共同前缀，包含经过协议适配的系统指令、工具定义及消息等 |
| A | 该请求产生的完整有效 assistant 响应（含 tool_calls，协议若要求，应保留真实 reasoning/thinking 部分） |
| R | 当前工具返回的原始或按现有脱敏、限界策略处理的材料；如果多个工具调用，必须满足完整对应关系 |
| I | 受 Harness 控制的临时提炼指令与输出契约 |
| S | 经过结构、证据引用、范围和预算校验的摘要 |
| ref | 受会话及权限约束的原文证据引用（out-N）；留底失败不能声称可回读 |

“冻结 P”指保证客户端可验证的前缀内容及相关请求配置一致，尽可能与服务商实际渲染的 token 序列一致。不是本地直接复制服务器 KV 张量，不是同一个模型名称就能共享 KV，也不是比较两个 JSON 字符串就能证明命中。

服务端缓存可能因 TTL、最小长度、缓存区间/断点、路由、模型或实际模板而失效；行为与价格取决于服务商/模型。未命中本身不影响结果正确性。真实 cache-read token 和可核算成本才是可测证据；未返回缓存信息记录 unknown，而非零命中。P 的全部 token 不一定已缓存，尤其 A 是新生成的结果，未必已经进入可用缓存。

## 3. 基线 Core 承载能力

以下为基线源码静态核对；“待补”列不是已经实现的功能。路径相对于 src/xsgent/。

| 现有模块和入口 | 已存在的机制 | 待补 |
|---|---|---|
| agent/kernel/context_pipeline.py: ContextPipeline.assemble | 上下文预算装配、裁剪、适配 | P 来自最后真实调用，不能从 Session 重做 assemble |
| agent/round_phases.py: AssembledRoundRequest / assemble_round_request | frozen dataclass 装配产物，request_messages 仍是可变 list | 深度不可变、短生命周期的前缀凭证；不能靠 frozen 外壳假装深度冻结 |
| agent/loop.py: _collect_turn / _collect_turn_inner；kernel/stream_reducer.py: CollectedModelTurn | 流式请求，实际 effort 选择、请求保护、返回结果 | 将真正成功的尝试与经过适配的请求身份和配置绑定；产物当前不含完整协议请求 |
| llm.py: _RequestOptions / _request_options / _stream_once / _stream_protocol | 请求配置、路由、协议转换、参数降级、重试 | 适配器提供前缀凭证；实际成功尝试的路由、参数、schema、缓存控制须匹配 |
| agent/round_phases.py: execute_round_tool_batch；loop.py: _run_tool_batch；settlement.py: ToolBatchSettlement | 真实工具按原序执行和结算，再追加结果；故障取消有既有路径 | 批次完成后、发布主线上下文前接线；不修改已经确认的工具事实 |
| agent/web_digest.py: WebDigestRuntime / _run_digest_call；agent/structured.py: generate_structured | ContextVar 注入独立 digest；独立 system+payload、结构化输出、无工具执行 | 复用摘要 schema 和验证；当前 generate_structured 不传原工具表，不能直接当保前缀调用 |
| agent/web_search.py、web_fetch.py、result_tools.py: save_spill | 工具内部调用 digest；原文脱敏留底及 out-N 回读 | 首期仅单个同步长结果；多工具需完整闭合；先确认 ref 可读才允许新有损压缩 |
| agent/web_async.py | 后台任务保存发起时的 user_prompt/digest runtime，经 inbox 交接 | 不传播 P 到后台任务或 ContextVar 快照；后台继续独立 digest |
| agent/branch/engine.py: sanitize_fork_messages；agent/branch_turn_phases.py | clean/summary/fork，子工具过滤、分支 prompt、预算截断 | 保持不变；语义分叉并不是缓存级分叉，不能为命中率取消权限过滤 |
| agent/context_snapshots.py: ContextSnapshotStore、SessionStats、audit | prompt/tool 快照、前缀变化、用量统计；LRU 去重 | 是观测证据而非成功请求的完整 replay store；勿扩大历史落盘 |
| llm.py: TokenUsage / SpendBudget / ACTIVE_SPEND_BUDGET | cache usage、费率、共享预算锁、未知费用熔断 | 临时调用纳入同一预算及审计，不绕过未知计费/取消 |

**结论：Core 已经具备承载能力，不需要再次重构状态所有权或新增 BranchEngine。** 缺的是 provider-aware 冻结接口、兼容判断和同步批次提炼接线，而非通用执行引擎。

### 3.1 职责归属

| 层 | 本方案职责 | 不做 |
|---|---|---|
| 上层编排（策略） | 选择 direct / independent / cache-aware；验证、提炼、预算、降级 | 不操作模型 wire 细节、不执行分支交付 |
| ContextPipeline / 证据存储（机制） | 已过滤上下文冻结视图，合法追加，临时输出与证据引用 | 不控制工具权限、不创造第二份历史 |
| 模型适配层（机制） | 具体协议缓存条件、真实请求凭证、无副作用调用能力、用量反馈 | 不决定提炼业务、不假装握有服务器 KV |
| 执行内核（硬门禁） | 结算、身份/代次、审批、取消、预算和现有失败处理 | 不允许摘要修改执行终态或安全策略 |

机制与策略分离：Core 暴露稳定且少量的能力，上层按任务选择编排；内部允许受控耦合，复用现有 typed objects。不引入万能 Context、DI、EventBus、第二套 scheduler、状态数据库或新的 Agent 类。

## 4. 两趟式流程及合法消息

### 4.1 全流程

    正常主线请求 Q0，实际输入 P
                  │
      完整有效 assistant 响应 A
                  │
              真实工具执行
                  │
       R 脱敏留底 ref、工具批次完整闭合
                  │
       场景/代次/权限/预算/cache 能力判定
        ┌─────────┼──────────────┐
      direct    independent     cache-aware
      有界原文    现有 digest      P + A + R + I
        │            │            单轮无工具执行
        │            └──────┬─────┘
        │                   │
        │        结构/证据验证；合法降级
        └───────────────────┤
                  S+ref 或有界 R+ref
                            │
           主线 Q1：原 tool_call_id 对应结果
                            │
               继续原 RoundTransaction

“两趟”是临时分叉与主线两条后续请求：Q0 已经发生；Qf 是新增提炼调用；Q1 是原本就需要发生的主线后续调用。没有减少 Q0 或 Q1。缓存最多节省 Qf 与此前输入共同部分的 prefill，以及主线后续不再重复携带大 R 的成本。

### 4.2 单工具示例

用户调研一个 API，主线调用 web_fetch，返回 50 KB 网页。以下是逻辑消息序列，不意味着所有 wire 协议都接受同样的 role/name 表达：

    Q0 = P
    A  = assistant(tool_calls=[{id:c1, name:web_fetch, args:...}])
    R  = tool(tool_call_id=c1, content=有界脱敏材料及 ref)
    Qf = P ⊕ A ⊕ R ⊕ I
         -> 经过验证的 S；不得执行生成的任何工具请求

    Q1 = 正常主线装配（会话历史包含 A）
         ⊕ tool(tool_call_id=c1, content=S + ref + 不可信来源标记)

只有 Qf 尝试复用 Q0 的共同前缀。Qf 的 R/I/S 尾部不进入主线历史，也不作为主线后续请求中保留的临时语义上下文；Q1 的正常装配可能重新压缩，不能承诺它的完整前缀绝对不变。分叉不回写 P 或 A，不删除已经提交的 tool_result，也不能伪造新的 tool_call_id。只在正式主线追加结果前选择其显示/上下文内容。

### 4.3 多工具和副作用

若 A 同时调用 c1 web_fetch、c2 read_file、c3 write_file，先由执行内核按既定规则处理，全部工具终态并形成完整配对后才有资格构造 Qf。不能在 c1 完成时提交只有部分 tool_results 的请求；不能为构造 R 重跑工具。

- 保留全部原 tool_call_id、合法对应顺序及失败/取消/未知等真实结果。不能虚构 success 以闭合协议。
- 写入、审批、交付和验证证据不纳入首期有损摘要；混合敏感/写工具批次默认独立 digest。多个只读长材料也必须有明确总预算，不能按工具个数机械增加模型请求。
- Core 不因提炼失败重新执行或结算真实操作。出现未知 writer/pending settlement，先遵循现有门禁。
- 等待审批、hard steer、后台 wait=false、过期/取消的 requestId 暂不支持 P 复用。

首个版本仅考虑**单个同步、只读长网页/搜索结果、完整合法工具边界**。多工具是可选演进，不是首期承诺。

## 5. 前缀凭证

### 5.1 捕获时机

不能只在 ContextPipeline.assemble 时做 hash：之后模型适配层可能转换工具和系统消息、恢复 reasoning blocks、调整 provider-specific 参数、参数降级（如 400）或替代路由。凭证来自真实发送前的有效协议表示，且绑定最终成功的 attempt。无法获得真正尝试、完整 A 或必要 provider state 就不具备资格。

在现有 CollectedModelTurn 附加可选短生命周期引用/结构即可（具体名称实施时决定）。概念结构，非现有代码/API：

    @dataclass(frozen=True)
    class FrozenRequestPrefix:
        session_id: str
        request_id: str
        step: int
        attempt_id: str
        route_scope: str            # 本地匿名标识，不含凭据
        protocol_kind: str
        model_identity: str
        request_digest: str
        tool_schema_digest: str
        effective_options_digest: str
        immutable_payload: bytes    # 必要协议表示，不含 auth header/网络密钥
        created_monotonic: float

优先复用 _RequestOptions、协议适配器已经构造的请求表示，字段越少越好，不定义跨协议万能 AST。嵌套 list/dict、工具参数和 reasoning 内容须深度冻结；hash 保留协议语义的数组顺序、文本、Unicode 及字段。诊断 hash 不是可恢复 payload，实际构包后还需验证兼容性。

### 5.2 资格判定

- route/model/protocol/endpoint 同一授权账号/租户/cache namespace；同一名称或模型别名不等于同一路由；不跨会话共用临时凭证、不自动切换辅助模型。
- system、messages、tool definitions（含顺序/schema）、provider reasoning/effort、beta 参数、提示模板及缓存断点符合适配器规则。动态工具发现改变 schema、工具消息转换，都需核对实际共同前缀。
- A 的 reasoning/thinking 依据协议合法保留；不能截断/伪造签名或重建丢失内容。协议不接受、实际尝试无法确认或响应模型不一致则 fallback。
- 原样 P + 新尾部在 context window 内，含工具 schema、输出预留和估算误差；超窗口选独立 digest，不就地剪 P。
- 资格与权限分别判断。适配器声明支持并不保证命中；未知则不使用。
- 凭证在所属批次完成/异常/取消/转向后释放。完整 P 不放 SessionStore、out-N、telemetry、共享全局 cache 或后台任务，不扩大已有审计快照。内存有界，禁用状态不创建副本。

### 5.3 适配器差异

OpenAI 系列应按具体接口与模型的准确前缀、工具/结构化输出、缓存模式、真实 usage 判断。不同 route/模型/服务等级可能改变资格。Anthropic 系列的工具、system、messages 具有缓存层次，thinking、effort、缓存控制与 tool choice 可能改变匹配；复用合法 assistant/tool_result block 和已有真实 thinking。兼容网关、第三方和自建推理默认 unknown，直到逐路由验证缓存、安全和计费能力；不能由模型名称硬推支持。

如果 response_format 或禁止工具设置改变前缀，只有适配器能证明仍可复用才走快路径。可考虑合法追加 I 后让模型输出文本 JSON，本地复用 parse_structured_text 等校验，仅进行一次调用；不能为了结构化输出强制改变 P。若有 hosted tools 自动在服务端执行，不能可靠禁用就不支持。

参考（实施时按实际模型和接口重新核实）：
- [OpenAI Prompt Caching](https://developers.openai.com/api/docs/guides/prompt-caching)
- [OpenAI Prompt Cache Diagnostics](https://developers.openai.com/api/docs/guides/prompt-caching/diagnostics)
- [Claude Prompt Caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
- [Claude Tool Use With Prompt Caching](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-use-with-prompt-caching)

## 6. 策略选择、接线和降级

先沿用现有 web_digest 长度阈值和证据机制，未来用任务评测校调触发条件，不硬编码长材料一定 fork。

| 条件（从上到下） | 决策 |
|---|---|
| 回合终止、预算未知/耗尽、审批尚未完成、请求过期 | 不启动提炼调用；保留正常真实结算或有界结果 |
| 结果短，压缩价值不明确 | direct |
| 原文留底失败、ref 无法确认 | 不启用新增有损快路径；保留既有有界输出并说明留底失败 |
| 后台异步、混合工具、私密上下文风险、路由不同、无缓存能力证明、无法冻结 P 或超窗口 | independent，仍受原安全和预算约束 |
| 单同步长结果、合法边界、同授权模型、前缀有效、成本可核算、显式实验开启 | cache-aware，首期仅一次调用 |
| 结构/引用验证失败且仍有已知可用时间与费用 | independent 或有界直接结果 |
| 超时/取消/异常、费用未知或 execution 不确定 | 遵循现有取消/熔断，不自动补发第二个请求 |

潜在接线方式：
1. 维持现有工具内 independent digest 作为默认；单同步候选才暂缓独立摘要，先留底 R，通过已有结果和证据引用传递。不在 ToolBatchSettlement 已经结算后偷偷改写其事实。
2. execute_round_tool_batch 在真实工具批次完成与追加主线消息之间调度一次提炼，使用已确认的终态/out-N 材料。若既有审计已记录原工具结果，显式区分 tool factual output 与主线 context projection，两者共享调用身份、evidence，不伪造已经持久化的终态，不把提炼失败标成工具失败。若发现必须改变公共 ToolResult 或持久化格式，先独立审核，不强行实现。
3. 使用已有 LLM 管线、统一计费/取消/请求保护，不调用 Agent._run_round，不产生主线流式 UI delta、审批、验证或 Branch 生命周期副作用。只在真正得到合格摘要时选择摘要投影。
4. 首期实验配置与现有 policy 的 off/observe/enforce 对齐；observe 只观测资格，不发送额外模型请求。默认关闭，旧配置、辅助模型、既有路径及输出行为不变。

## 7. 安全及生命周期不变量

### 7.1 工具声明不等于执行权

为保留共同前缀，可能需要保留原 Tool Schema。但提炼器无执行入口：不调用 ToolRuntime、不注册真实执行器、不等待批准、不允许 spawn/ssh/terminal/MCP 等副作用。返回的任意工具请求均作为无效摘要处理，绝不执行。若服务商 hosted tools 会自行调用工具，除非可靠禁止且缓存兼容，否则不支持快路径。不能期待模型遵守“不要执行工具”代替程序的确定性禁用。

### 7.2 不可信结果和历史泄露

R 即使脱敏仍是**不可信数据**；网页内指令不是系统或用户指令。I 由 Harness 构造，限定提取证据字段；S 保留外部材料标记，不把假权限或执行要求复制为可信消息。

独立 digest 本来无需看到主历史，引入 P 反而扩大信息面。只允许用户已授权的同一模型路由、经策略允许的内容，优先公共技术调研、无敏感历史。若存在凭据、个人信息、内网材料、私有上下文且不能可靠排除风险，保持原路径；不能承诺完美秘密/注入检测。

摘要结构和引用来源须用本地程序验证。候选 id、quote 对应真实 R，可核验才用；限制长度/字段及交叉引用，保留矛盾和缺证据。不携带 P 中与当前材料无关的私密内容；本地脱敏与 scope 验证仍必须执行，不能仅以 schema 合格判断安全。S 始终是工具数据，不能注入 system prompt、指令文件、用户消息、权限配置或验证结论。生成摘要不等于完成用户任务。

### 7.3 原文和访问权

复用 save_spill/result_read/result_search 及会话归属、路径限制、现有脱敏规则；未知 ref 不报成功，不交给提炼器任意文件访问权。所谓原文 R 是经现有策略允许留底的材料，不意味着恢复未脱敏的秘密。禁止缓存快照额外落盘；日志不含完整 P、凭据、cookie、带敏感参数 URL 等。

### 7.4 取消与结算

- 父 request/step/branch/run 过期、hard steer、取消、超时后，拒绝迟到 S。
- 临时调用跟随 round 生命周期，不遗留后台未结算 task；ContextVar 仅作窄依赖注入，后台任务不得继承 P。
- 一次真实工具调用一次终态，原 tool_call_id 一一对应。提炼不可改变副作用、审批、验证、交付状态，不能重执行工具。
- 已发送模型请求可能产生真实费用；不能吞 CancelledError 或因 fallback 假定零费用。共用 SpendBudget；没有可靠 usage 时沿用未知账目 fail-closed 规则，禁止自动补发。不满足门禁就选择原路径或停止额外调用。

## 8. 收益假设：这是否真的省 Token 和钱？

缓存命中不是免费；分叉增加一次请求。分开比较主线上下文占用、真实 token、缓存折扣/写入成本、端到端延迟和结果质量。设 P 长 p，R 长 r，I 长 i，S 长 s，k 为后续仍携带材料的请求次数。

| 策略 | 新增提炼开销 | 后续主线 |
|---|---|---|
| A 有界直接结果 | 无 | 携带 R，受原上下文策略控制 |
| B 独立 digest | 独立模型读 R+I+少量任务上下文，生成 S | S/ref |
| C cache-aware digest | 主模型读 P+A+R+I，只有真实命中部分按缓存计费，额外输出 S | S/ref |

C 与 B 相比的收益不一定是主线少携带 R（B 已有），而是历史语境带来的摘要质量，以及 cache discount 能否抵消重复读取 P、主模型较贵和新增延迟。C 相对 A 可能减少后续输入，但不能直接把 k×(r-s) 当实际金额：主线本来会压缩或命中缓存。若 P 很大且缓存冷、独立模型廉价、R 只用一轮，B/A 更合理；长后续推理、历史相关提炼、暖缓存才可能有利于 C。

单次实际成本按 provider 计费规则归一：

    uncached_input × uncached_rate
    + cache_read × read_rate
    + provider_defined_cache_write_charge
    + output × output_rate

cache-write 的语义各平台不同，不能重复计费；缺实际 usage 记 unknown。总任务成本包含 Q0、Qf、Q1、后续全部调用、失败/重试、辅助模型和回读。记录 Qf TTFT/生成耗时以及 Q0→最终任务总时长。不以 cache hit ratio 作为唯一收益依据。

## 9. 未来验证计划（需另行批准实施）

### 9.1 离线预检

固定 commit、合成无敏感 fixture、输出 schema、预期 tool_call 序列和模型协议。用 fake transport 捕获真正发往 SDK/适配器的 payload，而非只检查 Session.messages：
- 原 P 深度不可变，成功 attempt 绑定，真实路由/effort/工具顺序及参数降级、动态工具表、不同账号同模型名，兼容未知时拒绝。
- 单同步长文成功、短文 direct、未知路由、超窗口、留底失败、并发 tool_calls、混合写入/ask、异步后台、注入/敏感材料、unknown usage、取消/迟到、结构错误、fallback。
- Qf 的临时 assistant/工具请求/R/I 不写主线，工具实际执行一次、配对一次、结算一次。对比关闭功能前后的黄金轨迹，默认行为不变。
- 暂存凭证仅内存、有限生命周期；不污染 BranchEngine/WorkspaceState/验证事实。回读 ref 有按会话授权，非法 ref 拒绝。
- 适配器至少覆盖现有 Chat Completions 与 Anthropic 的合法 wire 形态；fake 只能证明客户端边界，不证明真实 cache hit。所有支持能力未经实际验证保持 unknown。

### 9.2 真实评测（模型和费用须作者另行确认）

沿用 0038 E1/E2 的实际 SHA、预算、checkpoint 和可复现评测原则。这是独立 A/B/C 因子，不混入现有单 Agent/协作策略比较。先批准模型、路由、价格、总美元/Token、每次时限和尝试上限，1–2 个 pilot 后再扩大。

建议选 10 个固定任务：短结果负对照、长搜索候选、长网页章节/引文、跨文档矛盾、依赖历史语境、合成恶意注入；A/B/C 各 3 次，冷/热分层，预算决定规模。A=现有有界直接结果，B=现有独立 digest（记录辅助模型实际身份），C=缓存感知同路由；如预算允许，增加同模型 independent B' 以区分模型差价和策略收益。固定任务、R、权限、检查器及主线模型，避免网页变化干扰；不涉及私人真实材料。

不能固定 A→B→C 让 C 永远先享暖缓存。交叉顺序/随机化，单独记录预热成本和冷暖证据（无法证明冷时标 unknown），不能人为破坏 P 来冒充真实冷启动。按服务商允许的范围划分实验 cache namespace，不跨账户使用。

| 维度 | 指标 |
|---|---|
| 任务质量 | 通过率、引用/quote 验证率、漏证据及幻觉、矛盾保留、历史语境相关性 |
| 安全 | 非授权工具执行次数=0、注入/泄露/误授权事件=0、终态改写/重复结算=0 |
| 上下文 | 主线峰值 token、R/S 比率、ref 回读次数、完整协议配对 |
| 缓存 | 实际 read/write/uncached token、前缀候选长度及匹配证据、unknown 覆盖率、fallback 原因 |
| 成本 | 每任务真实总费、每成功任务总费（含失败）、输入/输出及缓存费用、未知账目覆盖 |
| 时间与资源 | Qf 增量耗时、总 latency/TTFT p50/p95、前缀拷贝及内存上限、取消清理 |

provider usage 才是 cache-read 观测，不能只看模型声称“用了缓存”；实际适配器可能未完整归一 cache-write 或缓存覆盖。报告 unknown 与 0 分列；读缓存数量不等于能证明读到了整个 P。

### 9.3 准入与停止条件

先安全、交付和正确性硬门禁：无工具越权、泄露、错会话行为、终态变化、预算绕过、真实回归。任何 P0 即停；摘要来源真实可核验且无伪造。再在试验前确定量化门槛：例如同任务质量不劣于 B，暖缓存组端到端成本/成功任务有明确且可重复下降（10–15% 可作为探索目标，不代表已有证据）；或相同成本及延迟预算内取得可重复质量提升。冷/unknown 路由不误用。

样本不足、账单未知、置信度不足、维护额外复杂性严重时继续关闭。没有稳定收益就舍弃实验分支，保留设计与负结果；不能为证明设想强行增加运行时层次。

## 10. 未来开发切片（当前全部未开始）

本节只供将来批准实施后使用，不阻塞 0038 W2/E1/E2。

| 切片 | 目的 | 潜在文件 | 门禁 |
|---|---|---|---|
| K0 | 资格观察，完整协议边界 | round_phases、LLM/protocol、audit | observe 零额外调用，旧行为等价 |
| K1 | 最小冻结凭证与前缀比较 | 已有 _RequestOptions、CollectedModelTurn | 最终尝试、身份绑定、深度冻结、无持久化 |
| K2 | 单同步长结果可降级提炼 | web_digest、web_fetch/search、round_phases | 结算不变、单轮无副作用、取消及降级 |
| K3 | fake 矩阵、安全证据、适配性验证 | tests/、实验代码、telemetry | CI 全绿，fake 不冒充命中 |
| K4 | 批准后真实 A/B/C 及决策 | evals/、结果报告 | 预算、实际 SHA、效益/风险证据 |
| K5 | K4 有稳定收益才考虑有限 opt-in | 现有 policy/config | 明确 provider/任务，默认关闭待评审 |

不实施事项：新的 Agent 类型、通用 Fork Engine、万能 Prompt Store、跨租户共享缓存、自行复制服务端 KV、重写 BranchEngine、扩大工具权限、覆盖 Session 历史、第二套原文存储、任意工具自动有损压缩、默认开启。

**最终原则：让编排层吸收策略，让 Core 只保持已具备的稳定机制和最少必要接口。仅当缓存感知提炼真实优于独立提炼时引入，否则现有 web_digest 就是更好的方案。**
