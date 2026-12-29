# 子 Agent 与看板领取任务：实现方案调研与 xsgent 落点分析

> **历史调研，非现行功能说明**：2026-12-25 后原子代理/常驻 worker/蜂群任务板收编入 [0017 统一 Branch Engine](../designs/0017-unified-branch-engine.md)；下述阶段状态仅表示调研当时进度。当前架构与用法见[当前状态](../current-status.md)及[使用手册](../usage.md)。

调研日期：2026-12-21
状态：调研 + 方案分析；**S0 一次性子代理已初步实现**（见
[docs/decisions/0014-subagent-s0.md](../decisions/0014-subagent-s0.md)），S1–S3 尚未实现

## 0. 先给结论

1. **子 Agent、任务看板、工作区隔离是三件独立的事，不要做成一个功能。**
   子 Agent 解决的是「上下文隔离 + 并行 + 工具/模型收窄」；看板解决的是「多个执行者之间持久的
   任务状态、依赖、归属与原子认领」；worktree/容器解决的是「同时改文件不互相覆盖」。DSH 官方
   内核只做前两件（而且是两个包），隔离与合并留给社区插件；Claude Code / Codex / Antigravity
   也各自把 worktree 做成独立原语。
2. **看板的核心不是 UI，而是 CAS 认领协议。** 一条任务 = 带 `revision` 的持久快照；每次修改必须带
   `expectedRevision`；只有「pending + 依赖全部完成 + 无 owner」才能被认领；owner 是执行身份
   （会话 id），不是显示名；模型只能声明完成或报告阻塞，不能给自己暂停、改预算、改归属。
3. **唤醒、投递、任务状态变化必须分开。** DSH：`send_message` 投递不唤醒、任务就绪不启动 owner、
   任务变化不结束 `wait_agent`；Codex：`send_message` 不唤醒、`followup_task` 才触发一轮。
   这些「不自动」是刻意的，防的是循环自激、token 空烧和丢唤醒。
4. **并发必须有硬上限且不排队。** DSH 容量池默认 8 个活跃子代理、深度默认 1，满了直接
   `ACTIVATION_LIMIT_REACHED`；Codex 并发默认 4（V2）、深度默认 1。排队会让「父等子、子等名额」
   死锁，也掩盖成本。
5. **对 xsgent 的建议路线：** 先做**一次性子 Agent**（asyncio 子会话 + 深度/并发上限 + 审批冒泡 +
   用量归集），再做**工作区级任务板**（独立于会话的 append-only 事件日志 + revision CAS + DAG +
   owner/租约），最后才接**常驻 worker 领取任务**和**worktree 隔离/合并**。如果平时只有单 agent
   串行干活，todo 清单就够了，不值得上任务板。
6. **哪些可以照抄、哪些别抄：** 照抄 CAS/`expectedRevision`、认领三条件、投递≠唤醒、容量拒绝不排队、
   writeScopes 只作提示不做锁、验收/合并归人；别抄「任务板只挂在 Lead 会话日志里」（跨会话/跨进程
   看不到）、「状态散在三处」（Codex 的 SQLite + 内存计数器 + rollout）、「不回收 owner」（DSH 已知
   缺口）和「没有槽位释放」（Codex V2 缺 `close_agent` 的 issue #36211）。

---

## 1. 认知模型：四个平面

```text
┌─────────────────────────────────────────────────────────────┐
│ 1. 协调面 TaskBoard：任务、依赖 DAG、owner、revision、验收态   │
│    create / claim / release / complete / reopen / reassign   │
└─────────────────────────────────────────────────────────────┘
          ▲ 状态查询、CAS 修改          │ 任务就绪 ≠ 自动启动
          │                             ▼
┌─────────────────────────────────────────────────────────────┐
│ 2. 执行面 Runtime：子会话、容量池、深度、inbox、取消、记账     │
│    spawn / fork / send_message / followup / wait / interrupt  │
└─────────────────────────────────────────────────────────────┘
          │ 每个执行者有独立 cwd/权限快照/工具集
          ▼
┌─────────────────────────────────────────────────────────────┐
│ 3. 工作区面 Workspace：共享目录 或 每任务 git worktree        │
│    create / diff / merge / discard；writeScopes 只是提示      │
└─────────────────────────────────────────────────────────────┘
          │ 所有越权与对外动作都过这一层
          ▼
┌─────────────────────────────────────────────────────────────┐
│ 4. 门控面 Gate：沙箱继承、审批冒泡、完成判定/人验收、合并      │
└─────────────────────────────────────────────────────────────┘
```

各家在这四个平面上的取舍不同，但**没有一家把四者揉成一个模块**。分析任何实现时先问：
任务状态存在哪、谁有权改、执行者怎么被唤醒、文件写在哪、谁有权宣布完成。

---

## 2. DSH 那一套到底怎么做的

DSH（DeepSeek Harness）截至 2026-12 处于 0.1/0.2/0.3 开发者预览期，破坏性变更频繁，以下以
GitHub 上各包 README 为准（旧版工具已多次移除，读旧文档要核对版本）。

### 2.1 子代理接缝：`@deepseek-ai/dsh-subagent`

- **一个服务、多个 provider**：`ctx.subagents` 是统一 activation API；provider 决定子代理跑在
  本进程（`spawn` 全新上下文 / `fork` 继承父级已完成轮次前缀）、独立进程（dsh-sdk）还是外部
  CLI（claude-code / codex / acp）。对模型而言都是 `subagent`（每个 provider 一个 toolName）。
- **两种形态**：一次性（`start`，一次执行，通过 ACP/外部 CLI）和可续（`startContinuable` /
  `followup` / `interrupt`，持久子会话可多次发消息、可冷恢复）。`startActivation()` 返回
  `{ childId, messageId?, result, dispose }`；`delivery` 取 `parent`（完成通知注入父模型）或
  `caller`（工作流自己等结果，不打扰父级上下文）。
