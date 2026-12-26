# 0028 可信 Harness 工程闭环设计

- **日期**：2026-12-27
- **状态**：Phase 0–4 主体已实施（2026-12-27，实施裁决、偏离与未做项见[决策 0043](../decisions/0043-trustworthy-harness-verification-implementation.md)）
- **范围**：xsgent 自身研发 Harness、工具链验证、分支验收、架构守卫、审计指标
- **关联设计**：
  - [0008 分层架构指南](0008-layered-architecture-guide.md)
  - [0022 开发工具链工程化集成](0022-dev-toolchain-integration.md)
  - [0024 Agent 工程范式](0024-agent-engineering-paradigms.md)
  - [0025 作用域化升权](0025-scoped-write-grants.md)
  - [0026 验收作为意图与熵增守门人](0026-verification-as-intent-and-entropy-gate.md)
- **关联决策**：
  - [0036 工具管线与 Auto review](../decisions/0036-tool-pipeline-and-auto-review.md)
  - [0037 验收 Phase 0–1 实施记录](../decisions/0037-verification-phase01-implementation.md)
  - [0043 可信 Harness 工程闭环 Phase 0–4 实施记录](../decisions/0043-trustworthy-harness-verification-implementation.md)

---

## 1. 摘要

xsgent 已经具备权限、审批、沙箱、工具管线、自动评审、分支验收、架构守卫、属性测试、审计和遥测等基础能力。当前主要问题是这些能力还没有完全连接成一条可复用、可比较、可回放的工程闭环。

本设计把可信 Harness 定义为五个连续阶段。

```text
问题或需求
  ↓
改前约束与影响面
  ↓
确定性执行与分级验证
  ↓
分支验收与结构审查
  ↓
合入后组合验证
  ↓
任务级指标与错误归因
  ↓
把重复错误沉淀为新的护栏
```

本设计的核心原则如下。

1. 能由确定性代码完成的工作交给确定性代码。
2. 模型负责意图理解、方案选择、未知问题探索和推进工作。
3. 权限、参数、预算、状态和审计由 Harness 强制执行。
4. verifier 负责语义验收和结构审查，不重复充当第二个开发代理。
5. 单分支通过不等于合入后正确，组合级验证必须独立存在。
6. 每条新护栏都必须有明确的拦截对象、降级方式和收益指标。
7. 新增能力复用现有 L1/L2/L3 契约，不创建 CLI、TUI、Web 各自维护的平行业务逻辑。

本设计不引入新的权限轴，不替代 `ToolPipeline`，不删除 `verify` 链路，也不把所有操作封装成固定工具。未知问题仍然保留 `run_command`、`ssh_exec` 等通用执行路径。

---

## 2. 现状与问题边界

### 2.1 已经具备的能力

| 能力 | 现有落点 | 本设计的处理方式 |
|---|---|---|
| 分层架构守卫 | `tests/test_layering.py` | 继续作为确定性架构门禁 |
| 单源契约守卫 | `tests/test_architecture_contracts.py` | 扩展到验证配置和功能地图契约 |
| 工具参数和结构化输出 | `agent/tools.py`、`agent/structured.py` | 作为验证适配器和工具管线的基础 |
| 工具执行前门控 | `agent/tool_pipeline.py` | 继续承载权限前的可组合策略 |
| 自动风险评审 | `agent/auto_review.py` | 保持实验性和 fail-closed 语义 |
| 工作区权限与沙箱 | `agent/permissions.py`、`sandbox_*` | 不在本设计中重复实现 |
| Edit → Verify 遥测 | `app/audit/verification.py` | 增加任务级聚合和结果报告关联 |
| 分支验收 | `agent/branch/engine.py`、`verify-task` | 按设计 0026 完成 Phase 2–3 |
| 属性测试 | `tests/test_properties.py` | 扩展工具管线、权限和分支状态性质 |
| 输出留底 | `agent/result_tools.py`、`output_filter.py` | 验证报告只引用证据，保留原始输出 |
| 后台任务 | `agent/background.py` | 长时间验证继续使用后台任务 |

### 2.2 主要缺口

#### 缺口一，验证命令尚未形成统一的结果协议

当前系统能够识别验证命令、标记验证等级和检测掩码失败，但 Agent 仍可能需要自行拼接命令、解析原始文本并判断失败原因。不同工具缺少统一的状态、证据、环境和预算字段。

#### 缺口二，错误还没有稳定地回流为护栏

目前已有大量架构测试和运行时门控，但 Bug、verifier 退回和重复工具失败还没有统一的错误归因协议。相同问题可能继续依赖提示词或人工经验。

#### 缺口三，分支验收的确定性事实仍不完整

设计 0026 已记录 `review_facts.py`、acceptance item 一致性、退回收敛、diff 膨胀和 verifier 成本熔断尚未全部落地。verifier 仍可能重复开发分支已完成的工作。

#### 缺口四，合入后缺少组合级验证

`worktree_apply` 当前主要负责冲突预检和 checkpoint。多个单独通过的 worktree 合入后，缺少一个统一的组合检查阶段。

#### 缺口五，指标偏向工具和回合，任务级决策不足

已有遥测能够记录单次工具执行和 Edit → Verify 状态，但还需要把验证覆盖率、返工、退回、回归和成本关联到完整任务。

---

## 3. 目标与非目标

### 3.1 目标

1. 提供统一的验证执行入口和结构化验证报告。
2. 让 Agent 消费确定性摘要和证据引用，减少解析原始日志的工作。
3. 把 Bug、重复失败和 verifier 退回转化为可执行的护栏候选。
4. 完成设计 0026 的 verifier 确定性事实、成本和收敛控制。
5. 为 `worktree_apply` 增加配置驱动的合入后组合验证。
6. 建立任务级指标，评估护栏是否降低错误、返工和人工成本。
7. 保持 L0–L4 单向依赖，保持既有权限和审计语义向后兼容。

