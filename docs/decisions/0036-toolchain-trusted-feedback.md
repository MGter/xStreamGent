# 0036 工具链阶段 1「可信反馈」：统一执行结果契约与 diagnose/verify

日期：2026-12-26
状态：已实现
需求：R-0051
关联：设计 [0022](../designs/0022-dev-toolchain-integration.md)、[0024](../designs/0024-agent-engineering-paradigms.md)（§3、§4.1、§7 阶段 1）

## 背景

设计 0024 §1 描述了典型的错误放行：命令执行器在超时时返回空诊断列表并额外写入执行状态，而上层展示逻辑仍沿用“列表为空即通过”，导致一次超时被显示为“未发现问题”。仅靠并行开发或单元测试无法消除这类接口语义分歧，需要在工具接口、任务契约与集成验证三处同时落地。

本决策实现设计 0024 **阶段 1「可信反馈」** 的最小闭环：一个统一执行结果契约（`execution-result-v2`）、一个诊断入口 `diagnose`、一个验证入口 `verify`、证据回读（复用 `result_read` / `result_search`）以及 C1–C7 契约判定表。阶段 2（并行集成 / 合并队列）、阶段 3（检查点与恢复复用）、阶段 4（按数据扩展定位技术）本次不实现，但保留清晰衔接点。

## 方案

### 1. 统一执行结果契约 `execution-result-v2`（`src/xsgent/agent/toolchain/contract.py`）

- **四个维度相互独立**：
  - `execution`：`completed / timeout / error`，由公共执行层汇总，超时优先于错误；
  - `coverage`：`complete / partial`，仅当计划内全部检查都 `completed` 且覆盖完整时才为 `complete`；
  - `verdict`：`clean / issues_found / unknown`，业务结论单独推导——已有问题先报 `issues_found`，否则只要存在未完成/不一致就绝不报 `clean`；
  - 展示条数：`issues`（截断到 `max_issues`）与 `omitted` 独立，截断不改变结论。
- **领域条目保留各自字段**：`DiagnosticIssue`（对齐 LSP Diagnostic：`file/line/column/severity/rule/context/symbol/fix_available/in_changed_files/change`）与 `TestFailureIssue`（保留 `test/outcome/artifact/rule`），通过 `kind` 判别联合，不塞进万能结构。
- **附加元数据**：`snapshot`（内容快照）、`checked`、`baseline` / `baseline_available`、`counts{total,new,resolved,unchanged}`（基线不可用时增量留空为 `null`）、`checks` 明细、`notes`、`next_actions`、`inconsistent`、`legacy`、`evidence_ref`。
- **旧版兼容**：`normalize_execution_result` 读取旧结果时，若缺少 `execution` 等 v2 字段则无法补证，固定返回 `legacy=true`、`execution=error`、`coverage=partial`、`verdict=unknown`，保留可识别的旧问题条目，并提示按 `execution-result-v2` 重新运行。
- **渐进披露**：`render_execution_result(detail=brief|summary|full)` 分别输出结论/缺失检查/关键数量、新增已解决与代表性失败及证据引用、或在摘要后附完整结构化契约 JSON；原始输出始终通过 `evidence_ref`（`out-N`）回读。
- 摘要文本显式列出未完成检查及原因，例如“已发现 1 项问题；另有检查未完成：pyright:project（超时），结论不完整”。

### 2. 适配器（`adapters.py`）

- 内置 `ruff` / `pyright` / `pytest` 三个适配器：探测项目配置（`pyproject.toml`、`ruff.toml`、`pyrightconfig.json`、`tests/` 等）或接受显式请求；不支持的名称单独报告并给出可用适配器与 `run_command` 兜底建议。
- 只做三件事：探测可用性 → 构造固定 argv 数组（**不经 shell**）→ 解析 stdout/stderr。`ruff check --output-format json`、`pyright --outputjson`、`pytest -q` 文本摘要。
- 解析失败（空输出、非法 JSON、缺少关键字段）返回 `parse_ok=false`，由上层映射为 `parse_failed`，绝不当作无问题。
- `pytest` 退出码为 0 但输出明确包含 `FAILED`/失败摘要时，保留失败用例并标记 `inconsistent=true`。
- 为诊断条目补充相邻行文本与所在符号（`context` / `symbol`），供基线行号漂移匹配使用。