- **子级 cwd 继承父级**：面向模型的委派工具**不接受目录参数**，相对路径按父级当前目录解析，
  省略时准入阶段捕获；子级目录独立于父级后续 `cwd` 变化并跨重启保留。
- **容量池**：`maxActiveSubagents` 默认 8，按每棵 activation 树共享；根不占名额；启动中、驻留、
  停止中、等待后代都占名额；**满了直接拒绝 `ACTIVATION_LIMIT_REACHED`，不排队**（注释写明是
  避免「等后代的父又等自己占的名额」）。名额只在进程内，不限制累计 token。
- **深度**：`maxDepth`（Host 设置分节默认 1；工具行默认 3，小版本有出入），`0` 禁止委派。
  深度与容量是两条独立策略。
- **资源释放**：「先子后父」，结果在清理与完成通知之后结算；`dispose()` 幂等。
- **官方明确不做的**：子级默认共享父级 cwd；`toolFilter` 不是安全边界；不提供文件系统隔离。

### 2.2 子代理控制工具：`@deepseek-ai/dsh-tool-subagent-control`

| 工具 | 语义要点 |
|---|---|
| `send_message` | 向同树另一 agent 发消息（名称 `lead` / 完整路径如 `reviewer/checker` / session id）。工作中的目标在下一步收到 **Steer**；**空闲目标被冷恢复**——即会触发工作 |
| `interrupt_agent` | 只停本地目标**当前轮次**：排队消息保留、后代继续跑、子级仍可续；外部执行才是永久停止 |
| `list_agents` | 返回 `{running, limit, agents}`，自上而下列出根与可达后代；状态只有 running / inactive |
| `wait_agent` | 只等**调用者自己的收件箱**；不消费输入、不启动 agent；**任务板变化不会结束等待** |

### 2.3 官方 Team 任务板：`@deepseek-ai/dsh-agent-team` + `@deepseek-ai/dsh-tool-agent-team`

模型只有 4 个任务工具：`team_task_create` / `team_task_list` / `team_task_get` / `team_task_update`；
队友的创建与通信复用普通 subagent 工具，Team 不另注册消息/名册/中断工具。

- **数据结构**：每条 `team/task` 事件存完整快照：
  `id(task-<n>)`、`revision`、`subject`、`description`、`status`、`ownerId`、`ownerName`、
  `blockedBy[]`、`writeScopes[]`。
- **状态**：`pending`（未开始或已释放）/ `in_progress`（带 owner）/ `completed` / `deleted`
  （保留墓碑，不占 `maxTasks`、不出现在列表）。`maxTasks` 默认 256，耗尽报 `TEAM_TASK_LIMIT`，
  不复用 id。
- **认领**：没有独立的 `team_task_claim` 工具，认领是 `team_task_update` 的一个动作；只有
  `pending` 且 `blockedBy` 全部 `completed` 才可 claim，否则 `TEAM_TASK_BLOCKED`；**每次修改必须
  带 `expectedRevision`**，过期报 `TEAM_TASK_STALE_REVISION`（CAS）。owner 或 Lead 可改任务，
  **只有 Lead 可重新分配**（给自己或任意可达的可续后代）。
- **DAG 校验**：`blockedBy` 必须指向未删除任务，整图强制无环；`writeScopes` 是规范化相对路径
  前缀，只对 in-progress 任务互相提示重叠，**不是锁**、不阻止任何操作。
- **不自动释放 owner**：成员空闲、被中断、失败、进程退出都不释放任务；单进程，不跨进程协调。
- **不唤醒**：任务就绪不会自动启动 owner；任务变化不会结束 `wait_agent`、不写收件箱、不唤醒空闲
  agent。要别人干活必须 `send_message`。系统提示词 `team:policy` 把这套纪律原样写给模型：
  「list → get → claim with current revision → perform → complete」「Task readiness never starts
  an owner」「root 必须在给出最终答复前等齐所需队友」。
- **持久化**：任务修改先向当前根 Session 追加 `team/task`，再等刷盘；刷盘失败或无人参与返回
  `TEAM_TASK_PERSISTENCE_UNCONFIRMED`（已可见、持久性未知），正确做法是「先读再重试」。
- **开关**：Team 模式按根 Session 持久化（`team/mode` 事件），默认关；根关闭则整棵树不再提供
  Team 工具与提示词。

### 2.4 社区补齐的两块：看板与 worktree

官方「官方内核只做任务板，不做隔离/合并/看板」。社区插件里能直接看到「完整看板」长什么样：

- **`dsh-taskboard`**：10 个 `taskboard_*` 工具 + SSE 五列看板（待规划/待办/进行中/待验收/已
  完成）；`taskboard_move` 只允许 `todo → in_progress → in_review`，**`done` 只属于人**（agent
  调用被协议拒绝）；任务挂在 workspace 上，认领校验会话归属；任务被持有不可抢占；前置任务进入
  待验收/已完成才可启动；0.3.0 起每次执行在 `<项目>/.dsh-worktrees/<任务ID>` 建 worktree 与
  固定分支 `task/<标题>+<任务ID>`；验收时一键 `--no-ff` 合并，主区脏或冲突原样报告；可「续跑」
  沿用 worktree。
- **`@paradoxsch/dsh-worktree` / `dsh-orchestrator` / `dsh-worktree`（社区）**：委派自动进独立
  worktree；完成后**不自动合并**，由主 Agent 看 diff 后决定合并/要求修改/丢弃；干净 worktree
  自动删、脏的保留；合并后默认保留 worktree。跨后端（ACP/claude-code/codex）不保证遵守 cwd，
  只有进程内 spawn 真正隔离。
