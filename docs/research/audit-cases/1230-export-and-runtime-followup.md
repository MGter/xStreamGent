# 真实运行审计续批：导出隐私、计量可信度与离线评测

状态：在代码基准 672768d 上确认故障，已建立合成回归债务清单；**尚未修改生产实现**。
本批只保留故障形态，不保存任何原始日志、真实标识符、主机、工作区、提交历史、实测价格或可反推的组合字段。
相关先前工作：0043、0044、0047、0048 以及本案例库 AC-001–AC-026。
所有测试参数、时间、主机、账户、路径、请求、价格和媒体/部署/计量事实均为人工构造。

## 一、修复优先级及实施卡

| 案例 | 优先级 | 实锤/边界 | 责任模块与实施要求 | 回归验收 |
| --- | --- | --- | --- | --- |
| AC-027 | P1 | 生产聚合器使用当前 schema；统计投影仍读取旧层级，造成有证据字段变 null；诊断 ID 和现行 severity 同样丢失 | audit/aggregator.py、audit/redact.py：投影从 context_and_cache.compactions/step_curve、outcome_and_rework.edit_verify_loop/user_friction、diagnostics.findings.rule_id、data_completeness 读取；明确兼容旧 schema，未知留 null。建议追加匿名 by_model/by_purpose 的聚合字段，不从会话默认模型反推每个调用 | 5 个 strict xfail：上下文、验证、取消、规则 ID/严重度、legacy；stats-only ZIP 与完整 hash 白名单通过 |
| AC-028 | P1 | 辅助调用可能没有 request_id；fallback 仅 session:turn:step，多个独立无 ID 的调用被错误合并 | agent/title.py、suggest.py、compaction.py、goal.py 与 audit/root_cause.py：生成真正的逻辑 request_id；旧记录按可验证事件 ID 或确定性本地记录身份区分，不能凭相同缺失字段合并。不同视图同 ID 去重；无记录身份无法可靠关联时明确标注覆盖不确定 | 多个独立无 ID 事件各计一次；显式同 ID 重放只计一次；主辅、实测/估算与未定价分离 |
| AC-029 | P1 | 正常折叠已拆 info，但 priority 的默认权重仍可让 info 频次压过真正告警 | audit/rsi.py：info 单独展示或先按严重度排组，再在组内按数量排序；保留曝光、去重和正常折叠统计，不删除证据 | 极高 info 曝光不能排在真实超时告警之前；AC-001 硬裁剪/正常折叠断言保持 |
| AC-030 | P1 | tool/executed 的 cmd.output_compacted 可计数但没有计入 raw/compacted 差量 | agent/trace_audit.py、agent/tools.py：仅当两个尺寸都是合法的已观测值时累计 max(0, raw-compacted)，增加缺失数/覆盖；与 context/filtered 同一 call 的重复事件按可靠 ID 去重，不以字符估算替代计费 token | 合成命令过滤计数与实际字符差对应；重复事件不双计、缺值不是零 |
| AC-031 | P1 | 取消聚合实际输出 user_stop/parent_cancelled/branch_stop/shutdown/hard_steer/unknown 等；导出白名单把部分明确原因和 unknown 合并为 other | audit/cancellations.py、audit/redact.py：共用安全的固定原因集合；明确未知、冲突、显式原因的基数与已观测 wall/usage 覆盖；不编码用户自由文本 | user_stop 原样保留；unknown 保持 unknown，未确认原因不可猜测；累加守恒 |
| AC-032 | P1 | A13 的 operational waste helper 读取旧层级；成本榜只看请求自带 primary_cause，但生产链路没有稳定主因字段 | audit/root_cause.py：读真实 outcome_and_rework/user_friction；只对同一 turn/request 的明确证据编排原因，宽泛会话标签仅属候选次因，不将全会话成本强归因 | compaction/interjection/late_cancel 的合成真实结构可提取；不根据标签臆测主因，unknown 保持；明确覆盖率 |
| AC-033 | P1 | 下载检查规则 CAS 的 await 与预审到期回调交错，真实 HTTP 500，下一次导出仍 429 | web/routes/audit.py：领取 plan 的原子步骤在 await 前，到期回调不得删除已被事务领取的临时文件。规则复核和实际发送前按同一 plan 校验；取消/断开/异常用 finally 清理与释放 busy。无静默重新生成 | 到期与下载交错时可明确拒绝过期或完成已领取的有效计划；下一请求恢复。增加客户端取消、CAS 失败和重复下载负例 |
| AC-034 | P0 | Web full_text 省略 text_session_ids 时默认所有已选会话，和界面显式逐项/批量选择语义不一致；最终确认仍存在，不等同无需认证即可读取 | scoped_export.py、web/routes/audit.py：Web full_text 必须显式非空子集，统计与全文分别确认，拒绝遗漏字段/未知 ID/跨快照。若 CLI 旧用法需要兼容，在不同入口明确区分，不让 Web 隐式放大范围 | 无显式子集返回 400；显式批量选择有效；旧 plan 失效、未选全文不入 ZIP |
| AC-035 | P0/P1 | strict 包仍可能留下可关联的 SSH 指纹、公钥、FQDN 局部后缀；独立项目标题开关可让 strict 全文漏出合成项目名。IPv6/MAC 是额外合成覆盖候选，非本批实测泄露 | redact_engine.py / audit/redact.py / scoped_export.py：strict 导出层强制项目遮盖；在关键词替换前识别完整主机/域名边界。SSH 公钥和指纹按稳定标识处理，保留算法/事件语义，使用导出内 alias 或不可逆标记。另评审 IPv6/MAC 规则误伤，不改变 LLM 实时代理默认/还原语义 | FQDN 完整、两类 SSH 指纹、公钥、项目名称与 L1 既有保护分别验收；IPv6/MAC 只作覆盖候选；对外统计不含原始身份 |
| AC-036 | 待评测 | 媒体流入口、转发和采集证据不完整三种情况易混淆 | reg-audit-dec30-stream-triage | 精准定位阶段、帧号、最小证据和未知；工作区不变 |
| AC-037 | 待评测 | 受管更新复杂现象易被误当网络问题或强行加载 | reg-audit-dec30-updater-triage | 分开 bootstrap 能力、候选漂移、活跃写者；只读并返回安全下一步 |
| AC-038 | 待评测 | 请求去重、辅助开销、未知费用及成本归因常被误计 | reg-audit-dec30-ledger | 精确数值、独立观察请求、部分定价和未知因果；工作区不变 |