### 3.2 非目标

1. 不实现通用的形式化验证系统。
2. 不要求所有工具都有专用适配器。
3. 不把 `run_command` 变成不可用的封闭工具。
4. 不自动删除或自动修复所有存量反模式。
5. 不让 verifier 具备写入主工作区或修改分支的能力。
6. 不追求零人工 Review。
7. 不把 LLM 评审结果当作确定性事实。
8. 不硬编码 Python、pytest 或 xsgent 专属逻辑到通用 Harness 核心。

---

## 4. 目标架构

### 4.1 五层闭环

| 层级 | 责任 | 主要判定源 |
|---|---|---|
| L1 改前上下文 | 识别架构红线、共享层、下游消费点和受影响测试 | `AGENTS.md`、功能地图、符号和引用分析 |
| L2 确定性执行 | 运行命令、解析结果、分类失败、保留证据 | 验证适配器、后台任务、执行环境 |
| L3 分支自证 | 由开发分支完成代码、测试和架构守卫 | ruff、pyright、pytest、架构契约 |
| L4 语义验收 | 审查 acceptance、非目标、范围和结构熵增 | `review_facts`、worktree diff、结构化 review |
| L5 合入组合门禁 | 检查多个分支合入后的全局状态 | `worktree_apply`、组合验证命令、主线工作树 |

每层只处理上一层不能可靠处理的问题。L4 不重复跑 L3 已报告且有证据的全量检查。L5 不逐行重新审查每个分支，而是检查合入后的整体约束。

### 4.2 模块边界

新增模块和职责如下。

| 模块 | 层级 | 职责 |
|---|---|---|
| `agent/verification/models.py` | L1 | 验证报告、工具报告、诊断、环境和下一动作的数据模型 |
| `agent/verification/protocol.py` | L1 | 适配器协议、执行协议和状态枚举 |
| `agent/verification/runner.py` | L1 | 统一调度、超时、输出预算和证据留底 |
| `agent/verification/adapters.py` | L1 | 内置适配器注册和适配器发现 |
| `agent/verification/ruff_adapter.py` | L1 | ruff JSON 结果解析 |
| `agent/verification/pyright_adapter.py` | L1 | pyright JSON 或标准输出结果解析 |
| `agent/verification/pytest_adapter.py` | L1 | pytest JUnit XML 或标准输出结果解析 |
| `agent/verification/facts.py` | L1 | 任务级验证事实和错误归因候选 |
| `agent/branch/review_facts.py` | L1 | 分支验收确定性事实，复用验证事实协议 |
| `app/audit/verification.py` | L3 | 任务级聚合、指标和展示模型 |
| `app/verification.py` | L3 | CLI、TUI、Web 共用的验证服务入口 |

这些模块不得依赖 `cli`、`tui`、`web`。CLI、TUI 和 Web 只调用 `app/verification.py`，不自行执行验证编排。

### 4.3 统一执行协议，保留领域语义

所有验证工具共享执行外壳，具体结果保留领域模型。

```text
VerificationReport
  ├── execution
  │     ├── command_id
  │     ├── argv
  │     ├── cwd
  │     ├── started_at
  │     ├── duration_ms
  │     ├── environment
  │     └── evidence_ref
  ├── status
  ├── checks
  ├── diagnostics
  ├── failures
  ├── budget
  ├── next_actions
  └── raw_evidence_refs
```

`ruff` 输出诊断，`pyright` 输出类型诊断，`pytest` 输出测试用例报告。它们共用执行元数据和状态字段，不强行使用相同的领域结果类型。

---

## 5. 数据契约

### 5.1 状态枚举

验证协议至少包含以下状态。

```python
class VerificationStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    TOOL_MISSING = "tool_missing"
    PARSE_FAILED = "parse_failed"
    DENIED = "denied"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
```

`exit_code != 0` 且无法解析失败详情时必须是 `parse_failed` 或 `failed`，不能返回 `passed`。工具缺失、权限拒绝、超时和取消必须与测试失败分开。

### 5.2 执行环境

```python
@dataclass(frozen=True)
class ExecutionEnvironment:
    cwd: str
    workspace_root: str
    git_head: str | None = None
    dirty: bool | None = None
    tool_version: str | None = None
    python_version: str | None = None
    platform: str | None = None
    seed: int | None = None
```

执行环境用于回放和比较。外部命令只承诺尽可能可复现，不能把环境差异伪装成确定性结果。

### 5.3 验证报告

```python
@dataclass(frozen=True)
class VerificationReport:
    report_id: str
    task_id: str | None
    status: VerificationStatus
    tool: str
    execution: ExecutionMetadata
    summary: str
    diagnostics: tuple[Diagnostic, ...] = ()
    failures: tuple[Failure, ...] = ()
    next_actions: tuple[str, ...] = ()
    raw_evidence_refs: tuple[str, ...] = ()
```

约束如下。

- `status=passed` 时不能存在未处理的失败诊断。
- `status=parse_failed` 时必须保留原始输出引用。
- 摘要只用于快速理解，不能替代原始证据。
- 所有列表都必须有数量或输出预算上限。
- 结构化报告写入会话审计，不直接塞入模型 transcript 的完整原文。

### 5.4 错误归因事件

新增或扩展统一事件 `harness/guard_candidate`。

```json
{
  "type": "harness/guard_candidate",
  "task_id": "task-id",
  "source": "verifier|tool|test|human_review|merge_check",
  "category": "schema|static_guard|runtime_guard|test|verifier|prompt_only",
  "reason": "integration_conflict",
  "recurrence": "repeated",
  "summary": "共享层变更未覆盖下游调用点",
  "evidence_refs": ["out-12", "worktree-7"],
  "proposed_guard": "test|schema|lint|runtime|documentation",
  "owner_module": "agent.branch",
  "at": "..."
}
```