- **`dsh-agent-teams`（社区）**：14 工具 + 自动调度器；`claim` 返回 `attempt_id`，转派撤销旧
  attempt，过期 attempt 的完成被拒——这是 DSH 官方没有的「租约/代际」思路。

### 2.5 从 DSH 直接带走的东西

**值得抄**：CAS + `expectedRevision`；认领三条件；DAG 无环校验；`writeScopes` 只提示；投递/唤醒
分离；任务变化不唤醒、wait 只等收件箱；容量满了拒绝不排队；权限不对称（模型不能改归属/预算）；
错误码化（BLOCKED / STALE_REVISION / UNAVAILABLE / LIMIT）；每轮从持久层重新注入策略，不依赖
历史里的工具结果。

**要改进**：任务板只挂在 Lead 会话日志里 → 换个会话/进程就看不到，也没有独立看板入口；owner
永不释放 → 死任务需要人工 `reassign`；没有 attempt 代际 → 认领被转派后旧 worker 仍可提交完成；
没有 `in_review` 态 → 完成判定和执行者合一。

---

## 3. 其他软件的实现

### 3.1 Claude Code

**子代理（Agent 工具）**
- 每个子 Agent 独立上下文窗口、独立系统提示词与工具集，只把最终摘要作为工具结果回父会话。
  子 Agent 默认不能再派子 Agent（深度限制）。
- 定义文件：`.claude/agents/*.md` 或 `~/.claude/agents/*.md`（YAML frontmatter + 正文系统提示）：
  `name`、`description`（模型靠它决定何时委派）、`tools` / `disallowedTools`、`model`、
  `permissionMode`、`effort`、`maxTurns`、`background`、`isolation: worktree`、`mcpServers`、
  `skills`、`memory`。内置 `general-purpose`、`Explore`（只读搜索）、`Plan` 等。
- 工具经过两层过滤：所有子代理移除一批（`Agent`、`AskUserQuestion`、计划模式工具等）；后台运行的
  子代理再白名单化（保留 Read/Grep/Glob/LSP/Bash/Edit/Write/WebFetch/WebSearch/Skill、
  SendMessage、EnterWorktree 等）。**Fork 子代理**（`/subtask` 或分叉模式）跳过两层过滤，拿到与
  父会话完全一致的工具池并继承完整对话上下文（可共享前缀缓存）。
- 工作区：`isolation: worktree` 让子代理跑在独立 git worktree；无变更的临时 worktree 结束自动
  删除，有变更的保留待清理；启用 Agent Teams 后 `isolation` 对 teammate 不生效。

**共享任务列表（Task 工具族）**
- `TaskCreate`（状态恒为 pending，id 系统分配）、`TaskGet`、`TaskList`（摘要：subject/status/
  owner/blockedBy）、`TaskUpdate`（`taskId`、`status`、`owner`、`addBlockedBy`、`addBlocks`、
  `metadata`）。
- 状态 `pending / in_progress / completed / deleted`；任务靠 `blocks`/`blockedBy` 建依赖，
  被依赖任务完成时下游**自动解除阻塞**。
- 认领三条件：`status=pending` + 无 owner + `blockedBy` 为空。**认领用文件锁**防止多个队友同时
  抢同一任务。
- 任务工具只在部分模型/版本默认提供（`CLAUDE_CODE_ENABLE_TODO_TOOLS=1` 或 `--allowedTools` 显式
  启用）；子代理有任务工具当且仅当主会话有。

**Agent Teams（实验性，默认关，`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`）**
- Lead（主会话，固定不可转让）+ Teammates（独立 Claude Code 实例，独立 context，不继承 lead
  对话历史，但加载同样的 CLAUDE.md/MCP/skills）。每会话只能一个团队、不能嵌套团队、不能跨会话。
- 存储全在本机文件：`~/.claude/teams/{team}/config.json`、`inboxes/{agent}.json`（JSON 邮箱）、
  `~/.claude/tasks/{team}/`（任务列表，会话结束后保留）；团队配置由 Claude Code 自动维护。
- 通信只有 `SendMessage`：`to` 为队友名 / `*` 广播 / 跨会话 `uds:`、`bridge:`；消息写入邮箱即
  「已发送」，接收方不轮询，忙碌时排队、轮次边界送达，空闲时自动唤醒。邮箱写入用锁文件 + 指数
  退避；坏条目丢弃但合法消息照投。结构化协议：`shutdown_request/response`、`plan_approval_response`、
  权限冒泡（worker 写 `permission_request` 进 lead 邮箱，lead 弹给用户再回写结果）。
- 生命周期 hooks：`TeammateIdle`（退出码 2 → 给反馈让它继续）、`TaskCreated`、`TaskCompleted`
  可阻止/退回。**Agent Teams 不在 worktree 隔离队友**，靠按文件分区避免冲突。
- 成本：官方建议 3–5 个队友起步、每人 5–6 个任务；Anthropic 工程博客称多 Agent 系统约耗普通
  聊天的 15 倍 token（单 Agent 约 4 倍），且多 Agent 更适合广度优先任务，多数编码任务可并行部分
  不多。

**可借鉴**：任务工具的四件套与认领三条件；任务认领文件锁；邮箱即持久化队列；`TeammateIdle` 这类
「空闲时再给一次机会」的 hook；`isolation: worktree` 作为子代理定义的一部分。**别学**：任务列表
放 `~/.claude/tasks` 与会话文件分离、两套存储（config/inbox/tasks）容易不同步；队友不隔离文件。

### 3.2 OpenAI Codex

Codex 有**两套并行的多代理**，别混为一谈。