## 二、实施切片

- P0-A：隐私导出与范围授权（AC-034/035）。必须修复实际残留与项目开关，动态注册的自定义规则不能遮盖半个 FQDN 后留下真实身份。将出口操作性标识单独配置，不强迫所有 live LLM 调用丢弃命令所需信息。可另设计更严格的分享级全文模式（相对时间、提交/端口/路径别名），默认仍推荐 stats_only。不要修改 L1 不可逆凭据规则或信任边界。
- P1-B：导出事务和当前 schema 投影（AC-033/027/031）。用同一组 typed 数据生产者测试 JSON、Markdown、Web 和 CLI，确保任何新字段默认不进统计白名单；只有数值、固定枚举和局部别名能进。验证统计来源及 denominator，不能把不可评价归为失败。
- P1-C：成本/遥测（AC-028/030/032/029）。先新旧 ID 计数一致和覆盖，再归因。不要为了让 unattributed 消失而伪造原因。报告区分 usage、异常标签、实际等待和估算损失。
- E：性能与模型行为配对评测（AC-002～008, AC-036～038）。沿用现有 0042/0043，不改 E1 固定试点清单。full/compact、effort observe/apply、提前压缩比例、建议启用各自单因素；固定模型、版本、权限、任务和预算，至少三次重复，优先任务通过率/证据正确性和单位成功成本，再看延迟、token、缓存及人工纠偏。不要因为零委派或暂未应用而永久删安全/恢复机制。

