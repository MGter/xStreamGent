# 设计稿 0026：验收作为意图与熵增守门人（Verification as Intent & Entropy Gate）

- **日期**：2026-12-26
- **状态**：内容已并入[设计稿 0028：可信 Harness 工程闭环](0028-trustworthy-harness-engineering.md)。本稿保留为问题分析、Phase 0–1 实施记录与历史证据，不再作为独立实施计划。Phase 2–3 的后续工作统一按 0028 执行。
- **关联设计**：
  - [设计稿 0008：分层架构指南](0008-layered-architecture-guide.md)（L0–L4 模块职责与单源数据契约）
  - [设计稿 0017：统一分支引擎](0017-unified-branch-engine.md)（§4.4 `verify=True` 自动验收闭环、工具可见性矩阵、`VERIFIER_NOTE`）
  - [设计稿 0020：核心基础设施加固](0020-core-infrastructure-hardening.md)（验收覆盖与用量结算）
  - [设计稿 0024：Agent 工程范式](0024-agent-engineering-paradigms.md)（§1 组合正确性案例）
  - [设计稿 0025：作用域化升权](0025-scoped-write-grants.md)（只读角色临时目录；本稿 §2.2、§2.3 与 §5.2 依赖它）
- **实测证据来源**：本机 `~/.xsgent/sessions/*/branches/` 会话日志（2026-12-26，5 个含分支图的会话，6 次 `branch/reviewed`，7 个 verifier 分支快照）

> **给实施者（AI / 工程师）的执行约定**：
> 1. 按 **Phase 0 → Phase 1 → Phase 2 → Phase 3** 顺序分批交付；每个 Phase 独立可编译、可测试、可回滚。
> 2. 严格遵守 `tests/test_layering.py` 的 L0–L4 分层红线与 R1/R3/R4 规则：
>    - `src/xsgent/config.py` 为 **L0**，禁止导入 `xsgent.agent.*`；
>    - `src/xsgent/agent/branch/*`、`worktrees.py`、`project_context.py`、`prompt.py` 为 **L1**，禁止导入 `app`/`extensions`/`cli`/`tui`/`web`；
>    - **禁止新增跨模块私有符号导入（R4）**：任何跨文件复用的函数/常量不得以下划线 `_` 开头，且 `agent/branch/` 下新增公开符号必须同步导出到 `src/xsgent/agent/branch/__init__.py`（含 `__all__`）。
> 3. **禁止向超长文件堆砌新逻辑**：确定性事实采集与退回收敛评估统一写入新模块 `src/xsgent/agent/branch/review_facts.py`，对 `loop.py`（234KB）和 `engine.py`（2971 行）仅做最小胶水接入。
> 4. 若用户未另行覆盖 §7 决策点，**一律按 §7 中标注的“默认实施值”推进**。
> 5. 每个 Phase 完成后必须全绿运行：`uv run ruff check . && uv run pyright && uv run pytest -q`。

---

> **文档状态说明**：本稿的独立实施计划已停止。Phase 0–1 的已落地内容、实测数据和决策背景继续有效。`acceptance_items`、完整 `review_facts`、verifier 成本护栏、退回收敛和合入后组合验证等未完成事项，统一迁移到 0028 的实施阶段，不再在本稿单独维护。

## 1. 统一命题与口径对齐

### 1.1 一句话结论

AI 编码加速后，系统最大的风险不再是“单测过不了”，而是**单次需求测试绿灯、多轮演进后意图漂移与架构持续腐化**。

- **根因**：RLVR 等训练奖励只奖励“通过单测”，不奖励“架构保持干净”；意图与模块边界（`T2`、`T3` 隐变量）无法仅靠代码反推，又常散落在改代码时模型看不到的文档里。叠加超长文件（`loop.py` 234KB、`session.py` 140KB）导致的上下文盲区，以及单分支验证覆盖不到合入组合，最终极易演化出改共享逻辑误伤下游（Bad Case 1）或多端各写一套平行实现（`chatroom_verify_handler.go` 类问题）；坏代码合入后又会被后续 agent 模仿，形成“癌变”。
- **对策**：不能把“防架构侵蚀与意图漂移”寄托在模型自觉或口头约定上，必须将防线固化到 **Harness 机制（产品通用层）+ 仓库守卫（工程治理层）**：改前注入短小不变量并做影响面清单，改中由开发分支自证确定性检查，交付前由 Harness 计算确定性事实、由 `verifier` 充当“**向上守意图、向下守熵增**”的阀门与压缩器，合入后再由组合门禁兜底跨分支回归。

### 1.2 全链路防守视图

```mermaid
flowchart LR
    S1["1. 改前约束与影响面"] --> S2["2. 单分支开发与规模控制"]
    S2 --> S3["3. 确定性事实与守卫前置"]
    S3 --> S4["4. Verifier 意图与熵增阀门"]
    S4 -->|"approve=false"| S5["5. 分类退回与收敛守卫"]
    S5 --> S2
    S4 -->|"approve=true 结构化结论"| S6["6. Trunk 决策与合入后组合验证"]
```

### 1.3 三处关键口径对齐

1. **架构守卫测试由谁执行**：`tests/test_layering.py`、白名单增量检查、单源契约测试属于**确定性守卫**，由开发分支必跑并由 Harness 在 `review_facts.py` 以纯 diff/AST/git 方式采集事实；`verifier` 在只读沙箱中**不重复手跑全量测试**（既省 token 又避免只读沙箱升权摩擦），只消费确定性事实并聚焦机器判不了的语义腐化（如新增平行实现、偷懒简化需求）。在非分支/通用场景的 `verify-task` skill 中，则明确要求核对守卫测试与白名单无新增。
2. **Trunk 不重跑检查 vs. 合入后组合验证**：对象不同，并不冲突。**单分支层面**，Trunk 不复核、不重跑已通过 `verifier` 的单分支检查；**合入后组合层面**，在 `worktree_apply`（尤其多分支合入或触及共享层）之后，通过确定性组合检查验证整体不回归。
3. **产品通用 Harness vs. xsgent 自身仓库治理**：通用引擎不硬编码 `pytest` 或 `xsgent` 专属模块名；组合检查命令通过配置项传入，仓库专属契约放在 `AGENTS.md` 与 `tests/test_architecture_contracts.py`。

---

## 2. 现状代码事实、实测证据与六大缺口

### 2.1 `verify=True` 现状代码链路（已核验行号）

1. **触发与参数校验**：
   - `src/xsgent/agent/branch/schemas.py:147-166`：`BranchSpawnArgs.acceptance: str = ""` 可选，`verify: bool = False`，**无非空联动校验**。
   - `src/xsgent/agent/branch/engine.py:1559-1562`：分支单轮 `result.status == "completed"` 且 `handle.snapshot.verify` 为真时调用 `_enter_awaiting_review`。
2. **事实采集（关键浪费点）**：
   - `src/xsgent/agent/branch/engine.py:1631-1655`：`_collect_worktree_facts` 调用 `store.finish(...)` 和 `store.status(wt_id)`，但**只拼接了 4 个字段**（`diff_stat / changed_files / out_of_scope_files / dirty_overlaps`）。
   - **重要代码事实**：`src/xsgent/agent/worktrees.py:620-653` 的 `WorktreeStore.status(ref, check_applicable=True)` **已经计算并返回了** `applicable`、`conflicts`、`sibling_overlaps`、`lines_added`、`lines_deleted`、`base_commit`、`write_scopes`，但 `_collect_worktree_facts` 将它们全部丢弃了！
3. **派生 verifier**：
   - `src/xsgent/agent/branch/engine.py:1666-1737`：原分支置 `awaiting_review` 并 `_release_slot`；全局预算检查后派生 `verify-<branch_id>-r{round}`，`role="verifier"`、`context="clean"`、`verify=False`、`keep_alive=False`、同 `depth`、不绑定 worktree；`acceptance` 仅在非空时拼进 prompt（`engine.py:1698`）。
4. **verifier 权限、工具与成本边界**：
   - `src/xsgent/agent/loop.py:1437-1441`：强制 `sandbox_cap = SandboxMode.READ_ONLY`。
   - `src/xsgent/extensions/features.py:487-495`：`ExpertSpec(name="verifier", tools="all", skills=("verify-task",))`，导致 `verifier` 工具列表里仍暴露了 `write_file`/`edit_file`（尽管沙箱拦写），且 `description` 写着“跑构建/测试/检查脚本”。
   - `src/xsgent/agent/branch/schemas.py:475-497,556-567,598-606`：branch 工具为 `signal_emit(fact/blocker)` / `facts_read` / `branch_review`；worktree 工具为 `worktree_list/status/diff`；`VERIFIER_NOTE` 写着“**需要时跑相关检查**”。
   - `src/xsgent/config.py:49,61` 与 `loop.py:1596-1625`：verifier 继承通用分支默认值 `DEFAULT_SUBAGENT_MAX_TURNS = 100` 与 `DEFAULT_SUBAGENT_TIMEOUT_SECONDS = 1200`（20 分钟），且**没有任何单轮 token 上限**。
5. **结论处理与续修**：
   - `src/xsgent/agent/loop.py:4916-4929` 校验 `BranchReviewArgs` 后调用 `engine.submit_review(...)`（`engine.py:1739-1781`）。
   - `src/xsgent/agent/branch/engine.py:1783-2016`：未调 `branch_review` 自动追问 1 次，仍未调或异常/超时结束则 fail-closed 强制退回并记 `branch/review_invalid`；`approve=false` 递增 `review_rounds`，达 `max_review_rounds=3`（`models.py:51`）转 `blocked` 升级 Trunk，否则注入 `kind="branch_review"` 信封复用原上下文与原 `worktree_id` 续修。
6. **持久化耦合点（易漏）**：
   - `src/xsgent/agent/branch/continuation.py:24-56` 的 `SavedBranch` 与 `engine.py:673-720` 的 `restore_state()` 显式列举了 `BranchHandle` 的所有审阅状态字段；新增运行态字段时必须同步考虑持久化兼容。
