# 0012 一等 Worktree 管理与子 Agent 控制面设计

- **日期**：2026-12-24
- **状态**：已实施（2026-12-24，提交 `ed9180a`；Phase 1–3 落地 `WorktreeStore`、`SessionIpcServer` 与 CLI 控制面；后续 [设计稿 0017](0017-unified-branch-engine.md) 复用本稿的 `worktrees.py` 与 `ipc.py`，并将原 `subagent.py` / `runtime.py` / `board.py` / `swarm.py` 统一收编至 `src/xsgent/agent/branch/`）
- **定位**：不引入外部 CLI agent（Codex / Claude Code 等）调度，聚焦将 Orca 式「一等 Git worktree + 结构化可编程控制面」理念内化到 `xsgent` 自己的子代理与蜂群编排中。
- **关联**：
  - 调研基线：[subagents-and-task-board.md](../research/subagents-and-task-board.md)（四平面模型：协调面 / 执行面 / 工作区面 / 门控面）
  - 决策记录：[0014-subagent-s0.md](../decisions/0014-subagent-s0.md)、[0015-subagent-model-selection.md](../decisions/0015-subagent-model-selection.md)
  - 现行源码：`src/xsgent/agent/worktrees.py`、`src/xsgent/agent/ipc.py`、`src/xsgent/agent/git_state.py`、`src/xsgent/agent/branch/`、`src/xsgent/agent/loop.py`、`src/xsgent/cli.py`、`tests/test_worktrees.py`、`tests/test_agent_runtime.py`（原 `subagent.py` / `runtime.py` / `board.py` / `swarm.py` 已由 [0017](0017-unified-branch-engine.md) 收编）

---

## 1. 背景与现状短板

`xsgent` 目前已具备 `git_state.py` worktree 基础操作、一次性 `subagent` 和 `/swarm` 任务板，但它们仍停留在「进程内隐式实现」阶段：

1. **Worktree 没有一等生命周期**：只有 `create_worktree / finish_worktree / remove_worktree`，缺少 `list / status / diff / apply / prune` 与持久化登记表。
2. **模型被迫手拼 git 命令**：`loop.py` 的 `_close_worktree` 只把 `git diff / git apply --3way / git worktree remove` 当作提示文本回传，既增加 token 与出错率，也容易残留孤儿树。
3. **`/swarm` 的 worktree 粒度过粗**：当前在 `swarm.py` 中按 **worker** 建树（`swarm-{name}`），同一常驻 worker 连续完成多个任务会混在一条分支里，无法按任务独立审阅、退回、丢弃或合并。
4. **合并缺乏预检与保护**：`swarm_merge` 直接执行 `git apply --3way`，合并前不自动拍 checkpoint，也不预先检测与主工作区或兄弟树的文件重叠。
5. **远程工作区静默降级**：`loop.py` 和 `swarm.py` 遇到 `remote is not None` 时会静默把 `worktree` 改成 `none`，在并行写入场景下极易造成静默互踩。
6. **子代理缺乏可寻址控制原语**：一次性 `subagent` 只能阻塞等待最终文本，不能异步拉起、查增量日志、对 `idle` 子代理追问或单独中断；`TaskBoard` 和 `SwarmRuntime` 仅活在单进程内存里，CLI/脚本无法离线查看状态。

---

## 2. 北极星理念：一切以 AI 方便为主，确定性计算全归 Harness

本设计的每一处接口、默认值、返回值和错误码都围绕两条核心原则：
- **AI-First**：让 AI 用最少的思考步骤、最少的 token、最低的出错率完成并行编排。
- **能算出来就绝不让 AI 猜**：凡是脚本或命令能确定性算出/查出的事实，Harness 自己算完直接把结论交给 AI。AI 只负责**决策、拆解、实现、解语义冲突**，不负责充当人肉 `git status`、人肉依赖解析器或人肉日志 grep。

1. **Harness 确定性代劳（能算必算，不靠模型推理）**
   - 把“查状态、算重叠、判越界、检冲突、核依赖、做对账、提摘要、判空树、跑验收命令”全部下沉到确定性代码；模型只接收算好的结构化事实和结论。