**A. 本地子代理（multi-agent / collaboration 工具）**
- 子代理是同一 Codex 进程内的独立**线程（thread）**，共享工作区，只做上下文隔离。
- 工具两代并存（V1/V2，随模型预设切换）：
  - V1：`spawn_agent(message, items?, agent_type?, fork_context?, model?, ...)`、
    `send_input(target, message, interrupt?)`、`wait_agent`、`close_agent`。
  - V2（现默认）：`spawn_agent(task_name, message)`、`send_message`（投递但**不唤醒**）、
    `followup_task`（投递且目标空闲时**触发一轮**）、`wait_agent(timeout_ms?)`（返回谁有更新，
    不返回内容）、`list_agents`、`interrupt_agent`（只打断当前 turn）。**V2 没有 `close_agent`**，
    这正是 issue #36211 报告的槽位泄漏来源：完成线程仍占并发槽，长会话内存涨到几十 GB。
- 每个子代理是一棵树里的节点，路径如 `/root/check_tests/edge_cases`；`AgentGraphStore` 记录
  父子边（open/closed）。
- 上下文继承：`fork_turns` = `all`（默认）/`none`/最近 N 轮；官方称默认策略会清理父任务过程，
  只保留用户消息、必要指令、助手最终回答，过滤中间推理与非最终工具输出。社区建议独立任务用
  `none`，否则子代理会看到自己的 spawn 记录甚至尝试 wait 自己。
- 上限：`agents.max_concurrent_threads_per_session` 未设由 Codex 选默认（社区读源码 V2 为 4，
  V1 旧键 `max_threads` 默认 6）；`agents.max_depth` 默认 1；`job_max_runtime_seconds` 默认 1800；
  `agents.default_subagent_model`；`interrupt_message` 默认 true。超限报 `AgentLimitReached`。
- 角色：`~/.codex/agents/` 或 `.codex/agents/` 的 TOML，作为**受限覆盖层**叠加在父配置上，
  只能收窄、不能授予父会话没有的权限（内置 `default`/`worker`/`explorer`）。
- 审批：子代理继承当前沙箱策略；非活跃线程的审批请求会带来源线程标签冒泡到主 UI；非交互或无
  审批通道时直接失败并把错误交还父工作流。
- 通信与消息板：`AgentMessageBoard` 是 SQLite 持久化的频道/帖子/订阅（按 SessionId 作用域），
  该扩展「从不启动或恢复接收方，也不给空闲 agent 排队通知」。
- 批量扇出：`spawn_agents_on_csv`（实验性）读 CSV 每行一个 worker，每个 worker 必须**恰好调一次**
  `report_agent_job_result`，超时由 reaper 回收并标 `timed_out`，失败行不阻断整批；输出 CSV。

**B. 云端任务**：每个任务一个一次性容器（无状态，按所选分支/SHA 检出，Agent 阶段默认断网、
secrets 在 Agent 阶段前移除）；是容器级隔离，但云端任务不是 `spawn_agent` 子代理，而是平级
异步任务。

**C. Symphony（开源编排规范，非产品）**：把外部 issue tracker（Linear 等）当控制平面，轮询
issue → 为每个 issue 建隔离 workspace → 有界并发派发 → 失败指数退避 → 对账与重启恢复。状态机
`Unclaimed → Claimed → Running → RetryQueued`；默认 `max_concurrent_agents=10`、`max_turns=20`、
`poll_interval=30s`、`stall_timeout=5min`；安全不变量：agent cwd 必须等于 workspace 路径、必须在
workspace.root 内；issue 不再活跃则停 agent 并清理 workspace。这是「看板在外部系统、harness 只做
执行器」的一档。

**可借鉴**：`send_message` vs `followup_task` 的区分；`fork_turns` 默认清理中间过程；角色只能收窄；
槽位必须可释放；审批带来源；Symphony 的编排状态机与 workspace 路径不变量。**别学**：V2 忘了
`close_agent`；状态散在 SQLite、内存计数器、rollout 三处；CPU 级加密路由导致委派文本不可审计。

### 3.3 Google Antigravity（「反重力」）

**子代理**
- 父代理调用 `invoke_subagent` 派生并发新会话，带角色与初始 prompt，**不继承父对话历史**（干净
  context），可同时 invoke 多个。
- 工作区三选一：`inherit`（同一 workspace）/ `branch`（隔离 git worktree）/ `share`（共享目录存储
  副本，二手资料口径略有出入）。
- 内置子代理：`research`、`browser`、`image-generator`、`self`（调用方克隆）。自定义：工作区
  `.agents/agents/<name>.md` 或 `.agents/agents/<name>/agent.md`，全局 `~/.gemini/config/agents/`；
  只扫描 `agents/` 一层深。frontmatter：`name`、`description`、`tools[]`、`model`(inherit/flash/pro)、
  `subagent`、`commandExecutionPolicy`、`mcpServers[]`、`skills/plugins/rules/hooks` 等。
- 生命周期 `Running / Idle / Killed`：Idle 保留上下文，收到消息自动唤醒并保留上下文；Killed 永久
  终止、临时 worktree 自动清理、历史记录保留。**嵌套深度硬上限 10**。
- 代理间用会话 id 互发消息（父/子/同级 peer 均可）；权限继承父的目录范围、白名单与沙箱，需要
  用户授权的调用冒泡到主 UI；CLI `/agents` 面板可直接给子代理发消息、看 transcript、终止。

**/swarm（共享看板式团队）**
- 当前对话作为 coordinator：拆任务、**给每个 worker 起名**（`@parser`、`@api-tests`、`@fix-1..4`）、
  写公开 brief（拥有什么、不能碰什么、完成标准）贴到看板。
- 每 2–4 个 worker 配一个 `@verifier` 读 diff、跑测试、把问题退回作者；还可加 `@monitor` 在全员
  安静且任务未完成时发帖唤醒。