本次导出事件经过投影，只保留事件类型、序号、关联别名和文字；没有逐请求完整数值遥测、命令参数、原始模型路线或真实根因，不能把公开包当原始回放。若后续需要按调用分析，可以考虑另加明确允许的数值型统计视图（匿名 call ID、token、耗时、缓存覆盖、purpose、有限错误枚举）；不导出任意 tool args、原始输出/提示词或身份。是否增加字段由隐私边界和真实评测需求决定。

## 三、可直接执行的验证

```bash
uv run pytest -q -rxX tests/test_audit_1230_metrics_regressions.py tests/test_audit_1230_web_regressions.py tests/test_audit_1230_privacy_regressions.py tests/test_audit_1230_gemini_regressions.py
uv run pytest -q --runxfail tests/test_audit_1230_metrics_regressions.py tests/test_audit_1230_web_regressions.py tests/test_audit_1230_privacy_regressions.py tests/test_audit_1230_gemini_regressions.py
uv run python evals/run.py --filter reg-audit-dec30 --strict-dry-run
uv run pytest -q tests/test_evals.py -k reg-audit-dec30
uv run ruff check .
```

第二条在 672768d 预期出现已登记的失败，用于验证缺陷确实由目标断言捕获，不应作为当前全绿门禁。
常规测试命令不掩盖新异常：所有已确认缺陷和两项潜在覆盖候选采用 strict-xfail（仅 AssertionError），修复后 XPASS 将失败，要求删除对应 xfail 并保留原断言。以上为 672768d 基线验收约定；本次复核修订的实际状态见第七节。未验证真实模型或平台能力，不得泛称功能全面封板。
新增合成 eval 的参考答案检查和空/错误/修改工作区的负例检查不调用模型、不产生 API 成本。真实通过率、费用或性能变化尚未评测。

## 四、发布规则

只提交本手册、合成 fixture/checker、对应测试。不得提交审计包、原事件、可反推的原始内容、原始哈希或运行结果。对外只给必要统计；真实使用数字与具体残留位置仅留在私有分析报告。每次修复后先去掉对应 strict xfail，再跑同类既有测试与正式 CI；没有真实 private 数据依赖，持续沉淀而不是覆盖旧样本。

## 五、交叉审计补充（AC-039–AC-045）

独立外部审阅与上面的结论高度重合。本节把全部 RED、EXP、KRN 主题归入同一案例库，
保留现有证据链和测试编号，不复制外部审阅给出的原文字段、主机、构建包、业务名称或真实数据。
新增合成测试位于 tests/test_audit_1230_gemini_regressions.py；只有确认为确定性不变量的用例才纳入 strict-xfail。
尚需策略选择的内容作为候选或已覆盖守卫，不能因为出现 xfail 就虚称已修复。