2. **零手工拼接、零仪式感**
   - 凡是系统能代劳的机械步骤（建树、提交快照、生成 diff 摘要、冲突预检、合前 checkpoint、清理空树），都收进结构化工具，**不再要求模型手拼 shell/git 命令**。
   - 简单任务仍保持零额外开销：`subagent(...)` 默认 `wait=True`、`keep_alive=False`，单次委派一步完成。
3. **正交小工具，参数扁平直观**
   - 每个工具只做一件事，不用超级万能的 `action` 枚举工具来逼模型记不同 action 的互斥参数组合。
   - 必填参数降到最少；默认行为就是 80% 场景下的最优解。
4. **高信息密度、天然控 Token**
   - `list / status / logs / diff` 默认返回**紧凑摘要**（短 ID、状态、关键统计、受限截断），支持 `since` 游标与 `max_bytes` 展开，绝不一次把整份历史对话或巨型 patch 灌进父上下文。
   - 重要返回值附带简短的 `next_action`（如合并前提醒存在重叠文件、退回时提醒直接 `agent_send` 追问），减少模型“接下来怎么办”的无效往返。
5. **失败可自愈、绝不静默坑 AI**
   - 所有错误均带**稳定错误码 + 一句话原因 + 可执行恢复建议**（如 `WORKTREE_CONFLICT` 附冲突文件清单；`AGENT_LIMIT_REACHED` 附当前活跃句柄；`WORKTREE_UNSUPPORTED_REMOTE` 显式报错而非静默降级）。
6. **可读短 ID，防抄错省 Token**
   - 工作树用短 ID（如 `wt-task-3` 或 `wt-parser-1`），子代理用短标签（如 `sub-1` / `parser-2`），工具同时接受唯一短 `label`、`task_id` 或完整 `child_id` 由 Harness 自动解析；若存在歧义，直接返回候选列表。
7. **防呆护栏内建，不靠提示词祈祷**
   - 合并前自动给主工作区拍 checkpoint；冲突预检失败绝不脏主工作区；无改动树自动回收；`agent_send` 明确区分“投递”与“唤醒”防死循环空烧 token；活跃并发槽位与 `idle` 句柄分离防死锁。
8. **工具 / CLI / UI 三端同源**
   - 模型工具、`xsgent worktree/agent --json` CLI、TUI/Web 面板读写同一套存储和服务层，状态永远一致，人在终端看到的和 AI 看到的是同一份事实。

### 2.1 职责切分表：Harness 算什么 vs AI 决定什么

| 场景 | Harness 直接算出/执行（确定性，不让 AI 猜） | 留给 AI 判断（语义/决策） |
|---|---|---|
| 改动与范围 | `changed_files`、`diff_stat`、`lines_added/deleted`、`has_changes`、对比 `write_scopes` 得出 `out_of_scope_files` | 越界修改是否合理、是否要退回重改 |
| 重叠与合并 | `dirty_overlaps`（与主工作区）、`sibling_overlaps`（与兄弟树）、`git apply --check --3way` 的 `applicable` 与 `conflicts` | 冲突怎么合并、合并先后顺序取舍 |
| 依赖与死锁 | `ready_tasks`、`stuck_tasks`（依赖已取消）、全员休眠死锁、`running_count` / `free_slots` | 取消/重开哪个任务、是否加人 |
| 工作树健康 | `git worktree list --porcelain` 对账出 `broken` / `orphan` / `no_changes` | 是否 `force` 删除有改动的树 |
| 子代理进展 | `agent_logs` 确定性提取工具名、退出码、报错行、改动文件、最后阶段与 token | 子代理思路是否跑偏、是否 `send` 纠偏或 `stop` |
| 验收与测试 | 若任务/调用声明了验证命令（如 `pytest ...`），直接记录退出码与失败尾部 | 逻辑是否完整、边界条件是否覆盖 |
| ID 与别名 | 自动把短 ID / `label` / `task_id` / `child_id` 解析为唯一记录，歧义时给出候选 | 选择要操作的目标任务或句柄 |

---

## 3. 总体架构（复用四平面，不建重型 Daemon）

