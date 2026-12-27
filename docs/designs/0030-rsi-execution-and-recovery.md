# 0030 RSI 执行优化与超时恢复设计书

2026-12-27 · 已实施（A0–A6、B1–B3、C1–3），全部新增策略开关默认 `off`，保留既有运行时默认值。基线为 `d344e58` / `0.23.0` 加当前工作区的 RSI 口径修复。实施前记录提交 `d344e58df5cb9bc94719f12534504465bad441b8` 与工作区差异指纹 `1be65bdfb3504967b6c3a34759baf795704e8d3c04e65c920c42b24f29476efd`。

关联 [0024 工程范式](0024-agent-engineering-paradigms.md)、[0028 可信 Harness](0028-trustworthy-harness-engineering.md)、[0043 已实施边界](../decisions/0043-trustworthy-harness-verification-implementation.md)。下文路径以 `src/xsgent/` 为起点，标有“拟增”的文件、字段和行为均待实现。

## 1. 执行决策

首个交付物是可复现的超时归因和接管演练。先让一次超时能回答“停在哪里、留下什么、谁接手、最终是否验证和合入”，再试验更改预算。另开独立小改动验证文件状态提示和读取分页。模型路由重试与分支续期不在同一实验开启。

| 原建议 | 裁决 | 依据及替代措施 |
|---|---|---|
| 用长推理解释 14 次分支超时 | 单步保护提前到 P0，因果假设暂不成立 | 两次超过 10 分钟的请求都在正常完成的用户回合。超时组 705 次请求中最长 208.843 秒。300 秒阈值对这组历史请求命中 0 次。分别治理请求停滞与多轮累计耗时 |
| 取消 1200 秒上限并自动加 600 秒 | 保留现有硬上限 | 显式短期限、父预算、全局预算及 verifier 上限优先。仅在独立配置明确放宽时试验一次续期 |
| 19.49% 输出全部算损失 | 改为超时暴露量 | 14 个回合均有成功编辑，至少一个工作树有后续合入记录。未观察到合入的部分保持未知 |
| 1561 次重复读、47 次虚假完成直接作为硬门禁 | 先分解和抽检 | 前者混合读取事件和未观察到后续使用的文件，后者按任务标记。分别建立精确重读率、宣称与验证证据的一致性指标 |
| 全局降档、自动换模型、`full=true` 无上限 | 暂缓 | 先测路由、缓存、权限和质量。长读取可连续取回全文，仍受单页上限和工作区权限约束 |
| 降低用户接受度未知率 | 不设此目标 | 用户未反馈就保留未知。插话分类独立评估，不据此制造满意度 |

## 2. 固定基线和证据强度

北京时间 `[2026-12-25 10:12:42, 2026-12-27 10:12:42)`。按事件时间纳入含临时、归档和子代理在内的 148 个会话。5395 次请求，11493 次工具执行，326 个结束回合，另有 1 个未结束。总输入 795579250，缓存 760666758，未缓存 34912492，输出 5873014，其中推理 2943724。推理不再加到输出。按 `llm/call` 自身用量统计，排除父端 `branch/usage` 重复计量。42 次取消请求和 6 次错误请求无用量，计入请求分母并报告缺失，金额未知。

### 2.1 超时与单步延迟

- 52 个取消回合中 14 个超时、6 个分支停止、32 个未知（用户回合 25、子代理 7）。历史关联按子会话、前后 5 秒、唯一匹配，属于推断。46 个晚取消与原因正交。任务拒绝 44 → 1，R18 从 8 会话 40 次变为 6 会话 22 次。原来的 44 是规则推断，显式点踩一直只有 1 次。
- 14/106 个子回合在约 1200 秒结束，12 个集中在两个父会话。成功的 `edit_file` / `multi_edit` 调用 229 次，不证明变更正确或仍被使用。该组未缓存输入 4372708（12.52%）、输出 1144395（19.49%）、推理 626585（21.29%）。均为 `group/swam`，来自 0.11.0、0.14.0、0.16.1。
- 按 `turn/completed.timing_ms` 累计墙钟 16800 秒，模型 11797.4 秒（70.22%），工具墙钟 4063.8 秒（24.19%），审批等待 0。模型中首 Token 等待 4838.9 秒、推理 4657.7 秒、生成 2298.9 秒。保留未归因差额，不能用并行工具耗时之和补齐。相同模型、版本集合、无指定专家的 18 个完成样本与 14 个超时样本的请求中位数为 18 和 47.5。任务难度未配平，且按结果分组有选择偏差。47.5 不能当作全部实现任务的基线。
- 超时组 696 次成功、9 次取消，均有耗时，最长 `c9fca4` 208843 ms。全窗 30 次推理 ≥8000 Token，超时组占 9 次。`20261226-175948-f3f973` 第 2 步总耗时 1157758 ms、推理 1142187 ms。`20261226-200914-03002e` 第 10 步总耗时 667921 ms、推理 352527 ms、生成 309753 ms。`20261226-230339-0ef029` 第 7 步推理 32768 Token 后发出两次 grep，该子回合完成。总耗时、推理时长和无流量停顿分别采集。
- 路由错误按错误请求 / 全部请求计算。`auto/gpt-6.3-astra` 5/295（约 1.69%，4 次 429、1 次过载），`group/swam` 1/4499（约 0.02%，回复提前结束），`codex/gpt-6.3-astra` 0/601。路由名不能定位底层供应商。优先故障注入，避免由 6 个样本推导永久路由偏好。