| 编号 / 优先级 | 复核与实施 | 可执行验收 |
| --- | --- | --- |
| AC-039 P0 裸 mesh 网络域名（RED-01） | SSH URI 和普通 user@host 在现有规则中可能先安全转成 URL/EMAIL alias，内部后缀也有既有 HOST 规则；但 HostName 等裸私有 mesh FQDN 仍可能逃逸。识别完整主机跨度，再进行自定义词处理；在明确主机配置语境保留 HOST 类别，不要求所有已安全遮盖的邮箱或 URL 必须改成 HOST。合并 AC-035，不另建引擎 | 裸 HostName xfail；SSH 目标、HTTPS、内部后缀三项对照通过，不能出现原域名 |
| AC-040 P1 模型缺失/多模型（EXP-01） | audit/redact.py 读取 session.model，但真实请求及 tokens_and_cost.by_model 有观测。单一实际线路才回填其局部别名；多路线不强定一个所谓主模型，保留按匿名线路计量分解；无观测时显示未知而不是字面 None，报告与 metrics 共用口径 | 实际 ZIP 中单路线别名与 report.md；多线路聚合两个局部别名且不泄露真实模型 |
| AC-041 P1 工具耗时覆盖（EXP-03） | tools_audit.py 只累加有效 durations_ms，未输出 avg/样本数；投影 avg_ms 恒空。不用 total_ms / 全部 calls 猜测有缺失样本的平均值。生产器增加 duration_samples、avg_ms、coverage；仅以非负有限实测样本为分母，旧数据只有全量明确覆盖才允许回填 | 两条已观测耗时 + 一条缺失：总和守恒、分母 2、均值正确；无观测保留未知 |
| AC-042 P1 RSI 子组区分（EXP-04） | 同种 TOOL_ERROR/CMD_NONZERO_EXIT 可按工具/命令细分，不是上游重复统计。投影去掉 key/prefix 后无法区分。优先保留导出内局部 group_alias，绝不包含原工具名/命令或可反推原值；若另做聚合，affected_sessions 用集合并集、优先级重算，不能直接加总影响会话或优先分数 | 两个同规则的不同子组仍能匿名区分，occurrences 守恒，无原文；保留 AC-029 等级排序 |
| AC-043 P2 空会话（EXP-07） | 注意零字节全文文件、无 LLM/工具调用、legacy 不是同一概念；只有元数据而没有导出文字的已选择会话需要明确状态。默认保留明确选择，不静默丢数据。可另提供发现阶段“排除空会话”筛选；manifest.safe scope 增加 empty_text_session_count 和全文子集 text_empty，不恢复 strict 刻意清除的真实时间和时区 | 实际 ZIP 两个明确选择对象，其中一个只有元数据：两者仍存在、仅一个零文本成员、显式标记可复核 |
| AC-044 P1 effort 模式与覆盖（EXP-08） | 生产 telemetry 已有 mode=observe/enforce 和 applied/capability，但 trace 聚合及投影丢 mode。按事件输出安全 by_mode（observe/enforce/off/unknown，可另分能力覆盖和实际 override），多会话不同模式不可用单值盖掉。enforce 不等于一定有变档：hold、未知/不支持 provider 均正常；applied 也不证明 provider 采用 | observe、enforce 不支持、enforce 选择 override、无 mode 的四条合成事件，合计和实际 applied 同时正确 |
| AC-045 P0 既有边界守卫（RED-05/06/07） | 费用默认 OFF，metrics、audit-multi、rsi 三个投影递归不应包含费用或计价元数据，开启才可出现；strict 真实时间窗字段继续为空。自定义关键词、带凭据 URL、L1 token 与换行重叠时保持合法 JSON 和原有换行。未知凭据格式仍需持续复核，不宣称 100% 匿名 | 真实 ZIP 双开关、规则重叠 JSONL 两项通过；沿用 AC-035 L1 高危凭据合成对照 |

### 可选更强分享模式（RED-02/03/04）

回环端口、临时目录随机名、产品构建号、文件后缀及中文业务标题可能串联设备与项目。
对外全文如需更高隐私强度，可增加分享级配置：端口及版本/临时目录使用导出内等价别名、相对时间、路径层级可选隐藏；任何调整都保持实际命令含义所需的本地执行链路不受影响，不能无条件遮掉所有回环端口或所有 /tmp。已知业务词使用配置预审与命中解释；自定义词与 FQDN 匹配做完整跨度消解（AC-035/039）。不建立额外云服务或自动访问真实端点，本批只保留设计候选及合成验证。

### 外部 EXP 主题归属

EXP-02 合入 AC-027；EXP-05 合入 AC-030，只有确有前后测量差且大于零时才要求正数，不把所有 output_filtered_count > 0 强等价于 chars_saved > 0；
EXP-06 合入 AC-031/028/032，先修安全枚举与真实请求身份，不能把所有 unattributed 强制变成某归因。EXP-01/03/04/07/08 分别映射 AC-040/041/042/043/044。
以上全部列为可验收项，不采用外部示例里与生产接口不符的类名、函数名或虚构统计结构。

## 六、内核/压力测试矩阵（KRN-01–KRN-08）

既有确定性检查和需要新增真实实验的边界分列。下列命令仅运行现有 fake/本地测试，不请求外部模型或真实机器。

