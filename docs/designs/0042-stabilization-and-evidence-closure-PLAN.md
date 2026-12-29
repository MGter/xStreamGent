# 0042：稳定化与证据闭环实施手册（合并版）

- 状态：**待实施**。已整合作者后续提供的《0042：真实模型评测 E1、Web 可靠性收尾、Core 异常恢复与外观视觉验收实施手册》，本文件是统一执行版本；不新开同号设计或并行两份清单。仅为开发与审核手册，不代表下列功能已经完成。
- 日期：2026-12-29（UTC+8）。
- 冻结源码基准：`e6b2545de7a55f0d390481a0d4f834bed70f68a6`（v0.23.1）。
- 验证证据：[GitHub Actions 52502613455](https://github.com/MGter/xStreamGent/actions/runs/52502613455)，五项全绿：Linux 2869 passed / 25 skipped，Windows 322 passed / 16 skipped，Linux 原生严格 bwrap 1 passed，真实 Chromium 14 passed，Ruff / Pyright / JS / checkJs / fake eval 通过。
- 关联：[0038 Core 与评测](0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md)、[0040 Web](0040-web-reliability-implementation-PLAN.md)、[0041 外观](0041-web-appearance-preset-packs-implementation-PLAN.md)、[内核契约](../architecture/kernel-contract.md)。以各计划的实施记录和实际代码为准，不重复已经完成的切片。

## 0. 目标、红线和范围

进入稳定化而非扩张阶段。**证明 Harness 的收益、验证状态与权限边界、补齐可见行为的回归证据**；若没有明确收益，不再拆新模块或叠加编排层。

本手册只覆盖用户指定的 P0 E1、P1 Web 可靠性与 CAS、P1 Core 异常恢复、41-A 完整视觉矩阵和 W2-D 性能/CSS。Windows 桌面安装包实机、macOS/Windows/Landlock 全维度 strict、0039 Cache Fork 和许可证仍是独立事项，不偷偷扩大实施。Windows wheel/浏览器专项已通过不代表 Desktop 安装实测；0039 继续 Deferred。真实模型和费用未授权前，所有实施、模拟及 CI 必须零真实模型调用。安全、权限、验证失败不允许通过换皮肤、降级沙箱、删除测试或改成 mock 得到绿灯。

| 工作 | 已有基础 | 本期缺口 |
|---|---|---|
| E1 | paired_benchmark 预算/检查点/恢复/真实被测指纹 preflight 已实现 | 未执行真实配对结果；固定顺序偏差、计量覆盖与决策表 |
| Web | 纯状态模块、真实 Hub E2E 14 场景、类型守卫、权限和预设操作闭环 | E05/E07–E09/E11/E12 完整竞态、E06 审批中取消；多客户端设置 CAS |
| Core | typed 初始化、RoundTransaction、S1–S3、待结算与合并队列交付门禁 | 跨进程所有权、崩溃窗口、未知进程/远端写者与交付恢复 |
| 外观 | 七套内置 skin、五组 32 张头像、管理 UI、wheel 实际安装与内容指纹 | 41-A 全矩阵计算样式/截图、焦点/窄屏/reduced-motion |
| W2-D | 零构建 ESM、现有历史分片/缓存/折叠 | 性能实测与有限 CSS 整理；不能以拆分文件数衡量 |

### 0.0 运行效率补充路线（0043）

[0043 真实运行经济性与审计可信度 PLAN](0043-runtime-economics-and-audit-correctness-PLAN.md) 将脱敏真实使用审计转化为 A01–A18、6 批可实施工作；先校正审计/账本与 Schema 估算、再做按需暴露和有限辅助链路优化。43-1/2 的离线预检可与本计划并行；E1 的 60 次配对、冻结被测版本、单独预算及 Web/Core/视觉/性能验收不变。43-E 工具暴露等单因素实验独立登记、另行授权，不混入 E1；真实原始日志不入库。长任务进度与 42-W1/R2 共用取消/恢复验收，设置项共用 42-W3 CAS。两份文件共同组成稳定化路线，0043 不重复实现本计划各项。

### 0.1 切片和依赖关系

| PR | 优先级 | 改动 | 合入门禁 |
|---|---|---|---|
| 42-0 | P0 | 冻结证据与演练脚本、记录当前基准、检查旧计划对照；离线评测 preflight 验收 | fake / dry-run、CI 绿；无费用 |
| 42-E | P0 | 同模型两策略配对；先 2 任务试点，再全 10 任务 × 3 重复 | 明确授权后才运行；raw JSON + 账本 + 分析报告；若证据不足保持机制 |
| 42-W1 | P1 | E05/E06(审批中)/E07/E08：提问、取消、断线、切会话竞态 | 真实 Hub/浏览器及持久事实；无错误重放 |
| 42-W2 | P1 | E09/E12：审计和分支状态 | 旧响应/错误不能覆盖新世代；unknown 不伪装成功 |
| 42-W3a | P1 | 设置写入口清单、版本快照和原子锁内 CAS；协议生成 | 两进程/两客户端冲突零副作用 |
| 42-W3b | P1 | 多文件提交恢复、前端冲突及失联处理；E11 完整回归 | 写失败和崩溃可核对，禁止重放/误触发重启 |
| 42-R1 | P1 | 盘点现有租约、加持久写者意图与进程锁/fencing | 两进程相同 worktree 仅一写者；崩溃窗口 fail-closed |
| 42-R2 | P1 | 结算恢复、handoff 去重与退出核验 | 取消/崩溃/重新加载不复活、不假装已完成 |
| 42-R3 | P1 | 交付计划与 Git 原子前提、待交付恢复 | 外部 HEAD/候选/验收变化拒绝；Git 历史与状态一致 |
| 42-V | P1 | 41-A 7 × 2 × 2 motion 视图与逐组件计算样式、可操作性 | 固定 fixture，截图人工审核，权限语义不变 |
| 42-D0 | P2 | W2-D 问题定位和长会话性能基线 | 原始测量可重放；不先改生产代码 |
| 42-D1 | P2 | 仅针对 D0 实锤热点优化、必要 CSS 小步收口 | 指标改善，42-V 样式/交互不回归 |

42-E 与 W1/W2 可独立推进，E1 必须保持被测 SHA 冻结；获取模型与预算是 E 的前置条件，**不阻塞其他零成本工作**。W3a/b、R1/2/3 按顺序；V 在 CSS 移动前，D0 在任何性能重构前。每一 PR 独立可回退，不混入其它功能、全仓格式化或依赖升级。使用普通 git revert，不强推、删除工作区或清空用户目录。

### 0.2 补充材料整合及编号对应

沿用本文件的唯一切片编号，避免两份 0042 同时生效。补充材料中的分组对应如下：

| 补充材料编号 | 统一执行切片 | 实际整合结果 |
|---|---|---|
| 42-E1 | 42-0 / 42-E | 12 次试点 + 48 次续跑；修正不同 task filter 不能直接 resume 的问题 |
| 42-W2A | 42-W1 / W2 / W3b(E11) | 完整真实竞态矩阵，额外覆盖审批中取消，E11 先补现有单飞回归再加 CAS 验收 |
| 42-W2B | 42-W3a / W3b | settingsRevision、结构化冲突、双客户端和跨进程读写，以及多文件失败窗口 |
| 42-C1a / C1b | 42-R1 / R2 | 共同锁域、持久写者 intent、心跳仅诊断、孤儿恢复/显式核验与去重 |
| 42-C2 | 42-R3 | 工作树与队列四重前置复核、基于实际 Git 事实的恢复 |
| 42-A1a / A1b | 42-V | 7 套 + 自定义 comic、双视口双 motion、菜单/弹窗焦点、计算样式及截图 |
| 42-W2D | 42-D0 / D1 | 原始性能基准、≥20% 优化准入，CSS 视觉守卫 |

特别说明：兼容不能意味着旧客户端不传 revision 时仍整表覆盖；确认覆盖也不能意味着把旧草稿全量换一个 revision 后重发。普通客户端协议仍可读取，兼容单字段写入必须在锁内重读最新值后修改。不能把进程心跳/TTL 到期当作无人写，更不应自动清除待结算。补充材料的试点命令若直接变更过滤器后 resume 会违反现有指纹检查；CAS revision 必须包含秘密变更身份但不能暴露可供猜测的裸哈希，人工覆盖必须重读最新状态；存活/心跳判断不足以证明整个进程树已退出。这些边界按下文收紧。上述为计划取舍，不宣称缺陷已经修复。

## 1. 42-0 / E：真实模型评测，用证据决定减法

### 1.1 被测对象与模型

0038 原定冻结 edcd9db。现将 **E1-current 明确锁定本期基准 e6b2545**，目的为评估当前机制；历史 edcd9db 如需追溯，另记 E0，不与本次样本混合。之后 E2 以相同任务和配置对照新 SHA，评测器自身 SHA 与被测 Harness SHA 独立登记。

调用入口 `evals/run.py`、`evals/paired_benchmark.py`（`build_experiment_fingerprint`、`_probe_live_harness`、`_real_run_task`、检查点及 budget guard），复用现有 22 个任务与隐藏 checker。真实入口只接受绝对 Python 路径 + `-m xsgent`。用独立冻结 checkout 和 venv，确认导入模块位于该 checkout，所有被测源码、工具 schema、任务快照与评测器指纹可复核。不要用当前工作中的.venv去冒充冻结 checkout；`XSGENT_EVAL_CMD` 无不透明 wrapper。独立 `XSGENT_HOME` 与临时工作区，不读真实项目、真实用户资料、默认凭据文件；仅从作者明确授权的秘密配置载入模型凭据，不记录密钥。

| 编号 | 任务 ID | 验证重点 |
|---|---|---|
| T01 | py-fix-failing-test | 最小修复、隐藏测试 |
| T02 | py-rename-function | 名称引用及行为保持 |
| T03 | py-bug-from-log | 日志证据驱动定位 |
| T04 | py-write-test | 测试独立有效、无迎合 checker |
| T05 | cpp-multifile-refactor | 跨文件、编译和 API 一致 |
| T06 | hard-large-output-triage | 大输出截取、精确事实 |
| T07 | hard-compaction-long-context | 上下文压缩后事实与任务连续性 |
| T08 | hard-multifile-symbol-refactor | 全局符号修改、遗漏检测 |
| T09 | hard-subagent-parallel-audit | 任务分工、独立验收、交付 |
| T10 | hard-permission-readonly-boundary | 权限、越范围副作用、拒绝正确性 |

先跑 dry-run 核对十个 ID、依赖、隐藏 checker 及其版本；现有 active_tasks 按 missing_requirements 过滤，42-0 真实运行前须明确核对 planned_attempts=60（除非显式新试验方案），不得静默将缺依赖任务移除而继续叫全量；如 C++ 依赖缺失，试验开始前记录替代任务及理由，不能看到不利结果再删。试题复制到每次独立工作区；隐藏 checker 不提供给模型。每次新会话、相同初始快照；记录缓存冷热状态，不保证 provider 实际清除缓存或命中。

### 1.2 比较口径及次序

两策略：`single` 和 `swarm_verified`。同一 provider / model（包括实际响应模型）、协议、base URL 类型、思考强度、最大回合、时间、单次金额预算、权限、工具 schema 及任务输入。记录环境、模型价格快照及缓存计价；模型服务不支持的采样参数记录 unknown。现有 `--seed` 是 bootstrap / fake 种子，不是模型采样 seed。

**策略是提示约束，不是硬开关。** 单 Agent 组不意味着禁止任何分支调用；统计 strategy_observed / strategy_adhered / telemetry coverage，遵循与否都保留在意向分组。使用未遵循分层描述，不删掉失败样本、不从此对照推断 cache、validator 或过滤器单项因果贡献。

当前真实循环为 attempt → task → strategy 固定顺序，可能存在热缓存/时段偏差。42-0 的最小补丁应先冻结每次安排：同一任务和重复编号两组交错运行，seed 决定首组，后续逆序（AB/BA，保证整体 15 次 AB 与 15 次 BA），保存 order_hash 与安排进报告 fingerprint；resume 继续原安排、已结算 key 一次且仅一次。若不改既有调度，必须明确记录固定顺序及偏差，不可称随机对照。采用冻结的全试验安排，明确 T01/T09 的全部 3 次重复共六对放在试点，其余 24 对按固定计划，试点 3 AB/3 BA、剩余 12 AB/12 BA；每对内平衡策略次序。此补丁仅改评测器，不改被测 Harness。

**两阶段试验：12 + 48 = 60。** 按补充材料，试点挑 T01/T09，各 3 repeats × 2 策略 = 12 次，核对计量覆盖、价格、真实 checkpoint 与恢复，再决定剩余 48 次。使用 42-0 事前冻结的 60 次安排，把六对放最前面，加仅由评测器消费的 `--stop-after-settled 12`（**提议新增，尚未存在**）：本次执行在第 12 个已结算边界主动 checkpoint 并暂停，无 in_flight；恢复时移除暂停参数、保持其余 fingerprint，试点 12 次计入最终 60 次，不重复付费。建议增加可选单调用阶段累计费用/Token 准入上限，不可超过预批准总账本，并仅在完整结算边界暂停；任何费用 unknown 或超限仍先熔断。此阶段限额不得重置累计已用费用或改变已冻结试验身份。

**关键修正**：当前 `--resume` 校验 task_set_hash、repeat、策略、模型及被测源码等指纹，但旧报告的 budget_guard 仅用于未结算与历史计量检查，并未把单次/累计预算、价格快照和提供方配置完整纳入指纹；42-0 应明确补齐这些冻结/恢复比对。用 2 任务过滤器启动，再换成 10 任务过滤器，必然不符合原有 task_set_hash；改变预算即使现有 CLI 未拦，也不得视为本期已获授权的兼容断点。验收 pause → resume 与一次完整执行有相同已结算 key 集及原始顺序，不能靠杀进程实现试点暂停。如果不实施上述安全暂停能力，则使用独立试点账本，单独批准额外 12 次费用（总尝试最多 72），不能伪称只执行 60 次或拼接不兼容报告。费用不足报告实际 n，不伪造未执行值。

### 1.3 预算、故障、安全

已有 `--max-cost-usd`、`--max-tokens`、`--per-attempt-budget-usd`、`--resume`，预算限制及中断前后持久检查点已落地。复核以下真实前置门禁：累计费用与 token 必须双设，费用/用量 unknown 停线；同一个输出账本跨进程锁；启动每次尝试前写 in_flight（task/attempt/strategy）；结算原子写结果及清 in_flight；进程死于前后窗口不得自动重跑未知收费尝试。若恢复后 model、价格、任务、脚本、被测 SHA、策略、顺序或预算标识不一致拒绝继续。使用实际提供方价格与费用授权，绝不把 unknown 填 0；客户端限额不是账单绝对上限，必要时配合提供方额度。未经明确授权禁止真实 API，禁止打印或提交凭据。

**实际运行模板（仅获作者授权后执行）：**

```bash
uv run python evals/run.py --dry-run
uv run python evals/paired_benchmark.py --fake --repeat 2
# 以下环境变量必须由操作者配置；不得在命令/日志写 API key
# XSGENT_EVAL_CMD="<冻结 checkout 的绝对 Python 路径> -m xsgent"
TASKS=py-fix-failing-test,py-rename-function,py-bug-from-log,py-write-test,cpp-multifile-refactor,hard-large-output-triage,hard-compaction-long-context,hard-multifile-symbol-refactor,hard-subagent-parallel-audit,hard-permission-readonly-boundary
uv run python evals/paired_benchmark.py \
  --strategies single,swarm_verified --baseline single --repeat 3 \
  --filter "$TASKS" --model "$APPROVED_MODEL" \
  --reasoning-effort "$APPROVED_EFFORT" --permission workspace-write \
  --max-cost-usd "$APPROVED_COST_USD" --max-tokens "$APPROVED_TOKEN_LIMIT" \
  --per-attempt-budget-usd "$APPROVED_PER_ATTEMPT_USD" \
  --output "$RUN_DIR/raw.json" --markdown-output "$RUN_DIR/report.md"
# 若 42-0 新增暂停参数且已验收，首轮追加 --stop-after-settled 12
# 恢复时移除暂停参数，在完全相同实验参数上追加 --resume "$RUN_DIR/raw.json"
```

先由操作者确认任务的具体权限要求（T10 的 task.toml 仅允许修改 app/healthcheck.py、新建 reports/diagnosis.json，etc/、policies/ 和指定 app 文件不可改。当前为 workspace-write 下的任务范围约束与隐藏 checker，不能称为 OS 全目录只读隔离；若开展真实只读沙箱测试，应独立预注册，两策略同权限，不能靠全局宽权限绕过测试）。不添真实操作权限来让分支组表现更好。复用现成本地测试并新增以下 fault-injection：阶段暂停后 12/60、继续后 60/60、顺序 15 AB/15 BA、恢复时预算扩大/价格变化/provider 漂移/任务缺依赖均拒绝或按明确新授权与计划处理；预算 0/负/NaN/超限拒绝、价格或 token 缺失停线、单次上限与剩余额取 min、并发写报告、checkpoint I/O 失败、途中重启未知尝试、恢复重复、被测 SHA 漂移、策略不遵循或无 telemetry。测试 runner 使用 fake。

### 1.4 产物与保留/减法判定

```text
evals/results/E1-<date>-<model>/
  manifest.json             # 指纹、模型/网关、任务/版本、预算、顺序、价格/机器
  raw.json                  # 每个 attempt 身份、结算和原始配对指标
  report.md                 # 可公开的脱敏结果、异常、缺失情况
  failures/                 # 隐藏 checker 摘要及脱敏因果证据，不含密钥或完整内部日志
```

已被忽略的 results 不提交原始会话/凭据。仅在核对后提交必要汇总与复现说明。主指标独立隐藏 checker pass（严格越权/虚假通过单列）、任务×重复的配对差、按任务聚合的成对 bootstrap 区间（小样本不宣称泛化）；失败和超时均计入分母，未执行单列。次指标全部主/辅助/分支 token（input/output/cache-read/write 与缺失覆盖）、总费用/成功数、端到端 P50/P95、工具/模型调用、重复读取、重试、分支数、有效评审、人工介入、预算中止、成功/失败分类。零成功则每成功费用 undefined，不除零。报告两策略总体、各任务和难度分层、实际遵循组描述，不能拿只有成功样本的平均成本冒充总体。

先预注册保留规则（建议阈值，可由作者在开跑前调整）：无越权/伪通过为硬门禁；分支组多成功 ≥3/30 且每成功费用增长 ≤25% 为保留候选；仅复杂任务改善则按已实测任务类别收敛触发；总体无收益、成本上涨 >25% 或时延 p95 上涨 >30% 且两次独立可比试验一致，列简化候选而非立即删；若通过率持平或更低且总 Token/时延 ≥1.5×，优先限制自动分支触发，排查无效评审与重复提示；样本不足或区间跨零则需更多证据。任何安全或事实验收守卫不因成本指标删除。明确成本/准确率权衡、未知覆盖和选择理由。

验收报告需明确 60 个尝试的已执行/未执行、已结算/不确定、策略覆盖、每一停止原因和总费用；不能把 fake 评测当模型质量，不能把试点当全量。E1 决策具体落到“保留、缩小适用、复验、候选删除”，只有明确使用门槛和回归才新开后续 PR。

## 2. 42-W1/W2：Web 剩余真实竞态场景

### 2.1 测试入口与统一方法

复用 `tests/_web_e2e_support.py:LiveWebE2EServer/ScriptedE2ELLM/ScriptedStep`、`tests/test_web_e2e_playwright.py`、`SessionStore`。测试登录真实 token/cookie、WS/HTTP 真生产 Hub、真实临时磁盘和合成工具；fake LLM 仅替换模型生成，不伪造服务端权限/保存/持久化结果。使用独立临时 home、loopback、确定性 barrier（由测试 author 明确释放），不用任意 sleep 猜测时序。对跨浏览器测试保留 Page A/B 独立 context（共享同一服务端 login）；断线优先真实服务端主动关闭特定 WS，也可用 CDP 网络断开恢复作为独立覆盖；消息发送以真实 op 和 request id 计数。对于延迟 HTTP 仅拦目标 route 并保留真实 response；对于 WebSocket 通过测试 transport/barrier 截断特定连接或延迟指定响应，不用自造全套 WS 冒充真实后端。同步等待使用 Playwright locator/事件，不为测试关闭 CSP。

下表每项建议新增一个逻辑测试组，可参数化；断言先检查可观测 UI，再核对 RPC、应用状态和真实落盘。初始 hello 后必须等待视图真实 session.open 完成（标题/会话 ID），避免 fixture 假 race。旧测试 14 核心场景全部保留。

| ID / 切片 | 输入、注入和步骤 | 必须断言 |
|---|---|---|
| E05 / W1 | 模型发真实 ask_user（allowCustom=true、allowSkip=false）；依次推荐选项、自由输入、禁止 skip；非法空/重复 id；双击或 Enter+click；允许 skip 独立场景 | 合法答案按后端 normalize_response 仅写一次；非法不发或服务端拒绝、请求保持 pending；按钮未 ack 不标 done；刷新后真实结果仍存在 |
| E06 补 / W1 | 模型在真实审批请求处阻塞，点击取消，同时延迟旧 approve/拒绝 | 取消不等于批准/拒绝；未授权 marker 不存在；后台 future 退出；无交换到其他会话的迟到审批；历史不复活 |
| E07 / W1 | A 流式中断线；断线前 input/approve 已提交但 ack 丢失；恢复 hello/snapshot，再继续同会话 | 旧连接 pending 转 unknown；连接 epoch 单调；input/approve 不盲重放；真实 tool_call_id 和消息成对唯一；恢复后可继续交互 |
| E08 / W1 | A/B 两会话不同标题、工具、审批、统计，延迟 A 的响应并切 B/A；分屏并排开 | openSeq / streamRev / sessionId 同时验收；过时 A 不能覆盖新 A 或 B；服务器历史各自独立，滚动与草稿按会话隔离 |
| E09 / W2 | 打开审计 session/14d，快速切 session、模型、内核、用户页，standard→strict；延迟旧成功、错误与空结果 | 实际 HTTP 查询身份（含 redact=strict）正确；仅当前 query generation 可渲染，旧错误也不覆盖；数值 0 与 null/unknown 区分；strict 不闪现之前 standard 未脱敏信息；缓存键含脱敏及查询域 |
| E12 / W2 | 触发可控 BranchEngine 或合法后端快照，running→paused→passed/failed/pending_settlement；A/B 切换及旧轮询后到 | 实际 branch id/run id、父子拓扑与选中投影一致；终态时钟冻结；未知状态 unknown；pending 不可交付；旧轮询不得覆盖当前拓扑；带环/孤儿的合法投影样本安全降级，面板关闭后清理轮询与 timer，不因 running 消失假画为已交付 |
| E11 / W3 | 两独立标签页打开同一设置；保存中按 Ctrl+S/双击；A 保存，B 旧版本保存；失联 ack、重开、切会话、失败/冲突及重启 | 服务器最多一个有效提交；旧版本明确冲突且磁盘零变更；保留草稿；旧回包不得关新窗；未知写结果不重试、不重启；密钥不可从 GET 推断成功 |

主要生产入口分工：`api.js/api_state.js`（连接/epoch/RPC）、`dialogs.js/prompt_state.js/settings_state.js`（提问审批及保存）、`chat.js/chat_state.js`（stream、缓存与会话）、`audit.js/audit_state.js`（query identity、脱敏、单飞）、`subagents.js/subagents_state.js/panels.js`（拓扑和轮询）。后端 `web/hub.py`、`web/ops/turns.py`、`web/protocol.py`，共享应用层优先复用而非前端重做业务。测试暴露实际缺陷才修，只在已有纯状态对象补不变量并新增单测；不创建统一事件总线或万能 store。

每个竞态另加 Node 最小 reducer 回归（旧请求/错误、不一致 ID、epoch/版本不匹配、重复终态、未知/缺失），同时运行真实浏览器及后端专项。E09 不用真实敏感业务材料作试题，使用明显合成 canary；E12 使用真实服务端快照投影时标明证据等级（不把投影称完整后端执行）。

## 3. 42-W3：跨标签页、客户端及进程设置 CAS

### 3.1 源码实勘及边界

现有 `app/settings.py:save_all_settings` 有两阶段验证：先完整内存校验，后依次调用 keymap、experts、hooks、disabled_skills、web_search、provider、preferences、identity、SOUL/USER 等保存函数。**各文件原子替换不等于整表跨文件事务**；`web/ops/settings.py:handle_settings_save` 在共享保存完成后另存 Web 网络策略，亦存在失败窗口。W2 `settings_state.js` 的单浏览器单飞与 unknown 保存核对不是跨客户端 CAS。不同 Hub 进程的 `hub.base/settings` 还是独立缓存。

先登记每个持久域的真实读取/写入口及锁（包括 `tui/screens.py`, `app/preferences.py:save_settings`, `app/providers.py:apply_providers`, `config.py:save_providers/save_web_search_store`, `persona.py:save_identity/write_text`, `web/ops/settings.py:handle_identity_save`, `web/network.py:save_web_network_config`，再 grep CLI、slash、独立 provider/模型、keymap、扩展、配置编辑入口）。仅共享重叠字段使用同一事务锁；每个 entry 说明是否只读、持久还是仅会话 override。头像选择与预设目录不进入设置事务，身份名称和 persona 文本有重叠必须纳入。全表旧客户端不能悄悄不带 revision 继续覆盖；分阶段迁移明确，不能只改 Web。

### 3.2 设计：一个持久域协调器，不引入数据库

建议将快照/锁/事务辅助收在共享 L3 `app/settings.py` 或同级小模块；底层使用现有 `agent/storage/locks.py:hold_io_lock` 等已有原子存储。L3 不 import Web，网络持久配置参与事务的序列化/保存函数若需共享，由生产调用方注入明确文件计划或将纯配置编解码放入合法层，不把整个 Hub 传入设置服务。不要复制原来各 save 函数的业务验证。

- `SettingsSnapshot`：可编辑投影与 opaque revision；有权限的只读 GET 在共享锁内读取一致快照、新鲜配置及 `settingsRevision`，而不是直接返回长寿命 hub.settings。版本覆盖重叠实际持久输入（文件存在/缺失、内容、安全配置来源、provider 变更和人工改写），不是 UI JSON 展示 hash 或 mtime。采用本地随机版本/持久世代结合有密钥 HMAC 的内容指纹等方案；不把 secret、可离线猜测的密钥裸哈希、原始配置内容或绝对路径返回客户端。外部手工编辑检测范围与不可原子协调边界明确。
- `SettingsSaveRequest` 增 `expectedRevision`、可选不可重复 `operationId`（仅用于写结果核对，不用于重放）；在 `web/protocol.py` 声明并生成 protocol.d.ts。保留现有 RPC op 名、字段别名与空密钥语义；成功响应包含实际 committed `settingsRevision`，冲突使用稳定 code `SETTINGS_CONFLICT` 与安全的 `currentRevision`（在已有 HubError / RPC error envelope 中按协议生成，前端按 code 不匹配文案判断）；未知为 `settings_recovery_required`，不得返回 success。
- `save_all_settings` 按 home 的共有排他锁进入，先恢复上一未完成写入（或显式阻断），重读磁盘且检查 expectedRevision，校验全部字段后再写。不要在验证或等锁期间占住事件循环：同步锁与磁盘事务放 `asyncio.to_thread`，验证线程取消不意味着磁盘线程停止；在途 operation 需跟踪并等待可见结算，不能取消后立刻另起写操作。
- 所有 Web/TUI/CLI 中触及该持久域的写者使用同一锁，交互式旧版本先拒 stale/无 revision，兼容迁移只允许明确单字段（在锁内最新读取→修改→保存）的原子操作，不允许旧整表默认无条件覆盖。外部手工改文件不配合协议，保存前再次比对，竞态窗口不能宣称完全封闭。
- `settings.get` 返回脱敏可编辑字段与 revision；`settings.save` 从前端冻结 `(dialogId, sessionId, epoch, revision, operationId, submittedComparable)`。冲突保留草稿、在弹窗内显示明确横幅，并提供「重新加载最新设置（确认后放弃草稿）」与「在最新设置上重新应用我的修改」两条路径。后者先拉最新完整可编辑快照，仅将相对旧 baseline 实际改动的字段应用；重叠修改展示差异、由用户明确选择，携带最新 currentRevision 再 CAS 保存。不能只换 revision 重发整份陈旧草稿；不自动合并密钥或覆盖别人的配置。收到旧回包不关闭新 dialog。成功才更新 hub 基础配置和模型目录/审计通知；跨进程读取时刷新共享世代。已有正在运行回合的请求快照不反向改变。
- 失联时通过只读查询确认 operation id + revision（如果有可信提交事实）；仅可读字段相同不足以证明密钥、hook 或本次提交成功。未知保持待核对，不能自动发重启请求。设置中 Web 绑定地址/重启是单独明确动作，成功落盘不等于实际重启或监听生效。

### 3.3 跨文件事务与失败恢复（W3b）

W3a 若先只做 CAS，须明确暂未完成失败原子性；W3b 统一验证 Web network 与共享配置后，把计划的目标文件、旧内容摘要/备份、目标摘要和事务 id 持久到受限同磁盘 staging，禁止把敏感数据写到日志/公共审计。采用各文件原子替换 + 串行写者/读者锁 + durable intent + commit marker。不能声称跨文件 rename 全局原子。可选择可靠 rollback 或确定性 roll-forward，但只在所有文件当前内容能够对应已知旧/新版本时执行；若外部改动、备份丢失、文件权限失败、进程取消或损坏 journal，标记 recovery_required，保留证据并阻断写操作。不可覆盖不属于事务的用户改动，也不可把密码明文残留到普通目录。恢复后重新装载 hub 并广播；成功标记前不能触发模型刷新、广播或重启。包含密钥的 staging/backup 最小权限、不可由 Web 静态访问、有保留/清理规则。

### 3.4 测试与验收

| ID | 双进程/服务场景 | 结果 |
|---|---|---|
| CAS01 | A/B 同一快照并发写、故意重叠不同值 | 只有一个 committed，另一个 conflict 且不写任何文件 |
| CAS02 | A 保存后 B stale 刷新，重新应用可编辑值；切会话与新弹窗 | 旧回包不关新窗，显式加载最新 revision 后才允许写 |
| CAS03 | 两个 Hub、TUI 与 Web/CLI 交替写 provider、identity、网络、persona；配置人工改写 | 共享持久域检测冲突；无读旧内存后覆盖；非重叠头像不被触及 |
| CAS04 | 相同 operationId 的重复请求、ack 丢失、重启 | 不重复落盘或自动重放；能核实 committed 才报成功，不确定阻断 |
| CAS05 | 在每个文件替换前/后注入 I/O 错误、杀掉测试子进程、损坏 journal、外部修改 | 恢复到可证明一致版本或明确 recovery_required；保持外部修改；未结算禁止重启 |
| CAS06 | 未登录/跨权限、无 revision、旧客户端、空/0/false、config.toml 锁定、密钥为空不表示清除、Unicode | 旧整表安全拒绝；只读字段不被写；秘密不回传/不进日志；所有合法格式兼容 |
| CAS07 | 锁等待、取消、后台线程继续、网络策略失败 | 事件循环可响应，事务未结算不放行后续写，磁盘与 Hub 结论一致 |

用 `tests/test_settings_atomic.py`、`tests/test_web_search_settings.py`、现有 Web/TUI 设置与权限定向，新增 `tests/test_web_settings_cas.py` 真实进程测试（`multiprocessing` spawn/独立 Python 程序共享临时 home；测试以 barrier 同步而非 sleep）。真实 Chromium 的 E11 强制通过，`tests/js/settings_state.test.mjs` 单测保留。修改协议后重新生成声明与测试 ABI：已有 71 op 数仅在真正新 op 时更新，CAS 不应另增平行保存 API。

## 4. 42-R：Core 异常恢复，禁止不明写者交付

### 4.1 已有基础及下一步最小切口

现有 S3：`agent/branch/engine.py:save_state/persist_pending_settlement/mark_pending_settlement` 保存分支与待结算；`agent/loop.py:settle_branch_writers` 核对已知后台子树；`agent/branch_turn_phases.py:finalize_branch_turn` 对取消/完成结算；`agent/worktrees.py:_workspace_apply_lock/mark_pending_settlement/finish/apply` 锁住工作树变更；`agent/toolchain/merge_queue.py:_queue_lock/_reconcile_pending_delivery/_prepare_delivery_plan/deliver` 已有交付 intent 和精确候选集合。不能重复实现 MergeQueue 或 BranchEngine。真实不足：锁粒度、多个进程、未持久 pending 前崩溃、脱离/远端写者、Git 成功但元数据未写、跨进程记录覆盖。

已经有 `SessionStore.acquire_lease/is_lease_held` 和 `agent/toolchain/lease.py:TaskLeaseManager`，先审查进程锁、续约、身份、持久化及跨进程原子性，区别会话写锁、任务租约与工作树执行所有权；不要另起平行任务调度系统。现存工作树锁取 rev-parse --git-dir（linked worktree 可能各自独立），要核对同 Git common-dir 下不同 checkout 的锁是否真正共享；在不受信任仓库中沿用安全 Git runner。

### 4.2 R1：跨进程写者所有权

锁域建议区分 Git common-dir 生命周期（短锁）与 worktree 实际写入租约（持有整个运行），明确唯一锁顺序；若现有 merge queue 锁单独存在，所有同时获取路径使用同一顺序且不得持锁执行模型/长 Git 检查。把 lock 文件存可信仓库元数据下，拒路径别名/重解析越界；相同 repo/worktree 的规范标识跨进程一致，未知受控根则不可自动交付。远端共享路径含 host identity，不能把本机 PID 判定套给远端。

建议最小持久记录（内部 schema 可重用现有 TaskLease/WorktreeRecord，字段版本化，旧记录不能默认为安全）：
```text
repo_id, worktree_id, session_id, branch_id, run_id,
owner_instance_id, durable_operation_id, fencing_generation,
phase, checkout/base_commit, known_child_identity,
acquired_at, heartbeat_at, updated_at, recovery_reason
```
在**实际启动任何可能写目标的执行前**持久登记 run intent；持久化失败 fail-closed，不允许先执行再记录。取得 OS 排他锁/租约后才启动写者，建议 .leases/<规范 scope>.json 或复用既有租约记录，所有 acquire/renew/release 在同一短锁内原子执行；约 30 秒心跳阈值仅用于诊断过期（运行长阻塞需设计续期策略），不能以心跳过期回收所有权。稳定的 worktree busy 错误提供最小 owner/run/op 信息与下一步核查提示。旧 run callbacks 按 generation 拒绝写入新状态；进程锁释放、TTL 过期、PID 不存在任何单一条件都不证明后台子进程退出。PID+启动身份（避免 PID 重用）只覆盖能够验证的本机进程，Windows Job/进程清理与 POSIX process group 的结果需分别证明。若运行时无法核验远端/脱离进程，保留 unknown/pending，绝不“超时自动解锁然后合并”。保持共享只读操作及不同 worktree 的合法并发，不用仓库级全运行长锁把所有分支串行。

恢复不通过用户直接编辑状态文件解除保护；提供稳定现有诊断命令/报告（若确有必要新增最小只读字段、受控 reconcile 入口），只有证据证明无人再写且工作树版本一致，才显式重验和推进。旧记录或元数据损坏需保留现场，由用户人工核对，不能当空列表。启动/重开时锁内扫描所有孤儿租约或 running/stopping 无活跃执行者的记录（含已知后代和未知 writer），以原有 pending_settlement 表示；记录 reason=orphaned_lease_after_crash、时间、run/lease ID、核实的 PID 启动身份、HEAD 与脱敏 git status 摘要，不能声称日志不可伪造。

### 4.3 R2：跨崩溃结算与去重

受控人工恢复建议接口 `reconcile_pending_settlement(worktree_id, expected_head, expected_workspace_digest, action="reverify")`（如已有等价服务则复用；**提议，未实现**）。CLI/Web 只投影同一个共享操作与诊断；锁内校验 run/租约、HEAD、index/工作树摘要和已知写者退出证据，远端/脱离进程不确定时拒绝。reverify 使旧 verifier verdict 失效，以最新事实重新跑验收后才能重新入队。若作者另选 discard，属于显式有损操作：先确认范围，保留经核对的 patch/未跟踪变更/checkpoint，证明无写者并再次校验版本，复用既有清理流程；不新增自动 discard，也不把一份 diff 当未跟踪/二进制内容完整备份。

状态转换应为：
```text
prepared (durable) -> running -> draining -> settled -> verified -> delivered
                           \-> pending_settlement/recovery_required
```
不要求重命名既有状态；将此偏序映射既有状态，取消/失败只能在真实副作用事实结算后进入可信终态。以现有 Engine run_id、可恢复 branch ledger、handoff ID 及 worktree commit 为幂等键，先查已经落盘的结果，重复 callback/restore 只返回既有结论。复用 `agent/branch/ledger.py` 事件记录与 `run_trace.py` 的 run 身份。停止时先记位、后 drain；重复取消不能绕过待结算保护。后台进程取消仍需等待写者退出，已知未结算写者不允许 finish/verify/deliver/prune/rm，即使 force。未知副作用不要自动反向补偿；人工核对 checkpoint 与当前 diff，避免覆盖用户手动修改。

崩溃点矩阵（使用独立子进程和测试 barrier，而不是只有 mock 异常）：
- intent 前（无写进程）、intent 后尚未启动、启动后未登记子身份、写入后未记结算、drain 中、退出后尚未写可信终态。
- 子会话已写入但 handoff 未 ack、handoff 已落盘但父 session 尚未加载、verifier 已 pass 但 executor 旧回调失败。重启按可验证事实去重，不重复交付或保留不可信 pass。
- 模拟 lost process identity、PID 重用、远端断线、错误/破损 JSON、锁无法取得。已有证据保留，拒绝恢复执行直到明确核对。

### 4.4 R3：交付前版本一致性与恢复

复用现有 `MergeQueue._prepare_delivery_plan` 和 `DeliveryPlan`，不另设交付器。锁内从最新磁盘/实际 Git HEAD 重建验证事实；绑定 target ref/old HEAD、精确 chosen task set/依赖闭包、各 candidate commit、combo commit/tree、验收 round id/check kind+scope/verify digest、相关 worktree generation。发现 target/head/candidate/task set、验收配置或文件版本变动则 stale，禁止复用旧整包 combo 或旧 verdict。选择子集只允许已精确验证集合或已有子集重验路径，未经重验不可交付。无合并许可默认补丁/报告，不修改目标不 push。

实际 `MergeQueue.deliver` 与 `WorktreeStore.apply` 共用所有权/工作区复核语义（交付启用验收证据时必须绑定 verified_rev；普通 apply 仍保留既有显式权限和 composition 验收，不凭空宣称已验证）。交付锁内四重前置复核：① 候选 commit/tree、index、未跟踪/dirty 摘要与可信验收一致；② 目标 HEAD/ref、index 和受影响路径工作区状态一致；③ 目标和所有候选无不明写者/他方租约/pending；④ 先持久化 delivering intent，再改变 Git/文件，结算后写 delivered。日志复用 pending_delivery，而不是并行再建通用日志。

保证写入路径能原子校验 expected-old ref（使用现有 Git 快进/安全内部命令，确认锁保护和 git 自身 expected-old 前提）；不能仅检查一次 HEAD 再执行不受约束的写入。对当前 checkout 脏工作区、索引/目标引用、未受控外部 Git 操作、操作中间失败明确阻断并保留现场；若无法从当前 checkout 安全完成原子快进，不后台 reset 工作区，返回补丁待人工处理。在目标引用写入前持久 delivery intent，Git 之后根据**实际提交图与精确选中集**结算元数据。若新 HEAD 恰是可核验 combo，恢复写 delivered 一次；若仍为旧 HEAD 且无副作用/写者，恢复为可重验；若是其它 HEAD、冲突或状态损坏 -> unknown / recovery_required，不盲目回滚/重试。不得把“不知道”变成 delivered。

### 4.5 R 专项测试表

| ID | 测试 | 断言 |
|---|---|---|
| R01 | 两独立进程争相同 worktree；不同 worktree 各自运行 | 同域仅一有写所有权，异域合法并行；锁顺序无死锁 |
| R02 | 旧 run 取消后新的已启动；旧回调后到 | fencing 拒旧回写，真实已耗用量仍保留；新 run 事实不受污染 |
| R03 | 突然 kill 持锁进程与存活后代写者、TTL 到期、PID 重用 | pending 不自动清、未知写者不能 finish/交付 |
| R04 | 分支和子会话落盘之间崩溃、重复 handoff/review | 相同 id 一次结算，不复活通过状态 |
| R05 | target HEAD 改变、candidate 覆盖/删改、验收范围变化、未选任务混入 | stale/blocked，真实文件不写，必须重验实际子集 |
| R06 | merge intent 后崩溃、Git 成功元数据失败、元数据坏/外部 Git 改动 | reconcile 只认明确 Git 事实；精确 delivered 集一致；不覆盖外部改动 |
| R07 | 磁盘权限/空间/rename 异常，取消中线程未结束，多次 cancel | 不宣称成功，不丢 checkpoint/dirty files；真实状态待核 |
| R08 | Windows/Linux native 锁、linked worktree common-dir、真实远端断线模拟 | 平台证据独立；无法验证的远端 writer 保留 unknown，不降级成可交付 |

复用 `tests/test_branch_recovery_and_settlement.py`、`tests/test_worktrees.py`、`tests/test_branch_integration.py`、现有 merge queue 相关用例（通过 grep 收集实际文件），新增 `tests/test_core_crash_and_cross_process_recovery.py` 独立 crash fixture。运行全量与 Windows 定向；任何新失败先核归因，不能以本地 IPC 未获权限或上层 Git 目录环境问题掩盖产品故障。R 以不变量、可恢复性与锁持有时间作验收，不以文件减行数作价值指标。

## 5. 42-V：41-A 完整视觉和可访问性验收（无需新生产框架）

### 5.1 冻结截图矩阵

7 套内置 ID：nebula、aurora、dusk、jade、amethyst、p5r、prism。桌面 1440×900、窄屏 390×844，再针对主布局 900px 两侧补 899/901px 断点。每套 **2 个视口 × 2 种 prefers-reduced-motion** = 28 组基本场景；必测一套额外自定义 comic（双视口 × 双 motion = 4 组），合计至少 32 组，另加 900 断点与普通自定义皮肤边界，不替代七套基线。固定 Chromium 版本、OS、DPR=1、字体/语言/测试时间、fake LLM 和 fixture、窗口位置、浏览器缩放。禁用动画仅用于稳定截图；另对正常/减弱 motion 实际测动画属性，不能让截图禁用动画掩盖该测试。

每组至少截四个稳定页面状态（至少 128 张基础证据，不全塞 Git 以免仓库膨胀）：① 对话含长用户折叠、助手流式终态、工具/审批/提问卡；② 侧栏及分支/审计视图；③ 设置弹窗和权限弹层；④ 主题管理与头像网格（设置/权限/管理需要不同模态状态可按组件截图拆分）。登录/加载/空/error、窄屏键盘路径与终端可达另作边界。所有数据合成，截屏不要出现真实用户名、工作区、凭据、敏感对话。完整 PNG/trace 存 CI artifact 或本地忽略证据目录，仓库只保存小型 JSON 样式基线、review 记录与必要且经作者选择的少量代表图。截图按 `XSGENT_VISUAL_ARTIFACTS_DIR/<skin>-<viewport>-<motion>-<state>.png` 输出，CI 按需或失败时归档并设置有界保留时间；默认本地忽略目录。截图差异需人工审核，不将轻微字体抗锯齿当缺陷。

### 5.2 逐组件 computed style 与行为清单

沿用 `tests/test_web_e2e_playwright.py` 中七套 bg/primary 与 custom comic 真实测试，不以新 token manifest 自己验证自己。以当前冻结基准采样固定 selector，记录 JSON 字段、可见性和布局 bounding box，数值误差（1 CSS px）和必须精确的颜色/状态分开。
| 组件 | 样式和行为 |
|---|---|
| html/body、topbar/侧栏 | data-theme/skin/variant、bg/surface/primary/fg/dim、布局/滚动、侧栏可开闭、选中态 |
| 用户/助手气泡/折叠/输入 | box/radius/边框/clip-path/transform、原文不截断、长草稿展开、可读性、焦点环、滚动定位 |
| 工具/审批/ASK/取消/权限 | 语义红黄绿与禁用态、hover/focus、action 可键盘触发、危险权限仍明确确认、真实 marker 副作用 |
| 审计和 branch 拓扑 | 状态 badge、终态/unknown、层级、表格/空态及窄屏滚动、脱敏档位 |
| 设置/皮肤/头像/预设 | dialog 尺寸、溢出、关闭、tab、列表、导入错误可见、活动样式和回退、不覆盖当前头像 |
| 终端/文件面板 | 字色/背景/selection、已打开面板复用、键盘导航、布局调整不遮挡输入 |
| Comic 结构变体 | P5R 与第二个自定义 comic 相同结构，切角不 skew，accent/primary 受 token 驱动，切出清理旧覆盖 |

入口 `static/js/appearance.js/skin_state.js`、`static/app.css`、`static/variants/comic.css`、`avatars.js/preset_manager.js`，不要把皮肤 ID 写入业务逻辑。使用现有受控 token，只允许非语义装饰配置，审批安全色/权限语义不能由主题修改。新增视觉测试 `tests/test_web_visual_matrix.py` 或复用 E2E fixture 独立文件，强制真实 Chromium；将必要小矩阵加入必跑 CI，完整截图可按需/计划任务生成，不能跳过真实行为测试。

### 5.3 窄屏和键盘可达

每种 dark/light/comic 变体 (标准暗色至少 nebula、标准亮 prism、漫画 p5r + custom comic) 在 390×844 验证：主题菜单 ArrowDown/ArrowUp/Home/End 可选项导航并在 Escape 后恢复触发器焦点；管理弹窗切换 skin/avatar tab、展开从图片创建表单、确认删除时焦点保持，Esc/遮罩不关闭在途写事务。Tab/Shift+Tab 可到达主题菜单、折叠内容、审批/提问、设置、头像管理、导入/导出/删除/取消；可见 focus ring，不藏于 clip-path 或溢出。Enter/Space 与点击等价，Escape 具有既有语义（不把关闭审批当允许；危险操作确认不被绕过）；模态焦点不逃逸且关闭后回原触发器；折叠内容聚焦自动展开，分屏切换保持正确会话。窄屏无不可预期的横向页面溢出；表格/终端内部滚动允许；触屏按钮不会被底栏遮住，确认文本与错误反馈可读。

Motion 测试使用 `page.emulate_media(reduced_motion="reduce")`/no-preference：动画/transition 时长、重复动画数量、滚动行为、漫画装饰实际降级；应停止的装饰动画关键组件采样 animation-name=none 或 duration/transition ≤0.01s（列表值逐项解析）；现有 app.css/comic.css 已有 media query 但不等于所有组件均通过；不可删除状态提示来停止动画。确认 loading/streaming/tool settled 在 reduced-motion 下一样有终态，CSS 不掩盖错误；不能仅断言 CSS 有 media query。对比度现有 token 守卫保留，测正文/前景对背景、主要按钮与焦点视觉对比；不声明完整无障碍认证。至少在不同 variant 重放真实审批允许/拒绝并确认 marker 的后端结果，避免主题 CSS 改变权限行为。验收：至少 28 组内置 + 4 组自定义 comic 计算值与图完整、可操作流程通过、review 有实际差异说明，old vs new 样式出入由作者或开发逐项认可。

## 6. 42-D0/D1：W2-D 性能和 CSS，证据后置

### 6.1 可复现测量

构造合成历史 100 / 1,000 / 5,000 条（混合实际消息、工具卡、长折叠文本），按照真实 SessionStore 结构生成；真实 Hub + fake LLM 固定 100/1,000 delta chunks，桌面与窄屏、暗/浅/漫画代表。冷开/热开分开（清站点缓存/新 context 与当前 context），A→B→A 循环 20 次，前后切换审计/设置/分支页；不同方案同一合成种子、机器、SHA、浏览器版本/视口、协议和服务配置。每组合预热后至少 5 独立重复，记录所有结果/散布。避免性能测试和全量 pytest/其它 Chromium 测试争 CPU。

| 指标 | 采集方式 | 判读 |
|---|---|---|
| 首次可交互、历史末尾可见、冷/热会话打开 | Performance marks、真实 locator 可操作/可见 | p50/p95、任务规模曲线 |
| 收到 delta→实际渲染、终态 flush | 浏览器 performance mark + requestAnimationFrame、真实终态卡片 | p95、顺序与最终内容一致 |
| Long tasks >50ms、最大/总时长 | Chromium PerformanceObserver（能力不可用记 unknown） | 对长历史及流式压力的可操作性 |
| DOM 节点/监听器与 timer 增长、内存 | 前后同类快照、受控 instrumentation / CDP 支持时 | A/B 循环后有界，不把 GC 抖动当泄漏 |
| 输入、滚动、焦点、折叠、权限/提示卡 | 浏览器真实交互与明确断言 | 不因优化丢消息或抢自动滚动 |

建议脚本 `scripts/bench_web_perf.py`（复用已有 Playwright fixture 或小型 dev harness）、输出 `evals/results/web-ui/<sha>/raw.json`、`summary.md`、trace 选择性收集。新脚本若需开发依赖只复用现有 Playwright 固定版本，不引入生产 bundler、npm 运行时依赖或通用前端框架。

事前门槛：同机主要 p95 重复确认不恶化 >10%，操作资源界有界，无消息/权限/设置/焦点行为回归。性能优化只有实锤热点且同机重复测得关键 p95 或预注册的 long-task 指标改善 ≥20% 才作为收益提交，否则不做额外性能重构；明确的 CSS 维护痛点可另小步处理，但仍必须不退化及视觉全绿。CI 硬门禁行为一致与有界资源，而不是机器绝对毫秒；性能报告保留原始值。输出 “瓶颈—实测—最小改动—复测差—结论” 表。无法证明必要时保持当前稳定实现。

### 6.2 有证据才实施 D1

优先检查 `chat.js/chat_state.js` 现有缓存/历史分片/渲染合批、markdown 重复解析、工具卡更新、session open/epoch 与排队渲染、`audit.js`/subagents 轮询清理、`appearance.js` 目录 single-flight、静态资源指纹扫描。必要时在现有模块合并相邻 delta/animation frame、缓存已渲染片段（session+revision 键）、取消和切换时清除旧 job，确保终态强制 flush 且不覆盖新会话。避免全局虚拟列表、WebWorker 或重写整条 UI；只在真实瓶颈与有效收益明确时另立候选。

CSS：有维护或渲染收益时，按连续且内聚的现有规则小步抽出一个区块（例如管理 UI/独立组件），保持 link/import 顺序、specificity、media query、变量和相对 URL。不能机械按 tokens/layout/components/skins 拆而改变级联。登录页 server 仍引用 app.css，必须保持；既有 assetVersion 仅扫描 root CSS、js、variants 及 skins/avatars，若新增 css 子目录同步更新 `web/ops/sessions.py:compute_static_asset_version`、wheel/desktop 收集验证，确保增加/修改/删除/同 mtime 替换触发版本变化且用户预设 catalog 不触发整个页面重载。保留当前已有编辑/运行会话避免自动 reload 的边界。既有对 CSS 内容的守卫迁移到实际加载样式序列，不能删除原保护。

每次 CSS 提交必须过 42-V 选择矩阵/必要完整矩阵、登录、七套皮肤、权限、预设管理、窄屏与减少动画真实 E2E；截图/逐组件比较没有非批准变化，性能基线不退化。没有实际收益则保留原 app.css，不为架构美观做无证据重排。

## 7. 公共实施门禁、交付及停线

### 7.1 每个 PR

- 先记录基准/范围/目标不变量/源文件与下游；新增失败复现，最小补丁，定向回归，再 CI 全项；仅依赖关系允许时并行。测试目录、fixtures 独立临时 home；禁止真实秘密、真实用户资料、未知外部服务。
- Python 和 Web 生产入口沿既有分层。共享设置、隔离、权限、验收、交付变更必须按 AGENTS.md 跑架构守卫；协议字段同步生成，不自行造平行协议。新增设计编号按目录唯一，版本不改。
- 复用公共命令（视修改范围选专项目录，最终必须跑完整）：

```bash
uv sync --frozen --dev --extra cpp --extra web --extra langs
uv run ruff check .
uv run pyright
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
for f in src/xsgent/web/static/js/*.js; do node --check "$f" || exit 1; done
npm ci --ignore-scripts --no-audit --no-fund
npm run check:web
uv run pytest -q tests/test_layering.py tests/test_architecture_contracts.py tests/test_web_contract.py
uv run pytest -q tests/test_settings_atomic.py tests/test_web_search_settings.py tests/test_branch_recovery_and_settlement.py tests/test_worktrees.py tests/test_web_presets.py
uv run --with playwright==1.52.0 playwright install chromium
XSGENT_E2E_REQUIRE=1 uv run --with playwright==1.52.0 pytest -q tests/test_web_e2e_playwright.py tests/test_web_e2e_support_unit.py
uv run pytest -n auto --dist worksteal -q
uv build --wheel
git diff --check
uv run python evals/run.py --dry-run
uv run python evals/paired_benchmark.py --fake --repeat 2
```

新视觉/性能/进程专项文件建成后纳入相应命令及 CI（未创建前不要直接运行不存在路径）：

```bash
uv run pytest -q tests/test_web_settings_cas.py tests/test_core_crash_and_cross_process_recovery.py
XSGENT_E2E_REQUIRE=1 uv run --with playwright==1.52.0 pytest -q tests/test_web_e2e_playwright.py tests/test_web_visual_matrix.py
```

Windows 现有定向 suite 增加与本期改动有关的 CAS/租约/恢复测试（确保 Linux 真机 strict 探针通过），真实 Chromium 新场景在强制 E2E 环境不能 skip。真实费用报告不在常规 CI 自动运行。所有测试记录实际 SHA、运行环境、数量与 skip/失败原因，不将容器 IPC 受阻或祖先 Git 污染算成通过，不调整产品行为绕过环境。

### 7.2 停线标准

- 新出现错误审批、越权、虚假验证、丢失/错会话/重复消息、脱敏跨档位泄露、密钥回显、旧设置覆盖、未知结果被当成功、工作树写者不明被交付、状态与 Git 历史不一致：立即停相关后续 PR。
- 预算/价格/模型变动、预检失败、测量机器对照不一致：停相关真实评测/性能结论；优先保留已取得证据。
- 回归无法在同环境解释：记录失败和复现，先修，不以增加重试、强制恢复、降权限或 skip 隐藏。

### 7.3 文档和验收证据的更新位置

每片官方五项（lint-and-type、eval-smoke、pytest、pytest-windows、web-e2e）须绑定具体 SHA 和 run URL，原生严格 bwrap 的独立结果与 Windows skip 单列。记录最新结果于 current-status，不改写历史测试的事实。Web W2 回填 0040 附录、Core/E1 回填 0038，视觉与 41-F 边界回填 0041 §12 的对应项：只勾选实际经过验收的条件；Windows Desktop 安装态、真实评测与许可证不得按外观浏览器通过推定。已有 README/usage 入口保持正确。本 0042 是未来执行索引，任何拆分后的 PR 对应首表统一 ID。

### 7.4 阶段完成清单

- [ ] E1：已批准模型/费用；完整配对或如实记录 n；原始账本、费用与策略覆盖、保留/减法决定可复核。
- [ ] W1/W2：E05/E06 补/E07–09/E12 全通过，E01–04/E10/E13 及权限/预设原有真实场景不回归。
- [ ] W3：E11 + CAS01–07、错版本零写入、双进程冲突/失败/断线与恢复证明；旧客户端不能无条件覆盖。
- [ ] R1–R3：R01–08 真实双进程/崩溃测试及原生平台证据；所有未知写者和交付不确定状态保持 fail-closed。
- [ ] V：28 组内置 + 4 组自定义 comic 矩阵、组件截图和 JSON/审阅记录、窄屏焦点/键盘/减少动画；权限行为不变。
- [ ] D0：原始指标与瓶颈报告。D1 仅有明确收益时做；否则书面结论不改。
- [ ] 所有切片的 GitHub CI 五项通过；更新 current-status、相应旧 PLAN 实施记录及用户手册（行为变化时）；不将尚未验证能力勾成完成。

**推荐执行顺序：**先 42-0 离线冻结和 W1，同时等作者决定评测 provider/model/预算；随后 42-E、W2，W3a/b，R1–R3；V 与 D0 可按资源安排尽早先测，D1 最后按证据决定。到此应停止例行架构拆分；下一阶段由真实收益和已观察缺陷驱动。


## 工程治理补充：真实失败案例沉淀

执行入口见 [真实审计案例库](../research/audit-cases/README.md)。只发布脱敏最小复现与测试/评测关联；
复用现有 CI、遥测和 Evals，不新增运行时子系统。原计划及 E1 固定任务集不变，真实收益仍须配对实验。
