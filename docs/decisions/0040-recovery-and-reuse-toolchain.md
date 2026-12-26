# 0040 任务级恢复与复用：检查点、租约代次、失败熔断、外部操作核对与分叉验收

日期：2026-12-26
状态：已实现
需求：R-0056
关联：[设计 0024](../designs/0024-agent-engineering-paradigms.md) §4.3、§6、§7 阶段 3；[决策 0038](0038-toolchain-trusted-feedback.md)；[决策 0039](0039-parallel-integration-merge-queue.md)

## 背景

设计 0024 阶段 1/2 已经落地可信反馈与并行集成，但子 Agent 退出后任务如何接手、上下文压缩后如何恢复、同一失败反复重试如何熔断、外部副作用操作未确认如何避免重复执行、以及从同一检查点探索多条路径时如何保证验收口径一致，仍缺一套确定性的工具链原语。阶段 3 在 `src/xsgent/agent/toolchain/` 补齐这些能力，全部只依赖工作区 `.xsgent/` 下的原子 JSON 与可注入时钟/执行器，不引入网络或真实等待。

## 决策

### 1. 检查点与恢复（`checkpoint.py`）

- 三个位置固定为 `contract_confirmed`、`independent_verification_passed`、`integration_failed`；其它位置以 `CHECKPOINT_POSITION_INVALID` 拒绝。
- 每个检查点保存：候选提交（`candidate_commit`，即创建时 HEAD）、未提交变更（`git diff --binary` 形式的 patch + 未跟踪文件清单；工作区干净时明确声明无并写说明）、验证环境标识（复用阶段 1 `compute_snapshot` / `config_fingerprint` / `workspace_identity` 与 `tool_versions`）、已完成检查、失败样例（含真实输出引用 `evidence_ref`）、剩余预算、待决问题、`critical_inputs` 列表及其关键依赖指纹、可选租约凭据（`lease_id / holder / epoch`）。
- 持久化到 `.xsgent/checkpoints/cp-NNNN.json`，使用 `atomic_write_json` 原子落盘；支持 `list`（brief/summary/full）、`load`、`validate`。
- 恢复（`restore`）先核对三类变化：
  - 代码：当前 HEAD 是否变化、工作区 diff 与未跟踪清单是否与检查点一致；
  - 配置：重新计算配置指纹；
  - 依赖：重新计算 `critical_inputs` 指纹并给出变化文件。
  任一变化即结论 `needs_rebuild` 并列出原因；全部一致为 `recoverable`。`require_recoverable=True` 时对 `needs_rebuild` 抛 `CHECKPOINT_STALE`。
- 无论结论如何，恢复报告都原样附带 `failure_samples`、`evidence_refs`、`completed_checks`、`open_questions`、`remaining_budget` 与检查点快照，并生成 `summary_text`，保证失败样例与证据引用不因上下文压缩丢失。
- 若检查点携带租约凭据，创建时同步调用 `TaskLeaseManager.validate` 校验代次与过期，旧代次/过期实例写入检查点会被 `LEASE_STALE_EPOCH` / `LEASE_EXPIRED` 拒绝。

### 2. 任务级租约（`lease.py`）

- 持久化在 `.xsgent/task-leases.json`，每个 `task_id` 一条记录：`lease_id / holder / epoch / acquired_at / renewed_at / expires_at / ttl_seconds / status`。
- 状态机：不存在 → `acquire` 生成 `epoch=1`、`lease_id=lease-<随机/确定性后缀>`；活跃租约被他人领取返回 `LEASE_HELD`；`renew` 仅当前代次持有者可续约；过期或主动 `release` 后允许重新 `acquire`，`epoch` 单调递增（永不复用旧代次）。
- `validate(task_id, lease_id, holder, epoch)` 依次校验租约存在、id 与代次（不符返回 `LEASE_STALE_EPOCH`，拒绝旧代次新写入）、过期（`LEASE_EXPIRED`）、持有者（`LEASE_HOLDER_MISMATCH`）。
- 时间通过 `clock: Callable[[], datetime]` 注入，`ttl_seconds` 默认 300 秒；测试用 fake 时钟推进“子 Agent 退出 → 过期 → 重新分配”，无需真实等待。
- 与 `session.py` 的 `SessionLease`（会话文件锁）互不干扰，名称使用 `TaskLeaseManager`。

### 3. 失败样例回放与重复失败熔断（`replay.py` 前半）

- 失败特征 `FailureSignature` 由“用例名 + 退出码 + 规范化关键错误行 + 规则（failed/error/timeout 等）”组成：输出去除 ANSI、压缩空白后取首条错误行；稳定可比，不因日志噪声变化。
- 回放记录持久化在 `.xsgent/failure-replays.json`，按特征指纹累计 `occurrences` 与历史证据标签；失败样例保存最小案例（`case`）、命令/argv、环境标识、真实输出引用。
- 熔断规则：命中同一失败且本次证据集合相对该失败历史**没有新证据**时，第二次及以后重复出现即 `paused=True`、`allowed=False`、`action=pause_retry`，返回最小案例、已排除假设与剩余预算；只有带来新证据（或换了不再复现的修复）才重新放行。重放执行通过才视为已解决，未执行（`execute=False`）仅记录证据不伪造结果。
- 重放执行器可注入（fake 或沙箱子进程执行器），结果统一为 `ReplayOutcome(passed/exit_code/output/error_line/rule/evidence_ref)`。

### 4. 外部操作核对（`replay.py` 后半）

