# 0022 开发工具链工程化集成手册（确定性优先的 Agent Harness）

- **日期**：2026-12-26
- **状态**：已实施（P0 见 0024/0028；P1–P3 多语言适配器与 LSP、Docker Compose 受控插件、CI 脱敏摘要、声明式自定义适配器、Terraform plan-json、Kubernetes 只读白名单及 `/diagnose` `/verify` 入口已落地，见需求 `R-0064`）
- **核心理念**：**以确定性的工程系统，驾驭不确定性的智能**（*Harnessing Probabilistic Intelligence through Deterministic Engineering*）——用工程学的约束提高查询命令的有效性；用严谨的计算机工具替代 AI 的不确定性；AI 主要做决策、分析和推进工作，不把时间消耗在设计命令和思考结果的含义上。不要在不需要智能的地方消耗智能。
- **定位**：给出 xsgent 开发工具链工程化集成的理念、执行契约、领域模型、权限能力、治理规则与分期路线（只保留“要做”的部分）。
- **来源**：用户提供的开发工具清单 + 2026-12-26 对话结论、理念澄清与架构评审。
- **关联**：设计 [0005](./0005-extensions-and-plugins.md)（扩展体系与插件分层）、[0006](./0006-harness-gaps.md)（对照成熟 harness 补齐，尤其 H10“能让计算机做的不交给模型”）、[0013](./0013-harness-observability-v2.md)（Edit→Verify 闭环与遥测）；决策 [0018](../decisions/0018-mcp-client.md)（MCP 客户端）、[0023](../decisions/0023-l0-l1-gaps.md)（错误三分类、受限并发、服务化）；[agent-knowledge-stack](../learning/agent-knowledge-stack.md)（L3 工程化判据：超时重试、幂等、人工闸门、可观测）。

### 评审修订记录（2026-12-26）

- 基线拆分为「可比性标识」与「内容快照」；文件内容变化只触发复核，不再使基线失效；delta 区分 `new` / `fixed` / `persisting` / `moved` / `uncertain`（§3.4）。
- 统一的是**执行契约**（envelope），保留**领域结果模型**；不再用一个 `Diagnostic` / `DecisionSummary` 硬套 Docker、Terraform、Prometheus 等不同语义（§3.1、§3.2）。
- 明确**确定性分层**：参数、权限、解析、统计是确定性的；外部工具执行只承诺“尽可能可复现”（§0.3）。
- 只读不等于安全：引入 `ToolCapabilities` + 工作区信任 + 权限模式的审批模型（§8.1）。
- 展示范围与执行范围分离（`execution_scope` / `affected_scope` / `display_scope`），不得因展示过滤丢弃其他文件的新错误或据此报 `clean`（§3.3）。
- 明确**三级能力体系**（L1 适配器 / L2 skill·MCP·plugin / L3 通用执行），工程化是加速路径而非天花板（§0.6）。
- 增加**工具工程化接入评估器**与适配器维护预算；首期收缩为 P0.1–P0.4，LSP 提升到 P1 并按主语言与调用数据提前（§8.3、§9、§10）。
- 指标扩展为任务级：成功任务 token/时间、重复调用、摘要遗漏率、回退率、跨能力模型完成率（§8.2）。
- 顶部新增「第一性原理」：以确定性工程驾驭不确定性的智能（不确定性智能与确定性工程、动力源与 Harness 比喻、控制论闭环、确定性的三个层次、硬约束与软约束、10× 模型升级检验）。

---

## 第一性原理：以确定性工程驾驭不确定性的智能

> **Harnessing Probabilistic Intelligence through Deterministic Engineering.**
> 以确定性的工程系统，驾驭不确定性的智能。

（建议同时上提至项目架构文档 [00-总览](../architecture/00-总览.md) 的开篇。）

### 不确定性智能与确定性工程

> 大语言模型是一种具有概率性和不确定性的智能能力。模型能力的持续提升，可以降低错误发生的概率，但无法天然提供行为边界、执行保障与结果正确性。
>
> 如同内燃机通过精密的机械结构与控制系统，将燃料燃烧释放的能量转化为可控的机械运动，Agent Harness 通过确定性的工程机制，将模型的不确定性智能转化为可控、可观测、可验证、可持续推进的生产能力。
>
> xsgent 允许模型在受控边界内充分发挥其理解、推理、规划、创造与决策能力，同时由工程系统承担执行、约束、反馈、验证与纠偏职责。
>
> 系统应尽可能减少不必要的模型参与，将能够由传统计算机程序可靠解决的问题交还给程序，将真正需要智能的问题交给模型。
>
> 系统的可靠性应建立在可验证的工程机制之上，并避免依赖模型始终作出正确判断这一假设。
>
> 模型能力的提升应当扩大系统的能力上限，工程机制则应持续保障系统的可靠性下限。

### 模型是动力源，Harness 是发动机系统

| 汽车工程 | Agent 工程 | 职责 |
| --- | --- | --- |
| 汽油燃烧释放能量 | LLM 推理 | 提供动力 |
| 气缸 | Context 边界 | 限制作用空间 |
| 活塞 | Tool Calling | 把能力转化为具体动作 |
| 曲轴 | Orchestrator | 把离散动作组织为连续工作 |
| 变速箱 | 模型路由与任务调度 | 匹配不同任务的动力需求 |
| ECU | Harness 控制系统 | 动态调节运行状态 |
| 传感器 | 工具反馈与遥测 | 感知真实环境 |
| 刹车系统 | 权限、预算、熔断机制 | 限制风险 |
| 仪表盘 | Observability | 展示运行状态 |
| 方向盘与导航 | 用户意图与任务目标 | 决定前进方向 |

LLM 既提供动力，也承担一部分“驾驶”职责（判断、规划、创造、纠错），所以约束必须分两类：

| 硬约束（程序强制执行） | 软约束（模型可按实际情况调整） |
| --- | --- |
| 文件系统权限 | 推荐使用的工具 |
| 网络访问权限 | 推荐执行顺序 |
| 数据访问边界 | 推荐任务拆分方式 |
| 资源预算 | 推荐修复方案 |
| 危险操作审批 | 推荐上下文选择 |
| 强制验收条件 | 推荐推理策略 |
| 审计机制 | 推荐重试策略 |

硬约束的实现落点在 §8（权限、沙箱、预算、审批、审计、验收）；软约束走 skill、提示词与 `next_actions`，只给建议、不作拦截条件。

### 控制论视角：闭环，而不是一次生成

```mermaid
flowchart TD
    A[用户目标] --> B[Harness 控制系统]
    B --> C[LLM 推理与决策]
    C --> D[动作校验与权限约束]
    D --> E[确定性执行器]
    E --> F[真实环境]
    F --> G[检测与验证]
    G --> H{达到目标?}
    H -->|否| B
    H -->|是| I[交付结果]
    D -->|拒绝或超限| B
```

模型说“修好了”只是模型的判断。编译器判断能否编译，类型检查器判断类型是否正确，测试框架验证已有测试覆盖的行为，Git 记录实际变更，Harness 判断是否满足交付条件。**模型可以犯错，系统必须具备发现、限制和纠正错误的能力。**

### 确定性的三个层次

| 层次 | 目标 | 可实现程度 |
| --- | --- | --- |
| 推理确定性 | 每次模型都产生相同的思考与判断 | 不必强求 |
| 行为确定性 | 相同动作请求遵循一致的执行规则与权限边界 | 可以高度实现 |
| 结果确定性 | 最终交付满足明确、可验证的验收条件 | 取决于任务的可验证性 |

**允许路径具有多样性，要求行为具有边界，要求结果具有可验证性。**

### 模型升级检验（10× 检验）

设计每一个 Harness 模块时问一句：**假设明天模型的智能水平提升十倍，这个模块是否仍然具有独立的工程价值？**

| 价值变化 | Harness 能力 |
| --- | --- |
| 可能下降 | 复杂 Prompt 技巧、强制思维步骤、固定任务拆解模板、针对模型缺陷的补丁 |
| 长期存在 | 确定性工具执行、环境感知、状态持久化、结果验证 |
| 可能上升 | 权限与隔离、资源调度、审计与可追溯性 |

模型越强，能造成的实际影响越大，工程控制的重要性也随之提高。

---

## 0. 理念：用工程学约束提高查询命令的有效性

### 0.1 三条原则

1. **用严谨的计算机工具替代 AI 的不确定性。**
   探测工具是否存在、拼命令行、选输出格式、解析输出、过滤无关项、排序、去重、跨轮对比、失败分类、脱敏、截断、留底——全部由确定性代码完成。**不要在不需要智能的地方消耗智能。**
