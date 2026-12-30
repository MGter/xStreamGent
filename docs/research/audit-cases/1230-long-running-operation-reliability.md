# 长耗时任务的工程可靠性专项审查（LRO）

日期：2026-12-30。检查基准为 29d3fce 及本地导出修订。本文仅使用源码和合成故障注入；不含生产日志、密钥、用户路径或真实任务名称。此轮重点是任务生命周期，不是机械拆分文件，也不是逐行证明全仓无缺陷。

## 一、结论与边界

首轮覆盖 8 类子域、14 个关键执行路径（按同类机制归并，不把四个重复的工具准备问题夸大为四套架构债）。其中 **11 类需要处理或加固：2 类有合成运行实证、9 类有源码证据但仍需运行故障注入与验收；3 类已有适用机制，重点保留并补测试**。已实测两处是解封存重复事件和迟到缓存覆盖导致重复计算；后一处不是已经证实的数据串线。没有把静态推断描述成真实生产故障。复核补入 LRO-15–18 四条路径，合计 18 项；新增项为源码风险/回归守卫，验证结论以本轮实际测试为准。

导出是本轮先完成的正例：筛选 → 逐会话脱敏、私有暂存 → 汇总 → 流式压缩 → 原子发布档案 → 用户下载或确认删除。取消、浏览器重连和进程退出的语义分别明确。已验证的完成档案跨服务重启恢复；未提交任务在服务崩溃时安全清除（Linux 已验证），不会继续使用未验证的半成品。Windows/macOS 死租约自动回收仍需原生验收。

## 二、长任务审查清单

