# xStreamGent LLM 原生操作系统内核设计 v1.2
## 从 LLM 第一性特征推导执行、事件、生命周期、预算、缓存与工程可观测性

**基准：v0.36.1 / ed10d19（2026-12-31）；v0.35.0 / 18ab231 为原始历史设计基线。**
**状态：远期设计方案，不代表已实现；先按 [审定实施手册](event-driven-trace-cache-implementation-PLAN.md) 和 [Core 收敛 PLAN](loop-core-consolidation-PLAN.md) 推进，不另建调度系统。**
**建议归档位置：`docs/designs/event-driven-execution-kernel-PLAN.md`，关联 0038/0042/0048-48D/0051-C1、0047-RC 与《loop.py 内核稳定化实施手册 v2.0》。**

---

## 0. 第一性原则：做 LLM 的 Linux，而不是复制 Linux

xStreamGent 设计目标不是把传统计算机操作系统再次实现一遍，而是建立一个 **LLM-native OS：适配不确定认知计算、离散付费请求、有限上下文和真实世界副作用的执行内核**。Linux 是成熟工程思想的来源，不是对象模型或功能列表的模板。每次引入抽象，先回答：它解决了 LLM 的哪条基本规律？是否能通过证据验证有效？如果回答不了，不做。

### 0.1 LLM 的十一条基本规律与机制推导

| LLM 原生特征 | 与 CPU/传统程序的区别 | 直接推导的内核设计及约束 |
|---|---|---|
| F1 **概率性认知与可错性** | 模型不是确定性函数，不保证正确、合规、可复现或 JSON 合法 | Observation→Proposal→Gate；内核校验、执行和验证；没有事实不确认完成 |
| F2 **请求携带认知状态** | 模型的对话历史不等于可写进程内存；API 也可能由厂商保留状态，但应用不可假设永久存在或跨接收方共享 | SessionStore 为应用事实源；请求快照、工具消息配对、跨重启重建；独立上下文而非共享可变内存 |
| F3 **自回归生成、可复用的前缀计算** | 旧上下文前缀可能被缓存，后缀改变通常不必重算共同前缀；缓存不是永久内存、不是持久化，也非客户端保证命中 | Epoch 内稳定的有效请求前缀、追加式上下文、前缀指纹、provider-aware 缓存候选；新安全规则可强制失效 |
| F4 **上下文有限且有效认知容量有上限** | 输入越长不一定越聪明；工具输出、无用历史、工具定义会挤占注意力和生成空间 | 默认目标窗口 256K（受真实模型能力限制，可配置）；写入即分页、按需证据读取、可控 Epoch 压缩；不盲目追最大窗口 |
| F5 **请求是离散、昂贵且异质的经济行为** | API 成本按 input、cached、cache-write、output、模型和实际路线等不同方式计量，输出和命中事前不确定 | Token/USD 共享额度、admission reservation、真实 attempt usage 结算、未知费用独立、成本按成功任务比较 |
| F6 **LLM 多为远端 I/O，生成是有状态流** | 主要等待远端计算与工具；暂停本地读流不能保证暂停供应商生成；无通用抢占后从同一推理现场续跑 | asyncio 并发槽、协作安全检查点、唤醒与取消结算；禁止时间片抢占式调度，避免无意义轮询 |
| F7 **工具扩展是物理副作用，而模型仅提出参数** | 文本或结构化提议可以请求写文件、网络与真实操作，但不能证明操作完成 | ToolRuntime + SecurityGate、审批、真实回执、幂等、工作树与 writer lease；执行中断的不确定副作用不可盲重放 |
| F8 **输入不可天然可信，模型输出也不可信** | 外部网页、日志及子任务消息可能包含注入、敏感信息或误导指令 | 数据与指令的信任域分离、运行权从可信 owner 派生、0047-RC 出站脱敏与具体接收方 grant；安全优先缓存 |
| F9 **模型能力与厂商协议异质化** | 同一模型别名也可能经不同路由、参数、缓存计算、工具/思考块协议运行 | Adapter/能力矩阵、请求兼容域、默认窗口与预算按模型能力配置、允许独立降级但不静默放松安全 |
| F10 **并行的认知隔离有价值但不是免费** | 子调用产生独立 prompt/输出/费用，并行不会自动产生正确结论；共享前缀不意味共享可变上下文或许可 | 独立 Context 与 ExecutionGroup，共享有界预算、显式信封与只读证据；E1 证明委派价值后再增强 |
| F11 **语义决策与确定性控制可以分离** | LLM 擅长解释歧义但不应该做计数、去重、权限判断、时间排序及确定性规则判断 | 事件驱动/reactor、轻量确定性状态转换、真正必要时才唤醒 LLM；透明 Trace 让决策/运行可定位 |

### 0.2 什么衡量好坏？

**第一层准入门禁**：安全、任务正确性、协议合法性、权限与隐私、可靠性、可证明结算。这一层不能与成本交换，不允许用泄露或虚报完成换缓存率。

**第二层优化目标**：在可比的任务通过率与安全边界下，优先减少实际每个成功任务的 Token/USD 与用户等待时间。以同任务、同模型/路由、同验收、可追踪策略的配对结果为证据。不单看缓存命中率，不单看总 Token 或吞吐量，也不机械要求文件行数下降。未知费用标明覆盖率。

**第三层工程收益**：更容易验证、观测、恢复和演进，开发者改动不牵一发而动全身。以已有代码和真实故障样本维护最小、稳定的内核契约。

由 F1/F7/F8/F11 推导出确定性事件控制内核；由 F2/F3/F4/F5 推导出 Session、Epoch、证据分页和计费门禁；由 F6/F10 推导出协作等待、消息通信、共享资源治理，而非共享内存或抢占式 CPU 调度；F9 要求 adapter 负责差异。Trace 是这些机制在统一边界上自然形成的工程投影，不是模型能力本身。

> 概念测试：若存在 Linux 的机制 M，但无法映射到 F1–F11 的真实问题、可核对验收和更小的实现，不移植 M。若 LLM 有 Linux 没有的特征，如前缀缓存或付费生成，就直接创造适合 LLM 的抽象，不强行套用传统术语。

---

## 1. 一个核心思想：把 LLM 作为不确定的决策函数，把 Harness 作为确定性的事件执行内核

不是“让多个 LLM 像 Linux 多线程那样同时跑”，也不是“让模型通过更多提示词控制一切”，而是：

> **每一次可观察的环境变化产生事件；内核在有授权、满足约束的安全边界接收事件，必要时调用 LLM 作语义决策，再确定性执行其提议，把客观执行结果变成新的事实和事件。**

```text
外部世界 ── 事件/事实 ──► 确定性内核：受理、排队、验证、结算
                                │
                                ├─ 无需理解：直接处理，零 LLM 调用
                                │
                                └─ 需要语义判断：形成 Observation
                                                  │
                                                  ▼
                                            LLM Decision
                                                  │
                                           有约束的 Proposal
                                                  │
                                                  ▼
                                   Gate（权限/预算/版本/依赖/隐私）
                                                  │
                                          可执行动作 / 拒绝原因
                                                  │
                                           Tool / Model / Child
                                                  │
                                         结果、状态、回执与证据
                                                  └─────────► 事件
```

这是一个以事件为边界的闭环，不是让 LLM 决策每个事件。LLM 是认知能力，不是可信的调度器、权限判断器、账本或终态权威。内核也不代替 LLM 推理业务问题。两者相互配合：LLM 提供概率性的选择，内核降低选择后的执行不确定性。

### 1.1 从 Linux 借来的是什么？

| Linux / 事件循环启发 | 在 Harness 中的对应机制 | 不照搬的部分 |
|---|---|---|
| 进程/线程生命周期、等待/唤醒 | ExecutionUnit，运行、等待、安全暂停、结算 | 一个 Session 不等于一个 OS 线程 |
| 进程组/cgroup | ExecutionGroup，父子关系、共享预算、并发槽、级联取消 | 不将 Token 预算类比 CPU 时间片精确抢占 |
| Unix socket / signal / eventfd | 现有 InboxEnvelope、控制事件与唤醒信号；跨进程复用 IPC | 不自己写 epoll、eventfd 或 io_uring；不在 Windows 假设 POSIX |
| epoll/kqueue/IOCP 事件多路复用 | asyncio 事件循环、ready queue、回执条件/Event | 文件描述符“就绪”本身不保证业务事件持久、唯一或成功 |
| perf/ftrace/Perfetto 可观测性 | 状态转换、因果、跨度与实际费用在统一契约旁记录 | 不把 LLM 耗时冒充 CPU 采样；不用每个 Token 打点 |

Linux 的 eventfd 是计数器型 fd，读写使用 8 字节值；本项目不需要新建这个底层机制。Python 的 asyncio 已有平台适配。我们吸收的是“就绪通知、等待谓词、资源边界与副作用结算”的工程思想。独立上下文更接近 Actor 的隔离原则，Go goroutine 本身并不保证不共享可变内存。不要移植 OS 抢占调度或复杂公平调度器。

### 1.2 设计不变量

1. **一份事实一个权威。** 执行、会话、审批、工作树、分支和凭据授权不能被多个并列状态机同时改写。
2. **线程/协程只是一种实现。** LLM 执行单元拥有逻辑身份，不依赖 OS PID/TID、协程对象地址或某个进程存活。
3. **事件是通知和事实引用，命令是受约束的请求。** 事件到达不代表允许执行，也不代表任务成功。
4. **LLM 永远只提出语义建议。** 模型输出不赋予自身权限、预算或调用目标，也不能自行把工作标记为 delivered。
5. **副作用有证据、结束有结算。** 成功、失败、超时、取消、崩溃和未知必须区分。无法证明副作用结果时宁可停下核对，不通过重复执行“自动恢复”。
6. **direct 默认轻量。** 无真实分支活动时不加载 BranchEngine/SignalRouter，不创建 Runtime 调度树；空闲 Session 不消耗模型或持有永久监听任务。
7. **可观察但不泄露。** 诊断不上传原文、凭据或真实路径；遥测不成为第二份业务账本。

---

## 2. 现有基座：这是收敛，不是推倒重来