- **所有沟通都走共享 append-only 消息板**（`@name`/`@group`/`@all`），worker 之间不私聊；
  状态 `Active / Asleep / Killed`，**Asleep 零 token**，被 @mention 才醒；配额耗尽会暂停且不会
  在配额恢复后自动重试，需要有新帖/换模型/被消息唤醒。成员可随时换模型且保留对话。
- **默认共享 workspace**；同时编辑/构建时 coordinator 可给每个 worker 独立 worktree（官方博客
  说法与文档略有出入，以「默认共享、可分配隔离副本」为准）；删除 worker 会删掉它的工作副本，
  所以要先落地（merge）再删。
- Swarm UI：Live Board / Members roster / Graph 时间线回放；CLI `/swarm board`。

**其他**：`/teamwork`（层级团队 + 专属目录 + 四道门控，跨天任务）、`/run-workflow`（Python 脚本
扇出，结构化 schema 校验每个子代理返回，不走共享看板）、Artifacts + Task List + Implementation
Plan（「审阅中间产物」而非盯每一步）。配额是硬约束：每个活跃 agent 各自消耗配额。

**可借鉴**：看板 + `@verifier` 验证角色；idle 零消耗、被 mention 唤醒；共享看板让所有决策可追溯；
「删 worker 前必须先落地改动」；深度硬上限。**注意**：它把任务清单主要当 Artifact（文件/
`tasks.md`），没有 DSH 那种带 revision/CAS 的结构化任务对象——那部分仍要走 DSH 路线。

### 3.4 其余实现（简表）

| 产品 | 子代理 / 协调 | 任务入口与「领取」 | 隔离 | 关键事实 |
|---|---|---|---|---|
| OpenCode | `subagent` 工具派发到子会话，独立干净上下文，始终后台运行，默认 `subagent_depth=2` | 无任务板；父 agent 自主决定派谁 | **无 worktree**，共享 cwd；官方要求只读任务并行、写任务「Disjoint Write Ownership」 | 权限里用 `action: subagent, resource: <id>` 控制允许派发的子代理 |
| Cursor | `/multitask` 异步子代理并行；默认请求**入队** | 无共享任务板 | 本地 **agent:worktree = 1:1**，完成后点 Apply 合并；云端独立 VM | `/best-of-n` 同提示跑多模型；`.cursor/worktrees.json` 配 setup |
| Vibe Kanban | 看板 UI + 外部 agent CLI 适配器（Rust 后端 + SQLite） | **人工拖卡/点 Run 触发** Workspace；MCP 让 agent 反向建卡领任务 | 每 Task Attempt 一个分支 + 独立 git worktree；后台 GC 清理 | Task → 多 Attempt；看板 `Todo/In Progress/Review/Done`；公司 2026-04 关闭，仓库转社区维护 |
| GitHub Copilot coding agent | 平台调度，约 5–7 并发、其余排队（社区实测） | **把 Issue 指派给 Copilot** 即领取 | 每任务一次性 Actions 容器 / 云沙箱，防火墙 | 单仓单分支单 PR；每会话 59 分钟硬上限；只能推 `copilot/` 分支，不能合并 |
| Devin | 主 Devin 当 coordinator，派给**独立 VM** 的 managed Devin，10 个一批 | Slack/Linear/Web/API 派任务 | 每 session 独立 VM（Devbox），结束销毁 | coordinator 可读子会话完整 trajectory、中途发消息、休眠/终止、看 ACU 消耗 |

---

## 4. 横向对比

| 维度 | DSH 官方 Team | dsh-taskboard（社区） | Claude Code Teams | Codex 本地 multi-agent | Antigravity /swarm | Vibe Kanban |
|---|---|---|---|---|---|---|
| 子代理形态 | 进程内 spawn/fork 或外部 CLI，可续 | 复用 DSH subagent | 独立 Claude 实例（teammate） | 进程内 thread，可续 | 独立会话，Idle 保上下文 | 外部 CLI 进程 |
| 任务状态存在哪 | 根 Session 日志 `team/task` 快照 | workspace 级看板 | `~/.claude/tasks/<team>/` 文件 | 无共享任务板（外部 Symphony/Linear） | 共享消息板（append-only） | 服务端 SQLite |
| 认领并发 | CAS `expectedRevision` | 归属校验 + 持有不可抢占 + attempt | 文件锁 + 三条件 | 无 | @mention 分工 | 人工触发 |
| 依赖 | `blockedBy` DAG（无环校验） | 前置待验收/完成才可启动 | `blocks/blockedBy`，自动解锁 | 无 | 靠 coordinator 编排 | 无显式依赖 |
| 唤醒 | 不自动，需 `send_message` | 调度器/人工 | 消息写入邮箱自动送达，忙碌排队 | `followup_task` 才唤醒 | @mention 唤醒，idle 零 token | 人工 Run |
| 工作区隔离 | 不提供（共享 cwd） | 每任务 worktree | 子代理可 worktree，teammate 不隔离 | 不隔离（云端任务才容器隔离） | 默认共享，可分配 worktree | 每 Attempt worktree |
| 合并 | 不提供 | 人工验收后 `--no-ff`，冲突原样报告 | 子代理无变更自动删 worktree，有变更保留 | 父线程汇总 | 先 merge 再删 worker | diff review → PR |
| 完成权 | 模型可 complete；Lead 可 reopen | **done 只属于人** | 队友自行标完成（可能滞后） | 模型声明 | worker 汇报 + verifier | 人审 |
| 上限 | 8 活跃 / 深度 1 / 256 任务 | 同 Team | 建议 3–5 队友 | 并发 4 / 深度 1 / 1800s | 深度 10；无迭代上限 | 无 |

---

## 5. 十二条设计公理（从各家踩过的坑提炼）

