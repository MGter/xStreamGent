# 0039 工具链阶段 2「并行集成」：任务契约、隔离写入核对与本地合并队列

日期：2026-12-26
状态：已实现
需求：R-0055
关联：设计 [0024](../designs/0024-agent-engineering-paradigms.md)（§4.2、§4.3、§4.4、§7 阶段 2）、决策 [0038](0038-toolchain-trusted-feedback.md)

## 背景

设计 0024 阶段 1 已经落地统一执行结果契约与 `diagnose`/`verify` 入口，但多个 Agent 并行改代码时仍缺少三件事：

1. 自然语言分工无法被调度器判读——不知道任务依赖谁、改哪些文件、以什么验收条目判定完成；
2. 隔离工作树里的候选提交可能在不知不觉中越界修改或基于过期依赖；
3. 两个单独通过检查的候选组合在一起可能失败（如 §1 的超时误报：执行器与展示层各自单测通过，真实序列化组合后仍显示“未发现问题”），需要本地合并队列统一组合、验收、回传最小复现并核对交付。

本决策实现设计 0024 **阶段 2「并行集成」** 的最小闭环：任务契约与依赖图、隔离写入核对与关键依赖过期检查、本地合并队列（候选组合 / 依赖等待 / 集成验收 / 失败路由 / 目标前进重建 / 交付核对），以及对应的模型工具入口。

## 方案

### 1. 任务契约与依赖图调度（`task_contract.py`）

- `TaskContract` 字段对齐设计 0024 §4.2：`task_id`、`goal`、`base_commit`、`contract`、`depends_on`、`critical_inputs`、`write_scope`、`acceptance`、`deliverables`；未知字段拒绝，路径规范化（拒绝绝对路径与越界 `..`），id 与文本列表保序去重。
- 支持 JSON 文本、字典与文件加载；YAML 作为可选依赖按需加载（缺 PyYAML 时返回 `TASK_CONTRACT_YAML_UNAVAILABLE` 与安装提示）。
- `build_task_graph()` 检测重复 id、未知依赖与依赖环（返回具体环路径）；`parallel_groups()` 按契约文档的 Expand and Contract 拓扑分层（协议与样例 → 生产者/消费者并行 → 最终组合验证）；`allow_missing_dependencies=True` 时把缺失依赖单列而不阻断。

### 2. 隔离写入与关键依赖过期检查（`isolation.py`）

- **起点**：候选提交的 `base_commit` 是否存在、是否为候选祖先、是否与当前目标基线一致；落后时报告 stale 并指出与目标基线的差距。
- **关键读取依赖指纹**：对 `critical_inputs` 声明的文件/目录计算内容指纹（第一版只跟踪显式声明项）；变化时指出具体变化文件，并映射到受影响任务（`requires_rerun` 与下游提示），要求重跑受影响检查。
- **实际写入范围**：`check_write_scope()` 用 `git diff` 核对候选实际改动（含新增、删除与未跟踪文件），超出 `write_scope` 的文件单列（`out_of_scope_files`），不自动视为合法。
- 所有报告始终保留“读集可能漏掉动态依赖，即使指纹未变仍须集成验证”的提醒。

### 3. 本地合并队列（`merge_queue.py`）

- **持久化**：`QueueState` 原子写入工作区 `.xsgent/merge-queue.json`（复用 `atomic_write_json` 与 `ensure_excluded` 排除 `/.xsgent/`），包含 `target_ref` / `target_head` / `round` / `candidates` / `rounds` / `deliveries`；schema 带版本号，损坏或版本不兼容时返回稳定错误码。
- **候选登记**：`enqueue()` 解析候选提交、核对写入范围、记录 `changed_files` / `out_of_scope_files` / 提交备注，并刷新依赖等待状态。
- **状态机**（`CandidateState`）：
  - `waiting`：依赖任务尚未入队、未通过、被阻塞或成环；不运行验收、不标记失败，保存 `waiting_for` 与 `blocking_reason`；
  - `queued`：依赖齐备，等待下一轮组合验收；
  - `verifying`：本轮正在隔离组合工作区中验收（进程中断后下次加载自动恢复为 `queued`）；
  - `passed`：组合集成验收通过，记录 `verified_target_head` / `verified_combo_commit` / `verified_round`；
  - `failed`：组合验收失败或组合冲突，附带交给对应任务的最小复现；默认不自动重试，可用 `retry_failed=true` 重置为 `queued`；
  - `stale`：目标分支前进（M→M′）后已验证候选过期，记录 `stale_reason`，需在新基线上重建并重验；
  - `delivered`：仅在显式 `merge_permission=true` 且成功快进合并后标记；
  - `blocked`：保留状态位，用于后续人工阻塞。