2. **AI 只做决策、分析与推进工作。**
   模型只回答“做什么、针对哪个目标、选哪个假设、怎么改、是否升级权限或向用户提问”。**常规路径**不设计命令、不加 flag、不从原始文本里猜含义、不手工数字数；探索性、一次性问题保留通用执行能力（§0.6 的 L3）。
3. **工程学约束让模型不必操心确定性的事。**
   schema、参数上限、超时、并发、审批、沙箱、输出预算、审计由框架强制；约束必须可降级、可绕行、可评估（§0.2 公理 5、6）。

**一句检验**：每接入一个工具/能力，先问“哪些步骤能交给确定性代码？”——答案之外的部分才留给模型。

### 0.2 六条架构公理（长期原则）

1. 能由确定性代码可靠完成的工作，不交给模型重复推理。
2. 模型负责意图理解、决策、归因与未知问题探索。
3. 框架负责状态、执行、权限、资源约束与审计。
4. 结构化摘要不得取代原始证据。
5. 工程约束必须可降级、可绕行、可评估。
6. 只有能证明实际收益的工程约束，才值得长期维护。

### 0.3 确定性分层（工程化消除的是“不必要的不确定性”，不是承诺零不确定性）

第一性原理把确定性分为**推理确定性（不必强求）/ 行为确定性（高度实现）/ 结果确定性（取决于可验证性）**三层；落到可计算实现，再细分为下表：

| 层次 | 设计目标 |
| --- | --- |
| 参数生成 | 确定性 |
| 权限判定 | 确定性 |
| 结果解析 | 确定性、可回放（同输入同输出） |
| 结果统计 / 对比 / 排序 / 去重 | 确定性 |
| 外部工具执行 | **尽可能可复现**：记录工具版本、argv、cwd、工作区快照/seed；同一测试命令可能因网络、负载、依赖版本、并发竞争、随机种子得到不同结果 |
| 外部环境状态 | 可观测、可追踪（版本、快照、时间） |
| 模型决策 | 允许不确定性 |

### 0.4 设计律（可逐条检查，评审时按此打勾）

| # | 约束 | 具体要求 | 落点 |
| --- | --- | --- | --- |
| 1 | 命令不由模型拼（常规路径） | 适配器固定 argv 与机器可读输出格式（`--output-format json` / `--json` / `--message-format=json` / `--junitxml`）；模型只传语义参数（`targets` / `scope` / `level` / `fix`）；自定义命令由人写一次配置（argv 数组，不经 shell） | `ToolchainAdapter.build_argv`、`[toolchain.adapters.*]` |
| 2 | 结果不靠模型读原文 | 解析器只认结构化字段；解析失败显式返回 `parse_failed` 并保留 `out-N`，不把乱码当成功喂给模型 | 适配器 `parse()` |
| 3 | 含义由框架算好 | 每个领域有自己的摘要（计数、新增/修复、Top 规则、可自动修复数、`next_actions`）；**不硬套同一个模型** | §3.2、§3.3 |
| 4 | 参数有 schema 与硬上限 | 时间窗、条数、目标、超时、并发、输出预算写在 `args_model` 与配置上限里 | `args_model`、Agent 批次执行限流、`max_diagnostics` |
| 5 | 失败语义先分类 | `tool_missing`（附安装提示）、`timed_out`、`parse_failed`、`denied`、`skipped` 与真实失败分开；模型只处理真实失败 | `ResultStatus`、`ErrorKind` |
| 6 | 可复现（限定层次） | 解析、统计、排序、去重确定；外部执行记录 `ExecutionEnv`（版本/argv/工作区快照） | §0.3、§3.1 |
| 7 | 可审计、可评估 | 截断、拒绝、工具缺失、新增/修复、摘要遗漏、回退都写入遥测 | `ToolExecMeta`、`app/audit/`、`evals/` |
| 8 | 标准优先（诊断域） | 诊断字段对齐 LSP Diagnostic 语义；SARIF 作为诊断的导入/导出交换格式 | `Diagnostic`、适配器输入 |
| 9 | 约束有错不得静默 | 按 §3.5 不变量：`exit_code ≠ 0` 且解析不出诊断 → `parse_failed`，绝不报 `clean`；解析失败降级为过滤原文 + `out-N` | 适配器 `parse()`、`ResultStatus` |
| 10 | 统一执行契约，保留领域语义 | 各领域共享外壳（状态、证据、环境、预算、审批），payload 由领域自己定义 | §3.1、§3.2 |
| 11 | 只读不等于安全：按能力审批 | 审批由 `ToolCapabilities` × 权限模式 × 工作区信任决定，不由 `read_only` 单独决定 | §8.1 |
| 12 | 工程化是加速路径，不是天花板 | 三级能力体系；L1/L2 缺失或失效时必须能退回 L3 通用执行 | §0.6 |

**反模式（出现即退回）**：

- 让模型写 `pytest ... | grep FAILED | head` 这类管道自行提取结果；
- 把原始日志或整份 JSON 塞进上下文，让模型自己算失败数；
- 每个工具各有一套输出格式，模型每次都要重新理解；
- 默认全量扫描，不按改动文件优先展示；
- 解析失败时把原始文本原样返回，假装成功；
- `exit_code ≠ 0` 却返回 `clean`，或用摘要覆盖原始证据；
- 用一个 `Diagnostic` 或同一个 `DecisionSummary` 硬套 Docker / Terraform / Prometheus 等不同领域语义；
- 以“只读”为由放行会执行项目代码（pytest、eslint、LSP、`terraform plan` 等）或访问网络的操作；
- 文件内容一变就丢弃基线，导致无法统计“新增 / 已修复”；
- 只展示改动文件，却把其他文件中的新错误丢掉或据此报 `clean`；
- 把“确定性”说成整个系统不存在不确定性（外部执行只承诺尽可能可复现）；
- 约束误拒合法操作后没有逃生通道（§3.5、§8.2）。

### 0.5 为什么模型变强也不替代这套管线

用开篇的 10× 检验衡量：假设明天模型智能提升十倍，这个模块是否仍有独立工程价值？

模型变强改善的是**单次推理质量**与工具调用熟练度，不会自动带来**确定性**；下面五类收益不随模型变强消失，其中两类会被放大：

| 收益维度 | 模型变强后 | 说明 |
| --- | --- | --- |
| 可复现与可审计 | 不消失 | 同输入同输出（解析/统计）、离线回放、跨会话一致的 delta 基线；采样再稳也不是确定性 |
| 跨轮状态管理 | 不消失 | 没有持久化基线，模型无法可靠回答“多了几条、修掉几条” |
| 安全边界与审批 | 无关 | 权限、沙箱、审计与模型强弱正交 |
| token 预算与注意力 | 放大 | 强模型读 5000 行日志也能懂，但 token、延迟、长会话提前压缩的代价还在；省下的注意力应花在决策上，且模型越强越贵 |
| 模型分层与并行 | 放大 | 子代理、分支、蜂群会跑便宜档模型；确定性摘要抬高下限；并行规模越大，上下文污染越贵 |

因此约束按**模型能力韧性**排优先级，不搞一律求全：

| 优先级 | 约束类型 | 例子 | 理由 |
| --- | --- | --- | --- |
| 必做（模型覆盖不了） | 状态与基线、权限边界、静默错误拦截、审计 | delta 基线、能力审批、`parse_failed` 不变量、掩码检测、遥测 | 模型变强也不会自动获得 |
| 值得做（收益递减慢） | 结果结构化、去噪、留底 | 领域摘要、`out-N`、日志过滤 | 成本与注意力收益随模型变贵而放大 |
| 可轻（模型会自然覆盖） | 命令正确性、工具存在性 | 固定 argv、`tool_missing` 提示 | 确定性实现仍更便宜更稳，但不值得过度投入 |

同时要承认：**约束本身是新的失败面**（适配器解析失败、基线键冲突、白名单误拒、`next_actions` 误判）。每条约束都必须能回答三件事：它拦住的是哪一类模型能力覆盖不了的不确定性、出错时怎么降级（§3.5）、误伤怎么度量与裁剪（§8.2）。答不上的约束不做。

### 0.6 三级能力体系（工程化是加速路径，不是能力天花板）

| 层级 | 内容 | 形态 | 何时用 |
| --- | --- | --- | --- |
| **L1 确定性工具** | 高频、标准化、输出可结构化解析的任务 | 原生适配器（`diagnose` / `verify` 等） | 默认路径 |
| **L2 技能与扩展** | 领域知识、外部系统、半结构化任务 | skill / MCP / plugin（容器、CI、可观测性、IaC） | 需要领域手册或外部系统时 |
| **L3 通用执行** | 未知问题、临时命令、复杂探索（如用 `readelf` / `nm` / `ldd` / `pkg-config` 交叉分析链接问题） | `run_command`、`ssh_exec`、后台任务 | L1/L2 未覆盖或不够用时；受统一权限与沙箱约束 |

