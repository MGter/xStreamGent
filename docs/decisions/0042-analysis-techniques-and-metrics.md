# 0042 推断类工程技术：变异/性质测试、推测执行、记录回放、rerere 与度量

日期：2026-12-26
状态：已实现
需求：R-0058
关联：[设计 0024](../designs/0024-agent-engineering-paradigms.md) §5、§7 阶段 4；[决策 0038](0038-toolchain-trusted-feedback.md)；[决策 0041](0041-localize-techniques-toolchain.md)

## 背景

设计 0024 阶段 4「按数据扩展」的第一部分（0041）落地了定位类技术后，还需要把其余四类**推断/复用类**重复推理以及「如何衡量减轻模型负担」接过来：

- 测试通过不代表断言充分 → 做变异测试找存活变异体，用确定性边界输入做性质检查，由模型识别等价变异/反例语义并补充断言；
- 多个候选假设都可能解释现象 → 在各自隔离 worktree 中从同一 `base_commit` 并行验证，按统一验收区分，由模型决定是否采纳；
- 外部服务不稳定/不可重放 → 脱敏录制响应并按请求指纹回放，可注入故障序列，由模型判断环境与实时差异；
- 同一冲突反复出现 → 复用 `git rerere` 的历史解决方式，但旧选择是否符合当前语义必须由模型/用户确认；
- 适配与协作是否真的「减轻模型负担」→ 用三组固定口径的指标（错误放行、单位成功成本、交付时间、重复工作、维护成本）和阈值提示说话，而不是凭感觉推广。

本决策在 `src/xsgent/agent/toolchain/` 新增 `mutation.py`、`speculate.py`、`record_replay.py`、`rerere.py`、`metrics.py` 与工具入口 `analysis_tools.py`，复用阶段 1 公共执行层（`CheckRunner` / `SandboxedRunner` / `ExecSpec` / `RawExecution`）、`ToolContext` / `shell_argv`、`open_repo` / `ensure_excluded` / `GitStateError`、`atomic_write_json` 与 `output_filter.redact`，隔离目录统一位于工作区 `.xsgent/analysis/` 并被排除。

## 决策

### 1. 变异测试与基于性质的测试（`mutation.py`）

- `generate_mutants(source, kinds?, max_mutants=32)` 基于 Python `ast` 做**确定性**变异，按类别启用：
  - `comparison`：`==↔!=`、`<↔<=`、`>↔>=`、`in↔not in`、`is↔is not`；
  - `boolean`：`and↔or`、`not` 增删；
  - `constant`：数值常量 `±1`（含边界整数）；
  - `condition`：`if` 条件取反。
  结果按 `(line, column, kind)` 排序保证确定性，`max_mutants` 截断；源码无法解析报 `MUTATION_PARSE_FAILED`。
- `MutationTester(root, context?, runner?, work_dir?).run(MutationRequest)`：
  - 目标文件必须在工作区内且存在（否则 `MUTATION_INVALID` / `MUTATION_TARGET_NOT_FOUND`）；
  - 在 `.xsgent/analysis/mutation-<随机>/` 复制一份隔离工作区（存在 git 仓库时先确保 `.xsgent/` 被排除），逐个把变异源码写入副本目标文件，经公共执行层运行 `argv`/`command`（`{shell}` 包装），`finally` 回收副本；
  - 判定：退出码 `0` → `survived`；非零 → `killed`；超时、被拒、缺失或启动错误 → `error`，**不计入存活或杀死**；
  - `MutationReport` 给出总数/杀死/存活/错误、`mutants`（行/列/原始与变异表达式/状态/退出码/输出摘要/耗时）、`survivors`、预算与 `workspace_unchanged`；不自动判定等价变异，固定提示存活不等于等价变异、需识别等价变异或补充真正缺少的断言。
- 性质测试：
  - `boundary_inputs(kind, seed=0, extra=0)` 提供 `numeric`（含 `0/1/-1/±(2**31-1)/±(2**31)` 等）、`string`（空串/空白/长串等）、`collection`（空列表等）、`time`（0/负值等）确定性边界输入，固定 seed 可追加 extra 个确定性随机样例；
  - `PropertyTester(root, max_cases?, evidence_dir?).check(name, inputs, invoke, predicate)` 支持注入同步/异步 `invoke` 与谓词，失败保存反例（输入与输出摘要）到 `.xsgent/analysis/counterexamples/` 并返回证据引用；执行入口异常返回 `status="error"` 且保留反例信息；
  - `CommandPropertyTester(root, context?, runner?).run(PropertyRequest)` 以边界生成器或显式 `inputs`，经公共执行层运行 `argv`/`command`（`{input}` 占位符或追加参数），支持性质 `exit_zero`、`idempotent`（两次运行退出码/stdout/stderr/超时一致）、`output_contains`（`pattern`）；失败时报告反例与证据引用。性质失败只说明该输入不满足性质，不直接断言缺陷，需模型结合需求判断。