7. **Trunk 与合入侧**：
   - `src/xsgent/agent/worktrees.py:772-874` 与 `loop.py:4976-5025`：`worktree_apply` 只做 `git apply --check` 冲突预检 + 自动拍 checkpoint，不做合入后组合级检查。

### 2.2 真实运行数据（本机日志，2026-12-26）

| 指标 | 实测数值 |
|---|---|
| verifier 分支快照 | 7 个（`verify-p0-review-r1`、`verify-phase1-delta-r1`、`verify-phase2a-pairing-r1/r2`、`verify-plugins`、`verify-agent-eng-p2b-r1/r2`） |
| verifier 累计 token | 10,823,406（占同期全部分支 144,081,292 的 **7.5%**） |
| 单个失控样本 `verify-plugins` | 1 轮 **timeout**（受 1200s / 100 轮默认上限放纵），烧掉 7,096,344 token（占 verifier 总花费 **65.6%**） |
| 其余 6 个 verifier 均值 | ~621K token/轮（其中相当比例花在重复执行 pytest/pyright/ruff） |
| `branch/reviewed` 统计 | 6 次：4 次 `approve=true`、2 次 `approve=false`；`review_invalid` / `review_missing` 均为 0 |
| 2 次真实退回原因 | ① 配对票据单次消费在容量边界失败（真实功能 bug）+ pyright 3 处类型报错 + 旧测试 4 failed；② 无法干净合入主线（`applicable=false`）+ 决策/需求编号与版本号撞车 |
| 因 `out_of_scope_files` / `dirty_overlaps` 退回 | **0 次**（退回意见里反而明确确认“5 文件无越界、无 dirty overlap”） |
| 重复执行与只读沙箱摩擦 | 多次重复跑开发分支已报告的 `pytest`/`pyright`/`ruff`；2 次通过意见记录“只读沙箱无可写临时目录，pytest 启动退出 1”；`verify-agent-eng-p2b-r2` 因此连续触发 7 次升权审批（见 `0025` §1.1） |

> 样本量仅 6 次验收，结论属**方向性**信号；因此 Phase 1 先补齐 `reason_class` 与 `reran_checks` 遥测，再据实校准后续结构化门槛。

### 2.3 全链路六大缺口汇总

| # | 缺口 | 代码/文件依据 | 直接后果 |
|---|---|---|---|
| 1 | 架构文档在改代码时不可见、易被压缩或过期 | `project_context.py:24-26,201-222` 仅注入 `AGENTS.md`/`XSGENT.md`（16K/32K）；`instruction_cleaning.py` 压缩长文档；bootstrap 无过期校验 | `docs/designs/` 与 ADR 覆盖不到改代码一刻；过期 `AGENTS.md` 误导模型 |
| 2 | 代码反推不出下游影响面（`T2`） | `prompt.py:19-38` 要求小步修改、查 git 历史，但未要求枚举下游调用点 | 改共享逻辑时局部通过、下游受损（Bad Case 1） |
| 3 | 守卫只覆盖 import 方向，超长文件放大盲区 | `tests/test_layering.py:16-70,226-262` 只管 L0–L4 import 与 `KNOWN_R1/R3/R4_DEBT`；`loop.py`(234KB)、`session.py`(140KB)、`output_filter.py`(71KB)、`tools.py`(58KB) 超 2000 行默认分页 | 单源契约靠口头约定，易造多端平行实现；大文件挤爆上下文 |
| 4 | 验收退化为“第二遍 Dev”且缺架构信号 | `verify=True` 允许空 `acceptance`；`VERIFIER_NOTE` + `tools="all"` 诱发重跑检查并触发只读沙箱升权；`verify-task` 与 `app/audit/review.py:22-28` 不检查架构退化 | 同一 oracle 付两次钱，漏掉意图偏离、平行实现与白名单扩容 |
| 5 | 确定性事实薄、退回无收敛、成本无护栏 | `_collect_worktree_facts` 丢弃 `applicable`/`conflicts`；`branch_review` 仅自由文本；无 diff 膨胀守卫；verifier 沿用 1200s / 100 轮 / 无 token 上限 | 合并冲突与编号撞车靠人肉发现；连续打回越修越脏；单轮可烧 7.1M token |
| 6 | 单分支通过 ≠ 合入组合正确 | `worktree_apply` 仅做 patch 冲突预检（`worktrees.py:772-874`），无合入后组合验证 | 多分支各自绿灯、合入主线后回归（`0024` §1） |

---

## 3. 设计原则、五层职责矩阵、硬不变量与非目标

### 3.1 四条核心原则

1. **验收不是第二遍 Dev，而是意图与熵增的双重阀门**：向上守**意图**（逐条对照 `acceptance` 与非目标），向下守**结构与熵增**（改动克制、无防御性堆砌、无平行实现、不破模块边界）。
2. **每层只回答上一层无法自证的问题**：确定性、便宜的检查尽量左移，不让昂贵的 LLM 验收重复执行开发分支已跑过的测试。
3. **规范必须可执行**：能用静态分析、确定性 git/AST 事实、单源契约断言证明的，一律做成代码守卫，不依赖提示词自觉。
4. **verifier 是面向 Trunk 的信息压缩器**：原始 diff 与过程日志留在分支侧，只向 Trunk 回流结构化结论。

### 3.2 五层职责与判定源（Oracle）矩阵

| 层级 | 只回答 | 判定源（Oracle） | 不算它的活 |
|---|---|---|---|
| L1 改前上下文与探查 | 改动受哪些红线约束、波及哪些下游 | `AGENTS.md` 顶置不变量与对应表、`explorer` 输出的消费点/调用链/受影响测试 | 实现与验收判定 |
| L2 开发分支（Dev） | 我改得对不对、跑不跑得过 | 编译、`ruff`、`pyright`、单测、仓库架构守卫测试（确定性、便宜、必跑） | 需求理解是否对齐、跨分支冲突 |
| L3 确定性检查（Harness/CI） | 可机检的边界、守卫与合入前提是否干净 | `out_of_scope_files`/`dirty_overlaps`/`sibling_overlaps`、`applicable`/冲突/`behind_main_commits`、编号与版本唯一性、白名单增量、静态异味 | 需要理解业务意图的判断 |
| L4 verifier（语义阀门） | `acceptance` 是否逐条满足、是否越界/腐化/平行实现 | 结构化 `acceptance_items` 逐条对照 + `worktree_diff` + L3 确定性事实块 | 重跑开发分支已报告的测试；编写新测试脚本 |
| L5 Trunk 与合入后组合门禁 | 跨分支冲突、全局架构一致性、合入后整体回归、被升级的两难 | 各分支 `branch_review` 结构化结论 + worktree 重叠事实 + `worktree_apply` 后全量组合检查 | 逐分支复核实现细节或重跑单分支检查 |

### 3.3 必须保留的硬不变量

1. **严禁从自然语言推断通过**：未调用 `branch_review` 追问 1 次 + 强制 fail-closed 退回 + 记录 `branch/review_invalid` 不可破坏（`engine.py:1812-1874`）。
2. **`approve=false` 必带非空 `feedback`**，默认复用原上下文与同一 `worktree_id` 续修（`engine.py:1926-2016`）。
3. **`max_review_rounds=3`** 上限与超限 `blocked` 升级 Trunk 不变，禁止自动无限重试。
4. **verifier 只读权限不变**：强制 `SandboxMode.READ_ONLY`，不得 `branch_spawn`，不得 `worktree_apply`（`loop.py:1437-1441,4718-4719`）。
5. **`max_active_branches=1` 不死锁**：进入 `awaiting_review` 时释放槽位确保 verifier 可立即启动（`engine.py:1670-1671`）。
6. **旧快照与旧日志向后兼容**：`BranchSnapshot`、`BranchSpec`、`SavedBranch`、`BranchReviewArgs` 新增字段全部带安全默认值，旧 JSON/JSONL 反序列化零报错。

### 3.4 目标与非目标

- **目标**：堵住空 `acceptance` 空转与重复跑测试；用确定性事实前置合并冲突、编号撞车与白名单扩张；建立分类退回、收敛守卫与单轮成本护栏；补齐改前不变量、影响面、单源契约断言与合入后组合验证。
- **非目标**：不删除 `verify` 链路；不把 `verify` 默认值改为 `True`；不引入 LLM 自动放行器；不放开 verifier 源码只读沙箱（只读临时目录交由 `0025`）；不堆砌冗长 Rubric 提示词；不在 verifier 中编写新测试脚本。

---

## 4. 数据契约、配置与模块边界总览

### 4.1 涉及文件与分层地图

| 路径 | 层级 | 改动类型 | 职责 |
|---|---|---|---|
| `AGENTS.md` | 仓库文档 | 修改（Phase 0） | 顶置短句架构红线、改动→守卫对应表、共享层影响面与大文件约定 |
| `src/xsgent/extensions/builtin/skills/verify-task/SKILL.md` | L2 扩展 | 修改（Phase 0） | 增补架构守卫测试与白名单无新增核对条款 |
| `src/xsgent/prompt.py` | L1 | 修改（Phase 0） | `SYSTEM_PROMPT` 补充改共享逻辑前枚举下游调用点 |
| `tests/test_architecture_contracts.py` | 测试 | **新建**（Phase 0/2） | 单源契约测试（版本号同步、设计/决策号唯一、公开导出完整、`AGENTS.md` 路径有效） |
| `src/xsgent/agent/branch/models.py` | L1 | 修改（Phase 1/2） | `AcceptanceItem`、`ReviewItemVerdict`、`ReviewRoundRecord`、枚举常量、`BranchSpec`/`BranchSnapshot` 增量字段 |
| `src/xsgent/agent/branch/schemas.py` | L1 | 修改（Phase 1/2/3） | `BranchSpawnArgs` 校验、`BranchReviewArgs` 扩充、`VERIFIER_NOTE`/`TRUNK_NOTE`/`STRATEGY_GUIDE` 更新 |
| `src/xsgent/agent/branch/review_facts.py` | L1 | **新建**（Phase 2/3） | 确定性事实采集器 `collect_review_facts()` 与退回收敛评估 `evaluate_review_convergence()` |
| `src/xsgent/agent/branch/engine.py` | L1 | 修改（Phase 1/2/3） | 参数强校验、事实块接入、`submit_review` 逐条一致校验、退回收敛注入、角色遥测 |
| `src/xsgent/agent/branch/continuation.py` | L1 | 修改（Phase 1/2） | `SavedBranch` 新增可选默认字段，保障跨回合恢复不丢失审阅上下文 |
| `src/xsgent/agent/branch/__init__.py` | L1 | 修改（Phase 1/2/3） | 导出所有新增公开类型、常量与函数（同步 `__all__`） |
| `src/xsgent/extensions/features.py` | L2 | 修改（Phase 1） | `verifier` 专家改为 `tools="inspect"` 并更新 `description`/`persona` |
| `src/xsgent/project_context.py` | L1 | 修改（Phase 2） | 新增 `InstructionIssue` 与 `validate_instruction_file()` 过期校验 |
| `src/xsgent/agent/worktrees.py` | L1 | 修改（Phase 2） | `WorktreeApplyArgs` 增加可选 `verify_command: str | None = None` |
| `src/xsgent/config.py`、`src/xsgent/app/turns.py`、`src/xsgent/app/preferences.py` | L0/L3 | 修改（Phase 2/3） | 新增 verifier 成本护栏与组合检查配置项并透传至 `Agent` |
| `src/xsgent/agent/loop.py` | L1 | 最小胶水（Phase 1/2/3） | 透传 `branch_review` 新参数、`worktree_apply` 组合检查执行、verifier 单轮超时/步数/token 熔断 |