- **组合构建**：在隔离 git worktree（`.xsgent/merge-queue/worktrees/rNNN-<hex>`）中从目标 HEAD 出发，按依赖拓扑顺序 cherry-pick 候选（只应用 `merge_base..candidate` 区间的提交）；冲突时记录冲突文件、退回冲突任务并回收工作树。工作树无论验收成功、失败或异常都在 `finally` 中回收。
- **集成验收**：`AcceptanceRunner` 协议可注入 fake 回调；默认 `ToolchainAcceptanceRunner` 在组合工作区构造继承调用方权限模式与沙箱后端的 `ToolContext`，调用阶段 1 的 `run_verify()`（可用 `acceptance_map` 把契约验收条目映射到测试目标），失败时可选调用 `run_diagnose()`；验收异常转为失败结论而非击穿流程。验收条目全部通过且 `outcome.passed` 为真才算通过（避免“列表为空即通过”的旧错误）。
- **失败路由与最小复现**：按注入的 `failure_router` → `owner_task_id` → 疑似失败文件与候选改动文件重叠的唯一匹配 → 唯一候选 的顺序确定责任任务；`MinimalReproduction` 保留最小失败用例（文件/行/用例名）、失败输入、预期/实际、真实输出摘录、复现命令、全部候选标识与组合提交，并把任务状态标为 `failed`；同组合的其他任务回到 `queued` 以便修复后重验。
- **目标前进重建**：目标 HEAD 变化时先把已验证候选标为 `stale`，在下一轮报告中标记 `rebuilt_on_new_target=true`、记录 `previous_target_head`，在新基线上重新 cherry-pick 并重新验收；观测文本与调度动作明确写出 M→M′ 与“重建并重新验证”。
- **轮次表**：每轮 `QueueRound` 记录轮次、目标/前目标 HEAD、候选组合（任务 id、原候选提交、组合内实际提交、是否重建）、组合提交、验收条目、结论/执行/覆盖/检查摘要、实际观察、调度器动作、冲突、失败样例与最小复现；`render_rounds_table()` 渲染 Markdown 四列表格 `| 轮次 | 候选组合 | 实际观察 | 调度器动作 |`，转义竖线与换行，候选组合形如 `M@<sha12> + A@<sha12> + B@<sha12>`。
- **证据**：通过轮创建 `refs/xsgent/merge-queue/verified-NNN` 指向组合提交，保证工作树回收后仍可生成补丁与核对。
- **交付核对（`deliver()`）**：
  - 默认交付任务集合按依赖闭包补齐未在目标中的依赖候选；非 `passed` 候选、不同已验证组合、目标 HEAD 与已验证起点不一致、存在 `write_scope` 越界改动都直接拦截（`ready=false`、`mode=blocked`），目标前进导致不一致时把候选标为 `stale` 并明确要求重跑合并队列；
  - 默认 `merge_permission=false`：只生成补丁（unified diff）、测试报告与剩余风险（含动态依赖提醒与未 push 说明），不修改目标分支；
  - 显式 `merge_permission=true` 且目标为当前干净检出分支时才尝试 `merge --ff-only`，成功标记 `delivered`；任何情况下都不执行 push，失败回退为补丁交付并保留风险说明。

### 4. 工具入口（`queue_tools.py`）

在阶段 1 工具之后注册 5 个语义化工具（`build_default_registry` 调用 `register_queue_tools`），参数只表达语义，git 操作全部经公共执行层 `Repo`：

- `task_contract_plan(contracts, allow_missing_dependencies=false)`（只读）：校验契约、依赖环并输出 `order` / `groups` / `missing_dependencies`；
- `merge_queue_submit(contract, candidate_commit, target_ref="HEAD", worktree_id?)`：登记候选并核对写入范围，返回状态、等待原因与轮次表；
- `merge_queue_process(target_ref="HEAD", retry_failed=false, acceptance_map?, targets?, checks?, timeout_seconds?, max_issues=20, detail="summary")`：执行一轮队列验收，默认调用阶段 1 `verify`；
- `merge_queue_status(detail="summary")`（只读）：输出队列状态、等待列表、候选与轮次表；
- `merge_queue_deliver(target_ref="HEAD", merge_permission=false, task_ids?, include_patch=true, detail="summary")`：交付前一致性核对与补丁/报告/剩余风险输出。

### 5. 测试（`tests/test_toolchain_parallel.py`）

全部在 `tmp_path` 临时 git 仓库中进行，注入 fake 验收回调，不依赖真实超时、网络或本机 ruff/pyright：