### 2.2 读取、缓存和交付

| 指标 | 历史观测 | 用途 |
|---|---|---|
| R11 非命令输出 >12000 字符 | 93 会话，116 个会话内工具种类计数修正为 495 次调用 | `read_file` 454/495，子代理 372/454。其中显式 limit 超限 234/2335，缺省 limit 超限 220/664。重点测单次返回量与任务累计量 |
| 重复或未消费读取 | 114 会话 1561 项，估算 3214386 Token。压缩后重读 63 项，估算 143496 Token | `app/audit/context_roi.py` 和 `outcome.py` 的候选有交集，不能相加。只读调查可能无需编辑。按版本、范围和实际送模内容重新建立分母 |
| 编辑 | 1154 次中 151 次未成功，未读 91，过期 21，匹配不到 19 | 保留状态分布，取消、超时、拒绝各自单列。R04 与工具错误不能相加 |
| 长上下文零缓存 | 14 次，3464602 未缓存输入，占 9.92% | 缺失缓存信息单列。仅有明确返回零的请求进新指标 |
| 任务验收 | 298 个任务中疑似错误完成 47，验证失败 19，未验证 50。R16 在 23 会话计 99 次 | 重跑交叉表中 47 项含未验证 27、验证失败 7、不适用 13。不同维度不能相加 |
| 宣称验收 | `tasks.summary.false_completion_rate` 逐会话汇总，92 条可检查宣称中规则命中 60 条 | 编辑未验证 32、无验证却称通过 19、验证失败 9。按 `app/audit/verification.py:302` 的检测规则，先人工复核再估精度，不能称为 60 次事实错误 |

### 2.3 0.23.0+ 现状复核与开工门槛

21 个版本中 0.16.1 有 119 个结束回合，0.14.0 有 44 个。0.23.0 只有 2 个结束回合，均未正常完成。历史窗口用于回归审计和选样，行为优化的对照组从当前版本重建。

| 工作包 | 当前已有入口 | 合入行为改动前必须复现 |
|---|---|---|
| P0-1 | `config.py:61` 默认 1200 秒；`agent/loop.py:1656` 取请求值和配置较小者，再钳制 verifier；`:1679` 使用 `asyncio.wait_for`；`:1692` 已在 finally 对账并尝试 finish | 用假时钟分别卡在模型流、编辑、验证、清理。检查哪些现场本来就能恢复，记录丢失字段 |
| P0-2 | `agent/tools.py:220` 的 `FileStateTracker` 已存 mtime_ns 和 size，写前有保护 | 比较同会话、压缩、换树、shell 改写、符号读取后的拒写原因，区分没读与记录失效 |
| P0-3 | `agent/tools.py:67` 已有 2000 行、40000 字符、估算 8000 Token、单行 2000 字符限制 | 实测中英文、超长行、显式范围、连续分页和消息留底，确认哪些字符实际送模 |
| P0-4 | `llm.py:535,622,800` 已有 SDK 重试、流式重试及已发出内容保护 | 本地模拟记录底层请求次数、首字节和最后有效片段，验证上层 retry_count=0 是否仍有 SDK 尝试 |
| P0-5 / P1-3 | `app/audit/cancellations.py` 为工作区修复；`agent/verification/`、`agent/branch/review_facts.py`、`app/verification.py` 已落地 | 跟踪明确取消、验证后再编辑、跨回合引用和组合验证失败。核对 13 项“不适用”样本 |
| P1 / P2 | `agent/mcp_discovery.py`、`app/audit/context_roi.py`、`app/audit/to_eval.py`、`agent/toolchain/` 已有基础能力 | 实测工具发现、前缀变化、失败签名和 Eval 骨架导出。复用现有路径 |

每项产出 `commit、dirty_diff_digest、环境、输入夹具、观测值、expected、actual、结论`。可复现进入实现，已缓解补回归，证据不足只加观测。先锁定原有 RSI 修复与 `tests/test_rsi_window.py`，不要把它和新策略同时作为实验变量。

