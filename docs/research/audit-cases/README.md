# 真实审计案例库：从运行证据到回归门禁

附属 [0042 稳定化与证据闭环](../../designs/0042-stabilization-and-evidence-closure-PLAN.md)
和 [0043 运行经济性与审计可信度](../../designs/0043-runtime-economics-and-audit-correctness-PLAN.md)；
不是新的运行时模块、自动审计 Agent、日志仓库或评测框架。

## 1. 首批来源及证据边界

首批来自作者提供的一批同日真实运行审计：多个排障和调研会话、数百次主模型请求和上千次工具调用。
在本地复核原始结构化事件、跨会话汇总、选择记录和生命周期记录。主要观察是固定工具曝光很重、
长只读调查成本集中、辅助机制利用率低，以及历史审计统计口径存在失真。
公开案例仅保留行为形态和可检验不变量；不发布原始样本、真实会话 ID、时间戳、命令、任务主题、
附件、账户、模型线路、供应商、价格或实际费用。示例的数字、日志内容、时间和身份均为合成。
没有用原始日志推断模型训练方法或证明因果关系。

特别是旧裁剪遥测只有 `shortened_tools`、`dropped_turns`、`dropped_messages`：
零 drop 可以否定丢弃整轮/消息的证据，但不能证明所有缩短都是正常滚动折叠。
独立输出计数只对当前协议提供稳定 ID 的样本有效；未知不要补成零或正常。
同样，取消回合的全部耗时与 token 是观测到的投入，不等于全部浪费。

## 2. 首批索引

状态解释：**回归**=有确定性可执行保护（不承诺真实收益）；**待评测**=有可运行任务或实验契约，未跑真实模型；
**待补证**=已发现风险但当前覆盖不足，不能标记修复。一个案例可以同时有不同状态。保留同类既有测试，
避免新增重复测试只是为了案例数。新增测试集中于 [test_audit_sample_regressions.py](../../../tests/test_audit_sample_regressions.py)。