该事件只提出护栏候选，不自动修改代码或自动启用规则。候选规则需要通过测试和人工确认后进入仓库。

### 5.5 验证范围

验证报告必须区分三种范围。

- `execution_scope` 表示命令实际运行的目录和目标。
- `affected_scope` 表示本次改动可能影响的模块和文件。
- `display_scope` 表示展示给模型或界面的结果范围。

不能因为只展示改动文件，就丢弃其他文件中的新错误，也不能据此报告全仓 clean。

---

## 6. 统一验证入口

### 6.1 入口形态

第一阶段提供一个可被人和 Agent 共用的入口。优先选择项目脚本入口，最终可以提供 CLI 别名。

```bash
scripts/verify --level L1 --changed
scripts/verify --level L2 --changed
scripts/verify --all
```

若后续接入应用服务，再提供：

```bash
xsgent verify --level L1 --changed
```

两种入口必须调用相同的 `app.verification` 服务，不得各自实现规则。

### 6.2 参数模型

```python
class VerifyArgs(BaseModel):
    level: Literal["L1", "L2", "L3"] = "L1"
    scope: Literal["changed", "module", "all"] = "changed"
    modules: tuple[str, ...] = ()
    timeout_seconds: int | None = None
    output_budget: int = 12000
    background: bool = False
```

硬限制如下。

- `output_budget` 设置最小和最大范围。
- `timeout_seconds` 不能绕过全局上限。
- `modules` 只能匹配功能地图中的已知模块，未知模块返回结构化错误。
- `background=true` 必须通过现有 `JobManager` 执行。
- 验证入口不得自动扩大工作区写权限。

### 6.3 首批适配器

第一阶段只实现三个适配器。

| 适配器 | 固定执行方式 | 结构化结果 |
|---|---|---|
| ruff | `ruff check --output-format json` | 文件、行列、规则、消息、修复建议 |
| pyright | 使用 JSON 输出或受控标准输出解析 | 文件、行列、严重级别、消息 |
| pytest | 优先 JUnit XML，失败时保留标准输出 | 测试总数、失败、错误、跳过、耗时 |

适配器实现必须包含以下方法。

```python
class VerificationAdapter(Protocol):
    name: str

    def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]: ...

    def parse(
        self,
        completed: CompletedExecution,
        context: VerificationContext,
    ) -> VerificationReport: ...
```

模型只传语义参数。固定 flag、输出格式和安全选项由适配器生成。

### 6.4 失败处理

| 失败情况 | 报告状态 | Agent 可采取的动作 |
|---|---|---|
| 可执行文件不存在 | `tool_missing` | 安装或选择替代工具 |
| 命令超时 | `timed_out` | 缩小范围或后台执行 |
| 权限拒绝 | `denied` | 请求权限或调整范围 |
| 输出格式非法 | `parse_failed` | 查看 `out-N` 原始证据 |
| 测试或检查失败 | `failed` | 按结构化失败项修复 |
| 用户取消 | `cancelled` | 停止当前闭环 |

适配器不得把无法解析的失败转成 clean。

---

## 7. 分支验收增强

本节是设计 0026 Phase 2–3 的具体实施边界。本设计不重新定义 branch 数据模型，而是补齐已有未实施项。

### 7.1 acceptance item 强一致性

`verify=True` 已经要求非空 `acceptance`。后续增加可选的 `acceptance_items`，用于需要逐条举证的任务。

每个 item 包含：

- `id`
- `statement`
- `kind`，取 `behavior`、`boundary` 或 `non_goal`
- 可选 `evidence`

`branch_review.items` 必须满足：

- item id 唯一
- 不能出现未知 id
- 不能遗漏要求审查的 id
- `fail` 或 `unverifiable` 不能与 `approve=true` 共存
- `non_goal` 也必须有举证结论

兼容策略保持如下。

- 旧字符串 `acceptance` 可以继续使用。
- `branch_require_review_items=false` 时旧分支不强制生成 items。
- 传入 items 后立即进行一致性校验。
- 新会话和高风险共享层任务可以通过配置强制 items。

### 7.2 确定性 review facts

新增 `src/xsgent/agent/branch/review_facts.py`，从已有 WorktreeStore 和 Git 状态获取事实。

至少包含：

- `applicable`
- `conflicts`
- `sibling_overlaps`
- `dirty_overlaps`
- `out_of_scope_files`
- `changed_files`
- `lines_added`
- `lines_deleted`
- `base_commit`
- `behind_main_commits`
- `write_scopes`
- 版本号冲突
- 设计和决策编号冲突
- 架构白名单新增
- 共享层命中

事实采集器必须是纯确定性代码，不能调用 LLM。无法读取某一项时要返回字段级的 `unknown` 或错误说明，不能静默删除字段。

`review_facts` 传给 verifier 的内容必须有字符上限，并保留对应的原始证据引用。

### 7.3 verifier 成本护栏

新增配置项，默认值如下。

```toml
[branch_verifier]
enabled = true
timeout_seconds = 180
max_turns = 15
token_limit = 400000
```

配置覆盖顺序保持项目现有规则。

```text
配置文件 < 环境变量 < 当前会话显式设置
```

建议环境变量如下。

```text
XSGENT_BRANCH_VERIFIER_TIMEOUT_SECONDS
XSGENT_BRANCH_VERIFIER_MAX_TURNS
XSGENT_BRANCH_VERIFIER_TOKEN_LIMIT
```

达到任意上限时：