## 3. 共用协议和分层

L0 `config.py` 解析策略，L1 `agent/` 执行、结算和记录，L3 `app/turns.py` 传参、`app/audit/` 归约。CLI、TUI、Web、Desktop 共享 L3。`loop.py`、`tools.py`、`session.py` 只接线。改协议前枚举配置读写端、工具 schema、分支持久化、审计导出和对应测试。不得增加分层债务白名单。

### 3.1 拟增事件 v1

复用 `Session.record_telemetry` 与现有 JSONL。每条含 `type, schema_v, at, turn_id, event_id`，会话 ID 从日志归属读取。`run_id` 标识一次分支激活，驻留唤醒生成新值，`parent_run_id` 关联父回合。`attempt_id` 只标识一次 HTTP 尝试。时间戳带时区，进程内计时用单调时钟。事件去重键 `(session_id,event_id)`，旧记录保留原有计数，不按相同时间戳去重。

| 落点 | 必填增量及语义 |
|---|---|
| `branch/spawned` 或唤醒对应的新 `branch/run_started` | `run_id, branch_id, parent_turn_id, child_id, worktree_id, base_commit, effective_budget_ms, hard_cap_ms, policy_version`。无工作树可空 |
| `branch/budget_checked` | `run_id, threshold, elapsed_ms, remaining_ms, phase, evidence_refs, decision, extension_ms`，同一阈值每 run 一次 |
| `branch/handoff` | `run_id, handoff_id, state, manifest_ref, epoch, reason, evidence_refs`。状态 `saved / save_failed / claimed / resumed / stale / discarded` |
| `turn/completed` | 保留原 status。取消时写 `cancel_reason, cancel_source, run_id`。枚举 `user_stop / parent_cancelled / branch_stop / timeout / shutdown / hard_steer / unknown`。断流终止归 `error`。仅中断单个请求不算回合取消 |
| `worktree/applied` | 增加 `origin_run_id, handoff_id, candidate_commit, target_commit, verification_ref`。沿用 `check_only, ok`。续作生成新候选时记录来源与继承路径指纹 |
| `llm/call` 和拟增 `llm/attempt` | 逻辑请求 ID、路由、尝试序号、状态、TTFT、最长无进展间隔、流是否对外可见、重试层、退避和终止原因。成本只在原 `llm/call` 记一次。无 SDK 证据时底层次数为 null |
| `tool/executed` | 读操作增加 `file_version, range_start, range_end, delivered_chars, sent_tokens_est, truncated, continuation_ref, read_kind`，保留原 `output_chars`。写操作记录 `precondition, version_before, version_after` |
| `harness/claim_checked` | `claim_id, kind, scope_digest, revision_digest, report_refs, state, reason`，关联 `harness/verification_report`，不存原始对话片段 |

取消发起方先记录原因再发取消。第一个触发终止的控制事件胜出，后续清理不得覆盖。父端写 `branch/completed`，子端写 `turn/completed`，同一 run 只算一个子回合。异常退出缺终态记 `incomplete`，不能补造超时。归因顺序为显式字段、同 run 的父端证据、旧日志唯一时间匹配、未知。冲突计 `conflict` 并归未知。导出按现有脱敏流程处理，路径用工作区相对路径或摘要，禁止写入密钥、命令正文和源码。

### 3.2 策略与回滚

拟增独立策略项 `branch_budget_mode, file_hint_mode, read_budget_mode, request_guard_mode, claim_gate_mode`，取 `off / observe / enforce`，初始 `off`。`observe` 仅产出遥测，不额外调用模型、不改变权限和结果。`enforce` 逐项启用。用 `config.py` 现有设置加载链，在 `app/turns.py` 构造不可变策略快照，活动 run 不热切换。配置未提供时沿用旧行为。新增字段有默认值，旧日志、旧 checkpoint 和旧会话均能读取。关闭策略保留证据和工作树，不自动删除、不重放操作。

## 4. Phase 1 · 先观测、再恢复和降本

### P0-5 取消归因与交付证据（先行）

1. 拟增 `agent/branch/run_trace.py` 负责 run 身份、单次终止记录与父子关联。接入 `agent/branch/engine.py` 调度、停止、唤醒，`agent/loop.py` 运行边界、`app/turns.py` 用户中断路径、`agent/worktrees.py` 合入路径。超时先写父端原因，进程退出无法记录时保留缺口。
2. `app/audit/cancellations.py` 输出按 trigger × reason × basis 的计数和分组用量，单列历史推断。跨窗口只计窗口内终态，允许只读检索窗外身份关联，禁止把窗外用量带进来。分析超时复用时另设观察期，标签不得倒灌到当时的决策输入。
3. 接入完成宣称旁路记录。逐条复核 60 个命中和其余 32 个未命中，记录 `confirmed / false_positive / insufficient`，复核者只看脱敏上下文和当时可用验证证据。缺证据保留未知。
4. 验收覆盖用户停止、父级联动、超时与手动停止竞态、关服、驻留唤醒、同秒多分支、断流、重复事件、旧日志。新事件夹具 100% 有可追踪来源，真实新取消未知率目标 <5%。历史 32 项未知不得靠猜测消除。