| 部分 | 现有代码（v0.36.1 核对） | 复用/补齐 |
|---|---|---|
| 执行与回合 | agent/loop.py、round_phases.py、kernel/round_state.py、settlement.py | 保留 RoundTransaction、ToolBatchSettlement；未来在其外收敛统一生命周期 |
| 状态与环境 | session.py / storage、kernel/workspace_state.py | 保留唯一会话历史、版本、缓存、恢复事实 |
| 安全 | kernel/security.py、permissions、privacy_execution、privacy_proxy | 保持单次请求的权限与已签发别名校验、沙箱、L1 不可逆保护 |
| 信封 | agent/branch/models.py 的 InboxEnvelope，含 id、kind、sender、text、urgency、signal_id、hop、wake、request_id | 复用；按实际兼容要求扩充路由/版本信息，不另存重复消息 |
| 分支通知 | branch/engine.py 的 _notify/_notify_async、deliver_envelope、enqueue_trunk_envelope、resume_after_restore | Condition/等待谓词已存在；将唤醒契约瘦身，仍由 engine 管分支业务 |
| 主线输入/回投 | loop.py 的 _drain_new_interjections/_inject_interjections、_deliver_web_result、_HardSteerInterrupt | 保留 tool call/result 成对与 request_id 隔离；统一安全点接入 |
| 持久输入 | app/inbox.py InboxStore，STAGED/QUEUED/CLAIMED、幂等、恢复 | L3 已有可靠输入队列。Core 通过窄接口使用，L1 不得倒置 import L3 |
| 冰冻 | freeze.py 的 FreezeController/Registry，回合等待、父子进程组冻结与解冻 | 已具备主会话 Freeze，区分安全 Pause 与实际进程冻结，不引入第二套 Freeze |
| 资源 | kernel/budget.py BudgetController、llm.py SpendBudget/ACTIVE_SPEND_BUDGET、BranchEngine token 计量 | 09 已提供可信 reservation/reconcile 原语；真实并发模型接线仍未启用，详见 §8.4 |
| 异步生产者 | background.py 的 on_exit、WebHub 的 scheduler/任务队列 | 使用既有回执/状态；只有明确的续跑策略才唤醒模型 |
| 性能与审计 | branch/run_trace.py RunTrace、telemetry.py TurnAccumulator、loop.py merge_intervals_ms、app/audit/scoped_export.py 的 summary/traces.json | 先利用现有记录建立 Trace 投影，审计与性能诊断共享因果 ID |

原始 v0.35.0 的常规主回合会无条件初始化 BranchEngine。v0.36.1 已接入 PR-3a/3b 首批：新鲜 direct 正常回合不加载 engine/router，显式分支与真实恢复资料才触发；本地已验证，原生 CI 见 current-status。PR-3c 状态所有权仍待完成。下面的后台任务/唤醒/资源原语是目标契约，不代表目前已经支持后台自治或无阻塞主会话。禁止绕开现有收敛另建 ExecutionEngine。

---

## 3. 统一抽象：最少的四种实体

| 实体 | 业务含义 | 生命周期与所有权 |
|---|---|---|
| Session | 长期交互空间、会话历史、用户配置与权限引用 | SessionStore；可关联多个任务，但同一可变会话历史仅一个写者；Session idle 并非执行单元等待 |
| ExecutionUnit | 一次有明确目的与结算的可调度执行：主回合/分支 run/受控后台任务 | 逻辑 unit_id + run_generation；现有回合与分支拥有者产生，不是新数据库 |
| ExecutionGroup | 一个根执行及其子执行的资源/取消树 | group_id、parent_unit_id、并发额度、已授权预算与取消范围；资源拥有者唯一 |
| Envelope/Event | 有明确来源、目标和因果链的消息或控制信号 | 现有事件/邮件源的事实引用；可靠性分类决定落盘及确认方式 |

一个 Session 可以没有运行中的 ExecutionUnit，或先后拥有 U1、U2、U3，也可关联在独立上下文中并行工作的后台单元。子任务拥有独立的 session 或可证明隔离的上下文；它与根运行共享 group，而不是共享所有可变对象。一个 unit 可以多轮调用模型、执行工具、等待审批并结束；RoundTransaction 表示内部回合结算，不被 ExecutionUnit 取代。用户 Fork 是新 session 身份，复制已允许的历史/上下文而非复制进行中的审批授权、写者租约或私有回执。

**LLM 原生的逻辑线程**：传统线程执行预先写好的指令，而 ExecutionUnit 在合法检查点根据 Observation 由 LLM 产生下一份 Proposal，内核 Gate 后执行，真实结果再次输入决策。它是运行时生成下一步指令的有界执行，而非运行时重写内核、任意执行自生成程序或不断轮询模型。Session 是长寿命交互容器，ExecutionUnit 是有起止、预算、上下文和取消边界的逻辑线程；空闲 Session 不常驻推理。异步执行、反向通知和资源仲裁的三个原语见 §8.1–8.6。

### 3.1 执行状态与等待原因分成四个轴

避免一个枚举包办 Session、执行、分支业务、停止和恢复等全部含义。

```text
执行状态：
CREATED → READY → RUNNING → WAITING → READY
                    │          │
                PAUSE_REQUESTED │
                    └──► PARKED ┴──► READY
所有活跃状态 → STOP_REQUESTED → STOPPING → TERMINATED

wait_reason：llm_slot / llm_stream / tool / approval / ask / join / dependency /
             timer / io / backpressure / other / none

settlement：OPEN / SETTLING / SETTLED / PENDING_SETTLEMENT

结果：unknown / completed / failed / cancelled / timed_out / interrupted
```

这些是目标语义，不要求全盘新增平行枚举。先为 RoundTransaction、BranchHandle 现有状态建立可验证映射。BranchEngine 的 blocked/awaiting_review/passed/delivered 是业务状态，保留原 owner；“已结束”不等于“已交付”，而 `TERMINATED + PENDING_SETTLEMENT` 也不是可重跑 GC 状态。停下来的进程可能仍持有工作树或外部副作用，禁止凭名称就判定资源释放。

Freeze 是独立的控制覆盖层；PAUSE_REQUESTED 表示已接收命令，PARKED 表示到达安全检查点，冻结/解冻进程树不是同一概念。UI 必须明确区分“等待安全点”“已暂停”“正在取消”“待结算”“冰冻中”。

---

## 4. 事件模型：一个契约，多种可靠性

### 4.1 逻辑事件信封（建议字段，不直接破坏旧 schema）

```python
# 示例规范：优先扩展/投影现有 InboxEnvelope，不引入万能 Context。
@dataclass(frozen=True)
class ExecutionEvent:
    event_id: str               # 来源 owner 的唯一、可重试 ID
    kind: str                   # 稳定、受控的事件枚举
    session_id: str
    unit_id: str | None
    generation: int | None      # 原回合/run 的归属
    source: str                 # 可信来源由控制面绑定，不能由模型伪造
    correlation_id: str | None  # 请求、操作或审批的相关 ID
    causation_id: str | None    # 触发本事件的先前事件
    request_id: str | None
    sequence: int | None       # 同一个 owner 局部顺序，不声称全局顺序
    urgency: Literal["control", "normal", "sample"]
    payload_ref: str | None     # 对已有授权事实的引用，避免大段文本复制
```

如果 `id/kind/sender/urgency/hop/request_id` 已能表达当前需求，则仅采用这些既有字段，按需通过轻量投影实现其他指标。重要的是可确定归属、排除过期事件和查到实际结果，字段数量不是实现目标。真实内容仍由原 Session、ToolResult、Approval、Branch、InboxStore 保存。

### 4.2 三类事件与权限

| 类型 | 示例 | 可靠性和处理方式 |
|---|---|---|
| Control（可信控制） | UserCancel、Pause、Resume、HardSteer、PermissionChanged、Shutdown | 必须可追踪回执，优先于普通消息；来自可信 UI/IPC/控制面，模型不准自行伪造 |
| Fact（真实事实） | LLMCompleted/Failed、ToolSettled、ApprovalResolved、AskAnswered、BranchCompleted、JobExit、TimerDue | 业务事实由原 owner 记账；跨重启必需时持久保存事实 ID，投递可重试，实现幂等消费 |
| Observation（非关键观察） | 流式 UI delta、下载进度、队列长度、诊断采样 | 可以合并/限速、可丢弃过时中间值；不可作为最终通过、失败或预算权威 |

区分 command/event：`PauseRequested` 是命令被接受，不等于 pause 完成；`UnitParked` 才是已安全暂停。审批“决策提交”不等于工具已执行。定时“到期/已排队”不等于任务完成。不能让模型通过把普通文字写成 JSON 事件绕过控制面认证。

事件的 `wake=True` 只表示对目标的续跑请求，不表示权限已授予；SignalRouter、子模型产生的 wake 建议同样必须过授权和资源门禁。

---

## 5. 协作等待与唤醒：从 epoll 学习，但不另造 EventMux 运行时

统一的是可观察的等待语义与可复用的最小通知接口，不是所有子系统都必须嫁接到一个巨型 switch。现有 asyncio.Event/Condition、队列和已写好的 IPC 是底层实现。开始只做薄投影/适配，暂不新建一个 EventMux 类统治全部协程。

### 5.1 核心交付机制

```text
生产者完成真实业务事实
    │ 保证事实可读取（需要恢复的先持久化）
    ▼
按目标接收域提交事件/回执 ID（已有 owner 的队列）
    │ 发出 wake/pulse，重复通知可以合并
    ▼
等待者检查真实谓词（队列是否有未消费事件/依赖是否已完成）
    │ 有资格才 claim
    ▼
唯一消费所有者处理 → 原业务事实提交 → ACK
```

- Event/Condition 只负责把等待者叫醒，不保存可靠事件。先发布事实，再通知；等待要在协调锁/同一事件循环里重新检查谓词，避免“先检查空队列，后开始等待”导致 lost wakeup。唤醒信号可以合并，但任务事实不能因此丢弃。
- 同进程通过 asyncio 等待原语，跨线程通过 call_soon_threadsafe 或现有跨线程桥接，跨进程复用 agent/ipc.py 幂等 operation ID 与可靠 owner。严禁直接跨线程操作非线程安全队列或 Event。
- 至少一次的可恢复交付由相同 event_id / request_id 去重；不可声称外部不可逆副作用“exactly once”。如果实际副作用可能完成但回执丢失，状态是 uncertain/pending settlement，由业务 owner 查询/人工确认，不自动重试。
- 每个活跃 unit 有必要的协程等待；不为所有历史 Session 创建永不停止的 task。空闲 Session 以事实留档，中央已有应用生命周期入口在有真实需要时触发，不能依赖常驻内存。
- bounded queue、进度 coalescing、事件 TTL 适用于观察类；终态、取消、审批、写者 lease 不能被进度消息的 backpressure 静默挤掉。
- 对控制事件和普通事件使用独立受控仲裁或保留槽，确保 Cancel/Pause 能被处理；不引入复杂优先级调度或 LLM 时间片。