1. 取消 verifier 当前任务。
2. 记录 `branch/review_invalid`。
3. 记录具体熔断原因和已消耗资源。
4. 走现有 fail-closed 退回逻辑。
5. 不自动放行，不自动修改 worktree。

### 7.4 退回收敛

每次 `approve=false` 记录：

- `reason_class`
- 失败 item 数量
- diff 总行数
- verifier 是否重复执行检查
- 反馈摘要
- 当前 review round

连续两轮相同 `reason_class`，或者 diff 行数持续增长超过配置比例时，向续修代理注入收敛指令。达到最大 review round 后进入 `blocked`，升级给 Trunk 或用户。

收敛指令只能提供方向，不能改变 fail-closed 语义。

---

## 8. 合入后组合验证

### 8.1 触发规则

`worktree_apply` 增加可选的 `verify_command`，由应用层配置传入。通用引擎不硬编码 pytest。

建议触发规则如下。

| 情况 | 行为 |
|---|---|
| 配置了 `verify_command` | 每次成功 apply 后执行组合验证 |
| 未配置且只应用单个低风险 worktree | 返回提醒，不自动执行全量检查 |
| 未配置且应用多个 worktree | 返回高优先级 `next_action` |
| 未配置且触及共享核心层 | 返回高优先级 `next_action` |
| 预检冲突 | 不执行组合验证，保留 checkpoint |
| 组合验证失败 | 返回 `ok=false` 和 checkpoint 引用 |

### 8.2 组合验证输入

组合验证运行前记录：

- apply 前 HEAD
- apply 后 HEAD
- 应用的 worktree id 列表
- 文件重叠和共享层命中
- 当前工作区 dirty 状态
- 验证命令 argv
- 执行环境

组合验证不得把分支报告简单拼接成“全绿”。它必须在合入后的工作树上重新判断全局契约。

### 8.3 组合验证报告

`worktree_apply` 的结果增加以下字段。

```python
@dataclass(frozen=True)
class CompositionCheckResult:
    attempted: bool
    status: VerificationStatus | None
    command: tuple[str, ...] = ()
    report_id: str | None = None
    checkpoint: str | None = None
    reason: str | None = None
```

apply 成功但组合验证失败时，不能自动回滚或删除用户改动。保留 checkpoint，向调用方返回可执行的恢复和修复信息。

---

## 9. 错误到护栏的工程流程

### 9.1 触发来源

以下事件都可以生成护栏候选。

- 同类工具失败在同一任务出现两次。
- verifier 因同一 `reason_class` 连续退回。
- 合入后组合验证发现新回归。
- 发生退出码为 0 但内容显示失败的掩码验证。
- 用户或人工 Review 重复指出同一架构问题。
- Agent 违反工具 Schema 或重复绕过拒绝结果。

### 9.2 归因分类

统一使用两个维度。

`category` 表示可以落地的控制层。

```text
schema
static_guard
runtime_guard
test
verifier
prompt_only
```

`reason_class` 表示问题语义。

```text
intent_mismatch
missing_item
scope_creep
integration_conflict
over_engineering
test_gap
permission_boundary
tool_contract
external_environment
```

优先级规则如下。

1. 能由 Schema 拦截的，不增加 Prompt 规则。
2. 能由 AST、Git 或配置契约拦截的，不依赖 verifier。
3. 能由回归测试证明的，增加测试并关联验证命令。
4. 只能通过语义判断的问题，保留 verifier 或人工闸门。
5. 只能依赖偏好或经验的问题，才放入 skill 或 Prompt。

### 9.3 护栏进入仓库的流程

```text
候选事件
  ↓
确认是否重复或高影响
  ↓
选择控制层和 owner_module
  ↓
增加最小测试或规则
  ↓
跑对应验证矩阵
  ↓
观察至少两个真实任务
  ↓
决定保持、放宽或删除
```

护栏候选不自动改动 `AGENTS.md`，也不自动新增债务白名单。

---

## 10. 功能地图

新增可选的 `docs/harness/module-map.toml`，作为机器可消费的短索引。它不替代源代码和架构文档。

示例：

```toml
[module.agent_branch]
path = "src/xsgent/agent/branch"
layer = "L1"
shared_core = true
entrypoints = ["engine.py", "schemas.py"]
downstream = ["agent.loop", "app.turns", "web.hub"]
guards = [
  "tests/test_branch_engine.py",
  "tests/test_branch_integration.py",
  "tests/test_layering.py",
]
verify = [
  "uv run pytest -q tests/test_branch_engine.py",
  "uv run pytest -q tests/test_branch_integration.py",
]
```

功能地图的约束如下。

- 路径必须存在。
- 层级必须匹配架构定义。
- 测试路径必须存在。
- 不记录凭据、绝对路径和个人机器信息。
- 地图变化必须通过 `test_architecture_contracts.py`。
- 地图只用于推荐影响面和验证命令，不能替代真实依赖分析。

第一阶段只维护高风险共享模块，不要求覆盖全仓。

---

## 11. 指标和审计

### 11.1 任务级指标

每个任务尽量关联一个 `task_id`。任务级聚合至少包含：

- 编辑回合数
- 编辑后验证覆盖率
- 首次验证通过率
- 最终验证通过率
- 修复循环次数
- verifier 退回率
- verifier 无效或超时率
- 组合验证回归率
- 同类错误复发率
- 首次 CI 通过率
- 总 token
- 验证 token
- 总耗时
- 人工介入次数
- 工具重复调用次数
- 误拒或误报次数

### 11.2 指标口径

所有比率都必须同时记录分子、分母和样本置信度。没有可比较样本时记录 `unknown`，不能写成零。

建议的基本公式如下。