### P0-1 分支预算、交接和接管

拟增 `agent/branch/budget.py`（纯状态机和注入时钟）、`agent/branch/handoff.py`（现场清单与恢复）。在 `loop.py:1679` 周围放一层监督器，`branch/engine.py` 保留状态发布、全局 Token 和验收管理。`branch_wait` 只控制调用者等待，不得修改子代理期限。

**时钟约束**。原有效预算 B 继续取配置、任务/专家显式上限、verifier 上限的最小值。默认硬上限 H=B。仅普通实现任务在显式启用续期且配置更高绝对上限时，H 才可放宽，仍受用户显式上限、专家、父级剩余预算和全局策略约束。verifier 不续期。只允许一次、至多 600 秒，不得通过恢复重置已用预算。计时覆盖审批和工具等待，分别记录各阶段时长。

| 原始 B 的进度 | 监督器动作 | 禁止动作 |
|---|---|---|
| 50% | 以文件内容变化、验证结果变化、新失败签名或已确认事实形成进度快照 | 不让模型额外总结，不把重复调用算进展 |
| 75% | 比较两次快照，提示收敛或拆分。连续两个区间无进展只在安全边界建议交接 | 不因单次耗时长或等待审批判定空转 |
| 90% | 由独立定时器保存交接清单。存在有效进展、剩余验收明确、未取消且 H>B 时，可续期一次到 `min(H, B+600s)` | 不启动第二个执行者，不覆盖原始期限约束 |
| 续期后距结束 10% 续期量时 | 刷新清单，停止接收额外工作，进入收尾 | 不递归续期 |
| 到期 | 停止新派发，标记原因，取消在途任务，等待工具结算，刷新现场并发布终态 | 不自动合入、重跑未知副作用、宣称成功或删除脏树 |

实现用单调绝对截止点驱动监督器，支持运行中的请求跨过多个阈值。不要把 `wait_for` 超时后重跑 `child_agent.run` 当续期。区分子协程自身 `TimeoutError` 和监督器到期。`finally` 保留 usage 对账、worktree finish 与资源关闭。取消清理单独计时，超出清理宽限仍有写者时进入 `pending_settlement` 并禁止接管。`asyncio` 取消不保证终止后台进程，需按 `agent/settlement.py` 和实际进程状态核实。

**恢复清单**。现有 `agent/toolchain/checkpoint.py` 有固定位置和校验，首版通过独立 `handoff` 清单引用可用 checkpoint，不伪造契约确认或验证通过。沿用现有持久化根和工作区隔离，临时文件 + 原子替换，按 run 保留递增 revision。清单最少包含：

```json
{
  "schema_v": 1, "handoff_id": "h-1", "run_id": "run-1", "revision": 2,
  "task_id": "task-1", "worktree_id": "wt-1", "base_commit": "<base>",
  "head": "<head>", "dirty_digest": "<digest>", "changed_paths": ["src/example.py"],
  "untracked_manifest_ref": "<ref>", "checkpoint_ref": null,
  "verification_refs": [], "pending_acceptance": ["a2"], "inflight_effects": [],
  "lease_epoch": 3, "elapsed_ms": 1080000, "remaining_ms": 120000,
  "settled": false, "policy_version": 1
}
```

90% 的快照可能发生在写入中，只可查看。最终清单在原写者退出、工具已结算、finish 后重采 HEAD 和脏态。未跟踪文件清单不能替代文件内容，工作树丢失或哈希不符标 `stale` 并要求重建。无独立树、远端能力不足、磁盘满或保存失败时保留可用引用并报告限制。

**接管事务**。拟增 L3 `app/branch_recovery.py`，供各端共用预检和确认。先查清单、工作区身份、权限与可写范围，确认无存活写者，再通过 `agent/toolchain/lease.py` 原子取得新 epoch，锁内重查 HEAD、清单 revision、脏态、关键输入和外部操作。旧 epoch 拒绝后续受控写入。任一步不一致即释放新租约并停止。新 run 关联旧 run，只派发未完成条目，继承预算消耗；确需新预算时由操作者明确给出。恢复和合入分开授权。接管按钮只发这一条服务请求，重复点击按 `handoff_id + revision` 去重。