1. **任务是持久对象，不是提示词。** 存在会话历史里的 todo（Codex `update_plan`、OpenCode
   `todowrite`）会被压缩冲掉；任务板必须独立持久化、每轮重新注入。
2. **认领是 CAS，不是先读后写。** 必须带 `expectedRevision`；两个 worker 抢同一任务只能一个成功。
3. **认领三条件缺一不可**：`pending`、无 owner、依赖全部完成。只挂在 in-progress 上的 owner
   不自动释放。
4. **执行身份用会话 id，显示名只是标签。** 权限判断（owner/Lead）永远用 id；名称可重复、可改。
5. **投递与唤醒分离，任务变化与唤醒分离。** `send_message` 投递、`followup_task`/唤醒是有意的
   两次决策；任务就绪不启动任何人；`wait_agent` 等收件箱不等任务板。
6. **容量上限直接拒绝，不排队。** 排队会造成父等子、子等名额的死锁，也掩盖成本；深度与并发
   是两条独立上限。
7. **槽位与 owner 必须能回收。** 要么显式 close，要么租约 + 心跳 + attempt 代际；否则像 Codex
   V2 一样槽位泄漏、或像 DSH 一样任务永久卡在别人名下。
8. **writeScopes 是提示，不是锁。** 真正的文件隔离只有 worktree / 容器；锁文件既挡不住 shell，
   又拖慢并行。
9. **合并永远不自动。** 完成 = 提交待验收；由 Lead/人看 diff、跑检查后合并；冲突保留现场、原样
   报告。脏 worktree 不删。
10. **权限只能收窄，不能放大。** 子代理继承父级沙箱/权限快照；角色定义不能授予父会话没有的
    权限；越权请求冒泡到根用户，并标明来源 agent。
11. **状态别拆散。** 一份持久日志 + 运行时派生投影；失败要能区分「阻塞/过期/未授权/持久性未知」；
    不要在 SQLite、内存计数器、rollout 里各存一半。
12. **子代理隔离的是上下文，不是文件系统。** 它的首要收益是防上下文污染/腐化、限制工具与模型、
    并行只读任务；写任务并行前先准备 worktree，且记住成本约 15 倍、活跃 worker 3–5 个起步。

---

## 6. 对 xsgent 的落点方案

### 6.1 现状盘点（代码事实）

| 现有件 | 位置 | 对子 Agent / 看板的可复用与限制 |
|---|---|---|
| 会话 JSONL | `agent/session.py` | 已有 `meta`/`message`/`usage`/`compaction`/`goal`/审批等只追加事件与重放；子会话可复用同一 `SessionStore`，加 `parent_id`/`root_id`/`depth`/`label` 字段；**每个子会话一个文件**，不要共享 |
| 主循环 | `agent/loop.py` | `Agent.run` / `_run_round` 是纯 async，可在 `asyncio` 任务里并发跑多个实例；同一条 assistant 消息里的多个 tool call 目前**串行**执行，要并行需改成 `asyncio.gather` 并保序 |
| 目标机制 | `agent/goal.py`、`loop.py` 外层循环 | 已有「harness 控制的状态 + 每轮注入 + 独立评估器」的模式；任务板可视作「多 agent 共享的目标图」，验收可复用独立评估器思路 |
| 工具注册表 | `agent/tools.py` | 工具 schema 动态生成、`include_escalation` 可控；但 `ToolRegistry.root` 是全局的，`execute()` 的 `context.root` 固定取注册表 root——**每个子代理/每个 worktree 需要独立的注册表副本或给 `execute` 加逐调用 `root`**，只改 `policy.workspace_root` 不够 |
| 沙箱策略 | `agent/sandbox_linux.py` 等 | 逐调用 `SandboxExecutionPolicy(mode, workspace_root, session_id)`；子代理可继承权限快照；Windows ACL 后端对 workspace 根授权，worktree 放在工作区内最省事 |
| 审批 | `agent/approval.py` | `ApprovalService` 绑定单个 Session 且 `begin_turn/end_turn` 是单布尔；并发子代理时每个子会话各自一个 service，共享父级 responders；`ApprovalRequest` 已有 `agent` 字段，可加 `root_session_id`；终端/TUI 应答者要按来源标签排队 |
| 配置/命令 | `config.py`、`cli.py` | 已有子命令、斜杠命令、补全、`/goal` 命令模式可照搬给 `/agent`、`/task`、`xsgent board` |

### 6.2 分四步走（每步都可独立交付、可停）

#### S0 一次性子 Agent（先拿 80% 价值）

> 已实现（2026-12-21）：策略与代码落点见
> [决策 0014](../decisions/0014-subagent-s0.md)。实际形态为 `subagent` 工具
> （`description` / `prompt`）；子会话独立 JSONL（`meta` 带 `parent_id`/`root_id`/
> `depth`/`label`，不继承历史与目标，列表隐藏但可显式恢复）；权限快照只相同不更宽；
> 审批经 `ApprovalService.child` 共享应答者与分发锁并带 `[subagent-N]` 来源；
> 树内共享 `SubagentManager`（默认深度 1、活跃 4 不排队、超时 600 秒）；同轮多个
> `subagent` 调用 `asyncio.gather` 并发且结果保序；父会话记录 `subagent/started`、
> `subagent/completed` 审计并把子用量累计到 `subagent_usage`。后续补充了模型选择
> （[决策 0015](../decisions/0015-subagent-model-selection.md)）：`subagent` 参数可选
> `model`，以及任何会话（含子代理会话）可用 `/model <模型名>` 指定自己的模型。
> 下文是最初的方案描述。

- 新工具 `subagent`：`{description, prompt}`（后续再加 `name`、`background`、`fork`、`model`）。
  在子会话里跑一个 `Agent.run`，只把最终文本回传父会话作为工具结果；子代理的工具集不含
  `subagent`（达到深度上限）或按 `depth` 过滤。
