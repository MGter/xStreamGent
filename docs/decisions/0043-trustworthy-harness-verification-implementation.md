# 0043 可信 Harness 工程闭环 Phase 0–4 实施记录

日期：2026-12-27
状态：已实现（Phase 0–4 主体落地）
需求：R-0059
关联：[设计 0028](../designs/0028-trustworthy-harness-engineering.md)、[设计 0026](../designs/0026-verification-as-intent-and-entropy-gate.md)、[设计 0025](../designs/0025-scoped-write-grants.md)、[决策 0037](0037-verification-phase01-implementation.md)

## 背景

设计 0028 把 0026 的未完成 Phase 2–3 与统一验证协议、合入后组合验证、任务级指标串成可信 Harness 闭环。本决策记录 Phase 0–4 的落地边界、偏离与未做项，实施入口为设计 0028 第 18 节操作手册。

## 决策

### 1. Phase 0：验证协议与数据契约

- 新增 `src/xsgent/agent/verification/`（L1）：
  - `models.py`：`VerificationStatus`（封闭 8 态，`FAILURE_STATUSES` 不含 passed/skipped）、`ExecutionEnvironment`、`ExecutionMetadata`、`Diagnostic`、`Failure`、`VerificationReport`（`to_dict`/`from_dict`/`to_compact_dict`，未知状态降级 `parse_failed`）、`GuardCandidate`（`harness/guard_candidate`，`to_dict` 带 `type`）。
  - `protocol.py`：`VerifyArgs`（level/scope/modules/timeout/output_budget/background 校验）、`VerificationContext`、`CompletedExecution`、`VerificationAdapter` 协议、`make_report` / `new_report_id` / `tool_prefix`。
  - `facts.py`：`load_module_map` / `validate_module_map`、`collect_verification_facts`、`guard_candidate_from_report` / `guard_candidate_from_review`、`verify_commands_for_modules`、`aggregate_guard_candidates`。
- 功能地图 `docs/harness/module-map.toml` 登记高风险共享模块（`agent_branch`、`agent_verification`、`agent_worktrees`、`permissions`、`app_turns`、`app_verification`）；`tests/test_architecture_contracts.py` 新增 `test_harness_module_map_valid` 校验路径/层级/守卫测试真实存在且无绝对路径与凭据片段。

### 2. Phase 1：适配器、runner 与统一入口

- `runner.py`：统一执行外壳。适配器返回空 argv 时报告 `skipped` 不执行；超时钳制在 [1, 600]s；原始输出写入证据存储（默认 `~/.xsgent/verification/evidence/out-N.txt`，返回 `out-N` 引用）；`finalize_report` 归一时 **超时/工具缺失/拒绝/取消优先覆盖**，passed 但存在失败诊断/失败用例或退出码非零时降级为 `failed`/`parse_failed`，绝不误报 clean。
- 首批适配器（`adapters.py` 按层级累积：L1=ruff、L2=+pyright、L3=+pytest）：
  - `ruff_adapter.py`：固定 `ruff check --output-format json`，解析诊断列表。
  - `pyright_adapter.py`：固定 `pyright --outputjson`，解析错误/警告诊断。
  - `pytest_adapter.py`：固定 `-q --junitxml=<artifact_dir>/pytest-junit.xml`，解析 JUnit 失败用例与计数；无测试退出码 5 → `skipped`，无 XML 且退出码非零 → `parse_failed`；changed 范围无测试文件改动时回退到项目默认测试目录，绝不因“无目标”误报 clean。
- `src/xsgent/app/verification.py`（L3）：CLI/TUI/Web 共用入口。`collect_changed_files`（`git diff --name-only HEAD` + 未跟踪）、`build_verification_context`（未知/缺失模块抛 `VerificationRequestError`）、`run_project_verification`、`format_verification_run`、`record_verification_run`（把紧凑报告写入会话审计 `harness/verification_report`）、`main`（`--level/--changed/--all/--module/--timeout-seconds/--output-budget/--json`；`--background` 明确报错返回 2）。
- `scripts/verify`：Python 脚本，当前解释器缺依赖时自动用 `uv run --directory <repo> python scripts/verify` 重入；退出码 0/1 表示验证结果，2 表示请求不合法。