**L1/L2 失效或缺失时必须能退回 L3；框架不得阻止模型读原文、跑临时命令。** 不要为了覆盖率把 L1/L2 做成能力上限。

---

## 1. 接入总览（只列要做的）

| 领域 | 阶段 | 形态 | 领域结果模型 | 确定性职责（计算机做） | 模型只做（决策） |
| --- | --- | --- | --- | --- | --- |
| 代码诊断（ruff / mypy / clang-tidy / eslint / tsc 等） | **P0.2** | 原生适配器 | `DiagnosticReport` | 探测、argv、解析、排序、去重、delta、留底 | 选修哪些、怎么修 |
| 测试执行（pytest / vitest / ctest / go test / cargo test / E2E） | **P0.2**（首批 pytest） | 原生适配器（E2E 走后台） | `TestReport` | 计数、失败用例、掩码检测、最短复现提示、留底 | 选择复现范围、定位修复 |
| 语言服务 LSP（clangd / pyright / ts / gopls / rust-analyzer） | **P1**（主语言 C/C++ 时 P0.2 同级提前） | 原生按需注册 | 符号/引用结果 + `Diagnostic` | 服务器探测、进程管理、诊断归一 | 选符号/位置、跳转、改动 |
| 容器与部署（Docker / Compose） | **P2** | 内置插件最小动作集 | `ServiceStatus` / `LogDigest` | 固定动作、校验生效配置、健康等待、日志过滤、能力审批 | 起哪些服务、是否 exec / 清理 |
| CI/CD（GitHub Actions / GitLab CI / Jenkins / CircleCI / Travis CI） | **P2** | MCP / 只读适配 + skill | `CiRunSummary` | 列失败 run、取失败 job 日志、去噪、错误片段、留底 | 定位原因、本地复现修复 |
| 基础设施即代码（Terraform / OpenTofu / Ansible） | **P3** | 只读适配 + skill | `PlanSummary` | `plan -json` 增/改/删/替换与风险标记、`--check --diff` | 解释变更、判断风险 |
| 监控与可观测性（Prometheus / Loki / OpenSearch / Jaeger / OTel / Datadog / New Relic） | **P3** | MCP 只读查询 + skill + 专家绑定 | `QuerySummary` | 时间窗/条数上限、白名单、脱敏、留底 | 选目标与时间窗、归因 |
| Kubernetes（只读） | **P3** | MCP / 只读适配 | `ResourceSummary` | `get`/`describe`/`logs`/`events`、白名单、去噪 | 定位异常、下钻对象 |
| 项目管理与协作（Jira / Slack） | **P3** | MCP + 通知钩子 | `IssueSummary` / 通知模板 | 读写 schema、能力审批、密钥管理 | 读任务、状态流转、通知内容 |

**落地顺序**：P0.1 统一执行结果协议 → P0.2 首批 3 个适配器 → P0.3 Edit→Diagnose→Fix→Verify 闭环 → P0.4 Delta / 预算 / 遥测 / A/B → P1 语言工具与 LSP（按真实调用数据）→ P2 容器与 CI → P3 外围能力。

---

## 2. 现状基线（xsgent 已经有什么、缺什么）

原则：**先复用已有机制，不另起一套执行/审批/输出管线。**

| 能力 | 已有落点 | 缺口 |
| --- | --- | --- |
| 项目工具链探测 | `agent/fingerprint.py:174` `detect_project()` 识别 Python/CMake/Make/Meson/Node/Rust/Go 的 build/test/lint/format 命令，注入系统提示词环境段（`project_context.py:225` `environment_note`） | 只“告诉模型命令”，**不解析结果**，也不做范围控制 |
| 写后语法检查 | `agent/syntax_check.py:91` `check_syntax()` + `:104` `syntax_note()`（Python/JSON/TOML/YAML + 可选 tree-sitter） | 仅语法级，不跑 linter / 类型检查 / 测试 |
| 验证命令识别与分级 | `status.py:511` `is_verify_command()`、`:519` `classify_verify_level()`（L1–L4） | 只用于状态动画和遥测标记，不把输出结构化成报告 |
| 验证失败掩码检测 | `agent/telemetry.py:675` `detect_masked_verify_failure()`（退出码 0 但输出有失败摘要） | 只有检测，没有统一报告对象 |
| 单次工具执行遥测 | `agent/telemetry.py:619` `ToolExecMeta` / `CommandMeta`（`is_verify`、`exit_code`、`spill_ref`、`masked_failure`） | 需新增诊断/任务级事件字段 |
| 长输出处理与留底 | `agent/output_filter.py:118` `redact()`、`:1909` `compact_output()`；`agent/result_tools.py:60` `save_spill()`（`out-N`） | 已有，可直接复用 |
| 后台长任务 | `agent/background.py:87` `JobManager`（`run_command(background=true)` + `command_output` / `command_kill`） | 已有，长测试/E2E 直接走这里 |
| 受限并发与失败隔离 | `agent/loop.py` 批次执行、`max_parallel_tools` 信号量与 `errors.py` 异常分类 | 已有，适配器沿用现有运行时；孤立参考辅助已按 [0044](../decisions/0044-retire-reference-http-service.md) 退役 |
| 工具契约与权限 | `agent/tools.py:293` `ToolContext`、`FileStateTracker`（`:220`）、`build_default_registry()`（`:1224`）；`read_only` / `requires_approval` | 现有 `read_only` 只表达输出语义；需补 `ToolCapabilities` 用于审批（§8.1） |
| LSP | `agent/lsp/tools.py:340` `register_lsp_tools()`：`lsp_definition` / `lsp_references` / `lsp_hover` / `lsp_rename`，仅 C/C++（clangd） | 多语言 LSP 未接；LSP diagnostics 未纳入 `Diagnostic` |
| 钩子（hooks） | `extensions/features.py:12-15`：事件 `user_prompt` / `pre_tool` / `post_tool` / `stop`，退出码 2 拦截，5 秒超时 | 可先用 `post_tool` / `stop` 承担门禁 |
| 插件扩展点 | `extensions/api.py:63` `PluginContribution`：`mcp_servers` / `tools` / `prompt_notes` / `summary` / `hooks` / `commands` / `skills`；`PluginContext` 提供 `root` / `home` / `env` / `options` / `state_dir` | 可承载容器等外围集成，不必进核心 |
| MCP 与延迟发现 | `extensions/mcp_client.py`（`McpManager`、审批档位 `trust` / `trusted_tools` / `enabled_tools` / `disabled_tools`）；`agent/mcp_discovery.py:14-15` | 外部系统优先走这里 |
| skill / 专家 | 内置 9 个 skill（含 `verify-task`、`cpp-build`、`sys-triage`、`trace-code` 等）；5 个专家（`sys-triage`、`cpp-expert`、`av-expert`、`explorer`、`verifier`）；`ExpertConfig.mcp_servers`（`extensions/features.py:512`）支持专家绑定 MCP | 可复用来挂领域手册 |
| 远程工作区后端 | `agent/workspace.py:19` `WorkspaceBackend` 协议 | 容器执行后端可循此协议扩展 |
| 正式 Web 服务 | `web/` | Harness 自身交互入口；独立练习部署已退役。被开发项目的容器适配工具不受影响 |
| 审计与 RSI | `agent/telemetry.py`、`app/audit/`、`evals/` | 新能力要接任务级指标，用数据评估收益 |

---

## 3. 目标架构：统一执行契约，保留领域语义

**统一的是协议、生命周期、权限、错误处理、输出预算与审计；不是所有工具的业务含义。**

```text
  外部工具（ruff / pytest / docker compose / gh / terraform / prometheus …）
        │
        ▼
  ① 探测层 Probe        project fingerprint + 可执行探测 + 配置覆盖
        │
        ▼
  ② 适配器层 Adapter     detect / capabilities / build_argv / parse
        │
        ▼
  ③ 领域结果模型          DiagnosticReport / TestReport / ServiceStatus / CiRunSummary / PlanSummary / QuerySummary …
        │                 ↕ 统一外壳 ResultEnvelope[PayloadT]（status、evidence、env）
        ▼
  ④ 消费层               diagnose / verify / compose_logs / ci_runs …
        │                     ├── 回合循环（改 → 验 → 修）
        │                     ├── 范围 / 预算 / out-N 回读
        │                     └── 遥测 / 审计 / evals
        ▼
  模型只看到：各领域的决策级摘要 + 语义参数入口
```

四条分层约束：