- 新模块 `agent/subagents.py`：`SubagentManager` 负责创建子会话（meta 记 `parent_id`、`root_id`、
  `depth`、`label`）、签发权限快照（**只取父级当前权限的子集，不能更宽**）、共享 LLM 客户端、
  独立 `ApprovalService`（同 responders，请求带来源）、超时（默认 600s）与取消传播。
- 护栏：`max_depth` 默认 1；`max_active_subagents` 默认 4，满了返回 `AGENT_LIMIT_REACHED` 不排队；
  并发仅对同一消息里的多个 `subagent` 调用启用（先 `gather` 读类任务，写类任务仍串行）。
- 记账：子会话自己有 `usage`；父会话追加 `subagent/completed` 事件记录 `child_id`、摘要、子会话
  token 合计，用于 `/session` 汇总，但不把明细塞进父模型上下文。
- 交互：父级输出默认不流式显示子代理过程（或折叠一行 `▸ 子代理 research 运行中…`），完成时只
  打印一行摘要；TUI 设计稿 0002 的状态栏/消息区后续再接。

#### S1 工作区级任务板（单进程先跑通）

- 存储：建议 `~/.xsgent/boards/<workspace-key>/events.jsonl`（`workspace-key` 由 `cwd` 的真实路径
  hash 得到，与 `~/.xsgent/sessions` 风格一致，不污染仓库），每行一条任务快照事件：
  `{"type":"board/task","task":{...}}`；删除写 `status:"deleted"` 墓碑。单进程用 `asyncio.Lock`，
  跨进程再加 OS 文件锁（POSIX `fcntl.flock` / Windows `msvcrt.locking`），锁内「重放投影 → 校验
  revision → 追加一行 → flush+fsync」。备选是 SQLite WAL（`UPDATE ... WHERE revision=?` 天然
  CAS、跨平台），若后面要支持多进程/多用户再换。
- 任务快照字段（对齐 DSH，加两个 xsgent 自己的）：

```json
{
  "id": "task-12",
  "revision": 3,
  "subject": "为 SessionStore 增加子会话 parent_id",
  "description": "……",
  "status": "pending | in_progress | in_review | completed | deleted",
  "owner": null,
  "owner_name": null,
  "attempt": 0,
  "claimed_at": null,
  "lease_expires_at": null,
  "blocked_by": ["task-11"],
  "write_scopes": ["src/xsgent/agent/session.py"],
  "worktree": null,
  "created_by": "user | lead",
  "created_at": "…",
  "updated_at": "…"
}
```

- 工具 4 个（控制 token 成本）：`task_create`、`task_list`（按状态/owner/就绪过滤）、`task_get`、
  `task_update`（`action: claim|complete|release|reopen|reassign|edit|delete` + `expected_revision`）。
  认领规则与错误码照 DSH：`TASK_BLOCKED`、`TASK_STALE_REVISION`、`TASK_NOT_OWNER`、`TASK_LIMIT`。
- 改进 DSH 的两点：`claim` 返回 `attempt` 自增号，`complete/release` 必须带当前 attempt（防旧
  worker 覆盖）；`lease_expires_at` 由运行时续期，进程退出后 `xsgent board reclaim` 或启动时清理
  过期 owner（不靠模型自觉）。
- 人入口：`xsgent board`（列表/看板表格）、`xsgent board add|claim|done|reopen|reclaim`、聊天内
  `/task` 快捷查看。`in_review` 与 `done` 只在人操作下到达；模型 `complete` 只能进 `in_review`。

#### S2 常驻 worker：把「领取 → 执行」闭环

- 可续子代理：`worker` 是一个持久子会话，循环：
  `task_list(ready) → task_claim → 干活 → task_complete(attempt)`；一轮结束后运行时问「还有就绪
  任务吗」——有则由 **host 的 worker 循环**自动注入下一条「领取下一个就绪任务」提示（等价
  `followup_task`），没有则进入 wait 状态（零 token 等 inbox/board 事件）。
- **任务就绪本身不注入消息**（DSH 纪律）；是否自动派发由 host 配置 `auto_dispatch` 决定：开启时
  由调度器在「worker 空闲且存在就绪任务」时唤醒它；关闭时只能由 Lead 或用户 `send_message`。
- 通信工具：`send_message`（投递不唤醒）、`followup_task`（投递并唤醒）、`list_agents`、
  `wait_agent`（等自己的 inbox）、`interrupt_agent`（停当前轮）。inbox 事件写子会话 JSONL 或
  独立 `inbox.jsonl`，重放可恢复。
- 验收：worker 提交 `in_review`，Lead 或人看 diff / 跑检查 / 必要时派独立 `verifier` 子代理；
  通过才 `completed`。这直接复用 `/goal` 已有的独立评估器调用模式。

#### S3 worktree 隔离与合并

- `agent/worktree.py`：`create(repo_root, task_id, slug)` → `<repo>/.xsgent/worktrees/<task-id>`
  + 分支 `xsgent/task-<id>-<slug>`（记录 `base_sha`）；`merge` 用 `git merge --no-ff`，主区脏或
  冲突原样报回不自动解；`discard` 仅对干净 worktree 自动执行，脏的保留并要求显式确认。
- 在 `claim` 或派发时把任务的 `worktree` 绑定到子会话：子会话 `cwd`、工具注册表 `root`、沙箱
  `workspace_root` 三处一起切到 worktree 路径。**必须改 `ToolRegistry.execute` 支持逐调用 root
  或为子会话复制注册表**；worktree 放在仓库内，现有 Windows ACL 沙箱的 workspace 授权才能覆盖。