```text
┌────────────────────────────────────────────────────────────────┐
│ 接口层（同源三端，均调用下面同一套服务）                           │
│  • 模型工具：正交小工具（subagent / agent_* / worktree_*）        │
│  • CLI：xsgent worktree ... --json / xsgent agent ... --json   │
│  • TUI / Web：子代理面板、看板、Diff 审阅、一键 Apply/Discard     │
└────────────────────────────────────────────────────────────────┘
               │                          │
               ▼                          ▼
┌──────────────────────────────┐  ┌──────────────────────────────┐
│ 工作区面 WorktreeStore        │  │ 执行面 SubagentRuntime        │
│ src/xsgent/agent/worktrees.py│  │ (演进 subagent.py + loop.py) │
│ • 按任务/隔离单元建树          │  │ • 统一句柄、状态机、inbox      │
│ • 单树 JSON 元文件（原子写）   │  │ • running 槽位与 idle 分离     │
│ • 预检 / checkpoint / apply  │  │ • 离线快照 + 可选会话 IPC sock │
│ • 对账与 prune               │  │                              │
└──────────────────────────────┘  └──────────────────────────────┘
               ▲                          ▲
               └──────────┬───────────────┘
                          │
┌────────────────────────────────────────────────────────────────┐
│ 协调面 TaskBoard（保留现有强项）                                 │
│ • revision/attempt CAS、blocked_by DAG、fact_key 去重事实       │
│ • 新增 task.worktree_id / task.isolation，按任务绑定工作树       │
└────────────────────────────────────────────────────────────────┘
```

**跨进程取舍（保持轻量，不上常驻 daemon）：**
- **离线/事后能力**（`xsgent worktree *`、`xsgent agent list|status|logs`）：直接读写文件系统（`.xsgent/worktrees/*.json` 与子会话快照/JSONL），主进程退出后仍可随时查状态、看 diff、apply、prune。
- **在线操控能力**（外部终端的 `xsgent agent send|wait|stop`）：Phase 3 在活跃会话下可选挂轻量本地 IPC——POSIX 用 Unix Domain Socket（`.xsgent/run/<session_id>.sock`），Windows 用命名管道（`\\.\pipe\xsgent-...`，管道名与 authkey 写入 `.xsgent/run/<session_id>.pipe`）；宿主未运行时返回 `HOST_NOT_RUNNING`（并提示离线可用的命令）。

---

## 4. 设计 1：一等 Git Worktree 管理（按任务建树）

### 4.1 存放位置与元数据模型

- 工作树目录：`<repo_root>/.xsgent/worktrees/<id>/`（继续复用 `_ensure_excluded(repo, "/.xsgent/")`，不污染用户 `.gitignore`）。
- 元数据文件：`<repo_root>/.xsgent/worktrees/<id>.json`（**单树一文件 + 临时文件 `os.replace` 原子写**，彻底规避并发写共享 `index.json` 的竞态）。
- `WorktreeRecord` 字段：

```json
{
  "id": "wt-task-3",
  "repo_root": "/path/to/repo",
  "path": "/path/to/repo/.xsgent/worktrees/wt-task-3",
  "branch": "xsgent/wt-task-3",
  "base_commit": "a1b2c3d4...",
  "base_source": "snapshot",
  "head_commit": "e5f6a7b8...",
  "owner": {
    "session_id": "20261224-...",
    "child_id": "child-...",
    "task_id": "task-3",
    "label": "parser-1"
  },
  "write_scopes": ["src/xsgent/parser/"],
  "state": "committed",
  "changed_files": ["src/xsgent/parser/ast.py"],
  "out_of_scope_files": [],
  "diff_stat": "1 file changed, 42 insertions(+)",
  "lines_added": 42,
  "lines_deleted": 0,
  "applied_checkpoint": null,
  "created_at": "2026-12-24T10:00:00+08:00",
  "updated_at": "2026-12-24T10:02:15+08:00",
  "last_error": null
}
```

### 4.2 状态机

```text
creating ──► active ──(finish: 无改动)──► discarded（自动删除目录与分支）
                │
                └──(finish: 有改动)──► committed ──► merging ──► merged（可选自动清理）
                                                        │
                                                        └──► conflict（主工作区无损，保留树）
（任何状态经对账发现磁盘目录或分支失联 ──► broken）
```