1. **执行复用现有路径**：所有外部命令最终都经 `run_command` 的沙箱包装、超时、审批、遥测路径执行（`agent/tools.py`），适配器不自己起进程。
2. **适配器只做三件事**：探测可用性 → 拼固定 argv（白名单参数）→ 解析 stdout/stderr 为领域结果；不解析的命令不包装成工具。
3. **领域模型各管各的**：新增领域先写新的 payload 类型，不得往 `Diagnostic` 或 `DiagnosticReport` 里塞可选字段。
4. **外部系统走扩展层**：容器、CI、可观测性、K8s、项目管理不做核心工具，优先插件（`PluginContribution.tools`）或 MCP。

### 3.1 统一执行契约（envelope）

```python
class ResultStatus(StrEnum):
    OK = "ok"                    # 执行成功且无发现
    HAS_FINDINGS = "has_findings"  # 执行成功但有错误/告警/异常
    FAILED = "failed"            # 工具真实失败（非环境问题）
    TOOL_MISSING = "tool_missing"
    TIMED_OUT = "timed_out"
    PARSE_FAILED = "parse_failed"
    DENIED = "denied"            # 权限/沙箱拒绝
    SKIPPED = "skipped"

class EvidenceRef(BaseModel):
    ref: str                     # out-N（完整证据，已脱敏）
    truncated: int = 0           # 摘要被截断的条数

class ExecutionEnv(BaseModel):
    argv: list[str]              # 实际执行的参数（不含密钥）
    cwd: str
    tool_version: str | None = None
    workspace_rev: str | None = None   # git revision / 文件快照标识
    started_at: str | None = None
    duration_ms: int

class ResultEnvelope(BaseModel, Generic[PayloadT]):
    status: ResultStatus
    payload: PayloadT
    evidence: EvidenceRef | None = None
    env: ExecutionEnv
```

- 外壳只承载**所有工具共有**的东西：状态分类、证据留底、执行环境、预算与审批结果；`payload` 是领域模型。
- `next_actions` 属于领域 payload（由各领域规则生成），不放进通用外壳。
- 渲染层按领域 payload 各自渲染，不写一个大而全的渲染器。

### 3.2 领域结果模型（只统一外壳）

| 领域 | payload 类型 | 关键字段 | 证据 |
| --- | --- | --- | --- |
| 代码诊断 | `DiagnosticReport` | `verdict`、counts、delta、top_rules、autofixable、diagnostics、`outside_display_errors`、next_actions | `out-N` |
| 测试执行 | `TestReport` | passed / failed / skipped / errors、failed_tests[]（name / file / line / 最短复现提示）、duration | `out-N` |
| 容器 | `ServiceStatus` / `LogDigest` | services[]（state / health / ports / exit_code）、异常摘要；关键 error 行 | `out-N` |
| CI | `CiRunSummary` | run / job / step、失败步骤、错误片段 | `out-N` |
| IaC | `PlanSummary` | add / change / destroy / replace 计数与资源列表、风险项 | `out-N` |
| 可观测性 | `QuerySummary` | 时间窗、行数/样本数、聚合结果、异常摘要 | `out-N` |
| Kubernetes | `ResourceSummary` | 对象、状态、事件、异常日志摘要 | `out-N` |
| 项目管理 | `IssueSummary` / 通知结果 | issue 字段、状态流转结果、通知发送结果 | — |

### 3.3 代码诊断领域模型与范围

```python
class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    NOTE = "note"

class Position(BaseModel):
    line: int                  # 1 起
    column: int | None = None  # 1 起；无列号时 None
    end_line: int | None = None
    end_column: int | None = None

class Diagnostic(BaseModel):
    file: str                  # 相对工作区路径（越界路径转绝对并脱敏）
    position: Position
    severity: Severity
    rule: str | None = None    # 对齐 LSP code / SARIF ruleId：F401 / TS2322 / clang-diagnostic-*
    message: str
    source: str                # 适配器名：ruff / pyright / eslint / tsc / lsp:clangd / ...
    fix: str | None = None     # 工具明确标记的安全自动修复提示（不含 unsafe fixes）

class DiagnosticCounts(BaseModel):
    error: int = 0
    warning: int = 0
    info: int = 0
    note: int = 0

class DiagnosticDelta(BaseModel):
    baseline_available: bool
    new: list[str]             # 新增诊断 identity
    fixed: list[str]           # 已消失的 identity
    persisting: int
    moved: int                 # 仅位置变化
    uncertain: int             # 匹配不可靠，不计入 new / fixed
    confidence: Literal["high", "medium", "low"]

class DiagnosticReport(BaseModel):
    verdict: Literal["clean", "has_errors", "has_warnings"]
    counts: DiagnosticCounts   # 按 execution_scope 全量统计
    delta: DiagnosticDelta
    top_rules: list[tuple[str, int]]
    autofixable: int           # 仅安全修复
    diagnostics: list[Diagnostic]      # display_scope 优先，已排序、截断
    truncated: int
    outside_display_errors: int        # 展示范围之外仍存在的 error 数（不得静默丢失）
    next_actions: list[str]
    duration_ms: int
```

- **标准对齐**：`Diagnostic` 字段语义对齐 LSP `Diagnostic`（`range` / `severity` / `code` / `source` / `message`），`code` 对应 `rule`；SARIF 作为诊断域的导入/导出格式。适配器优先消费工具自带的 JSON / SARIF 输出。
- **三个范围**：

  | 范围 | 含义 | 用途 |
  | --- | --- | --- |
  | `execution_scope` | 工具实际检查的范围（全项目 / 改动文件 / 指定路径） | `counts` 与 `verdict` 按它全量统计，报告真实总数 |
  | `affected_scope` | 改动可能影响的范围（被引用模块、类型依赖等，保守估计） | 决定额外检查与展示优先级 |
  | `display_scope` | 优先展示给模型的范围（默认 = 改动文件） | **只影响展示顺序与截断** |

  规则：展示过滤**不得**丢弃 `execution_scope` 内其他文件新产生的错误，也**不得**据此报 `clean`。存在 `display_scope` 之外的 error 时，报告里给出 `outside_display_errors` 与 `out-N` 入口，`next_actions` 提示“另有 N 条未改动文件中的错误”。类型检查、构建与测试默认 `execution_scope` 为全项目（或项目配置范围）。
- **排序与预算**：按 `severity → 文件 → 行号` 排序；单次返回上限 `max_diagnostics`（默认 50），超出计入 `truncated`；完整原文 `save_spill()` 存 `out-N`，模型用 `result_search` / `result_read` 回读。
- **`next_actions`** 由规则生成（确定性）：`autofixable > 0` → “`diagnose(fix=true)` 可修 N 项（安全修复）”；`tool_missing` → 安装提示；`parse_failed` → “原文在 out-N”；`outside_display_errors > 0` → 提示存在范围外错误。`fix=true` 属写操作，走审批，修复后必须重新验证。
- **`autofixable`** 只统计工具明确标记的安全修复（如 ruff 不计 `--unsafe-fixes`，pyright 无则 0），修复后重新运行确认。

### 3.4 基线、内容快照与 delta（修正原设计的逻辑矛盾）

原设计“文件指纹变化就重建基线”与“统计新增/已修复”自相矛盾：Agent 修代码本身就会改变文件指纹。修订为两个独立概念：

- **可比性标识（comparability）**：`工作区根 / git worktree 与分支身份 + adapter 名称与版本 + 参数（level / fix / execution_scope）+ 基线 schema 版本`。
  - 只有可比性变化或基线文件损坏时，才重建基线并返回 `baseline_available=false`。
- **内容快照标识（snapshot）**：每个目标文件的 `(mtime, size)` 或内容 hash + git revision。
  - 内容变化只说明**需要重新检查**，**不使基线失效**；重新检查后在新旧诊断之间做匹配得出 delta。
  - 会话恢复、上下文压缩**不影响**基线（基线持久化在会话目录，与上下文无关）。
- **诊断匹配**：稳定键不包含行号——`identity = (source, rule, normalized_message, context_fingerprint)`（`context_fingerprint` 取所在行/符号片段归一化）。跨版本匹配按文件做行映射（diff 对齐 + 行号偏移），结果分五类：`new` / `fixed` / `persisting` / `moved` / `uncertain`。
  - 文件大幅改写、符号缺失等无法可靠匹配的情况计入 `uncertain`，**不得硬算成 fixed 或 new**；`confidence` 低时 `next_actions` 提示 delta 仅供参考。
- **delta 只是提示**：不得覆盖本次 `diagnostics`、`counts` 与 `verdict`。

### 3.5 不变量与降级（约束不得引入静默错误）