```text
verify_coverage_rate
  = 编辑后至少执行一次验证的回合数 / 发生编辑的回合数

first_pass_verify_rate
  = 编辑后第一次验证通过的回合数 / 执行过验证的编辑回合数

repeat_error_rate
  = 已有护栏覆盖的问题再次发生次数 / 已有护栏覆盖的问题总发生次数

composition_regression_rate
  = 合入后组合验证失败的 apply 次数 / 执行组合验证的 apply 次数
```

分母为零时返回 `unknown`。

### 11.3 评估规则

新增护栏至少观察两个真实任务或一个明确的回归样本集，再决定是否扩大范围。发现误拒、解析失败或成本上升时，优先改进护栏本身，不通过放宽所有权限来绕过问题。

---

## 12. 分阶段实施计划

### Phase 0，协议和数据基础

交付内容：

1. 新建 `agent/verification/` 包。
2. 实现状态枚举、执行环境、验证报告和适配器协议。
3. 增加统一证据引用和输出预算。
4. 增加 `harness/guard_candidate` 事件模型。
5. 增加 `docs/harness/module-map.toml` 的格式和契约测试。

验收：

- 新包不违反 L0–L4 分层。
- 旧工具执行和旧审计事件字段保持兼容。
- 报告序列化和旧日志读取通过测试。

### Phase 1，首批验证适配器

交付内容：

1. ruff、pyright、pytest 适配器。
2. `scripts/verify` 入口。
3. L1、L2、changed、module、all 参数。
4. 工具缺失、超时、解析失败和掩码失败处理。
5. 验证报告接入会话审计和 `out-N` 证据。

验收：

- 相同输入可以稳定解析为相同报告。
- `exit_code != 0` 不会被报告为 passed。
- 解析失败保留原始证据。
- Agent 可以从报告中直接得到失败文件、测试和下一动作。

### Phase 2，分支验收完善

交付内容：

1. `acceptance_items` 和 `branch_review.items` 一致性校验。
2. `review_facts.py` 完整事实采集。
3. verifier 成本配置和三重熔断。
4. `reason_class`、失败 item 和 diff 行数接入收敛判断。
5. verifier 只消费确定性事实，不重复运行已报告的全量检查。

验收：

- 缺少 acceptance item 时不能伪造通过。
- `applicable=false`、冲突、编号冲突和白名单新增都能进入事实摘要。
- verifier 超时或 token 超限一定 fail-closed。
- 连续退回不会无限循环。

### Phase 3，合入后组合验证

交付内容：

1. `worktree_apply` 增加 `verify_command`。
2. 组合验证在合入后的工作树执行。
3. 记录 apply 前后提交和执行环境。
4. 组合检查失败返回 checkpoint 和结构化报告。
5. 共享核心或多 worktree 合入时生成高优先级提醒。

验收：

- 单分支通过但组合后失败时可以被检测。
- 组合检查失败不丢失用户修改。
- 未配置命令时不会在通用引擎中硬编码 pytest。
- 组合验证结果进入审计和任务指标。

### Phase 4，错误闭环和能力模型

交付内容：

1. 护栏候选聚合和重复错误统计。
2. `ToolCapabilities` 能力模型。
3. 共享层变更到验证命令的映射。
4. Top 高频错误的最小静态规则。
5. 任务级报表和趋势比较。

验收：

- 同类问题可以从事件追溯到护栏。
- 高危工具的审批不再只依赖 `read_only`。
- 新规则都有对应测试、owner 和误拒指标。

---

## 13. 受影响文件和测试矩阵

### 13.1 预期新增文件

| 文件 | 用途 |
|---|---|
| `src/xsgent/agent/verification/__init__.py` | 验证包公开导出 |
| `src/xsgent/agent/verification/models.py` | 数据模型 |
| `src/xsgent/agent/verification/protocol.py` | 适配器协议 |
| `src/xsgent/agent/verification/runner.py` | 统一执行器 |
| `src/xsgent/agent/verification/adapters.py` | 适配器注册 |
| `src/xsgent/agent/verification/ruff_adapter.py` | ruff 适配器 |
| `src/xsgent/agent/verification/pyright_adapter.py` | pyright 适配器 |
| `src/xsgent/agent/verification/pytest_adapter.py` | pytest 适配器 |
| `src/xsgent/agent/verification/facts.py` | 任务级事实 |
| `docs/harness/module-map.toml` | 共享模块功能地图 |
| `scripts/verify` | 人和 Agent 共用入口 |

### 13.2 预期修改文件

| 文件 | 修改范围 |
|---|---|
| `src/xsgent/agent/branch/review_facts.py` | 分支事实采集和渲染 |
| `src/xsgent/agent/branch/models.py` | acceptance 与 review 历史字段 |
| `src/xsgent/agent/branch/schemas.py` | review items 和配置 Schema |
| `src/xsgent/agent/branch/engine.py` | 事实、成本、收敛和验收接入 |
| `src/xsgent/agent/worktrees.py` | apply 后组合检查 |
| `src/xsgent/agent/loop.py` | 最小胶水和配置透传 |
| `src/xsgent/config.py` | verifier 和验证配置 |
| `src/xsgent/app/verification.py` | 应用服务入口 |
| `src/xsgent/app/audit/verification.py` | 任务级聚合 |
| `tests/test_architecture_contracts.py` | 功能地图和版本契约 |
| `tests/test_layering.py` | 新模块分层守卫 |

### 13.3 测试矩阵