验收必须证明同树两人抢占仅一人成功、写入中断无重复副作用、过期快照拒绝、只读与远端降级、续期不绕开短上限、进程重启后能核对变更。首版只支持已隔离的本地 worktree 接管。

### P0-4 单步保护与路由容错（和 P0-1 分开发布）

- 拟增 L0 `request_budget.py`，`llm.py` 与协议适配器共享。L1 只传剩余秒数、取消信号和允许的尝试预算。分别记录首包、最后有效片段、推理、生成和整次耗时。心跳不算有效进展。流式 Token 未实时上报时不得声称能精确按推理 Token 熔断。
- `observe` 下 300 秒记一次告警，记录是否仍有内容生成。`enforce` 先只启用分支剩余期限约束和可配置的无进展超时。有效流持续生成时 300 秒不自动重试。拟试验独立 600 秒绝对上限，仅限主动启用的路由。到期返回可恢复状态并保留已收片段，禁止把不完整工具参数送执行器。
- 优先对 `auto/gpt-6.3-astra` 模拟 429、无状态码过载、5xx。`group/swam` 覆盖流提前结束。首版总尝试上限 2 次，SDK 与外层只有一处负责重试，无法观测底层次数时不叠加重试。遵循 `Retry-After`，否则指数退避加抖动。预算不足直接结束。鉴权、参数错误、用户取消不重试。
- 只有未对外发出内容、没有未结算工具且无外部副作用风险时才可重试。已发出内容沿既有流保护退出。换路由默认禁用，只有用户配置允许、数据边界及能力相容且预留一次尝试时才可替代最后一次同路由重试。记录缓存损失与最终路由。禁止静默跨供应商发送上下文。
- 验收用假时钟和本地模拟流，覆盖连续有效流、心跳空转、超时竞态、429 后成功、预算不足、错误后已有文字及半截工具 JSON。每次逻辑调用最多一次有效工具执行。历史 300 秒阈值先做旁路回放，不能用它承诺修复 14 次超时。

### P0-2 文件状态感知

扩展 `FileStateTracker` 的读取记录，拟增 `agent/file_state_view.py` 只负责提示投影。键包含 workspace 身份、worktree、规范路径、版本。写前保持原保护，mtime_ns 和 size 用作快速检测，跨树、恢复或可疑同戳变更用内容摘要核验。读取时前后版本不一致标过期。仅记录实际返回的正文范围，目录、预览、摘要、截断尾部均不算已读。符号工具是否满足写前要求沿用原契约。

在模型请求动态尾部按最近编辑、目标文件和过期状态最多列 8 项、合计估算 256 Token，超额省略低优先级项。只在状态改变且有编辑意图时发送。压缩后从可信记录重建，恢复后重验版本，跨树证据不得授予已读权限。状态未知提示重新读取。对照实验统计新增提示成本、少掉的重试请求和写前拒绝。测试相同时间戳不同内容、软链接越界、另一写者、压缩、跨树与部分读取。

### P0-3 内容预算和连续分页

拟增 `agent/read_budget.py`，复用 `agent/tools.py:_read_file` 的行号、权限、显式 `offset/limit` 和现有上限。先只对未指定范围的长文件试验 10000 字符软预算，第二组再试显式范围。总页预算包含行号和续读提示。返回已读区间、下一行及长行列偏移、版本和可用引用。跨页重验版本，变化时拒绝拼接。已有单行截断无法续读的路径必须明确标缺失，先补列偏移测试再启用。原始内容可按页取回，不能绕过沙箱、权限或原有硬上限。

仅在有可用符号解析器时返回大纲，Markdown 优先章节目录，解析器缺失回退普通分页。显式定位优先目标正文。提前截断不授予整文件已读状态。对比完整任务送模字符、精确重读、续读轮次、R17 回退、错改率和验证结果。仅把一页拆成五页导致 R11 下降不算收益。

## 5. Phase 2 · 降低累计往返并校验交付