### 4.3 核心操作语义

1. **`create(label, base_source="snapshot", task_id=None, child_id=None, write_scopes=None)`**
   - `remote is not None` 时直接抛 `WORKTREE_UNSUPPORTED_REMOTE`（不再静默降级）。
   - `base_source="snapshot"`（默认）复用 `git_state.snapshot` 保留主工作区当前未提交改动；`"HEAD"` 仅基于当前 `HEAD`。
   - 继续执行 `.worktreeinclude` 复制被忽略的必要文件（如 `.env`）。
   - 先落盘 `creating`，`git worktree add` 完成后原子更新为 `active`；失败则回滚清理并标 `broken` 或删除。
2. **`finish(wt_id, message)`**
   - 在树内执行 `git add -A`；若有变动则 `commit` 到 `xsgent/<id>`，由 Harness 直接算出并写入 `head_commit`、`changed_files`、`lines_added/deleted`、`diff_stat` 以及与 `write_scopes` 比对得到的 **`out_of_scope_files`**，状态置 `committed`。
   - 若无改动，直接回收目录与分支，状态置 `discarded`（`last_error="no_changes"`）。
   - 若树处于 `committed` 后被 `followup` 继续修改，再次进入 `active` → `finish` 追加提交，起点 `base_commit` 保持不变。
3. **`status(wt_id)` / `list()`**
   - 返回当前状态、`changed_files`、`out_of_scope_files`、`diff_stat`，并由 Harness 确定性计算三类检查结果：
     - 与主工作区当前未提交改动文件的重叠（`dirty_overlaps`）；
     - 与其他 `committed` 兄弟树 `changed_files` 的重叠（`sibling_overlaps`）；
     - 面向 `committed` 树的预检标志 `applicable`（无需 AI 先猜能否合入）。
4. **`diff(wt_id, stat_only=False, max_bytes=12000)`**
   - 基于 `base_commit..branch`（若仍在 `active` 则包含未提交改动）输出紧凑 diff，超长截断并标明 `truncated=true` 与查看完整命令/参数。
5. **`apply(wt_id, check_only=False, cleanup=False)`**
   - **Step 1**：检查状态必须为 `committed` 或 `conflict`（若仍是 `active` 先拒绝或提示先 `finish`）。
   - **Step 2**：生成 `git diff --binary base_commit branch`，先跑 `git apply --check --3way`。
   - **Step 3**：若 `check_only=True`，直接返回 `{applicable, stat, changed_files, conflicts, diff_preview}`。
   - **Step 4**：真正应用前，**自动调用 `create_checkpoint` 给主工作区拍快照**，记录 `applied_checkpoint`。
   - **Step 5**：执行 `git apply --3way --whitespace=nowarn`；成功则置 `merged`（`cleanup=True` 时同时移除目录和分支）；失败则不遗留脏状态、置 `conflict`，返回冲突文件与建议（如用 `agent_send` 让原作者基于主工作区修改重试，或人工处理）。
6. **`rm(wt_id, force=False, keep_branch=False)`**
   - `committed` / `conflict` 且未传 `force=True` 时拒绝误删（防止丢改动），返回 `WORKTREE_HAS_CHANGES`。
7. **`prune(dry_run=False)`**
   - 将 `git worktree list --porcelain` 与 `.xsgent/worktrees/*.json` 对账：清理 `discarded` / `merged` 残留、`broken` 记录、以及无关联活跃任务且无改动的孤儿树。

### 4.4 `/swarm` 按任务建树（核心变更）

在 `BoardTask`（`src/xsgent/agent/board.py`）中新增两个字段：
- `isolation: Literal["none", "worktree"] | None = None`（任务级隔离偏好；省略时由协调者或专家默认值决定）
- `worktree_id: str | None = None`（任务绑定的唯一工作树 ID）