| 领域 | 测试 |
|---|---|
| 协议序列化 | `tests/test_verification_protocol.py` |
| 适配器解析 | `tests/test_verification_adapters.py` |
| 工具缺失和超时 | `tests/test_verification_runner.py` |
| 掩码失败 | `tests/test_harness_reliability_p0.py` |
| 分支事实 | `tests/test_review_facts.py` |
| acceptance 一致性 | `tests/test_branch_engine.py` |
| verifier 熔断 | `tests/test_subagent.py`、`tests/test_branch_engine.py` |
| 组合验证 | `tests/test_worktrees.py`、`tests/test_telemetry_v2.py` |
| 属性测试 | `tests/test_properties.py` |
| 分层和单源契约 | `tests/test_layering.py`、`tests/test_architecture_contracts.py` |
| 全量门禁 | `uv run ruff check . && uv run pyright && uv run pytest -q` |

---

## 14. 兼容性、风险和回滚

### 14.1 向后兼容

- 新增数据字段必须有安全默认值。
- 旧 session、旧 branch snapshot 和旧 JSONL 可以继续读取。
- 旧工具事件保持原字段，新增字段只做可选扩展。
- 未配置验证适配器时保留 L3 通用执行路径。
- 未配置 `verify_command` 时 `worktree_apply` 保持现有 apply 行为，只增加提醒。
- 自动评审继续默认关闭。

### 14.2 主要风险

#### 解析器误判

适配器可能把工具输出解析错误。处理方式是返回 `parse_failed`，保留原始证据，不报告 clean，并记录适配器错误指标。

#### 约束误拒

新护栏可能阻断合法操作。第一阶段新架构事实默认作为 focus 提示，不直接自动拒绝。只有稳定观察后才能升级为硬门禁。

#### 验证成本增加

组合验证和结构化解析会增加进程、时间和存储成本。必须记录耗时、token、重复调用和收益，再决定默认触发范围。

#### 功能地图过期

功能地图不是依赖分析的唯一事实源。契约测试保证路径有效，实际调用点仍需通过符号和 AST 分析确认。

#### verifier 退回震荡

继续保留最大 review round 和 `blocked` 升级。收敛指令只能辅助修复，不能自动放宽验收条件。

### 14.3 回滚策略

每个 Phase 独立提交和验证。出现严重回归时：

1. 关闭新配置开关。
2. 保留报告和审计读取能力。
3. 停止新的自动触发路径。
4. 保留已有权限、沙箱和分支验收链路。
5. 根据失败报告修复适配器或规则后重新启用。

不通过删除日志、扩大权限或新增债务白名单处理回归。

---

## 15. 默认决策

| 决策点 | 默认值 | 原因 |
|---|---|---|
| 验证入口 | `scripts/verify` 先行，应用服务复用同一实现 | 先降低集成范围，保持人和 Agent 共用 |
| 首批适配器 | ruff、pyright、pytest | 与当前 Python 项目验证链路直接匹配 |
| 验证结果 | 统一执行外壳，保留领域 payload | 避免不同工具被强行套同一语义 |
| 解析失败 | `parse_failed`，保留原文 | 不能把未知结果报告为成功 |
| verifier 默认超时 | 180 秒 | 避免沿用当前 1200 秒上限失控 |
| verifier 最大轮数 | 15 轮 | 约束重复推理和工具调用 |
| verifier token 上限 | 400K | 保留足够语义审查能力并限制失控成本 |
| 组合验证 | 配置驱动 | 通用引擎不硬编码项目测试命令 |
| 新架构事实 | 初期提示，不自动拒绝 | 先观察误报和真实收益 |
| `verify` 默认值 | 保持 `False` | 只有高风险任务显式开启验收 |
| L3 通用命令 | 保留 | 工程化工具是加速路径，不是能力上限 |
| `read_only` 审批语义 | 后续引入能力模型 | 只读不等于无副作用 |

---

## 16. 完成标准

本设计完成后，至少应满足以下条件。

1. Agent 和人可以通过同一验证入口运行首批项目检查。
2. 验证结果有统一状态、执行环境、结构化失败项和证据引用。
3. 解析失败、超时、工具缺失和权限拒绝不会被伪装成测试失败或成功。
4. `verify=True` 的分支验收具备 acceptance、事实、成本和收敛边界。
5. 多分支合入后可以执行组合级检查，并保留失败 checkpoint。
6. 任务级指标可以区分工具成功、回合成功、分支通过和合入后成功。
7. 重复错误可以生成护栏候选并追踪其后续复发率。
8. 新增模块通过分层测试，不引入 UI 平行实现和新增架构债务白名单。
9. 旧会话、旧日志、旧工具事件和未配置适配器的行为保持兼容。
10. 全量门禁通过。

```bash
uv run ruff check .
uv run pyright
uv run pytest -q
```

---

## 17. 当前实现盘点（2026-12-27，实施后更新）

本节记录实施基线（Phase 0–4 实施前）与当前状态；实施裁决与偏离见决策 0043。

| 能力 | 当前状态 | 证据与处理 |
|---|---|---|
| Phase 0–1 的分支验收基础 | 已实现 | 设计 0037 记录了 `verify=True` 非空 acceptance、verifier 只读、fail-closed、review round 上限等已落地内容。 |
| `acceptance_items` 逐条验收 | 已实现 | `branch/schemas.py`、`branch/engine.py` 校验条目一致性与逐条举证；`require_review_items` 控制是否强制。 |
| 完整 `branch/review_facts.py` | 已实现 | 组合 `WorktreeStore.status()` 全字段与撞号/版本冲突/白名单增量/共享层命中。 |
| verifier 成本熔断和退回收敛 | 已实现 | 180s / 15 轮 / 400K token 默认上限；连续同因退回与 diff 膨胀触发收敛指令与 `harness/guard_candidate`。 |
| 统一 VerificationReport 协议 | 已实现 | `src/xsgent/agent/verification/`、`app/verification.py`、`scripts/verify`。 |
| ruff、pyright、pytest 适配器 | 已实现 | 固定 argv 与 JSON/JUnit 解析；`finalize_report` 保证非零退出码绝不报 passed。 |
| 合入后组合验证 | 已实现 | `worktree_apply` 可选 `verify_command`/`worktree_post_apply_cmd`，记录 `composition_check` 与 `worktree/composition_verified`。 |
| 任务级 Harness 指标和护栏候选 | 已实现（主体） | `app/audit/verification.py::aggregate_harness_metrics`；会话审计新增 `harness_metrics`。静态规则沉淀待后续。 |
| 0025 scoped write grant 与私有 tmp | 未实现 | 0025 仍是独立基础设施设计。0028 只依赖其执行边界，不在本稿重复实现权限模型。 |
| 0027 分支树视图 | 独立实施 | 只读展示和 `worktree.tree` RPC 不并入 Harness。后续可消费验证状态，但不执行验证。 |