### 4.2 核心数据模型（`src/xsgent/agent/branch/models.py`）

所有新增类型使用 `from __future__ import annotations`、`@dataclass(frozen=True)`、完整 type hints 与 `to_dict()`/`from_dict()`：

```python
import re

AcceptanceKind = Literal["behavior", "boundary", "non_goal"]
ReviewVerdict = Literal["pass", "fail", "unverifiable"]
ReviewReasonClass = Literal[
    "intent_mismatch",
    "missing_item",
    "scope_creep",
    "integration_conflict",
    "over_engineering",
    "test_gap",
]

ACCEPTANCE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
MAX_ACCEPTANCE_ITEMS = 8
MAX_REVIEW_SUMMARY_CHARS = 400
VALID_ACCEPTANCE_KINDS: frozenset[str] = frozenset({"behavior", "boundary", "non_goal"})
VALID_REVIEW_VERDICTS: frozenset[str] = frozenset({"pass", "fail", "unverifiable"})
VALID_REVIEW_REASON_CLASSES: frozenset[str] = frozenset(
    {
        "intent_mismatch",
        "missing_item",
        "scope_creep",
        "integration_conflict",
        "over_engineering",
        "test_gap",
    }
)


@dataclass(frozen=True)
class AcceptanceItem:
    """结构化单条验收断言（Phase 2）。"""

    id: str
    statement: str
    kind: AcceptanceKind = "behavior"
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AcceptanceItem:
        raw_kind = str(data.get("kind") or "behavior")
        kind: AcceptanceKind = (
            cast(AcceptanceKind, raw_kind) if raw_kind in VALID_ACCEPTANCE_KINDS else "behavior"
        )
        return cls(
            id=str(data["id"]).strip(),
            statement=str(data.get("statement") or "").strip(),
            kind=kind,
            evidence=str(data.get("evidence") or "").strip(),
        )


@dataclass(frozen=True)
class ReviewItemVerdict:
    """verifier 对单条验收断言的举证结论（Phase 2）。"""

    id: str
    verdict: ReviewVerdict
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewItemVerdict:
        raw = str(data.get("verdict") or "unverifiable")
        verdict: ReviewVerdict = (
            cast(ReviewVerdict, raw) if raw in VALID_REVIEW_VERDICTS else "unverifiable"
        )
        return cls(
            id=str(data["id"]).strip(),
            verdict=verdict,
            evidence=str(data.get("evidence") or "").strip(),
        )


@dataclass(frozen=True)
class ReviewRoundRecord:
    """单轮验收历史记录（供收敛守卫、diff 膨胀检测与离线审计使用）。"""

    round_num: int
    reviewer: str
    approve: bool
    reason_class: ReviewReasonClass | None = None
    feedback: str = ""
    items: tuple[ReviewItemVerdict, ...] = ()
    diff_lines_total: int | None = None
    failed_item_count: int | None = None
    reran_checks: bool | None = None
    invalid: bool = False
    at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_num": self.round_num,
            "reviewer": self.reviewer,
            "approve": self.approve,
            "reason_class": self.reason_class,
            "feedback": self.feedback,
            "items": [item.to_dict() for item in self.items],
            "diff_lines_total": self.diff_lines_total,
            "failed_item_count": self.failed_item_count,
            "reran_checks": self.reran_checks,
            "invalid": self.invalid,
            "at": self.at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewRoundRecord:
        raw_rc = data.get("reason_class")
        rc: ReviewReasonClass | None = (
            cast(ReviewReasonClass, raw_rc)
            if isinstance(raw_rc, str) and raw_rc in VALID_REVIEW_REASON_CLASSES
            else None
        )
        raw_items = data.get("items") or []
        items = tuple(
            ReviewItemVerdict.from_dict(x) for x in raw_items if isinstance(x, dict) and x.get("id")
        )
        raw_diff = data.get("diff_lines_total")
        raw_failed = data.get("failed_item_count")
        raw_reran = data.get("reran_checks")
        return cls(
            round_num=int(data.get("round_num") or 1),
            reviewer=str(data.get("reviewer") or "verifier"),
            approve=bool(data.get("approve", False)),
            reason_class=rc,
            feedback=str(data.get("feedback") or ""),
            items=items,
            diff_lines_total=int(raw_diff) if isinstance(raw_diff, int) and not isinstance(raw_diff, bool) else None,
            failed_item_count=int(raw_failed) if isinstance(raw_failed, int) and not isinstance(raw_failed, bool) else None,
            reran_checks=bool(raw_reran) if isinstance(raw_reran, bool) else None,
            invalid=bool(data.get("invalid", False)),
            at=str(data.get("at") or now_iso()),
        )
```

**`BranchSpec`（`models.py:451`）新增字段**：

```python
acceptance_items: tuple[AcceptanceItem, ...] = ()
```

**`BranchSnapshot`（`models.py:501`）新增字段（均带默认值，向后兼容）**：

```python
last_review_approved: bool | None = None
last_review_reason_class: ReviewReasonClass | None = None
last_review_summary: str = ""
review_history: list[dict[str, Any]] = field(default_factory=list)
```

- `BranchSnapshot.from_dict` 必须容错读取上述 4 字段（缺省分别为 `None`、`None`、`""`、`[]`；`last_review_reason_class` 仅在合法集合内接受，否则降级 `None`）。
- `BranchSnapshot.compact_row` 新增返回：
  ```python
  "last_review_approved": self.last_review_approved,
  "last_review_reason_class": self.last_review_reason_class,
  "last_review_summary": self.last_review_summary[:MAX_REVIEW_SUMMARY_CHARS],
  ```
  使 Trunk 调用 `branch_list` / `branch_wait` 时直接读取压缩后的验收结论，无需翻查原始 diff。

**`BranchHandle`（`engine.py:402`）与 `SavedBranch`（`continuation.py:24`）新增字段**：

- `BranchHandle` 新增：
  ```python
  acceptance_items: tuple[AcceptanceItem, ...] = ()
  last_review_reason_class: ReviewReasonClass | None = None
  last_review_items: tuple[ReviewItemVerdict, ...] = ()
  last_review_reran_checks: bool | None = None
  last_review_diff_lines: int | None = None
  ```
- `SavedBranch`（`continuation.py:24-56`）新增带默认值的可选字段（确保旧 `state.json` 不报 Pydantic 校验错误）：
  ```python
  last_review_reason_class: ReviewReasonClass | None = None
  last_review_items: list[dict[str, Any]] = Field(default_factory=list)
  last_review_reran_checks: bool | None = None
  last_review_diff_lines: int | None = None
  ```
- `BranchEngine._register_handle()`（`engine.py:1158`）创建 `BranchHandle` 时同步传入 `acceptance_items=spec.acceptance_items`；`BranchEngine.restore_state()`（`engine.py:695-715`）同步还原 `acceptance_items=saved.spec.acceptance_items` 及上述 4 个可选字段；`BranchEngine.__init__()`（`engine.py:508-531`）新增参数 `require_review_items: bool = False`（由 `loop.py:_ensure_branch_engine()` 从 `self._branch_require_review_items` 透传）。

### 4.3 Pydantic 工具参数契约（`src/xsgent/agent/branch/schemas.py`）

```python
class AcceptanceItemInput(BaseModel):
    """单条结构化验收断言输入（最多 MAX_ACCEPTANCE_ITEMS=8 条）。"""

    id: str = Field(description='简短唯一标识（小写字母/数字/-/_，如 "a1"、"ng1"）。')
    statement: str = Field(description="可核对的具体断言（行为、边界或明确不做项）。")
    kind: AcceptanceKind = Field(
        default="behavior",
        description="behavior=预期行为；boundary=边界/异常约束；non_goal=明确不做项。",
    )
    evidence: str = Field(default="", description="可选：预期验证命令或证据路径。")

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not ACCEPTANCE_ID_PATTERN.fullmatch(cleaned):
            raise ValueError(f"acceptance item id 不合法：{value!r}")
        return cleaned

    @field_validator("statement")
    @classmethod
    def _validate_statement(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 500:
            raise ValueError("statement 长度必须在 1~500 字符之间")
        return cleaned


class ReviewItemVerdictInput(BaseModel):
    """`branch_review` 对单条验收断言的举证项。"""

    id: str = Field(description="对应 acceptance_items 中的条目 id。")
    verdict: ReviewVerdict = Field(description="pass=满足；fail=不满足；unverifiable=无法核验。")
    evidence: str = Field(default="", description="具体核验依据（文件路径/行号/diff 片段/事实）。")

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("review item id 不能为空")
        return cleaned
```