### 5.2 空闲唤醒与反向通知

定义三种策略，默认 **notify_only**：

| 策略 | 空闲父会话收到子/后台完成时的行为 |
|---|---|
| notify_only | 保存/显示事实，零模型请求；用户下次打开或发消息时按需读 |
| authorized_continue | 仅本次明确授权 Task/Group，且预算、截止时间、权限、lease、session 状态都允许时领取唯一执行单元，发起续跑 |
| resume_waiting | 已有阻塞的执行单元在依赖或回执满足后重新进入 ready；这是原任务续跑，不新开额外循环 |

当父 Unit 在等待 LLM 流式输出时，普通子通知不硬中断：先记录，待下一安全点注入；仅可信用户硬转向/真正取消按现有机制中断。返回结果用精简 Fact + 稳定引用（原文按需 result_read/search），并标注工具输出是非可信数据。消息只能到被授权的目标会话/接收域，不能通过 router 把一个项目的秘密转发给另一个项目。

授权续跑必须记录触发策略、任务 ID、剩余总预算、最长续跑窗口和最大次数（不设未经证据的新全局常量；优先复用现有用户额度）。同一终态只触发一次；设置变更、任务完成、用户暂停、取消、预算耗尽、权限撤销等情况立即停用。自己的自动续跑产生的进度通知不得再无限唤醒自己。失败时由用户明确重新开始或在原任务允许的有界重试内处理。

---

## 6. Pause、Freeze、Cancel、HardSteer 是四种不同的操作

| 控制 | 不变量 | 实现方向 |
|---|---|---|
| Pause | 不启动新的模型/工具，等待当前不可拆分事务结算后进入安全检查点 | 协作式 request → ack，保存续跑游标 |
| Resume | 同一被授权任务、在最新权限/版本/预算下，从允许的 checkpoint 继续 | 验证 generation、owner、lease，唤醒实际等待单元 |
| Freeze | 本地活跃进程树/协程的暂时冰冻，存在当前进程内状态 | 复用 freeze.py 已有能力；确认平台、已登记 PID 及身份，不保证暂停远端 provider |
| Cancel | 停止并尽快推进结算，各子单元与任务拥有者传播取消；取消优先于普通 Pause | 复用 LRO/取消链、进程组，终态/未知明确 |
| HardSteer | 用户明确改变正在运行任务方向，旧请求/结果代际失效 | 复用 _HardSteerInterrupt，保留已完成工具的真实事实；不拼接半个工具消息 |

**安全检查点**：一次模型请求完成或明确失败并记录 usage；tool_calls 与所有必要 tool_result 配对；执行中写操作已 commit/rollback 或登记待结算；审批和工作树 owner 明确；没有尚未确认归属的外部副作用。需要重新审批、工作树 HEAD 已变化或 session revision 已改变时，恢复须重新校验。模型流式 I/O 无通用“在第 N 个 Token 暂停并继续同一个远端请求”的保证，因此普通 Pause 可等待当前流结束；若用户选择立即停止流，按取消/中断结算，并在协议支持时才在后续重新请求。不要承诺冻结远端生成或 token/cost 停止。

持久化 Parked 状态是安全检查点与 resume 信息，并不序列化 Python 协程栈或保存任意 shell 进程内存。进程重启后要经原有 Session/Branch 恢复和 writer lease 验证；旧句柄、旧 PID、旧审批不直接复用。已知可以安全恢复的继续，未知外部结果进入待结算，不能反复重放命令。

---

## 7. LLM 在整个体系中的位置：语义决策，内核调度

### 7.1 三条处理路径

| 决策 | 处理者 | 模型调用 |
|---|---|---|
| event 归属、是否已见、谁有权、依赖是否已满足、slot 是否可用、应该等待或结算 | 确定性代码 | 0 |
| 根据当前用户任务理解事实、判断缺哪些证据、是否继续调查、产生工具调用/委派提议 | 根模型或当前 unit 的模型 | 已有主回合 |
| 信号要通知哪一个不确定目标、是否矛盾需要额外调查 | 可选 SignalRouter；静态规则可决定时不调用 | 仅确有语义不确定性且预算允许 |

LLM 是被内核在合适边界调用的决策函数，**不应成为每个事件的消费者**。如果子任务按用户给定 acceptance 完成，内核能够确定目标父单元就直接投递，不额外调用路由模型。模型可以提议待办、委派、暂停等待、交付，但提议属于不可信输入，不能自动获得新增文件写权限或自动分配更大预算。

### 7.2 Observation → Proposal → Gate

Observation 使用现有 SystemPrompt、会话历史、工具结果和显式 event reference，通过 ContextPipeline 保持主线前缀稳定。按先后顺序追加必要的只读事实，不因每次进度变化改写旧前缀或系统提示；对大型日志继续使用现有 out-N 留底、result_read、按需读取。跨模型/Fork 尊重 0047-RC 的同 OS 用户稳定别名、不同接收方独立 grant；不为 KV cache 复用牺牲安全与协议正确性。

提议可以是现有工具调用或结构化请求，不需要额外强迫主模型每步输出一份“行动计划 JSON”。只有确实需要机器解析的结构化反馈才使用已有 generate_structured。Gateway/Tools 验证参数、来源、权限、审批、项目根、依赖、revision、额度。无法安全执行的提议返回清楚的原因，让模型在同一授权边界内重新选择。

### 7.3 并发示例：网络排障（合成）

用户要求“定位包丢失，限制预算，只读调查，必要时叫我确认”。根模型列出两个假设，提议两路独立日志取证。内核校验两个子任务均只读、有剩余额度及 slot，派发恰好一次。子 A 完成通知父；子 B 因权限不足发出 approval_needed，内核产生真实审批项，不由 LLM 自行批准。父明确等待两个结果，此时 await 条件只有 A 满足，因此继续等待或按原契约选择收敛。

B 结算后依赖就绪，主模型在安全点拿到两份带事实引用的总结并进行交叉判断。如果发现需要写入配置，模型只提出工具参数，内核按权限审批决定能否执行。最后验收与结算 owner 记录真正结果；任务终态由验证、合同与副作用回执支持，不能仅因为模型说“完成”就交付。

独立子 Session 的原始上下文不直接共享写入；共享证据走只读产物/显式消息。只有需要并行写入时建立可证明隔离的 Worktree 与 writer lease，交付前验证依赖闭包、版本及权限。绝不以合并整个 combo 偷偷交付未选中的任务。

---

## 8. 执行组与资源门禁：最小化，不是 CFS

- 复用现有 BudgetController、SpendBudget、BranchEngine token_budget、llm/call usage 与 SessionStats。先盘点哪些计量真正共享，避免多个互不一致的账本。ExecutionGroup 仅标识共同资源和传播范围。
- 模型请求并发与工具并发分开（provider/account 限额、工作区写者、CPU/IO 负载的物理瓶颈不同），优先复用现有 semaphore/并发预算；若 E1 和 trace 证实竞争才加针对性公平策略或限流，不增加时间片抢占。
- 防止并发透支的关键是请求前的有界 reservation、完成后的实际 usage reconcile。将该逻辑补在已经掌握调用和计价的 gate/owner，不另造账本。估算不足、未知价格/usage 时作为 unknown，不假装零费用；不得宣称仅靠预估实现供应商侧精确硬金额控制。保守预留、停止新增请求和事后结算并用。
- 成本分类 main/branch/router/compaction/suggest/digest/verify 等沿用现有 purpose；辅助成本计入同一授权总量但不污染主链上下文预算、缓存或 TTFT 指标。
- 依赖就绪、并发槽可用、预算且任务未被禁止才 dispatch。等待审批或等待 join 不占用正在调用 LLM 的 semaphore；工作树 lease 按其真实写者状态持有，不能因等待就无条件释放。
- Cancel 传播树必须保留 inherited 责任与 owner 边界：父取消通常传递给本轮受其管理的子执行，借用外部任务不误杀。保留 pending_settlement、release ack、终止进程树证据与现有恢复语义。

### 8.1 三个原语：使交互与执行真正解耦

**目标体验**：用户要求后台分析 A 后立即可以继续在同一交互 Session 问 B；A 在独立上下文依既有授权推进，结束产生可查询回执，用户无需反复询问进度。内核只提供机制，是否委派、使用何模型、什么时候请求进一步决策由可选编排策略决定。不是每个 Session 永久运行一个 AI，更不是给每条消息额外开模型。

| 原语 | LLM 特性推导 | Core 必须保障 | 编排层自行决定 |
|---|---|---|---|
| P1 独立执行单元（detach） | F2/F6/F7/F10：上下文隔离、付费流不可抢占、工作可长于交互 | 任务身份与运行代次、独立上下文及 writer lease、终态和真实可查询回执 | 是否后台化、任务分解、模型选择、交付契约 |
| P2 持久消息/受控唤醒（notify/await） | F6/F8/F11：远程等待、数据不等于授权、事件无需推理 | durable fact→通知→唯一领取→结算，因果、去重、恢复与授权 | 默认只通知，或在已有任务授权内等待/续跑 |
| P3 有界资源准入（admit/reserve） | F5/F6/F9：真实调用收费、路由差异、长流占槽 | 同一资源账本、可信上界、交互优先、未知费用阻止新增发送 | 交互槽上限、后台预算分配、缓存友好排序 |

这些动词是接口语义，不是要新增三个 Manager、三个数据库或三个常驻 LLM 工具。P1–P3 复用 §3 的四种实体；下面的任务契约属于 ExecutionGroup/既有任务记录的关联字段，不引入第五套执行状态机。

### 8.2 P1：任务身份、前台/后台执行与交互入口

区分逻辑任务与某次运行：`task_id` 是稳定业务身份，关联持久授权目标、acceptance、所属 session/group；`unit_id + generation` 是本次执行身份。一个任务可以经过多次合法恢复/明确重试；旧运行回执仍需原账本结算，但不能把旧结果挂到新任务上。任务不是 Session，启动新前台问答不等于取消、替换或重新授权后台任务。字段建议如下（已有同义字段直接用，逐项验证实际 owner，不强制新类）：

