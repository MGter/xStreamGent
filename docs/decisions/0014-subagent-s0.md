# 0014 一次性子代理（S0）实现决策

> **历史决策**：后续实现已由 [0017 统一 Branch Engine](../designs/0017-unified-branch-engine.md) 接管，早期 S0–S3 状态非当前实现；见[当前状态](../current-status.md)。

日期：2026-12-21
状态：已实现（S0）；后续 S1 任务板、S2 常驻 worker、S3 worktree 未做
调研与方案见 [docs/research/subagents-and-task-board.md](../research/subagents-and-task-board.md)。

## 1. 范围

只做「一次性子代理」：父会话调用 `subagent` 工具，派生一个全新上下文的子会话跑
完整的一轮 Agent 循环，只把最终文本作为工具结果回传父会话。**不做**任务板、可续子
会话、后台子代理、fork 父历史、worktree 隔离与合并（这些是调研报告里的 S1–S3）。

目标是先把「上下文隔离 + 权限不放大 + 审批冒泡 + 容量/深度上限 + 用量可审计」这条
最小闭环跑通，而不是先堆看板。

## 2. 决策

### 2.1 工具形态：模型可见工具 `subagent`，由 Agent 循环拦截执行

- 参数只有两个（对齐调研中的 S0）：`description`（3–5 词说明，≤200 字符）、`prompt`
  （完整自包含指令，≤32000 字符；两者都做去空白与空值校验）。
- 不注册进 `ToolRegistry`：`_execute_tool` 在参数解析与沙箱策略前拦截
  `SUBAGENT_TOOL_NAME`，转给 `_run_subagent`。原因是子代理需要 Agent 自身的 `llm`、
  `approval`、容量池和回调，而 ToolRegistry 的 handler 只拿得到参数与 `ToolContext`；
  注册进全局注册表还会让所有会话/子会话无条件看到它。
- 工具 Schema 在 `_run_round` 里按 `session.depth < max_subagent_depth` 动态追加；
  达到深度上限的子会话既看不到该工具，硬调用也会被 `SUBAGENT_DEPTH_EXCEEDED` 拒绝
  （安全边界不依赖「模型不会调用未公布的工具」）。
- 可委派时系统提示词追加 `SUBAGENT_SYSTEM_NOTE`（全新上下文、只回传最终回答、不能
  问用户、权限不会更宽），每轮由 `build_system_prompt` 重新生成，不依赖历史消息。

### 2.2 子会话：独立 JSONL，元信息可重放

- 新增 `Session` 字段：`parent_id` / `root_id` / `depth` / `label` / `subagent_usage`。
  子会话由 `create_child_session(parent, label=...)` 创建：
  - 父有 `SessionStore` 时调用 `store.create(..., parent_id, root_id, depth, label)`，
    `meta` 额外写这 4 个字段（根会话的 meta 保持原样）；
  - 父没有 store（纯内存测试）时直接构造内存子会话，id 为 `<父id>-sub-<6hex>`；
  - `depth = parent.depth + 1`，`root_id = parent.root_id or parent.id`。
- **不继承对话历史与 `/goal`**：子会话 `messages` 为空，父的目标不会让子代理自动续跑。
- `list_sessions()` 过滤掉 `parent_id` 不为 None 的子会话，`latest()` 因此不会把子会话
  当成 `-c` 的恢复目标；`store.load(<子会话 id>)` 仍可显式恢复/查看。
- `meta` 重放校验 `parent_id`/`root_id` 必须匹配会话 id 字符集、`depth >= 1`、`label`
  非空字符串；非法时抛 `SessionError`。`subagent/completed` 事件里的 `usage` 若格式
  非法也抛 `SessionError`。

### 2.3 权限只继承快照，不更宽

- `create_child_session` 创建后调用 `child.set_permission_state(parent.permission)` 与
  `child.set_names(...)`：子会话把父级当前 `sandbox`/`approval` 状态与名称写入自己的
  事件日志（非默认状态才写事件），重放后与内存一致。
- 子代理构造 `Agent` 时不接收更宽的权限参数；子级内的升权仍走 `_execute_tool` 成对
  参数 + 审批，只有 `allowed-once` 才对当前那次调用生效，不会写回子会话权限快照。
- 子代理复用父级的 `ToolRegistry`（同一个工作目录与沙箱 provider）；S0 不做文件隔离，
  这一点与 DSH 官方「共享 cwd」一致，隔离留到 S3 worktree。

### 2.4 审批冒泡：共用应答者与分发锁，带来源标签

- `ApprovalService.child(session)` 返回绑定子会话的新服务：有自己的 `_turn_open` 回合
  窗口，但共用父服务的 `_responders` 与一把 `asyncio.Lock`（`_dispatch_lock`）。
- `request()` 在分发应答者时持有该锁，保证并发子代理同时申请审批时一次只弹一个提示；
  锁等待期间被取消仍按原逻辑写 `cancelled` 审计并传播取消。
- `Agent` 新增 `agent_label`（根为 `main`，子为 `subagent-N`），升权请求
  `create_request(..., agent=self._agent_label)` 写入来源。
- `terminal_responder` 对非 `main` 的请求在提示前加 `[subagent-N] `；审批审计事件
  （`approval/asked` / `approval/decided`）写入子会话日志，父会话只留 `subagent/*` 事件。

### 2.5 容量池与深度：树内共享，满了拒绝不排队

- 新增 `SubagentManager`（`agent/subagent.py`）：`max_depth`（默认 1）、`max_active`
  （默认 4）、`timeout_seconds`（默认 600），以及树内标签序号。
- 同一棵委派树共享一个实例：根 `Agent` 默认新建，子 `Agent` 通过 `subagent_manager`
  传入父实例，因此并发与标签计数跨层生效。
