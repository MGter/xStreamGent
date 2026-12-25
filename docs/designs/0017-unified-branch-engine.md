# 0017 统一分支协作引擎（Unified Branch Engine）设计

- **日期**：2026-12-25
- **状态**：已实施（Phase 1 → 2 → 3 全部落地并验收通过，v0.12.0）
- **定位**：将 `xsgent` 现有的「一次性/句柄化子代理（`subagent` + `runtime`）」与「蜂群任务板（`/swarm` + `board`）」彻底合并为**一套统一分支协作引擎（`BranchEngine`）**，面向**长耗时、多路并行探索/排障、高难度长线 Loop**场景引入**认知 Git（Trunk + Branch + 异步决策分叉 `SignalRouter` + 步间热注入）**机制，不再额外维护第二套子代理引擎。
- **关联文档**：
  - 调研基线：[subagents-and-task-board.md](../research/subagents-and-task-board.md)（四平面模型与十二条公理）
  - 专家与真实排障画像：[0011-expert-streamlining-and-sys-triage.md](./0011-expert-streamlining-and-sys-triage.md)（51.3% 系统/网络/内核/远端排障、43.4% 只读调查）
  - 一等 Worktree 与控制面基线：[0012-worktree-and-subagent-control-plane.md](./0012-worktree-and-subagent-control-plane.md)（复用其 `WorktreeStore` 与会话 IPC）
  - 架构分层规范：[0008-layered-architecture-guide.md](./0008-layered-architecture-guide.md)（[test_layering.py](../../tests/test_layering.py) L1 守卫）
- **关联源码**：
  - 拟收编/退役：`src/xsgent/agent/subagent.py`、`src/xsgent/agent/runtime.py`、`src/xsgent/agent/swarm.py`、`src/xsgent/agent/board.py`、`src/xsgent/agent/orchestration.py`
  - 拟复用的底座：`src/xsgent/agent/loop.py`（`_inject_interjections` 步间钩子）、`src/xsgent/agent/worktrees.py`（`WorktreeStore`）、`src/xsgent/agent/structured.py`（`generate_structured`）、`src/xsgent/agent/ipc.py`（`SessionIpcServer`）

---

## 1. 背景与现状痛点

### 1.1 双引擎并存的维护成本与模型认知割裂

当前 `xsgent` 同时维护两套独立的多代理运行时，带来明显的结构冗余：

| 维度 | 引擎 A：`subagent` + `runtime.py` | 引擎 B：`/swarm` + `board.py` | 割裂后果 |
| --- | --- | --- | --- |
| 执行实体 | `SubagentHandle`（`runtime.py`） | `Worker`（`swarm.py`） | 两套生命周期、两套快照/日志格式、`loop.py` 两套大段创建与回收胶水 |
| 并发治理 | `SubagentManager.max_active` + `max_idle_agents` | `SwarmRuntime.max_workers` + `token_budget` | 槽位不互通，预算机制只覆盖蜂群 |
| 通信方式 | `agent_send` 写 `handle.inbox` | `board_post` 写共享消息板 + `@mention` | 无法跨模式复用；模型被迫在 17 个工具里选模式 |
| 编排切换 | 默认可用 | 调 `swarm_start` 中途篡改 `system_prompt` 与工具表 | 破坏前缀缓存，模型常犹豫何时切模式 |
| 等待原语 | `agent_wait` | `swarm_wait` | 语义高度重合却不兼容 |

### 1.2 长线高难度排障场景的三大硬短板

结合 [0011](./0011-expert-streamlining-and-sys-triage.md) 的真实负载（多机 SSH 排障、kdump/pstore、抓包、ELF/驱动分析、音视频流排查），长线多路探索暴露出三处现有架构难以解决的瓶颈：

1. **子代理只能“结案回报”，不能“中途发信号”**：普通 `subagent` 没有中途对外发线索的通道；一个 15 步的长线排查分支在第 3 步就发现决定性证据，仍要等第 15 步彻底结案才能返回给主 Agent。
2. **运行中分支无法“步间热注入”**：当前 `runtime.py` 的 `handle.inbox` 仅在 `keep_alive=True` 且**整轮结束后**消费；`swarm.py` 的 `active` worker 也要等当前任务彻底结束才看新 `@mention`。正在盲查错误方向的子分支无法被及时纠偏或止损。
3. **主干（Trunk）被迫承担“情报转发员”职责**：主 Agent 自己或某路子代理拿到有利证据后，主 Agent 必须停下主线推演，先查所有子代理状态与进展，再逐个组织措辞发消息。这既阻塞主线思考、拖慢关键路径，又把大量调度细节污染进主干上下文。

---

## 2. 北极星理念与核心心智模型（Cognitive Git）

延续 [0012](./0012-worktree-and-subagent-control-plane.md) 的两条核心原则：**AI-First** 与 **确定性计算全归 Harness（能算出来就绝不让 AI 猜）**，并用类 Git 的分支模型统一所有多 Agent 协同场景。

### 2.1 Git 原语 → 认知分支引擎映射

```text
Trunk（根会话，depth=0，战略主线）
  │  只维护：核心目标、全局假设树、已证实事实账本（FactLedger）、最终收敛结论
  │  自带步间 inbox：接收高价值上行信号，发完信号零阻塞继续往后思考
  │
  ├── branch/h1-nic（长线探索分支：排查网卡/驱动）   ──► 独立 loop 持续推进
  ├── branch/h2-kern（长线探索分支：查内核/pstore）  ──► 独立 loop 持续推进
  ├── branch/h3-elf（长线探索分支：反汇编/符号分析） ──► 独立 loop 持续推进
  ├── branch/fix-1（depends_on=["h1-nic"]，queued 零消耗待命）
  │
  └── [短命决策分叉：router/sig-7]（异步 cherry-pick 调度员）
        • 触发时机：Trunk 或任意 Branch 非阻塞发射 Signal（中途 commit）
        • 生命周期：独立槽位、单轮无工具 Structured Output、秒级销毁、不阻塞 Trunk
        • 核心职责：读「本批 Signal + BranchRegistry 紧凑快照 + FactLedger」
                   → 决定 cherry-pick 给哪些分支（并附语境化改写提示 adapted_hint）
                   → 标记被证伪的分支 stale（按策略软提醒或高置信度止损）
                   → 判断是否值得上行通报 Trunk
```

| Git 原语 | 统一引擎原语 | 语义边界 |
| --- | --- | --- |
| **`trunk`** | 根会话（`depth=0`） | 战略主权唯一归属；只有 Trunk 能定最终结论与改写全局计划 |
| **`branch`** | `BranchHandle`（唯一子代理实体） | 统一承载一次性委派、长线探索分支、依赖下游分支与 `verifier` 验收分支 |
| **`commit`（阶段发现）** | `Signal` + `FactLedger` | 任意分支或 Trunk 随时可非阻塞发射阶段性证据/阻塞/证伪点，不等结案 |
| **`cherry-pick`（决策分叉）** | `SignalRouter`（异步路由分叉） | 在中间异步分叉出一小步语义决策，将新线索精准改写并定向投递给相关分支 |
| **`fetch / rebase`** | 步间热注入（Step-boundary Injection） | 复用 `loop.py` 现有 `_inject_interjections` 钩子，在工具批次结算后、下次模型请求前自然吸收新情报 |
| **`prune`** | 证伪止损（`mark_stale` / `pruned`） | 默认软提醒目标分支 + 上报 Trunk；开启自动剪枝策略后可对高置信度证伪直接止损 |
| **`merge`** | 结案结论回流 + `WorktreeStore.apply` | 认知结论收敛回 Trunk；代码改动继续正交走一等 `WorktreeStore`（预检 + checkpoint + apply） |