- **`BranchSpawnArgs` 变更**：
  - 新增字段：`acceptance_items: list[AcceptanceItemInput] | None = Field(default=None, max_length=MAX_ACCEPTANCE_ITEMS, description="可选：结构化验收条目列表（最多 8 条，含 behavior/boundary/non_goal）。")`
  - 校验唯一 `id`（`acceptance_items` 中不能有重复 `id`）。
  - 新增 `@model_validator(mode="after") def _require_acceptance_when_verify(self) -> BranchSpawnArgs`:
    ```python
    if self.verify and not self.acceptance.strip() and not self.acceptance_items:
        raise ValueError(
            "verify=true 时必须提供非空 acceptance 或至少一条 acceptance_items"
        )
    return self
    ```
- **`BranchReviewArgs` 变更**：
  - Phase 1 新增：
    ```python
    reason_class: ReviewReasonClass | None = Field(
        default=None,
        description=(
            "可选（approve=false 时建议必填）：退回原因分类——"
            "intent_mismatch / missing_item / scope_creep / "
            "integration_conflict / over_engineering / test_gap。"
        ),
    )
    reran_checks: bool | None = Field(
        default=None,
        description="可选遥测：本轮验收是否重新运行了开发分支已报告的 pytest/ruff/pyright 等检查。",
    )
    ```
  - Phase 2 新增：
    ```python
    items: list[ReviewItemVerdictInput] | None = Field(
        default=None,
        description="可选（目标含 acceptance_items 时逐条对应）：逐条判定结论与证据。",
    )
    ```
  - `@model_validator(mode="after")` 补充一致性校验：
    ```python
    if self.items:
        seen_ids: set[str] = set()
        for item in self.items:
            if item.id in seen_ids:
                raise ValueError(f"items 中存在重复条目 id：{item.id!r}")
            seen_ids.add(item.id)
        if self.approve and any(item.verdict != "pass" for item in self.items):
            bad = [f"{i.id}={i.verdict}" for i in self.items if i.verdict != "pass"]
            raise ValueError(
                f"items 中存在未通过条目（{', '.join(bad)}），不得提交 approve=true"
            )
    ```

### 4.4 配置项契约（`src/xsgent/config.py` / `app/turns.py` / `app/preferences.py`）

在 `src/xsgent/config.py` 新增常量与 `Settings` 字段（纯 L0，不导入 `agent`）：

| 常量名 | 默认值 | `Settings` 字段 | 环境变量 | 有效范围 | 阶段 |
|---|---|---|---|---|---|
| `DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS` | `180` | `branch_verifier_timeout_seconds: int` | `XSGENT_BRANCH_VERIFIER_TIMEOUT_SECONDS` | `1..3600` | Phase 3 |
| `DEFAULT_BRANCH_VERIFIER_MAX_TURNS` | `15` | `branch_verifier_max_turns: int` | `XSGENT_BRANCH_VERIFIER_MAX_TURNS` | `1..100` | Phase 3 |
| `DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT` | `400_000` | `branch_verifier_token_limit: int \| None` | `XSGENT_BRANCH_VERIFIER_TOKEN_LIMIT` | `None` 或 `>= 10_000`（`0` 视作 `None` 禁用） | Phase 3 |
| `DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS` | `False` | `branch_require_review_items: bool` | `XSGENT_BRANCH_REQUIRE_REVIEW_ITEMS` | bool | Phase 2 |
| — | `None` | `worktree_post_apply_cmd: str \| None` | `XSGENT_WORKTREE_POST_APPLY_CMD` | 非空字符串或 `None` | Phase 2 |

同步注册到 `src/xsgent/config.py` 的 `load_settings()`、`src/xsgent/app/preferences.py` 的可序列化偏好键与校验逻辑、以及 `src/xsgent/app/turns.py` 的 `Agent(...)` 构造参数。

### 4.5 遥测与 `graph.jsonl` 事件契约

| 事件名 | 写入位置 | 新增 / 扩充字段 | 说明 |
|---|---|---|---|
| `branch/reviewed` | `engine.py:submit_review` & `_handle_verifier_turn_done` | 新增 `reason_class`（str\|None）、`reran_checks`（bool\|None）、`items`（list[dict]）、`diff_lines_total`（int\|None）、`failed_item_count`（int\|None） | 旧字段 `branch_id`/`reviewer`/`approve`/`feedback`/`invalid` 全部保留 |
| `branch/usage` | `engine.py:record_usage` | 新增 `role`（str\|None）、`is_verifier`（bool） | 按角色统计 verifier token 占比 |
| `branch/completed` | `engine.py:_launch_turn` & `_handle_verifier_turn_done` | 新增 `role`（str\|None）、`is_verifier`（bool） | 汇总 verifier 终态与耗时/消耗 |
| `branch/review_convergence` | `engine.py:_handle_verifier_turn_done`（Phase 3） | `branch_id`、`round_num`、`trigger`（`"same_reason_repeat"` \| `"diff_bloat"` \| `"both"`）、`reason_class`、`prev_diff_lines`、`curr_diff_lines`、`suggest_clean_restart` | 记录收敛指令与重开建议触发 |
| `worktree/composition_verified` | `loop.py:_run_worktree_tool`（Phase 2） | `worktrees`（list[str]）、`command`（str）、`ok`（bool）、`exit_code`（int）、`duration_ms`（int） | 合入后组合级全量验证审计 |

---

## 5. 分阶段可执行实施规格

### 5.1 Phase 0：零风险高性价比防线（立即可独立实施）

#### Task 0.1：更新 `AGENTS.md`（顶部红线 + 对应表 + 影响面与大文件约定）

- **目标文件**：`AGENTS.md`（当前 36 行）
- **改动要求**：在 `## 项目` 之后、`## 目录` 之前插入 `## 架构红线与改动对应表`（简短稳定，确保经 `instruction_cleaning.py` 清洗也不被压缩掉），并在 `## 约定` 末尾追加 2 条工作流约定：

```markdown
## 架构红线与改动对应表
- **分层单向依赖（L0 → L1 → L2 → L3 → L4）**：L0（`paths`/`config`/`llm` 等）不得 import L1+；`agent/`（L1）不得 import `app/`/`extensions/`/`cli`/`tui`/`web`；`app/`（L3）不得 import UI 层；`tui/` 与 `web/` 不得互相导入。
- **单一数据源**：核心会话/命令/设置/权限/分支逻辑归属 L1/L3，CLI / TUI / Web / Desktop 四端不各自实现平行业务逻辑。
- **债务白名单只减不增**：`tests/test_layering.py` 中 `KNOWN_R1_DEBT` / `KNOWN_R3_DEBT` / `KNOWN_R4_DEBT` 严禁新增条目；清除存量依赖后须同步删条目。
- **改动 → 必跑守卫**：
  - 改 `src/xsgent/app/`、`agent/`、`tui/`、`web/`、`config.py`、`persona.py` → 必跑 `uv run pytest -q tests/test_layering.py`
  - 改 `permissions.py`、`settings.py`、`renderer.py`、`agent/branch/engine.py` 等共享核心层 → 改前先列下游消费点与受影响测试；并行委派时默认开 `branch_spawn(verify=true, acceptance=...)`
  - 改版本号或新增 `docs/designs/` / `docs/decisions/` → 同步核对 `pyproject.toml` 与 `src/xsgent/__init__.py`，且编号不得撞车
```

在 `## 约定` 末尾追加：
```markdown
- 修改共享层/公共协议前，先用 `explorer` 或符号工具枚举下游消费点、调用链与受影响测试，避免局部通过而破坏下游。
- **大文件止血**：不继续向超长文件（`agent/loop.py`、`agent/session.py`、`agent/output_filter.py`、`agent/tools.py`）堆叠新特性，新能力拆入独立模块；编辑超长文件优先用 `outline` / `read_symbol` 定位。
```

#### Task 0.2：升级 `verify-task` Skill

- **目标文件**：`src/xsgent/extensions/builtin/skills/verify-task/SKILL.md`（当前 7 行）
- **完整替换内容**：

```markdown
---
name: verify-task
description: 按完成标准与架构守卫独立验证
---

1. 逐项将验收标准（含边界条件与明确不做项）对应到可观察证据，确认工作目录、待验分支/worktree 版本与改动范围。
2. 避免盲目重复执行开发阶段已提供完整输出的同类全量测试；优先核对 diff、契约边界、越界/冲突事实，以及是否引入平行实现或范围膨胀；仅对存疑点或未覆盖边界做定向复现。
3. 核对仓库声明的架构守卫测试或边界测试（如 `tests/test_layering.py`）状态；若存在债务白名单机制，确认 diff 中没有新增白名单条目。
4. 逐项标明通过（pass）、失败（fail）或未验证（unverifiable），附关键证据或命令输出；失败给最短复现与可执行修正意见，环境/沙箱阻塞单列说明。
```

#### Task 0.3：更新 `src/xsgent/prompt.py` 下游影响面提醒

- **目标文件**：`src/xsgent/prompt.py`（`SYSTEM_PROMPT` 第 19–22 行附近）
- **改动要求**：在 `- Prefer small, targeted changes...` 一条后新增一条（单句、不膨胀前缀）：
  ```python
  "- Before changing shared abstractions, config schemas, or public interfaces, "
  "enumerate downstream callers and affected tests first so local fixes do not silently "
  "break sibling entry points or co-hosted consumers.\n"
  ```

#### Task 0.4：新建仓级单源契约测试 `tests/test_architecture_contracts.py`

- **目标文件**：`tests/test_architecture_contracts.py`（新建）
- **必含测试用例**：
  1. `test_version_single_source_synced()`：解析 `pyproject.toml`（用标准库 `tomllib`）的 `[project].version`，断言等于 `xsgent.__version__`。
  2. `test_design_and_decision_numbers_unique()`：扫描 `docs/designs/[0-9]{4}-*.md` 和 `docs/decisions/[0-9]{4}-*.md`，断言两个目录内各自不存在重复的 4 位编号前缀。
  3. `test_branch_package_public_exports_complete()`：检查 `src/xsgent/agent/branch/__init__.py` 的 `__all__` 中每个符号都可通过 `getattr(branch_pkg, name)` 访问且无遗漏导出错误。

