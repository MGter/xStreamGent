# 0031 Git 感知的快速 pytest 验证流水线设计

- **日期**：2026-12-26
- **状态**：Phase 1–4 及中期优化已全部实施（Phase 1–4 见提交 `81fc35b`，中期优化已完成 `tests/test_tui.py` 拆分为 `tests/test_tui.py`、`tests/test_tui_interactions.py`、`tests/test_tui_sessions.py` 与 `tests/_tui_helpers.py`，见提交 `323552c`；对应需求 `R-0061`）
- **范围**：`tests/`、`pyproject.toml`、`scripts/verify`、`src/xsgent/agent/verification/`、`src/xsgent/app/verification.py`、`.github/workflows/ci.yml`
- **关联设计**：
  - [0008 分层架构指南](0008-layered-architecture-guide.md)
  - [0024 Agent 工程范式](0024-agent-engineering-paradigms.md)
  - [0028 可信 Harness 工程闭环设计](0028-trustworthy-harness-engineering.md)
- **关联决策**：
  - [0037 验收 Phase 0–1 实施记录](../decisions/0037-verification-phase01-implementation.md)
  - [0043 可信 Harness 工程闭环 Phase 0–4 实施记录](../decisions/0043-trustworthy-harness-verification-implementation.md)

下文路径未特别说明时均以仓库根目录为起点，标有“拟增”的文件、字段与 CLI 参数均待实现。

---

## 1. 摘要与执行决策

随着功能演进，xsgent 的测试套件已增长至 **156 个测试文件、约 1,910 个测试函数、73,808 行测试代码**。当前无论是直接运行 `uv run pytest -q`、通过统一验证入口 `scripts/verify --level L3 --scope changed`，还是在 CI 中执行检查，单次验证反馈链路依然偏长。

本设计围绕 **“Git 版本控制驱动的确定性增量选测 + `pytest-xdist` 多核动态并行 + 验证链路并发化与慢测试分层”** 重构本地与 CI 测试流水线，同时严格遵守 [0008](0008-layered-architecture-guide.md) 的 L0–L4 分层规则与 [0028](0028-trustworthy-harness-engineering.md) 的 fail-closed 验收原则。

| 决策项 | 裁决 | 依据 |
| --- | --- | --- |
| 默认并行策略 | 引入 `pytest-xdist`，采用 `-n auto --dist worksteal` | 静态审计显示 `test_tui.py` 单文件占 95 用例 / 89 次 `run_test()`；`loadfile` 会产生严重长尾，`worksteal` 可将大文件用例动态分摊给空闲 worker |
| 日常增量选测主方案 | **Git Diff + 静态 AST 反向依赖图 + `module-map.toml`** | 与 `xdist` 完美兼容，切分支零缓存失效成本，无 coverage tracing 运行时开销，可复用 `test_layering.py` 的 AST 扫描范式 |
| `pytest-testmon` 定位 | 保留在 `dev` 依赖中作为可选补充，不再作为主增量方案 | 与 `xdist` 不兼容；切分支、改 `conftest.py`/JS/子进程测试时易漏选或需删 `.testmondata*` 冷重建 |
| `scope="module"` 语义修复 | 改用 `docs/harness/module-map.toml` 的 `guards` / `verify` 清单 | 现实现直接把 `src/xsgent/...` 传给 `pytest`，会导致收集不到测试或行为不符合模块守卫意图 |
| 增量失败/高风险兜底 | 严格 fail-closed：命中全局配置或解析异常时升级全量 | 延续 [0028](0028-trustworthy-harness-engineering.md) 原则，绝不因选测漏集而误报 `clean` |

---

## 2. 现状基线与静态审计结论

### 2.1 当前流程的 5 个主要瓶颈