| ID / 优先级 | 本地证据形态（脱敏） | 回归与实施落点 | 仍需验证的条件 |
| --- | --- | --- | --- |
| AC-001 P0 裁剪误报 | 旧协议仅累加已缩短工具曝光，零整轮/消息丢弃；同一输出反复挂载导致严重告警虚高 | **回归**：新测试 `test_ac001_legacy_repeated_exposure_is_unknown_not_hard_loss`、`test_ac001_new_schema_counts_unique_outputs_and_real_loss`，真实 SessionStore → audit → RSI；已有 `test_0043_runtime_economics_and_audit.py` A01 | 新遥测下硬裁剪、滚动曝光与唯一输出分别报告；使用新版真实样本复核趋势，不直接比较旧规则评分 |
| AC-002 P0 固定 Schema 税 | 数十个 schema 每次请求常驻，大量专业工具整批未使用；驻留估算占比高并非真实计费占比 | **回归**：`test_b2_discovery_and_gate.py::test_discovery_group_deferral_keeps_core_and_records_metrics`、`test_mcp.py::test_defer_builtin_tools_and_resolve_call`、0043 A03；**待评测**：`reg-readonly-evidence-triage`、0043 43-E1/E2 | full/compact 同模型、同权限、等任务比较首步实测输入、TTFT、发现成功、权限拒绝率与通过率；不得仅凭 schema 数量减工具 |
| AC-003 P0 部分定价与模型救场 | 多条主请求线路中有未定价用量，辅助调用与主调用成本需隔离；切线冷启动可能放大成本 | **回归**：新 `test_ac003_unpriced_main_route_is_not_free_and_aux_is_separate`、`test_audit_correctness_p0.py::test_economics_preserves_main_cost_with_subagents_and_isolates_aux`；`app/audit/economics.py` | 缺价不能当免费；总成本不完整时保留已定价分项和未知用量；价格由用户/官方来源提供，不能用其他线路价格猜测；切线前压缩是否划算待配对评测 |
| AC-004 P1 shell 读取与重复取证 | 通用命令占多数，读取、检索和目录枚举绕过结构化工具；出现重复/未消费读取以及大输出 | **回归**：`test_audit_repairs.py::test_03_readonly_shell_cat_syncs_file_state`、`test_read_dedup_and_rolling_compaction.py::test_read_dedup_subrange_and_path_scoped_write_invalidation`、`test_rsi_window.py::test_event_window_counts_calls_not_tools`；**待评测**：`reg-readonly-evidence-triage` 和 `hard-large-output-triage` | 不能禁用合法 shell、不能误合并不同文件版本；比较重复读、输出字符、步骤、根因命中、单次任务成功成本；不以工具遵从代替正确性 |
| AC-005 P1 估算校准与压缩震荡 | 估算高于提供方回传；较长摘要耗时；压缩收益与提前压缩阈值需区分 | **回归**：`test_context_incremental_optimization.py::test_calibrated_budget_counts_tool_schema_and_real_output_reserve_consistently`、`test_compaction.py::test_agent_uses_observed_usage_to_avoid_premature_compaction`、0043 §9.5；**待评测**：`hard-compaction-long-context`、0043 比例实验 | 实测与显示估算分开；输出保留空间安全不打折；用用户窗口为上限，比较压缩时刻、摘要耗时、保留关键事实与重复重读 |
| AC-006 P0 长回合晚取消 | 连续只读步骤无阶段产出，用户中途停止，已投入大量 token/时间；原因字段有缺失 | **回归**：新 `test_ac006_cancelled_turn_preserves_wall_and_usage_without_inventing_reason`、0043 A06、`test_rsi_window.py::test_cancel_evidence_does_not_imply_rejection_or_steering`；**待评测**：`reg-readonly-evidence-triage` | 阶段进度与取消结算不额外调用模型、缺失耗时不当早取消、缺失原因保留未知；真实用户是否更早纠偏待观察；任务行 duration 缺失仍需专项检查 |
| AC-007 P1 辅助机制低利用 | 建议气泡有展示但无采纳；effort 多次观察而未实际应用；部分常驻技能未使用 | **回归**：`test_lifecycle_traces.py::test_build_lifecycle_traces_audit_all_dimensions`、`test_web_chat_controls.py::test_web_suggest_session_and_global_toggles`、`test_c_p2_experiments.py::test_agent_records_effort_policy_only_when_enabled`；**待评测**：建议 off/on、effort observe/apply 单因素 | 记录展示/采纳/自定义/忽略与辅助成本；观察出建议不等于已应用；不同任务用途分组；一个小样本不能决定永久删除 |
| AC-008 P1 模型角色与长上下文 | 路线间可观测执行风格、模型救场和长上下文思考开销不同；委派未被使用 | **回归**：新 `test_ac008_eval_checker_rejects_wrong_evidence_and_side_effects`；**待评测**：`reg-readonly-evidence-triage`、`hard-subagent-parallel-audit`、0042 E1、0043 E6/E7/E8 | 不推断训练习性；按实际路由/协议/模型/档位/任务/窗口分层；先验证同模型策略差异，再研究强规划者+轻执行者；真实通过率、成本/成功任务、关键路径与策略遵守率共同判定 |
| AC-009 P1 工具关键路径 | 原始工具事件有批次、执行耗时及审批等等待字段；并发调用的累计执行量不能直接当用户墙钟 | **回归**：新 `test_ac009_parallel_tool_critical_path_is_not_sum_of_exec_times` 与 `test_audit.py::test_turn_accumulator_mece_timing`；**待补证**：批次/关键路径真实性能基线 | 分开 wall、累计、审批、提问、模型、压缩及未归因耗时；跨分支重叠不相加；P50/P95 与样本量必须同时报告 |
| AC-010 P1 验收分母失真 | 排障/问答为主，少量编辑未验证；不能把仅编辑样本的比例解释为全部交付失败 | **回归**：0043 A02、`test_audit_correctness_p0.py::test_first_time_resolution_rate_never_exceeds_one`、`test_b2_discovery_and_gate.py::test_delivery_gate_pure_rules` | 编辑验收、只读证据验收、不可评价分别列出分母；无结果不等于失败。只读结论证据强度由 eval checker 验证 |
| AC-011 P1 成本归因盲区 | 大量请求成本未归因；重试之外还有压缩震荡、插话、取消等损耗候选 | **回归**：0043 A13、`test_b3_root_cause_and_cost.py::test_cost_leaderboard_pagination_dedup_views_and_no_estimates`；**待补证**：逐回合真实证据映射 | 同一逻辑请求只归集一次；未知保留未知；机制标签不是因果证明；不可因提高归因覆盖而编造主因 |
| AC-012 P1 附件根与权限 | 会话上传目录不在工作区时结构化读失败，可能推动模型绕道 shell | **回归**：`test_vision_and_attachments.py::test_readonly_roots_allows_reading_uploads_but_denies_writing`、0043 §9.2 prompt；**待评测**：附件取证 vs shell 比例 | 仅当前会话授权路径只读，不能扩大宿主访问；拒绝后不能绕权；结构化读取适用文本，二进制处理允许合规专用工具 |
| AC-013 P2 曝光与会话边角 | 动态技能使用不一定出现在固定曝光中；零回合 fork 不应与完整旧会话混算 | **待补证**：现有 `test_audit_repairs.py::test_08_domain_skills_filtered_by_workspace` 仅覆盖部分技能；需补动态曝光和空 fork 聚合负例 | 先确认口径及影响面，不把覆盖缺失写成已修复 |
| AC-014 P0 样本发布隐私 | 原始导出可能包含路径、附件内容、模型线路、凭据与任务对象 | **回归**：`test_audit_export_scope.py::test_stats_export_never_serializes_auxiliary_text_or_provider_labels`、`test_selected_text_does_not_include_other_sessions_or_raw_event_fields`；本库只写合成测试 | 发布前人工检查完整 staged diff，禁止原始日志、归档、可反推的组合标识或价格，不将掩码视为匿名保证 |


