# 0043 / 0044 收尾补丁集成审查（候选，尚未通过发布门禁）

基准：master `bcbccb9`，其上应用基于 `494dc35` 的补丁无冲突。
本报告针对补丁候选而非已发布 master；不将纯函数、模拟 provider 或静态 helper 的测试通过等同于生产入口闭环。
测试中的模型线路使用合成名称，不提交真实会话、附件、账户或线路价格。

## 已通过的局部验证

- 补丁原有新增用例、审计样本回归及分层守卫：26 passed。
- 扩展运行效率、审计、设置、模型目录及上下文校准回归：62 passed（包含与第一组重复的样本回归）。
- JS 单测：73 passed；协议 TypeScript 声明生成一致；改动 Python 文件 Ruff、Pyright 通过。
- 未启动候选版本的共享临时目录清理或真实厂商；未进行真实模型评测。
- 不在存在下述自动删除风险的版本上运行默认环境 Web lifespan / 完整回归；后续应在隔离临时目录修复后测试。

## 阻塞发布及未闭环问题

| ID | 优先级 | 观察及证据 | 建议修复与验收 |
| --- | --- | --- | --- |
| C01 | P0 | `app/audit/scoped_export.py::cleanup_orphan_audit_temp_dirs` 只凭常见目录前缀和 mtime 删除没有 owner marker 的目录；旧临时目录也可能属于长时运行的旧进程或其他使用者。合成实验在独立临时目录建立同前缀的无归属目录，清理返回 1 且目录内合法文件被删除。Windows `OpenProcess` 返回空句柄直接认定死亡（访问拒绝等也返回空）；marker 无有效身份、PID namespace/boot、进程创建时间、原子写入、文件类型/大小/资源上限，且读取非正常文件可能阻塞启动。 | 取消共享临时根下按前缀/年龄盲删。仅使用当前用户私有专用根、不可跟随链接/重解析点，原子 owner 记录及可核验跨进程租约；无法证明已退出/身份不符/标记损坏一律保留并诊断，不删除 legacy。Windows 访问拒绝/无法获取进程信息一律未知而非死亡，Linux 跨 PID namespace 不猜；限制枚举和 marker 读取。用真实入口 mock 探测失败、活跃 owner、PID 复用、无标记、损坏、链接及并发启动；不得用真实共享目录做删除实验。 |
| C02 | P0 | `dialogs.js` 新增两项 UI，但 `settings_state.js::buildSettingsSubmission` 的顶层可选 key 白名单不包含 `modelContextProfiles` / `orchestrationPreset`。直接调用真实 JS 序列化函数，payload 和 comparable 都没有这两个字段，故既不能保存也不触发 dirty 状态。现有新增 Python 测试直接构造 SettingsSaveRequest，绕开真实浏览器保存路径。 | 把新字段纳入统一草稿/差异/提交通道，处理旧服务器兼容和未知版本；profile 以路由为键并绑定控件编辑身份，不能把当前模型切换后的旧值写到新模型。真实 Chromium 编辑→dirty→CAS 保存→重新打开→新请求实际窗口/比例，测试 stale 冲突、快速切模型、取消和空值。 |
| C03 | P0 | `app/orchestration.py` 的 resolver、confirm 和 stage handoff 在生产调用图中没有消费者。UI 却展示非 direct 预设为可执行能力；选择后仍走单线，不能宣称“只读规划／显式确认／并行调查／严格复核”已强制。纯函数 `planner_read_only=True` 不是权限限制。 | 立即明确非 direct 是未接线实验候选，不显示为生效策略（仍允许单线、安全直接模式）；在获得完整编排设计/实施授权后复用现有 app/turns、BranchEngine、Approval、权限和预算，用真实 fake LLM 路径证明规划只读、确认前禁止执行、取消终态、按角色请求及安全边界。不得用二套状态机代替现有所有权。 |
| C04 | P0（编排接线前必须） | `freeze_plan_contract` 修订哈希缺少 planner/reviewer effort、replan_limit、确认条件及目标等授权相关字段。合成对照修改 planner effort 得到相同 revision；确认后向 `build_stage_handoff` 传任意不同 objective 仍接受；未确认契约的 `evaluate_replan_transition` 返回允许，重规划计数没有统一推进者；`known_models=None` 时任意绑定未获验证。 | 只冻结有界、规范化、确实可执行的完整契约（目标、角色完整路由及档位、验收、权限与写范围、预算、版本、上限）；确认/交接在执行边界验证同一契约并检查当前 workspace，流程仅使用现有持久化与结算状态。用变更每个授权字段、过期确认、重复/越限重规划、未知路线、写路径越权等负例。未接线前不承诺角色隔离。 |
| C05 | P1 | `preferences.save_settings` 使用 `exclude_none=True`，丢失显式禁用提前压缩的 None；保存并重读后原本禁用的 phase/ordinary 阈值恢复为 35/50。载入时 base profiles 与 override 合并，清空某个 TOML 已有 profile 仍恢复旧项。GUI 允许 20–95 的压缩阈值但只编辑 auto，默认 warning=70 导致填 40 被演算器拒绝（合成调用已复现）；模型输入变化时 profile 控件显示未刷新。 | 明确 TOML 与覆盖优先级/删除或恢复默认语义，保留 None/false 的持久化编码；成组编辑或可预见地推导 warning、auto、phase/ordinary 等比例且保存前验证；小数/整数非法值显式报错。结合 C02 的真实浏览器往返验证 40%、删除/还原和切换模型。 |
| C06 | P1 | `effective_model_prices(settings)` 实现了价格覆盖合并，但全仓生产引用为定义本身。真实 `aggregate_tokens_and_cost`、`build_rsi_report`、0044 ZIP 价格快照等仍可能使用 Magpie 默认价；新测试直接调用 helper 不能证明主链被消费。 | 复用一份冻结定价快照从正确设置入口传给主/子/辅助、RSI、作用域导出，确保用户显式覆盖优先且未知价不猜测；价格变化不能复用旧结果。通过实际 build_session_audit 及 HTTP 导出/CLI 证明同一匿名模型法定量账本，独立价格表不泄露。 |
| C07 | P1 | `Agent._effort_supported_by_llm` 取不存在于生产 LLM 的 `supported_reasoning_efforts` / `supports_reasoning_effort` 属性，默认视一切为支持；测试仅给 fake 增加属性。现有真实能力来源是 `model_catalog.model_reasoning_efforts/has_model_reasoning_efforts`。verify 门禁阻止明确降档是有益加固，但实际请求档位、未知能力和已降档进入 verify 的恢复尚未证明。 | 把真实能力与请求决策接至既有单一来源，区分明确支持、明确拒绝及未知；未知不擅自换档，显式用户值不静默覆盖，验证阶段保护实际请求。以真实 LLM 请求捕获及 gateway 拒绝/退化模拟检查实际 wire 参数与遥测一致，不仅检查 chosen/applied。 |
| C08 | P1 | Web `suggest_gen` 检查能挡住晚到结果，属于有效局部改进；但 `manual` 参数没有生产调用方，全局默认仍 True、TUI 未同步该方案。取消迟到展示不代表已避免辅助请求的费用，实际零采纳 ROI 仍未知。 | 保留 generation 守卫，补 Web 真入口并发/取消测试（关闭、切会话、新输入、旧响应晚到）；如要 opt-in/manual 策略，以 0043 单因素对照验证后实施，共用设置语义，保证未授权付费不触发请求且不报告虚假节省。 |