1. **全量单进程串行**：`pyproject.toml`、`PytestAdapter.build_argv()` 与 `.github/workflows/ci.yml` 均未启用多进程并行。测试套件中存在大量 I/O 与事件循环等待（`subprocess`/`create_subprocess` 193 处、真实 `git init` 21 处、`sleep` 138 处、Textual `run_test()` 114 处、Hypothesis `@given` 22 处），单进程下线性叠加。
2. **`scripts/verify --scope changed` 假增量退化**：`src/xsgent/agent/verification/pytest_adapter.py` 的 `_resolve_targets()` 仅检查 `context.changed_files` 中是否包含 `test_*.py` / `*_test.py`；一旦开发者只修改了 `src/xsgent/...` 业务代码，适配器会直接 `return ["tests"]` 退回全量 156 个测试文件。
3. **`scope="module"` 路径错配**：`app/verification.py` 仅将 `module-map.toml` 的 `path`（源码目录）填入 `VerificationContext.module_paths`，`PytestAdapter` 未读取 `guards` 测试列表。
4. **验证链路与类型检查全程串行**：`src/xsgent/agent/verification/runner.py:367` 的 `run_adapters()` 同步串行执行 `ruff` → `pyright` → `pytest`；`pyproject.toml` 中 `[tool.pyright]` 将 `tests`（7.38 万行）纳入全量检查；`.github/workflows/ci.yml` 亦在单个 `check` job 内串行执行所有步骤。
5. **缺少测试分层与慢用例治理**：`[tool.pytest.ini_options]` 未定义 `markers`，`test_properties.py` 中的 22 个 `@given` 在本地开发时也默认跑满 100 组采样。

### 2.2 `pytest-xdist` 并行兼容性静态审计

对 `tests/` 全量 156 个文件及 `tests/conftest.py` 的静态审计表明，**测试隔离底子极好，开箱兼容性 >95%**：

- **已确认并发安全**：
  - 5 处 `uvicorn.Server`（`test_web.py:149`、`test_web_chat_controls.py:112`、`test_web_ui_upgrades.py:169`、`test_session_perf.py:185`、`test_audit_views_wave2.py:422`）均使用 `_listen("127.0.0.1", 0)` + `server.serve(sockets=[listener])`，无硬编码端口冲突与 TOCTOU 竞态。
  - `test_desktop.py:108` 使用 `HTTPServer(("127.0.0.1", 0), Handler)`；`test_desktop.py:378` 的 Windows `SingleInstance` 已附加 `os.getpid()` 后缀。
  - 全仓 0 处裸写 `os.environ[...]`；`tests/conftest.py` 的 `_isolated_xsgent_home`（`autouse=True`）已按每次测试分配独立 `tmp_path_factory.mktemp("xsgent-home")`。

- **需前置加固的 3 类潜在隐患**：

| 风险等级 | 风险类型 | 精确位置 | 影响与处置方案 |
| --- | --- | --- | --- |
| **中（高概率抖动）** | 紧耦合墙钟时间断言 | `tests/test_extension_snapshot_and_declarative.py:358`、`tests/test_parallel.py:51`、`tests/test_service.py:194`、`tests/test_sleep_tool.py:121`（均断言 `< 0.5s`）；`tests/test_ask_user.py:797`（`<= duration_ms + 1`） | 多 worker 争抢 CPU 时容易偶发超时。放宽阈值（如 `< 1.0s` / `+ 20ms`）或改用并发计数器/`asyncio.Event` 验证并发语义 |
| **低（残留风险）** | 脱离 `tmp_path` 的宿主目录写入 | `tests/test_sandbox.py:270`（写 `Path.home() / ".xsgent-sandbox-outside-<uuid>.txt"`）；`tests/test_sandbox_windows.py:44`（写 `tempfile.gettempdir()` 下 UUID 目录） | 均带随机 UUID，并行不撞名，但进程强杀会残留；保持 `try/finally` 清理并加 `sandbox` marker |
| **低（worker 复用）** | `sys.modules` 裸写入未自动回滚 | `tests/test_evals.py:20`、`tests/test_harness_reliability_p0.py:33`、`tests/test_paired_benchmark.py:23` | 统一改为 `monkeypatch.setitem(sys.modules, ...)`，消除同 worker 连续跑多个测试时的残留风险 |