> **关键区分：身份归属 vs 记忆起点（上下文）**
> 本设计中“所有子代理都是分支”说的是**身份与运行态归属**（全部是 Trunk 树下的 `BranchHandle`，拥有独立子会话/JSONL/inbox 并共享同一套 `BranchEngine`、`FactLedger` 与 `SignalRouter`）；而新分支的**记忆起点（上下文）**并非一刀切全量拷贝历史，而是由 `context` 参数在 `clean`（≈ `git checkout --orphan`）、`summary`（带交接摘要的轻分支，**默认**）与 `fork`（≈ `git branch` / OS `fork()`）三档间按需切换，`SignalRouter` 的两档亦同口径（详见 [§4.2](#42-身份归属-vs-记忆起点上下文切枝策略) 与 [§4.3](#43-异步决策分支-signalrouterrouterpy)）。

### 2.2 总体分层架构（严守 L1 边界，不建重型 Daemon）

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ L4 / L3 接口与表现层（三端同源，读写同一份快照与事件流）                      │
│  • 模型工具：9 个统一正交协作工具（branch_* / signal_emit / facts_read）   │
│  • CLI：xsgent branch ... --json（保留 xsgent agent 别名）               │
│  • 斜杠命令：/branch 与 /swarm（/swarm 收编为多分支协同快捷预设）            │
│  • TUI / Web / Audit：分支树面板、信号时间线、路由统计与兼容投影             │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │
┌───────────────────────────────▼─────────────────────────────────────────┐
│ L1 核心引擎：src/xsgent/agent/branch/（单一真相源，零逆向依赖）              │
│  ├── models.py   状态机、BranchSnapshot、Signal、Fact、RoutePlan、错误码   │
│  ├── ledger.py   FactLedger（去重事实账本）+ EventGraph（graph.jsonl）     │
│  ├── router.py   SignalRouter（异步决策分叉、Debounce、Micro/Snapshot Fork）│
│  ├── engine.py   BranchEngine（槽位/LRU、DAG、Inbox、Verifier、全局预算）  │
│  └── schemas.py  统一工具 Pydantic 参数与系统提示词模板                    │
└──────────┬──────────────────────────┬───────────────────────────┬───────┘
           │                          │                           │
           ▼                          ▼                           ▼
┌─────────────────────┐  ┌─────────────────────────┐  ┌───────────────────┐
│ loop.py（Agent 循环）│  │ worktrees.py（正交复用） │  │ ipc.py（正交复用） │
│ • 步间 typed inbox  │  │ • 按分支/任务隔离代码树   │  │ • Unix sock /     │
│ • 安全 fork 快照    │  │ • 预检/checkpoint/apply │  │   Windows pipe    │
│ • structured.py     │  │ • 越界/重叠确定性计算    │  │ • branch.* /      │
│   路由 JSON 校验    │  │                         │  │   agent.* 转发    │
└─────────────────────┘  └─────────────────────────┘  └───────────────────┘
```

### 2.3 职责切分：Harness 算什么 vs 决策分叉判什么 vs Trunk 决定什么

| 职责 | Harness 确定性执行（零 Token） | 决策分叉 `SignalRouter`（低开销语义） | 主干 `Trunk`（高阶战略） |
| --- | --- | --- | --- |
| 分支状态与花名册 | 自动维护 `BranchRegistry`（状态、步数、最近 3 步工具摘要、worktree、token） | 只读消费紧凑快照 | 按需看摘要或 `branch_wait` |
| 依赖 DAG 与死锁 | 自动校验无环、前置完成拉起 `queued`、前置失败标 `blocked`、检测全员休眠 | 不碰 DAG 拓扑 | 决定是否重开或改路线 |
| 防风暴与合法性 | `hops <= 1`、Debounce 批合并、冷却去重、投递前二次校验存活、过滤自身回环 | 专注判断语义相关性与改写 `adapted_hint` | 不被路由琐事打扰 |
| 事实去重 | 按 `(source_branch, fact_key)` 或全局 `fact_key` 维护 `FactLedger` 索引 | 结合已有事实判断增量价值 | 基于已证实事实收口 |
| 代码隔离与验收事实 | 算出 `changed_files`、`out_of_scope_files`、`dirty_overlaps`、`diff_stat` | 不接触文件与代码 | 审核后显式 `worktree_apply` |
| 剪枝止损 | 执行软注入 `stale` 标记，或在策略允许且高置信度时执行 `stop` | 识别哪些分支假设被新证据证伪并给出理由 | 对软提醒拥有最终裁决权 |

---

## 3. 核心数据契约（`src/xsgent/agent/branch/models.py`）

### 3.1 统一状态机（`BranchState`）

```text
queued（等待 depends_on 完成；零 token；不占 active 槽位）
  ├── 任一前置进入 failed / timeout / pruned / cancelled ──► blocked（发 blocker 信号给 Trunk）
  └── 全部前置进入 completed / idle ──► starting

starting ──► running ◄──► awaiting_approval
                │  ▲
                │  │  （步间热注入：soft 线索直接注入下一步；stale 软提醒标位但继续跑）
                │  │
                ├──(verify=True 且非 verifier 完成)──► awaiting_review
                │                                         ├── verifier approve=True ──► completed | idle
                │                                         └── verifier approve=False ─► running（同上下文+同树续修）
                │
                ├──(keep_alive=True 完成)───────────► idle（零 token，不占 active 槽位，受 max_idle_branches LRU）
                │                                         ├── branch_send(wake=True) / 强唤醒 ──► running
                │                                         └── branch_stop(close=True) / LRU ──► closed
                │
                ├──(keep_alive=False 完成)──────────► completed
                └──(异常 / 超时 / 剪枝 / 手动停止)───► failed | timeout | pruned | cancelled
```

状态集合定义（确定性供 `branch_wait` 与槽位计费复用）：
- `ACTIVE_STATES = {"starting", "running", "awaiting_approval"}`：唯一占用 `max_active_branches` 槽位的状态。
- `DORMANT_STATES = {"queued", "idle", "awaiting_review"}`：零模型调用、不占执行槽位。
- `TERMINAL_STATES = {"completed", "failed", "timeout", "pruned", "cancelled", "closed", "blocked"}`（注：`blocked` 可通过重新 `branch_send` 或取消阻塞依赖恢复，默认在 `until="done"` 中视为终态以免永久挂死）。
- `STEADY_STATES = TERMINAL_STATES | {"idle"}`。

### 3.2 核心数据结构（完整字段契约）

#### A. `BranchSnapshot`（原子落盘 `<session_dir>/branches/<child_id>.json`）

```python
BranchState = Literal[
    "queued",
    "blocked",
    "starting",
    "running",
    "awaiting_approval",
    "awaiting_review",
    "idle",
    "completed",
    "failed",
    "timeout",
    "pruned",
    "cancelled",
    "closed",
]
ContextMode = Literal["clean", "summary", "fork"]
```

```json
{
  "branch_id": "h1-nic",
  "child_id": "20261225-224001-a1b2c3",
  "parent_session_id": "20261225-223500-root01",
  "parent_branch_id": "trunk",
  "depth": 1,
  "role": "sys-triage",
  "description": "排查 node-a 网卡丢包与驱动计数",
  "hypothesis": "验证丢包是否源于 NIC RX ring 溢出或驱动队列阻塞",
  "context_mode": "summary",
  "depends_on": [],
  "write_scopes": [],
  "isolation": "none",
  "worktree_id": null,
  "worktree_state": null,
  "verify": false,
  "review_rounds": 0,
  "keep_alive": true,
  "stale": false,
  "stale_reason": null,
  "model": "gpt-5.4",
  "reasoning_effort": "medium",
  "state": "running",
  "phase": "tool_running",
  "detail": "ssh_exec node-a ethtool -S eth0",
  "step": 4,
  "turns": 1,
  "pending_inbox": 0,
  "signals_emitted": 1,
  "signals_received": 2,
  "recent_actions": [
    "step 2: ssh_exec(node-a ip -br link) -> ok",
    "step 3: ssh_exec(node-a ethtool -S eth0) -> rx_missed_errors=42108"
  ],
  "usage": {
    "prompt_tokens": 18200,
    "completion_tokens": 1450,
    "cached_tokens": 12000,
    "reasoning_tokens": 400,
    "total_tokens": 19650
  },
  "started_at": "2026-12-25T22:40:01+08:00",
  "updated_at": "2026-12-25T22:41:12+08:00",
  "last_error": null,
  "result_preview": "",
  "child_session_path": "/home/.../sessions/.../20261225-224001-a1b2c3.jsonl"
}
```

> **AI-First 关键设计**：`recent_actions`（保留最近 3–5 步极短动作摘要，每条 ≤120 字符）由 Harness 在每次工具结算后确定性更新，专门喂给 `SignalRouter`，让路由决策无需翻看整份子会话 JSONL 就能精准判断“这条分支此刻正查到哪一步”。

#### B. `InboxEnvelope`（步间热注入统一信封）

```python
InboxKind = Literal[
    "user",               # 用户中途插话（保持现有 H6 行为）
    "system_permission",  # 会话权限变更通知（保持现有行为）
    "branch_signal",      # 决策分叉 cherry-pick 投递的兄弟分支/主干情报
    "branch_steer",       # 父级通过 branch_send 发送的直接指令
    "branch_stale",       # 决策分叉给出的假设疑被证伪软提醒
    "branch_review",      # verifier 退回意见或验收结果
    "branch_escalation",  # 上行给 Trunk 的重要信号或阻塞通报
]
Urgency = Literal["soft", "hard"]

@dataclass(frozen=True)
class InboxEnvelope:
    id: str
    kind: InboxKind
    sender: str                    # "user" | "trunk" | "router" | "<branch_id>"
    text: str
    urgency: Urgency = "soft"
    signal_id: str | None = None
    hop: int = 0                   # 源头=0，经路由转交=1；禁止 >=2
    wake: bool = False             # 目标处于 idle 时是否触发唤醒
    created_at: str = field(default_factory=_now_iso)
```

#### C. `Signal` 与 `Fact`（中途证据与全局去重事实账本）

```python
SignalKind = Literal["evidence", "fact", "falsified", "blocker", "pivot"]
Confidence = Literal["low", "medium", "high"]
RouteMode = Literal["auto", "trunk", "none"]

@dataclass(frozen=True)
class Signal:
    id: str                        # sig-1, sig-2, ...
    source_branch: str             # "trunk" 或具体 branch_id
    kind: SignalKind
    summary: str                   # 1~1500 字核心发现
    source: str                    # 证据来源（命令/文件路径/行号/主机名）
    fact_key: str | None = None    # 可选去重键（如 "node-a:rx_drop_layer"），同键覆盖更新
    confidence: Confidence = "medium"
    route: RouteMode = "auto"
    fork_context: bool = False     # True 时路由分叉使用 Snapshot Fork（默认 Clean Micro-Fork）
    target_hint: list[str] = field(default_factory=list)  # 可选建议关注分支，不强制
    hop: int = 0
    created_at: str = field(default_factory=_now_iso)

@dataclass
class Fact:
    key: str                       # 唯一去重键
    value: str                     # 精简结论（≤1500 字）
    source: str                    # 来源依据
    author: str                    # "trunk" | "<branch_id>"
    signal_id: str                 # 关联的最新 signal_id
    confidence: Confidence
    revision: int = 1
    updated_at: str = field(default_factory=_now_iso)
```

#### D. `RoutePlan`（`SignalRouter` 强制结构化输出 JSON Schema）

由 `src/xsgent/agent/structured.py:generate_structured` 严格校验：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["deliver", "mark_stale", "escalate_to_trunk", "reason"],
  "properties": {
    "deliver": {
      "type": "array",
      "maxItems": 8,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["target", "urgency", "wake", "adapted_hint"],
        "properties": {
          "target": { "type": "string", "minLength": 1, "maxLength": 64 },
          "urgency": { "type": "string", "enum": ["soft", "hard"] },
          "wake": { "type": "boolean" },
          "adapted_hint": { "type": "string", "minLength": 1, "maxLength": 800 }
        }
      }
    },
    "mark_stale": {
      "type": "array",
      "maxItems": 8,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["target", "confidence", "reason"],
        "properties": {
          "target": { "type": "string", "minLength": 1, "maxLength": 64 },
          "confidence": { "type": "string", "enum": ["low", "medium", "high"] },
          "reason": { "type": "string", "minLength": 1, "maxLength": 400 }
        }
      }
    },
    "escalate_to_trunk": {
      "type": "object",
      "additionalProperties": false,
      "required": ["should_escalate", "urgency", "summary"],
      "properties": {
        "should_escalate": { "type": "boolean" },
        "urgency": { "type": "string", "enum": ["soft", "hard"] },
        "summary": { "type": "string", "maxLength": 600 }
      }
    },
    "reason": { "type": "string", "minLength": 1, "maxLength": 500 }
  }
}
```

#### E. 认知 Git DAG 日志（`<session_dir>/branches/graph.jsonl`）

每一条变更追加写入一行 JSON，构成可离线重建、可回放、可审计的单一事件日志：

```json
{"seq":1,"at":"...","type":"branch/spawned","branch_id":"h1-nic","child_id":"...","parent":"trunk","context_mode":"summary","depends_on":[],"role":"sys-triage"}
{"seq":2,"at":"...","type":"signal/emitted","signal_id":"sig-1","source_branch":"h1-nic","kind":"evidence","fact_key":"node-a:drop-layer","confidence":"high","route":"auto"}
{"seq":3,"at":"...","type":"router/decided","router_id":"rt-1","signal_ids":["sig-1"],"mode":"micro_fork","delivered":["h2-kern"],"stale":["h3-elf"],"escalated":true,"latency_ms":1840,"tokens":920,"reason":"..."}
{"seq":4,"at":"...","type":"branch/injected","branch_id":"h2-kern","step":5,"signal_id":"sig-1","kind":"branch_signal","urgency":"soft"}
{"seq":5,"at":"...","type":"branch/stale","branch_id":"h3-elf","signal_id":"sig-1","action":"mark_stale","reason":"..."}
{"seq":6,"at":"...","type":"branch/reviewed","branch_id":"fix-1","reviewer":"verifier-1","approve":false,"feedback":"..."}
{"seq":7,"at":"...","type":"branch/completed","branch_id":"h1-nic","status":"idle","turns":1,"usage":{"total_tokens":19650}}
```

### 3.3 统一稳定错误码表

| 错误码 | 触发场景 | `next_action` 恢复建议 |
| --- | --- | --- |
| `BRANCH_NOT_FOUND` | 找不到对应的 `branch_id` / `child_id` | 用 `branch_list` 查询可用分支 |
| `BRANCH_AMBIGUOUS` | 标识符匹配到多个分支 | 传入唯一 `branch_id` 或完整 `child_id` |
| `BRANCH_NAME_CONFLICT` | 同一会话内 `name` 重名 | 更换唯一短名，或用 `branch_send` 复用已有分支 |
| `BRANCH_LIMIT_REACHED` | 活跃分支槽位已满（不排队，防死锁） | 调用 `branch_wait(until="any")` 或自行处理 |
| `BRANCH_DEPTH_EXCEEDED` | 达到 `max_branch_depth` 嵌套上限 | 直接在当前分支完成或向父级发射信号 |
| `BRANCH_DEPENDENCY_INVALID` | `depends_on` 指向不存在或已进入失败态的分支 | 用 `branch_list` 核对依赖 ID |
| `BRANCH_NOT_RESUMABLE` | 向已终态分支发消息 | 新建分支（可传其 `worktree_id` 延续代码现场） |
| `BRANCH_BUDGET_EXCEEDED` | 达到会话全局 `token_budget` 上限 | 停止派发新分支，基于现有结果收敛总结 |
| `SIGNAL_INVALID` | 信号缺少来源或正文超长 | 补齐 `source` 与 `1~1500` 字 `summary` |
| `HOST_NOT_RUNNING` | 离线 CLI 调用了仅在线可用的控制指令 | 离线改用 `xsgent branch list/status/logs/signals/graph` |

> **兼容约定**：经由 `xsgent agent` 别名或 `agent.*` IPC 入口调用时，在最薄的 CLI/IPC 适配层可按需映射/保留错误信封结构，核心引擎内部统一使用 `BranchControlError`（取代 `AgentControlError` 和 `BoardError`）。

---

## 4. 核心机制详设

### 4.1 步间热注入与硬转向（无缝复用 `loop.py` 现有接缝）

`src/xsgent/agent/loop.py` 已有 `take_interjections` + `_inject_interjections`（在 `for _ in range(self._max_turns):` 顶部调用，位于工具批次结算之后、下一次 LLM 请求之前）以及 `sleep_tool` 的 `should_wake` 唤醒机制。统一引擎直接将其泛化：

1. **统一信箱接口**：
   - 将 `Agent.__init__` 的 `take_interjections: Callable[[], list[str]]` 升级为兼容接收 `list[str | InboxEnvelope]`（老调用方零破坏）。
   - **Trunk** 和**每一个 Branch** 在创建 `Agent` 时，都把自己的 `drain_inbox()` 回调注入进去；`should_wake` 同样监听 `has_pending_inbox()`（若分支正在 `sleep`，收到新情报会立刻醒来）。
2. **`soft` 热注入渲染格式（默认，不打断正在执行的命令）**：
   - 在下一步 LLM 请求前，Harness 将队列中的 `InboxEnvelope` 格式化为高信息密度消息追加至 `session.messages`（绝不破坏 `tool_calls` ↔ `tool` 成对协议）：
     ```text
     [分支情报 #sig-1 · 来自 @h1-nic · 经路由分叉筛选]
     类型：evidence | 置信度：high | 来源：node-a ethtool -S eth0
     发现：rx_missed_errors 在丢包窗口内激增 42,108，NIC ring 溢出先于软中断。
     针对你的建议：优先排查驱动 ring buffer 与 PCIe 带宽，无需继续深挖上层 TCP 协议栈。
     ```
   - 同时记录 `branch/injected` 事件到 `graph.jsonl`，方便事后复盘“证据是在哪一步生效的”。
3. **`hard` 转向/止损机制**：
   - 当收到 `urgency="hard"` 的指令（如 `branch_send(..., urgency="hard")` 或高置信度 `auto_stop` 剪枝）：
     - 若分支正处于 **LLM 流式生成阶段**：通过分支级 `step_cancel_event` / 取消当前流式请求（不破坏原子工具调用），直接把 `hard` 指令注入下一拍立即重算；
     - 若分支正处于 **长耗时只读工具执行中**（例如 `sleep` 或可取消的等待）：立即唤醒/取消；若是**写文件类不可中途撕裂的工具**：等待当前工具调用原子返回后，在结算边界立即执行转向或停止，**绝不留下半截损坏的文件状态**。
4. **`idle` 分支的投递/唤醒分离**：
   - `running` 分支：无论 `wake` 真假，都会在下一步边界自然消费 `inbox`。
   - `idle` 分支：
     - `branch_send(wake=True)`：立即占槽位唤醒执行新一轮；
     - 路由分叉 `deliver`：默认要求 Router 仅在确有必要复查时才把 `wake=True`（大多数背景同步设 `wake=False`，只入队留底不烧 token）。

### 4.2 身份归属 vs 记忆起点（上下文切枝策略）

在讨论“是否真 `fork`”时，必须严格区分两个正交层面：

1. **身份与运行态归属（统一）**：所有子代理都是 Trunk 树下的 `BranchHandle` 分支，各自独立运行，拥有独立子会话 JSONL、独立 `inbox` 与独立生命周期状态机，同时共享同一个 `BranchEngine`、`FactLedger` 与 `SignalRouter`。
2. **记忆起点 / 上下文构造（按需三档）**：不是一刀切全量复制历史，而是由 `context` 参数决定新分支“从多少历史记忆起步”：

| 模式 | 类比 | 默认适用场景 | 上下文构造方式 | 成本与缓存 |
| --- | --- | --- | --- | --- |
| **`clean`** | `git checkout --orphan` | 简单独立短任务、干净视角验证、写独立模块（显式传 `context="clean"`） | 全新干净上下文 + 精简 `FactLedger` 摘要（≤3000 字符）+ 本分支指令 | 最低 token、防历史锚定 |
| **`summary`**（默认） | 带交接摘要的轻分支 | 常规委派与多路排障/探索分支（未传 `context` 时由 `branch_default_context` 决定，默认 `summary`） | 全新对话 + Harness 确定性组装「Trunk 核心目标 + 前置分支结论 + `FactLedger`」+ 本分支指令 | 低 token、兼顾连贯度与防污染 |
| **`fork`** | `git branch` / OS `fork()` | 复杂长线推理中途原地分叉（显式传 `context="fork"`，或 `/swarm` 模式预设默认） | 从主干安全闭合边界原地复制完整对话前缀快照 + 本分支指令；分叉/跑完后**不回写主干** | 首次同模型可命中 **Prompt Cache** 前缀 |

**为什么不全量默认真 `fork`？**
- 无差别复制长主干历史容易导致上下文污染、历史错误锚定以及子分支过早触发压缩；
- 本引擎优先用结构化的 `FactLedger`（全局去重事实账本）+ 异步 `SignalRouter`（精准增量投递）替代冗长历史拷贝，仅在“潜台词难以用摘要说清”或 `/swarm` 这类深度排障原地拆枝场景下启用 `fork`；
- 同样地，短命决策分叉 `SignalRouter` 也遵循这套“身份 vs 记忆”口径：其**身份**始终是 Trunk 下独立路由槽位内的无工具单轮决策器（只读、不回写 Trunk），其**记忆起点**按 `fork_context` 在 **`Clean Micro-Fork`**（默认，轻量载荷）与 **`Snapshot Fork`**（显式开启，主干安全前缀快照）两档间切换（见 §4.3）。

**`fork` 模式的安全前缀清洗算法（防 400 协议错、防自我等待）**：
1. 从父 `session.messages` 拷贝只读快照，**截断到最后一个完整闭合的对话边界**：
   - 若末尾是带 `tool_calls` 的 `assistant` 消息（正是触发本次 `branch_spawn` 或 `signal_emit` 的那条），且尚未全部结算对应的 `role="tool"` 消息：
     - 方案：剥离末尾这条未闭合的 `assistant` 消息（以及同批已产出但未闭合的部分 `tool` 消息），保留截至上一个完整闭合回合的全部消息；
   - 这样既满足所有模型 API 的严格 `assistant(tool_calls) → tool*` 校验，又避免子分支看到“自己正在被 spawn”而陷入迷惑或尝试 `wait` 自己（吸取 Codex `fork_turns` 教训）。
2. 按目标模型上下文预算（默认不超过 `max_context_tokens * 0.5`）对过早的超长 `role="tool"` 输出做确定性头尾截断（仅改子副本，不动父会话），再追加一条清晰的 `[分支起点]` user 指令说明本分支的独立职责与边界。
3. 保持基础 `system_prompt` 前段一致，把分支专属 `BRANCH_NOTE` 放在动态尾部或首条 user 指令内，最大化命中服务端 Prompt Cache。

### 4.3 异步决策分支 `SignalRouter`（`router.py`）

这是本次重构最具差异化的核心组件，核心设计目标是**零阻塞主干、低成本高准确、物理防风暴**。

#### 1. 触发流程与非阻塞链路
```text
Trunk 或 Branch 调用 signal_emit(...)
  ├─ Step 1（同步，<1ms）：校验参数 → 分配 sig-N → 写入 FactLedger（如有 fact_key）→ 追加 graph.jsonl
  ├─ Step 2（同步，<1ms）：
  │    • route="none"  → 直接返回 {signal_id, routed: false}
  │    • route="trunk" → 直接投递 Trunk inbox，返回 {signal_id, routed: "trunk"}
  │    • route="auto"  → 入队 SignalRouter 缓冲区，立即返回 {signal_id, routed: "queued_for_router"}
  └─ Step 3（后台异步，零阻塞调用方）：
       SignalRouter 按 Debounce 窗口合并本批信号 → 占独立路由槽位 → 调 1 次 LLM Structured Output
       → 校验 RoutePlan → 执行 deliver / mark_stale / escalate_to_trunk → 记录 router/decided
```

#### 2. 五条硬护栏（全部写死在 Harness 中）
1. **独立路由槽位池**：
   - `branch_max_active_routers: int = 2`（见 §6.2），与 `max_active_branches` **完全分离**；即使探索分支把槽位占满，路由分叉依然能瞬间启动，绝不会死锁或失聪。
   - 若正在运行的路由已达上限，新信号留在合并缓冲区中，等任一路由结束立刻打包进入下一批（绝不丢信号）。
2. **Debounce 批合并窗口**：
   - 普通信号（`evidence` / `fact` / `pivot`）：等待 `branch_router_debounce_ms`（默认 `800ms`），把极短时间内多路同时冒出的信号打包成一批一次路由，避免连环起多个路由分支浪费 token。
   - 高优信号（`falsified` / `blocker`）：`0ms` 立即刷新触发，第一时间止损或上报。
3. **单跳无工具、强制结构化输出**：
   - 复用 [structured.py](../../src/xsgent/agent/structured.py) 的 `generate_structured(..., schema=ROUTE_PLAN_SCHEMA, max_attempts=2)`；
   - Router **不挂载任何工具**（连只读工具和 `signal_emit` 都没有），单次路由最多 1 轮（加最多 1 次格式纠错），**物理杜绝路由分支自己跑偏去查文件或递归触发新路由**；
   - 所有经 Router 投递出去的 `InboxEnvelope` 强制标记 `hop=1`，且只有 `hop=0` 的 `signal_emit` 能进入 Router。
4. **两档上下文 + 默认模型策略（已确认决策 A3）**：
   - **模型策略**：新增可选配置 `branch_router_model` 与 `branch_router_effort`；
     - 未显式配置 `branch_router_model` 时，**默认复用主模型**（复用主 `model_pool` 连接）；
     - 未显式配置 `branch_router_effort` 时，**默认 `reasoning_effort="low"`**（低延迟、开箱即用，且在 `Snapshot Fork` 时可命中主模型 Prompt Cache）；
     - 若用户配了独立快模型（如 flash/mini 类），直接走快模型，路由耗时可压到 1–2 秒。
   - **上下文两档（遵循 §4.2“身份归属 vs 记忆起点”口径）**：路由分叉的身份始终是 Trunk 下的无工具单轮决策器、跑完即丢弃且**不回写 Trunk 会话**；记忆起点按 `fork_context` 在两档间切换：
     - **`Clean Micro-Fork`（默认，`fork_context=False`）**：System Prompt（极简路由规则）+ 单条 User 载荷（`Trunk 目标摘要 ≤500字` + `FactLedger 精简列表` + `BranchRegistry 活跃/驻留分支状态表` + `本批待路由 Signals`）。典型输入仅 1.5k–4k tokens。
     - **`Snapshot Fork`（显式 `fork_context=True`）**：当 Trunk 在深度推演中途发出复杂语境信号时，取 Trunk 经 §4.2 安全清洗后的消息前缀副本，末尾追加 `BranchRegistry + 本批 Signals + 要求输出 RoutePlan JSON`；跑完即丢弃副本，**不回写 Trunk 会话**。
   - **零活跃目标短路优化（确定性省钱）**：如果当前除信号源本身外没有任何活跃/可唤醒目标分支，且信号源就是 Trunk，Harness 直接跳过 LLM 路由调用，仅记录 `FactLedger`（零 token 浪费）；如果信号源是子分支且没有其他兄弟分支，直接按规则转发给 Trunk（或仅记账）。
5. **剪枝权限策略（已确认决策 A2）与投递前二次核验**：
   - 配置项 `branch_prune_policy: Literal["mark_stale", "auto_stop", "disabled"] = "mark_stale"`：
     - **`mark_stale`（默认）**：对 `RoutePlan.mark_stale` 中的目标分支，置 `snapshot.stale = True`、`snapshot.stale_reason = reason`，向其步间 inbox 注入一条 `kind="branch_stale"` 软提醒（建议其先核验该证伪证据，若成立则尽快收敛结案，避免继续深挖），同时自动在 Trunk 的步间 inbox 附上简报，由目标分支或 Trunk 最终拍板；
     - **`auto_stop`（可选配置开启）**：仅当 `item.confidence == "high"` 且本批触发信号包含 `kind="falsified"` 时，Harness 自动取消该分支并置状态为 `pruned`（保留已有 worktree 与阶段摘要），同时通报 Trunk；`medium/low` 置信度仍降级为 `mark_stale`；
     - **`disabled`**：忽略 `mark_stale` 动作，仅执行线索投递与上报。
   - **投递前二次校验**：路由 LLM 调用期间（约 1–5 秒），目标分支可能已结束或被停止；Harness 在真正写入 inbox 前逐条核对目标分支状态，过滤掉自身回环与已进入 `TERMINAL_STATES` 的分支，并将跳过原因写入 `router/decided` 日志。
   - **同源去重冷却**：相同 `(source_branch, fact_key)` 在短窗口内重复触发且摘要未实质变化时，只更新 `FactLedger` 不重复触发路由。

### 4.4 `depends_on` DAG 与 `verifier` 验收闭环（完整收编 `/swarm` 能力）

1. **`depends_on` 有向无环依赖（取代旧 `TaskBoard.blocked_by`）**：
   - `branch_spawn` 接受可选参数 `depends_on: list[str]`，只能引用**已存在**的 `branch_id`（按创建时间天然无环，无需额外复杂环检测）。
   - 若任一依赖尚未进入 `completed / idle`：新分支先以 `state="queued"` 注册落盘（不占 `max_active_branches` 槽位，不消耗 token）。
   - 依赖分支全部达标后，Harness 自动把每个依赖分支的 `result_preview`（以及关联 `worktree_id` 若有）拼入上游交接段落，尝试占槽拉起；若此时活跃槽位刚好满，保留 `queued` 并在下一个活跃分支释放槽位时按 FIFO 立即拉起（注意：只有 `depends_on` 就绪队列等待槽位，直接同步/异步 `branch_spawn` 满槽仍按公理 6 立即返回 `BRANCH_LIMIT_REACHED` 防死锁）。
   - 若任一依赖进入 `failed / timeout / pruned / cancelled`：下游 `queued` 分支自动转入 `blocked`，并向 Trunk 的步间 inbox 发一条 `branch_escalation` 提醒（告知哪些下游分支已阻塞，可 `branch_stop` 或修改重派）。
2. **`verify=True` 自动验收闭环（取代旧 `SwarmRuntime` 验收循环）**：
   - 当一个非 `verifier` 分支声明 `verify=True`（或带有显式 `acceptance` 验收标准并开启验收）并完成当前轮次时：
     - 若关联了 `worktree_id`，Harness 先调用 `WorktreeStore.finish` 提交快照并算出 `diff_stat`、`changed_files`、`out_of_scope_files`、`dirty_overlaps`；
     - 原分支进入 `awaiting_review`（释放执行槽位，保留上下文与 `worktree_id`）；
     - Harness 自动派生一个 `role="verifier"` 的审查分支（如 `verify-<branch_id>-r1`），把原分支目标、验收标准、产出摘要与 Harness 算好的 worktree 核查事实直接前置注入；
     - `verifier` 必须调用结构化工具 `branch_review(branch_id, approve, feedback)`：
       - **安全底线不变**：沿用旧 `swarm.py` 严禁从自然语言推断通过的规则——若未调 `branch_review`，自动追问重试一次；仍未调则强制安全退回并记录 `branch/review_invalid`；
       - `approve=True`：原分支转入 `completed`（或 `keep_alive=True` 时进入 `idle`），并通知等待者；
       - `approve=False`：原分支 `review_rounds += 1`（受 `max_review_rounds=3` 上限保护，超限转交 Trunk 介入防死循环），Harness 把结构化退回意见作为 `kind="branch_review"` 写回**原分支**并唤醒它**复用同一上下文与同一 `worktree_id`** 继续修复！

### 4.5 权限与只读排查边界（修正 0012 的一处过度限制）

结合 [0011](./0011-expert-streamlining-and-sys-triage.md) 中 43.4% 纯只读排查场景，权限边界明确拆成两层正交控制：
1. **文件沙箱层（`SandboxMode.READ_ONLY`）**：
   - **允许**：派生只读/巡检分支（`isolation="none"`）、`signal_emit`、`facts_read`、`branch_send`、`branch_wait`、`branch_list`、`branch_logs`、`branch_stop`（纯控制/情报同步，不改任何磁盘业务文件）；
   - **禁止**：`isolation="worktree"`、`worktree_apply(check_only=False)`、`worktree_rm` 及所有写文件工具。
2. **委派能力层（`max_branch_depth == 0` 或显式禁止委派的只读回合）**：
   - 不暴露 `branch_spawn` 及写类控制工具；
   - 子分支权限严格继承父级快照、**只能收窄不能放大**（例如 `explorer` 仅只读工具，不可拥有 `worktree_apply`/`worktree_rm`）；审批请求继续带来源分支标签 `[branch_id]` 冒泡到根 UI。

---

## 5. 面向 LLM 的统一正交工具契约（`schemas.py`）

### 5.1 9 个统一协作工具（取代旧 17 个工具）

> Worktree 仍由现有的 5 个正交工具 `worktree_list / status / diff / apply / rm` 独立负责，不混进分支工具里。

#### 1. `branch_spawn`（切出新分支）
```python
class BranchSpawnArgs(BaseModel):
    name: str | None = Field(
        default=None,
        description="可选：可读短名（如 h1-nic、fix-auth，小写字母/数字/-/_）；省略时自动分配 branch-N。",
    )
    description: str = Field(description="3-8 个词的简短任务/假设说明，用于分支表展示与路由判断。")
    prompt: str = Field(description="完整的探索/执行指令与预期证据。clean/summary 模式下必须自包含。")
    role: str | None = Field(default=None, description="可选：专家名（如 sys-triage、cpp-expert、av-expert、explorer、verifier）。")
    hypothesis: str = Field(default="", description="可选：长线排障/探索时本分支负责验证的核心假设，供决策分叉做精准路由与证伪判断。")
    context: Literal["clean", "summary", "fork"] | None = Field(
        default=None,
        description=(
            "可选：记忆起点（上下文切枝方式；身份始终是 Trunk 树下的独立分支）："
            "clean=全新干净起点+精简事实账本（适合简单独立短任务，防历史锚定）；"
            "summary=带交接摘要的轻分支，附加主干核心目标、前置分支结论与事实账本；"
            "fork=从主干安全闭合边界原地复制完整前缀快照（同模型可命中 Prompt Cache，适合深度推理中途原地分叉）。"
            "省略时沿用配置 branch_default_context（默认 summary）或当前模式预设（如 /swarm 默认 fork）。"
        ),
    )
    wait: bool = Field(
        default=True,
        description="true=同步等待最终结果（适合简单单次委派）；false=立即返回句柄供并发推进与热协作。",
    )
    keep_alive: bool = Field(
        default=False,
        description="true=完成后进入 idle（零 token 驻留，不占活跃槽位），后续可用 branch_send 复用上下文与 worktree。",
    )
    depends_on: list[str] | None = Field(
        default=None,
        description="可选：前置依赖的 branch_id 列表；依赖未完成前以 queued 状态零消耗待命，完成后自动拉起。",
    )
    write_scopes: list[str] | None = Field(default=None, description="可选：预期修改的文件/目录范围提示。")
    acceptance: str = Field(default="", description="可选：完成验收标准、验证命令与预期证据。")
    isolation: Literal["none", "worktree"] | None = Field(
        default=None,
        description="可选：worktree=独立 git worktree 隔离写操作；省略时沿用专家默认（通常 none）。",
    )
    worktree_id: str | None = Field(default=None, description="可选：显式绑定或复用已有的 worktree_id。")
    verify: bool = Field(
        default=False,
        description="可选：true 时分支完成后自动拉起 verifier 分支复核，不通过则自动带意见退回原分支续修。",
    )
    model: str | None = Field(default=None, description="可选：覆盖模型名；省略时按专家→全局默认→父会话继承。")
    reasoning_effort: str | None = Field(default=None, description="可选：思考强度（off/low/medium/high/auto）。")
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600, description="可选：超时上限（秒）。")
    mcp_servers: list[str] | None = Field(default=None, description="可选：显式授权该分支访问的 MCP 服务器名列表。")
```
- **返回契约**：
  - `wait=True`（且无未完成 `depends_on`）：直接返回精简最终文本 + worktree 摘要（如有）+ `idle` 追问提示（若 `keep_alive=True`）——与原 `subagent` 体验一致，零额外仪式感。
  - `wait=False` 或存在未完成 `depends_on`：立即返回紧凑 JSON：
    ```json
    {
      "branch_id": "h1-nic",
      "child_id": "20261225-...",
      "state": "running",
      "worktree_id": null,
      "depends_on": [],
      "next_action": "可继续推进主线，或用 branch_wait(branch_ids=[\"h1-nic\"], until=\"any\") 等待进展"
    }
    ```

#### 2–6. 分支观测与控制小工具（扁平正交）

| 工具名 | 参数 | 返回摘要 |
| --- | --- | --- |
| `branch_list` | `state?: str` | 紧凑分支表（`branch_id`, `role`, `state`, `stale`, `step`, `phase`, `detail`, `pending_inbox`, `signals_emitted`, `worktree_id`, `elapsed`）+ 槽位余量 `active/max_active` |
| `branch_logs` | `branch_id: str, since: int = 0, tail: int = 15` | 增量事件流 + `next_since` 游标 + 当前快照摘要 |
| `branch_send` | `branch_id: str, text: str, urgency: "soft"\|"hard" = "soft", wake: bool = True` | `{branch_id, state, queued, woken, urgency, pending_inbox}` |
| `branch_wait` | `branch_ids?: list[str], until: "any"\|"done"\|"signal"\|"review" = "done", timeout_seconds: int = 300` | `reached[]`, `pending[]`, `new_signals[]`, `timed_out`（省略 `branch_ids` 时默认监听当前所有未结束分支） |
| `branch_stop` | `branch_id: str, reason: str = "", close: bool = False` | `{branch_id, state, worktree_id, worktree_state}`（有改动 worktree 绝不自动删除） |

> 注：`branch_wait` 新增 `until="signal"` 与 `until="review"`，让 Trunk 在需要等待“任一分支冒出新信号”或“验收结果出来”时也能零轮询阻塞等待。

#### 7. `signal_emit`（Trunk 与所有 Branch 共有的核心协作原语）
```python
class SignalEmitArgs(BaseModel):
    kind: Literal["evidence", "fact", "falsified", "blocker", "pivot"] = Field(
        description=(
            "信号类型：evidence=关键证据/强线索；fact=可复用客观事实（建议配 fact_key）；"
            "falsified=某假设已被证伪；blocker=关键阻塞；pivot=建议转变排查方向。"
        )
    )
    summary: str = Field(description="1~1500 字高密度发现，写清结论与关键数据，不贴千行原始日志。")
    source: str = Field(description="证据来源（命令/主机/文件路径/行号），便于核验。")
    fact_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="可选：去重事实键（如 node-a:drop-layer），同键更新全局 FactLedger。",
    )
    confidence: Literal["low", "medium", "high"] = Field(default="medium", description="证据置信度。")
    route: Literal["auto", "trunk", "none"] = Field(
        default="auto",
        description="auto=交由后台异步决策分叉定向路由给相关分支（零阻塞）；trunk=直报主干；none=仅记入事实账本。",
    )
    fork_context: bool = Field(
        default=False,
        description="可选：true 时路由分叉携带主干前缀快照（适合隐含语境复杂的线索），默认 false 使用轻量微路由。",
    )
    target_hint: list[str] | None = Field(
        default=None,
        description="可选：提示路由分叉优先考虑的 branch_id 列表（仅供参考，不限制其他相关分支）。",
    )
```
- **返回契约（毫秒级非阻塞返回）**：
  ```json
  {
    "signal_id": "sig-7",
    "fact_recorded": true,
    "route": "auto",
    "router_status": "queued",
    "next_action": "已异步交由决策分叉路由，你无需等待，请直接继续当前推理。"
  }
  ```

#### 8. `facts_read`（全局事实账本与信号时间线，只读）
```python
class FactsReadArgs(BaseModel):
    facts_only: bool = Field(default=True, description="true=只看去重后的最新事实账本；false=附带增量信号流。")
    since_signal: int = Field(default=0, ge=0, description="游标：只看 seq > since_signal 的信号。")
```

#### 9. `branch_review`（仅 `verifier` 分支拥有）
```python
class BranchReviewArgs(BaseModel):
    branch_id: str = Field(description="待验收的 branch_id。")
    approve: bool = Field(description="true=验收通过；false=退回原分支继续修复。")
    feedback: str = Field(default="", description="具体验收结论或可执行修改意见（approve=false 时必填）。")
```

### 5.2 工具可见性矩阵

| 角色 / 位置 | `branch_spawn` / `list` / `logs` / `send` / `wait` / `stop` | `signal_emit` | `facts_read` | `branch_review` | `worktree_*` |
| --- | --- | --- | --- | --- | --- |
| **Trunk（`depth=0`）** | 全部（若 `max_branch_depth > 0`） | 是 | 是 | 否 | 全部（只读模式禁 `apply/rm`） |
| **普通可写 Branch** | 若 `depth < max_branch_depth` 可 `branch_spawn` 嵌套子枝；无权操作兄弟分支 | 是 | 是 | 否 | 仅 `list/status/diff` |
| **只读 Branch（`explorer`）** | 否 | 是 | 是 | 否 | 仅 `list/status/diff` |
| **Verifier Branch** | 否 | 是（仅 `blocker/fact`） | 是 | **是** | 仅 `list/status/diff` |
| **SignalRouter 分叉** | **无任何工具**（纯单轮 Structured Output） | **否** | **否** | **否** | **否** |

### 5.3 系统提示词策略（零中途突变，前缀缓存友好）

彻底移除旧版调用 `swarm_start` 后中途向 `system_prompt` 拼接 `COORDINATOR_NOTE` 的设计：
- **Trunk 首轮静态提示词（`TRUNK_NOTE`）**：简洁阐明三档用法（单步直接做 / 独立短任务 `branch_spawn(wait=true, context="clean")` / 多路长线探索或复杂改动 `branch_spawn(wait=false, keep_alive=true)` + `depends_on` + `verify=true` + `signal_emit` 异步分叉路由，默认 `summary`，深度推理中途原地拆枝可传 `context="fork"`）。
- **Branch 提示词（`BRANCH_NOTE`）**：告知本分支的 `branch_id`、负责的 `hypothesis`；要求在长线探索中途发现关键证据/证伪/阻塞时立即调用 `signal_emit`（不等结案）；说明运行中途可能收到 `[分支情报]` 或 `[假设可能已证伪]` 步间注入，应结合新证据动态调整方向而非机械重复旧路。
- **`/swarm` 与 `/branch` 斜杠命令（已确认决策 A1）**：
  - `/swarm [-n N] [--budget TOKENS] [--context clean|summary|fork] <目标>`：**保留**作为用户熟悉的多分支协同快捷入口，不再拉起旧 `SwarmRuntime`，而是以本回合预设启动 Trunk（设置并发提示 `N`、可选 `token_budget`、开启 `SignalRouter` 自动路由，并以用户消息前缀引导 Trunk 优先并行切枝协同）。其中 `--context` **默认 `fork`**（适合从当前深度排障上下文原地切出多路假设分支并共享 Prompt Cache 前缀；用户也可显式切为 `--context summary` 控制长线 token 开销，或 `--context clean` 防历史锚定）；`/swarm board` 展示当前会话的分支树与事实账本摘要。
  - `/branch`（新增快捷查看命令）：直接查看当前会话分支树、活跃信号与路由日志摘要。

---

## 6. 模块布局、配置项、三端接口与平滑兼容

### 6.1 模块目录与 L1 分层守卫自检

```text
src/xsgent/agent/branch/
  ├── __init__.py     # 公开导出核心类型、错误码、工具表（零私有符号跨模块导入，满足 test_layering R4）
  ├── models.py       # BranchSpec, BranchSnapshot, BranchState, InboxEnvelope, Signal, Fact, RoutePlan, 错误码
  ├── ledger.py       # FactLedger + EventGraph（graph.jsonl 追加写与离线重建读取）
  ├── router.py       # SignalRouter（独立槽位、Debounce、Micro/Snapshot Fork、generate_structured、剪枝护栏）
  ├── engine.py       # BranchEngine（统一槽位池、LRU、DAG 依赖唤醒、步间 inbox、Verifier 闭环、全局预算）
  └── schemas.py      # 9 个统一工具 Pydantic Schema 与 TRUNK_NOTE / BRANCH_NOTE / VERIFIER_NOTE / ROUTER_PROMPT
```

**分层合规性确认（对照 [test_layering.py](../../tests/test_layering.py)）**：
- `xsgent.agent.branch.*` 属于 **L1（`xsgent.agent`）**，只依赖 L0（`config`、`llm`、`logs`、`status`、`errors`）与 L1 同层（`session`、`structured`、`worktrees`、`experts`、`permissions`、`tools`），**严禁导入** `app / cli / tui / web / extensions / remote`。
- 所有供 `app/`、`cli.py`、`ipc.py` 使用的符号均通过 `xsgent.agent.branch` 公开导出，不新增 `KNOWN_R4_DEBT` 私有导入。

### 6.2 配置项设计（`src/xsgent/config.py`）

保留现有 `subagent_*` 配置键作平滑读取回退（不破坏用户已有 `~/.xsgent/config.toml`），同时新增分支上下文与路由专属配置：

| 配置键（`config.toml`） | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `max_active_branches`（回退 `max_active_subagents`） | `XSGENT_MAX_ACTIVE_BRANCHES` | `4` | 同时 `running` 的工作分支槽位上限 |
| `max_branch_depth`（回退 `max_subagent_depth`） | `XSGENT_MAX_BRANCH_DEPTH` | `2` | 最大嵌套切枝深度 |
| `max_idle_branches` | `XSGENT_MAX_IDLE_BRANCHES` | `12` | 零 token `idle` 分支驻留上限（LRU 回收） |
| `branch_max_turns`（回退 `subagent_max_turns`） | `XSGENT_BRANCH_MAX_TURNS` | 继承原默认 | 单分支单轮最大步数 |
| `branch_timeout_seconds`（回退 `subagent_timeout_seconds`） | `XSGENT_BRANCH_TIMEOUT_SECONDS` | 继承原默认 | 单分支默认超时（秒） |
| `branch_model`（回退 `subagent_model`） | `XSGENT_BRANCH_MODEL` | `None`（继承父） | 分支默认模型 |
| `branch_reasoning_effort`（回退 `subagent_reasoning_effort`） | `XSGENT_BRANCH_REASONING_EFFORT` | `None`（继承父） | 分支默认思考强度 |
| **`branch_default_context`** | `XSGENT_BRANCH_DEFAULT_CONTEXT` | `"summary"` | 新建分支默认记忆起点（`clean` / `summary` / `fork`）；`BranchSpawnArgs.context` 省略时沿用（`/swarm` 模式预设默认 `fork`） |
| `branch_inherit_mcp`（回退 `subagent_inherit_mcp`） | `XSGENT_BRANCH_INHERIT_MCP` | `False` | 分支默认是否继承外部 MCP |
| **`branch_router_enabled`** | `XSGENT_BRANCH_ROUTER_ENABLED` | `True` | 是否启用异步决策分叉 `SignalRouter` |
| **`branch_router_model`** | `XSGENT_BRANCH_ROUTER_MODEL` | `None`（复用主模型） | 路由分叉模型；省略时复用主模型 |
| **`branch_router_effort`** | `XSGENT_BRANCH_ROUTER_EFFORT` | `"low"` | 路由分叉思考强度（默认 `low`） |
| **`branch_max_active_routers`** | `XSGENT_BRANCH_MAX_ACTIVE_ROUTERS` | `2` | 路由分叉独立并发槽位 |
| **`branch_router_debounce_ms`** | `XSGENT_BRANCH_ROUTER_DEBOUNCE_MS` | `800` | 普通信号合并窗口（毫秒） |
| **`branch_prune_policy`** | `XSGENT_BRANCH_PRUNE_POLICY` | `"mark_stale"` | 证伪剪枝策略：`mark_stale` / `auto_stop` / `disabled` |

### 6.3 CLI 与 IPC 契约（已确认决策 A1：主命令 `branch`，保留 `agent` 别名）

#### CLI（`src/xsgent/cli.py`，统一 `--json` 信封 `{ok, data, error, next_action}`）
```text
# 新主命令组（离线读快照/图，在线经会话 IPC 操控）
xsgent branch list    [--session ID] [--state S] [--json]
xsgent branch status  <branch_id> [--session ID] [--json]
xsgent branch logs    <branch_id> [--since N] [--tail N] [--session ID] [--json]
xsgent branch signals [--since N] [--facts-only] [--session ID] [--json]
xsgent branch graph   [--session ID] [--json]           # 输出认知 Git DAG（ASCII 树或 JSON）
xsgent branch send    <branch_id> <text> [--urgency soft|hard] [--no-wake] [--json]
xsgent branch wait    [branch_id...] [--until any|done|signal|review] [--timeout S] [--json]
xsgent branch stop    <branch_id> [--reason TEXT] [--close] [--json]

# 兼容别名（内部直接转调同一套 Branch 服务，保留原参数）
xsgent agent list|status|logs|send|wait|stop ...
```

#### 会话本地 IPC（`src/xsgent/agent/ipc.py` + `loop.py:_ensure_ipc_server`）
- 新增一等操作码：`branch.list`、`branch.status`、`branch.logs`、`branch.signals`、`branch.graph`、`branch.send`、`branch.wait`、`branch.stop`。
- 保留兼容转发：`agent.list|status|logs|send|wait|stop` 透明转发至对应 `branch.*` 处理逻辑。

### 6.4 会话持久化、UI 投影与审计遥测兼容

1. **历史会话零破坏（`src/xsgent/agent/session.py`）**：
   - `Session` 读取/重放旧 JSONL 时继续兼容识别 `subagent/started`、`subagent/completed` 事件；
   - 新会话统一记录 `branch/spawned`、`branch/completed`、`branch/signal`、`branch/routed`、`branch/injected`、`branch/stale`、`branch/reviewed`、`branch/budget_exceeded` 遥测事件（与 `graph.jsonl` 中的 `signal/emitted`、`router/decided` 等事件一一对应），并在内存投影同时更新 `session.subagents`（或别名属性 `session.branches`），让现有 TUI（[widgets.py](../../src/xsgent/tui/widgets.py)、[screens.py](../../src/xsgent/tui/screens.py)）和 Web（[hub.py](../../src/xsgent/web/hub.py)）无需一次性重写前端即可展示全部活跃分支状态、并平滑增量增加 `stale` 徽章与信号计数。
2. **Router Token 记账透明**：
   - 每次 `SignalRouter` 调用单独记录 `llm/call`（`purpose="branch_router"`）与 `session.record_usage(..., purpose="branch_router")`，在 `xsgent audit` 经济性报表里可清晰区分「主干开销 / 探索分支开销 / 决策路由开销」，并计入 `token_budget`。
3. **审计新指标（`src/xsgent/app/audit/`）**：
   - 在聚合报表里新增：`signals_emitted`、`router_calls`、`router_tokens`、`router_avg_latency_ms`、`signals_delivered`、`signals_injected`、`branches_marked_stale`、`branches_pruned`、`review_approvals / rejections`，便于量化评估异步决策分叉的真实 ROI。
4. **旧代码彻底退役清单（无双引擎残留）**：
   - Phase 3 切换完毕后删除：
     - `src/xsgent/agent/subagent.py`
     - `src/xsgent/agent/runtime.py`
     - `src/xsgent/agent/swarm.py`
     - `src/xsgent/agent/board.py`
     - `src/xsgent/agent/orchestration.py`
   - 同步精简 `src/xsgent/agent/loop.py` 中重复的 `_run_subagent`、`_open_swarm`、`run_swarm`、`_shutdown_swarm` 胶水逻辑，统一收口到 `_branch_engine`。

---

## 7. 分阶段实施路线图与验收标准

### Phase 1：统一内核 `agent/branch/`（不含路由）+ 步间热注入
- **交付范围**：
  - 新增 `src/xsgent/agent/branch/{__init__,models,ledger,engine,schemas}.py`；
  - 泛化 `loop.py` 的 `_inject_interjections` 支持 `InboxEnvelope`（`soft` 步间注入 + `hard` 取消当前生成 + `sleep` 唤醒）；
  - 实现 `clean / summary / fork`（含安全前缀清洗截断及 `BranchSpawnArgs.context` 默认策略：省略时普通模式读 `branch_default_context`，默认 `summary`；模式预设如 `/swarm` 默认 `fork`；显式传入覆盖）、`depends_on` DAG、`verify=True` 自动验收闭环、`signal_emit(route="trunk"|"none")`、`facts_read`。
- **核心验收用例（`tests/test_branch_engine.py`）**：
  1. `wait=True, keep_alive=False` 一步完成，无额外仪式感；
  2. `wait=False` 并发拉起 3 个分支，其中一个处于 `running` 长循环时，收到 `branch_send(urgency="soft")` 能在**下一步工具边界**立刻看到注入文本（而非等整轮结束）；
  3. `context="fork"` 在父会话处于未闭合 `tool_calls` 中途触发时，正确清洗边界不报 400 且不污染父会话；
  4. `depends_on` 前置完成自动拉起下游并注入前置摘要；前置失败时下游转 `blocked` 并通知 Trunk；
  5. `verify=True` 完成后拉起 `verifier`，拒绝自然语言放行；`approve=False` 唤醒原分支复用同一上下文与同一 `worktree_id` 续修直到通过；
  6. **默认上下文策略与 `/swarm` 预设覆盖**：`context` 省略时普通模式走 `summary`（并受 `branch_default_context` 配置控制）；`/swarm` 预设（及 `--context` 缺省时）默认走 `fork`；显式传 `clean` / `summary` / `fork` 均优先覆盖默认值。

### Phase 2：异步决策分叉 `SignalRouter` 与防风暴护栏
- **交付范围**：
  - 新增 `src/xsgent/agent/branch/router.py` 并接入 `BranchEngine`；
  - 实现独立路由槽位池、Debounce 批合并、`Clean Micro-Fork` / `Snapshot Fork`、默认主模型+`low` 强度 & 可配置 `branch_router_model`、`mark_stale` / `auto_stop` / `disabled` 三档策略、单跳 `hops <= 1`、投递前二次校验与统一 token 记账。
- **核心验收用例（`tests/test_branch_router.py`）**：
  1. **多机并行排障端到端场景**：Trunk 并发切出 `h1-nic`、`h2-kern`、`h3-app`，Trunk 自己继续推演；`h1-nic` 第 2 步 `signal_emit(kind="evidence", ...)` 毫秒级返回继续跑；Router Fork 在后台异步跑出 `RoutePlan`，将语境化 `adapted_hint` 步间热注入正在跑的 `h2-kern`，并把 `h3-app` 标为 `stale`；全过程 Trunk 零阻塞；
  2. **满槽位不失聪**：`max_active_branches` 被探索分支占满时，`SignalRouter` 走独立槽位仍正常路由；
  3. **防风暴与防回环**：3 个分支 200ms 内连发 3 条普通信号，验证 Debounce 合并为 1 次路由调用；`falsified` 信号 `0ms` 直通；校验 `hop=1` 投递绝不再触发新路由；
  4. **剪枝策略切换**：默认 `mark_stale` 只标位软提醒不强杀；切换 `auto_stop` 后仅高置信度 `falsified` 才触发 `pruned` 并保留 worktree；
  5. **路由异常降级**：Router LLM 超时或连续格式错误时，不拖垮 Trunk 和探索分支，安全降级为仅记录 `FactLedger` 并上报 `router/failed` 遥测。

### Phase 3：全面切换、三端对齐与退役旧双引擎
- **交付范围**：
  - `loop.py` 全面切换为单一 `BranchEngine`，移除旧 `_run_subagent` / `_open_swarm` 双路径；
  - `config.py`、`app/turns.py`、`app/commands.py`（保留 `/swarm` 预设 + 新增 `/branch`）、`cli.py`（`xsgent branch` + 保留 `xsgent agent` 别名）、`ipc.py`、`session.py`、`tui/`、`web/`、`app/audit/` 全部切换并保持历史会话与旧报表可读；
  - 彻底删除 `subagent.py`、`runtime.py`、`swarm.py`、`board.py`、`orchestration.py`；
  - 迁移并收敛既有测试套件，运行全量 `uv run pytest`、`uv run ruff check .`、`uv run pyright` 与 `tests/test_layering.py` 全部通过。

---

## 8. 明确不做的事与风险缓解

1. **不做常驻后台 Daemon**：离线观测靠 `<session_dir>/branches/*.json` 与 `graph.jsonl`，在线跨终端操控复用现有 `SessionIpcServer`（宿主退出即自动清理）。
2. **不做 Token 级流式中间插字（Mid-generation Prefix Splice）**：步间热注入严格对齐在「工具结算后、下次模型请求前」的协议边界；`hard` 转向只取消当前流式生成或可中断等待，绝不撕裂已发出的 `tool_calls` 或写文件操作。
3. **不赋予 Router 执行工具或直接改写主干的权限**：路由分叉永远无工具、单跳、只输出结构化 `RoutePlan`；防止出现“两个大脑互相覆盖计划”或“路由器自己开始写代码”的失控行为。
4. **不强行自动合并代码**：代码改动依然严格走 [0012](./0012-worktree-and-subagent-control-plane.md) 的一等 `WorktreeStore` 纪律——合前预检、自动 checkpoint、冲突原样报告、脏树防误删。