### 2. 推测执行（`speculate.py`）

- `SpeculationRunner(root, context?, runner?, executor?, work_dir?).run(SpeculationRequest)`：
  - 要求 git 仓库（`SPECULATE_NOT_GIT_REPO`）且 `base_commit` 可解析为提交（`SPECULATE_BAD_BASE_COMMIT`）；启用 `rerere` 时不改变主仓库配置；
  - 每个假设在 `.xsgent/analysis/worktrees/spec-<id>-<随机>` 用 `git worktree add --detach <base_sha>` 创建**独立隔离 worktree**，`finally` 强制回收并 prune；不合并、不改共享主线、不扩大授权；
  - 默认执行器在 worktree 中经公共执行层运行假设的 `argv`/`command`（`timeout_seconds`）；也可注入同步/异步 `executor(spec, worktree) -> HypothesisOutcome` 用于测试或自定义验证；
  - 预算：`max_concurrency`（信号量并发）、`max_steps`、`max_tokens`（按 `estimated_steps` / `estimated_tokens` 预留，实际消耗回填）、`max_time_seconds`（全局截止时间）与单假设 `timeout_seconds`；预算不足的假设标记 `budget_exhausted` 且不计为失败/通过，超时标记 `timeout`，执行异常标记 `error`；预留的步数/token 在隔离环境创建失败时回退；
  - 统一验收：请求声明 `acceptance` 列表并计算 `acceptance_fingerprint`；执行器返回的 `acceptance_fingerprint` 与之不一致时判定 `status="error"`、`error="SPECULATE_ACCEPTANCE_MISMATCH"`，拒收该结果、不归因于假设；
  - 结论：`distinguished`（唯一通过且其余明确失败，给出 `winner_id`）、`tied`（多个通过无法唯一区分，不伪造胜者）、`all_failed`、`inconclusive`（存在未完成/超时/出错/不确定结果）、`budget_exhausted`（全部因预算未执行）；`discriminable` 仅在 `distinguished` 为真；报告列出每个假设的结果、证据与预算消耗，并固定提示「未合并或修改共享主线，是否采纳由模型/用户决定」。

### 3. 记录与回放（`record_replay.py`）

- 脱敏：复用 `output_filter.redact` 处理 URL/请求体/响应体/环境变量，敏感 header（`Authorization`/`Cookie`/`Set-Cookie`/`Proxy-Authorization`/API key 类）与环境键（含 `token`/`secret`/`password`/`key` 等）统一替换为 `***`；录制响应前先脱敏并原子保存 JSON（`atomic_write_json`），保存内容不包含真实凭据。
- 请求指纹：对脱敏后的 `method/url/headers(小写键)/body` 做规范化 JSON 的 SHA-256；仅更换凭据不改变指纹，便于脱敏回放。
- `Recorder.record(requests, transport)` 录制请求-响应交换、环境标识与创建时间，保存 `schema_version`；`Recording.load` 对缺失/非法 JSON/不支持 schema 报 `RECORD_LOAD_FAILED`；transport 抛异常报 `RECORD_TRANSPORT_FAILED`。
- `Replayer(recording).replay(requests?, faults?, environment?, live_transport?)`：
  - `requests` 省略时按录制中的脱敏请求序列回放；长度不一致报 `RECORD_REPLAY_SEQUENCE_MISMATCH`，任一请求指纹不匹配报 `RECORD_REPLAY_FINGERPRINT_MISMATCH` 并附 `index`/期望与实际指纹/请求预览；
  - 故障序列按序应用到对应交换：`ok`、`timeout`（`timed_out=True`）、`server_error`（默认 5xx，`status_code` 可配，返回模拟错误体）、`disconnect`（`disconnected=True`）、`out_of_order`（返回录制中下一条响应并标注 `response_source_index`）；被模拟的交换 `matches_recorded=False`；
  - 环境标识差异逐键输出 `environment_diff` 与 `environment_matches`；提供 `live_transport` 时采集实时状态码与响应摘要（`RECORD_REPLAY_LIVE_FAILED`/`live_error`），比较差异计数 `live_differences`；差异与提示留给模型判断业务含义，工具不替模型判定哪个响应正确。

### 4. Git rerere 封装（`rerere.py`）