流转规则：
1. **领取时建树/复用**：
   - worker `claim` 一个需要 `worktree` 的任务时：若 `task.worktree_id` 为空，宿主调用 `WorktreeStore.create(label=f"wt-{task.id}", task_id=task.id, write_scopes=task.write_scopes)` 并写回 `task.worktree_id`；若已有（例如任务被 `verifier` 退回重做，或前一个 worker 失败释放），**直接复用同一棵 `worktree_id`**，保留先前进展与上下文基础。
   - worker 执行该任务时的工具注册表根目录切换到 `subpath_in_worktree(wt, repo_root)`；任务完成后宿主立即 `finish` 提交该任务改动并切回，**worker 自身不长期持有某棵树**。
2. **验收员直接查任务树（事实前置）**：
   - `verifier` 领取 `in_review` 任务时，Harness 直接计算并注入该任务的 `worktree_id`、`branch`、`changed_files`、`out_of_scope_files`、`diff_stat`、`dirty_overlaps` 以及（若任务定义了确定性验证命令）最新验证命令的退出码与输出尾部，不让验收员自己重复摸排。
3. **合并按任务操作**：
   - `worktree_apply`（或兼容别名 `swarm_merge`）支持按 `task_id` 或 `worktree_id` 应用（不再只认 `worker` 名）。
   - 多任务依次合并时，协调者可按依赖拓扑顺序逐一 `check_only` → `apply`；若两个任务改动文件重叠，预检会提前给出精确提示。
4. **只读任务零开销**：
   - 只读任务 / `explorer` / `verifier` 默认 `isolation="none"`，不建空树。

---

## 5. 设计 2：子 Agent 控制面与句柄化（Runtime Plane）

### 5.1 统一句柄与运行态快照

复用现有子会话 `child.id`，同时维护可读短标签 `label`（如 `parser-1`、`sub-2`）作为别名。在会话目录下保存轻量快照 `<session_dir>/agents/<child_id>.json`（原子写入），包含：

```json
{
  "agent_id": "parser-1",
  "child_id": "child-uuid...",
  "parent_session_id": "20261224-...",
  "role": "cpp-expert",
  "model": "...",
  "reasoning_effort": "medium",
  "state": "idle",
  "phase": "idle",
  "detail": "",
  "worktree_id": "wt-task-3",
  "task_id": null,
  "pending_inbox": 0,
  "turns": 2,
  "usage": { "prompt_tokens": 12000, "completion_tokens": 1800 },
  "started_at": "...",
  "updated_at": "...",
  "last_error": null,
  "result_preview": "已完成 AST 节点调整，单测通过..."
}
```

### 5.2 状态机与槽位分离

```text
starting ──► running ◄──► awaiting_approval
                │
                ├──(keep_alive=False 完成)──► completed | failed | timeout | cancelled
                │
                └──(keep_alive=True 完成)───► idle（零 token 驻留，保留上下文）
                                                │
                                                ├── agent_send(wake=True) ──► running
                                                └── agent_stop(close=True) / LRU 回收 ──► closed
```

**并发槽位防死锁规则（沿用硬上限、不排队）：**
- 只有 `starting` / `running` / `awaiting_approval` 占用 `SubagentManager.max_active` 执行槽位。
- `idle` 句柄**不占执行槽位**（只受独立轻量上限 `max_idle_agents`，默认 `12`，超限或空闲过久时按 LRU 自动关闭最老的 `idle` 句柄，其关联的有改动 worktree 保留在 `committed` 状态，不丢失）。
- 槽位满时立即返回 `AGENT_LIMIT_REACHED`，并附上当前正在运行的句柄列表，方便模型决定先 `agent_wait` 还是自己做。

### 5.3 投递与唤醒分离

延续 [subagents-and-task-board.md](../research/subagents-and-task-board.md) 的关键结论：
- `agent_send(agent_id, text, wake=True)`：
  - `wake=True`（默认，AI 用起来最省心）：若目标 `idle`，立即占槽位跑新一轮；若目标 `running`，写入 inbox 在当前工具步边界/轮末消费；若已 `completed/closed`，返回 `AGENT_NOT_RESUMABLE`（附建议重开或复用其 `worktree_id`）。
  - `wake=False`：只写入 inbox，**不触发模型调用、不烧 token**，适合补充背景信息或批量留言后统一唤醒。

### 5.4 正交小工具设计（面向 AI 最友好）