---

### 5.2 Phase 1：堵 verifier 空转与重复检查，收紧工具并补遥测基线

> **执行说明**：本 Phase 不改变 `verify` 默认值（仍为 `False`），不强制结构化 `items`，聚焦以最小改动止血并采集 2–3 次真实任务的打回与 token 分布数据。

#### Task 1.1：`verify=True` 强制验收标准非空

1. **`src/xsgent/agent/branch/schemas.py`**：在 `BranchSpawnArgs` 增加 `@model_validator(mode="after") def _require_acceptance_when_verify`（见 §4.3，Phase 1 先校验 `self.acceptance.strip()` 非空；若一并引入 `acceptance_items` 可同时兼容）。
2. **`src/xsgent/agent/branch/engine.py`**：
   - 在 `spec_from_args()`（`:1052`）与 `spawn_handle()`（`:1233` 紧接 `self._require_budget()` 之后）同时校验：
     ```python
     if spec.verify and not spec.acceptance.strip() and not spec.acceptance_items:
         raise BranchControlError(
             SIGNAL_INVALID,
             "verify=True 时必须提供至少一条可核对验收标准（acceptance 或 acceptance_items）",
             next_action="补充具体验收标准后重试，或改用 verify=false",
         )
     ```
   - **重要兼容性清单（必改的 8 处既有单测）**：以下既有测试直接用 `BranchSpec(..., verify=True)` 构造而未传 `acceptance`，实施时必须为这 8 处补上 `acceptance="..."`（不改测试语义）：
     1. `tests/test_branch_engine.py:795`（`acceptance="app.py 中 value 改为 42"`）
     2. `tests/test_branch_engine.py:843`（`acceptance="修复后通过单测"`）
     3. `tests/test_branch_engine.py:1311`（`acceptance="完成目标改动"`）
     4. `tests/test_swarm.py:172`（`acceptance="实现并通过测试"`）
     5. `tests/test_fault_injection.py:719`（`acceptance="修复并发竞态并通过测试"`）
     6. `tests/test_fault_injection.py:736`（`acceptance="文档包含运行命令"`）
     7. `tests/test_agent_runtime.py:473`（`acceptance="更新 f1.txt"`）
     8. `tests/test_harness_reliability_p0.py:148`（`acceptance="实现 X 并验证"`）

#### Task 1.2：重构 `VERIFIER_NOTE` 与 verifier 首轮 Prompt（明确增量职责、禁重跑检查）

1. **`src/xsgent/agent/branch/schemas.py:598-606`**：替换 `VERIFIER_NOTE` 为：
   ```python
   VERIFIER_NOTE = """
   # Branch Verifier (Intent & Entropy Gate)
   You are verifier branch `{branch_id}` reviewing `{target_branch_id}`.{acceptance_line}
   - Your job is ONLY to verify what the dev branch cannot self-prove:
     1) Upward (Intent): check every acceptance criterion (behavior, boundary, non-goals)
        against actual diff/code—catch misunderstandings, silent shortcuts, or missing items.
     2) Downward (Entropy & Scope): inspect reported worktree/integration facts and `worktree_diff`
        for scope creep, parallel implementations, defensive bloat, or architectural violations.
   - Do NOT re-run full test/lint/type suites (pytest/ruff/pyright) already reported in the target
     branch summary, do NOT write new test scripts, and do NOT edit source code. Run a targeted
     read-only command ONLY to reproduce a specific suspected defect when diff inspection alone
     cannot decide.
   - You MUST finish by calling
     `branch_review(branch_id="{target_branch_id}", approve=..., feedback="...", reason_class=..., reran_checks=...)`.
     When `approve=false`, specify `reason_class` (`intent_mismatch` / `missing_item` /
     `scope_creep` / `integration_conflict` / `over_engineering` / `test_gap`).
     Plain-text approval is strictly rejected by the harness.
   """.strip()
   ```
2. **`src/xsgent/agent/branch/engine.py:1693-1710`**：在 `_enter_awaiting_review` 构造 `v_prompt` 时：
   - 保持 `任务描述`、`验收标准`、`目标分支产出摘要`、`worktree 核查事实` 四段结构；
   - 将末尾调用指引同步更新为包含 `reason_class` 与 `reran_checks` 提示，并强调“不要重复执行摘要中已报告过的全量测试，只核对验收标准、diff 与确定性事实”。

#### Task 1.3：收紧 `verifier` 专家工具集

- **目标文件**：`src/xsgent/extensions/features.py:487-496`
- **改动**：
  ```python
  ExpertSpec(
      name="verifier",
      title="验收员",
      description="作为意图与熵增守门人独立核对验收标准、diff 契约与结构克制度，不修改代码、不盲目重跑全量检查",
      persona=(
          "独立核对验收标准与改动边界：向上检查意图对齐与非目标，向下检查越界、平行实现与熵增；"
          "不修改被验收代码，不重复跑开发分支已报告的同类全量检查，仅对存疑点做定向只读复现。"
      ),
      skills=("verify-task",),
      tools="inspect",
      builtin=True,
  ),
  ```
- **同步单测更新**：`tests/test_features.py:90` 改为 `assert loaded.agent.experts["verifier"].tools == "inspect"`。
- **说明**：在 `loop.py:1143-1144` 中 `tools="inspect"` 会移除所有写文件工具（`write_file`/`edit_file`/`multi_edit`），保留全部只读工具与 `run_command`（只读沙箱），既降 prompt token 又消除 verifier 试图写文件的可能。

#### Task 1.4：`branch_review` 退回分类与重跑遥测

1. `models.py`：定义 `ReviewReasonClass` 与 `VALID_REVIEW_REASON_CLASSES`；在 `BranchSnapshot` 增加 `last_review_approved`、`last_review_reason_class`、`last_review_summary`、`review_history`（均带默认值）。
2. `schemas.py`：`BranchReviewArgs` 新增可选 `reason_class` 与 `reran_checks` 字段。
3. `loop.py:4916-4929`：调用 `engine.submit_review` 时透传 `reason_class=args.reason_class`、`reran_checks=args.reran_checks`。
4. `engine.py:submit_review`（`:1739-1781`）：
   - 签名扩展为：
     ```python
     def submit_review(
         self,
         branch_id: str,
         *,
         approve: bool,
         feedback: str = "",
         reviewer: str = "verifier",
         reason_class: ReviewReasonClass | None = None,
         reran_checks: bool | None = None,
         items: Sequence[ReviewItemVerdict] | None = None,  # Phase 2 启用
     ) -> dict[str, Any]:
     ```
   - 校验：若 `reason_class is not None` 且不在 `VALID_REVIEW_REASON_CLASSES` 中，抛 `BranchControlError(SIGNAL_INVALID, ...)`。
   - 写入 `reviewer_handle.last_review_reason_class` / `last_review_reran_checks`，并在 `branch/reviewed` 的 `graph.jsonl` 与遥测 payload 中附加 `reason_class` 与 `reran_checks`。
   - 在 `_handle_verifier_turn_done` 中写入 `target.snapshot.last_review_approved`、`last_review_reason_class`、`last_review_summary`（紧凑摘要 `f"[{'PASS' if approved else (rc or 'REJECT')}] {feedback[:320]}"`），并追加一条 `ReviewRoundRecord.to_dict()` 到 `target.snapshot.review_history`。
5. `continuation.py` 与 `engine.py:restore_state()` 同步新增可选字段。

#### Task 1.5：按角色统计 verifier 用量遥测

- **`src/xsgent/agent/branch/engine.py`**：
  - `record_usage()`（`:745-760`）：在 `branch/usage` payload 补 `"role": snap.role`、`"is_verifier": handle.reviewer_of is not None`。
  - `_launch_turn()`（`:1572,1606`）与 `_handle_verifier_turn_done()`（`:1886`）：在 `branch/completed` payload 补 `"role": snap.role`、`"is_verifier": handle.reviewer_of is not None`。

---

### 5.3 Phase 2：结构化逐条举证 + 确定性事实块 + 组合门禁 + `AGENTS.md` 过期校验

> **准入条件**：Phase 1 已合入，且完成 2–3 次真实任务观察（确认 `reason_class` 分布与 `reran_checks` 下降）。

#### Task 2.1：结构化 `acceptance_items` 与 `branch_review.items` 一致性硬拦截

1. **`models.py` & `schemas.py`**：
   - 完成 §4.2 的 `AcceptanceItem`、`ReviewItemVerdict` 与 §4.3 的 `AcceptanceItemInput`、`ReviewItemVerdictInput`。
   - `BranchEngine.spec_from_args()` 将 `args.acceptance_items` 转为 `tuple[AcceptanceItem, ...]` 存入 `BranchSpec.acceptance_items`；若只传了旧 `acceptance: str`，保持 `acceptance_items=()`，由辅助函数 `format_acceptance_for_prompt(acceptance, acceptance_items)` 统一渲染给开发分支（`assemble_clean_prompt`/`assemble_summary_prompt`）和 verifier（`format_verifier_note` & `_enter_awaiting_review`）。