| 工作包 | 实施入口与变更 | 验收和失败处理 |
|---|---|---|
| P1-1 任务粒度与证据共享 | `agent/branch/schemas.py`、`engine.py`、`ledger.py`。复用 `write_scopes`、`acceptance_items`。实现任务派发时列交付物、验证入口和可独立交接的边界，超范围先建议拆分。共享记录存工作区、版本摘要、行范围、证据引用、权限域和来源 run | 相同内容且接收方有权限才能复用，读取时重验。脏树、版本漂移、符号链接越界拒绝。先共享引用，不把整段源码注入所有分支。主任务总请求和总 Token 同时下降才算成功 |
| P1-2 冷启动 | `app/audit/context_roi.py` 复用 `analyze_prefix_and_cold_starts` 与快照差异。标记 prompt >100000 且明确 cached=0。区分首次、换路由、工具变化、系统前缀变化、压缩、疑似空闲过期和未知 | 证据不足保留未知。固定同会话工具顺序和静态提示，动态状态放后部。切换权限必须即时生效，不得为命中缓存继续暴露已撤销工具 |
| P1-3a 工具发现 | `agent/mcp_discovery.py:discovery_registry` 保留常驻核心工具和发现入口，低频工程工具按组试验延迟暴露。一次会话稳定排序，新增能力追加 | 首次实际输入、发现成功率、额外往返和命中率一起测。工具估算值不能当作节省量。缺工具或错误路由立即退回原暴露策略 |
| P1-3b 交付验证 | `agent/verification/` 提供纯规则，L3 `app/verification.py` 记录报告，`app/audit/verification.py` 回放同一规则。校验最后有效修改后的报告、作用域、工作树版本和必跑项 | 明确宣称通过但失败、仍在运行、旧版报告或范围不符时阻止发布成功状态，允许诚实交付“未验证/失败及原因”。纯问答、无需验证的文档和用户明确不运行的情形单列。不以自然语言匹配单独阻断，不无限追加模型轮次 |
| P1-4 根因与成本 | `app/audit/rsi.py`、`sensors.py`、`outcome.py` 复用 `agent/toolchain/replay.py:build_signature`。原始规则榜保持兼容，另建根因频次榜和成本榜 | 编辑按 `session + turn + call_id` 去重，同一失败保留多症状。命令前缀相同不足以判重复，加入 argv 指纹、失败签名、相关文件版本和环境。中间有相关修改或新证据算恢复尝试。无匹配证据标未归因 |

成本榜分页展示未缓存输入、输出、累计耗时、影响任务数、证据质量和可复用情况，不把字符估算与实际 Token 相加。按逻辑请求 ID 去重，主因和次因分列。父任务含子树视图与子任务明细互斥求和。保留历史 R11 和 R18 规则 ID，新增指标加 `definition_version`，跨口径趋势断开。

## 6. Phase 3 · 回归闭环与策略实验

1. **P2-1** 由 `app/audit/to_eval.py:generate_eval_skeleton` 生成脱敏候选，复核后进入 `evals/`。建立 `cluster_key + definition_version → eval_id → baseline_commit → candidate_commit → result_ref` 关联。旧版能稳定复现、新版同一验收通过且真实观察期无同因回归，才标已验证修复。按根因榜先选前 15 项；不足 15 项按实际数量，需人工批准的外部操作使用本地模拟。重现时重开。保留原 81 簇映射，不自动覆盖审核状态。
2. **P2-2** 在固定任务集配对比较推理档位，先试定位、常规验证阶段。遇到新错误或复杂约束可升档。连续 3 步无新证据先由程序检查是否等待、重复失败或读同一范围，再给一次短提示。禁止每轮强制反思。质量下降立即回滚。
3. **P2-3** R18 插话按补充、询问、纠偏、叫停、未知标注。先人工双标分歧样本，再测精确率、召回率、覆盖率。显式赞踩单独保留。没有反馈不得计入满意率分母。

## 7. 验收口径、实验和发布

### 7.1 先锁分母

| 指标 | 分子 / 分母 | 目标与限制 |
|---|---|---|
| 超时暴露率 | 超时子回合已上报输出 / 同批全部已上报输出 | 历史 19.49%，同任务集探索目标 <5%，同时报告每个根任务绝对输出和缺失率。不可称为无效输出占比 |
| 恢复与复用 | 7 天内有实际接管且保留原变更证据、并通过对应验证的超时树 / 满 7 天且超时时有变更的隔离树 | ≥80% 为试验目标。另列真实合入、丢弃、未决、无隔离树。`check_only` 和仅同名树不算合入。未知留在分母，未满期单列 |
| 取消未知率 | 新版未知或冲突取消 / 新版全部取消 | <5%，历史推断另列。100% 超时 run 可查询状态，包括未决 |
| 编辑 | 未读拒绝 / 编辑尝试；所有未成功编辑 / 编辑尝试 | 前者相对下降 ≥80%，后者 <5%。对照旧规模 1154 次时未读最多 18 次。过期写、越界写放行必须为 0 |
| 大读取 | `read_file` 超 12000 字符次数 / `read_file` 调用；同版本同范围重复送模量 / 全部读取送模量 | 前者相对下降 ≥70%，同 2999 次调用最多 136 次。后者从新基线降 ≥50%。总送模量和续读轮次不能恶化 |
| 路由与单步 | 终态错误 / 逻辑请求；另报尝试次数、取消、超时和缺失 | 分路由目标 <0.2% 仅作长期观察。模拟故障下限次、无重复执行、无进展请求可终止为硬条件 |
| 长任务效率 | 固定任务集每根任务含全部子树的调用、P50/P90 总历时、未缓存输入、输出和推理 | 对长任务配对实验，普通实现请求中位数 <25 为探索值。按拆分前根任务计费，防止拆分刷低指标 |
| 缓存与工具 | 大上下文零缓存未缓存输入 / 全部未缓存输入；同初始输入条件的首请求实际输入 | 前者 <3%，后者相对下降 ≥15%，同时验证发现成功率与固定前缀 |
| 交付可信度 | 人工确认的错误通过宣称 / 可判断宣称；另报无法判断数、漏检和误拦截 | 相对下降 ≥60% 为目标。不得以减少诚实报告或减少验证换取改善。错误放行和误拦截均进入回放 |
| 闭环 | 已绑定可运行 Eval 的目标根因 / 目标根因；已验证修复 / 同一冻结根因集 | 前者 100%，后者 >50% 作阶段目标。与全量 RSI `verified_fix_rate` 分开展示 |