保持每个工具职责单一、参数平铺、返回精简。

#### A. 扩展现有 `subagent` 工具（完全向后兼容）
在现有 `SubagentArgs` 上新增 3 个可选字段：
- `wait: bool = True`：默认同步阻塞返回结果（零退化）；设为 `False` 时立即返回句柄 `{agent_id, worktree_id, state, next_action}`，供父代理并发做别的事或批量管理。
- `keep_alive: bool = False`：设为 `True` 时完成后进入 `idle`（而非销毁上下文），适合需要多轮追问/改到通过为止的任务。
- `worktree_id: str | None = None`：显式绑定或复用已有的工作树（例如接着上一个失败子代理的现场继续修）。
- `task_id: str | None = None`：关联任务 ID（记录到 `WorktreeRecord.owner` 与审计事件）。

#### B. 新增 6 个子 Agent 正交小工具

| 工具名 | 参数（均尽量精简） | 返回摘要（控 Token） |
|---|---|---|
| `agent_list` | `state?: str` | 列表：每行含 `agent_id`、`role`、`state`、`worktree_id`、`elapsed`、`pending_inbox`、`phase` |
| `agent_status` | `agent_id: str` | 单句柄详情：状态、最近工具/阶段、结果摘要、token、关联 worktree 状态 |
| `agent_logs` | `agent_id: str, since: int = 0, tail: int = 15` | 增量事件流（工具名/参数摘要/错误/关键回复），返回 `next_since` 游标 |
| `agent_send` | `agent_id: str, text: str, wake: bool = True` | `{agent_id, state, queued, woken}` |
| `agent_wait` | `agent_ids: list[str], until: "done"\|"idle"\|"any" = "done", timeout_seconds: int = 300` | 等到的状态变化摘要 + 仍未结束的句柄列表（防轮询） |
| `agent_stop` | `agent_id: str, close: bool = False` | `{agent_id, state, worktree_state}`（有改动 worktree 不自动删） |

> 注：`until="done"` 会等到 `idle` / `completed` / `failed` / `timeout` / `cancelled` / `closed` 任一稳态；`until="any"` 等任一目标到达稳态即返回，适合“谁先做完先处理谁”。

#### C. 新增 5 个 Worktree 正交小工具

| 工具名 | 参数 | 返回摘要（控 Token） |
|---|---|---|
| `worktree_list` | `all: bool = False` | 列表：`id`、`state`、`branch`、`owner/task_id`、改动文件数、`overlaps` 标记 |
| `worktree_status` | `worktree_id: str` | 状态、`changed_files`、`out_of_scope_files`、`diff_stat`、`dirty_overlaps`、`sibling_overlaps`、`applicable`、`next_action` |
| `worktree_diff` | `worktree_id: str, stat_only: bool = False, max_bytes: int = 12000` | 统计 + 截断 diff + `truncated` 标记 |
| `worktree_apply` | `worktree_id: str, check_only: bool = False, cleanup: bool = False` | 预检结果或应用结果、`applied_checkpoint`、冲突文件列表 |
| `worktree_rm` | `worktree_id: str, force: bool = False, keep_branch: bool = False` | 移除结果（有未合并改动默认拒绝，防误删） |

> `worktree_prune` 作为低频运维动作主要放 CLI 与 TUI/Web；若需要再按需暴露给模型。

#### D. Schema 体积与注入策略
- 11 个新增小工具每个仅 1~3 个标量/短列表字段，单工具 schema 极小，总增幅可控。
- 默认策略：
  - 主会话（`depth == 0`）暴露 `worktree_*` 与 `agent_*` 工具（也可配置开关关闭）；
  - 子会话在允许继续委派时可按需继承，但**默认不向纯只读专家（`explorer`）暴露 `worktree_apply` / `worktree_rm` / `agent_stop`**（严格遵循只读收窄）。
- `swarm.py` 中现有 `swarm_merge` 保留兼容包装，内部直接转调 `WorktreeStore.apply`，逐步引导使用 `worktree_apply`。

---

## 6. 结构化 CLI（Click `@main.group()`，全量支持 `--json`）

对齐 `src/xsgent/cli.py` 现有 `remote`、`audit` 命令组风格：

