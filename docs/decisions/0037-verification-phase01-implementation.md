# 0037：验收作为意图与熵增守门人 Phase 0–1 实施记录

- **日期**：2026-12-26
- **状态**：已实施（Phase 0–1，工作区已完成验证；Phase 2–3 待观察 2–3 次真实任务后推进）
- **关联**：[设计稿 0026](../designs/0026-verification-as-intent-and-entropy-gate.md)、`docs/requirements.md` R-0053

## 背景

设计稿 0026 把 `verify=True` 验收链路从“第二遍 Dev”改为“向上守意图、向下守熵增”的双重阀门，并按
Phase 0 → 3 分期交付。Phase 2 的准入条件是 Phase 1 已合入且完成 2–3 次真实任务观察，因此本轮只交付
无前置依赖的 Phase 0 与 Phase 1，Phase 2–3 保持未实现。

## 决定

按设计稿 §7 的默认实施值落地 Phase 0 与 Phase 1，实际边界与偏离如下：

1. **Phase 0 文档与守卫**：`AGENTS.md` 顶置「架构红线与改动对应表」并追加共享层影响面与大文件止血约定；
   `verify-task` skill 按设计稿逐字替换为 4 条对称举证规范；`SYSTEM_PROMPT` 增加“改共享抽象前枚举下游调用点”；
   新增 `tests/test_architecture_contracts.py`（版本单源同步、设计/决策编号唯一、branch 包 `__all__` 可访问）。
2. **skill 长度上限放宽**：新 `verify-task` 正文按设计稿逐字为 315 字符，超过
   `tests/test_features.py::test_builtin_experts_load_one_short_skill_each` 原 `<= 250` 断言；
   将该断言上限放宽为 `<= 400`（仍维持“one short skill”约束），不压缩设计稿原文，其余内置 skill 不变。
3. **Phase 1 参数与遥测**：
   - `BranchSpawnArgs`（`@model_validator`）、`BranchEngine.spec_from_args()` 与 `spawn_handle()` 三处强制
     `verify=True` 时 `acceptance` 非空，否则 `SIGNAL_INVALID` / `ValidationError`，且不注册分支、不派生 verifier。
   - `BranchReviewArgs` 新增可选 `reason_class`（六类枚举）与 `reran_checks`；`loop.py` 透传至
     `BranchEngine.submit_review()`，非法 `reason_class` 抛 `SIGNAL_INVALID`，并写入 `branch/reviewed`
     的 `graph.jsonl` 与遥测 payload（保留全部旧字段）。
   - `_handle_verifier_turn_done()` 在通过、退回与 `review_invalid` 路径统一写入
     `BranchSnapshot.last_review_approved/last_review_reason_class/last_review_summary` 并追加
     `ReviewRoundRecord.to_dict()` 到 `review_history`；`compact_row()` 增加前三个压缩字段（摘要按
     `MAX_REVIEW_SUMMARY_CHARS=400` 截断）。
   - `branch/usage` 与 `branch/completed`（graph 与遥测）增加 `role` 与 `is_verifier`。
   - `SavedBranch` 与 `restore_state()` 同步可选字段，旧 `state.json` 缺字段可正常反序列化。
4. **verifier 工具面与提示词收紧**：内置 `verifier` 专家改为 `tools="inspect"`（注册表移除
   `write_file`/`edit_file`/`multi_edit`），更新 description/persona；`VERIFIER_NOTE` 与
   `_enter_awaiting_review` 的 verifier 首轮 prompt 明确“逐条核对验收标准与非目标、审视 diff 与
   worktree 事实、不重跑已报告的全量 pytest/ruff/pyright、不写新测试脚本、仅对存疑点做定向只读复现”，
   并要求 `branch_review(..., reason_class=..., reran_checks=...)`。
5. **提前落盘审计数据结构**：在 `models.py` 预置 `AcceptanceItem`、`ReviewItemVerdict`、
   `ReviewRoundRecord` 及 `VALID_ACCEPTANCE_KINDS` / `VALID_REVIEW_VERDICTS` /
   `VALID_REVIEW_REASON_CLASSES` / `MAX_ACCEPTANCE_ITEMS` / `MAX_REVIEW_SUMMARY_CHARS` 并在
   `agent/branch/__init__.py` 导出，保证 `review_history` 记录格式与 Phase 2/3 收敛守卫兼容。
6. **既有测试兼容**：设计稿点名的 8 处既有 `BranchSpec(..., verify=True)` 用例补具体 `acceptance`（不改语义）；
   `tests/test_features.py` 的 verifier 工具断言改为 `inspect`，并新增
   `test_verifier_expert_registry_excludes_write_tools` 断言无写文件工具。
7. **明确未做（留给 Phase 2–3）**：`acceptance_items` / `branch_review.items` 一致性校验、
   `branch_require_review_items` 配置、`src/xsgent/agent/branch/review_facts.py` 确定性事实模块、
   `worktree_apply` 组合级验证与 `worktree_post_apply_cmd`、`validate_instruction_file()` 过期校验、
   `TRUNK_NOTE` / `STRATEGY_GUIDE` 更新、退回收敛与 diff 膨胀守卫、verifier 180s / 15 轮 / 400K token
   单轮熔断与 `branch_verifier_*` 配置项（Phase 2 需等 2–3 次真实任务遥测后再校准入阈值）。
8. **实测佐证 Phase 3 必要性**：本轮实施中 Phase 1 子分支长期验证触发了默认 1200s / 100 轮上限并
   超时（设计稿 §2.2 指出的同一失控模式），进一步确认 verifier 单轮成本护栏应在 Phase 3 优先落地。

## 验证

- 定向测试（`tests/test_architecture_contracts.py`、`tests/test_branch_engine.py`、
  `tests/test_features.py`、`tests/test_swarm.py`、`tests/test_fault_injection.py`、
  `tests/test_agent_runtime.py`、`tests/test_harness_reliability_p0.py`、`tests/test_layering.py`、
  `tests/test_branch_integration.py`、`tests/test_instruction_cleaning.py`）：136 passed。
- `uv run ruff check .` 通过；`uv run pyright` 0 errors。
- 全量 `uv run pytest -q`：2122 passed / 5 skipped / 1 failed；唯一失败
  `tests/test_dsh_v04_features.py::test_additional_dirs_config_and_tool_access` 来自主工作区并行会话
  对 `src/xsgent/agent/tools.py` 的未提交改动，与本次 Phase 0–1 改动文件无关。
- 新增测试：`test_verify_true_requires_acceptance`、`test_verifier_prompt_forbids_rerunning_reported_checks`、
  `test_submit_review_records_reason_class_and_telemetry`、
  `test_branch_usage_and_completed_telemetry_include_role_and_is_verifier`、
  `test_verifier_expert_registry_excludes_write_tools`、`test_version_single_source_synced`、
  `test_design_and_decision_numbers_unique`、`test_branch_package_public_exports_complete`。