### 2.3 静态审计最耗时测试集群（Top 4）

剔除 mock 场景中会被立即取消的长 `sleep`（如 `sleep(3600)`）后，重负载高度集中在 4 类测试：

| 集群 | 核心文件 | 负载画像 | 优化杠杆 |
| --- | --- | --- | --- |
| **1. TUI 渲染（最大长尾）** | `tests/test_tui.py`（主瓶颈）、`test_tui_commands.py`、`test_remote_command.py`、`test_preview.py`、`test_remote.py` | `test_tui.py` 单文件 3,895 行 / 95 用例 / **89 次 `app.run_test()`** + 8 次 subprocess + 3 次 `git init` | 使用 `--dist worksteal` 消除单文件长尾；中期拆分为 3–4 个主题文件 |
| **2. Web / Uvicorn + Node** | `tests/test_web.py`、`tests/test_web_ui_upgrades.py`、`tests/test_audit_views_wave2.py`、`tests/test_web_chat_controls.py`、`tests/test_session_perf.py` | `test_web.py` 46 用例（44 次 function 级启停 `uvicorn.Server`）；`test_web_ui_upgrades.py` 1,957 行 + 3 次 `node` 子进程 | 并行执行 + 评估只读场景复用 module 级 server 实例 |
| **3. Hypothesis 属性测试** | `tests/test_properties.py` | 23 用例含 **22 个 `@given`**，默认每条采样 100 次 | 在 `conftest.py` 配置双 profile：本地 `max_examples=20`，CI `max_examples=100` |
| **4. 真实子进程 / 沙箱 / Git / MCP** | `tests/test_sandbox.py`、`tests/test_mcp.py`、`tests/test_telemetry_v2.py`、`tests/test_worktrees.py`、`tests/test_composition_verify.py`、`tests/test_fault_injection.py`、`tests/test_cli.py` | 27 处 bwrap/Landlock；真实 stdio MCP 进程；18 个文件 21 处 `git init`；`test_cli.py` 63 用例 | 打标 `slow`/`subprocess`/`sandbox`，日常靠 AST 增量选测跳过未受影响文件 |

---

## 3. 架构分层与数据流

本设计严格遵守 [0008](0008-layered-architecture-guide.md) 分层规则（由 `tests/test_layering.py` 守护）：

- **L1 内核（`src/xsgent/agent/verification/`）**：
  - 拟增 `impact.py`：纯文件系统 + Python `ast` 静态分析模块，负责构建/缓存模块反向依赖图并计算 `ImpactPlan`；**不调用 `git` 子进程**，仅消费 `VerificationContext.changed_files` 与 `module_guards`。
  - 改造 `protocol.py`：`VerifyArgs` 新增可选参数 `base_ref: str | None`、`serial: bool = False`、`marker_expr: str | None = None`；`VerificationContext` 新增 `module_guards: Mapping[str, tuple[str, ...]]`。
  - 改造 `pytest_adapter.py`、`pyright_adapter.py`、`runner.py`：接入 `ImpactPlan`、`xdist` 并行参数与适配器并发执行。
- **L3 应用服务（`src/xsgent/app/verification.py`）**：
  - 扩展 `collect_changed_files(root, base_ref="HEAD")` 支持相对指定 Git 基线（如 `merge-base origin/main HEAD`）收集已跟踪变更 + 暂存区变更 + 未跟踪文件。
  - 将 `module-map.toml` 中的 `guards` 注入 `VerificationContext.module_guards`。
- **L4 入口（`scripts/verify`、CLI/TUI/Web）**：保持透传 `app/verification.py`，不重复拼接 pytest 参数。