### 3. Phase 2：分支验收增强（吸收设计 0026 Phase 2）

- `branch/schemas.py`：新增 `AcceptanceItemInput`、`ReviewItemVerdictInput`、`BranchSpawnArgs.acceptance_items`（≤8、唯一 id；`verify=true` 时 `acceptance` 或 `acceptance_items` 至少其一）、`BranchReviewArgs.items`（唯一 id；`approve=true` 不得包含非 `pass` 条目）。
- `branch/models.py`：`BranchSpec` 增加 `acceptance_items`；`BranchHandle` 增加 `acceptance_items` / `review_facts` / `last_review_items` / `last_review_diff_lines`；`SavedBranch` 通过 `spec` 往返保留验收条目，旧状态文件兼容。
- `branch/review_facts.py`：纯确定性事实采集（`collect_review_facts`）与退回收敛评估（`evaluate_review_convergence` / `format_convergence_hint`）。采集 worktree 状态全字段（applicable/conflicts/overlaps/out_of_scope/行数/diff_stat）、`behind_main_commits`、设计/决策编号撞号、版本号冲突、`tests/test_layering.py` 债务白名单增量、共享层命中与功能地图错误；单项失败记录字段级 `errors`。`format_review_facts` 有 4000 字符上限。
- `branch/engine.py`：`submit_review` 校验 items 与 `acceptance_items` 一致性（未知/遗漏/重复 id、approve 与非 pass 冲突、分支未定义 items 时拒绝提交）；`require_review_items=true` 时强制逐条举证；`branch/reviewed` 事件携带 `items`/`diff_lines_total`/`failed_item_count`。verifier 提示词列出结构化条目并处理 `{id, verdict, evidence}` 花括号转义。连续同因退回或 diff 膨胀（>2 倍）记录 `branch/review_convergence`，连续同因时额外发射 `harness/guard_candidate`（`source=verifier`），续修提示追加收敛指令。
- 配置（`config.py` / `app/turns.py` / `app/preferences.py`）：`branch_verifier_timeout_seconds=180`、`branch_verifier_max_turns=15`、`branch_verifier_token_limit=400_000`、`branch_require_review_items=false`、`worktree_post_apply_cmd=None`；环境变量 `XSGENT_BRANCH_VERIFIER_*`、`XSGENT_BRANCH_REQUIRE_REVIEW_ITEMS`、`XSGENT_WORKTREE_POST_APPLY_CMD`。preferences 登记两个 verifier 整数与 require_review_items 开关并做范围钳制。
- `loop.py`：verifier 运行时应用 180s / 15 轮 / token 上限（usage 回调超限直接抛错 fail-closed）；`branch_review` 工具透传 items。

### 4. Phase 3：合入后组合验证

- `worktrees.py`：`WorktreeApplyArgs.verify_command`、`WorktreeRecord.composition_check`（旧 JSON 兼容）、`CompositionCheckResult` 与 `WorktreeStore._run_composition_check`。
- `apply` 成功后（含空 diff 路径）：配置/传入命令则本地 subprocess 执行并记录 `before_head`/`after_head`/`command`/`exit_code`/`duration_ms`/`evidence_ref`/`report_id`/`worktrees`/`shared_layer_hits`/`dirty`；识别掩码失败（`detect_masked_verify_failure`）；失败时 `ok=false`、`applied=true`、保留 checkpoint 与用户改动，`next_action` 给出恢复建议；未配置命令时返回 `attempted=false` 与提醒，触及共享核心层或多 worktree 合入时给出高优先级 `next_action`。通用引擎不硬编码 pytest。
- `loop.py`：`worktree_apply` 工具传入 `args.verify_command or worktree_post_apply_cmd`，组合验证后写 `worktree/composition_verified` 遥测；`register_worktree_tools` 同样透传。

