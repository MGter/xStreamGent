# 设计稿 0032：受 LangGraph 启发的显式检查点、DAG 工作流与跨会话记忆（草案）

- **状态**：草案 / 待评审（**暂不实施**，仅保留设计方案）
- **日期**：2026-12-27
- **相关需求**：`R-0070`
- **关联现有能力**：
  - 回合/分支编排：`src/xsgent/agent/branch/`、`src/xsgent/agent/toolchain/task_contract.py`
  - 工程检查点与分叉：`src/xsgent/agent/toolchain/checkpoint.py`、`src/xsgent/agent/toolchain/fork.py`
  - 会话持久化与封存：`src/xsgent/agent/session.py`、`src/xsgent/agent/storage/`
  - 会话暂停/恢复：`src/xsgent/agent/freeze.py`

---

## 1. 背景与定位

LangGraph 在有状态 Agent 编排上最值得借鉴的并非「把所有逻辑都写成图节点」，而是以下四项工程原语：

1. **显式回合检查点与时间旅行分叉（Checkpoints & Time-Travel Fork）**
2. **确定性 DAG 工作流运行器（Deterministic DAG Runner）**
3. **跨会话命名空间记忆存储（Cross-Session Namespaced Store）**
4. **声明式中断与人机恢复（`interrupt()` / Resume）**

**为什么当前暂不实施**：
- xStreamGent 已经在代码层具备了其中大部分核心构件的轻量实现：
  - `agent/branch/` + `toolchain/task_contract.py` 已支持依赖图规划、worktree 隔离并行派发与本地合并队列；
  - `toolchain/checkpoint.py` 与 `toolchain/fork.py` 已实现三位置工程检查点与同基准多路径分叉验收；
  - `agent/freeze.py` + Web 内嵌审批/询问卡片已覆盖运行期挂起、恢复与非阻塞人机交互。
- 在没有高频、多阶段、可复用固定流水线（例如 5+ 阶段自动发布/审计/修复流水线）的强需求前，直接引入通用图状态机容易带来不必要的抽象层与维护成本。因此本稿先沉淀接口边界与演化路径，**不引入 `langgraph` 第三方依赖**，待触发条件满足后再分阶段立项。

---

## 2. 借鉴点与 xStreamGent 适配设计

### 2.1 显式回合检查点与时间旅行分叉（Turn Checkpoints & Time-Travel）

- **现状**：`SessionStore` 以 append-only JSONL 记录事件，支持会话恢复与压缩快照（`compaction`），但缺少「按 `turn_id` / `checkpoint_id` 原地回溯并从该点派生新分支会话」的一等能力。
- **目标设计**：
  - 在 `session.py` 中为每回合结束（或显式 `/checkpoint [label]`）写入轻量 `session/checkpoint` 事件，记录：
    - `checkpoint_id`、`parent_checkpoint_id`、`turn_id`
    - 逻辑字节偏移 `logical_offset`（与 `agent/storage/` 分段存储兼容）
    - 可选 `git_head` / `worktree_ref`
  - 提供 `/rewind <checkpoint_id>` 与 `/fork <checkpoint_id>`：
    - `/fork` 创建新子会话，零拷贝复用逻辑前缀（或复制前缀事件）并记录 `forked_from_session_id` / `forked_from_checkpoint_id`，便于在同一上下文节点上对比不同模型或策略。
  - **边界**：不修改既有 JSONL 历史事件，保持严格 append-only 与审计可追溯性。

### 2.2 确定性 DAG 工作流运行器（Deterministic DAG Runner）