### 17.1 实施前探查命令

每个 Phase 开始前执行下面的命令，结果写入任务记录。命令失败时先修复环境或记录阻塞，不把失败伪装成验证失败。

```bash
git status --short
uv run pytest -q tests/test_layering.py tests/test_architecture_contracts.py
uv run ruff check .
uv run pyright
uv run pytest -q
```

检查设计编号和版本契约：

```bash
python - <<'PY'
from pathlib import Path
for directory in (Path("docs/designs"), Path("docs/decisions")):
    seen = {}
    for path in sorted(directory.glob("[0-9][0-9][0-9][0-9]-*.md")):
        key = path.name[:4]
        seen.setdefault(key, []).append(str(path))
    for key, paths in seen.items():
        if len(paths) > 1:
            raise SystemExit(f"重复编号 {key}: {paths}")
print("document numbers: ok")
PY
```

### 17.2 并发实施边界

可以并发进行的工作必须使用独立 worktree，并且写入范围不得重叠。

| 工作 | 可并发条件 | 依赖 |
|---|---|---|
| 验证协议模型与适配器解析 | 只写 `agent/verification/` 与对应测试 | Phase 0 数据模型先完成 |
| 分支验收 schema 扩展 | 只写 `agent/branch/models.py`、`schemas.py` 与分支测试 | Phase 0 公共模型完成 |
| 审计事件和聚合 | 只写 `app/audit/` 与审计测试 | 报告字段稳定 |
| `scripts/verify` 入口 | 只写脚本和 CLI 接入测试 | runner 和 app 服务完成 |
| Web/TUI 展示 | 只写前端和协议消费层 | 报告查询接口稳定 |

不得并发修改以下共享文件：

- `agent/loop.py`
- `agent/branch/engine.py`
- `agent/worktrees.py`
- `config.py`
- `app/turns.py`

这些文件必须先完成下游消费点和受影响测试清单，再由单一分支做最小胶水修改。

## 18. 可直接执行的操作手册

以下步骤是本设计的唯一实施入口。每个阶段完成后独立提交、独立验收，失败时只回滚当前阶段。不得把未完成阶段标记为已完成。

### Step 0：建立基线和任务边界

1. 确认工作区没有无关改动，记录 `git status --short`。
2. 建立本阶段 worktree，写入范围限制为本阶段表格中的文件。
3. 阅读 `AGENTS.md`、本设计第 17 节、相关现有测试和下游调用点。
4. 记录基线命令的退出码、耗时和失败摘要。
5. 如果基线已有失败，先分类为环境、存量失败或本阶段回归，不能把存量失败归因于新代码。

### Step 1：Phase 0，建立验证协议

目标是先有稳定的数据契约，不改变现有工具调用行为。

实施顺序：

1. 新建 `src/xsgent/agent/verification/__init__.py`。
2. 在 `models.py` 定义 `VerificationStatus`、`ExecutionEnvironment`、`ExecutionMetadata`、`Diagnostic`、`Failure`、`VerificationReport`。
3. 在 `protocol.py` 定义 `VerifyArgs`、`VerificationContext`、`CompletedExecution` 和 `VerificationAdapter` 协议。
4. 在 `runner.py` 只实现执行外壳，复用现有工具执行、超时、后台任务、输出留底和沙箱策略，不复制权限逻辑。
5. 在 `facts.py` 先提供报告引用和字段级 unknown 表达，不接入 verifier 状态机。
6. 增加 `harness/guard_candidate` 的事件模型和旧日志兼容测试。
7. 增加最小 `docs/harness/module-map.toml`，只登记高风险共享模块。
8. 更新 `tests/test_layering.py` 和 `tests/test_architecture_contracts.py`，保证新模块分层正确、路径真实存在、测试路径有效。

Phase 0 验收：

```bash
uv run pytest -q tests/test_verification_protocol.py tests/test_layering.py tests/test_architecture_contracts.py
uv run ruff check src/xsgent/agent/verification tests
uv run pyright
```

退出条件：报告可以序列化和反序列化，旧日志可读取，未改变旧 `run_command`、权限和审计行为。

### Step 2：Phase 1，接入首批验证适配器

目标是让人和 Agent 使用同一验证入口，并且永远区分通过、失败、超时、拒绝和解析失败。

实施顺序：

1. 实现 `ruff_adapter.py`，固定 `ruff check --output-format json` 参数。
2. 实现 `pyright_adapter.py`，优先使用稳定 JSON 输出，无法使用时保留标准输出并返回 `parse_failed`。
3. 实现 `pytest_adapter.py`，优先使用 JUnit XML，失败时保留完整输出引用。
4. 实现适配器注册表，未知适配器返回结构化错误。
5. 实现 `scripts/verify`，参数只接受 `--level`、`--changed`/`--module`/`--all`、超时、输出预算和后台选项。
6. 新建 `src/xsgent/app/verification.py`，CLI、TUI、Web 只调用该服务，不各自拼接验证命令。
7. 把报告摘要接入会话审计和 `out-N` 证据引用，完整原文留在结果存储，不直接塞进 transcript。
8. 测试工具缺失、非零退出码、超时、权限拒绝、非法输出、退出码为零但内容失败等情况。

