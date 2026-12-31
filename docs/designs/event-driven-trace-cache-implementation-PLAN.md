# xStreamGent Trace 剖析、缓存/预算机制与事件内核实施手册（审定 v1.3，增量候选）

- **源码基准**：`v0.35.0`（`18ab23137881eaef09f4e9837fbc844db8aa8d69`，2026-12-30）；[历史 CI 4/5](https://github.com/MGter/xStreamGent/actions/runs/52785346520)，Linux 3494 通过 / 25 跳过 / 1 失败，其余四组通过。历史基准；v0.36.1（ed10d19）已核验 [CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52800832139)，M0 原生门禁已通过；v0.37.0 接入切片 1A/1B/1C 与 D1 的首批能力（详见下方实施记录），后续仍按证据准入；09 受限原语见文末。
- **前置关联**：[0048 路线图](0048-evidence-first-roadmap-PLAN.md)、[loop 收敛实施手册](loop-core-consolidation-PLAN.md)、[LLM 原生操作系统内核设计 v1.2](event-driven-execution-kernel-PLAN.md)、[0039 Micro-Fork 候选](0039-cache-aware-micro-fork-CANDIDATE.md)。
- **执行策略**：M0 止血 → 切片 1（P-TRACE-0/C0）→ 冻结可复核的 E1-A 对照基准。切片 2（C1/C2）以默认不变的候选开关实现并作 E1-B 独立配对；切片 3 形成裁决。切片 4（E3/E4/C3）按各自证据和前置门禁解锁，不将所有机制绑在单次吞吐或多 Agent 收益上。每个切片独立 PR、独立单测、独立回退验证，绝不另起平行调度框架或第二份账本。

## v0.38.0 增量审定记录（2026-12-31）

五补丁基于通过原生 CI 的 v0.37.3 迁移，详见 [当前状态](../current-status.md)。1B 是实际请求/响应观察 + 保守估价，非完整持久账本；1C 是 SDK/协议 transport 实际出站 HTTP JSON 的进程密钥 HMAC 结构观察（过大请求仅跳过诊断），不能宣称真实供应商缓存命中或字节级前缀证明；1A 成功集成逐会话 Trace 流式聚合与异常清理，真实 Perfetto 导入和单会话超大分片仍待验证。C1/C2 的 no_rolling_fold/min_chars_gated 仅为隔离实验接口，未接生产设置；原始 Epoch 辅助仅返回校验结果、无真实状态提交/回滚，因此不合并。PR-3c 首批分支协调辅助提取完成，不意味全部状态机/所有权迁移完成。保持 E1-A/B 准入、主链默认行为和串行预算熔断，不启用并行请求、自动唤醒或更强缓存策略。

## 1. 总览与切片依赖图

| 批次 | 内容 | 预估工期 | 前置依赖 | 改动风险 | 核心交付物 |
|---|---|---|---|---|---|
| **M0** | 物理地址标签识别已修正，ed10d19 原生 CI 5/5 已核验 | 已完成 | 无 | 低 | 全仓 CI 5/5 绿灯基线 |
| **1A（P-TRACE-0）** | 离线 Chrome/Perfetto Trace 脱敏导出；复用既有审计档案 | 1–2 天 | M0 | 中低 | 安全投影、Trace 文件与专项测试 |
| **1B（C0 计价）** | cache write/attempt 账本，扩展既有 metric_envelope 的 coverage/quality | 1–2 天 | M0 | 中（计价/预算） | 统一计量与只读 calls 视图 |
| **1C（C0 前缀）** | 实际发送前缀断裂归因、窗口量纲统一、只读 context 视图 | 1–2 天 | M0；与 1B 共享计量契约 | 中低 | context 查询与真实前缀统计、现有 RSI 证据接线 |
| **切片 2（C1 + C2）** | Write-Through 分页固化、`rolling_tool_fold` A/B 开关、显式 Cache Write 门禁、原子 Epoch 压缩 | 2–4 天 | 切片 1；E1-A 冻结基准不可混测 | 中低 | `result_tools` / `context.py` / `context_pipeline.py` / `protocols/anthropic.py` 增强 + C01–C05 回归 |
| **切片 3（E1 裁决门禁）** | 冻结 10 题真实模型配对评测（12 试点 + 48 续跑），用切片 1 Trace 定位瓶颈并裁决减法 | 1–3 天 + 模型授权 | 切片 1（建议含 `loop.py` PR-1~3a） | 零代码侵入 | 脱敏 E1 账本、Perfetto 归因样本、Go/No-Go 裁决表 |
| **切片 4（有条件解锁）** | E3 轻量事件投影 + E4 主会话安全 Pause/Resume 与受控唤醒 + C3 只读 Micro-Fork | 1–2 周 | PR-3a/3b/3c 的对应边界 + 各机制独立裁决 | 中 | `ExecutionEvent` 投影、安全检查点 Pause、`authorized_continue`、0039 试点 |
| **切片 5（E5，远期）** | P1 独立前后台、P2 持久通知、P3 资源准入与交互优先 | 待各项证据裁决 | PR-3c、E3/E4 对应边界、1B/09、E1 | 中高 | 同一内核支持后台委派策略，默认 direct 不变 |

**实际顺序**：M0 → 1A/1B/1C（仅有客观观测与 CLI 两个增量视图）→ E1-A 冻结基准/授权后执行；切片 2 可在独立提交开发，但不得改变该基准 → E1-B 同一 SHA 单因素 A/B → 各机制裁决 → E3/E4/C3 分别立项。若尚未获得真实模型授权，继续合成/离线验证，不默认为 C3 或新自动唤醒开绿灯。

## 2. M0：基线止血（前置门禁）

在合入任何新切片前，先清零 `v0.35.0`（`18ab231`）遗留的 Linux CI 物理地址测试失败，避免新老回归混杂：

1. 复现 `tests/test_redaction_categories.py::test_actual_scanner_kinds_survive_live_telemetry_projection`：通用 `address: 123 Example Lane, Apt 4B` 不再命中物理地址。必须修复识别逻辑而非删除断言；显式物理地址与有邮政/街道/门牌语义的通用 label 应脱敏，IP address / MAC address / memory address 等技术字段不得被 PII 规则误伤。补正负例，保留 RFC1918/ULA 诊断 policy。确认 `uv run ruff check .`、`uv run pyright`、原生 CI 5/5 全绿。
2. 同步 `docs/current-status.md` 的基准 SHA 与测试计数。

## 3. 切片 1（P-TRACE-0 + C0）：离线 Trace 导出与缓存断裂观测（立即可做）

**目标**：不动主循环状态机，先把“能看清 5 分钟卡在哪、钱烧在哪、前缀在哪断”的剖析底座做出来，立刻服务后续 E1 评测。

### 3.1 P-TRACE-0：新建 `src/xsgent/app/audit/trace_export.py`

#### 输入与安全红线
- **唯一合法输入**：仅在 `scoped_export.py` 已授权、冻结选择与源指纹的内部快照上，由明确字段白名单生成 strict 安全投影，再交给纯 Trace 转换器；**禁止转换器接收未脱敏 raw JSONL、全文/transcript 或任意 args**。现有 `summary/traces.json` 是聚合结果，不保证有逐事件起止时间、真实 clock domain 或因果边；不能从聚合值伪造完整跨度。缺字段时输出 incomplete/unknown 和覆盖率，实际需要的新增打点另设 PR。导出前对内容、字段名、合成 ID、相对时间及低基数枚举做校验。
- **匿名化作用域**：导出包内生成独立的合成整型 `pid`（ExecutionGroup）与 `tid`（Main / Branch / BgJob 轨道），以及导出作用域内的匿名文件 ID；**严禁复用 `0047-RC` 的本机稳定短码或输出真实 PID、Session 标题、文件路径、模型 Endpoint、原始 Prompt/工具参数**。

#### Chrome Trace Event Format 规范（严格对齐 Perfetto）
- 轨道元数据：`"ph": "M", "name": "thread_name"`。
- 已闭合跨度（起止时间均可靠且 `dur >= 0`）：`"ph": "X"`，单位相对微秒（`ts`, `dur`），按单调时钟域归零；不同未同步时钟域（如远端 SSH / 跨进程）分立 `pid`，不强行拼接成同一时间轴。
- **未闭合 / 缺失 end 的跨度（崩溃、取消、超时）**：禁止输出伪造 `ph:"X"` 或未成对的 `B/E` 使可视器误将该跨度延伸到轨道末尾。只有真实开始时刻时用 `ph:"i", s:"t"` 显示“开始但未结算”并标记 `incomplete:true` 与已知 status；无可靠时间只计入 summary 缺失覆盖。不同 clock domain 分 lane 并显式相对起点，合成 pid **本身不是时钟同步**，不能算跨域 wall-time/关键路径；仅凭真实因果 ID 表示依赖。
- 明确记录的跨度类别：`llm.wait_slot`、`llm.wait_first_visible`、`llm.stream`、`tool.execute`、`approval.wait`、`ask.wait`、`branch.run`、`branch.join`、`compaction`、`bg.job`、`cancel.settle`。

#### 接入 `src/xsgent/app/audit/scoped_export.py`
1. 在 `ExportSelection`（L121）与 `_normalized_sections`（L437）新增显式可选 section `execution_trace`（**默认关闭**）。当前 `include_sections is None` 直接返回 `VALID_EXPORT_SECTIONS`，若仅扩充该常量反而会默认开启！必须分离既有默认集合与可选合法集合，并保持旧 API/CLI/UI 未提供 sections 的导出不变；同步 Web/CLI 选择枚举、协议和 JS 类型、strict 预览与 UI 复选框。不允许用户以 standard 档导出 Trace，明确提示所选 Trace 必须经过 strict 安全投影。
2. 在 `build_scoped_artifacts`（L944）中，仅当明确选择时生成以下文件；复用选择器、授权、输入指纹、进度、取消、原子档案提交，不为 converter 创建新原始会话读取入口。现有 `write_artifact: Callable[[str, bytes], None]` 不能保证大单文件有界内存，实际需给可选文件提供受控分块写入/文件路径入口或私有阶段临时文件，按流式 hash 校验与扫描后才纳入 ZIP；不要一次性构建巨大 JSON 列表。
   - `traces/execution_trace.chrome.json`（Chrome/Perfetto 兼容文件）；
   - `traces/trace_summary.json`（含 `clock_domains`、`span_count`、`incomplete_spans`、`cost_coverage`、`cache_coverage`、`prefix_break_counts`；实际 success/outcome 来自 E1 checker/既有验收事实，不根据 trace 自行推导）。
3. 复用现有 `ExportCancelledError`、阶段进度、临时文件原子提交与双层脱敏 canary 扫描（输出 JSON 全量 key/value 扫描，命中即中止并清理临时文件）。
4. 费用字段继续严格受 `include_cost` 开关控制；默认不导出具体金额，cost_coverage 为 omitted；显式选费用时未知价格单列 unpriced_tokens 与 unknown/partial，不计作零。

### 3.2 C0：补齐 `cache_write` 计量与 `rolling_tool_fold` 前缀断裂归因

源码已核对：`protocols/anthropic.py:finish` 将 `cache_creation_input_tokens` 并入总 `prompt_tokens`，未独立保留写入/TTL；`llm.py:TokenUsage` 已存在 read/coverage 区分，`ModelPrice`、`agent/cost.py:calculate_cost` 当前将 `prompt-cached` 统一按普通输入价计算。因而不能称写入全为 0，Anthropic 写入费用可能被低估；其他协议未报告即 unknown。旧 `rolling_compacted_tools` 是当前窗中压缩存量而非本轮实际 prefix break。补齐最小端到端链路：

| 涉及文件 | 具体改动 |
|---|---|
| `llm.py:TokenUsage/UsageSample`、protocol 流式 reducer 和适配器（首先 Anthropic） | 追加兼容字段 `cache_write_tokens: int \| None`（None=未观测，0=明确无写入），按实际 usage 保留 5m/1h 写入分量和 unknown remainder；同次调用可能混合 TTL，不能用单一 TTL 标签冒充全部。维持 prompt_tokens 的“包含 read/write 的总量”旧契约，新增互斥计费视图：普通输入=prompt−read−write（仅已知、合法、互斥的厂商语义），写入未知则价格不完整；不把一个字段默认 0。保留流式失败/取消 attempt 和旧 JSONL 缺字段兼容。 |
| `config.py:ModelPrice`、`agent/cost.py:calculate_cost`、`agent/magpie_prices.py`、`app/audit/economics.py` / 已有价格快照与 `SpendBudget` | 为可信路线增加可选 cache-write 分档单价，缺失单价/TTL 或写入观察不足标 unknown/partial；价格配置、价格快照、实时预算与审计用同一个计算事实源。旧厂商未收写入溢价且有证据时仍走原口径；不可把 unknown 误计 0、不可将写入同时并入普通输入和额外成本。按真实物理 attempt 唯一 ID 结算，含失败/重试与辅助调用；不父子重复累加，不把 5m/1h 比率硬编码给 OpenAI/DeepSeek 兼容网关。 |
| `agent/kernel/contracts.py`、`agent/kernel/context_pipeline.py`、实际协议适配发送前与最终成功 attempt | 追加前缀变更原因枚举/可并发原因集合：none / rolling_tool_fold / schema_change / model_or_route_change / security_or_privacy_epoch / manual_compact / unknown。只有与同兼容域上一成功发送请求比对、确认旧已发送位置变动才算 prefix break；滚动折叠 stock>0 不等同新增折叠。比较真实有效请求的受控段 fingerprint（包括 provider 参数/隐私变换/退避降级），不记录明文、已知秘密或跨 receiver 关联 ID，未拿到有效比较证据=unknown，不报 none。 |
| `agent/loop.py`、`app/audit/context_roi.py`、遥测投影与 Trace | 在现有 `llm/call` 关联 attempt/epoch 及原因、共同前缀观测和实际 cache read/write/coverage；分别计数新增折叠、历史变化与实际 cache miss，不能声称一切 miss 都由折叠造成；模型路由、TTL、服务端缓存容量也可能使稳定前缀未命中。 |

### 3.3 切片 1 验收测试

新建 `tests/test_execution_trace_export.py`，覆盖以下核心断言（全部使用合成数据，零付费模型调用）：

- **T01/T02**：串行与并行两分支 + 审批重叠泳道正确；并行耗时取区间并集，不重复累加。
- **T03/T04**：缺 end 的跨度使用有真实时间的 instant 标记或 summary incomplete/unknown，零伪造 dur，不输出残缺 B/E；不同时钟域显式区分，不能因为 pid 不同而声称已同步。
- **T05**：重试、缓存读写、辅助 compaction/router 与未知价格按 attempt 叶子独立对齐，无重复计费。
- **T06/T07**：物理路径、API Key、真实 Session ID、在线短码 canary 零泄露；大事件流式导出取消后无残留半成品。
- **C01/C02**：实际兼容且有效发送前缀可比较、纯追加才为 none；反复携带已经折叠的存量不重复计数；只有已发送旧消息发生折叠变化时记录 rolling_tool_fold；权限/privacy 规则变更强制新 epoch。未观测/未对齐 route 标 unknown。
- **T08（手工一次）**：将合成导出的 `execution_trace.chrome.json` 拖入本地打开的 `ui.perfetto.dev`（不点 Share），验证泳道、时长与未闭合标记可正常渲染。

### 3.4 LLM 原生诊断：收敛后的最小增量（合并进 1B / 1C）

独立 D0–D5 诊断路线取消。Linux 工具映射是排障心智模型而非待办清单；复用 `app/audit/` 中已有 `metrics.py:metric_envelope`、`economics.py`、`context_roi.py`、`events.py`、`tools_audit.py`、`root_cause.py`、`sensors.py`、`rsi.py`。保留现有 audit stats/compare/review/rsi/to-eval 与 Web 审计入口，不建立平行聚合器、账本、规则或监控服务。

| 主线场景 | 最小实现 | 验收 |
|---|---|---|
| **1B 指标口径** | 扩展已有 `metric_envelope`，兼容追加 unit/coverage/quality（complete/partial/unknown/not_applicable/omitted），分子、分母、basis、definition_version 延用；未知字段为 null，不伪造 0 | 2000 input 中仅 1000 已观测且命中 800：观测 80%、覆盖 50%、全量未知；旧 stats、Web 与新 DTO 同口径 |
| **1B calls（类 strace）** | 拟 `xsgent audit inspect calls --session ID --format json`；利用已授权冻结快照、已有 attempt/request/tool ID，分页记录请求结算、失败、缓存、费用及证据 ID；改动尽量放现有聚合器/CLI | 同 request 两次实际发送只计 2 次物理调用，失败已报 usage 不丢，未发包拒绝不计、重复/迟到事件不重复汇总；默认不输出参数/原文 |
| **1C context（类 free/vmstat）** | 拟 `xsgent audit inspect context --session ID --format json`；分开有效窗口、最近主线实测输入、下一输入估计、输出预留、组成估算、实际前缀断裂、cache 读/写覆盖 | 辅助摘要不覆盖主线当前水位；累计流量 counter、窗口 gauge、tok·step 驻留估算不可互相替代；同路由才比较前缀，unknown ≠ miss |
| **1A trace（类 perf）** | 不新建 inspect trace 导出路径；继续 §3.1 的 scoped export 可选 strict section，使用 Perfetto 本地打开 | 同域真实跨度、并行区间并集、跨域不伪造关键路径、取消无半成品、默认无费用/敏感字段 |
| **现有 RSI/故障审计** | 1B/1C 仅修正已有规则证据与分母（正常折叠不计丢弃、计价覆盖、真实 attempt 与重复读取）；无独立 findings 命令、D-* 规则族或强制阈值 | 旧审计样本对照、分析类 not_applicable、同版本验收证据，未知时不输出确定因果。真实 E1 后再决定行为阈值 |

统一约束：查询只读、零激活、默认零额外 LLM 请求，不能打开尚未加载的 Agent、BranchEngine、远程连接或工具进程。仍由 `SessionStore` 的授权快照读取；历史缺时间/用量/ID 时降级到已知范围及覆盖，无权拒绝。CLI 不提供 `--watch` 或跨进程新 IPC；Web 如需实时仅消费现有已活跃状态及 WebSocket，未实现/不可见明确显示 unknown/stale，严禁为了查询启动会话。前端以现有审计页、工具面板的小型增量视图呈现，不重做分区。

指标的统计聚合必须保留实际权威结算语义；无价格/未观测 cache write 的调用按实际覆盖单列。涉及上下文隐私、计价、权限的正确性问题先修，不等待 E1；涉及新策略触发/启用的阈值仅记录候选，必须由 E1 证明收益。采用 [OpenTelemetry GenAI 语义规范](https://github.com/open-telemetry/semantic-conventions-genai) 的兼容概念，暂不加依赖或上传。

最小回归矩阵：覆盖率未知与零、实际物理 attempt/重试/replay 去重、主线/辅助 gauge 隔离、前缀增量、历史缺字段、并行 wall 与 sum、只读零激活、严格脱敏和取消恢复、同一快照 CLI/Web 口径。先扩展既有 audit/cost/trace 测试；仅需新增的入口或契约再增小型测试文件。合成 100k 事件测 CPU/IO/峰值内存；不得逐 token 写日志，不把诊断器增加的开销藏在模型费用之外。

## 4. 切片 2（C1 + C2）：缓存友好上下文布局与可控 Epoch 压缩

**目标**：在不牺牲安全和正确性的前提下，把 KV Cache 复用从“碰运气”固化成可开关、可 A/B 验证的内核机制。

### 4.1 C1：Write-Through 分页 + `rolling_tool_fold` A/B 开关 + 显式 Cache Write 门禁

1. **Write-Through 证据留底（`src/xsgent/agent/result_tools.py` & `agent/kernel/tool_runtime.py`）**：
   - 超预算工具输出在进入会话历史前，一次性调用 `save_spill` / `spill_output` 落盘，放进上下文的从头到尾都是固定结构的有界 Handle（保留退出码、受影响路径、验证关键行、`out-N` 引用与总行数）；
   - `result_read` / `result_search` 的回读结果本身也受单次返回上限约束，防止缺页回读反向撑爆窗口；
   - 留底失败时显式降级并标注不可回读，绝不虚报 `out-N` 可用。
2. **`rolling_tool_fold` 策略开关（`src/xsgent/config.py` & `src/xsgent/agent/context.py`）**：
   - 新增可选实验配置 `rolling_tool_fold_mode: Literal["legacy", "epoch_only"] = "legacy"`（默认不变；策略进入请求配置快照并记录在遥测中，不能在同轮悄悄切换）；
   - 在 `epoch_only` 模式下，`build_request_messages` 不再以常规滚动窗口反复修改已发送的较早工具输出，正常 epoch 尽量保持只追加；保留必要预算/安全/权限/模型限制前的强制改变。hard limit 及 tool-call/result 配对是硬门禁，不能为了 append-only 发超窗或旧敏感内容，把必须重建的请求视图明确记为新 epoch。
3. **显式 Cache Write 门禁（`src/xsgent/protocols/anthropic.py` 等支持显式断点的适配层）**：
   - 先 shadow 记录假定写入成本与成功 cache read、命中 coverage、剩余重复请求的置信度，不改变既有默认行为；仅对经验证支持的 provider/model opt-in 比较不同 cache-write 策略。满足厂商最小前缀且预期净成本为正才建议显式写入；xsgent run 不等于只有一轮 LLM 请求，不能仅凭 CLI 命令名或断言剩余轮次来跳过。厂商写/读价格及 TTL 从实际配置/响应采集，不跨厂商套用溢价，不为保热缓存额外发请求；
   - 断点布局保持在对应实际支持的厂商上限：Anthropic adapter 候选以 tools+system 的稳定边界及最近合法完整消息边界组织，考虑已有 cache_control、块查找限制、tool 结果配对、thinking 保留和 effort 更新；禁止擅自改动现有 provider 协议或通用 ToolRegistry，不支持则保守保留既有行为。具体能力和价格以官方相应模型文档及真实响应为准。

### 4.2 C2：事务化 Epoch Compaction

在 `src/xsgent/agent/kernel/context_pipeline.py` 与 `src/xsgent/agent/compaction.py` 固化 Epoch 切换契约：

- **强制新 Epoch（安全绝对优先于缓存）**：权限收紧/撤销、`0047-RC` 脱敏规则或已知密钥集合变更、工具 Schema 变化、模型/路由切换、或逼近窗口硬上限时，强制切换新 Epoch；旧敏感内容绝不借“保缓存”继续外发。
- **原子提交与失败回退**：复用当前 Session/ContextPipeline 事实源及现有回合/写者版本，先冻结可核验的 source fingerprint/revision（不要臆造当前存在的 session_revision 字段，也不创建第二套持久化账本），校验所有工具消息配对、关键事实/ref、权限快照和输出预留。在提交点检查当前 revision/策略未变；取消、失败、并发变更时丢弃草稿。若旧视图已不满足安全/硬窗口，保留本地历史但不得继续用旧视图外发；必须重新安全装配或明确停下。

### 4.3 切片 2 验收测试

- 新增 `tests/test_cache_epoch_and_paging.py`：覆盖 C01–C05、C07（8 轮纯追加前缀稳定、安全规则变更强制新 Epoch、长日志写入即留底与有界回读、压缩中断回退原视图、Anthropic 单轮短任务不盲目打高溢价写断点）。
- 在离线/合成夹具上比对两模式的合法工具配对、安全/权限、终态、可回读证据与预算不变量；允许预期上下文内容/成本变化，不能宣称两个策略的所有文本轨迹或真实模型行为必定 100% 一致。

## 5. 切片 3（E1 真实模型裁决门禁）：用数据决定下一步

在推进任何新状态机或 Micro-Fork 前，先按 `0048` §4 执行真实模型评测，并用切片 1 的 Trace 导出做归因：

1. **环境预检与授权**：确保被测机器具备 cmake/C++ 工具链，按 0048 固定 TASKS 与 PILOT、seed、策略/模型/路线和价表，10 题 strict-dry-run 10/10 全绿；费用与 Token 上限、试点停机阈值需用户另行授权，不自动执行耗费请求。
2. **第一组 E1-A（12 试点 + 48 续跑）**：single vs swarm_verified，切片 1 可信遥测与同一冻结 SHA（优先在切片 2 实验开关尚未切默认前）；固定主力模型、同预算、独立 repo/任务验收、配对顺序、覆盖率。E1 是同一 Harness 内受提示约束的策略对照，不等于严格禁用分支的极简单 Agent 或全部机制消融（另见 0048 E2）。不得把 fake 60 runs 称为真实。
3. **第二组 E1-B（复用切片 2 开关，独立授权预算）**：待默认 legacy 的切片 2 验收后，同一冻结 SHA、固定模型、明确预注册的 10 题或 5 道长上下文子集，配对 legacy vs epoch_only。只改变一个策略；E1-A 的 swarm/single 实测不能归因于该开关。按 checker 的真实 success 标签与唯一 attempt 计价账本计算 cost_per_successful_task，Trace 关联 cache read/write、prefix break、time 和缺失覆盖；trace 本身不定义 success。未知价格/无成功样本或样本不足不给虚假的单成功任务费用。
4. **Go / No-Go 裁决门槛**：
   - 候选阈值：若预注册样本对照显示通过率不降低、合理价格覆盖、无安全/证据损失且每成功任务总费用下降 ≥10%，才有资格进入灰度/default 的独立审批；小样本不确定区间、模型差异、冷/热顺序偏差、失败成本必须列出。不得一轮小样本通过便清除兼容开关；确认跨任务、长上下文和平台收益后才另行淘汰。负收益则默认继续 legacy，不叠加无用策略。
   - 若真实 E1 证明分支策略净收益或留下明确长运行瓶颈，才立项对应改动。E3/E4（真实状态/取消/恢复已证实的工程问题）与 C3（独立只读提炼的 ROI）独立裁决，不能用 swarm 获益替代它们自身证据；安全缺陷照常修，但新增编排/付费自动唤醒默认冻结。

## 6. 切片 4（有条件解锁）：E3 轻量事件投影 + E4 安全 Pause/Wake + C3 Micro-Fork

**按各机制独立裁决后立项，拆成三个独立子 PR。真实 direct 隔离 PR-3a/3b 先验收，PR-3c 状态拥有权收敛后接 E3/E4，不把普通 Session 的可选编排负担提前引回。C3 不以多 Agent 改造为硬依赖，但必须具备独立的 0039 实测证据：**

### 6.1 PR-4A（E3）：轻量事件投影与压扁的状态枚举

- **压扁投影状态轴（防组合爆炸）**：wait_reason 的展示层映射为 llm/tool/human/child/external/none 六类，wait_detail 仍保留 typed/有限原因 llm_slot vs llm_stream、approval vs ask、join vs dependency 等。不把六类直接当成所有运行决策的依据；原拥有者依据真实谓词与权限处理，不能把未取得 approval 的 human waiting 当成普通 ask 完成。执行状态、等待原因、控制请求、结果/结算分离。
- **不新建中央 EventMux**：只有确需跨执行统一语义时才在 agent/kernel/contracts.py 增加窄不可变 ExecutionEvent 投影，复用 InboxEnvelope、BranchEngine._notify、_drain_new_interjections 和 app/inbox.py（通过 L1 协议由 L3 注入）。先记录 owner 的业务事实，必须跨重启的 durable ID 先保证可恢复再通知，claim/ACK/generation/operation-id 防重复；等待谓词重新检查防 lost wakeup；通知不等于授权新 LLM；不新建第二份账本。

### 6.2 PR-4B（E4）：主会话显式安全 Pause/Resume 与受控唤醒

- **显式 `PAUSE_REQUESTED → PARKED`**：主循环仅在安全检查点（模型请求闭合 + 工具调用配对完整 + 所需写入已安全提交/回滚、没有未知外部副作用）进入可恢复的 `PARKED`。若写者或副作用仍待结算则进入明确 blocked/pending_settlement 状态，继续处理必要回执，不标记可恢复、不得自动重跑命令；流式生成中收到 Pause 默认等当前流结束（用户选立即停流则走既有 Cancel/结算，不伪造远端冻结）。明确与 `freeze.py` 进程树冰冻解耦。
- **受控唤醒策略**：默认 notify_only（空闲主会话收到子/后台完成只记事实，零模型调用）；已有活跃任务 resume_waiting 依真实依赖谓词，不计作新任务授权。authorized_continue 必须显式 opt-in，绑定任务 ID、租约/当前 generation、权限/隐私、剩余预算、最长窗口、最大次数与同一终态单次触发；撤回/取消/暂停/到期停止新模型调用。不为所有历史 Session 建常驻协程。

### 6.3 PR-4C（C3）：`0039` 只读同步 Micro-Fork 试点

- 严格遵照 0039（同接收域/模型兼容路由、实际成功 attempt 冻结前缀、完整 A 与只读工具结果 R、合法工具配对、提炼无工具执行、ref 权限及 L1 保护）；先同一同步只读场景 A/B：有界原文 vs 独立 digest vs cache-aware，额外 Qf 请求与 Q1 后续节省共同计价，只有质量和总成本数据证明正收益才进入试点。跨模型/缩权/未知有效前缀/过期或隐私变化时降级；不为命中缓存扩大任何权限。

### 6.4 E5 远期候选：三个原语的落地顺序（非本期实施授权）

以[内核设计 v1.2 §8](event-driven-execution-kernel-PLAN.md)为唯一详细契约。机制可独立产生工程价值，不因 Super Agent 概念就立刻扩张多 Agent。当前只设计，不增加生产调度/自动付费唤醒。

| 递进切片 | 具体改动与既有所有者 | 验收/准入 |
|---|---|---|
| E5-0 | 给现有 Session/Round/Branch、InboxStore、IPC 和预算 owner 列出身份/状态/回执映射；只补缺失字段，保持 direct lazy imports，避免新 task 数据库 | PR-3c 与 E3；P0 黄金轨迹，状态唯一 |
| E5-1（P2） | 单个已有后台退出或分支终态事实→可恢复投递→notify_only；扩展现有信封及 L3 持久 owner，读历史零激活；再接 resume_waiting，授权续跑随 E4 独立验收 | P2-01～03；故障窗口、去重、已发送未知不重跑 |
| E5-2（P1） | 明确 task 与 run identity；基于 SessionStore/SessionLease、BranchEngine、现有 app/turns 开一条独立授权的后台只读执行路径，前台切话题不污染它；同一历史单写者；无真实并发资格时仍排队 | P1-01～03；有正需求与原生回归；不直接 detach 活跃 LLM 流 |
| E5-3（P3） | 1B + 09 接线：实际 attempt 与可信 Token/USD 上界、发送意图持久化/对账、请求隔离；证明后在实际 N≥2 的可用容量内试验交互保留槽，N=1/无可信额度时仅下一合法槽优先 | P3-01～03；并行须经过独立授权、预算及真实评测；不能宣称旧串行就是严格硬上限 |
| E5-4 | 合法后台任务 + 前台交互 + 可靠通知的组合测试；才允许编排层以现有工具/应用服务选择强/轻模型与后台任务 | 同一授权、相同任务下实际通过率、p50/p95 交互 TTFT、背景吞吐、总费用与覆盖率对比；不造第二套 orchestrator runtime |

只读查询、取消、审批等确定性动作随时可处理，不需要模型槽；需 LLM 的聊天有条件才会即时响应。E5-1/2 离线测试不必等实际付费并发，E5-3 默认仍冻结，直到 1B 与安全门禁符合。所有自动续跑都保持显式 task/grant/deadline/预算。失败回退时关闭候选派发，先结算在途任务、保留已有持久记录，再恢复旧直接策略；不能丢弃未交付的已完成结果或未知收费 attempt。P1–P3 详细验收见基础设计 §8.6；无新 LLM 常驻工具、CLI watch 或 UI 大工程。

## 7. 全流程验收命令与回滚纪律

每个切片合入前必须执行适用的已有与该切片正式新增测试并全绿（尚未实施的测试文件不能在 M0/前置 PR 假装存在或新增 skip）：

```bash
# 1. 静态检查与零错误类型门禁
uv run ruff check .
uv run pyright

# 2. 架构分层与内核契约红线
uv run pytest -q tests/test_layering.py tests/test_kernel_contracts.py tests/test_architecture_contracts.py

# 3. 切片 1 专项（P-TRACE-0 + C0）
uv run pytest -q \
  tests/test_execution_trace_export.py \
  tests/test_branch_trace.py tests/test_lifecycle_traces.py tests/test_lro_trace_coverage.py \
  tests/test_strict_sharing_canaries.py

# 4. 切片 2 专项（C1 + C2）
uv run pytest -q \
  tests/test_cache_epoch_and_paging.py \
  tests/test_38_state_ownership.py tests/test_38_a2_round_settlement.py

# 5. 切片 4 专项（解锁后启用）
uv run pytest -q \
  tests/test_execution_event_contract.py tests/test_execution_wake_and_pause.py \
  tests/test_branch_engine.py tests/test_branch_recovery_and_settlement.py \
  tests/test_lro_ipc.py tests/test_lro_cross_thread_cancellation.py
```

**回滚纪律**：切片 1 新增可选导出、计量与 additive 遥测，价格/预算语义变更也需单独验收，不能将所有变更都称为“只读”。切片 2 的缓存行为默认为既有 legacy，实验开关按路由隔离；任何安全回归、协议、计价与恢复缺陷立即停止新切片。普通小提交可 git revert；已生成档案/新 JSONL 字段/不可逆工具副作用不随 git revert 消失，须另外验证旧版读取新字段、现有数据、升级/回滚及待结算恢复。未验证时不能承诺无损回滚。


## 8. 审定补充：实施先后、测量与来源

- **M0 物理地址补丁已于 v0.36.0 本地合入并加固**；须核对对应正式 CI 5/5 后才视为验收，未发布 Release。
- **工程红利先单独兑现**：切片 1 建议拆成 1A 严格 Trace 投影（纯转换及档案入口）、1B 端到端缓存 write 计量/metric_envelope/calls、1C 有效前缀归因/context 三个可独立合入小片。先沿既有审计数据观测，只有实测缺口才补打点。当前导出汇总数据不保证每条真实跨度的起止；若未观测，请明确 unknown 而不是合成测量。补 T09 采集开关的 CPU/IO/体积及丢弃覆盖率，禁止按每个 token 写日志。
- 切片 2 增补 C08/C09/C10 预算并发、进展与 TTL 项仅观察/候选；不另建 OOM/TTL 调度器。内核先停止新请求与结算，而不是把已耗费 token 当成可以回收。cache TTL 的热度仅同等合法就绪候选的次级取舍，未知 TTL 不推算硬截止；技术进展不以文件写入数称量。
- 对理论的解释与实施取舍详见总体设计 §0（F1–F11）、§9、§13–14；实际模型预算的唯一准入路线为 0048。所有新增测试文件是待实现，不把未存在路径当作当前完成测试。供应商能力、实际缓存价格/TTL、Trace 格式与存储策略必须在具体版本和路线复核。
- 官方规格： [Perfetto Chrome JSON 支持](https://perfetto.dev/docs/getting-started/other-formats)、[Perfetto 本地查看与分享边界](https://perfetto.dev/docs/getting-started/system-tracing)、[OpenAI Prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)、[Claude prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)、[DeepSeek Context Caching](https://api-docs.deepseek.com/guides/kv_cache/)。不自动上传真实 trace，不使用公开分享入口发送用户数据。


## 9. 长期候选登记表（保留思想，不列入当前实施任务）

下表记录从 Linux 系统诊断发散出的长期方向。未获得实际需求和可比较证据前，不新增入口、状态机、工具 Schema 或付费调用；禁止把候选表等同于下一阶段承诺。

| 候选 | 核心价值 | 已有可复用基础 | 解锁条件 |
|---|---|---|---|
| top/overview、ps/pstree | 实时运行状态、等待原因、父子树、待结算 | WebHub、RunTrace、Session/Branch owner | 用户反复无法定位当前阻塞，复用 Web；不新建 CLI watch |
| io/iostat | 模型 TTFT/流时延、工具 wall/sum 与读放大 | TurnAccumulator、calls、既有 stats | 现有 calls/stats 不足以回答的高频 IO 问题 |
| storage/df/du | 会话和原文档案容量、磁盘与归档健康 | SessionStore、archive_store、temp_lease | 实际容量失控或导出磁盘问题；按需扫描、安全清理 |
| resources/lsof | 工作树、租约、后台作业与外部连接持有 | WorktreeStore、JobManager、LRO | 已复现资源泄漏/待结算异常；只读 owner 投影 |
| history/sar | 每日费用、路由质量、模型退化的长期趋势 | audit stats/compare/cohort | 现有 cohort 无法解决且有积累的同口径数据 |
| snapshot/“/proc” | 统一版本化只读机器状态 | 现有 DTO 与 Web/CLI | 有多消费者确实要求稳定快照；不创建虚拟文件系统 |
| 高级 perf 可视化 | 关键路径、费用火焰图、工具/文件热力图 | P-TRACE-0 与现有 audit 页面 | 用户反复使用 Perfetto 后确认内嵌价值；无真实因果/时钟证据时只显示覆盖 |
| 结构化诊断→回归 | 将真实失败最小化为合成测试、对应回归 issue | RSI、audit to-eval、failure samples | 沉淀已有样本优先；自动生成/评估需人工质量审核，禁止默认 LLM 付费 |
| OTel/OTLP 可选兼容 | 复用行业 trace、metric 语义，与用户现有工具互通 | 现有安全 trace 投影 | 明确使用者和目标、固定规范版本、显式 opt-in；默认不联网，内容默认不采集 |
| cache/预算观察→可控策略 | 缓存热度、长任务止损、真实进展、成本 per success | C0、SpendBudget、E1 | 独立质量/成本对照与误触发测试；不以文件写入数衡量调查进展，不发 keep-warm 请求 |
| E3/E4/C3 | 可选生命周期事件投影、安全暂停/授权唤醒、Micro-Fork | §6 及 0039 | 分别按已有准入门禁；不得新增中心 EventMux 或重启未知副作用 |
| E5 P1/P2/P3 | 独立任务执行、可靠反向通知、交互优先与可信并发预算 | §6.4 及内核设计 §8 | 按切片证据开放；仅设计，生产并发未启用，不另造 Super Agent 内核 |

参考研究已核对原始摘要可访问：[The Physical Cost of Context](https://arxiv.org/abs/2610.34763)、[Residency Is Not Enough](https://arxiv.org/abs/2612.11419)。前者说明短 prompt 可能因破坏可复用前缀反而增加资源消耗，后者区分历史改写与缓存驱逐；论文报告并不等同于本仓实测收益。行业已有 [OpenHands metrics](https://docs.openhands.dev/sdk/guides/metrics)、[OpenAI Agents tracing](https://developers.openai.com/api/docs/guides/agents-api/tracing)、[LangSmith Engine](https://docs.langchain.com/langsmith/engine) 等可借鉴能力。本项目不声称首创，优先保证本地可复核、低侵入、与任务成功质量关联。


### 并发预算 Reserve/Reconcile 候选 09（受限原语已实现 / 真实并发接线冻结）

2026-12-31 收到的 09 补丁提出在途费用/Token 预留、释放及真实对账。方向符合 LLM 资源管理，但原始实现未合入；v0.36.1 仅采用以下安全收敛，保留当前实际消费的串行护栏：

- 它以字符数/3 和固定 1024 输出 Token（测试设置 100）估算“最坏上限”，未绑定实际 provider 请求的输出 cap、重试/回退物理 attempt、缓存写计价和实际路由。隔离 fake 流实测：四个请求同时通过 $0.001 预算，真实合成对账 $0.0044，峰值并发 4，reserved 归零并不代表预算安全。无真实模型/真实费用发生。
- 现有串行准入本身是事后熔断而非绝对账单上限（第一请求可能超出阈值）；在缺可信上限时必须保留串行护栏，不能把单请求的潜在超额扩大为多请求超额。
- Router 预留后、进入 finally 之前调用 _resolve_llm，工厂异常可能漏释放；以 int/float 数值释放非唯一 reservation，重复回执可能误释放其他在途请求。仅保护 router 也不能宣称覆盖所有 Branch worker 的全局 Token 预算；失败/取消或部分 usage 可能有未知真实消费。
- 同一 LLM 客户端复用时存在 last_attempts/last_request_id、协议缓存/隐私绑定共享的可变字段，解除串行前须先验证实际每请求隔离。一次请求未知后，不得让已经预留但尚未发包的其他请求绕过 fail-closed 检查。

解锁前置：1B 的可信物理 attempt 计价账本、实际可证明的 provider/路由输出限制、有限重试预算、唯一 reservation ID 的幂等结算、取消前/后发包区别、同客户端并发隔离、跨分支预算所有权，且保持无可信估计时的旧串行退路；所有真实支出先入账再决定是否发下一个请求。验证四请求同时超预算负例（已扩充现有 `test_budget_is_shared_between_real_model_clients`）、工厂失败释放、重复/迟到 reconcile、未发包取消不产生未知费用、有发包无 usage 立即关闭后续授权，并在合成测试和真实 E1 授权下分别评测。不能仅凭请求并发时长或 reserved=0 宣称安全。

**v0.36.1 执行记录：** 已补可信上界的费用 reservation/mark_sent/settle、唯一身份与取消安全释放，等待事件同步唤醒，真实不明使用量 fail-closed，旧串行 admission 与预留不可互相越过。Token 外部请求同样支持独立预留与对账；有活跃发送的持久状态先写未知标记，写失败禁止发送，崩溃恢复时不能自动认为消费为零。没有在正常模型请求或 SignalRouter 的候选估算路径启用这套并发能力；不改变默认预算行为。通过合成与既有预算/分支/提问专项 131 通过、终版预留与现有四路串行回归 14/14、修改范围 Pyright 零错误。真实接线仍依上面 C0 门禁，缺乏可信上界时不得靠任意 tokenizer 估算启用。

### v0.37.0 Slice 1 首批集成记录（2026-12-31）

四补丁集成后修订费用未知/预算结算、未命中与普通输入量纲、TTL 价格、增量统计、局部前缀候选去重、Trace 枚举白名单/时间域/匿名 ID、CLI/Web 显式 opt-in 与诊断覆盖率。首批可实际使用，不能宣称全部 1A/B/C 已闭环。后续精确物理 attempt 计价与安全发送上界、有效 wire 前缀证据、超大 Trace 流式写和独立 Perfetto 查看器验收仍需完成。现有 serial_admission 不变；未经 E1 与实际 provider/预算安全门禁，不开启真实并发、自动唤醒或默认缓存策略变更。具体验证状态见 [current-status](../current-status.md)。