1. `exit_code ≠ 0` 且 `parse(...)` 为空 → 状态 `parse_failed`（不是 `clean`），原文进 `out-N`；
2. `exit_code == 0` 但输出有失败摘要 → 复用 `detect_masked_verify_failure()` 标记，不得报 `clean`；
3. 解析失败 / 超时 / 工具缺失 → 降级为“过滤后的原文 + `out-N`”或 `tool_missing` + 安装提示，不阻断回合、不假装成功；
4. **摘要只是视图**：每条诊断保留 `文件:行:规则:消息` + `source`，完整证据恒在 `out-N`，模型可随时 `result_read` / `result_search` 回读；
5. `next_actions` 是规则提示，不自动执行；`fix=true` 属写操作，走审批，修复后重新验证；
6. `display_scope` 只影响展示，不得改变 `verdict` / `counts`；`display_scope` 之外的 error 必须汇总为 `outside_display_errors` 并保留回读入口；
7. 基线只有在可比性变化时才失效；内容变化只触发复核，新诊断匹配不可靠时计入 `uncertain`；
8. 降级路径永远可用：`raw=true` 取过滤后的原文、适配器逐一开关、`run_command` 兜底，框架不得阻止模型读原文。

### 3.6 适配器协议（草案）

```python
class ToolchainAdapter(Protocol):
    name: str                          # ruff / pyright / pytest / ...
    languages: tuple[str, ...]         # python / typescript / cpp / go / rust / any
    level: str                         # L1 / L2 / L3 / L4
    def detect(self, root: Path) -> str | None: ...              # 可执行文件或 None
    def version(self, exe: str) -> str | None: ...               # 记录到 ExecutionEnv
    def capabilities(self) -> ToolCapabilities: ...              # 见 §8.1
    def build_argv(self, files: list[Path], *, fix: bool = False) -> list[str]: ...  # argv 数组，不经 shell
    def parse(self, stdout: str, stderr: str, code: int) -> list[Diagnostic]: ...
```

- 适配器注册表由探测结果驱动：**只有探测到的工具才注册对应能力**（与 `lsp_definition` 仅在 PATH 有 `clangd` 时注册一致，见 `agent/lsp/tools.py:340`）；没装时返回 `tool_missing` + 安装命令，不报错中断。
- 自定义工具走配置覆盖（`[toolchain.adapters.<名字>]`，见附录 B），`argv` 用数组而不是默认 shell 字符串。

---

## 4. P0：核心闭环（范围收缩，先验证再扩展）

**目标**：用最小范围跑通「统一协议 → 首批适配器 → Edit→Diagnose→Fix→Verify 闭环 → Delta/预算/遥测/A-B」，用真实数据决定 P1 扩什么。

### 4.1 P0.1 统一执行结果协议

- `ResultEnvelope[PayloadT]`、`ResultStatus`、`EvidenceRef`、`ExecutionEnv`（§3.1）；
- 领域 payload 骨架：`DiagnosticReport`（§3.3）与 `TestReport`；
- 错误分类（复用 `errors.py` 的 `ErrorKind`）与证据留底（复用 `save_spill()`）。

### 4.2 P0.2 首批适配器（3 个）

| 适配器 | 命令（固定 argv） | 领域模型 |
| --- | --- | --- |
| ruff | `ruff check --output-format json <files>`（`--fix` 仅安全修复；`--unsafe-fixes` 统计为不可自动修复） | `DiagnosticReport` |
| pyright | `pyright --outputjson <files>` | `DiagnosticReport` |
| pytest | `pytest --junitxml=<tmp>` 或 `-q` 摘要解析 | `TestReport` |

- 若 xsgent 的主要开发场景是 C/C++，则把 `clang-tidy`、`CMake`、`CTest` 与上面三个同级提前（不必拘泥 Python 优先）；多语言适配器按 §8.3 评估器在 P1 逐个加。
- 多语言扩展候选（P1）：black、mypy、eslint、prettier、tsc、vitest / jest、clang-tidy / CMake / CTest、go vet / go test、cargo clippy / cargo test、semgrep（可选）。

### 4.3 P0.3 Edit → Diagnose → Fix → Verify 闭环

**工具面**（语义参数，不含命令）：

| 工具 | 参数 | 行为 | 审批（按能力，见 §8.1） |
| --- | --- | --- | --- |
| `diagnose` | `targets?: list[str]`（默认改动文件）、`adapters?: list[str]`、`level?: "L1"\|"L2"\|"auto"`、`fix?: bool`、`all?: bool`、`raw?: bool` | 选适配器 → 经 `run_command` 同沙箱路径执行 → 解析为领域报告 → 范围/排序/去重/delta → 返回摘要 + `out-N` | 只读属性工具（ruff）免审批；`fix=true` 或执行项目代码的工具按能力审批 |
| `verify` | `scope?: list[str]`、`timeout_seconds?`、`background?: bool` | 跑项目测试命令（项目指纹 + 配置覆盖）；返回 `TestReport`；长测试自动走 `background.py` 的 `JOBS` | `executes_project_code` → 未信任工作区需审批 |

**触发策略**：

1. 写后毫秒级：沿用 `syntax_note()`，零成本。
2. **自动 L1 回检**：`auto_after_edit` 默认开启，但**批量编辑后防抖**（最后一次编辑后 `debounce_ms` 或一批编辑结束触发），并受 `per_turn_budget_seconds` 每回合预算限制；**只自动跑不执行项目代码、不访问网络的工具**（如 ruff），未信任工作区不放行 eslint/tsc 这类会加载项目配置/插件的工具。
3. 验证前 / `stop` 前：`stop` 钩子或 `verify` 工具触发 `executes_project_code` 类检查；`run_command` 识别到 `is_verify_command()`（`status.py:511`）时，成功输出补跑 `detect_masked_verify_failure()`，失败输出走结构化解析。
4. 用户可配：`post_tool` 钩子挂项目自定义 L1 检查（`~/.xsgent/hooks.json`，退出码 2 拦截），不改核心。

**决策级输出示意**（模型实际看到的内容，不是原始 JSON）：

```text
诊断摘要：ruff、pyright（execution_scope=全项目；display_scope=3 个改动文件）
结论：has_errors — 3 error / 7 warning（全项目）；较上次 last-good：新增 2、已修复 4、移动 1、不确定 0
错误：
  src/a.py:12:5   F401  `os` imported but unused（ruff，可安全自动修复）
  src/b.py:40:1   E501  Line too long (101 > 100)（ruff，可安全自动修复）
  src/c.py:88:9   reportArgumentType ...（pyright）
范围外：2 条未改动文件中的 error（out-7）
可自动修复：4 项（仅安全修复；fix=true 需审批，修复后重新验证）
下一步：修复后重跑 diagnose；完整清单 result_search(ref="out-7")
```

### 4.4 P0.4 Delta、预算、遥测与 A/B 评估

- delta 按 §3.4 实现（跨文件修改不丢基线，`uncertain` 不硬算）；
- 范围按 §3.3（`execution_scope` / `display_scope` / `outside_display_errors`）；
- 遥测写入 任务级与约束误伤指标（§8.2）；
- 用 `evals` 做前后对照（A/B）：对比启用确定性管线前后的成功任务 token、时间、重复调用次数、完成率；**用数据决定 P1 扩哪些适配器、淘汰哪些约束**。

### 4.5 落点（建议）

- `src/xsgent/agent/envelope.py`（或 `results.py`）：`ResultEnvelope` / `ResultStatus` / `EvidenceRef` / `ExecutionEnv`。
- `src/xsgent/agent/diagnostics.py`：`Diagnostic` / `DiagnosticReport` / 范围 / 排序 / 基线 / delta / 渲染。
- `src/xsgent/agent/toolchain/`：`probe.py`、`runner.py`、`capabilities.py`、`adapters/{ruff,pyright,pytest}.py`。
- `src/xsgent/agent/toolchain_tools.py`：`diagnose` / `verify` 工具注册。
- `src/xsgent/config.py`：`[toolchain]` 配置节（附录 B）。
- 遥测：`agent/telemetry.py` 新增诊断/任务级字段；接入 `app/audit/`。

### 4.6 验收标准

- fixture 项目上 `diagnose` 返回 `DiagnosticReport`；`verify` 返回 `TestReport`；未安装工具返回 `tool_missing` + 安装提示且不失败；超预算走 `out-N`；排序与解析确定性可复现。
- **基线跨自身修改仍可统计**：改代码后重跑，`new` / `fixed` / `persisting` 合理；外部改文件只触发复核不丢基线；匹配不可靠计入 `uncertain`。
- **范围不丢错误**：未改动文件中的新错误出现在 `outside_display_errors` 与 `out-N`，且不得据此报 `clean`。
- **不变量用例**：`exit_code ≠ 0` 且无解析结果不得报 `clean`；零退出但输出有失败摘要被标记；解析失败给出 `parse_failed` 与 `out-N`。
- **能力审批用例**：未信任工作区自动回检只跑 ruff；pytest / eslint 等执行项目代码的工具需要审批。
- 新测试 `tests/test_toolchain.py`（解析器用录制输出单测，端到端用临时项目），`ruff` / `pyright` 全绿，`tests/test_layering.py` 不回归。