| ID | 优先级 / 证据 | 执行路径与发现 | 直接实施与验收 |
|---|---|---|---|
| LRO-01 | **P0/P1，合成实测** | `agent/storage/log.py:757–773`，`decompress()` 先原子写入全部明文，再删除仍权威的封存清单；崩溃或 cleanup 失败（原 rmtree 的 ignore_errors=True 会静默报告成功，Windows 句柄占用也是触发条件），新 Store 重读封存段 + 明文，事件重复，校验仍可能正常。另有全量 read/concat 峰值。 | 流式还原到同文件系统私有 staging，校验逻辑事件/哈希；用已有 manifest 协议记录 pending → 原子切换唯一权威数据 → 延迟清理旧段。kill 在写完、切换前后及清理阶段；重启与重复执行应与原始逻辑字节完全一致，校验不得假绿。 |
| LRO-02 | P1，源码确证 | `agent/storage/log.py:674–744` seal 整块读取与压缩并长期持排他锁；现有 pending head、durable segment 能恢复，不是无事务。 | 以 segment 为分段边界，按实际吞吐测定合理内部批大小；限制内存峰值而非拒绝整会话。并发追加、崩溃每阶段、慢盘对照。保留原有 pending 协议。 |
| LRO-03 | 已有机制，性能待验 | `agent/compaction.py:337–546` 有预算退让、成功摘要后写 checkpoint，失败不落压缩状态。 | 保留；注入 provider 中断与取消，核对真实调用账本、压缩边界与旧历史可读性。不要为常规摘要新建任务平台。 |
| LRO-04 | P1，源码确证 | `agent/toolchain/queue_tools.py:374–385` 变更性交付 plain `to_thread`，取消等待者不终止线程。已有 `merge_queue.py:2390+` 事务 journal，不能另建重复状态。 | 复用 worktree 的 cancel event + shield + drain，提交前允许取消，提交后报告已提交但用户已取消；注入合入前/后屏障，同时核对 Git 与 delivered 集。 |
| LRO-05 | 已有机制，边界待验 | `agent/worktrees.py:1997–2020` 已有取消标志与等待结算；rm :2076–2085 为不可同步取消线程。 | 将此作为模式范本；验证取消后无跨线程残留、删除或回滚结算一次。不要推倒重写。 |
| LRO-06 | P1，源码确证 | `agent/toolchain/mutation.py:521–540`、`diffprobe.py:368–377`、`bisect.py:335–350`、`ddmin.py:346–372` 在进入 owning finally 前 await to_thread 准备路径；取消后 worker 仍可创建目录/输入/工作树。bisect :459–466 同步 Git 清理阻塞事件循环。 | 统一薄资源所有权辅助函数：先登记私有目录/临时 worktree → shield 准备 → 请求取消标志 → drain → cleanup；每个工作单元记录结果。对四个入口分别注入准备屏障，取消后断言目录及注册 worktree 不存在。 |
| LRO-07 | P1，源码确证 | `packaging/bootstrap/supervisor.py:337,475,815–838` 受管 release/dev 阶段已有验证与回滚 journal；已有 staged_version_dir 启动清扫；SIGKILL 的前置下载/解包/安装暂存目录未纳入启动清扫。 | 私有 stage lease 和 operation id；启动只扫已验证死亡且属于本实例的暂存目录，保留已激活版本；各阶段 kill 后验证旧版正常、无孤儿。 |
| LRO-08 | P1，源码确证 | `app/update.py:401–419,1362–1399` 与 supervisor :860 更新锁覆盖全过程，承诺可取消的下载/验证/准备阶段实际请求可能返回 busy；supervisor :985 信号只改 flag，长子进程仍等待。 | 在受管更新事务中独立写与 operation id 绑定的取消意图，chunk/子进程边界读取；切换前取消，切换后以已提交结算。不放宽完整性签名与工作区状态。阻塞下载注入取消。 |
| LRO-09 | 已有机制，退出待验 | `agent/background.py:111–155,177–253,310–350`、`remote/host.py:323–343` 已有输出限制、timeout/cancel 终止进程树和正常关闭清理；remote :405–415 的任务集合及退出等待需压力验证。 | 测进程后代、独立会话、EOF、硬退出与并发任务，不先引入第二套 supervisor。 |
| LRO-10 | P1，源码确证 | `agent/ipc.py:402–418,601–648` 客户端 timeout 被映射 HOST_NOT_RUNNING，但服务端 handler 仍可能运行；wire 只有 op/args，未见调用者可查询/去重的操作标识。CLI :3041–3059 可能被用户重试。 | 仅对有副作用的长操作增加 caller operation id、accepted/running/committed/failed/unknown；优先复用既有 InboxStore / idempotency 的 begin/commit/abort 语义，不能破坏 L1→L3 分层，不另建重型表；重复请求拿原结果或状态，不重复写。超时用 outcome_unknown 而非断言未运行。测真实超时后重试、Windows pipe。 |
| LRO-11 | P1，合成实测资源风险 | `web/read_cache.py:80–128` 同 key/fingerprint 有单飞合并，但旧结果迟到可顶掉新缓存，再次访问新版会重算。指纹校验阻止把旧结果直接返回新指纹，不宣称数据错误。不同指纹/过滤器缺总并发护栏、所有等待者取消后共享任务仍运行；invalidate_prefix/clear 也会让失效前已启动的旧任务迟到复活。 | 引入单 key generation 提交守卫，启动新计算、invalidate_prefix、clear 均推进代数；测旧慢新快屏障，第二次新版请求必须命中；读任务有界并发、弃置过期作业，不破坏仍有等待者时的 shield。 |
| LRO-12 | P1/P2，源码确证 | `app/audit/aggregator.py:889–914`、`web/routes/audit.py:168–181,185–255`、`agent/trace_audit.py:95–115` 多会话审计先整读再滤，异常跳过不揭示覆盖，全局 trace 先读全再 limit；聚合期间源增长可能形成混合时点，非已经实测的串线。 | 流式窗口过滤/按会话快照、单会话聚合复用、明确 as-of / skipped / unknown，长扫描可显示真实计数；新日志在后续一轮进入，不反复重算旧会话。测损坏单会话+写者变化+并发过滤与断连。 |
| LRO-13 | P1/P2，源码确证 | `agent/symbols/tools.py:161–181,190–229` 扫目录/整文件直到文本候选数，访问量并无等价预算；候选 cap 发生在实际解析定义前，结果可能错误宣称不存在。 | 优先结构化索引或现有搜索排除规则；访问工作单元、可续游标、partial/exhausted 明确区分。合成前文件仅注释命中、后文件实际定义，断言不得以候选 cap 证明不存在；无需引入向量数据库。 |
| LRO-14 | P1，源码确证 | `evals/run.py:553–605,1122–1135` 基础 runner 续跑先读历史再独立取当前指纹，模型、种子等可能混用；未见付费前 in-flight 检查点，异常清理非 finally。相比 paired benchmark :1733–1800 已有 fingerprint/budget/in-flight guard。两者 subprocess.run timeout 不证明整个进程树退出。 | 优先统一到 paired guard 或明确旧 runner 废弃。fake paid call 开始后注入中断，重启区分 unknown 不重复扣费；模型/任务/seed mismatch 必须拒绝。有 child/grandchild 的超时测试和临时工作区 cleanup。 |