2. **`engine.py:submit_review()` 一致性校验算法（必须严格按顺序执行）**：
   ```python
   # 1. 目标若有 structured acceptance_items 且 require_review_items=True，则 items 不得为空
   if target.acceptance_items and self.require_review_items and not items:
       raise BranchControlError(
           SIGNAL_INVALID,
           "目标分支定义了结构化 acceptance_items，提交 branch_review 时必须逐条提供 items 结论",
           next_action="补齐每个 acceptance item 的 verdict 与 evidence 后重新调用 branch_review",
       )

   # 2. 若提交了 items，则校验 ID 唯一性、覆盖性与 approve 一致性
   failed_item_count: int | None = None
   if items:
       by_id: dict[str, ReviewItemVerdict] = {}
       for item in items:
           if item.id in by_id:
               raise BranchControlError(SIGNAL_INVALID, f"items 包含重复 id：{item.id!r}")
           by_id[item.id] = item
       if target.acceptance_items:
           expected_ids = {a.id for a in target.acceptance_items}
           unknown = sorted(set(by_id) - expected_ids)
           missing = sorted(expected_ids - set(by_id))
           if unknown:
               raise BranchControlError(
                   SIGNAL_INVALID,
                   f"items 包含未在 acceptance_items 中定义的 id：{', '.join(unknown)}",
               )
           if missing:
               raise BranchControlError(
                   SIGNAL_INVALID,
                   f"items 遗漏了验收条目：{', '.join(missing)}",
                   next_action="为所有验收条目（含 non_goal）补充 pass/fail/unverifiable 判定",
               )
       failed_items = [it for it in items if it.verdict != "pass"]
       failed_item_count = len(failed_items)
       if approve and failed_items:
           detail = ", ".join(f"{it.id}={it.verdict}" for it in failed_items)
           raise BranchControlError(
               SIGNAL_INVALID,
               f"存在未通过或无法核验的验收条目（{detail}），拒绝 approve=true",
               next_action="改为 approve=false 并在 feedback 中说明具体未通过项",
           )
   ```
   - 说明：`non_goal` 条目的语义定义为“`pass` = 遵守非目标（未越界做不该做的事）；`fail` = 违反非目标（做了明确禁止的事）”，因此在 `approve=True` 时与 `behavior`/`boundary` 一样必须全部为 `pass`。
3. **`loop.py:4918-4928`**：将 `args.items` 转换为 `tuple[ReviewItemVerdict, ...]` 传给 `engine.submit_review(...)`。

#### Task 2.2：新建确定性事实模块 `src/xsgent/agent/branch/review_facts.py`

- **设计原则**：纯确定性、无 LLM 调用、无 `pytest` 子进程、单次采集耗时 < 300ms、任何 git/IO 异常单项降级绝不阻断验收。
- **数据结构与函数签名**：

```python
@dataclass(frozen=True)
class ReviewFacts:
    worktree_id: str | None = None
    branch_name: str = ""
    worktree_state: str = ""
    diff_stat: str = ""
    lines_added: int = 0
    lines_deleted: int = 0
    changed_files: tuple[str, ...] = ()
    added_files: tuple[str, ...] = ()
    touched_modules: dict[str, int] = field(default_factory=dict)
    out_of_scope_files: tuple[str, ...] = ()
    dirty_overlaps: tuple[str, ...] = ()
    sibling_overlaps: dict[str, tuple[str, ...]] = field(default_factory=dict)
    applicable: bool | None = None
    conflicts: tuple[str, ...] = ()
    behind_main_commits: int | None = None
    numbering_collisions: tuple[str, ...] = ()
    architecture_guard_signals: tuple[str, ...] = ()
    suspicious_signals: tuple[str, ...] = ()
    focus_hints: tuple[str, ...] = ()

    @property
    def diff_lines_total(self) -> int:
        return self.lines_added + self.lines_deleted

    def render_markdown(self, *, max_chars: int = 2600) -> str:
        ...


def collect_review_facts(
    store: WorktreeStore | None,
    worktree_id: str | None,
    *,
    write_scopes: Sequence[str] = (),
    prev_diff_lines: int | None = None,
) -> ReviewFacts:
    ...
```

- **6 个确定性子采集逻辑（精确算法）**：
  1. **复用 `store.status(worktree_id, check_applicable=True)`**：直接读取 `branch`、`state`、`diff_stat`、`lines_added`、`lines_deleted`、`changed_files`、`out_of_scope_files`、`dirty_overlaps`、`sibling_overlaps`、`applicable`、`conflicts`、`base_commit`、`repo_root`。当 `store is None` 或 `worktree_id is None` 时立即返回空 `ReviewFacts(worktree_id=worktree_id)`。
  2. **新增文件与触碰模块统计**：
     - `added_files`：运行 `git -C <repo_root> diff --diff-filter=A --name-only <base_commit> <branch>`（timeout 3s，失败返回 `()`）。
     - `touched_modules`：对 `changed_files` 按前两级目录聚合（如 `src/xsgent/agent/branch/engine.py` → `src/xsgent/agent/branch`，根文件 → `(root)`；具体规则：若首段为 `src` 且段数 ≥ 4 取前 3 段，否则取前 2 段目录，确保 Python `src/<pkg>/<subpkg>` 粒度有辨识度）。
  3. **`behind_main_commits`**：运行 `git -C <repo_root> rev-list --count <base_commit>..HEAD`（timeout 3s，解析为 `int`，失败返回 `None`）。
  4. **编号与版本唯一性校验 `check_numbering_and_version_collisions(repo_root, changed_files, added_files, diff_text)`**：
     - 扫描 `added_files` 中匹配 `docs/(designs|decisions)/(\d{4})-.*\.md` 的文件：检查主工作区 `repo_root / "docs" / kind` 目录下是否已存在同 4 位前缀但不同文件名的文件；若存在，追加 `"编号撞车: <new_file> 与主线 <existing_file> 共用编号 <NNNN>"`。
     - 若 `changed_files` 包含 `pyproject.toml` 或 `src/xsgent/__init__.py`：若只改了其中一个未改另一个，追加 `"版本单源警告: 仅修改了其中一个版本文件，请核对 pyproject.toml 与 __version__ 同步"`；若两者均在 worktree 中存在，读取 worktree 分支内容（`git show <branch>:<path>`）核对 `version` 字符串是否一致，且若主工作区 `HEAD` 已有不同于 `base_commit` 的版本改动，追加 `"版本基线警告: 主线 HEAD 已更新版本号，存在撞车风险"`。
     - 若 `changed_files` 包含 `docs/requirements.md`：扫描 diff 新增行 `+` 中的 `|\s*R-(\d{4})\s*|`，核对主工作区 `docs/requirements.md` 是否已占用相同 `R-NNNN`。
  5. **架构守卫增量扫描 `check_architecture_guard_signals(changed_files, diff_text)`**：
     - 若 `changed_files` 包含 `tests/test_layering.py`：扫描该文件 diff 的新增行 `+`（排除 `+++`），若在 `KNOWN_R1_DEBT` / `KNOWN_R3_DEBT` / `KNOWN_R4_DEBT` / `_WEB_LEGACY_UI_IMPORTS` 定义块附近出现新增元组/字符串条目，追加 `"架构白名单警告: diff 疑似在 tests/test_layering.py 新增了债务白名单条目（红线要求只减不增）"`。
     - 检查 `changed_files` 中是否有单文件行号在主工作区已超过 2000 行的超长文件且本次新增行 ≥ 80 行（如 `src/xsgent/agent/loop.py`、`session.py`）：追加 `"大文件膨胀提示: <path> 原文件已超 2000 行，本次新增 +N 行，请核查是否可拆入独立模块"`。
  6. **静态可疑信号扫描（仅扫描 diff `+` 行，排除测试文件 `tests/`）**：
     - 统计新增行中宽泛捕获 `except Exception:` / `except:` 次数（≥ 3 次输出提示）；
     - 统计新增行中 `TODO` / `FIXME` / `HACK` 次数（≥ 2 次输出提示）。
  7. **Focus 提示生成（纯提示，绝不自动拒绝）**：
     - `applicable is False` → `"⚠ 无法干净合入主线（冲突文件：...），重点判定是否需 integration_conflict 退回"`
     - `out_of_scope_files` 非空 → `"⚠ 存在越界修改文件 N 个"`
     - `dirty_overlaps` 或 `sibling_overlaps` 非空 → `"⚠ 与主工作区或兄弟分支存在文件重叠"`
     - `prev_diff_lines is not None and prev_diff_lines >= 20 and diff_lines_total >= int(prev_diff_lines * 1.5)` → `"⚠ 本轮 diff 规模较上一轮扩大 +X%（prev -> curr 行），请重点核查是否越改越乱"`
     - `numbering_collisions` / `architecture_guard_signals` 非空 → 直接纳入 focus 置顶。
- **渲染格式兼容红线**：`ReviewFacts.render_markdown(max_chars=2600)` **必须保留既有键名行**（`worktree_id=...`、`diff_stat: ...`、`changed_files: ...`、`out_of_scope_files: ...`、`dirty_overlaps: ...`），以保证既有单测 `tests/test_branch_engine.py:770`（`assert "app.py" in prompt and "diff_stat" in prompt`）持续通过；在其后依次追加 `applicable` / `conflicts` / `behind_main_commits` / `touched_modules` / `added_files` / `sibling_overlaps` / `focus` 段，超长时按行截断并保留 `focus` 段。
- **接入 `engine.py`**：
  - `_collect_worktree_facts(self, handle: BranchHandle) -> tuple[str, int | None]`：先调用 `store.finish(...)`，再在 `asyncio.to_thread` 中调用 `collect_review_facts(...)`，返回 `(facts.render_markdown(), facts.diff_lines_total)`，并将 `handle.last_review_diff_lines = diff_lines_total` 保存供后续 `ReviewRoundRecord` 与收敛守卫使用。

#### Task 2.3：`worktree_apply` 后组合级验证

1. **`src/xsgent/agent/worktrees.py:1009-1015`**：在 `WorktreeApplyArgs` 增加可选字段：
   ```python
   verify_command: str | None = Field(
       default=None,
       description="可选：合并成功后在主工作区执行的组合验证命令（覆盖配置 worktree_post_apply_cmd）。",
   )
   ```
   > `WorktreeStore.apply()` 保持纯粹的 git patch + checkpoint 职责，不在 `worktrees.py` 内硬编码或隐式执行任何 shell 命令。