### 3. 公共执行层（`runner.py`）

- `CheckRunner` 协议允许测试注入确定性 fake（`ScriptedRunner`），默认实现 `SandboxedRunner`：
  - 沿用当前权限/沙箱策略（`SandboxExecutionPolicy` + 沙箱提供方），在非 `danger-full-access` 模式下经沙箱包装执行；无可用沙箱后端或启动失败时返回结构化 `denied` / `error`；
  - `argv` 数组直接 `create_subprocess_exec`，不拼接 shell；独立进程组，超时后整组终止；
  - 工具缺失、启动失败、超时、非零退出都以结构化 `RawExecution` 返回，不抛异常击穿整次诊断；
  - `probe_version` 探测工具版本（10 秒超时，失败降级为 `unknown`），仅用于基线可比性。
- 并发限制在 Facade 内用 `Semaphore`（默认 4，受限并发），单点异常隔离为该检查的错误状态。

### 4. 基线可比性与增量（`baseline.py`）

- 可比性载荷由**工具版本、配置指纹、检查范围、工作区身份（根路径 + git HEAD 引用）与协议版本**决定并哈希为 `comparability_key`；基线持久化在会话留底目录 `toolchain-baseline.json`（原子写入）。无法确认可比（无会话目录、无基线、文件损坏、版本不兼容、分支/版本/配置/范围变化）时 `baseline_available=false` 且 `counts.new/resolved/unchanged` 留空，不猜测。
- 内容快照 `compute_snapshot`（`candidate-<sha12>`）独立于可比性：正常编辑只改变快照，不使上一轮可比基线失效。
- 增量分类：`new / unchanged / moved / uncertain`。行号只作定位：保存旧问题文件文本，用 `difflib` 映射旧行号并结合相邻行上下文匹配，漂移可识别为 `moved`，无法可靠配对标为 `uncertain`（不计入新增或已解决）。
- **跨轮不把未执行的检查计为已修复**：只有本轮完成来源的旧问题才参与“已解决”计算；未完成来源的旧问题单独说明。
- 只有本轮 `execution=completed` 且 `coverage=complete` 时才更新基线，避免未完成检查把旧问题误记为已解决。

### 5. Facade 与工具入口（`facade.py`、`tools.py`）

- `diagnose()`：识别 git 改动文件（含未跟踪）、按项目配置/显式请求选择工具、构造固定 argv、执行解析、基线比对、生成契约与证据；默认优先展示改动文件问题，项目级类型检查覆盖全项目；`all=true` 时诊断范围变为整个项目。
- `verify()`：确定必跑检查（lint、类型、测试，支持 `checks` 与 `targets` 限定）、执行并归集失败样例；同样支持基线、渐进披露与证据引用。
- 参数摘要：
  - `diagnose(targets?, adapters?, all=false, detail="summary", max_issues=20, timeout_seconds?)`
  - `verify(targets?, checks?, detail="summary", max_issues=20, timeout_seconds?)`
- 两个工具均注册为**只读**（无副作用、不触发审批），由 `build_default_registry` 在 LSP 之后注册。
- 完整记录（全量问题、每项检查 argv/退出码/stdout/stderr、已解决条目）脱敏后经现有 `save_spill` 写入 `tool-outputs/out-N.txt`，`evidence_ref` 指向该 ref；模型复用已有 `result_read` / `result_search` 回读。

### 6. 契约测试与验收（`tests/test_toolchain.py`、`tests/fixtures/execution/v2/`）