| LRO-15 | P1，源码复核 | `web/hub.py:2690–2845`，调度执行先持久化 running 并推进 next_run_at；崩溃后 once 任务可能停在旧 running，忙会话仅内存入队即记录 ok。 | 启动结算陈旧 running/queued 为 interrupted/unknown，保留既有 once 消费语义，不偷偷重放有副作用的工作。排队与真正完成分离；重启/取消/失败测试。 |
| LRO-16 | P1/P2，源码复核 | `web/server.py:317–320,878`、`web/hub.py:344–365` 短停机超时与后台任务、终端、远端连接和转换资源的关闭顺序可能冲突。 | 先停止接纳新操作并请求取消/排空，后释放对应资源；明确总等待预算与未知结果。后台导出计入更新排空，验证停机与仍运行的工作。 |
| LRO-17 | P2，源码复核 | `web/preview.py:275–322` Office 转 PDF 只杀 wrapper，潜在 LibreOffice 后代仍占用缓存；close 可能早于转换结束。 | 复用现有进程树终止、下载/转换租约；取消/超时等待进程结算，停机先关闭在途转换后清理目录，测试子/孙进程。 |
| LRO-18 | 回归守卫，源码复核 | `extensions/mcp_client.py`、`agent/lsp/manager.py`、`remote/client.py` 跨线程调用者取消应传播到后台协程/协议；不能把本地取消误认为远端副作用已回滚。 | MCP 保留代际与 in-flight 管理，测试取消后回收；LSP 使用标准 cancelRequest；Remote 兼容地协商取消能力、测试可协作远端命令取消，结果不明禁止自动重放变更操作。 |


## 三、直接执行顺序

- **PR A：LRO-01**。先补严格故障注入并修唯一权威切换；这关系日志本身，不能等性能专项。版本化迁移只使用现有 manifest/锁机制，不重做 SessionStore。
- **PR B：LRO-04/06/07/08/15/17**。变更性操作的取消结算、准备租约、进程停止后清理、更新事务取消意图。可按工具、更新器两个独立小补丁推进。
- **PR C：LRO-10/14**。长副作用 IPC 的操作身份和真实评测不可混入旧样本；先确定 idempotency/unknown 状态再跑 E1。
- **PR D：LRO-02/11/12/13**。先测峰值、重算次数、完整性与尾延迟，再按证据加批处理、游标、缓存。不要让模型承担编排这些确定性资源管理。
- **回归守卫：LRO-03/05/09/16/18**。已有好的边界保留，补失败注入，不为形式正交拆文件。

## 四、以后设计评审必须先回答的工程问题