- 只读调研/审查类任务不建 worktree，继续共享目录；写任务默认一个就绪任务一个 worktree。
  `write_scopes` 仅用于在 claim 时警告重叠，不做锁。

### 6.3 需要拍板的设计选择

| 选择 | 选项 | 建议 |
|---|---|---|
| 子代理形态 | 一次性 / 可续 | 先一次性（S0），S2 再做可续 worker |
| 并发模型 | 进程内 asyncio / 独立进程 | 进程内 asyncio；仅外部 CLI 或需要独立环境时才子进程 |
| 任务板存储 | 会话日志 / 工作区 JSONL+锁 / SQLite | 工作区 JSONL+锁（与现有事件溯源风格一致）；规模上来再换 SQLite |
| 看板列 | 四态 / 加 `in_review` | 加 `in_review`，`done` 只归人 |
| 唤醒 | 模型 `send_message` / host 调度器 | S2 起由 host worker 循环自动取下一项，但任务就绪本身不发消息 |
| 隔离 | 共享目录 / 每任务 worktree | 写任务用 worktree，读任务共享 |
| 上下文 | clean / fork | 默认 clean；`fork` 留作后续可选项 |

### 6.4 测试与验收（建议新增 `tests/test_subagent.py`、`tests/test_board.py`、`tests/test_worktree.py`）

- 子代理：并发上限拒绝（`AGENT_LIMIT_REACHED`）、深度上限拒绝、子代理不能更宽权限、越权审批冒泡
  带来源且拒绝后工具未执行、取消传播、子会话 token 计入父汇总、子会话独立 JSONL 可回放。
- 任务板：两个协程并发 claim 同一任务恰一个成功；过期 revision 报错；有 blocker 不可 claim；
  完成解锁下游；DAG 环/未知 id 被拒；跨进程文件锁（可选）；崩溃后重放恢复；attempt 过期完成被拒；
  租约过期回收；模型不能 `done` 只能 `in_review`。
- worktree：子会话只能写 worktree；脏主区/冲突不自动合并；干净 worktree 自动删、脏的保留；
  合并后任务与分支状态正确。

### 6.5 xsgent 特有风险

- `ToolRegistry.root` 全局 + `ToolContext.root` 固定：worktree 隔离必须动这里，否则子代理仍在
  主目录读写。
- 并发子代理共享一个渲染器/审批应答者：流式文本、`click.confirm`、TUI 弹窗都会互相抢输出；
  需要来源标签与串行化，或先默认静默子代理过程。
- `ApprovalService.begin_turn` 是单布尔：并发时不能共用一个实例；每子会话一个实例、共用
  responders。
- 上下文压缩：任务板与子代理角色说明必须每轮从持久层注入系统提示（复用 `goal_prompt_note`
  的模式），不能依赖历史里的工具输出。
- Windows：文件锁 API 与 POSIX 不同；git worktree 路径含空格/长路径；ACL 沙箱只授权 workspace
  根，worktree 必须留在根内。

---

## 7. 来源

**DSH**
- `deepseek-ai/deepseek-harness`：`packages/subagent/subagent/README.zh.md`、
  `packages/subagent/tool-subagent-control/README.zh.md`、
  `packages/team/agent-team/README.zh.md`、`packages/team/tool-agent-team/README.zh.md`、
  `docs/subsystems/{subagent,agent-team}.zh.md`（2026-12-21 访问）
- 社区插件：`https://dshpluginhub.ai/en/plugins/dsh-taskboard`、`@paradoxsch/dsh-worktree`、
  `dsh-orchestrator`、`dsh-worktree`、`dsh-agent-teams`（第三方生态，schema 仍可能变）

**Claude Code**
- <https://code.claude.com/docs/zh-CN/sub-agents>、`/agent-teams`、`/agent-view`、`/worktrees`、
  `/workflows`、`/agent-teams`（官方文档，2026-12-21）
- TaskCreate/TaskGet/TaskList/TaskUpdate 变更记录（社区逆向 bundle：`claude-code-analysis` 等）
- Anthropic Engineering：How we built our multi-agent research system（15x token 数据）

**Codex**
- <https://developers.openai.com/codex/subagents>、
  <https://developers.openai.com/codex/agent-configuration/subagents>、
  <https://developers.openai.com/codex/concepts/subagents>（官方文档）
- DeepWiki 源码拆解：Thread Management and Multi-Agent、AgentMessageBoard、AgentGraphStore
- GitHub issue `openai/codex#36211`（V2 缺 `close_agent`，槽位泄漏）
- `openai/symphony` SPEC.md 与发布说明（外部 issue tracker 编排）

**Antigravity**
- <https://antigravity.google/docs/subagents>、`/docs/swarm`、
  `/docs/learn/choosing-an-agent-pattern/`、`/docs/artifacts/`、
  `/blog/gemini-4-carbon-in-google-antigravity/`、`/blog/introducing-google-antigravity-2`

**其他**
- <https://opencode.ai/docs/agents/>（subagent 模式、权限、共享目录约束）
- <https://cursor.com/changelog>（`/multitask`、worktrees、`/best-of-n`）、Cursor 并行 agent 文档
- <https://github.com/BloopAI/vibe-kanban>（Task → Attempt → worktree、看板 MCP、sunset 公告）
- GitHub Docs：About Copilot coding agent（Issue 指派、隔离环境、单仓单 PR、限制）
- Cognition：Devin can now Manage Devins（2026-03-19，每 session 独立 VM）

> 说明：DSH 与 Codex 的多 Agent 工具面在 2026 年迭代很快，工具名、默认上限、状态集合在不同
> 小版本间有出入（V1/V2、4 态/6 态、默认深度 1 或 3）。实现前请以当时仓库源码与工具 schema 为准；
> 标注「社区」「逆向」的部分来自第三方拆解，非官方文档。