---

## 5. P1：语言工具与 LSP 扩展（数据驱动）

- **扩展条件**：P0.4 的遥测与 A/B 数据（调用命中率、token 节省、回退率、维护成本）决定下一批适配器；每阶段新增适配器有上限（§8.3）。
- **语言工具**：按 §8.3 评估器逐个接入 black / mypy / eslint / prettier / tsc / vitest / jest / clang-tidy / CMake / CTest / go vet / go test / cargo clippy / cargo test / semgrep（可选）；E2E（Playwright / Cypress / Selenium）走后台。
- **LSP 深化**：现状仅 clangd 支持 C/C++ 四个工具（`agent/lsp/tools.py:340`）。按需探测 `pyright-langserver`、`typescript-language-server`、`gopls`、`rust-analyzer` 注册同类工具；LSP diagnostics 作为 `Diagnostic` 的另一来源（编辑后最快路径）；没装 server 就不注册并给出安装提示。
- **优先级提醒**：LSP 提供符号、引用、类型与诊断，是 Coding Agent 的核心信息源，优先级高于外围集成；主语言为 C/C++ 时，clangd / CMake / CTest 与 P0.2 同级提前。
- **能力注意**：LSP server 可能执行项目代码（读取 `compile_commands.json`、`cargo metadata`、构建脚本），`capabilities().executes_project_code = true`（§8.1）。

---

## 6. P2：容器与 CI（只读与受控动作）

### 6.1 容器与部署（Docker / Compose）

**定位**：模型只说“对哪个服务做什么”，不拼 docker 命令。解决两件事：

1. **可复现的依赖服务**：拉起 DB / Redis 等依赖，等待 healthy，跑集成/E2E 测试，再回收（与 `background.py` 的后台任务生命周期一致）。
2. **可选容器化执行**：按 `WorkspaceBackend`（`agent/workspace.py:19`）协议扩展执行后端，安全边界见下。

**工具面（最小动作集，固定 schema；审批按 §8.1 能力决定）**：

| 工具 | 语义参数 | 行为 | 能力 |
| --- | --- | --- | --- |
| `compose_status` / `compose_ps` | `project?` | 服务状态、端口、健康、最近异常摘要 | 本地 docker daemon 只读 |
| `compose_logs` | `service`、`tail?`、`since?` | 取日志 → `compact_output` 去噪 → `redact` 脱敏 → 关键 error 行 + `out-N` | 本地 docker daemon 只读 |
| `compose_up` | `services?`、`build?`、`wait_healthy?`、`timeout_seconds?` | 拉起指定服务，等待 healthy，超时终止 | `accesses_network`（pull/网络）、`modifies_external_state` |
| `compose_down` | `services?`、`volumes?` | 停止指定服务；`volumes=true` 视为破坏性 | `modifies_external_state`、`destructive`（`volumes=true`） |
| `compose_exec` | `service`、`command`（argv 数组，不经外层 shell 拼接）、`timeout_seconds?` | 在服务内执行命令 | `executes_project_code`、`modifies_external_state` |

**安全红线（写进实现与测试）**：

- **不信任项目自带的 compose 配置**：先解析**生效后的完整配置**（`docker compose config` 或等价结构化解析），逐项校验 `privileged`、`cap_add`、`devices`、`volumes`（宿主路径、`/var/run/docker.sock`）、`network_mode`、`pid` / `ipc`、`security_opt`、`user`、`env_file`、`build` 上下文与参数、`ports`；任何越界项拒绝或要求显式审批，**不能只靠模型没传 `--privileged` 就认为安全**；
- **绝不把 `/var/run/docker.sock` 挂进服务容器**，也不把宿主 docker socket 暴露给模型；
- 只操作工作区内配置的 compose 文件与 `allowed_services` 白名单；镜像默认仅允许本地构建或配置白名单，避免任意外部 pull；
- 与权限模式映射：`read-only` 仅允许 status/ps/logs；`workspace-write` 允许合规配置下的 up / exec / logs / down（不含 `-v`）；`danger-full-access` 才允许 `down -v`；
- 容器内命令的 stdout/stderr 同样进入 `output_filter` / `save_spill`，不直通上下文。

**决策级输出示意**：

```text
compose 状态（项目 demo，3 个服务）
- redis: running / healthy
- api: exited(1) — 最近日志 1 条 error（out-4）
- db: running / starting
结论：1 个服务异常；下一步 compose_logs(service="api")
```

**依赖与形态**：

- 仅当 `docker` 与 `docker compose` 可用、且工作区有 compose 文件（或配置指定路径）时注册工具；缺失时返回 `tool_missing` + 安装提示。
- 放 `extensions/builtin/container.py`（内置插件，`PluginContribution.tools`），配置 `[plugins.container]`；不进核心 `agent/`。
- 可选容器执行后端：用 `docker compose exec -T <service> <argv...>` 包装命令，文件读写仍走宿主 bind mount；不引入 docker.sock 直通。

**验收标准**：fixture compose 项目测 `up`（含 wait healthy）→ `logs` → `exec` → `down`；带 `privileged: true` / 宿主挂载 / docker.sock 的 compose 配置被拒绝或要求审批；越界服务名被拒；超时能杀进程；`docker` 不可用时不注册并提示。

### 6.2 CI/CD —— 只读状态与失败日志

**原则**：只读“拉状态 / 拉日志”；写动作（trigger / rerun / cancel / 部署）默认不暴露，需要时逐次审批且仅 danger。

**接入渠道（MCP 优先，不原生实现平台 provider）**：

| 通道 | 推荐形态 | 只读入口 |
| --- | --- | --- |
| GitHub Actions | `gh` CLI / GitHub MCP | `gh run list --json`、`gh run view --log-failed` |
| GitLab CI | GitLab MCP / `glab` | pipeline / job 状态与 trace 日志 |
| Jenkins | MCP（社区）或 REST 只读封装 | job 状态与 console log |
| CircleCI / Travis CI | MCP 或只读适配 | 最近 run 状态与失败日志 |

**确定性处理（模型只看摘要）**：

1. 列最近失败 run（固定条数、固定字段）；
2. 取**失败 job** 的日志，而不是全量日志；
3. `compact_output()` 去噪 + 错误片段定位（失败步骤、首个 error 前后上下文）+ `redact()` 脱敏；
4. 输出 `CiRunSummary`（§3.2）+ `out-N` → **不塞进 `Diagnostic`**；
5. 内置 skill `ci-failure-triage`：定位失败步骤 → 本地复现 → 修复 → `verify` → 建议 rerun（只建议，不自动触发）。

**验收标准**：用 fixture MCP server（参照 `tests/fixtures/mcp_echo_server.py`）模拟 CI 工具：工具注册、能力审批、日志过滤与留底、skill 注入可测；真实平台端到端手工验收。

---

## 7. P3：外围能力

### 7.1 基础设施即代码（Terraform / OpenTofu / Ansible）

- **Terraform / OpenTofu**：`terraform plan -json` 解析 `resource_changes`，归纳为“新增 / 修改 / 删除 / 替换（`-/+`）”计数与风险项（删除有状态资源、替换而非原地更新），输出 `PlanSummary`；`terraform validate` 作为 L2 检查。**不暴露 `apply` / `destroy` / state 操作**。
- **能力警告**：`terraform plan` 会调用 provider、访问网络、执行外部数据源程序（`executes_project_code` / `accesses_network`），**不能因为“只读”就免审批**；Ansible `--check` 并非所有模块都保证无副作用，同样按能力审批。
- **Ansible**：`--syntax-check`、`--check --diff` 演练。
- **形态**：只读适配器（或独立 `iac_plan` 工具）+ 内置 skill `terraform-plan-review`（审查清单：变更范围、替换风险、依赖顺序、敏感输出）。
- **验收**：fixture plan JSON 解析出 `PlanSummary`；`apply` 不在工具表内（测试断言）；未信任工作区触发能力审批。

### 7.2 监控与可观测性