### 第二批：0043/0044 补丁审查实锤

这批是代码入口复现，不来自新增付费模型会话；仍只保存合成负例，历史候选审查与修复见 [收尾审查](../0043-0044-closure-review.md)。

| ID | 观察形态 | 确定性回归 / 边界 |
| --- | --- | --- |
| AC-015 P0 临时目录归属 | 自动清理凭目录前缀和年龄删除无归属文件；取消时工作线程可能未结算 | `test_0044_orphan_temp_cleanup.py`、`test_audit_export_snapshot.py`：专用私有根/锁/同 namespace 证据、未知保留，真实 HTTP 取消保持租约和 busy；Windows/macOS 不自动回收 |
| AC-016 P0 设置入口一致性 | 控件改变不进入实际保存和 dirty 检测；切换路由错写、禁用比率被默认值洗掉 | `test_0043_context_profile_cas.py`、`tests/js/settings_state.test.mjs`、`test_web_e2e_playwright.py::test_web_e2e_model_context_profiles_real_cas_and_fake_turn`、`test_session_perf.py::test_changed_context_and_price_invalidate_web_snapshot_and_metrics`；CAS 冲突、低比率、显式清空、恢复默认、实际窗口裁剪 |
| AC-017 P0 候选编排授权 | 纯 resolver 并未执行隔离、旧确认未绑定目标/角色完整参数 | `test_orchestration_preset.py`：非 direct 配置仍执行单线、不可冒充已接线；候选授权字段和预算/确认/重规划负例。真实多角色未实现 |
| AC-018 P1 定价消费与缺失字段 | 用户定价合并 helper 未被实际入口消费；同数量价格变更命中旧缓存；仅总 token 或未观测缓存不能定准确折扣费 | `test_audit_pricing_entrypoints.py`、现有 AC-003 与 Web metrics 测试：单/多会话、RSI、CLI/Web ZIP 同一冻结表；已知/未定价、默认脱敏、价格变化与不完整用量负例 |
| AC-019 P1 档位与建议竞态 | fake 支持属性不能证明生产协议；取消/关闭后旧辅助请求可回写新视图 | `test_c07_c08_runtime.py`、`test_tui_sessions.py::test_suggest_late_tui_result_cannot_replace_new_worker`、`test_web.py::test_suggestions_discard_late_responses_after_toggle_switch_and_input`；实际请求覆盖不等于供应商支持或收益，真实 ROI 待评测 |
| AC-020 P0 本地审计与作用域快照边界 | 优化重复读取时普通审计误用作用域快照默认，遗漏本地 review/Swarm sidecar | `test_audit.py::test_rsi_noise_reduction_dynamic_summary_and_review_links`、`test_audit_modular_and_task.py::test_swarm_board_tasks_and_multi_session_aggregation` / `test_rsi_regression_verification_lifecycle`、`test_audit_export_scope.py`：本地入口明确读取授权侧车；作用域导出仍不默认读取侧车，防止数据扩围。|
| AC-021 P1 TUI 滚动迟到事件 | CI 首轮发现布局刷新时序不稳定；复现旧的嵌套 after-refresh 滚动回调在用户已离开底部后仍将其拖回 | `test_tui_sessions.py::test_scrolled_up_transcript_is_not_dragged_down` 等待真实状态（不放宽断言）；回调执行时检查当前视图及跟随意图，单次立即滚动，丢弃过期 FollowChanged。|
| AC-022 P1 后台 stdout 读取与进程启动竞态 | CI 测试观察到 child.pid 已写出，但异步 stdout reader 尚未写入 deque；直接索引报错，不表示进程树未清理 | `test_swarm_background.py::test_swarm_auto_background_timeout_marks_job_and_kills_tree` 同时等待有界 PID 文件及 stdout 信号，仍断言 timed_out、退出状态和两个进程已终止；不修改真实超时或跳过测试。|
| AC-023 P1 主链上下文与缓存标签 | 辅助标题/摘要/建议等短请求覆盖主窗口统计；缓存未上报、零命中或仅辅助命中不得证明主链前缀稳定 | `test_stats_context_window.py`、`tests/js/metrics_state.test.mjs`：主链最近正输入样本与 Web meta/metrics 一致；无主链样本回退估算，主辅请求及采样覆盖分开；真实命中、未上报、零命中、已观测变动分别显示。|
| AC-024 P1 快捷上下文设置 | 局部画像保存被整表校验拒绝，或按显示名生成错误路由、旧会话响应落入新会话 | `test_web_settings_cas.py::test_context_only_save_preserves_other_current_settings`、真实浏览器画像用例：同一 CAS 保持其他字段、使用原始模型标识、旧响应不打开弹窗。 |
| AC-025 P1 非流式 ASR | 连接测试误上传静音、录音异常超时上传缓存 | `test_deepseek_asr.py`：明确样本才上传，纯连接与超时无上传且并发租约释放；模拟服务，不宣称真实供应商兼容性。 |
| AC-026 P0 独立 UI 预览访问边界 | 外部监听时无认证的 HTTP/WS 可触及文件及终端；跨站浏览器连接 | 历史回归 `tests/js/preview_access.test.mjs`（v0.36.0 随独立 Node 预览退役）；正式 Python Web 仍遵循鉴权/Origin/沙箱契约。 |