```mermaid
flowchart TD
    A["Git 变更采集（app/verification.py）<br/>diff base..WORKTREE + untracked"] --> B["ImpactResolver（agent/verification/impact.py）"]
    B --> C{"命中全局高风险文件？<br/>conftest.py / pyproject.toml / uv.lock"}
    C -- 是 --> D["ImpactPlan(mode='full', targets=['tests'])"]
    C -- 否 --> E["AST 反向依赖 BFS + module-map guards<br/>+ 静态资产路径规则 + test_layering.py"]
    E --> F{"受影响文件数 >= 4 或占比 > 60%？"}
    F -- 占比 > 60% --> D
    F -- 否 --> G["ImpactPlan(mode='targeted', targets=[...])"]
    D --> H["PytestAdapter：自动附加 -n auto --dist worksteal"]
    G --> I["PytestAdapter：文件数 >= 4 附加 -n auto --dist worksteal"]
    H --> J["runner.py（ThreadPoolExecutor 并发 L1/L2/L3）"]
    I --> J
    J --> K["统一 VerificationReport（JUnit XML + 证据留底）"]
```

---

## 4. 分阶段详细设计

### 4.1 Phase 1：多核并行与并发安全加固

1. **依赖与默认命令**：
   - 在 `pyproject.toml` 的 `[dependency-groups].dev` 中新增 `pytest-xdist>=3.6`。
   - 更新 `README.md` 本地全量命令为 `uv run pytest -n auto --dist worksteal -q`。
2. **`PytestAdapter` 自动并行策略**：
   - 当 `not args.serial`、环境中可导入 `xdist`、且本次目标为全量目录（`"tests"`）或目标文件数 `>= 4` 时，自动注入 `["-n", "auto", "--dist", "worksteal"]`。
   - 保留 `--serial` 参数供排障与单步调试回退。
3. **前置加固审计出的 8 处测试**：
   - 放宽 `test_extension_snapshot_and_declarative.py:358`、`test_parallel.py:51`、`test_service.py:194`、`test_sleep_tool.py:121`、`test_ask_user.py:797` 的时间断言容差，或改为并发信号量断言。
   - 将 `test_evals.py:20`、`test_harness_reliability_p0.py:33`、`test_paired_benchmark.py:23` 的 `sys.modules` 写入改为 `monkeypatch.setitem`。

### 4.2 Phase 2：Git Diff + 静态 AST 反向依赖精准选测（拟增 `impact.py`）

#### 1. 核心契约

```python
@dataclass(frozen=True)
class ImpactPlan:
    mode: Literal["targeted", "full"]
    targets: tuple[str, ...]
    reasons: tuple[str, ...]          # 人类可读选测归因，写入 VerificationReport 摘要
    fallback_reason: str | None = None
```

#### 2. 反向依赖图构建与缓存
- 扫描 `src/xsgent/**/*.py` 与 `tests/test_*.py`（以及 `tests/` 下的辅助模块），使用 `ast.parse` 提取所有 `import xsgent...` 与 `from xsgent... import ...`（含相对导入规范化）。
- 构建有向图 `imported_module -> set[importer_module_or_test_file]`。
- 缓存至 `.git/xsgent-impact-cache.json`（不污染工作区，也天然隔离不同 git worktree）：
  - 每条文件记录保存 `{mtime_ns, size, imports}`；
  - 每次调用仅重新 `ast.parse` 发生变化或新增的文件，常规增量刷新耗时 < 50ms；
  - 缓存文件损坏或 schema 版本不匹配时静默丢弃并全量重建。

#### 3. 确定性选测与兜底规则（按优先级执行）
1. **全局高风险触发全量**：若 `changed_files` 命中 `tests/conftest.py`、`pyproject.toml`、`uv.lock`、`src/xsgent/__init__.py`、`src/xsgent/paths.py`，直接返回 `ImpactPlan(mode="full", targets=("tests",), fallback_reason=...)`。
2. **直接测试改动**：所有变更的 `tests/test_*.py` 直接加入目标集。
3. **AST 反向依赖扩散**：将变更的 `src/xsgent/**/*.py` 转为模块名，沿反向邻接表做 BFS，收集所有可达的 `tests/test_*.py`。
4. **模块地图守卫合并**：
   - 若 `scope == "module"`，直接取 `context.module_guards[name]`（若存在）作为测试目标，彻底修复当前传 `src/...` 目录的问题；
   - 若 `scope == "changed"` 且改动命中 `module-map.toml` 中 `shared_core = true` 的路径前缀，强制并入其 `guards`。