- 操作日志持久化在 `.xsgent/external-operations.json`，状态：`issued_unconfirmed → confirmed / unconfirmed`。
- 操作已发出未确认时，`check(operation_id, query)` 先调用可注入的 `query(operation) -> applied | not_applied | unknown`（查询函数缺省或抛异常一律视为 `unknown`）：
  - 已确认生效 → `confirmed_no_replay`；
  - 无法确认 → `stop_replay_report_uncertainty`（`uncertain=True`，停止重放并报告不确定性）；
  - 确认未生效 → 仅当操作显式声明 `idempotent=True` 或提供可靠 `dedupe_key` 时 `replay_allowed`；否则 `no_auto_replay`，非幂等操作禁止自动重放。
- 已确认的操作再次核对直接返回 `already_confirmed`，不会重放。

### 5. 从同一检查点分叉比较（`fork.py`）

- 分叉会话持久化在 `.xsgent/checkpoint-forks.json`，按 `checkpoint_id` 保存固定验收条目与附加标准，并计算 `acceptance_fingerprint`。
- `fork(checkpoint_id, acceptance, criteria, paths)`：同一检查点再次分叉必须使用相同验收条目/标准，否则 `FORK_ACCEPTANCE_MISMATCH_INVALID`；路径可指定标签与候选提交/工作区，旧候选提交校验存在性。
- `compare` 复用统一的验收执行器接口（可注入 fake 回调，或 `ToolchainForkAcceptanceRunner` 调用阶段 1 `run_verify`），每条路径收到的 `acceptance_items / criteria / acceptance_fingerprint` 完全一致；若验收结果声明了不同的验收标准指纹，判为不合法并记为 `error`，`same_criteria=False`。比较结果给出通过/失败路径集合与选中路径，绝不按路径更换验收标准。

### 6. 语义化工具（`recovery_tools.py`）

在 `build_registry` 中调用 `register_recovery_tools(registry)` 注册：

| 工具 | 作用 | 关键参数 |
|---|---|---|
| `checkpoint_create` | 在三个位置创建检查点 | `position`、`task_id`、`contract`、`completed_checks`、`failure_samples`、`remaining_budget`、`open_questions`、`critical_inputs`、`adapters`、`tool_versions`、`evidence_refs`、`notes`、`lease_id/holder/epoch` |
| `checkpoint_restore` | 核对代码/配置/依赖并恢复证据 | `checkpoint_id`、`require_recoverable` |
| `checkpoint_list` | 列出检查点 | `detail`（brief/summary/full） |
| `task_lease_acquire` | 领取或过期后重新分配任务租约 | `task_id`、`holder`、`ttl_seconds` |
| `task_lease_renew` | 当前代次持有者续约 | `task_id`、`lease_id`、`holder`、`epoch`、`ttl_seconds` |
| `task_lease_validate` | 校验租约代次/持有者/过期 | `task_id`、`lease_id`、`holder`、`epoch` |
| `task_lease_status` | 查看租约状态 | `task_id`（可选） |
| `failure_replay` | 回放失败样例并执行重复失败熔断 | `sample`、`execute`、`command`、`argv`、`evidence`、`excluded_hypotheses`、`remaining_budget` |
| `external_op_check` | 记录/确认/状态核对外部操作 | `action`（record_issued/confirm/check/status）、`operation_id`、`kind`、`target`、`idempotent`、`dedupe_key`、`observed_state` |
| `checkpoint_fork` | 从同一检查点分叉并比较路径 | `checkpoint_id`、`acceptance`、`criteria`、`paths`、`offset`、`compare` |

`merge_queue_submit` 新增可选租约参数 `lease_id / holder / epoch`：任一提供即要求三者齐全并校验 `TaskLeaseManager.validate`，旧代次或过期的新候选提交被拒。

## 取舍与边界

- 检查点占用工作区 `.xsgent/checkpoints/`、`.xsgent/task-leases.json`、`.xsgent/failure-replays.json`、`.xsgent/external-operations.json`、`.xsgent/checkpoint-forks.json`；`.xsgent/` 已被 `ensure_excluded` 排除，不会污染候选提交。
- 检查点仅在恢复时核对，不自动回滚工作区；避免隐式覆盖用户或子 Agent 的变更，需要重建时由调用方决定从候选提交或补丁重建。
- 租约过期判断基于注入时钟的 ISO 时间戳，不依赖进程内定时器；重新分配只递增代次，不信任旧实例声明。
- 失败熔断按“证据标签集合是否新增”判定新证据；同一证据标签重复出现不会解除熔断，防止换个说法反复自动重试。
- 外部操作核对不内置特定外部系统客户端，由调用方注入查询函数；查询失败按不确定处理是 fail-closed 选择。
- 分叉比较不自动合并/挑拣提交，只产出同一验收口径下的比较结论，供后续交付决策使用。

## 验证

- `tests/test_toolchain_recovery.py`：9 个确定性用例覆盖三位置创建与持久化、三类变化拒恢复且证据保留、租约续约/过期重分配/旧代次拒写、合并队列提交校验租约、失败特征稳定性、重复失败熔断与新证据放行、外部操作未确认/非幂等不重放、同一检查点分叉同套验收与防作弊、工具注册与串联。
- `tests/test_agent.py`、`tests/test_tools.py` 更新工具清单断言；`tests/test_layering.py` 校验分层。
- `uv run ruff check .`、`uv run pyright`、`uv run pytest tests/test_toolchain*.py -q` 与全量 `uv run pytest -q`。