修复顺序：C01 安全刹车 → C02/C05 配置真入口 → C03/C04 禁止未接线能力被宣称已生效 →
C06/C07 真实消费者 → C08 竞态及真实 ROI。测试通过后再考虑真实编排的阶段化落地。继续维护
[真实审计案例库](audit-cases/README.md)，将本批已证实失败形态作为下一批案例；不改变 0042 固定 E1
任务清单，不引入自动付费或自动删除机制。

## 发布结论

局部测试绿灯不足以作为发布依据。至少 C01–C05 阻塞当前候选按“完整收尾”交付；
C03/C04 可选择不实施真实编排，但必须明确保持 direct 且隐藏或标注未生效配置，不允许安全误导。
候选仅供本地审查，master 不变；实际模型、厂商与跨平台原生文件回收尚未验收。

## 第二轮修复记录（候选集成）

以下记录后续修复，不改写上面的历史观察。涉及 Web 的测试使用 fake 模型及隔离本地数据，真实模型、厂商、费用与跨平台原生能力不从模拟结果推断。

- C07：自动 effort 调整现在要求真实模型目录明确支持、Chat 协议已知能表达该档位、单请求无状态覆盖可用。未知能力、非已验证适配器、auto 或不在已知相对顺序中的用户基准档位不自动改动；验证阶段不降档、恢复原基准。明确拒绝该请求参数的 400 记入该客户端拒绝集合，后续不继续试探同档；其他已知兼容参数的降级路径仍保留。遥测 `applied_scope=request_override_selected` 与 step 表示选择了请求覆盖，不是服务端已接受或真实收益，需与 `llm/call` 结算对照。生产 LLM 的 SDK mock 捕获实际请求参数，含拒绝后恢复基准负例。
- C08：Web/TUI 共享会话覆盖优先于全局的现有开关；请求前及完成后检查 generation、运行状态和当前会话；关闭、切换、最后一位 Web 观察者断线、新输入与外部会话变更使过期建议失效。不为无观察者启动新的生成，取消后不能覆盖新结果。保留用户既有默认配置，不宣称取消已经发出的请求可节省全部费用；未接线 manual 参数移除，真实采纳 ROI 待评测。Web 真 WebSocket 与 TUI 工作进程竞态回归通过。
- C01：Web 下载与预审使用专用私有目录和跨进程独占租约；启动不再扫描共享临时根，不按前缀/年龄删除 legacy 或未知目录。Linux 仅在同 boot/PID namespace、明确 ESRCH、可取得独占锁、标志及内容类型均有界且安全时回收；Windows/macOS 未证明死亡则不自动回收，正常所有者清理保留。取消期间等待线程完成，租约和 busy 状态不提前释放。真实 HTTP 预审取消、启动回收及正常下载测试均在隔离测试目录执行；其他平台的自动恢复能力不宣称闭环。
- C02/C05：Web 新增稳定来源 ID/模型名绑定的上下文画像编辑器，保存实际进入 `buildSettingsSubmission` 的 comparable、payload、CAS 链。模型快速切换不串写，完整比率组可编辑，降低 auto 时同步约束预警和已启用的提前压缩阈值，显式禁用保持 null；非法输入阻止提交。存储使用完整映射替代旧的逐项 overlay，`{}` 显式清空，`null` 恢复 TOML，省略不改；GUI 提供清除本路由/恢复 TOML 基准。配置路径、窗口、比率以及同数量定价修改使快照/metrics 缓存失效；新请求沿用现有模型目录上限裁剪及上下文策略。真实 Chromium+fake LLM 的 CAS、角色/路由切换、40% 压缩及有效预算测试进入回归。
- C03/C04：Web GET 与设置页明确区分“配置候选”和“实际 direct”；保存/重读非 direct 后实际 fake 主回合仍只执行原单线，不新增模型调用。纯候选契约冻结目标、完整角色路由与档位、设置/工作区版本、确认条件、写范围/权限、验收、预算和重规划限额；变更任一授权事实使旧确认失效，重规划生成受限提案且清除确认，不维护第二套运行时状态机。此纯校验层还没有真实 approval/预算签发和执行状态持久化接线，故不承诺实际多角色隔离、复核或重规划已经生效。保留候选、E1/E6 评测待批准；负例及真实 direct 调用测试通过。
- C06：价格覆盖从真实 TOML/已解析会话设置与 Magpie 本机快照合并，用户覆盖优先；单/多会话审计、cohort、RSI、命令、CLI 及 Web 预审 ZIP 的消费链冻结一次价格，缓存根据内容而非条数失效。仅在已知适用报价与完整分项（折扣存在时须有完整缓存观测）时计价；缺价/缺分项不记成零。RSI 使用去重逻辑请求与实际 token，不推测未归因主因；默认 stats ZIP 不含金额/原始模型名/价格表，显式 opt-in 才包含匿名已知 USD 估算和覆盖计数。已生成并预审的 ZIP 保持同一份不可变快照；价格变化后重新预审才反映新价格。测试验证真实配置读入、Web/CLI/RSI 消费与两种导出档位，不调用外部价格或真实模型。