| 字段组 | 内容 | 权威 |
|---|---|---|
| 身份与目标 | task_id、owner session、group_id、目标、acceptance、input/context ref | 现有任务/分支记录及 SessionStore |
| 授权与资源 | 权限/接收域引用、workspace/write policy、预算引用与限额、deadline、最大续跑次数 | 权限与资源拥有者；授权来自可信控制面 |
| 当前执行 | unit_id、generation、lease、checkpoint ref、state/outcome/settlement | RoundTransaction 或 BranchEngine |
| 交付 | fact/result ref、提交版本、delivery receipt、pending settlement | 原工具/工作树/验证/任务拥有者 |

**后台化必须发生在安全边界**：前台模型提议或用户明确发起 → Gate 验证目标、权限、额度及隔离能力 → durable task record/唯一 operation_id → 独立 unit 领取并运行 → 前台收到 accepted/queued 回执即可结束或继续其他无冲突工作。accepted 只是已受理，不是已完成。不得对任意正在流式生成的旧 Agent 直接 detach、迁移协程栈或假装无损切断远端请求；可等待闭合点再移交，必要时原运行明确结束后从检查点起新代次。

- 前台共享同一交互历史时只允许一个 writer，复用 SessionLease/SessionStore；后台使用独立 session 或独立且可证明隔离的已有分支历史。主 UI 聚合任务列表与通知只是投影，不把两个模型同时写进同一 transcript。用户在 A 运行期间问 B，B 启动独立前台回合；若前台自身仍忙，输入入队或按已有硬转向规则处理，不开第二个同历史写者。
- 上下文按目标传递最小必要证据/快照，禁止共享可变 Agent、工具缓存、LLM 客户端请求状态、未闭合 tool_calls；消息进入主线须在协议安全点。前台新话题不会默认广播给 A；明确指令通过目标 task_id 进入其信封，只有已授权交互才是任务修订。
- 工作区只读可共享受控快照；互相冲突的写操作需工作树或真实资源排他 lease。LLM 并发不等于命令、网络、Git 提交也可并行。交付由当前 workspace revision、验证及依赖闭包决定，不因后台报告完成自动合入。
- 用户只取消当前前台回复，默认不误杀此前明确独立受理的后台 A；cancel(task/group) 针对指定任务与其继承子单元，cancel all 才全局停止。任务若依附前台、未获独立后台授权，仍按原父子取消契约传播。后台独立不是突破原任务权限或预算，不因聊天切换延伸授权。
- 浏览器断线与任务结束是不同状态：应用服务仍存活可续跑已受理工作，UI 通过权威快照重连；服务崩溃后只有持久检查点与已证明不再活跃的 owner 才能恢复，远端未结算调用保留 unknown。首期同一服务进程内 asyncio 实现，不等于系统级 daemon、跨机器迁移或关机仍在运行。

### 8.3 P2：可靠交付、反向通知和自动唤醒

采用 §4/5 的既有信封/InboxStore 契约；InboxStore 当前主要保存用户/恢复输入，不能假设任意后台结果已经支持这一语义。先选一个后台退出或分支完成路径，用最小扩展实现下面序列，并保留原 owner：

1. 完成者先提交实际事实及结算状态，生成稳定事件身份（原 owner + task_id + generation + 终态/回执版本）。记录受理时目标与授权；不能靠模型提供的字符串决定 receiver。
2. 如果业务事实和可消费通知同一存储事务可一起提交，则原子提交；跨不同已有存储时，必须保证事实内已有可重放的投递标识/目标，恢复器按确定性 ID 重建未 ACK 的通知。不能宣称两次独立写盘就是事务，也不能要求每次查询历史 Session 调 LLM 或实例化 BranchEngine。
3. 仅在有可靠事件持久化证据时通知等待者；唤醒是 hint，消费者读取真实谓词。进度可合并，终态/审批/取消保留。消息投递重试去重；旧 generation 只能结算原 run 或投影历史。
4. 消费者在唯一 owner/lease 下 claim(event_id, target generation)，校验目标、状态、generation、policy、依赖及用户授权。采用 notify_only、resume_waiting 或 authorized_continue 三态（§5.2）。对同一已存在任务的等待解除与新一轮付费自主运行必须区分。claim 之后暂停/撤权/取消优先要求重新校验。
5. 提交实际消费结果/续跑 operation receipt 后 ACK。重启若“事实已提交、通知未投递”则重建；若“已领取但未发送”可安全释放/重新领取；若“已发送、回执未知”则只恢复核对，不自动重发收费模型/不可逆工具；若“已结算、ACK 尚未写”则重放 ACK，不二次执行。未知来源或丢失事实引用不得被转换成成功终态。

默认后台终态只产生人可读通知 + 稳定 result ref，零 LLM 调用；已有等待者按真实条件唤醒；空闲 Session 自动续跑仅本任务授权，带 deadline、最大次数、剩余额度、当前权限、可验证检查点，全程可撤回。根据同一终态 identity 单次消耗 wake entitlement，不以重启、重连、重复通知、模型自行输出“请唤醒”重新授予。新一轮 LLM 有独立 attempt 记录与新的请求预算，超过任一限制只通知。无事件无模型，无任意定时轮询；恢复/Scheduler 使用已有生命周期触发器，不给每个历史 Session 一个常驻协程。

### 8.4 P3：共享预算、交互优先与可证明的并行

**v0.36.1 实际状态**：`llm.py` 的 `SpendBudget.verified_reservation/mark_sent/settle` 与 `BranchEngine.verified_token_reservation` 已实现受限可信原语（09 修订）。生产模型请求仍由 `serial_admission` 串行护栏控制；未覆盖完整实际 attempt/价格/重试上界，也未证明共享 LLM 客户端并发隔离。详见[审定实施手册的 09 记录](event-driven-trace-cache-implementation-PLAN.md)。P3 是该原语的后续可信生产接线，不再写第三份预算账本。

**资源分离**：同时约束 provider/account 实际请求槽、任务组 Token/USD、上层授权总额及 workspace/tool lease；等待式阻塞不占已结束的模型请求槽，但仍可能占工具进程或 writer。整个后台任务存在不等于持续占模型槽。主/子模型切换需重新报价和能力校验，已有预留不能跨未知路由复用。

预算流程（设计伪码；不是新公开接口）：

```text
ready unit -> 当前授权/快照 -> 可信路线 + attempt 上界报价
    -> 同一预算 owner 原子取得 Token/USD reservation 与请求槽
    -> 发送边界再核验权限、generation、期限、价格、reservation
    -> 持久化可恢复的 send intent/unknown 标记 -> 实际发包
    -> 真实 usage/所有物理 attempts -> 幂等 settle -> 释放本次槽
```

- 任何给定预算作用域内，已知实际消耗 + 活跃的已验证预留不得越过授权上界，Token 和 USD 分别约束；嵌套组从同一池受理，父/子账项不得重复累计。避免先拿一份额度再无限等待另一资源，使用协调 owner 或固定获取顺序 + 失败立即归还未发送预留；不可持有全局锁等待完整工具任务。
- 1B 必须证明实际缓存写入/读取、uncached input、真实输出限制、重试 fallback/物理 attempt 及价格，逐次核对 provider 是否实际采用该限制。无可验证报价、未知 usage、越界或存在旧发送未知时，不得用 chars/3 或默认输出数解除串行；保持旧串行事后熔断或拒绝预算受控并发，明示不是绝对账单硬上限。
- 发送意图已持久化但崩溃前是否实际发包不可确知，宁可保留 unknown；未发送可以证实时才释放不产生账单。USD 的当前内存 owner 尚需补可恢复的发送事实/账本接线（不要把 Token continuation 的未知标记等同全局费用持久化）。重启通过原事实和 attempt identity 对账，不能重新初始化余额而忘记上一代支出。
- 控制面查询状态、取消、批准等走确定性路径，不占模型槽、无新模型费用。对于确需模型的前台交互，首期 opt-in 在**同一实际 provider/account 容量 N ≥ 2**且预算允许时保留一个槽给可信交互入口（背景同时在途最多 N−1）。这是政策参数，不是多开 N+1 连接；若 N=1、预算不足、缺可信上界，就仅支持零模型控制回复和排队优先下一个合法槽，UI 明示语义回复等待，不承诺瞬时答复。全局、账户、任务组各层约束均必须成立。
- 前台优先只影响未来 admission，不中断正在生成的后台请求、不提前释放未结算资源、不借预算额度。已有用户授权的独立新任务可使用其合法新预算，但仍受总额度和账户容量约束，不自动为后台申请新钱。模型不得自行将普通后台任务标为 interactive。后台在合法剩余槽内继续；采用已有 FIFO/等待谓词，若证据显示饥饿再加有界公平规则。cache 热度仅 §13.6 的次级排序。
- 交互保留槽初期不借给后台，避免“空闲借用后无法抢占”破坏响应承诺；若实测利用率代价过高，可另作可选软保留/下一槽优先策略，真实展示其不能保证立即进入。没有厂商并发与预算准入证据，不改变默认串行。

### 8.5 内核公共语义与上层编排策略的边界

只需薄适配既有入口，例如 `submit(task_spec, operation_id)` 返回 accepted/queued receipt、`observe(task_id)` 只读查询、`await_fact(predicate)` 等待既有授权、`deliver(event)` 持久通知、`control(target, action)` 与原 Cancel/Pause 协议、以及已实现的 verified reserve/reconcile。名字仅描述行为；先寻找现有 app/turns、InboxStore、branch/engine、IPC 等同义操作复用。L1 以窄协议接受 L3 的持久投递/控制能力，不反向依赖 app/web。

| 策略 | 同一内核之上的行为 |
|---|---|
| direct（默认） | 前台单 unit；不加载不需要的分支引擎、路由或后台队列，无额外 LLM |
| foreground delegate | 主模型发出子任务并在授权内等待依赖；结论回原单元 |
| background delegate | 明确受理的任务可独立推进；前台可处理新话题；默认通知结果 |
| orchestrator（候选） | 在用户给定目标内由强模型规划/复核，轻模型执行、必要时调整分工；决策使用相同 Gate 和任务契约，不另实现运行时 |