- **查询对象**：Prometheus（PromQL）、Loki / OpenSearch（日志）、Jaeger / OTel（trace）；商业平台（Datadog / New Relic）走 MCP。
- **形态**：MCP 只读工具（`enabled_tools` 白名单）+ skill 手册（查询模板、时间对齐、降噪）；输出 `QuerySummary`。
- **约束**：时间窗必填且有上限（默认 1h、最大 24h）；条数上限（如 50 条）；结果 `redact` 后返回，超长 `out-N`；写操作（silence、删除告警）不暴露；远程只读查询属 `accesses_network`，审批按 MCP 服务器信任配置（`trust` / `trusted_tools`）与工作区信任决定。
- **专家绑定**：`ExpertConfig.mcp_servers`（`extensions/features.py:512`）给 `sys-triage` 默认挂 observability MCP，配 skill 手册，避免把整段日志灌进上下文。

### 7.3 Kubernetes（只读）

- 只暴露 `get` / `describe` / `logs` / `events`（MCP 或只读适配），资源类型与命名空间走白名单；输出 `ResourceSummary`；
- **不暴露 `apply` / `delete` / `exec` / 端口转发**；查询结果同样走去噪、脱敏、留底。

### 7.4 Jira / Slack

- **Jira**：读 issue；更新状态/评论按能力审批（`modifies_external_state`）。走 MCP + skill（“issue key → 分支名 → 提交信息关联 → 回写状态”）。
- **Slack**：定位为**通知出口**：`stop` 钩子（回合结束摘要）、审批等待、`schedule` 任务完成时发送；webhook / token 走环境变量或 `SecretStr`，不写进 `config.toml` 明文。

### 7.5 自定义适配器与入口

- `[toolchain.adapters.<名字>]` 声明式自定义适配器：`argv` 数组（`{files}` 占位，不经 shell）+ `format`（json / sarif / regex 字段映射），由人写一次、系统固定执行；覆盖公司内部工具。
- 入口：`/diagnose`、`/verify` 斜杠命令与 `xsgent diagnose` 子命令（P3 统一做）。

---

## 8. 统一工程化治理

### 8.1 能力化权限与工作区信任（只读不等于安全）

```python
class ToolCapabilities(BaseModel):
    reads_workspace: bool = True
    writes_workspace: bool = False
    executes_project_code: bool = False   # 执行项目里的代码/脚本/配置/插件
    accesses_network: bool = False
    accesses_secrets: bool = False
    modifies_external_state: bool = False
    destructive: bool = False
```

**典型工具的能力画像**（不是“只读就安全”）：

| 工具 / 动作 | executes_project_code | accesses_network | modifies_external_state | destructive |
| --- | --- | --- | --- | --- |
| ruff（无插件） | 否 | 否 | 否 | 否 |
| pytest / vitest / ctest / go test / cargo test | **是**（运行项目测试代码） | 可能 | 可能 | 否 |
| eslint / prettier / tsc | **是**（加载项目配置与插件） | 否 | 否 | 否 |
| CMake configure / build、compile_commands | **是** | 可能 | 写构建目录 | 否 |
| LSP server（clangd / pyright / rust-analyzer 等） | **是**（读构建配置、可能跑构建脚本） | 可能 | 否 | 否 |
| `terraform plan` / `ansible --check` | **是** | **是** | 可能 | 否 |
| `compose_up` / `compose_down` / `compose_exec` | 是（exec） | 是（pull/网络） | **是** | `volumes=true` 时是 |
| `compose_status` / `compose_logs` | 否 | 否 | 否 | 否 |
| MCP 远程只读查询 / Jira 更新 | 否 | 是 | 只读：否；更新：**是** | 否 |

**审批规则**（确定性函数 `decide_approval(capabilities, permission_mode, workspace_trust)`）：

1. 纯读取工作区（`reads_workspace=True`，其余能力为否）→ 免审批（`read-only` 模式也允许读取）；
2. `executes_project_code` 或 `accesses_network`：**未信任工作区需审批**；信任工作区且在权限模式与沙箱允许范围内按现有规则执行（仍受沙箱包装）；
3. `writes_workspace` → 按现有 `workspace-write` 规则；
4. `modifies_external_state` / `destructive` → 逐次审批，破坏性动作仅 `danger-full-access` 或拒绝；
5. `accesses_secrets` → 密钥只走环境变量 / `SecretStr`，输出脱敏；
6. `Tool(read_only=...)` 只表达输出语义，**不能单独决定审批**；工具契约新增 `capabilities` 字段，缺失时按保守默认（执行项目代码/网络视为是）处理。

**工作区信任**：

- 首次进入未信任工作区时交互确认或由配置 `[security] workspace_trust = "ask" | "trusted" | "untrusted"` 指定；信任状态进审计；
- 项目配置（`pyproject.toml`、`conftest.py`、eslint 配置、`Cargo.toml` 的 build 脚本、compose 文件、`compile_commands.json` 等）一律视为**可执行内容**，不能因为“只是读文件”就免审批。

### 8.2 治理表与指标

| 维度 | 规则 | 落点 |
| --- | --- | --- |
| 权限与审批 | 按 §8.1 能力 × 权限模式 × 工作区信任决定；破坏性动作仅 danger 或拒绝；新工具必须声明 `capabilities` 并在 `Tool` 上如实标注 | `agent/tools.py`、`agent/permissions.py`、`agent/approval.py` |
| 沙箱 | 外部命令统一走 `run_command` 的 `SandboxProvider` 包装；容器 exec 固定 argv、不经外层 shell 拼接；不自起进程 | `agent/tools.py`、`agent/sandbox_linux.py` |
| 超时与并发 | 每个适配器/查询独立超时；批量诊断与多查询使用既有执行限流与单点失败隔离、统一 `ErrorKind` | `agent/loop.py`、`errors.py` |
| 输出预算 | 领域摘要默认 ≤ 50 条；超限 `save_spill()`；日志走 `compact_output()`；统一 `redact()` 脱敏 | `agent/result_tools.py`、`agent/output_filter.py` |
| 遥测与审计（任务级） | 新工具写入 `ToolExecMeta`；指标接入 `app/audit/`：**每个成功任务的总 token 消耗、总执行时间、模型重复调用工具次数、结构化摘要导致的错误遗漏率、适配器降级/通用命令回退率、相同任务在不同能力模型上的完成率**；辅以 L1 诊断数与修复率、`verify` 首跑通过率、CI 失败→修复成功率、delta 命中率 | `agent/telemetry.py`、`app/audit/`、`evals/` |
| 约束误伤指标 | 遥测额外记录：`parse_failed` 次数、基线失配/重建次数、能力白名单误拒次数、`next_actions` 误判反馈、`uncertain` 占比；`evals` 做 A/B，无收益或误伤大的约束删除 | `agent/telemetry.py`、`evals/` |
| 降级与逃生通道 | 解析失败/超时/工具缺失 → `parse_failed` / `timed_out` / `tool_missing`，回退到过滤原文 + `out-N`，不阻断；保留适配器逐一开关、`raw=true` 取过滤原文、自定义适配器、`run_command` 兜底；框架不得阻止模型读原文或走 L3 通用执行 | `ResultStatus`、`[toolchain]` |
| 可选依赖 | 探测不到工具只返回 `tool_missing` + 安装命令，不失败、不阻塞；第三方 CLI 都是可选依赖，按需加载 | 各适配器 `detect()` |
| 配置 | 新配置写 `~/.xsgent/config.toml` 对应节；密钥只走环境变量 / `SecretStr` | `config.py`、`app/settings.py` |
| 测试 | 适配器用录制 stdout/stderr fixture 离线测；容器用 fixture compose；MCP 用 stub server；不变量与能力审批有专门用例 | `tests/test_toolchain.py`、`tests/fixtures/` |
| 跨平台 | Windows 下探测命令后缀与路径分隔、`cmd.exe`；容器需 Docker Desktop；平台缺失不报错退出 | 各探测点 |
| 分层守卫 | 核心不 import 插件；外部系统不进 `agent/`；`tests/test_layering.py` 必须通过 | `tests/test_layering.py` |

### 8.3 工具工程化接入评估器（先评估，再写适配器）

不是每个工具都值得工程化。**只有高频、稳定、重复、能明显降低模型负担的操作，才进入确定性执行层。**

| 维度 | 0 分 | 1 分 | 2 分 |
| --- | --- | --- | --- |
| 调用频率 | 低频 / 一次性 | 中频 | 高频重复 |
| 输出结构化程度 | 纯文本 / 不稳定 | 半结构化 | 自带 JSON / SARIF / API |
| 确定性处理收益 | 低（主要靠判断） | 中 | 高（大量计数 / 解析 / 去噪） |
| 长期维护成本（反向） | 高 | 中 | 低 |

- **≥ 7 分**：值得写专用适配器（进入 L1）；
- **4–6 分**：走 skill / MCP / 声明式适配器（L2）；
- **≤ 3 分**：不专门接入，保留 L3 通用执行覆盖；
- **维护预算**：每阶段新增原生适配器有上限（P0.2 为 3 个；P1 按 P0.4 的真实调用数据逐个加）；连续两个阶段命中率低或回退率高的适配器下线。