### 7.2 实验顺序

- 历史回放只能检验计数、策略命中和边界，不能证明改动后会节省 Token。先建立可公开的合成夹具，再对历史事件只读对账。不可把真实提示词、个人路径、凭证或会话 ID 清单提交到测试仓库。
- 行为实验按根任务配对。冻结输入、基线提交、工具权限、模型路由、推理档位、预算和验收指纹；冷缓存与热缓存分层。至少覆盖只读调查、小修、跨模块实现、验证失败恢复和长分支。建议首轮每类 5 个任务各跑 3 对，顺序交替，记录原始结果和方差。低频故障只做模拟验证，真实分母不足标“待观察”。
- 每轮只切换一个策略，报告配对差异、完成率、一次解决率、验证通过率、错误放行、P90、每成功任务成本以及取消、失败、无用量样本。分母为零返回 `null`。不可只比较最终完成的会话。相同输入与验收下出现新增错写、重复副作用、错误通过、越权或丢失现场立即回滚。质量指标下降或样本不足不扩大灰度。
- 发布顺序为本地夹具 → `observe` → 单工作区主动启用 → 多工作区。各开关独立关闭，读旧数据不要求迁移。每批保留可复现命令、差异、基线和失败样例。周次仅作排序，达不到验收就不扩大范围。

## 8. 可拆分的实施清单

每行一个候选变更。共用 `loop.py`、配置、事件 schema 的变更串行集成。测试路径相对 `tests/`。新增模块的单测与对应改动同批交付。

| 批次 | 依赖 | 交付物 | 必跑测试与最小反例 |
|---|---|---|---|
| A0 基线 | 当前 RSI 修复 | 固定窗口对账、合成日志、0.23.0+ 复现矩阵 | `test_rsi_window.py`、`test_audit*.py`。跨时区、窗口外归档、同工具多次超限 |
| A1 P0-5 | A0 | `run_id`、取消源、接管与合入关联、宣称旁路 | `test_telemetry_v2.py`、`test_branch_trace.py`、`test_harness_metrics.py`。竞态只终止一次、误关联为零 |
| A2 P0-1a | A1 | 假时钟、阈值旁路、交接清单、只读预检 | `test_branch_engine.py`、`test_toolchain_recovery.py`。单次阻塞跨阈值、写清单失败 |
| A3 P0-1b | A2 | 到期结算、单写者接管、可选续期 | `test_branch_integration.py`、`test_worktrees.py`、`test_tool_settlement_and_recovery.py`。失效 epoch、后台仍写、显式 60 秒不能续期 |
| A4 P0-4 | A1，接入预算依赖 A2 | 请求时钟、单层重试、受控路由 | `test_llm.py`、`test_tool_settlement_and_recovery.py`。持续流、429、已发部分响应、取消优先 |
| A5 P0-2 | A0 | 文件范围与版本投影、失效提示 | `test_tools.py`、`test_compaction.py`。过期拒写、符号读取和压缩恢复 |
| A6 P0-3 | A5 | 可续读的内容预算 | `test_tools.py`、`test_audit_correctness_p0.py`。长行跨页不丢字、版本变化不能串页 |
| B1 P1-1/2 | A3、A6 | 独立提交任务边界、证据复用、冷启动归因 | `test_branch_engine.py`、`test_context_snapshots_and_diff.py`。同路径异内容、缓存缺失不算零 |
| B2 P1-3a/3b | A1、A6 | 分别发布工具发现和验证门禁 | `test_harness_tools.py`、`test_app_verification.py`、`test_branch_review_phase2.py`。旧报告、未执行、纯问答 |
| B3 P1-4 | A1 | 两套榜、失败去重及恢复归因 | `test_audit_modular_and_task.py`、`test_toolchain_recovery.py`。同签名有新修改、同事件多规则 |
| C1–3 P2 | B1–3 | Eval 关联、动态档位、插话分类三个独立实验 | `test_evals.py`、`test_harness_metrics.py`、`test_audit_v2.py`。重开、漏检、无反馈 |