2. **`src/xsgent/agent/loop.py:_run_worktree_tool`（`:4976-5025`）**：
   - 在 `Agent` 实例上维护本回合状态 `self._applied_worktrees_since_verify: list[str] = []`。
   - 当 `worktree_apply(check_only=False)` 返回 `data.get("applied") is True`：
     - 追加 `wt_id` 到 `self._applied_worktrees_since_verify`。
     - 解析有效组合命令：`cmd = args.verify_command or self._worktree_post_apply_cmd`。
     - **情况 A（配置了 `cmd`）**：
       - 使用与主会话同沙箱策略的受控子进程（超时 300s，在 `self._registry.root` 运行）执行 `cmd`，记录 `exit_code`、`duration_ms` 与末尾 2000 字符输出；
       - 记录遥测 `worktree/composition_verified`（见 §4.5）；
       - 若 `exit_code == 0`：清空 `self._applied_worktrees_since_verify`，在 `data` 附加 `"composition_check": {"command": cmd, "ok": True, "exit_code": 0, "duration_ms": duration_ms}`；
       - 若 `exit_code != 0`：保留 `applied_checkpoint`，在 `data` 附加 `"composition_check": {"command": cmd, "ok": False, "exit_code": exit_code, "output_tail": tail}`，并改写 `data["next_action"]` 为 `"组合验证失败，请修复回归或基于 applied_checkpoint 回退后再合并"`。
     - **情况 B（未配置 `cmd`）**：
       - 若 `len(self._applied_worktrees_since_verify) >= 2` 或 `data["changed_files"]` 中包含共享核心路径（如 `permissions.py`/`settings.py`/`renderer.py`/`branch/engine.py`），在 `data["next_action"]` 追加提示：`"已连续合入多个 worktree 或修改共享核心层，请运行一次全量测试与架构守卫（如 uv run pytest）验证组合正确性"`。

#### Task 2.4：`AGENTS.md` 过期校验（`src/xsgent/project_context.py`）

- **目标文件**：`src/xsgent/project_context.py`（当前仅 267 行）
- **新增类型与纯函数**：

```python
@dataclass(frozen=True)
class InstructionIssue:
    path: Path
    line: int
    kind: Literal["missing_path", "missing_script"]
    target: str
    message: str


_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
_REPO_PATH_RE = re.compile(
    r"^(?P<path>(?:src|tests|docs|scripts|packaging|evals)/[A-Za-z0-9_./-]+)(?::\d+(?:-\d+)?)?$"
)
_LOCAL_SCRIPT_CMD_RE = re.compile(
    r"(?:^|\s)(?:uv\s+run\s+python|python3?|bash|sh)\s+"
    r"(?P<script>(?:scripts|evals|packaging|tests|src)/[A-Za-z0-9_./-]+\.(?:py|sh|ps1))\b"
)


def validate_instruction_file(path: Path, repo_root: Path) -> list[InstructionIssue]:
    """确定性校验 AGENTS.md/XSGENT.md 中引用的仓库路径与本地脚本是否仍存在。"""
    ...
```

- **精确跳过规则（防止误报）**：
  - 跳过反引号内包含 `*`、`?`、`<`、`>`、`{`、`}`、`...`、`…` 的占位/通配符路径；
  - 去除路径末尾标点（`,`、`.`、`)`、`；`）及行号后缀 `:12` / `:12-34`；
  - 用 `(repo_root / candidate).exists()` 校验（同时支持文件与目录，如 `src/xsgent/app/`）；
  - 去重相同 `(line, target)`，按行号升序返回。
- **接入点**：
  1. 在 `project_instructions_note()` 中，若检测到当前仓库根 `AGENTS.md` 存在 `InstructionIssue`，在对应节末尾追加非阻塞提示（最多 5 条）：
     `\n\n> [过期路径提醒] 以上文档中以下引用路径已不存在（请以实际代码为准，必要时更新 AGENTS.md）：...`
  2. 在 `tests/test_architecture_contracts.py` 新增 `test_agents_md_referenced_paths_exist()`，直接调用 `validate_instruction_file(REPO_ROOT / "AGENTS.md", REPO_ROOT)` 并断言返回空列表，使 CI 自动守住 `AGENTS.md` 不漂移。

---

### 5.4 Phase 3：退回收敛守卫、verifier 单轮成本护栏与 Trunk 减负

#### Task 3.1：退回收敛与 diff 膨胀守卫

- **在 `src/xsgent/agent/branch/review_facts.py` 新增纯函数**：

```python
@dataclass(frozen=True)
class ConvergenceGuidance:
    trigger: Literal["none", "same_reason_repeat", "diff_bloat", "both"] = "none"
    extra_instruction: str = ""
    suggest_clean_restart: bool = False
    prev_diff_lines: int | None = None
    curr_diff_lines: int | None = None


def evaluate_review_convergence(
    history: Sequence[dict[str, Any]],
    *,
    bloat_ratio: float = 1.5,
    min_baseline_lines: int = 20,
) -> ConvergenceGuidance:
    """根据连续退回历史判定是否触发收敛指令或重开干净分支建议。"""
```

- **精确判定规则**：
  1. 仅统计 `history` 中 `approve == False` 且 `invalid == False` 的记录列表 `rejects`；若 `len(rejects) < 2`，返回默认 `ConvergenceGuidance()`。
  2. 取最近两轮 `prev = rejects[-2]`、`curr = rejects[-1]`：
     - **`same_reason`**：`curr.get("reason_class") is not None and curr.get("reason_class") == prev.get("reason_class")`。
     - **`diff_bloat`**：`prev_lines = prev.get("diff_lines_total")`、`curr_lines = curr.get("diff_lines_total")` 均为 `int` 且 `prev_lines >= min_baseline_lines` 且 `curr_lines >= int(prev_lines * bloat_ratio)`，**并且**未通过验收项未减少（`curr_failed is None or prev_failed is None or curr_failed >= prev_failed`）。
  3. 触发组合：
     - `same_reason`：附加指令：
       ```text
       [收敛指令 · 连续 2 轮同类退回（{reason_class}）]
       请先回滚与验收标准无关的改动并收敛修改范围，再重新修复；
       你的回复必须单列“已回滚/收敛项”并逐条对应验收标准。
       ```
     - `diff_bloat`：设 `suggest_clean_restart = True`，附加指令：
       ```text
       [diff 膨胀守卫 · 改动规模 {prev_lines} -> {curr_lines} 行且未收敛]
       不要在已有脏改动上继续打补丁。请先评估是否应拆分任务或彻底清理无关改动；
       若无法在最小 diff 内收口，请明确向 Trunk 建议重开干净分支（context="clean"）。
       ```
- **接入 `engine.py:_handle_verifier_turn_done()`（`:1926-2016`）**：
  - 在写入本轮 `ReviewRoundRecord` 到 `target.snapshot.review_history` 后调用 `guidance = evaluate_review_convergence(target.snapshot.review_history)`。
  - 若 `guidance.trigger != "none"`：记录 `branch/review_convergence` 到 `graph.jsonl` 与遥测。
  - 若触发 `max_review_rounds` 升级 `blocked` 且 `guidance.suggest_clean_restart` 为真：在 `reason` 末尾追加：
    `建议 Trunk 保留当前分支为 blocked，改用 branch_spawn(context="clean", isolation="worktree", verify=true, acceptance=...) 重开干净分支（仅携带验收标准与必要事实，不继承旧上下文）。`
  - 若未达上限进入续修：将 `guidance.extra_instruction` 拼入 `resume_prompt`。

#### Task 3.2：verifier 单轮成本护栏（超时 + 步数 + Token 熔断）

- **配置透传**：`config.py` → `app/turns.py` → `Agent.__init__`（`loop.py:850` 新增 `branch_verifier_timeout_seconds: float = 180.0`、`branch_verifier_max_turns: int = 15`、`branch_verifier_token_limit: int | None = 400_000`）。
- **精确熔断实现（`src/xsgent/agent/loop.py:_run_branch_turn`，`:1594-1640`）**：

```python
if is_verifier:
    child_max_turns = min(child_max_turns, self._branch_verifier_max_turns)
    effective_timeout = min(effective_timeout, self._branch_verifier_timeout_seconds)

token_limit = self._branch_verifier_token_limit if is_verifier else None
start_tokens = child.usage.total_tokens
token_limit_hit: int | None = None
run_task = asyncio.create_task(child_agent.run(child, prompt))

def _on_usage(total: TokenUsage) -> None:
    nonlocal token_limit_hit
    engine.record_usage(handle, usage_to_dict(total))
    if token_limit is not None and token_limit > 0:
        delta = total.total_tokens - start_tokens
        if delta >= token_limit and token_limit_hit is None:
            token_limit_hit = delta
            run_task.cancel()

child.on_branch_usage = _on_usage
try:
    answer = await asyncio.wait_for(run_task, timeout=effective_timeout)
    completed_run = True
except TimeoutError:
    run_task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await run_task
    status = "timeout"
    error = f"执行超时（超过 {effective_timeout:g}s）"
except asyncio.CancelledError:
    current = asyncio.current_task()
    if token_limit_hit is not None and (current is None or current.cancelling() == 0):
        status = "timeout"
        error = f"verifier 单轮 token 超限（{token_limit_hit}/{token_limit}）"
    else:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await run_task
        raise
```

- **自然闭环**：`status = "timeout"` 且 `verifier.review_submitted == False` 会自动进入 `engine.py:1857-1874` 的 fail-closed 逻辑，记录 `branch/review_invalid` 并安全退回（绝不自动放行），且不修改 `Agent.run` 主循环。

#### Task 3.3：更新 `TRUNK_NOTE` 与 `STRATEGY_GUIDE`（委派节奏与 Trunk 减负）

- **目标文件**：`src/xsgent/agent/branch/schemas.py:569-586,648-655`
- **在 `TRUNK_NOTE` 补充三条简短规则**：
  ```text
  * When to enable `verify=true` (always supply concrete `acceptance` or `acceptance_items`):
    enable for high-risk, multi-file, cross-module, ambiguous-requirement, or shared-core edits
    (e.g., permissions/settings/renderer/branch engine); keep `verify=false` for small single-file
    local fixes covered by deterministic unit tests.
  * Trust verified branch conclusions: when `branch_review` approves a branch with structured
    conclusions, consume the compressed review summary and worktree overlap facts—do NOT re-run
    the same per-branch unit/lint/type checks or re-read raw diffs for every approved branch.
  * Focus Trunk on high-leverage decisions: cross-branch conflicts, global architectural
    consistency, escalated `blocked` dilemmas, and running one composition-level check after
    applying multiple worktrees or shared-core changes.
  ```
