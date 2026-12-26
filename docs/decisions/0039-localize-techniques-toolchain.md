# 0039 定位类工程技术：Git Bisect、Delta Debugging 与差分测试

日期：2026-12-26
状态：已实现
需求：R-0054
关联：[设计 0024](../designs/0024-agent-engineering-paradigms.md) §5、§7 阶段 4；[决策 0036](0036-toolchain-trusted-feedback.md)；[决策 0038](0038-recovery-and-reuse-toolchain.md)

## 背景

设计 0024 阶段 1–3 已落地可信反馈、并行集成与恢复复用，进入阶段 4「按数据扩展」后，需要把三类**定位类**重复推理从模型手里接过来：

- 旧版可用、新版出错 → 用稳定复现脚本二分提交，无法构建的版本标为跳过，由模型解释候选提交与故障的因果关系；
- 输入太大难以判断诱因 → 在保持同一失败特征的前提下缩减输入，由模型判断最小案例的业务含义；
- 重写模块需要保持兼容 → 用同一批输入比较新旧输出、退出码和副作用，由模型分辨预期变化与意外回归。

本决策在 `src/xsgent/agent/toolchain/` 新增 `bisect.py`、`ddmin.py`、`diffprobe.py` 与工具入口 `localize_tools.py`，全部复用阶段 1 公共执行层（`CheckRunner` / `SandboxedRunner` / 进程组超时）与阶段 3 失败特征（`FailureSignature` / `build_signature`），不依赖网络或真实等待。

## 决策

### 1. Git Bisect 定位回归（`bisect.py`）

- `BisectLocator(root, runner?, repo?, work_dir?)` 在 `.xsgent/localize/worktrees/bisect-<随机>` 创建**隔离临时 worktree**（`git worktree add --detach <bad>`），逐步 `checkout --detach <commit>` 后经公共执行层运行稳定复现脚本（`argv` 数组或 `command`），`finally` 中强制回收 worktree 并 prune；调用方工作区、HEAD 与暂存区不受影响，`.xsgent/` 通过 `ensure_excluded` 排除出候选提交。
- 范围限定为 `good` 到 `bad` 的线性 `--first-parent` 提交列表；先校验 `good` 是 `bad` 的祖先，否则报 `BISECT_NOT_ANCESTOR`；引用无法解析报 `BISECT_BAD_REVISION`；缺少复现脚本报 `BISECT_INVALID`；不是 git 仓库报 `BISECT_NOT_GIT_REPO`。
- 判定规则：
  - 退出码 `0` → `good`；
  - 非零（且不在跳过清单、未命中构建失败特征）→ `bad`；
  - 退出码命中 `skip_exit_codes`（默认 `[125]`，遵循 git bisect 跳过约定）或输出命中 `skip_patterns`（默认 `BUILD_FAILED`/`build failed`/`build error`/`cannot build`/`compile error`，大小写不敏感）→ `skip`，**绝不判 `bad`**；
  - 单次超时（`timed_out`）→ `skip`（结果不确定，不判 bad）；
  - 命令缺失、被沙箱拒绝或启动错误 → 抛 `BISECT_EXECUTION_FAILED`，不伪造结论。
- 默认校验端点（`validate_endpoints=True`）：先探测 `bad` 确认确实失败、`good` 确认确实通过；端点被跳过报 `inconclusive`，端点结果不符报 `invalid_endpoint` 并返回 `candidate_commit=None`。
- 二分过程记录每一步 `BisectStep(phase, commit, verdict, exit_code, reason, output_excerpt, duration_ms)`、被跳过提交清单、`budget{max_steps, used_steps, remaining_steps}`；找到候选提交时标注最早的已知失败边界，并提示被跳过提交可能让边界不精确，需人工核对跳过区间；预算耗尽返回 `budget_exhausted` 与当前上界。

### 2. Delta Debugging 缩减输入（`ddmin.py`）

- `DeltaDebugger(max_steps=200).reduce(items, predicate)` 实现经典 ddmin：先尝试子集（chunk）本身失败，再尝试补集（去掉某 chunk 后剩余）失败；未缩减时把分块数加倍，最小分块无法再缩减即 1-minimal。
- 谓词可注入（同步或异步返回 `bool | None`）；`FailureSignaturePredicate` 为默认实现：把候选输入写入 `.xsgent/localize/inputs/` 下的临时输入文件（清理后删除），替换 argv 中 `{input}` 占位符（无占位符则追加路径），经公共执行层运行后按阶段 3 `build_signature` 计算失败特征并 `matches` 目标特征。
- 不确定语义：谓词抛异常、返回 `None`、命令超时/被拒/缺失/启动错误都视为**不确定**，既不算失败也不算成功，不用于接受任何缩减；退出码 0 视为失败未复现（`False`）。完整输入的初始判定不确定时返回 `status=inconclusive`、`minimal=None`，不声称任何缩减结果。
- 结果 `DeltaDebugResult` 记录 `status`（`minimal` / `budget_exhausted` / `inconclusive` / `no_failure`）、`original`、`minimal`、`removed`（缩掉的元素）、`reductions`（每次接受缩减的 action/保留大小/移除元素）、`steps`、`budget`、`inconclusive_checks`、`cache_hits`；预算耗尽时只返回已确认保持同一失败的部分缩减结果并注明尚未证明 1-minimal。相同候选的布尔判定结果做缓存以避免重复调用。