---

## 9. 分期路线与验收

| 阶段 | 内容 | 主要落点（建议，实施时再定） | 验收 |
| --- | --- | --- | --- |
| **P0.1** | 统一执行结果协议（`ResultEnvelope` / 状态分类 / 证据留底 / `ExecutionEnv`），领域 payload 骨架，错误分类 | `agent/envelope.py`、`agent/diagnostics.py`、`agent/telemetry.py` | schema 单测；`out-N` 闭环；错误分类与现有 `ErrorKind` 对齐 |
| **P0.2** | 首批 3 个适配器：ruff、pyright、pytest（主语言 C/C++ 时 clang-tidy / CMake / CTest 同级提前）；`ToolCapabilities` 骨架 | `agent/toolchain/`、`tests/test_toolchain.py` | 录制输出解析单测；临时项目端到端；`tool_missing` 提示 |
| **P0.3** | Edit → Diagnose → Fix → Verify 闭环：`diagnose` / `verify` 工具、自动 L1 回检（防抖 + 回合预算 + 能力限制）、不变量 | `agent/toolchain_tools.py`、`agent/tools.py` | 不变量用例；范围用例（`outside_display_errors` 不丢）；未信任工作区不自动跑 pytest |
| **P0.4** | 基线/delta（可比性与内容快照分离、`uncertain`）、范围与预算、能力审批、任务级遥测与 `evals` A/B | `agent/diagnostics.py`、`agent/telemetry.py`、`evals/` | 改代码后 delta 正确；基线仅在可比性变化时失效；A/B 指标可出数 |
| **P1** | 按真实调用数据扩展语言工具（eslint / tsc / clang-tidy / ctest / go / rust 等）与多语言 LSP | `agent/toolchain/adapters/`、`agent/lsp/` | 命中率/回退率达标才保留；LSP 诊断归一测试 |
| **P2** | Docker Compose 受控动作（完整生效配置校验 + 能力审批）；CI 只读接入（MCP 优先）+ `ci-failure-triage` skill | `extensions/builtin/container.py`、内置 skill、`tests/test_container.py`、`tests/test_ci_skill.py` | fixture compose 全链路；危险配置被拒；stub MCP 测试通过 |
| **P3** | IaC `plan -json` + `terraform-plan-review`；K8s 只读；可观测性 MCP + `sys-triage` 绑定；Jira / Slack；自定义适配器与 `/diagnose` `/verify` 入口 | 内置 skill、适配器、专家配置、`config.py`、`web/`、`tui/` | 白名单/时间窗/能力审批断言；配置往返测试；通知失败不影响回合 |

每阶段收尾统一跑：`uv run pytest`、`uv run ruff check .`、`uv run pyright`；真实项目手工演练一次；在 `docs/requirements.md` 补 R-xxxx。

---

## 10. 需要评审拍板的问题（Open Questions）

| # | 事项 | 评审建议 | 状态 |
| --- | --- | --- | --- |
| 1 | 自动 L1 回检 | 默认开启；批量编辑后防抖 + 每回合预算；只自动跑不执行项目代码、不访问网络的工具（未信任工作区不自动跑 pytest / eslint） | 待拍板 |
| 2 | LSP / SARIF 统一格式 | 采用，**限于诊断领域**：`Diagnostic` 对齐 LSP Diagnostic，SARIF 作导入/导出 | 待拍板 |
| 3 | Docker 容器边界 | 默认不信任项目配置；校验**生效后的完整 compose 配置**（特权、挂载、网络、设备、docker.sock 等） | 待拍板 |
| 4 | CI 与可观测性顺序 | Coding Agent 优先 CI（已按 P2 / P3 排入路线） | 待拍板 |
| 5 | 自定义适配器 | 支持；`argv` 数组而不是默认 shell 字符串 | 待拍板 |
| 6 | 长测试后台执行 | 60 秒作为初始值；必须保证任务生命周期与最终结果回收（`JOBS` + `out-N`） | 待拍板 |
| 7 | 基线键 | 内容 hash 作快照识别，可比性单独判定 | 已写入 §3.4 |
| 8 | 自动修复统计 | 仅统计工具明确标记的安全修复，修复后重新验证 | 已写入 §3.3 |

---

## 附录 A：接入清单（只列要做的，按阶段）

| 工具 / 类别 | 阶段 | 形态 | 确定性处理（计算机做） | 模型只做（决策） |
| --- | --- | --- | --- | --- |
| ruff、pyright、pytest | P0.2 | 适配器（`DiagnosticReport` / `TestReport`） | 探测、固定 argv、JSON/JUnit 解析、范围、排序、去重、delta、留底 | 选修哪些、怎么修、复现范围 |
| clang-tidy、CMake、CTest | P0.2（主语言 C/C++ 时）或 P1 | 适配器 | 同上（`compile_commands.json` 自动探测） | 同上 |
| black、mypy、eslint、prettier、tsc、vitest、jest | P1 | 适配器 | 同上 | 同上 |
| go vet、go test、cargo clippy、cargo test | P1 | 适配器 | 同上 | 同上 |
| Playwright / Cypress / Selenium | P1 | 适配器（E2E 走后台） | 失败用例提取、计数、留底 | 选择复现范围、定位与修复 |
| semgrep | P1（可选） | 适配器 / skill | JSON/SARIF 解析、去重、排序 | 判断是否真问题 |
| pre-commit 类门禁 | P0（已有 hooks） | `post_tool` / `stop` 钩子 | 退出码语义、超时、拦截原因透传 | 决定接受或修正 |
| clangd、pyright-langserver、typescript-language-server、gopls、rust-analyzer | P1（主语言相关时提前） | 原生 LSP 深化 | 按需探测、进程管理、诊断归一 | 跳转、查引用、决定改动 |
| Docker、Docker Compose | P2 | 内置插件 `container` | 固定动作、生效配置校验、健康等待、日志过滤、能力审批 | 起哪些服务、是否 exec / 清理 |
| GitHub Actions / GitLab CI / Jenkins / CircleCI / Travis CI | P2 | MCP / 只读适配 + skill | 列失败 run、取失败 job 日志、去噪、错误片段、留底 | 定位原因、本地复现、修复 |
| Terraform、OpenTofu、Ansible | P3 | 只读适配 + skill | `plan -json` 结构化为增/改/删/替换与风险标记、`--check --diff` | 解释变更、判断风险 |
| Prometheus、Fluent Bit + Loki/OpenSearch、Jaeger、OpenTelemetry、Datadog、New Relic | P3 | MCP 只读 + skill | 时间窗/条数上限、白名单、脱敏、留底 | 选目标与时间窗、归因 |
| SonarQube | P3（可选） | MCP / 只读 API | 增量 issue 拉取并归一为 `Diagnostic` | 判断是否处理 |
| Kubernetes | P3 | MCP / 只读适配 | `get`/`describe`/`logs`/`events`、白名单、去噪 | 定位异常、下钻对象 |
| Jira | P3 | MCP | 读写 schema、能力审批 | 读任务、决定状态流转 |
| Slack | P3 | 通知钩子 | 模板、脱敏、失败不阻断回合 | 决定通知内容与时机 |

---

## 附录 B：配置草案（示意，实施时以代码为准）

```toml
# 诊断与验证闭环
[toolchain]
enabled = true
auto_after_edit = true       # 批量编辑后防抖触发；只自动跑不执行项目代码、不访问网络的工具
debounce_ms = 300
per_turn_budget_seconds = 30 # 自动回检每回合时间预算
max_diagnostics = 50
timeout_seconds = 120
verify_background_after_seconds = 60   # 超过则自动转后台（保证结果回收）

# 声明式自定义适配器：argv 数组，不经 shell；format = json / sarif / regex
# [toolchain.adapters.internal_lint]
# enabled = true
# argv = ["internal-lint", "--json", "{files}"]
# format = "json"

# 工作区信任：ask / trusted / untrusted
[security]
workspace_trust = "ask"

# 容器插件（仅工作区有 compose 文件或配置指定时启用）
[plugins.container]
compose_file = "docker-compose.yml"
allowed_services = ["db", "redis"]
wait_healthy_seconds = 60
allow_build = false

# 可观测性 MCP 示例：白名单 + 只读工具（远程查询属 accesses_network，按 trust 配置审批）
[mcp_servers.prometheus]
url = "http://127.0.0.1:9090/mcp"
enabled_tools = ["query", "query_range", "list_metrics"]
trusted_tools = ["query", "query_range", "list_metrics"]
```