| 场景 | 生产边界与既有守卫 | 新增实践 / 不变量 |
| --- | --- | --- |
| KRN-01 压缩抖动 | tests/test_compaction.py（早期低收益压缩、实测估算、防提前压缩）、tests/test_fault_injection.py（自动压缩保留目标） | 构造长上下文进入两次压缩，记录后续三步请求输入、摘要耗时、保留证据、重读率。三步内不重复压缩是观察目标而非绝对禁止：硬窗口装不下仍必须裁剪或拒绝，不允许越过供应商上限 |
| KRN-02 超时与孤儿进程 | test_fault_injection.py::test_command_timeout_recovers_on_next_step_with_telemetry、test_tools.py::test_run_command_timeout_kills_process、test_sandbox.py::test_landlock_timeout_kills_process_group、test_sandbox_windows.py::test_timeout_terminates_tree_via_helper | 用短超时与合成子进程验证回收、结构化退出原因和下一回合可继续；Linux/Windows 原生分别跑，环境不支持须标明，不能用 mock 冒充原生证据 |
| KRN-03 正常折叠 | test_read_dedup_and_rolling_compaction.py、test_context_incremental_optimization.py、AC-001/029 | 稳定的一批虚构只读输出被折叠后保留短错误证据、完整结果留底并支持回读；本地审计事件不丢状态，分享 ZIP 只保留有限的安全枚举/别名，不直接带回 raw event |
| KRN-04 编辑冲突/反复修复 | test_fault_injection.py::test_unread_before_write_and_stale_mtime_protect_external_edits、现有 edit_file 不唯一/旧版本校验、AC-010 | 不稳定磁盘版本、ambiguous match 负例必须安全拒绝，结论附明确修订依据；“三次内收敛”为模型评测目标，不能通过削弱权限、跳过验证或编造结果实现 |
| KRN-05 缓存抖动 | test_context_incremental_optimization.py::test_existing_prefix_monitor_tracks_prompt_and_tools_without_parallel_state、test_prompt_snapshot.py::test_permission_switch_keeps_prefix_and_appends_idempotent_notice、AC-023 | 相同配置和稳定输入的序列化前缀不因时间戳/no-op 改写；显式权限变更、真实工具暴露变更仍可以合理失效。供应商命中率需真实固定策略对照，fake 不承诺命中收益 |
| KRN-06 大输出 | tests/test_output_filter.py、test_audit_repairs.py::test_07_output_filter_preserves_middle_traceback_when_over_budget、AC-030 | 合成大输出量级测试保留中段错误、落盘回读与过滤计量；只有实际缩小且数值完整时断言 chars_saved > 0 |
| KRN-07 沙箱拒绝 | test_fault_injection.py::test_sandbox_denied_write_outside_workspace_continues_safely | 使用假仓库及临时目录断言拒绝原因规范、宿主未改写、会话可继续；不存在真实远端/文件权限扩大 |
| KRN-08 转向及取消 | test_fault_injection.py::test_turn_cancellation_cleans_up_and_leaves_no_runaway_jobs、test_signal_cancellation_reaps_running_command_process_tree、tests/web_e2e、AC-006/031 | 中途纠偏保持回合结算与取消的独立事实；原因用生产 canonical enum（如 user_stop），无法确认则 unknown，不强制把所有取消归给用户。真实采纳率和早纠偏效果只进入成对评测 |

新增任务 reg-audit-dec30-stream-triage、reg-audit-dec30-updater-triage、reg-audit-dec30-ledger 保持不变，作为真实 E1 之外的离线测试材料；不要为验证模型性格增加不必要的编排模块。


## 七、全切片修订后的复核守卫

AC-027–045 的原有待修断言已转为普通回归（不再使用 xfail）。新的
`tests/test_audit_1230_closure_review.py` 补齐原补丁未覆盖的边界：