### 3. 差分测试（`diffprobe.py`）

- `DifferentialTester(root, runner?, context?, state_reader?, work_dir?).compare(old, new, cases, repeat?, timeout_seconds?)` 支持 `VersionSpec(argv=...)`（`{input}` 占位输入文件路径，无占位符则追加）或可注入 `handler(DiffInvocation) -> RawExecution`；每次执行都在 `.xsgent/localize/diff/run-<随机>/<version>-<随机>/work` 的独立临时工作目录中进行，结束后回收。
- 比较维度：
  - `stdout` / `stderr` / `exit_code`（含超时/执行错误状态）；
  - `side_effect`：每次执行前后调用状态读取器（默认 `snapshot_tree` 对文件树做相对路径 → sha256 快照，可注入自定义读取器）并比较新增/修改/删除的状态变化；逐次运行同时比较**路径集合与路径对应状态值**（同一路径写入不同内容也报副作用差异，`old_value`/`new_value` 保留完整状态快照），summary 指出同路径内容差异；
  - `idempotency`：用例或全局 `repeat >= 2` 时判定后续运行的最终状态与 stdout/stderr/退出码/超时是否与第一次一致；两版幂等性不一致时单列差异。
- 报告 `DifferentialReport` 逐条给出 `CaseComparison`（两版每次运行记录与 `differences`）及 `difference_counts`；固定附带 `reference_note`：「旧版行为是参考，最终以已确认的需求为准：两版差异既可能是预期变化，也可能是意外回归，请结合需求判断并决定修复位置。」判定预期变化 vs 意外回归留给模型。
- 输入支持字符串或 `{name, input, repeat, kind}`；状态读取器异常或返回非映射时报 `DIFF_STATE_READ_FAILED`（fail-closed）。

### 4. 语义化工具（`localize_tools.py`）

在 `build_default_registry` 中调用 `register_localize_tools(registry)` 注册：

| 工具 | 作用 | 关键参数 | 返回 |
|---|---|---|---|
| `git_bisect_locate` | 隔离 worktree 二分定位回归 | `good`、`bad`（默认 HEAD）、`argv`/`command`、`timeout_seconds`、`max_steps`、`skip_exit_codes`、`skip_patterns`、`validate_endpoints` | `BisectReport` JSON + `ok`，失败为 `BisectError.to_dict()` |
| `delta_debug` | ddmin 缩减输入到 1-minimal | `items`、`predicate`（contains_all/contains_any/failure_signature）、`pattern_items`、`argv`/`command`、`expected_signature`、`input_placeholder`、`timeout_seconds`、`max_steps` | `DeltaDebugResult` JSON + `ok`，失败为 `DeltaDebugError.to_dict()` |
| `differential_test` | 新旧版输出/退出码/副作用/幂等性差分 | `old_argv`/`old_command`、`new_argv`/`new_command`、`cases`（字符串或对象）、`repeat`、`timeout_seconds` | `DifferentialReport` JSON + `ok`，失败为 `DiffProbeError.to_dict()` |

三个工具都执行命令并写临时目录，因此不标为只读；参数校验失败由 Pydantic 拒绝，运行时语义错误以结构化 `ok=False` 返回而不抛异常击穿模型循环。

## 取舍与边界

- 二分使用线性 `--first-parent` 范围（最贴合「旧版可用、新版出错」的回归定位），不处理跨合并分支的非线性历史；被跳过提交可能掩盖真实边界，因此报告中显式提示人工核对跳过区间。
- 超时、构建失败、谓词报错一律按「不确定」处理（skip / None / inconclusive），宁愿少下结论也不把不确定误判为 bad 或已缩减。
- 差分测试的默认状态快照只覆盖隔离工作目录内的文件内容哈希；外部副作用需注入自定义状态读取器，报告不自动判断哪种差异是缺陷。
- 临时工作目录与 worktree 均位于工作区 `.xsgent/localize/` 下并被排除，执行结束即回收；不修改主工作区，不 push。

## 验证

- `tests/test_toolchain_localize.py`：确定性临时 git 仓库覆盖二分找到回归且退出码 125 提交 skip、构建失败特征 skip、坏端点 invalid_endpoint、非法请求错误码、原仓库 HEAD/工作区不污染与临时 worktree 回收；确定性谓词 ddmin 缩减到 `["X","Y"]`（1-minimal）、不确定谓词不误判缩减、预算耗尽、`FailureSignaturePredicate` 子进程失败特征比对；差分测试脚本覆盖输出一致但第二次运行追加路由的副作用+幂等性差异、同路径写入不同内容的副作用差异、相同脚本无差异、注入 handler/状态读取器覆盖 stdout/stderr/退出码/副作用；工具注册、默认注册表与处理器 JSON 契约。
- `tests/test_agent.py`、`tests/test_tools.py` 更新工具清单断言；`tests/test_layering.py` 通过。
- `uv run ruff check .`、`uv run pyright`、`uv run pytest tests/test_toolchain*.py -q`。