```text
# Worktree 控制面（离线可读可写，不依赖活跃会话）
xsgent worktree list   [--all] [--json]
xsgent worktree create <label> [--base snapshot|HEAD] [--task ID] [--scope PATH...] [--json]
xsgent worktree status <worktree_id> [--json]
xsgent worktree diff   <worktree_id> [--stat] [--max-bytes N]
xsgent worktree apply  <worktree_id> [--check] [--cleanup] [--json]
xsgent worktree rm     <worktree_id> [--force] [--keep-branch] [--json]
xsgent worktree prune  [--dry-run] [--json]

# 子 Agent 控制面
xsgent agent list   [--session ID] [--state S] [--json]          # 离线读快照
xsgent agent status <agent_id> [--json]                          # 离线读快照
xsgent agent logs   <agent_id> [--since N] [--tail N] [--json]   # 离线读子会话 JSONL
xsgent agent send   <agent_id> <text> [--no-wake] [--json]       # Phase 3: 会话 IPC
xsgent agent wait   <agent_id...> [--until done|idle|any] [--timeout S] [--json]  # Phase 3
xsgent agent stop   <agent_id> [--close] [--json]                # Phase 3
```

`--json` 统一信封：

```json
{
  "ok": true,
  "data": { ... },
  "error": null,
  "next_action": null
}
```

失败时：

```json
{
  "ok": false,
  "data": { "conflicts": ["src/a.py"] },
  "error": { "code": "WORKTREE_CONFLICT", "message": "与主工作区存在冲突，未修改工作区" },
  "next_action": "用 agent_send 通知作者基于最新改动重试，或检查 worktree_diff"
}
```

---

## 7. 稳定错误码表

| 错误码 | 触发条件 | 建议动作（随错误返回） |
|---|---|---|
| `WORKTREE_NOT_FOUND` | 找不到对应 `worktree_id` 或 `task_id` 绑定树 | 用 `worktree_list` 确认有效 ID |
| `WORKTREE_UNSUPPORTED_REMOTE` | 远程工作区请求 `isolation="worktree"` | 改用 `isolation="none"` 串行修改 |
| `WORKTREE_NOT_GIT_REPO` | 非 git 目录请求 worktree | 改用共享工作区或初始化仓库 |
| `WORKTREE_CONFLICT` | `git apply --check --3way` 失败或文件冲突 | 查看冲突文件列表，调整后重试 |
| `WORKTREE_HAS_CHANGES` | 未传 `force=true` 试图删除 `committed/conflict` 树 | 先 `worktree_diff`/`worktree_apply`，或确认后传 `force=true` |
| `WORKTREE_BAD_STATE` | 当前状态不支持该动作（如 `active` 直接 `apply`） | 等待任务完成或先 `finish` |
| `AGENT_NOT_FOUND` | 找不到 `agent_id` / `label` | 用 `agent_list` 查询可用句柄 |
| `AGENT_LIMIT_REACHED` | 活跃槽位已满（不排队） | 调用 `agent_wait` 等待当前活跃句柄，或自行处理 |
| `AGENT_NOT_RESUMABLE` | 向已 `completed/closed`（非 `keep_alive`）句柄发消息 | 新建 `subagent`（可传其 `worktree_id` 延续改动） |
| `HOST_NOT_RUNNING` | 离线 CLI 调用了仅在线可用的 `send/wait/stop` | 查看 `agent logs` 或 `worktree diff/apply` |

---

## 8. 分阶段实现与验收标准

### Phase 1：Worktree 一等化（零破坏现有编排）
- **新增**：`src/xsgent/agent/worktrees.py`（`WorktreeRecord`、`WorktreeStore`、原子元文件、状态机、预检、`apply` 自动 checkpoint、`prune` 对账）
- **改动**：
  - `src/xsgent/agent/git_state.py`：复用/导出底层 repo、snapshot、exclude、include 与 worktree 操作
  - `src/xsgent/agent/loop.py`：`_close_worktree` 切到 `WorktreeStore.finish`，返回结构化摘要 + `worktree_id` + `worktree_apply` 提示（不再手拼 git 命令）；远程 worktree 显式报错
  - `src/xsgent/agent/swarm.py`：`swarm_merge` 内部改调 `WorktreeStore.apply`；远程 worktree 显式报错
  - `src/xsgent/agent/tools.py` / 工具注册：接入 `worktree_list / status / diff / apply / rm`
  - `src/xsgent/cli.py`：新增 `@main.group() def worktree()`（支持 `--json`）