- C1 全部完成零问题 → `clean`；
- C2 工具超时且列表为空 → `timeout/partial/unknown`。测试分两层断言：**契约测试通过**（系统正确识别超时），且**那次业务检查本身仍未通过**（`verdict != clean`）；
- C3 一个工具已发现问题、另一个超时 → `issues_found` + 显式未完成；
- C4 退出码 0 但 pytest 输出报告失败 → 展示失败用例并标记 `inconsistent`；
- C5 必需工具缺失或输出不可解析 → 指明受影响检查、恢复建议与 `evidence_ref`（证据可回读）；
- C6 未改动文件中的新错误 → 计入总数并展示 `[new]` 与“（未改动文件）”；
- C7 旧版结果缺少 `execution` → 明示状态未知、保留原证据，并可按新协议重跑得到 v2 结果。
- 另有基线可比性/行号漂移/未执行不计已解决、证据留底与 `result_read/result_search` 回读、适配器解析与 argv、工具注册与参数校验等单元测试。全部故障注入使用预置 `RawExecution` 夹具，不依赖真实超时、网络或本机工具。

## 关键取舍

1. **不用一个“万能结果”承载所有领域**：共享契约外壳 + 判别联合条目，既统一四维度语义，又保留诊断/测试各自的领域字段。
2. **基线与展示分离**：`issues` 截断只影响展示条数，`counts.total` 与 `verdict` 始终基于全量条目；完整清单留在证据文件里。
3. **执行器可注入**：冻结 `CheckRunner` 协议，确定性契约测试与真实沙箱执行解耦，C1–C7 可以在没有工具/网络的环境稳定运行。
4. **证据复用现有留底机制**：不新造一套存储，直接复用 `save_spill` 与 `result_read/result_search`，模型侧无需新学回读方式。
5. **未知优先于乐观**：任何超时、缺失、拒绝、解析失败、状态不一致都映射为显式未完成；旧版结果宁可标 `unknown` 也不默认通过。

## 阶段 1 边界

- 仅实现设计 0024 §7 阶段 1 的最小交付：诊断/验证入口、证据回读、C1–C7 与公共执行层；未实现阶段 2 的 Worktree 并行集成与本地合并队列、阶段 3 的检查点/关键依赖指纹/失败样例回放、阶段 4 的二分定位/差分测试/变异测试。
- 内置适配器仅覆盖 Python 工具链（ruff/pyright/pytest）；C/C++（clang-tidy/CMake/CTest）等留待后续按同一适配器接口扩展。
- 不自动修复问题（`fix_available` 仅作提示），不修改工作区文件；`diagnose`/`verify` 只读运行。
- 基线只在同一会话留底目录内复用，不跨会话共享；可比性不满足时直接留空增量。

## 后续阶段衔接点

- **阶段 2 并行集成**：`execution-result-v2` 契约与 C1–C7 判定表可直接作为任务契约的验收输入（对应 0024 §4.2/§4.4 的 `acceptance: [C1..C7]`）；合并队列对候选组合运行 `verify()` 即可获得可直接判定的通过/未通过证据。
- **阶段 3 恢复与复用**：`snapshot`、`comparability`、`evidence_ref` 已提供可持久化的检查环境与证据标识，可在其上扩展检查点保存/恢复、关键读取依赖指纹与失败样例回放。
- **阶段 4 按数据扩展**：`CheckRunner`、`AdapterSpec` 与领域条目模型为新增语言工具、二分定位/差分测试等提供统一接入面；遥测可基于 `checks`、`verdict`、`inconsistent` 统计错误放行率与解析失败率。
- **遥测与度量**：后续可在 `ToolExecMeta` / 审计层消费 `verdict`、`incomplete_checks()` 与 `evidence_ref`，评估“错误放行”与“重复检查”指标。

## 已知风险

- `parse_pytest_output` 基于文本摘要启发式解析，极端自定义 pytest 输出格式可能误判；完整原始输出仍在 `evidence_ref` 中可复查。
- 行号漂移匹配依赖基线保存的旧文件文本，超大文件或删除文件无法可靠配对时会保守标为 `uncertain`。
- 工具版本探测失败会降级为 `unknown`，可能使两轮基线可比性趋于保守（不可比时增量留空）。