5. **非 Python 资产与架构守卫规则表**：
   - `src/xsgent/web/static/**` → `tests/test_web*.py`、`tests/test_mobile_swipe_js.py`、`tests/test_session_tree_js.py`；
   - `src/xsgent/tui/**` → 并入 `tests/test_tui_commands.py`（以及 AST 命中的具体 TUI 测试）；
   - `evals/*.py` → `tests/test_evals.py`、`tests/test_paired_benchmark.py`；
   - 任意 `src/xsgent/**/*.py` 改动 → 固定附带 `tests/test_layering.py`。
6. **高覆盖率自动切换全量**：若选出的测试文件数超过总测试文件数的 60%，直接切 `mode="full"`（省去超长命令行参数并利用完整收集）。
7. **零目标 fail-closed**：当 `changed_files` 非空但未映射到任何测试（例如修改了未登记的配置文件或动态加载脚本），回退 `mode="full"`，不误报 `SKIPPED`/`PASSED`。

### 4.3 Phase 3：验证链路并发化、Pyright 增量与慢测试分层

1. **L1/L2/L3 并发调度（`src/xsgent/agent/verification/runner.py`）**：
   - 将 `run_adapters()` 改为基于 `ThreadPoolExecutor(max_workers=len(adapters))` 并发执行 `ruff`、`pyright`、`pytest`，收集结果后按原 `adapters` 顺序返回，保持报告输出与事件顺序确定性。
   - 若注入了非线程安全自定义 `executor` 或仅 1 个适配器，保持同步执行。
2. **Pyright 增量模式（`pyright_adapter.py`）**：
   - 当 `scope == "changed"` 且变更仅涉及 `.py` 文件（且未改 `pyproject.toml`）时，将变更的 `.py` 文件列表作为目标传给 `pyright --outputjson <files...>`，避免每次全量扫描 7.38 万行 `tests/`；`scope == "all"` 与 CI 维持全量类型检查。
3. **测试 Markers 与 Hypothesis 双 Profile**：
   - 在 `pyproject.toml` 注册 `markers`：
     - `slow`：单用例耗时 > 1s 或高负载集成测试；
     - `tui`：Textual `run_test()` 界面测试；
     - `subprocess` / `sandbox`：真实子进程、git worktree、bwrap/Landlock、MCP stdio 测试；
     - `property`：Hypothesis 属性测试。
   - 在 `tests/conftest.py` 注册 Hypothesis profile：
     - `dev`（默认）：`max_examples=20, deadline=None`；
     - `ci`（当 `CI=true` 或 `XSGENT_HYPOTHESIS_PROFILE=ci` 时自动激活）：`max_examples=100`。
4. **拆分 `tests/test_tui.py`（中期）**：
   - 按功能域将 3,895 行的 `test_tui.py` 拆分为 `test_tui_chat.py`、`test_tui_settings.py`、`test_tui_explorer.py`、`test_tui_sessions.py`，同时降低 AST 增量选测粒度与单文件收集耗时。

### 4.4 Phase 4：Git 生命周期三层门禁与 CI 并行化

| 层级 | 触发时机 | 推荐命令 | 目标耗时 |
| --- | --- | --- | --- |
| **L-Dev（编码反馈）** | 每次改动后（人或 Agent 触发） | `python scripts/verify --level L3 --scope changed` | 3–10 秒 |
| **L-Commit（本地提交前）** | 手动或可选 `.git/hooks/pre-commit` | `uv run ruff check .` + `python scripts/verify --level L3 --scope changed --marker "not slow"` | < 5 秒 |
| **L-Push / CI（合入兜底）** | `git push` 或 GitHub Actions PR/Push | 全量 `ruff` + 全量 `pyright` + `evals` + `uv run pytest -n auto --dist worksteal -q` | < 60 秒 |