1. 是否是长耗时或有副作用的操作？短小纯计算维持直接调用，不强制上复杂任务系统。
2. 工作单元是什么，哪一步完成就可以独立落状态？从读取、过滤/计算、校验、提交和清理中找真实阶段；不是把一个长函数改名就算分阶段。
3. 旧数据和新数据谁是权威？任何阶段崩溃后必须只看到一个权威视图。新结果原子提交前不破坏旧结果。
4. 何时可取消？取消等待者并不等于工作已停；先停止/等待 worker 或进程树结算，再释放租约并清理。不可逆提交后明确结果。
5. 断线和重试是否重复执行、重复付费或产生重复数据？仅在副作用/高成本操作上要求幂等操作身份与检查点。
6. 临时文件是否独立于已交付档案？中断时按明确所有权回收，完成档案按用户授权删除，不扫描无关目录。
7. 进度是实际可计数的阶段/工作单元还是猜百分比？未知总量显示不定进度，部分结果标记 partial，不冒充完整。
8. 用屏障、异常、取消、进程退出、磁盘错误、重启、并发写者验证这些边界；仅普通单测通过不等价于崩溃恢复正确。

## 五、已沉淀测试

首轮 `tests/test_long_running_operation_reliability.py` 两项 strict xfail：LRO-01、LRO-11。真实合成故障分别暴露重复日志与重复计算；v0.32.1 修复后两项已移除 xfail 并实测通过，保持为永久回归。其余按上表逐项增加最小故障注入，避免把普通失败路径写成永久 xfail。上述 14 项不是宣称穷尽全部 20 万行代码，而是对已识别的高杠杆长任务路径完成一轮审视。新增功能审查必须依清单主动覆盖，不依赖用户再次提出。


## 六、v0.32.1 实施记录（本地）

按 PR A→D 的风险顺序独立实现、统一集成。测试均为合成，并未实际消费模型预算；不把重叠专项计数相加当作全仓唯一总数。