- **现状**：`toolchain/task_contract.py` 已定义 `TaskContract`（`task_id`, `depends_on`, `write_scope`, `acceptance`）与拓扑/波次分组，但实际执行仍依赖主模型在每轮工具调用中手动调度 `subagent` / `swarm_start`。
- **目标设计**：
  - 在 `src/xsgent/agent/branch/` 下增加可选的确定性执行器 `dag_runner.py`（L1）：
    - 输入为一组经过环检测与写域冲突检查的 `TaskContract` 节点；
    - 引擎按拓扑波次自动并行派发就绪节点，无需每波都回主模型做一次昂贵的 LLM 编排往返；
    - 节点间通过强类型 `HandoffArtifact`（`summary`, `changed_files`, `evidence_refs`, `verdict`）传递上下文，避免把上游完整对话历史塞入下游；
    - 任一节点 `verdict != pass` 时按策略执行 `fail_fast`（阻断下游）或 `isolate`（仅阻断依赖分支并上报主会话）。
  - **与现有能力关系**：复用现有 `BranchEngine`、`Scoped Write Grants`（0025）与 `verification` 适配器，不另起一套执行器。

### 2.3 跨会话命名空间记忆存储（Cross-Session Namespaced Store）

- **现状**：项目规范依赖 `AGENTS.md`、技能依赖 `skills/`、会话摘要彼此独立；跨会话积累的仓库排障经验、环境约束与偏好尚未形成统一键值/语义检索层。
- **目标设计**：
  - 在 `~/.xsgent/memory.db`（SQLite WAL + FTS5）提供按命名空间隔离的记忆表：
    - `namespace = ("global",)` / `("repo", repo_fingerprint)` / `("expert", role_name)`
    - 每条记忆包含 `key`, `value`, `source_session_id`, `updated_at`, `ttl_days`, `confidence`
  - 暴露只读/受控工具 `memory_get` / `memory_search` / `memory_put`（写操作需显式触发或经策略过滤，禁止自动写入密钥与敏感信息）。
  - 与 `AGENTS.md` 分工明确：`AGENTS.md` 是人工维护、进 Git 的强约束；`memory.db` 是本机演化的软经验。

### 2.4 中断/恢复（`interrupt()`）与现有挂起机制收敛

- LangGraph 的 `interrupt(payload)` 本质是「挂起当前图状态、等待外部输入、再携带 resume payload 恢复」。
- xStreamGent 已通过两套正交原语覆盖该场景：
  - **用户侧主动挂起**：`SessionFreezeController`（`/freeze`、`/unfreeze`、Web API）在回合/工具安全点协作暂停并支持 POSIX 子进程 `SIGSTOP`/`SIGCONT`；
  - **工具侧人机确认**：`ask_user` 与 `ApprovalService`（已在 Web 端改为会话内嵌小卡片 `.session-prompt-dock`，不再全局强弹阻断其它会话）。
- 若未来引入 `dag_runner.py`，只需让节点级审批/提问直接复用现有 `ApprovalService` 与 `SessionFreezeController`，并在挂起时持久化当前波次 `checkpoint_id`，即可实现跨重启的断点续跑，无需另造 `interrupt()` 协议。

---

## 3. 架构原则与红线

1. **零重型外部编排依赖**：不引入 `langgraph` / `langchain` 作为运行时依赖，保持 `xsgent` 内核可控与分层守卫（`tests/test_layering.py`）0 债务。
2. **确定性优先**：状态流转、依赖校验、写域隔离、预算熔断由 Python 代码强约束；LLM 仅负责节点内推理与最终异常裁决。
3. **默认关闭、渐进启用**：未来即便立项实施，所有新能力均应以独立工具或显式配置项提供，不影响默认单会话交互路径。

---

## 4. 触发实施的判据（何时启动）

满足以下任意一条时，可从本设计稿切出独立实施任务：

- 单次任务常态化包含 **≥ 4 个串并行混合阶段**（如「调研 → 分模块实现 → 交叉审阅 → 集成验证」），且主模型手动编排的 token 开销或漏步率在 `xsgent audit` 中进入 Top-3 根因；
- 用户频繁需要**在长会话中途回溯到某一历史回合分叉对比两种方案**，现有手动新建会话成本显著；
- 需要将跨多个会话沉淀的**仓库级排障事实与环境约束**自动复用到新会话中。