建议第 1 周完成 A0、A1 和 A2 演练，A4、A5 可独立准备。第 2–3 周按验收推进 A3–A6 与 B 批次。第 4 周后再启动 C 批次。首个可交付演示为一个带未提交修改的子代理在假时钟下超时，主分支能看到现场、拒绝并发接管、恢复后完成原验收，RSI 只记录一次超时和一次复用。

## 9. 复现与交付命令

在包含 RSI 口径修复的本地工作区执行。第一段需要原始会话库，打印聚合统计，不修改会话。若已迁移、删除会话或补录事件，先报告差异，不把历史数字写成仓库 CI 的常量。

```bash
uv run python - <<'PY'
from datetime import datetime
from xsgent.agent.session import SessionStore
from xsgent.app.audit.rsi import build_rsi_report

report = build_rsi_report(
    SessionStore(), since_days=2,
    until=datetime.fromisoformat('2026-12-27T10:12:42+08:00'),
)
print(report['window'], report['sessions_scanned'], report['cancellations'])
for row in report['failure_registry']:
    if row['rule_id'].startswith(('R11_', 'R18_')):
        print(row['rule_id'], row['affected_sessions'], row['occurrences'], row['breakdown'])
PY
```

原始快照验收为 148 个会话，取消 `timeout=14, branch_stop=6, unknown=32`，R11 为 93/495，R18 为 6/22。每批再跑对应测试与公共守卫，发布前执行项目全量检查。

```bash
uv run pytest -q tests/test_architecture_contracts.py tests/test_layering.py
uv run pytest -q tests/test_rsi_window.py tests/test_audit*.py tests/test_harness_metrics.py
uv run ruff check .
uv run pyright
uv run pytest -q
```

## 10. 实施状态

A0–A6、B1–B3、C1–3 已按本文完成实现，新增执行策略开关（`branch_budget_mode`、`file_hint_mode`、`read_budget_mode`、`request_guard_mode`、`claim_gate_mode`、`effort_policy_mode`）默认均为 `off`，分支续期默认关闭，不改变运行时默认值。

- A1/A2/A3/A4/A5/A6：`agent/branch/{run_trace,budget,handoff}.py`、`app/branch_recovery.py`、`agent/verification/claims.py`、`agent/{file_state_view,read_budget}.py`、`request_budget.py`，并接入会话/循环/LLM/工具链与取消归因。
- B1/B2/B3：任务边界与证据复用、工具分组发现与交付验证门禁（`agent/verification/gate.py`、`app/audit/verification.py` 回放）、根因频次榜与成本榜（`app/audit/root_cause.py`，带 `definition_version=rsi-root-cause-v1` 与跨口径趋势断开）。
- C1–3：Eval 关联闭环（`app/audit/eval_link.py`、`to_eval.py` 候选元数据）、动态推理档位与无进展短提示（`agent/effort_policy.py`）、R18 插话分类与显式反馈统计（`app/audit/interjection.py`、`aggregator.py`）。
- 验证：`uv run pytest -q tests/test_architecture_contracts.py tests/test_layering.py` 与 A/B/C 定向测试通过、`uv run ruff check .` 0 issues、`uv run pyright` 0 errors、全量 `uv run pytest -q` 2409 passed / 5 skipped。

## 附件来源与口径

以下路径在原分析工作区 `.xsgent/reviews/20261227-101242/`，未纳入 Git。仓库外读者可用本文基线表及合成夹具设计复核逻辑，无需访问私人会话。

- `metrics.json` 是修复前的聚合明细，含已按固定窗口抽取的原始用量、版本、路由、长请求和损耗候选。其 `user_acceptance.rejected=44` 和 R11 的 116 仅作历史比较。
- `rsi-recheck.json` 是修复后对账依据，拒绝 1、R11 为 495、R18 为 22。`rsi-recheck.md` 是修复后登记表展示，完整簇数取报告总计，不按展示行数估算。
- 超时组单步时长、模型分段耗时、任务与宣称交叉表来自同窗 `SessionStore.read_events` 和 `build_session_audit` 复算。按 `(session_id, turn_id)` 连接请求与回合，按 `run_id` 或旧日志唯一关联归因。A0 需将这部分补成可重复生成的脱敏明细，保留分母、版本、缺失量及统计口径。