- `test_task_contract_*` / `test_task_graph_*`：契约解析校验、YAML 可选依赖、依赖环/重复/缺失与并行分组；
- `test_write_scope_*` / `test_dependency_fingerprint_*` / `test_candidate_submission_*`：起点、越界写入与依赖指纹影响；
- `test_merge_queue_detects_combo_only_failure_and_routes_minimal_repro`：单独通过、组合触发 C2 误报失败，断言最小失败用例、真实输出、候选标识与最小复现路由；
- `test_merge_queue_waits_for_missing_dependency_instead_of_failing`：依赖未齐备处于 `waiting`，不误判失败，齐备后组合通过；
- `test_merge_queue_rebuilds_and_reverifies_candidates_after_target_moves`：目标前进后 `stale` → 新基线重建并重验；
- `test_merge_queue_recovers_interrupted_verifying_candidates_as_queued`：中断残留的 `verifying` 状态重载后在下一轮恢复并完成验收；
- `test_merge_queue_retry_failed_resets_failed_candidate_and_reverifies`：`retry_failed=true` 重置 `failed`、清除最小复现并重新组合验收；
- `test_merge_queue_creates_verified_ref_for_passing_round`：通过轮次实际创建 `refs/xsgent/merge-queue/verified-NNN` 指向组合提交并供交付核对；
- `test_deliver_blocks_on_target_mismatch_then_delivers_patch_without_merge_permission`：交付前 HEAD 一致性核对与无合并权限补丁交付；
- `test_deliver_with_merge_permission_fast_forwards_and_marks_delivered`、`test_deliver_blocks_out_of_scope_writes_without_expanding_authorization`：显式合并权限与越界授权拦截；
- `test_rounds_table_records_combo_observation_and_scheduler_action`：轮次表格式与转义；
- `test_register_queue_tools_and_default_registry`、`test_queue_tool_handlers_plan_submit_status_process_and_deliver`：工具注册、参数校验与处理器串联。

## 关键取舍

1. **等待不是失败**：依赖未齐备时候选进入 `waiting` 而不是 `failed`，避免把半套迁移误判为独立缺陷；只有集成验收真正运行并失败（或组合冲突）才标 `failed`。
2. **隔离组合用临时 worktree + cherry-pick，不改目标分支**：每轮可回收，目标前进时天然可重建；通过轮用 ref 保留组合提交，便于交付核对与补丁生成。
3. **验收器可注入**：冻结 `AcceptanceRunner` 协议，默认走阶段 1 `verify`，契约测试用 fake 回调精确模拟“单独通过、组合失败”，不需要真实工具或网络。
4. **失败必须带可复现证据**：最小复现同时保存结构化字段、真实输出摘录、复现命令与全部候选标识，路由按回调 → 责任任务 → 疑似文件重叠 → 唯一候选逐级降级，无法唯一确定时交给整个组合而不是乱猜。
5. **交付保守**：默认只给补丁、测试报告与剩余风险；合并必须显式授权，且交付前强制核对目标 HEAD 与已验证起点，绝不自行扩大 `write_scope`、绝不 push。
6. **读集依赖第一版只跟踪显式声明**：动态依赖无法静态列出，因此所有交付都保留风险提示，且集成验证仍是最终门禁。

## 阶段 2 边界与阶段 3 衔接

- 未实现设计 0024 阶段 3 的通用检查点保存/恢复、失败样例自动回放与跨会话复用；当前只在失败时生成最小复现，尚未自动重放。
- 关键依赖指纹只覆盖契约 `critical_inputs` 显式声明项；`QueueState`、轮次记录与 `refs/xsgent/merge-queue/verified-NNN` 已提供可持久化的候选/证据标识，可作为阶段 3 检查点与复用的输入。
- 默认验收器仅走 Python 工具链的 `verify`；其它语言或自定义验收可通过 `AcceptanceRunner` 协议与 `acceptance_map` 扩展。
- 队列是单工作区本地队列，不跨机器同步、不自动 push；无合并权限时不尝试任何目标分支写操作。

## 已知风险

- `merge_queue_deliver` 快进合并依赖当前检出分支与干净工作区；目标引用不是当前分支或工作区有未提交改动时只回退为补丁交付。
- 失败路由在多个候选都改到疑似文件时不会自动指派给单个任务，而是把最小复现交给整个组合，需要人工或调度器进一步拆分。
- 组合构建按拓扑顺序 cherry-pick；存在复杂历史分叉或重命名冲突时可能在应用阶段冲突，此时保留冲突文件退回冲突任务。
- 目标引用 `target_ref` 在队列初始化后持久化，后续调用传入不同 `target_ref` 不会覆盖已有队列的目标设置。