### 第三批：真实导出与运行口径复核

[AC-027–AC-045 实施及测试卡](1230-export-and-runtime-followup.md)：从匿名导出中的缺失字段、成本计数、隐私残留与 Web 竞态建立独立合成样本。
本批 strict-xfail 是明确的待修债务，不是回归已通过；修复后必须保留原断言并移除标记。三个新增只读 eval 独立于冻结的 E1 评测集合。

## 3. 每次遇到新案例如何沉淀

1. **收件**：用户可提供审计包、异常日志、短截图或自然语言。先核对实际版本、事件覆盖、时间窗和行为，不要求用户先分类；原始资料只留在授权的私有环境。
2. **去重/归属**：按违反的不变量或可证伪假设合并，给不同故障稳定 AC ID，记录版本、风险、实际/预期与反例；同类只添新的边界，不复制测试。
3. **脱敏最小化**：手工重建最小事件序列、文件、命令或虚构输入；替换所有真实身份、标识符和时间，保留协议结构、顺序、因果边界和必要的量级关系。不要把原始 JSONL 当 fixture，不保存真实日志哈希或可定位链接。
4. **分类**：确定性错误进入 pytest/fake 回放；模型行为假设进入 evals/tasks；吞吐、延迟、token 问题进入基准。原有测试足以覆盖则链接；否则先构造可失败检查。对已修复问题，可在安全旧实现/反例上证明确实能发现目标错误，不需要回退生产。
5. **验证**：测试实际调用生产入口，包含应通过、应失败、未知/取消/权限边界；只看断言不看模型自称。新 eval 要保证参考解通过、空答案/错误答案失败；真实模型评测另行授权费用。
6. **交付**：索引更新（状态、测试/任务路径、复现/修复提交、CI 或评测结果）；全量 CI 通过后方可记为回归闭环。若尚未复现，不标记已修复；真实 ROI 未测，不标记提升。Git 历史记录版本，无需另建审计数据库。