- `try_acquire()` 同步检查并自增，满了返回 False，父收到的工具结果是
  `错误：AGENT_LIMIT_REACHED：...不排队`；名额在 `finally` 释放（`release()` 防御性
  检查不能重复释放）。
- 深度检查用 `session.depth < max_depth`，错误码 `SUBAGENT_DEPTH_EXCEEDED`。
- 标签在成功占槽后才分配（`subagent-1`、`subagent-2`…），失败/被拒的调用不占序号。

### 2.6 同轮并发与取消

- 同一条 assistant 消息里的工具调用**全部**是 `subagent` 且多于一个时，用
  `asyncio.gather` 并发执行，结果仍按原 `tool_calls` 顺序写回 `role=tool` 消息；
  只要混有其他工具就保持原串行顺序（避免改变文件/审批语义）。
- 父任务被取消时 `CancelledError` 从 gather 传播到子任务，子 `Agent.run` 的 `finally`
  收尾，`_run_subagent` 的 `finally` 记录 `status="cancelled"` 并释放名额后继续抛出。
- 超时用 `asyncio.timeout(timeout_seconds)`；到期后取消子任务并转成 `status="timeout"`，
  父收到 `SUBAGENT_TIMEOUT`。

### 2.7 持久化事件与错误码

- 父会话追加两类审计事件（不进模型上下文）：
  - `subagent/started`：`child_id` / `label` / `description` / `at`
  - `subagent/completed`：`child_id` / `label` / `description` / `status`（`completed` /
    `failed` / `timeout` / `cancelled`）/ `usage{prompt_tokens, completion_tokens,
    total_tokens}` / 可选 `summary`（回答前 200 字符）/ 可选 `error` / `at`
- 子代理返回给父级的错误文本带稳定错误码：`SUBAGENT_SESSION_ERROR`（创建子会话失败）、
  `SUBAGENT_TIMEOUT`、`SUBAGENT_FAILED`；成功时最终回答经 `truncate_output`
  （20000 字符上限）。
- 子代理完成路径写 `subagent/completed` 失败会照常上抛；取消/超时路径上记录失败会被
  忽略，避免掩盖原始取消。

### 2.8 用量与展示

- 子会话照常通过 `record_usage` 记录自己的 `usage`；父会话**不把**子用量混进自己的
  `usage`（避免与模型调用轮次口径混淆），而是累计到 `subagent_usage`（完成事件重放时
  同样累加）。
- `/session` 在 `subagent_usage` 非零时多打印一行「子代理累计：输入/输出/合计」。
- 子代理不向父级流式输出文本/工具调用/用量；父级只看到开始/完成/失败/超时提示
  （`on_notice`），子级自己的 `notice` 加 `[label] ` 前缀转发。这是 S0 的默认取舍：
  可观测性优先给「开始/结束摘要」，避免子代理输出冲乱父对话渲染；TUI 折叠展示留待
  前端设计。

### 2.9 配置

| 配置项 | 环境变量 | 配置文件键 | 默认值 |
|---|---|---|---|
| 子代理最大嵌套深度 | `XSGENT_MAX_SUBAGENT_DEPTH` | `max_subagent_depth` | `1` |
| 同时活跃的子代理上限 | `XSGENT_MAX_ACTIVE_SUBAGENTS` | `max_active_subagents` | `4` |
| 单次子代理超时（秒） | `XSGENT_SUBAGENT_TIMEOUT_SECONDS` | `subagent_timeout_seconds` | `600` |

三项均复用 `_pick_int`（要求正整数）；`cli._run_agent_turn` 把配置传给根 `Agent`。

## 3. 涉及文件

- 新增：`src/xsgent/agent/subagent.py`、`tests/test_subagent.py`
- 修改：`src/xsgent/agent/loop.py`、`session.py`、`approval.py`、`prompt.py`、
  `src/xsgent/config.py`、`src/xsgent/cli.py`、`tests/test_agent.py`
- 文档：本文件、`docs/research/subagents-and-task-board.md`、`docs/requirements.md`、
  `README.md`

## 4. 验证

- `uv run pytest`：276 passed / 8 skipped（Windows，含新增 `tests/test_subagent.py` 15 项）
- `tests/test_subagent.py` 覆盖：子会话持久化与只回传最终答案、父/子请求工具面与提示词、
  子会话元信息重放与会话列表过滤、深度上限拒绝、同轮并发与活跃上限拒绝、并发重叠证明、
  审批冒泡与来源标签、审批分发锁串行、超时取消并释放名额、失败错误码、非法参数、
  父任务取消传播与 `cancelled` 记录、manager 参数校验、非法 meta/用量事件、
  配置默认值/环境变量/文件/非法值、`xsgent run` 端到端。
- `tests/test_agent.py` 的工具数量断言从 3 更新为 3 个内置工具 + `subagent`。
- `uv run ruff check .`、`uv run pyright`：0 错误。

## 5. 已知限制与后续

- 子代理与父共享工作目录，写入可能互相覆盖；S3 接 `agent/worktree.py` 时需给
  `ToolRegistry.execute` 增加逐调用 root（或按子会话复制注册表），只改
  `SandboxExecutionPolicy.workspace_root` 不够。
- `SubagentManager` 的活跃计数假定单事件循环；若未来多线程/多进程并发运行同一棵树，
  需要线程锁或独立存储（S1 任务板的 CAS 会一起处理）。
- 子会话文件与普通会话放在同一目录，只靠 `meta.parent_id` 区分；`/sessions` 列表
  不展示它们，显式 `xsgent resume <子会话 id>` 仍可加载。
- 没有后台子代理、可续消息、任务板、`in_review`/验收与 worktree 合并；按调研报告
  S1→S3 逐步做。