`.github/workflows/ci.yml` 同步拆分为 3 个并行 job（共享 `uv` 缓存）：
- `lint-and-type`：`ruff check .` + `pyright` + `node --check`；
- `eval-smoke`：`evals/run.py --dry-run` + `evals/paired_benchmark.py --fake --repeat 2`；
- `pytest`：`XSGENT_HYPOTHESIS_PROFILE=ci uv run pytest -n auto --dist worksteal -q`。

---

## 5. 安全性与 Fail-Closed 边界

- **动态导入与反射防漏选**：AST 无法覆盖 `importlib.import_module()` 或声明式插件发现；通过 `shared_core = true` 强制拉起 `guards`、全局配置变更升级全量、以及 `L-Push / CI` 全量兜底三道防线消除漏检风险。
- **缓存隔离与自愈**：AST 缓存放在 `.git/` 目录下（支持独立 git worktree 各自的 `git-dir`），绝不进入版本控制；解析失败自动重建，不阻断测试运行。
- **可观测性**：`PytestAdapter` 在 `VerificationReport.summary` 中显式标注本次运行模式（例如 `pytest [targeted: 8/156 files, xdist=auto]: 64 tests passed` 或 `pytest [full: fallback=conftest_changed, xdist=auto]`），方便人和 Agent 审计覆盖范围。

---

## 6. 验收口径与基线对比

实施 Phase 1 之前，先在当前基线 `89e7c7e` 上记录 3 组实测对照数据：

```bash
# 1. 全量基线与 Top 30 最慢用例
uv run pytest -q --durations=30

# 2. 模拟只改单个业务模块（如 src/xsgent/agent/todo.py）时的 scripts/verify 耗时
python scripts/verify --level L3 --scope changed

# 3. 启用 xdist 后连续跑 3 轮验证零抖动
for i in 1 2 3; do uv run pytest -n auto --dist worksteal -q || break; done
```

**验收目标**：
1. 全量 `pytest` 墙钟耗时较单进程基线下降 **≥ 60%**（4 核及以上机器目标 3–5× 提速），连续 3 轮零抖动失败；
2. 修改单个非核心业务模块（未改测试文件）运行 `scripts/verify --level L3 --scope changed`，不再退回全量 156 文件，端到端耗时 **≤ 10 秒**；
3. `scripts/verify --level L3 --scope module --module agent_branch` 精确执行 `module-map.toml` 中的 `guards` 用例；
4. `tests/test_layering.py` 零新增白名单，全量架构守卫通过。

---

## 7. 可拆分的实施清单

1. **PR 1（Phase 1：并行与并发加固）**：
   - `pyproject.toml` 加入 `pytest-xdist` 并注册 `markers`；
   - 加固 5 处紧时间断言与 3 处 `sys.modules` 写入；
   - `PytestAdapter` 接入 `-n auto --dist worksteal` 与 `--serial`；
   - 补测 `tests/test_verification_adapters.py`。
2. **PR 2（Phase 2：Git 感知 AST 增量选测）**：
   - 新增 `src/xsgent/agent/verification/impact.py` 及缓存机制；
   - 扩展 `app/verification.py`（`--base`、`module_guards`）与 `PytestAdapter._resolve_targets()`；
   - 新增 `tests/test_verification_impact.py`（覆盖直接改动、多层传递依赖、`shared_core`、静态 JS 映射、全局文件兜底、缓存失效自愈）。
3. **PR 3（Phase 3 & 4：并发验证链路、Hypothesis 双 profile 与 CI 拆分）**：
   - `runner.py` `run_adapters()` 并发化；
   - `pyright_adapter.py` 支持 `--scope changed` 增量文件检查；
   - `tests/conftest.py` 注册 Hypothesis `dev`/`ci` profile；
   - `.github/workflows/ci.yml` 拆分为 3 个并行 job，更新 `README.md`。
4. **PR 4（可选中期瘦身）**：
   - 拆分 `tests/test_tui.py` 并根据 `--durations=30` 实测结果补全 `@pytest.mark.slow`。