- `RerereManager(root, work_dir?)`：先探测 git 仓库与 `git rerere status` 可用性，不支持报 `RERERE_UNSUPPORTED`、非仓库报 `RERERE_NOT_GIT_REPO`、状态命令异常报 `RERERE_STATE_INVALID`/`RERERE_CONFIG_FAILED`，绝不静默成功。
- `enable()` 在仓库本地配置 `rerere.enabled=true` 并返回 `rr-cache` 路径与缓存条目数；`record_resolved(resolutions, repo_root?, stage=True)` 把解析后的冲突内容写入并 `git add`，调用 `git rerere` 记录解决方式，返回 `cache_entries_before/after`、`rerere_status`、`rerere_diff` 证据；空映射或越界路径报 `RERERE_INVALID`，记录未生效报 `RERERE_RECORD_FAILED`。
- `reuse_merge(into, incoming)` 在 `.xsgent/analysis/rerere/worktrees/` 创建隔离 worktree（目标引用无效报 `RERERE_BAD_REVISION`，worktree 失败报 `RERERE_WORKTREE_FAILED`），执行 `git merge --no-commit <incoming>`，检测冲突路径是否已无冲突标记（rerere 自动套用），并记录每个复用路径的内容预览、`rr-cache` 条目及 `rerere_status`/`rerere_diff` 证据：
  - 无冲突 → `no_conflict`；
  - 全部冲突已复用 → `reused`；
  - 部分复用 → `partial`；
  - 均未解决 → `conflict_unresolved`（列出待模型/用户处理的路径）；
  - 合并失败却无冲突路径 → `RERERE_STATE_INVALID`（状态异常不视为成功）。
- 复用结果仅代表历史选择被套用，报告固定提示「旧选择是否仍符合当前语义必须由模型/用户确认」；主工作区、HEAD 与暂存区不被修改，worktree 在 `finally` 回收。

### 5. 度量指标（`metrics.py`）

- 纯函数/模型计算（无 IO），输入 `AttemptSample`（`task_id`、`group=control/adapted/collaborative`、`system_passed`、`acceptance_passed`、`duration_seconds`、`timed_out`、`tokens`、`cost`、`duplicate_work{evidence_rereads, env_probes, duplicate_check_runs}`、`parse_failed`、`raw_command_fallback`）、`MaintenanceInput`（`group`、`adapter_fix_hours`、`notes`）与 `MetricsThresholds`：
  - **错误放行**：`system_passed and not acceptance_passed` 的次数、占系统判通过数与占全部尝试数的比例；超过 `max_false_release_count` 给出「先查清漏报原因再推广」提示；
  - **单位成功成本**：全部尝试消耗的 token 与费用 ÷ 独立验收成功数；成功数为 `0` 时标记 `no_successes=True`、`unit_success_tokens/unit_success_cost=None` 并单列失败说明（不除零、不静默填 0）；
  - **交付时间**：独立验收通过且未超时样本的耗时，nearest-rank 法计算中位数与高分位（默认 p90，可配置 `high_percentile` 需在 `(0.5, 1)`），并报超时次数与超时率；
  - **重复工作**：三类计数汇总、总次数与每次尝试均值；
  - **维护成本**：适配器修复工时（按组累加）、解析失败次数与失败率、通用命令回退次数与回退率；修复工时超过 `max_maintenance_hours` 给出提示。
- `build_metrics_report` / `compute_metrics_report` 输出 `MetricsReport`：`groups`（仅包含输入中出现的组）、`comparison`（`adapted_vs_control` 与 `collaborative_vs_adapted` 的错误放行差值、单位成本/交付中位数/p90/重复工作改善百分比、维护工时差值等）与 `threshold_hints`：
  - 适配组单位成功成本降低达到 `min_improvement_pct`（默认 10%）且错误放行未增加 → 提示明显获益；若协作组相对适配组未改善成本/交付时间而仅增加成本 → 建议保留单 Agent 默认路径，把并行留给确实可以拆分的工作；
  - 协作组在交付时间或单位成本明显改善且错误放行未增加 → 提示并行可能有效但仍需确认维护成本与错误放行；
  - `notes` 固定提醒每组应固定起始提交、模型版本、预算上限和独立验收条件，并保留失败样本，避免只统计成功样本。

### 6. 语义化工具（`analysis_tools.py`）

在 `build_default_registry` 中调用 `register_analysis_tools(registry)` 注册：