Phase 1 验收：

```bash
scripts/verify --level L1 --changed
scripts/verify --level L2 --changed
scripts/verify --all
uv run pytest -q tests/test_verification_adapters.py tests/test_verification_runner.py tests/test_harness_reliability_p0.py
```

每个报告必须能回答：运行了什么、在哪里运行、对应哪个 Git HEAD、结果是什么、证据在哪里、下一步做什么。

### Step 3：Phase 2，合并 0026 的分支验收后续项

目标是让 verifier 消费确定性事实，避免成为第二个开发代理。

实施顺序：

1. 在 `branch/models.py` 增加 `AcceptanceItem`、`ReviewItemVerdict`、`ReviewRoundRecord` 的兼容字段。
2. 在 `branch/schemas.py` 增加 `acceptance_items` 和 `branch_review.items`，校验唯一 ID、未知 ID、遗漏 ID，以及 approve 与 fail/unverifiable 的冲突。
3. 新建或补齐 `agent/branch/review_facts.py`，只组合 `WorktreeStore.status()`、Git 状态、VerificationReport 和架构契约事实，不重复实现底层采集。
4. 补齐 `applicable`、冲突、重叠、越界文件、改动行数、基线、落后主线、版本号冲突、设计编号冲突、债务白名单变化和共享层命中等字段。
5. 让 verifier 默认消费事实和证据引用，不重复运行已经有完整报告的全量检查。
6. 增加 verifier 超时、最大轮数和 token 熔断。熔断后记录原因，沿用现有 fail-closed 退回逻辑。
7. 记录 `reason_class`、失败条目数量、diff 行数和是否重复检查，连续相同原因或 diff 持续膨胀时注入收敛指令。
8. 限制 `engine.py` 为最小胶水接入。确定性采集和收敛判断放在独立模块。

Phase 2 验收：

```bash
uv run pytest -q tests/test_review_facts.py tests/test_branch_engine.py tests/test_subagent.py
uv run pytest -q tests/test_layering.py tests/test_architecture_contracts.py
```

必须验证：空 acceptance 不能通过、事实缺失显示 unknown、verifier 超时不能放行、连续退回不会无限循环、只读 verifier 不获得写仓库能力。

### Step 4：Phase 3，合入后组合验证

目标是区分“单分支通过”和“组合后仍然正确”。

实施顺序：

1. 在 `worktree_apply` 增加可选 `verify_command`，命令由应用层配置提供。
2. 复用统一验证 runner 执行组合检查，不在 `worktrees.py` 重新实现 ruff、pyright 或 pytest 解析。
3. 记录 apply 前 HEAD、apply 后 HEAD、worktree ID、重叠信息、dirty 状态、执行环境和报告 ID。
4. 组合检查失败时返回 checkpoint 和结构化报告，不自动回滚、不删除用户修改。
5. 未配置命令时，单个低风险 worktree只提示，多 worktree 或共享核心命中时返回高优先级 next action。
6. 将 `worktree/composition_verified` 接入审计和任务指标。
7. 让 0027 的分支树视图只消费组合验证状态，不在 `branch_tree.py` 中执行验证。

Phase 3 验收：

```bash
uv run pytest -q tests/test_worktrees.py tests/test_telemetry_v2.py
uv run pytest -q tests/test_branch_tree.py tests/test_web_contract.py
```

必须有一个测试证明两个单独通过的 worktree 合入后出现回归时，组合验证能失败并保留 checkpoint。

### Step 5：Phase 4，错误闭环和能力模型

目标是把重复失败沉淀为可审查的护栏候选，不自动修改项目规则。

实施顺序：

1. 聚合 `harness/guard_candidate`，按任务、模块、错误分类和重复次数统计。
2. 增加 `ToolCapabilities`，记录工具是否只读、是否有外部副作用、是否需要审批、是否支持结构化结果。
3. 建立共享模块到验证命令的映射，优先覆盖 `agent/branch`、`permissions`、`worktrees`、`app/turns` 等核心模块。
4. 对最高频且证据充分的问题增加最小 Schema、AST、测试或运行时护栏。
5. 在任务级报表中同时显示错误复发率、验证成本、误拒率和人工介入次数。
6. 观察至少两个真实任务或一个固定回归样本集，再决定启用、放宽或删除新护栏。

Phase 4 验收：

```bash
uv run pytest -q tests/test_audit_modular_and_task.py tests/test_properties.py
uv run ruff check .
uv run pyright
uv run pytest -q
```

护栏候选不得自动修改 `AGENTS.md`，不得自动新增债务白名单，不得通过扩大权限消除失败。

## 19. 每个任务的交付检查表

实现任何一个 Phase 或子任务时，交付信息必须包含：

1. 修改文件和未修改文件。
2. 下游消费点和受影响测试。
3. 新增或修改的数据字段及旧数据默认值。
4. 执行过的命令、退出码和结果摘要。
5. 是否改变权限、审批、沙箱、日志或恢复语义。
6. 是否重复实现了已有采集、解析或展示逻辑。
7. 失败项、未知项和未执行项。
8. 回滚方式和关闭配置开关的方式。

一个阶段只有在以下条件同时满足时才可以标记完成：

- 代码、测试和文档状态一致。
- 旧会话、旧日志和旧工具行为通过兼容测试。
- `tests/test_layering.py` 没有新增债务白名单。
- 相关 Phase 验收命令通过。
- 全量门禁通过，或明确记录当前独立存量失败及其证据。
- 至少一个 verifier 或人工检查确认没有把底层权限逻辑重复搬进 Harness。