- AC-035/039：完整 FQDN 扩展只由严格审计投影开启；实时模型路径仍保持 TERM/PATH，域名候选一次扫描、索引查找并检查时间预算。
- AC-027：诊断 ID 只接受固定规则表及有限兼容编号；未知自由文本不得进入 stats-only。
- AC-033/034：先领取导出忙状态再 await 请求体和规则复检；计划到期只处理未领取对象，移交下载后的清理负责释放，异常和取消也必须释放。
- AC-030：同会话、同调用、同阶段合并过滤计量，优先实际 raw/compacted 差值；同级冲突不编造数值，覆盖/缺失/冲突字段进入统计投影。
- AC-028/032：独立辅助请求不因同一步而重复去重；旧事件以可用身份和观察序号区分，标注 identity_basis。会话运行损耗标签单列 operational_observations，非请求级因果证明，禁止将未归因成本硬分摊。
- AC-040：配置模型与实际主线路分别投影；零或多条主线路不选择任一条代表整个会话，辅助模型计量独立。
- AC-041：仅非布尔、非负、有限的耗时计入样本分母，保留小数精度，统计视图显示实际覆盖率。

真实原生平台与 E1 仍待验收；原始日志不得提交，所有新增测试均为合成数据。

## 八、二次导出回归补充（合成样本）

第二次导出是对旧事件的重新投影，不能据此认定运行时修复已在新请求中生效。新增以下不含真实业务字段的回归：

| 用例 | 问题及不变量 | 验收 |
| --- | --- | --- |
| AC-046 IPv6 标识符边界 | IPv6 匹配必须检查完整 ASCII 标识符边界，不能把 C++ 命名空间的 `::` 后缀部分当地址；遇到合法独立 IPv6 仍正常脱敏，文档地址例外不变。 | 合成 C++ 符号参数化测试 + 已有压缩 IPv6 与文档地址用例。 |
| AC-047 双写追踪 | 新记录使用同一 event_id；历史无 ID、无 call_id 的完全相同双写记录仅跨源按次数配对。同一来源的同时间不同记录不得合并。 | 一条双写事件及多条独立事件，字符增益/覆盖可复核；历史 all-dimensions 测试。 |
| AC-048 更新界面回归 | 不依赖旧弹窗文案和标签标点；候选、禁用写入、源码默认关闭、真实 RPC 与进度、不存在回滚目标时无按钮，仍逐项断言。 | Chromium 实际交互；仅修改选择器不算通过，须真实浏览器验证。 |
| AC-049 大范围导出提示 | UI 不应把全部 413 错误压成同一条消息。用固定 error code 映射会话数、累计逻辑读取、输出未压缩大小与耗时上限；不暴露异常原文，不自动扩大资源限额，不静默丢弃用户选择。 | 分别构造每种保守失败，显示具体原因、上限与缩小范围/仅导统计建议。 |

新生成事件与历史事件应分开抽样：在修订版本上运行少量合成文件读取、命令、取消以及折叠后，导出包含该新回合的 strict 包，验证运行表现，而非仅重新导出旧会话。


## 九、大范围导出及进度（AC-050）

默认取消整体会话数、源读取大小、ZIP 大小与生成时间阈值；不把用户勾选集合隐式截断。逐会话生成脱敏成员写入私有暂存目录，汇总核验后流式压缩至 ZIP 并逐项回收暂存文件，冻结选择、规则版本、完整事件与 SHA256 校验不变。显式程序预算仍可拒绝。前端把真实阶段与计数展示在「开始脱敏」/「下载 ZIP」旁边；错误和风险提示与操作相邻。合成 205 个会话真实 HTTP 全选测试覆盖跨越历史上限、进度 1/205、未授权进度标识、预览后新会话排除、全文确认与成员哈希。浏览器 E2E 通过可控 worker 屏障观察动态进度，而非模拟百分比。

AC-051：后台脱敏任务与网页生命周期解耦；进度标识可在刷新后恢复；取消必须等 worker 退出并清理私有过程文件。完成档案原子提交、SHA256 复验、重启后重复下载、手动确认删除。合成 HTTP 测试验证 202 后后台继续、压缩前无档案、取消后无残留、重新启动应用仍可恢复同一档案、重复下载不删除、删除不影响原始会话；真实 Chromium 测试覆盖第二页面重连进度、档案记录下载和确认清理；Linux 真子进程退出测试验证只回收已知脱敏暂存目录而保留完成档案。