| 项目 | 已落地行为 / 验证证据 | 仍保留的边界 |
|---|---|---|
| A / 01、02 | 解封存持久 intent、同设备候选文件身份、原子明文权威切换，旧归档清理失败明确报错且不再参与读取；封存普通段目标 8 MiB、尾部 1 MiB 流式复制、保留 manifest pending 恢复，读者与权威切换互斥。新增多阶段中断、重复执行、并发追加/读、巨大尾行、多段测试；储存/删除/导出/分层专项 104 passed/1 skip。 | 单个巨大 JSONL 事件完整保留，不能保证绝对内存上限。旧 bootstrap/旧读取程序不认解封存 journal，降级须先完成事务清理。Windows 占用、断电真机未验。 |
| 03 | 摘要必须收到终止事件，长度/过滤/拒答等非完整结束不提交 checkpoint；已上报的真实 usage 计入账本。新增取消、无终止、截断付费合成测试；压缩与解封存定向 33 passed。 | provider 无 usage 不能臆测费用；未进行真实模型质量评定。 |
| B / 04、05、06 | 交付 journal 保持、提交前取消与已提交后结算明确；worktree 与 merge_queue 线程重复取消等待 owner 完成；四类分析工具准备/写入/清理复用线程结算小 helper。13 组屏障测试在真实 Git / 文件系统验证；专项 94 passed。 | 进程 SIGKILL 与权限导致无法清理的所有旧工具残留并非此次已解决；不虚称 durable 全覆盖。 |
| B / 07、08 | 更新预备目录私有 lease；启动扫已验证孤儿。独立短锁写 op-id 取消 intent：下载、解包、安装、排空可协作取消；切换后拒绝；安装进程组终止、回收。8 新故障测试通过。原测试桩已同步 begin_shutdown。 | Linux 受管 updater；旧 launcher 必须迁移 bootstrap 才支持 intent-v1；旧无归属目录不盲删，HTTP 单次阻塞仍有超时，逃逸出进程组的后代不能保证终止。 |
| 09、18 | 后台实际子进程树延迟写盘取消；Remote v1 additive capability cancel、无变更隐式重放，64 并发工作槽（取消/控制帧优先）；LSP 标准 `$/cancelRequest`，MCP 本地跨线程取消后释放 in-flight。交叉线程、资源守卫定向 6 passed；原有 remote/LSP/MCP 97 passed/1 skip。 | 协作取消不等于外部事务已撤销；旧远端宿主无 cancel capability，连接中断/结果未知时需核实状态。未做真实 SSH/托管 MCP 或 Windows 真机验收。 |
| C / 10 | caller operation ID 与会话代际回执：同 ID 防重，参数冲突拒绝，等待取消不取消有副作用 owner，超时结果未知。CLI `--operation-id` 发送前公布。 | L1 不直接 import L3 InboxStore；保留其 begin/commit/abort 语义，不新建 DB。回执在宿主代际内；重启旧 ID 返回 unknown 且不重新执行，不宣称跨进程 exactly-once。旧客户端无显式回执不能保证重试。原生 socket 本地环境 EPERM，CI 仍需验证。 |
| D / 11 | 旧代/失效前结果不能再填充，invalidate_prefix 与 clear 同样收回提交权；默认 4 运行 + 16 排队，过载 429。停机拒绝新准入、取消未启动等待、排空开始的共享计算。原实证用例通过。 | 不在用户正常导出上设置总量硬上限；读缓存并发槽位用于重计算控制。 |
| D / 12、13 | 多会话统计窗口扫描、源指纹核查与 coverage；损坏、截断、变化显式显示 partial/unknown；全局轨迹先过滤后 bounded tail。符号扫描访问/字节/时间预算、可续游标、部分结果不报全局缺失。PR D 针对 39 Python + 41 其他审计测试 + 5 JS 通过（有重叠）。 | 全局历史日志仍需扫描字节；子会话及旁路文件 best effort，不宣称跨源原子快照。 |
| C / 14 | 单跑评测前持久 admission/in-flight，指纹纳模型、seed、任务/检查器等；未知不重复付费，异常清理和进程树终止；paired ambiguity 续跑阻止。4 新评测和2 新 IPC/paired 合成回归通过。 | 旧无指纹报告拒绝续跑，未消费真实模型；Windows taskkill best effort。 |
| B / 15、17 / 守卫 16 | 定时任务运行租约、启动 interrupted，queued 与实际结算分离，一次任务无自动重放；Web 先冻结准入再结算资源，Uvicorn grace 30s；Office 转换进程树停止并等待缓存清理；更新排空计入 audit export，Web 更新按钮仅支持 pre-switch intent。7 新故障测试 + 51 既有专项 + 7 JS 通过。 | 30s 是 Uvicorn 优雅等待窗口，不是所有 OS 清理绝对总时限；Windows 原生 Office/进程树未测。 |

保留原 0044 导出设计与安全的同一档案下载/留档清理，不因长任务复修重新引入用户不可见的全量额度。整仓验证结果另记于当前状态；未验收项目不得写成全平台完成。

### 整仓集成门禁（v0.32.1 本地）

- Python 全仓并行首轮：3402 passed、18 skipped、14 failed。复验其中 9 个失败在修改前 95e80d8 的独立 checkout 原样重现（Unix socket 权限 EPERM 与执行环境预置的临时目录 Git 标记，分别 4、5 项）；不当作通过。4 个 Web 配对测试桩补齐新增停机属性后通过；1 个 0.4 秒分支预算集成测试在独立复验通过，改为 1.5 秒并双策略复验通过，原预算阈值断言不变。没有宣称本地全仓零失败。
- 原生 Chromium 24/24、Node JS 108/108；全量 Pyright 0 errors/0 warnings，Ruff、协议生成校验、lock 文件检查及 diff whitespace 通过。原先两条实证 strict xfail 已转为普通断言并通过。
- 原生 Unix socket 的最终产品行为须在允许 IPC 的 CI / 主机核验；本轮无真实付费 E1、无正式签名 Release，也未完成原生 Windows/macOS 跨平台全矩阵。