**并发的收益是缩短关键路径，不是增加 Worker 数量。** 三路独立取证各耗时 2 分钟，串行约 6 分钟；资源、预算和依赖允许时并行理想约 2 分钟，再加派发、冷启动、通信、验证与汇总开销。存在 A→B 依赖就不得抢跑；重叠证据应按同 revision 去重或共享只读 ref，而不是三个模型重复读取。LLM 做语义任务分解；内核验证已声明依赖、共享资源与准入。首期复用既有依赖等待谓词，不为该例另建 DAG 调度系统。以真实关键路径、wall-time、通过率和每成功任务成本裁决，不能声称并行必然省 Token。

可借鉴 [DeepSeek 公开的 Super Agent 研究原型](https://github.com/deepseek-ai/dsh-superagent-prototype) 中任务身份与执行分离、交互优先、后台事件通知等具体思想。只是公开参考，不代表其架构等同于本项目或其他产品内部实现；本项目不额外复制其 role/manager/ticket 全套对象。机制各自验证；是否启用 orchestrator、强/轻模型比例及任务优先策略取决于 E1 实测和用户需求。

### 8.6 最小验收场景（与 E01–E14 共用，不另建评测框架）

| ID | 必须注入的场景 | 硬断言 |
|---|---|---|
| P1-01 | fake 长背景 A + 同一交互 Session 的 B | A 不被 B 取消；B 使用自己合法上下文；有合格请求槽时 B 在 A 完成前开始，单 writer；无槽时控制回复仍可用 |
| P1-02 | A、B 并行试图修改同一工作树；Fork 后权限不同 | 只有合法 writer 或隔离工作树；未经许可无交叉读写/合并；前缀复用不能扩大权限 |
| P1-03 | 前台切话题、重连、取消前台、取消 A、取消 group | 对象范围正确；后台状态归属和结果不串线；最终全部已知资源回收或待结算 |
| P2-01 | 事实提交后杀进程、通知前杀进程、claim 前后/ACK 前后杀进程 | 同一事实可重放、同一活动领取唯一；终态真实；无静默丢失、无重复实际副作用 |
| P2-02 | 发送后断流、未知回执、重启、过期 generation | 旧请求独立结算或 unknown；不自动发第二次；不推进新 run 的历史 |
| P2-03 | notify_only、重复完成、过期/撤权、通知洪水、暂停后收信 | 未获授权或已暂停零新增付费调用；有效续跑只一次；终态、控制优先 |
| P3-01 | N=2 与 N=1；后台试图塞满 slots；用户询问/取消 | N=2 保留合法交互槽且总限制不破；N=1 明示下一槽等待；确定性状态/控制不被模型阻塞 |
| P3-02 | 并发 Token/USD 报价失败、价格变化、取消前后、重复 reconcile、跨进程崩溃恢复 | 真实在途单次结算、未知量 fail-closed；不泄漏未发预留；不重置剩余额度；无可信上界仍串行 |
| P3-03 | 同客户端两任务请求、同 receiver 与跨 receiver 两组 | 请求、attempt、usage、privacy binding 不串线；禁止为缓存放松授权 |
| P0 | 在未启用后台策略时跑普通 direct 与只读历史诊断 | 旧黄金轨迹、零新 LLM/后台调度树、无需加载 BranchEngine/SignalRouter |

P0/P1–P3 测试均先用合成 provider、真实 SQLite/持久 owner、并发 barrier、故障注入与必要 Web 重连用例，避免 sleep 猜时序；再做 Linux/Windows 原生恢复验证。实际并发启用需 C0 和 E1 授权后同模型/同任务对比交互 TTFT（p50/p95）、队列等待、任务完成率、端到端耗时、总费用/覆盖率、背景吞吐及无效唤醒次数；禁止只用 B 更快掩盖 A 成本暴涨。现有审计/Trace 投影记录 task/unit/generation/causal IDs、queue_wait、reservation 状态与实际 attempt；不输出授权原文，控制/观察不发额外模型请求。

---

## 9. 工程红利：统一事件带来的可观测性与性能剖析

**这不是白捡的零成本功能。** 统一状态转换和边界 ID 后，性能剖析的增量开发成本很低，但需要正确的时间、因果、归属与脱敏口径。最划算的是先把已经存在的 RunTrace/TurnAccumulator/merge_intervals_ms/llm.call/context snapshots/audit export 映射成可回放的跨度，再根据实测缺口补打点。不要等所有执行重构完成才做第一份 Trace。

### 9.1 一条 Span 的公共投影（不是新业务事实源）

```python
@dataclass(frozen=True)
class SpanView:
    trace_id: str       # 导出内的合成根 ID，无真实会话 ID
    span_id: str
    parent_id: str | None
    unit_id: str        # 导出内合成 lane ID
    generation: int
    category: str       # LLM_WAIT, LLM_STREAM, TOOL, APPROVAL, JOIN, PAUSED...
    start_us: int       # 相对该时钟域原点的单调时间
    duration_us: int | None
    status: str
    confidence: str     # measured / derived / incomplete / unknown
    metrics: dict       # 严格白名单数值和有限枚举；非任意 args 原文
```

记录与投影边界：
- 现有执行所有者发出开始/结束/状态转换（原 owner 负责真实结算），公共 telemetry sink 只做追加或安全投影。不允许 Trace 反向推进状态。
- 首批只标记粗粒度边界：回合 admission/ready/等待并发、LLM request start/first meaningful delta/terminal、tool begin/end、approval ask/resolved、pause requested/parked/resumed、branch fork/run/complete/join、后台命令 exit/reap、cancel requested/settled。
- 关联 request_id、operation_id、run_id、父子关系；不能仅用线程/PID 推断因果。单机使用 monotonic_ns 计算跨度及相对微秒；各进程/远端时钟域分开，只有明确同步证据才排到统一时间轴。墙钟漂移和系统休眠须记录；无法对齐时独立泳道/标识 unknown，不能虚构关键路径时长。
- 没有开始或结束证据的跨度标 unknown 或 incomplete。历史只有 duration_ms + 可信结束时间时可 derivation 并标识来源，不倒推出假 TTFT。跨远端/不同机器的先后可以用 message causal edge 证明，不能凭未同步时间排序。
- 不每 token 打点；进度采样合并，终态与结算事实不能靠采样。审计导出流式处理、下游慢不反向阻塞 Core；未知数据不用于质量或预算 Gate。
- 可观测性故障不应破坏主任务安全：安全事务使用已存在持久层，诊断采集缺失明确报告覆盖率。独立测试记录开/关采集耗时、写入量、丢弃计数。任何明显额外成本需评估是否值得。

### 9.2 三种高杠杆视图

| 视图 | 维度与指标 | 能解决什么 |
|---|---|---|
| 全链路泳道（Perfetto Timeline） | 主 Unit、各 branch run、LLM、tool/bg、approval/join 等独立 lane；横轴真实相对时间；颜色区分 TTFT、stream、工具、等待依赖/审批、暂停/结算 | 看 5 分钟到底卡在模型供给、首字、串行取证、审批或等待子分支 |
| Token/费用火焰式分解 | Session/Unit → 本次模型调用/compaction/router/辅助 LLM → 独占费用叶子，分别画总 input/output/cached token 与已知 USD | 找出工具 schema 税、长上下文、模型切换、辅助调用、分支的实际成本 |
| 回合 × 文件/工具热图 | 横轴 round 或时间桶；纵轴稳定匿名文件/工具分类；重复读、同版本读、编辑重试、前缀变动、错误原因、无产出步等分开指标 | 找高频 shell 绕路、反复读取、失败重试与缓存抖动，指导减法 |

**严禁错误口径**：
- 并行工具 wall-time 不是各耗时相加；merge_intervals_ms 用区间并集，关键路径使用真实因果/依赖边。主回合 elapsed 与所有子耗时和分别展示，不把并行时间当作串行损耗；没有可靠因果数据就仅给泳道证据，不声称已算出关键路径。
- TTFT 是请求至供应商首个可观察事件（应明确 first-visible 与 first-token/first-reasoning 区别）；provider 的内部 thinking 时间未明确返回就 unknown。总生成时间与 thinking/TTFT 避免重复。
- 费用图不能父子重复累计，也不能把同次工具调用的请求输入反复计费；每个实际 provider attempt 是原子计费叶子，retry/compaction/辅助单独归属。已缓存输入与总输入口径区分。未配置价格项显示未计价 token、费用覆盖率，拒绝把 unknown 当零。
- 文件热图按脱敏稳定文件 ID + workspace revision 归并，修改后重新读取不一定浪费；读过但未消费只在有确定证据时归因。prefix_changed 与实际 cache miss/命中分开，不把 Schema 估算的 tok·step 当计费 token。
- CPU perf 的采样火焰图是调用栈样本权重；这里是“调用成本层级分解”，不要把宽度解读为 CPU 占用或实际 elapsed。

### 9.3 两阶段落地：先导出 Chrome JSON，后判断内嵌 ROI

**P-TRACE-0（高 ROI、独立于 PR-3b）**：在现有审计导出层增加确定性转换器 `app/audit/trace_export.py` 或合适现有投影模块。输入仅接受**已授权且通过 strict 安全投影**的 session/traces 数据；绝不直接把 raw JSONL 全字段变成 args，也不猜测未记录事件。沿同一套 scoped export 选择器、取消、进度、档案、清理及 manifest 启用独立格式项（不改变默认导出行为）。

Chrome Trace Event JSON 可使用可观察完整跨度 `ph:"X"`、时间点 `ph:"i"`、轨道名 `ph:"M"`；只在真实存在配对/因果时进一步使用 start/end 或 flow。合成整数 pid/tid 表示逻辑 ExecutionGroup/Unit 轨道，不输出实际 PID。时间为相对微秒（ts、dur），不同可信时钟域分开；输出 `traceEvents` 封装及必要的 displayTimeUnit。先单独合成 demo，不处理真实包前宣称已兼容。

```json
{
  "traceEvents": [
    {"ph":"M","name":"thread_name","pid":1,"tid":1,"args":{"name":"Main"}},
    {"ph":"X","name":"llm.wait_first_visible","cat":"llm","pid":1,"tid":1,
     "ts":1000,"dur":820000,"args":{"span_id":"s1","status":"measured"}},
    {"ph":"X","name":"tool.execute","cat":"tool","pid":1,"tid":2,
     "ts":900000,"dur":200000,"args":{"span_id":"s2","unit_id":"u2","status":"completed"}},
    {"ph":"i","s":"t","name":"branch.completed","pid":1,"tid":2,
     "ts":1100000,"args":{"unit_id":"u2"}}
  ],
  "displayTimeUnit":"ms"
}
```

纯合成样例。用户手动打开本地 JSON 文件或拖入 Perfetto UI。官方 [外部 Trace 格式说明](https://perfetto.dev/docs/getting-started/other-formats) 确认支持 Chrome JSON；[系统 Trace 使用说明](https://perfetto.dev/docs/getting-started/system-tracing) 指出正常查看在本地浏览器解析，使用 Share 等操作会有外发边界。xStreamGent **不自动打开外站、不 postMessage 原文、不上传 trace、不生成公开链接**。如用户担心外部网页、浏览器扩展或联网风险，可使用本机离线查看器或独立自托管 Perfetto。即使用户选择打开外部查看器，也仅交付已脱敏的导出文件。

**P-TRACE-1（测量后再做）**：先用外部查看器、导出的聚合 CSV/JSON 和本地 CLI 证明使用价值。若日常重复排查需要，再在现有 Web 审计工作区加轻量泳道/矩阵与成本层级图。遵循 `web-ui-contract.md`，共享投影、过滤器与审计导出权限，不把 3000 行 audit.js 再塞大块状态机、不引入重型图表框架、不新建第二套事实源。窄屏优先按任务折叠、详情抽屉；性能测试证明确实够用再合并。

### 9.4 隐私、体积与故障恢复

Trace 导出是一个新的外发边界，必须复用 0044/0047-RC 与导出 LRO：
- 字段 allowlist：轨道 ID、跨度 ID、类型、相对时间、状态、数值指标、有限 enum，默认统计型。删除真实 Session 标题、模型 endpoint、API Key、账号、原始 prompt/reasoning/tool arguments/output、host/IP/MAC、文件路径、命令、原始 PID/TID、绝对时间及 TZ；匿名化轨道与文件键使用导出级作用域，避免跨分享包关联。不使用在线稳定本机短码当作对外分享跨包标识。
- 已知费用是否包含继续跟随 include_cost；价格与真实模型 ID 依照原审计规则。费用默认不导出金额，未知已计价覆盖率显式展示。不得把日志里字段名包含 secret 时只遮值而原文泄露到 args。
- 两层验证：先严格 projected schema + redact，后输出 JSON 的 key/value 全量敏感 canary 与结构校验；只有 SHA/manifest 校验完成才提供下载。只从完成且拥有者已授权的包生成 Trace，避免隐含读取或上传其他会话。
- 审计阶段无预设总数据限制，但受实际资源约束；按条流式转换、异步 I/O、展示生成进度、允许取消、失败清理过程文件、正式文件本机留档与用户手动清理。JSON 写临时 + 完成后原子提交，不开放半成品，重启可证明恢复到确定性输入快照再重新生成。禁止因为 Trace 长而一次性读整包进入内存。
- 热图如确需文件身份，默认只输出匿名 stable ID（仅本次导出范围），可见原始文件名是额外授权的本机私有视图，不写进共享包。

### 9.5 验收：先把数据做对，再做图

| ID | 测试 | 验收标准 |
|---|---|---|
| T01 | 合成串行 Main LLM→Tool→LLM | Chrome JSON 可解析、已知跨度时长正确、顺序正确 |
| T02 | 并行两分支、等待审批、网络工具耗时重叠 | 泳道并行；墙钟不重复累加；join 与完成因果可解释 |
| T03 | 取消、请求超时、process exit、主机崩溃导致缺 end | incomplete/unknown 标识；不生成虚假完成跨度或负 duration |
| T04 | 跨进程/远端时钟偏移及墙钟回拨 | 不得错误拼接不同未同步时钟域；可证实因果与时间覆盖率独立 |
| T05 | 重试、缓存、辅助 compaction/router、未知价格 | token/费用叶子与原账本对齐，无重复计费；按覆盖率报告未知 |
| T06 | 物理地址、主密钥、手机号、路径、命令、真实 ID 等合成脱敏 canary | 新文件字段与名称无泄露；manifest/hash 合格；禁止将测试私密数据提交 |
| T07 | 容量增长、大量事件、导出暂停/取消/重启 | 内存有界、进度可见、无可下载半成品；取消/失败清理过程文件完整，已完成档案仍在 |
| T08 | 独立 Trace 查看器 | 至少真实导入一次合成文件，未知跨度正确标注；不依赖登录/上传才证明兼容 |
| T09 | 采集开/关、冷/热、响应延迟 | 统计新增开销，连续事件不过度写盘，正常 direct 不额外调用模型 |

初始测试建议 `tests/test_execution_trace_export.py`、`tests/fixtures/trace/`。复用 `test_branch_trace.py`、`test_lifecycle_traces.py`、`test_lro_trace_coverage.py`、scoped export 已有测试、隐私 canary。用一份真实脱敏包后续私下验证，但 Git 仅保留合成故障复现，没有原始 trace。先出纯转换器和使用说明，不在现阶段构建新的实时观察数据库。

---

## 10. 流程全图：从事件到可验证结果

```text
                  ┌──────────────────────────────┐
     UI / CLI     │  SessionStore & InboxStore   │      Scheduler
       └─────────►│  用户契约/输入/持久回执/历史  │◄────────┘
                  └──────────┬───────────────────┘
                             │ (受理/投递)
                  ┌──────────▼───────────────────┐
                  │  确定性 Execution Contracts  │
        wake ◄────│  event identity / wait state │────► trace projection
                  │  execution lease / settlement│            │
                  └──────────┬───────────────────┘            │
                    需要语义决策？                            │
              ┌─────否───────┴──────是─────┐                   │
              │                            ▼                   │
       吸收事实/通知                 当前 unit LLM              │
              │                            │ Proposal          │
              │                            ▼                   │
              │                     Security/Budget Gate       │
              │                            │                   │
              │                            ▼                   │
              │                  ┌ Model / Tool / Child ┐     │
              │                  └─────────┬─────────────┘     │
              │                            │ Result/Event       │
              └────► 唯一事实所有者 ◄───────┘                   │
                       (原 Session/Round/Branch/Tool) ──────────┘
                                   │
                       UI 投影 / 审计 / Trace / Eval
```

三个平面：
- **事实与控制平面**：现有 owner、事件语义、持久化、授权、预算、可靠结算。
- **语义平面**：LLM、SignalRouter/分支策略、Prompt/Context、结构化提议。
- **观察平面**：RunTrace、TurnAccumulator、审计投影、Perfetto 导出、之后可能的 Web 图表。只读，不反向成为状态更新源。

一句话：**一个真源、多种投影；一个事件语义、多种处理者；一个决策入口、多种可选策略。**

---

## 11. 分阶段实施：明确什么现在做、什么等以后

| 阶段 | 交付物 | 依赖/不做 |
|---|---|---|
| E0 设计/基线 | 本契约；实际 HEAD/CI 核验；现状事件及状态映射、旧/新黄金轨迹 | 不修改生产调度 |
| E1-P Trace-0 | 静态转换器、合成 Trace、隐私导出/存档、实际 Perfetto 导入 | 使用既有 0044/LRO，不等执行内核重构；无新 UI、无付费模型 |
| E2 Core 收敛 | 先完成 loop PLAN PR-1/2、PR-3a/3b，实现普通 direct 实际执行零加载 engine/router | 优先保持当前分支恢复及权限/预算语义 |
| E3 轻量事件接口 | PR-3c 收敛信封、等待原因、控制 ack 与事件与 span 因果映射；试点一个实际已有路径 | 优先指令/子完成/后台退出；不增加永久监听 task，不新建调度数据库 |
| E4 安全 Pause 与受控 Wake | 明确独立 checkpoint、安全恢复、用户 opt-in 续跑、跨重启可靠投递；先单 Session 再分支 | 仅有真实需求、通过权限与资源回归后；默认 notify_only，不替换现有 Freeze |
| E5 多 unit 收敛 | 按 §8.1–8.6 分切片落实后台独立执行、可靠通知及交互优先；E1 和各机制独立需求决定启用 | P1 依 PR-3c 与 P2 最小投递；P3 实际并发需 C0/09 接线；不新建 CFS、actor runtime、微服务、另一个 loop |
| E6 可观测 UI 候选 | 如 Trace 使用频率说明收益，轻量 Web 泳道/成本/热图 | 复用现有审计数据；不复制聚合、不给工程红利再加维护债 |

注意：上表 E1-P 是本设计的 Trace 工程阶段，不是既有 0042/0048 的真实模型 E1 benchmark。后者仍是 10 题、双策略、各 3 次；真实收费模型运行须授权预算。所有未实施的功能保持候选身份。只有 D01-D10、真实 E2E、原生平台边界验收证明稳定之后，才将下一步锁定为生产能力。

---

## 12. 准入测试总表与治理

除了上一份内核稳定化手册 D01-D10 的 direct/分支恢复门禁，重点新增以下反例。每个新故障先失败，再修复通过，切片单独合并。

| ID | 故障场景 | 必须发生的结果 |
|---|---|---|
| E01 | 通知早于 waiter 安装、批量通知合并 | 对真实队列/状态检查，无 lost wakeup |
| E02 | 同一事件重复投递，重启后重放 | 仅一个有效 claim；可能执行过的副作用进入核对 |
| E03 | 旧 generation LLM/tool 结果迟到 | 不污染新回合，旧请求按原账本结算 |
| E04 | 用户未授权而子分支 wake=true | 仅通知，零新模型请求 |
| E05 | authorized_continue 执行后收到同一终态或自己的反馈事件 | 不重复唤醒，不递归烧预算 |
| E06 | Pause 发生在流式 LLM、审批、工具写入或等待 join | 到安全 checkpoint，真实回执和工具配对完整；不伪造远端冻结 |
| E07 | Pause 后 Cancel，Cancel 时子进程树/未结算写者存在 | Cancel 可处理；所有实际资源状态可证，未知留 pending |
| E08 | 审批回执过期、权限收紧、切模型时已入队旧请求 | 执行前重新校验，不能靠旧 grant 继续 |
| E09 | 并行预算竞争，usage 未知或断流 | 不新增超额度调用，实际使用按 owner 结算；unknown 不当零 |
| E10 | 普通 direct 不涉及分支、只读通知和导出 Trace | 不加载 BranchEngine/SignalRouter、不额外调用模型、不生成无关状态 |
| E11 | 真实工作树恢复/审批中断，系统崩溃 | 原 lease/generation 安全；不重复交付、不误删 |
| E12 | 隔离 session/Fork 的权限与主密钥/敏感数据事件投递 | 未授权 receiver 不得还原或读取其他 session 原文；trace 输出严格脱敏 |
| E13 | 高速进度洪水，同时 Cancel 到达 | 状态通知可合并；Cancel 与终态回执优先且不丢失 |
| E14 | 跨用户、跨客户端重复恢复/启动竞争 | 唯一 writer claim；拒绝过期或未知操作者；UI 只投影权威状态 |
| T01–T09 | 见上节 Trace 测试 | 严格因果、费用不重复、可视化、列出未知与覆盖率 |

近期开工的最低门槛（存在的测试文件需按当时 HEAD 核对）：

```bash
uv run ruff check .
uv run pyright
uv run pytest -q tests/test_layering.py tests/test_kernel_contracts.py tests/test_architecture_contracts.py
uv run pytest -q tests/test_38_state_ownership.py tests/test_38_a2_round_settlement.py tests/test_38_s3_branch_lifecycle.py
uv run pytest -q tests/test_branch_engine.py tests/test_branch_recovery_and_settlement.py tests/test_lro_ipc.py tests/test_lro_cross_thread_cancellation.py tests/test_lro_web_shutdown.py
uv run pytest -q tests/test_branch_trace.py tests/test_lifecycle_traces.py tests/test_lro_trace_coverage.py tests/test_strict_sharing_canaries.py
# 各阶段新增对应测试后运行，无需在设计期制造跳过测试的假绿：
# tests/test_execution_event_contract.py
# tests/test_execution_wake_and_pause.py
# tests/test_execution_trace_export.py
```

真正的上线准入：Linux 原生 CI、Windows 适配、真实 Chromium 端到端（如涉及 Web UI）、既有 v0.35.0 安全/隐私/回归门禁，必要时正式签名升级与回滚。避免从“CI 4/5 通过”推断可以发正式 Release；v0.35.0 当时 Windows ACL、Chromium、静态与 eval smoke 通过，但 Linux 尚有通用物理地址测试失败，必须先修复并验证，不能因引入本设计而淹没现有回归。

## 13. LLM 原生的预算与缓存机制：不是 Linux 内存复刻

### 13.1 核心事实与几个需要修正的类比

OpenAI [Prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) 与 [Keep the prefix unchanged](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged) 说明前缀匹配及保留稳定上下文的重要性；Anthropic [Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) 的顺序包含 tools、system、messages，并有 cache_control 断点和缓存写入/读取计价；DeepSeek [Context Caching](https://api-docs.deepseek.com/guides/kv_cache/) 使用厂商托管磁盘缓存，行为及生命周期与内存缓存厂商不同。

**所以不能把“相同字节”偷换成“必定命中”。** 客户端必须尽量保留有效前缀，厂商实际渲染 token、模型、路由、接收方、设置、断点、缓存单元、最低长度、TTL、驱逐与使用回执共同决定是否复用。前缀某处改变时，之前匹配的共同部分仍可能命中，不是所有缓存必定一起失效。没有真实 cache usage 就 unknown，不得声称确定命中或固定节省 75%–90%，也不能把厂商的“约 5 分钟”等策略抽象成所有模型共同的物理时间常量。

此处的 CoW、分页、OOM 是**比喻**：我们能控制请求上下文、策略和预算，不能复制服务端的 KV 张量，不能知道服务端缓存的真实物理位置，也不是在管理实际分页内存。

### 13.2 三段式上下文布局（吸收 rodata / WAL / CoW 的长处）

```text
Epoch E
┌───────────────────────────────────────────────┐
│ Stable prefix: policy-derived System + Tools │  经最终 adapter 和安全检查冻结
├───────────────────────────────────────────────┤
│ Append log: user / assistant / closed results │  只追加合法的完整消息及新事件
├───────────────────────────────────────────────┤
│ Dynamic suffix: observation / refs / proposal │  尚未提交的当前材料
└───────────────────────────────────────────────┘
               │
         可选 0039 Micro-Fork：P + A + R + I
               │ （只读临时视图，合法且兼容时才尝试前缀复用）
               └─► validated S + ref，回到主线正确的 tool_result
```

- **段 1：Epoch 内稳定前缀。** System Prompt、项目规范、工具 Schema 顺序与既有角色/权限快照稳定。时间、实时 Git/todo、普通运行进度不反复重写顶部；需要通知的事实作为有可信来源的增量尾部消息。
- **段 2：Append-only 请求视图。** 不原地更新已成功发送的历史工具消息。必须区分“本地真实会话/事件存储”与“本次给 LLM 的逻辑请求视图”；前者继续使用 SessionStore 唯一事实源，不新增 WAL 日志存储系统。模型调用必须满足 provider tool_calls/result 完整对应及思考块协议。
- **段 3：动态区和分叉。** 冻结真正成功 attempt 的请求前缀 P，按现有协议合法地追加当前信息。普通 BranchEngine fork 是语义分叉，不保证共享前缀：模型不同、权限更窄、隐藏工具列表或新系统约束都可使其不具备资格。不能为缓存命中扩大子工具权限、暴露未经批准的项目资料或把分支角色限制仅靠一个可覆盖的尾部提示实现。
- **安全优先的例外是合法 epoch 变更。** 权限撤回/收紧、发现新凭据、privacy rules/known_secret 改变、项目规范更新、provider 新约束、角色工具 Schema 变化、上下文上限、用户明确修改旧历史等，必须重新装配安全视图；不能因“历史已经缓存”就允许本不该外发的旧内容继续发送。前缀安全不等于授权可以撤回之前已经发送的数据。新策略切换后不得使用旧 receiver grant。
- **请求身份**：先保留有效协议表示的受控 fingerprint 与缓存断点/代次；provider/model/接收域/实际兼容参数与前缀同时验证，记录最先发生变化的段/原因。自身客户端 JSON 字节 hash 只是可验证的代理证据；厂商实际 cache read/write token 是最终计量。对未返回计量的 route 不猜 TTL 或命中。
- **CoW 优先仅在证明隔离后启用。** 复用现有 0039 只读同步 micro-fork 设计，不把完整 BranchEngine 当做“cache clone”。冻结 P 需绑定成功的实际 attempt；A 承接完整响应，所有 tool_call_id 闭合，R 有界脱敏，提炼无工具执行、只返回经过验证的 S + ref。仅在同接收域、同模型兼容配置和独立权限校验下尝试；不能把 P 跨账号/模型发送以“共享缓存”。0047-RC 同一 OS 用户别名稳定不等于跨接收方授权或厂商缓存共享。

### 13.3 按需工具发现：Schema 税和前缀复用要一起算

现有 `mcp_discovery.py` 的 DEFERRED_TOOL_GROUPS / mcp_search_tools 和 0043 设计已提供可用基座。不要把低频工具永久保留在全部请求中，也不要为追求最短工具列表每次随意改变 schema。优先实测：

| 策略 | 可取之处 | 成本与限制 |
|---|---|---|
| 现有 full 固定 Schema | 轮次间稳定，易理解，显式工具校验 | 固定冷启动税大，模型选择负担大 |
| compact 预设 + 固定发现/调用入口 | 低频 schema 不驻留，稳定 epoch 内的核心工具、搜索与确定性调用 | 发现要多一步或携带动态结果；必须复用已有 schema 参数校验、权限、隐私和审计；不另建万能 untyped dispatch |
| Native provider deferred tool / tool search | 厂商支持时可减少 schema 常驻；有明确缓存兼容契约才用 | 供应商差异大，不硬绑定为全局生产协议 |
| epoch 级动态展开 | 权限或明确任务需要新工具时承认合法前缀变化 | 记录新 epoch，比较冷启动重热与减少后续发现的实际成本 |

严格允许的工具由 SecurityGate 与工具 registry 当前权限决定，不由 frozen schema 赋权。UI、Core、不同角色共享能力真源。对于“虚拟 /proc”，优先整合重复的低频只读状态查询成现有工具中的带白名单 selector 的视图，仅在真实 schema/行为数据证明有收益后实施；不建立真实虚拟文件系统、不把路径和任意配置都暴露给模型。

### 13.4 Write-through 证据分页：事前限制长度，而非反复回写历史

v0.35.0 的 `agent/result_tools.py` 已支持 save_spill、spill_output、result_read/result_search（out-N），原文脱敏后留底；`agent/context.py:build_request_messages` 当前仍含 rolling_compacted_tools 对旧工具结果的滚动处理，需作为 A/B 评测对象，而不是不加检验全部删除。

处理流程：真实工具执行结束 → 先确认证据留底和引用可读 → 按预算生产有界上下文结果（必要摘要/头尾片段、ref、行数、截断/失败说明） → 一次性追加正式 tool_result。历史只追加；模型按需读取受会话/角色权限限制的页、明确偏移和搜索范围。每次回读的结果本身仍受新写入体积限制，防止“缺页反馈”把几十万字重新塞入历史。

- 阈值基于 encoder/请求预算、工具类型和事实需要，不机械地固定 4KB。字节可作 IO 上限，Token 才是模型上下文约束。结构化审批、验证日志退出码、编辑结果、Git 交付证据必须保留客观关键字段；不能用一句语义摘要代替验收事实。
- Leave-behind 原文只保存已脱敏授权数据；失败/跨会话/无 ref 的原文不能假称可以回读。必须证据可用或清晰告警/降级，遵守原工具副作用结算。
- 摘要是索引/视图，不是唯一事实源。对于昂贵的 LLM 摘要，仅在有真实收益时启用 0039/独立 digest；优先确定性有界结构、已有过滤器和可复核的引用。不能为每个长输出额外调用高价模型。
- 早期按已有机制允许结果留底、递延暴露，记录 first effective wire prefix/epoch；不要引入第二份 PageStore / WAL / swap 数据库。首先写 A/B 黄金轨迹验证原有工具回读、授权和验证语义保持一致。

### 13.5 Epoch Compaction：可控、原子的前缀重建

Epoch 是连续一组满足同一安全、协议和缓存身份的请求的逻辑代次。它不是新会话/新模型线程，也不要求修改现有 SessionStore schema。**不要为了保持缓存，在窗口快满时拒绝必要压缩，也不要每轮无收益地剪历史。**

以既有 ContextPipeline / context_policy 的可配比例为准，默认有效目标 256K（更小模型向下收敛，支持更大用户可向上；扣除真实 output reserve、安全余量及工具结果预算）。警告 / 提前压缩 / 自动压缩用现有比例模型及实际服务商能力，不重造一套数字。

触发条件：
1. 硬条件：实际请求窗口/协议超限风险、用户/系统安全策略变化、真实 model/route/schema 兼容变化、用户明确手动压缩；
2. 经济条件：长上下文的观察证据显示持续推理/延迟/费用通胀，预计未来请求成本节省抵得过新 epoch 重热和摘要成本，且不会损失任务质量与证据；
3. 历史非必要滚动剪裁可以实验对照；不在已发内容上反复做小幅 mutation 冒充 append-only。集中允许的 epoch reset 记清楚原因，不改变用户历史事实。

压缩应事务化：选取同一 session revision 的快照 → 验证摘要、关键事实/约束、引用、尚未闭合调用和授权 → 提交新请求视图代次；遇取消、失败、版本改变，保留原有效状态并按原故障恢复流程，不销毁历史、不误报成功。下一次请求用新前缀， cache miss 是预期成本，记账而非隐藏。未压缩的历史同样可能因 provider 路由/TTL 发生 miss。

### 13.6 预算守卫与缓存友好调度（吸收 OOM / TTL 的边界）

**预算由事实源结算，缓存仅是一个优先级信号。**

- 现有预算门禁（kernel BudgetController、SpendBudget、BranchEngine）应先统一观测，按需在请求前做保守额度 reservation。每个真实 attempt 的已知价格/usage 结算一次；未返回费用不算零。不宣称精确强制上限可以完美限制第三方未知计费。
- 当额度将超限，先停止发起新请求和新分支，释放**未使用的预留/并发槽**，不声称能够回收已经消耗的 Token 或已付的费用。对进行中工具、审批、分支走原取消/暂停/未知结算与 writer lease 规则，避免“杀掉”留下副作用。
- 空转判断不是简单“无文件变更”。排障、调研、只读取证的产出可能是新事实、排除假设或可靠验证；用重复调用签名、相同证据反复读取、同一错误未推进、明确 acceptance 无进展、昂贵长上下文与阶段预算等可观测组合判断。短期降低 effort、收敛、给用户阶段性进度，必要时暂停需确认；只有预算/强规则可直接停止新增执行。语义产出判断交给已有主 LLM，不为每步再调一轮模型当监督员。
- TTL 使用 provider 公开支持/实际观测与其置信度。Anthropic 存在 5m/1h 等不同缓存写入策略，OpenAI 模型/服务层策略差异，DeepSeek 磁盘缓存通常不同；不能给所有 route 固定 5m。对于兼容域、确定有热缓存但不知具体过期的请求可以估计概率，不假报确切剩余时间。
- 仅在**多个同等就绪、授权、依赖满足且预算可承受**的任务之间，把热前缀优先作为轻量 tie-breaker；避免长期饿死冷分支。不会为了刷新缓存主动调用空 LLM、不会拖延用户审批或加速不应执行的写命令、不会抢占正在跑的远端模型。切换到高价模型前估计冷前缀费用，明确“先压缩再切换”选项而不自动花费更多。
- Capability 及权限单调约束始终成立，是否强制审批按实际安全政策执行，不能以缓存快过期为由降低权限或自动批准；确定性的无权调用在执行端及时拒绝，减少模型无效重试。剩余预算/状态视图属于现有可信 owner。

### 13.7 用真实成本而非命中率做裁决

每个策略要计算真实的 task-level cost，不只是 cached_ratio。

```text
known_cost = Σ over actual attempts (
  uncached_input × effective_input_price
  + cache_read × effective_cache_read_price
  + cache_write × effective_cache_write_price
  + output × effective_output_price
  + other documented fees
)
```

上式必须按各 provider 的真实 usage 字段做互斥分组，不能把原本包含 cache_read 的 input 再全额相加；未知价格、缺失 usage 分开记。核心指标：
- pass_rate / cost_per_successful_task（含所有失败尝试的实际总费用；未知覆盖率另列）；
- total input/output、cached read/write、未缓存 input、cache coverage，冷启动 TTFT 和端到端耗时；
- prefix break cause、保留的共同前缀长度的可核对证据、各 purpose 调用次数/费用、用户插话/取消、证据回读成本、压缩后失败/重复取证；
- 分支与摘要是否减少端到端总工作，而不是单纯增加调用数换高缓存率。

例如合成 100K input，若 base input $1/M、cached read $0.10/M，在假定没有其他费用的理想情况下全冷 $0.10、90K cached + 10K uncached $0.019；不是费用保证，也不代表总任务省 81%（输出、写 cache、额外摘要/分叉等另算）。多做一条缓存率 99% 的无必要请求仍然是浪费。命中率下降但少了大量无用 schema 或输入，真实总费用下降且任务通过率不降，反而是正确优化。

---

## 14. 预算/缓存机制的增量实施与 Trace 联动

优先顺序以 *独立可验证、少扰动当前内核、安全正确性优先、真实任务收益* 为原则：

| 切片 | 直接实施方向 | 依赖与验收 |
|---|---|---|
| C0 | 现有前缀遥测、真实 usage 与 cache 税归因完整化，Trace-0 增加 epoch、first changed section、请求/attempt ID、route 兼容域合成标签、cached read/write/uncached 及 unknown coverage | 现有 app/audit、ContextSnapshotStore、SessionStats。只做安全投影，不上传 raw prompt，测 current baseline |
| C1 | compact/deferred 工具曝光固定于 epoch；write-through 结果证据留底、长度与 ref 回读规则 | 复用 0043 和 result_tools；同机同任务 A/B，权限/schema 执行兼容、tool_call 闭合 |
| C2 | 可配 Epoch compaction，观察控制滚动折叠，完整回合协议/版本/证据检查与事务结算 | ContextPipeline/context.py/context_policy/compaction.py；prefix 可证明、压缩失败保留旧视图；保留安全强制刷新 |
| C3 | 0039 cache-aware micro-fork 候选试点 | 只读同步单结果 + 同接收域/模型/有效请求前缀/兼容协议 + 无工具执行；Qf 的额外调用、摘要质量和主线后续节省同时算 |
| C4 | 热缓存友好、任务效率与额度 gate | 实证表明有意义才开启；复用已有 budget/事件机制。先 shadow 观察，再显式 opt-in/灰度；不得 auto-refresh 或抢占模型流 |
| C5 | 常规分支共享前缀的 provider 特定快路径候选 | 先完成 direct 隔离与真实 E1，安全及角色约束完全保留；若不具备资格保留语义 fork 或 clean 摘要方式 |

所有缓存指标放入已设计的性能观察平面：Timeline 可显示 cache cold/warm attempt、compaction span、waiting budget/LLM slot、tool read ref；成本分解体现真实 cache read/write/未缓存费用，热图基于 workspace revision 匿名 ID。只展示观测，不在 UI 端改变核心预算或模型策略。

**专项验收（新增或并入既有 0043/0039 测试）：**

| ID | 场景 | 断言 |
|---|---|---|
| C01 | 连续 8 轮仅追加普通消息/工具结果 | 前缀在兼容 epoch 内稳定；真实协议顺序与 tool_call 配对不变 |
| C02 | tool schema、model、effort、权限或配置切换 | 切分恰当的新 epoch/变化原因，实际策略生效，安全不因缓存被绕过 |
| C03 | 新 secret / 0047-RC 规则变更，旧历史含敏感值 | 旧安全段不能错误复用；词与 grant 不外发，缓存 miss 允许 |
| C04 | 长日志写入即留底，后续 read/search | ref 可读、行偏移正确、返回有界；历史不被每轮原地微调；留档失败不虚报 |
| C05 | 早期或硬限制压缩中断/失败、版本变化、未闭合调用 | 有明确原子代次转换，旧视图不受破坏；协议闭合不丢证据 |
| C06 | 相同 route 同有效前缀的 Micro-Fork，与跨模型、权限不同的反例 | 仅前者有资格尝试，厂商真实命中仍须观测；后者安全降级、不执行无授权工具 |
| C07 | 回读/摘要/Micro-Fork 多次调用、未知价格、重试 | 成本按实际 attempt 一次结算，主/辅助各自归属，缓存统计不互相覆盖 |
| C08 | 预算接近上限，两个分支同时准备昂贵请求 | 保守 admission/预约，停止新增请求；回收未使用资源，不回收已实际消费 |
| C09 | 只读研究无文件写入但证据推进，重复错误/无进展 | 不误杀有效只读任务；按可靠重复/预算和任务契约提示/暂停 |
| C10 | TTL unknown、相同优先级的冷热就绪任务、审批待定 | 热 cache 仅作为有界次级信号；不自动刷缓存、不绕过审批、不饿死冷分支 |
| C11 | trace contains prompt/user/model endpoint/credentials 等合成反例 | 只允许已脱敏的 cache 经济数据与合成 ID，不外发前缀正文或主密钥 |
| C12 | 完整 E1 配对：固定模型、案例、策略、seed/条件及相同权限 | 以通过率+实际费用、覆盖率、延迟为最终裁决；未真实运行不宣称收益 |

与 0043 runtime economics、0039 cache-aware micro-fork、0047-RC 增量 privacy、0048 E1/C1 共享真实基线；不是新的 CacheManager、MemoryPager、OOMScheduler 或模型厂商专用第二个执行引擎。可先实现 C0 的观测和 C1 的小切片，将 C2-C6 作为有条件的逐段实验。没有正 ROI 不把候选升级为默认机制。

## 15. 最终裁决

本体系最值得先实施的工程红利，不是把主 Agent 与子 Agent 全部改造成新 Actor Runtime，而是：

1. 用现有 JSONL/RunTrace 的安全事实生成统一、离线、可读的 Trace，立即改善问题定位和 E1 决策依据。
2. 收口 actual direct 路径，使普通会话可靠简洁，保留历史分支恢复与首次合法委派。
3. 将事件接收、唤醒、回执、约束与状态转换定义成明确而小的契约。模型只接受必要语义输入；能由代码确定的全部交给内核。
4. 根据 Trace、真实评测和用户使用场景来选择真正需要的续跑、事件协调和多 Agent 实现；对无收益机制做减法。
5. 在同一机制上支持独立后台任务、持久通知和有界交互优先；Super Agent 是编排策略，不是新内核。

这套架构的评价标准不是有多少状态类、队列、调度器或漂亮的火焰图，而是 **普通请求更稳定，复杂任务可暂停/恢复，真实费用可解释，失败有证据、可重现、不重复副作用，新增功能不会破坏已有内核契约。**