### 5. Phase 4：错误闭环、能力模型与任务级指标

- `agent/tools.py`：新增 `ToolCapabilities`（read_only / external_side_effect / requires_approval / structured_output / long_running）与 `Tool.capabilities` 属性（外部工具 source != builtin 视为有外部副作用；长耗时工具由 `_LONG_RUNNING_TOOLS` 声明）。
- `app/audit/verification.py`：`aggregate_harness_metrics(events)` 聚合 verifier 审核（rounds/approved/rejected/invalid/reject_rate/invalid_rate）、收敛事件、组合验证（applied_worktrees/attempted/failed/coverage_rate/regression_rate）、验证报告（reports/passed/pass_rate/by_status）与护栏候选；比率统一 `{value,label,numerator,denominator,confidence}`，分母为 0 时 `value=None`/`label="unknown"`，不写成 0。`aggregate_guard_candidates` 按来源/分类/原因聚合并在有重复候选时给出 `top_reasons`。
- `app/audit/aggregator.py`：会话审计文档新增 `harness_metrics`。
- `app/verification.py`：`record_verification_run(session, run)` 把紧凑报告写入 `harness/verification_report` 审计事件。

## 偏离与未做项

1. **Agent 独立验证工具未新增**：为遵守“大文件止血”，未在 `loop.py`/`tools.py` 增加内置 `verify` 工具；Agent 通过 `run_command` 调用 `scripts/verify`（同一 `app.verification` 服务），`record_verification_run` 供未来工具/前端调用，不在本决策范围。
2. **组合验证本地 subprocess 执行**：`worktrees.py` 在 L1 且无 `ToolContext`/沙箱，组合验证走 `agent.verification.runner.run_subprocess`（与 `scripts/verify` 一致），不绕过 Agent 沙箱做新的权限扩权；沙箱内验证由 Agent 的 `run_command` 路径负责。
3. **`repeat_error_rate` 未直接实现**：设计 0028 §11.2 的复发率需要护栏追踪；当前使用代理指标 `repeated_candidate_rate`（repeated 护栏候选占比），不复用同名指标以免误导。
4. **静态规则沉淀待后续**：Phase 4 的“Top 高频错误的最小静态规则”依赖真实任务样本，本决策只完成候选聚合与 top_reasons，不自动新增 lint/guard 规则。
5. **`worktree_post_apply_cmd` 未加入界面偏好**：仅经 config.toml/环境变量/工具参数配置，避免把命令型设置带入 tui-settings.json；verifier 两个整数与 require_review_items 已加入 preferences。
6. **0027 分支树视图未并入**：`branch_tree` 只读展示不执行验证；后续可消费 `composition_check`/`harness_metrics` 的状态，但不在本决策改动。

## 验证

- 新增测试：`tests/test_verification_protocol.py`、`tests/test_verification_adapters.py`、`tests/test_verification_runner.py`、`tests/test_app_verification.py`、`tests/test_review_facts.py`、`tests/test_branch_review_phase2.py`、`tests/test_composition_verify.py`、`tests/test_harness_metrics.py`。
- 回归：`tests/test_branch_engine.py`、`tests/test_branch_integration.py`、`tests/test_worktrees.py`、`tests/test_config.py`、`tests/test_features.py`、`tests/test_architecture_contracts.py`、`tests/test_layering.py` 等全量门禁通过。
- 命令：`uv run ruff check .` 0 issues、`uv run pyright` 0 errors、`uv run pytest -q` 2328 passed / 5 skipped、`scripts/verify --level L1 --changed` passed（evidence=out-1）。
- 版本：v0.23.0（`pyproject.toml` 与 `src/xsgent/__init__.py` 同步）。