- **测试验收**（`tests/test_worktrees.py`）：
  - 并发建树、原子元文件写入、无改动自动回收为 `discarded`
  - 有改动 `finish` → `status` 重叠检测（dirty + sibling）→ `apply(check_only=True)` → `apply` 生成 checkpoint 并标 `merged`
  - 冲突场景不污染主工作区、置 `conflict` 并返回冲突文件
  - `rm` 防误删、`prune` 清理失联/孤儿记录
  - 远程工作区明确返回 `WORKTREE_UNSUPPORTED_REMOTE`
  - `xsgent worktree list|create|status|diff|apply|rm|prune --json` 回归通过

### Phase 2：子 Agent 句柄化 + 正交控制工具 + 离线 CLI
- **新增**：`src/xsgent/agent/runtime.py`（或演进 `subagent.py`）：`SubagentHandle`、状态快照文件 `agents/<child_id>.json`、inbox（投递/唤醒分离）、`max_idle_agents` + LRU 回收
- **改动**：
  - `src/xsgent/agent/subagent.py`：`SubagentArgs` 增加 `wait`、`keep_alive`、`worktree_id`、`task_id`
  - `src/xsgent/agent/loop.py`：接入 `agent_list / status / logs / send / wait / stop` 正交小工具；同步模式复用同一异步原语
  - `src/xsgent/cli.py`：新增 `@main.group() def agent()` 的离线子命令 `list / status / logs --json`
- **测试验收**：
  - `wait=False` 并行拉起 2 个子代理 → `agent_wait(until="any")` → `agent_logs(since=...)` 游标增量
  - `keep_alive=True` 完成后进入 `idle` 且不占 `max_active` 槽位；`agent_send(wake=True)` 复用原上下文与同一 `worktree_id`；`wake=False` 不触发模型调用
  - `agent_stop(close=True)` 立即取消且保留有改动的 worktree
  - `max_idle_agents` 超限时 LRU 正确回收

### Phase 3：Swarm 任务级 Worktree + 在线控制 IPC
- **改动**：
  - `src/xsgent/agent/board.py`：`BoardTask` 新增 `isolation`、`worktree_id`
  - `src/xsgent/agent/swarm.py`：从 worker 级 worktree 迁移为**按任务建树**（claim 创建/复用、退回重做同树、验收员直查任务树、合并按 task/worktree）
  - 可选本地会话 IPC（POSIX 为 `.xsgent/run/<session_id>.sock`，Windows 为命名管道 + `.xsgent/run/<session_id>.pipe`），打通 CLI 的在线 `xsgent agent send|wait|stop`
  - TUI / Web 子代理面板与看板展示 `worktree_id`、改动文件数与一键 Diff / Apply / Discard
- **测试验收**：
  - 同一 worker 连续执行 Task A 与 Task B，生成两棵互不干扰的 worktree
  - Task A 被 `verifier` 退回重做时复用原 `wt-task-a`
  - 跨终端通过 CLI 对活跃会话执行 `agent status / send / wait / stop`
  - 全量 `uv run pytest`、`uv run ruff check .`、`uv run pyright` 通过

---

## 9. 明确不做的事（边界）

- 暂不调度外部 CLI agent（Codex / Claude Code 等），也不做黑盒 PTY `terminal send` 编排。
- 暂不引入后台常驻 daemon；离线靠文件系统，在线靠轻量会话级本地 IPC（Unix socket / Windows 命名管道）。
- 不替换 `TaskBoard` 的 `revision/attempt` CAS、`blocked_by`、`fact_key` 和 `verifier` 语义，而是让它和一等 worktree 正交协作。
- 不强制修改用户的 `.gitignore`、`HEAD` 分支或 stash 列表（继续沿用 `git_state.py` 的无侵入约定）。