新增案例模板：

```md
- ID / 优先级 / 状态：
- 观察形态（脱敏）：
- 证据边界（已观测 / 推断 / 未知）：
- 预期不变量或实验假设：
- 最小复现 / 负向检查：
- 源码 / 测试 / eval 路径：
- 修复与验证（提交、CI、实测条件）：
- 仍待证明及停止条件：
```

## 4. 不增加运行时复杂度的实施顺序

| 阶段 | 实施 | 门禁 |
| --- | --- | --- |
| G1 本次 | 首批索引、旧/新事件回归、部分定价、取消用量、并行批次计量、新只读评测 | 离线测试、参考解、静态校验、正常 CI；不调用真实 LLM |
| G2 真实 E1 | 仍用 0042 固定十任务清单、两策略×三次，先 12 次试点，再 48 次 | 明确模型/预算；隔离工作区、冻结指纹与价格；覆盖未知停止，复跑需核实未结算请求 |
| G3 单因素 | 用新只读案例扩展独立实验（不修改 E1 固定任务集）：工具 full/compact、effort、窗口/压缩比、建议、模型角色 | 每次只变一个因素；固定任务、模型、预算、顺序交错、至少 3 次重复；行为成本和答案正确性同时验收 |
| G4 性能与减法 | 先复用 TurnAccumulator 和实际工具批次遥测；考察 P50/P95、工具墙钟与累计、模型/审批/压缩、CPU/RSS；回查慢/重复测试与低收益功能 | 同机器/配置冷暖分离、固定输入、至少 5 次；未知量显式；不把并发累计当延迟；两个连续实验无可复核收益则暂停 |

针对冗余：先通过引用图、动态注册、配置/打包入口、真实调用证据、负向测试和独立反方复核，
才提出合并/废弃候选；“没调用过”“代码长”“测试从不失败”不是删除依据。安全、恢复和协议不变量
不因低频或没跑出净收益而删除。真实评测结果不与历史观测相关性混为一谈。
继续使用 0042/0043 的效果门槛，避免另造调度器、治理服务、自动删除机制或强制大量子代理。

## 5. 复核命令（不调用真实模型）

```bash
uv run pytest -q tests/test_audit_sample_regressions.py tests/test_0043_runtime_economics_and_audit.py tests/test_evals.py
uv run python evals/run.py --filter reg-readonly-evidence-triage --strict-dry-run
uv run python evals/paired_benchmark.py --fake --filter reg-readonly-evidence-triage --strategies single,swarm_verified --repeat 1
uv run ruff check .
```

初始新增任务的 checker 检查四个虚构任务的根因、来源事件和未知结论，并校验工作区不变；负向测试分别注入捏造原因、错用旧证据和修改文件。
它不要求模型用某种工具、不奖励多写计划，不把 fake 运行当真实模型正确率。各项测试结果由 CI 记录；
真实模型、真实费用及实际延迟改善均未在本次沉淀中验证。


### 0047-RP 严格分享脱敏合成 canary（待收口）

详见 [去重实施 PLAN 与合成样本](1230-strict-sharing-canaries-PLAN.md)。
48 个独立合成案例（v0.35.0 全部普通通过，原 18 个 strict xfail 已修复），另有样本契约测试；仅保存合成输入，未提交实际日志、个人资料、主机信息或凭据。


### 日志与系统排障任务沉淀（2026-12-31）

新增 [日志与系统排障专项](../../../evals/README.md#日志与系统排障专项-v1新增-10-个)。
来源是此前审计中日志/媒体排查、SSH 与路由、升级、计量和重启恢复的通用故障机制，
以及独立构造的 Linux 服务、内存与存储案例；不是对原始会话的逐字复现。
所有数据、ID、路径及数字均由人工合成。参考结论与 checker 互相独立于模型；判题
只依据可证伪的原因、同一请求证据和明确未知。额外负例覆盖伪造证据、重复键、错误原因与工作区改动。