- **在 `STRATEGY_GUIDE` 更新末尾句**：将 `需独立复核时传 verify=true` 改为 `高风险/多文件/跨模块/共享核心改动传 verify=true 并附具体 acceptance`。

---

## 6. 全量测试矩阵与回归验收清单

| Phase | 测试文件 | 用例名与必测断言 |
|---|---|---|
| Phase 0 | `tests/test_architecture_contracts.py` | `test_version_single_source_synced`、`test_design_and_decision_numbers_unique`、`test_branch_package_public_exports_complete` |
| Phase 1 | `tests/test_branch_engine.py` | `test_verify_true_requires_acceptance`：`BranchSpawnArgs(description="d", prompt="p", verify=True)` 抛 `ValidationError`；`engine.spawn(BranchSpec(..., verify=True, acceptance=""))` 抛 `BranchControlError(SIGNAL_INVALID)` 且不派生 verifier |
| Phase 1 | `tests/test_branch_engine.py` | `test_verifier_prompt_forbids_rerunning_reported_checks`：断言 `VERIFIER_NOTE` 与 `_enter_awaiting_review` 生成的 prompt 明确禁止重复跑已报告全量检查 |
| Phase 1 | `tests/test_branch_engine.py` | `test_submit_review_records_reason_class_and_telemetry`：验证 `reason_class` / `reran_checks` 写入 `branch/reviewed`、`BranchSnapshot.review_history` 与 `compact_row()`；非法 `reason_class` 报 `SIGNAL_INVALID`；不传时兼容旧行为 |
| Phase 1 | `tests/test_branch_engine.py` | `test_branch_usage_and_completed_telemetry_include_role_and_is_verifier`：验证 `branch/usage` 与 `branch/completed` 含 `role` 与 `is_verifier` |
| Phase 1 | `tests/test_features.py` | 现有 `:90` 更新为 `tools == "inspect"`；确认 verifier 注册表无 `write_file`/`edit_file` |
| Phase 1 | 既有回归 | `test_branch_engine.py`、`test_fault_injection.py`、`test_swarm.py`、`test_agent_runtime.py`、`test_harness_reliability_p0.py` 全绿（含 8 处补 `acceptance` 的既有用例） |
| Phase 2 | `tests/test_branch_engine.py` | `test_structured_acceptance_items_and_review_consistency`：存在 `fail`/`unverifiable`（含 `non_goal`）却 `approve=True` 被 `BranchReviewArgs` 与 `submit_review` 双层拦截；遗漏/未知 ID 被拦截；`require_review_items=True` 时缺 `items` 被拦截；旧字符串 `acceptance` + 无 `items` 兼容通过 |
| Phase 2 | `tests/test_review_facts.py`（新建） | `test_collect_review_facts_degrades_without_worktree`（无 worktree 不报错）；`test_collect_review_facts_surfaces_applicable_conflicts_and_modules`；`test_numbering_and_version_collision_detection`；`test_layering_whitelist_growth_signal_detection` |
| Phase 2 | `tests/test_project_context.py` | `test_validate_instruction_file_detects_missing_paths_and_ignores_globs`；`tests/test_architecture_contracts.py::test_agents_md_referenced_paths_exist` |
| Phase 2 | `tests/test_worktrees.py` / `tests/test_telemetry_v2.py` | `test_worktree_apply_runs_post_apply_composition_check_and_emits_telemetry`（成功清空待验列表、失败返回 `ok=False` 与 `applied_checkpoint`） |
| Phase 3 | `tests/test_review_facts.py` & `tests/test_branch_engine.py` | `test_consecutive_same_reason_injects_convergence_instruction`；`test_diff_bloat_triggers_clean_restart_suggestion_on_blocked`；验证 `branch/review_convergence` 事件落盘 |
| Phase 3 | `tests/test_branch_engine.py` & `tests/test_subagent.py` | `test_verifier_token_limit_cancels_and_fails_closed`（模拟超 `branch_verifier_token_limit` → `branch/review_invalid` 安全退回，绝不自动放行）；`test_verifier_config_overrides_and_env` |
| 全阶段 | 全量门禁 | `uv run ruff check . && uv run pyright && uv run pytest -q` |

---

## 7. 待拍板决策点（含默认实施值）

| # | 决策点 | 备选方案 | 默认实施值（未另行指定时直接采用） |
|---|---|---|---|
| 1 | `acceptance` 必填严格度 | A. `verify=True` 强制非空；B. 从 `description` 自动生成兜底 | **A（强制非空，报 `SIGNAL_INVALID`）**——自动生成等于放过空转 |
| 2 | `branch_review.items` 强制策略 | A. 由 `branch_require_review_items` 开关控制（默认 `False`）；B. 立即全量强制 | **A（默认 `False`，传入 `items` 时立即强校验一致性）**——保障旧会话与渐进平滑迁移 |
| 3 | 退回原因分类来源 | A. verifier 输出 `reason_class` 枚举；B. harness 对 `feedback` 正则推断 | **A（verifier 输出枚举）**——精确、低歧义、可直接驱动收敛指令 |
| 4 | 熵增与架构守卫事实的处置强度 | A. 全部仅作 focus 提示交 `branch_review` 裁决；B. 白名单新增/越界直接自动退回 | **A（默认全部 focus 提示，不自动拒绝）**——先避免新 oracle 误杀，待遥测稳定后再评估硬拦截 |
| 5 | verifier 单轮上限取值与超限动作 | A. 超限即终止并走 fail-closed 安全退回；B. 仅全局预算耗尽时 `blocked` | **A（默认 180s / 15 轮 / 400K token，超限安全退回并记 `branch/review_invalid`）** |
| 6 | `verify` 默认开关 | A. 维持 `False`，在 `TRUNK_NOTE` 明确共享高风险层开启；B. `/swarm` 自动打开 | **A（维持 `False`）**——控制 verifier token 占比不失控 |
| 7 | 架构守卫在分支验收中的执行归属 | A. 开发分支跑 + `review_facts.py` 确定性 diff 扫描，verifier 不重跑；B. `0025` 后允许 verifier 自跑 | **A（确定性前移，verifier 只消费事实与审查语义）** |
| 8 | 合入后组合验证触发时机 | A. 配有 `worktree_post_apply_cmd` 时每次 `apply` 后运行，未配置时在 ≥2 worktree 或触及共享核心层给出 `next_action` 提醒；B. 无论是否配置均硬编码跑 `pytest` | **A（配置驱动 + 高风险提醒，不在通用引擎硬编码语言测试命令）** |

---

## 8. 风险与开放问题

1. **小样本偏差**：当前实测仅 6 次验收、2 次退回，所有退因分布均属方向性结论；Phase 1 遥测必须先落地并观察 2–3 次真实任务，再微调 Phase 2 细节。
2. **分类误用与震荡**：若 verifier 滥用 `over_engineering` 作为默认退回理由，可能制造“退回—收敛—再退回”震荡；需通过遥测观察，并由 `max_review_rounds=3` 兜底。
3. **Prompt 体积膨胀**：结构化条目过多会挤压上下文，已通过 `MAX_ACCEPTANCE_ITEMS = 8` 与 `ReviewFacts.render_markdown(max_chars=2600)` 硬控上限。
4. **对设计稿 0025 的依赖**：在 [设计稿 0025](0025-scoped-write-grants.md) 解决只读沙箱临时目录前，Phase 1 的“不重跑检查”只能消除无意义摩擦，无法解决 verifier 确需定向复现边界 bug 却因无临时目录跑不起 pytest 的缺口。
5. **确定性检查误报**：编号/版本唯一性校验若分支长时间未 rebase 主线可能出现提示噪音；因此所有事实均默认作 focus 提示、与 `store.status()` 同源、绝不直接判死（见 §7 决策点 4）。
6. **规则与文档二次漂移**：`AGENTS.md` 顶置不变量与对应表若不随代码演进维护会退化为虚假 `T`，通过 Phase 2 Task 2.4 的 `validate_instruction_file()` + CI 单测持续锁住。
7. **Trunk 减负与安全底线的张力**：“Trunk 不重跑”仅适用于 `approve=True` 且结构化结论完整的单分支；verifier 异常、超时、token 熔断或未调 `branch_review` 时一律保持 fail-closed 安全退回，且不替代合入后的组合级全量检查。

---

## 9. 实施记录（2026-12-26）

- **已实施**：Phase 0、Phase 1（裁决、偏离与验证详情见[决策 0037](../decisions/0037-verification-phase01-implementation.md)）。
  - Phase 0：`AGENTS.md` 架构红线与改动对应表、`verify-task` skill 逐字替换、`SYSTEM_PROMPT` 下游调用点提醒、`tests/test_architecture_contracts.py` 三项契约测试。
  - Phase 1：`verify=True` 强制非空 `acceptance`；`VERIFIER_NOTE` 与 verifier 首轮 prompt 禁止重跑已报告检查；`verifier` 专家 `tools="inspect"`；`branch_review` 新增 `reason_class` / `reran_checks` 并落盘 `branch/reviewed` 遥测；`BranchSnapshot.last_review_*` 与 `review_history`（含 `compact_row()` 压缩字段）；`branch/usage` / `branch/completed` 的 `role` 与 `is_verifier`；`SavedBranch` 跨回合恢复兼容；8 处既有 `verify=True` 用例补 `acceptance`。
  - 唯一偏离：`verify-task` 正文按设计稿逐字为 315 字符，超出 `tests/test_features.py` 原 `<= 250` 断言，已将该断言上限放宽至 `<= 400`。
- **未实施**：Phase 2 与 Phase 3（按 §5.3 准入条件，待 Phase 1 合入后完成 2–3 次真实任务观察再实施）；§2.2 / §5.2 对设计稿 0025 只读临时目录的依赖仍待 0025 落地。
- **验证**：定向测试 136 passed；`ruff check .` 通过；`pyright` 0 errors；全量 pytest 2122 passed / 5 skipped（1 项失败来自并行会话未提交的 `tools.py` 改动，与本稿无关）。