| 工具 | 作用 | 关键参数 | 返回 |
|---|---|---|---|
| `mutation_test` | 隔离副本确定性 AST 变异测试 | `target_file`、`argv`/`command`、`kinds`、`max_mutants`、`timeout_seconds` | `MutationReport` JSON + `ok`；`MutationError.to_dict()` |
| `property_test` | 边界输入性质检查与反例保存 | `property`（exit_zero/idempotent/output_contains）、`pattern`、`generator`/`inputs`、`seed`、`extra_inputs`、`argv`/`command`、`timeout_seconds`、`max_cases` | `PropertyReport` JSON + `ok`；`MutationError.to_dict()` |
| `speculate_hypotheses` | 同 base_commit 隔离并行假设比较 | `base_commit`、`hypotheses`（`hypothesis_id/description/argv/command/estimated_steps/estimated_tokens`）、`acceptance`、`max_concurrency`、`max_steps`、`max_tokens`、`max_time_seconds`、`timeout_seconds` | `SpeculationReport` JSON + `ok`；`SpeculateError.to_dict()` |
| `record_replay` | 脱敏录制/指纹回放与故障注入 | `mode`（record/replay）、`recording_path`（限工作区内）、`requests`、`responses`、`environment`、`faults`、`recording_id` | record 摘要或 `ReplayReport` JSON + `ok`；`RecordingError.to_dict()` |
| `git_rerere_reuse` | 隔离 worktree 尝试复用 rerere 解决记录 | `into`（默认 HEAD）、`incoming` | `RerereReuseReport` JSON + `ok`；`RerereError.to_dict()` |
| `metrics_report` | 三组样本指标与阈值提示 | `samples`、`maintenance`、`thresholds` | `MetricsReport` JSON + `ok`；非法输入返回 `METRICS_INVALID` |

工具失败时返回结构化 JSON（`ok=False` + 错误码/说明/`next_action`），不抛异常击穿模型循环；参数校验失败由 Pydantic 拒绝。除 `metrics_report` 与 `git_rerere_reuse` 外均会执行命令/写临时文件，因此不标为只读。

## 取舍与边界

- 变异体只做确定性语法层变异，不生成语义等价类；存活变异体的等价性判断交给模型，报告不自动「判死」。
- 性质测试内置边界生成器追求可复现与覆盖典型边界，不替代人工设计的业务性质；反例只表示输入不满足指定谓词。
- 推测执行的验收指纹只防止「偷换验收口径」，不自动判断假设的因果正确性；预算按预估预留、实际回填，预算耗尽的假设不算失败也不算通过。
- 录制脱敏基于正则与敏感键名单，可能把误匹配的普通字符串替换为 `***`；指纹基于脱敏内容，若请求差异仅存在于凭据中会被视为同一指纹，这是为避免泄露与支持换凭据回放的取舍。
- rerere 复用不自动提交合并结果，也不替模型确认旧解决方式是否仍符合当前语义；冲突未解决时显式返回 `conflict_unresolved`，状态异常报错而非成功。
- 度量只计算并提供对照/阈值提示，不替用户决定是否推广；样本口径（起始提交、模型版本、预算、验收条件）需由使用方保持一致。

## 验证

- `tests/test_toolchain_analysis.py`（19 项）：
  - 变异：`generate_mutants` 确定性/类别筛选/截断/解析错误；隔离副本中比较与常量变异存活、条件取反被杀死，验证位置/表达式、原文件字节不变、临时副本回收、缺目标与解析错误错误码；
  - 性质：边界输入确定性与边界覆盖、注入谓词失败反例与证据文件、执行异常、命令模式 `exit_zero`/`idempotent`/`output_contains` 反例；
  - 推测：注入执行器验证并行隔离（同 base_commit、独立 worktree、并发峰值 2）、唯一胜出、步数/token 预算耗尽、验收指纹不一致拒收、并列/全部失败/超时不确定、默认执行器命令退出码、原仓库 HEAD 与工作区不污染；
  - 回放：脱敏（header/URL/body/环境/保存文件不含真实凭据）、仅换凭据指纹不变、回放一致、故障序列按序（timeout/5xx 自定义状态码/断连/乱序响应来源）、指纹与序列长度错误、环境与实时响应差异提示、录制路径越界拒绝；
  - rerere：临时仓库记录冲突解决后在隔离 worktree 复用并提示确认当前语义、无缓存返回 `conflict_unresolved`、非仓库/不支持/坏引用/空映射错误码、主工作区不污染；
  - 度量：三组固定样本精确断言五类指标与阈值提示、成功数为 0 不计算单位成本、nearest-rank 中位数/p90 与超时率、自定义阈值、JSON 序列化；六个工具注册、默认注册表、参数校验与处理器结构化 JSON 契约。
- `tests/test_agent.py`、`tests/test_tools.py` 更新工具清单断言；`tests/test_layering.py` 通过。
- 验证：`uv run ruff check .` 0 issues、`uv run pyright` 0 errors、`uv run pytest tests/test_toolchain*.py tests/test_agent.py tests/test_tools.py tests/test_layering.py -q` 151 passed。