这批候选的目标是修掉发布阻塞并恢复真实配置、计量和安全入口；**并不把缺少生产编排执行者、真实 ROI 或 Windows/macOS 原生崩溃回收宣称完成**。新增负向复现纳入现有案例库，测试沿用现有 CI。

- 集成回归发现：复用同一读盘事件快照时，普通本地 RSI/多会话审计误用了作用域导出的“禁止读取 sidecar”默认，导致审核记录及 Swarm 任务板缺失；已将本地授权入口显式启用 sidecar，作用域导出继续默认禁止。旧价格 helper 测试接缝恢复为 callable 并实时取本地快照。相关既有 RSI 生命周期、任务总量、币种覆盖和脱敏导出测试全部重新通过；不能只看新功能单测。

### 集成验证结果

- 最终完整 Python：3061 passed、16 skipped、10 failed。失败中 4 项为本环境禁止 AF_UNIX IPC（能力探测失败），5 项为临时目录 Git 祖先污染，与前轮同类云机基线一致；其余 1 项分支预算定时用例在同一代码串行复核通过。没有为取得绿灯屏蔽这些用例。此前真实集成回归已修复并通过 17 项重验。
- 真实 Chromium + fake 服务完整组合（Web、语音、审计导出）19 passed，包含上下文编辑 CAS、模型路由切换、候选编排真实保存/始终 direct 与实际配置预算。
- JS 单测 76 passed、Ruff、全量 Pyright 0 errors/0 warnings、Web 局部类型与生成协议检查通过。
- 价格、作用域、租约、上下文持久化、契约及请求能力专项均已加入原有测试/Windows CI 矩阵；原生 Windows 和 Linux 严格沙箱的最终官方 CI 仍须实际推送后验证。所有部署状态、真实模型 E1、费用及厂商准确性未在本次宣称通过。

### v0.24.0 首轮官方 CI 与时序回归修复

[1884a32 官方 CI](https://github.com/MGter/xStreamGent/actions/runs/52557503703) 的 lint/type、Windows、Web E2E、Evals 四项通过；Linux 全量 3061 passed、25 skipped、2 failed。两项均在正常串行运行通过，较严格复现进一步暴露出 TUI 回调确实能在用户已滚动离开底部后拉回，故不能简单当作 flaky 隐藏。使用单次 guarded after-refresh 回调、在 callback 当下重新核对当前视图和跟随状态，并立即滚动避免嵌套延迟；旧 FollowChanged 不覆盖新状态。后台测试等齐 PID 文件和异步 stdout 行，再执行原进程超时/清理断言，不修改 timeout、不放松进程树验证。对应 AC-021/022，两个定向测试连续三轮全通过。
