# C++ E1 试点联合审计与修订实施计划（v0.42.0）

状态：v0.42.1 落地 PR A/B/C 首批；PR D/E 未实施、未启动付费评测。历史试点证据不重标。
代码审阅基准：v0.42.0 / b027d2e；文档基准 01d3502。继承 [E1 联合整改](1231-e1-pilot-review-PLAN.md) 与 [稳定内核、编排策略 RSI](../../designs/adaptive-orchestration-learning-rsi-CANDIDATE.md)。不另建调度器、评测系统或学习器。
证据来源：第二轮真实 C++ 试点导出的结算账本、策略观察结果和 execution_spans；不归档原始日志、会话 ID、用户模型路由、密钥、绝对路径、原文或源码快照。该轮未保留原始轨迹与最终 diff，故无法还原每个 verifier 的实际命令及程序剩余正确性。

## 1. 结论：先修量尺和验收合同，再优化策略

| 级别 | 编号 | 问题 | 裁决 |
| --- | --- | --- | --- |
| P0 | C-E1-A | 默认 AGENTS.md 初始化与任务文件白名单冲突 | 评测显式禁止自动初始化；绝不放松判题 |
| P0 | C-E1-B | 独立 verifier 提示词与真实检查回执契约冲突 | 评测专用严格验收策略，复用当前可信运行回执并在 engine 实际交付门禁执行 |
| P0 | C-E1-C | 评测正确性、策略合规性和诊断信息尚不够独立 | 持久化有限的结构化证据；旧运行不可续跑、不可重新标成通过 |
| P1 | C-E1-D | 多分支重复推理、返工、角色档位没有充分控制 | 保持 serial_admission；修正确性后另做角色档位与返工上限实验 |
| P2 | C-E1-E | 训练/RSI 待建立有效标签 | 失败样本进入回归；无效对照不进入训练与 ROI 裁决 |

第三方建议整体成立，有两个关键修正：当前 profiling.py **已包含 logical_stream**，不重复加类别；当前 status.py **已识别 cmake --build 与 ctest**，但“识别到验证命令”和“签发独立测试回执”是两层合同，build 本身不能冒充 test。剩余不确定性必须通过合成运行与新真实轨迹查清。

## 2. 实测证据与限度

同一模型、high 档、两题、两策略、每题每策略 3 次。12 次结算、已知估价 $0.253474、累计 6,000,349 Token。全部计价/用量覆盖；不是订阅账单。

| 指标 | single | swarm_verified（实际未合规） | 比值 |
| --- | ---: | ---: | ---: |
| 通过 | 2/6 | 2/6 | 相同 |
| P50 耗时 | 34.385 s | 193.12 s | 5.62× |
| 累计 Token | 1,357,128 | 4,643,221 | 3.42× |
| 已知估价 USD | 0.038798 | 0.214676 | 5.53× |
| 每成功尝试 USD | 0.019399 | 0.107338 | 5.53× |
| reasoning tokens | 4,416 | 64,238 | 14.55× |
| 分支创建 | 0 | 24（worker 11，verifier 13） | — |
| 真实检查回执 | 不适用 | 0 | — |
| 策略依从 | 6/6 | 0/6 | — |
| 单次缓存命中率区间 | 84.49–89.71% | 82.44–87.15% | — |
| 前缀断裂 | 0 | 0 | — |

- cpp-config-crlf：各 2/3 通过；cpp-multifile-log-aggregate 各 0/3。
- 全部 8 次失败的第一条判题错误为白名单外新增 AGENTS.md。确定的是工作区契约冲突，不意味着删掉这个文件就一定通过；后续隐藏检查结果未知。
- 现代分支的 branch_used=true、verifier 创建与目标匹配均已观测，父干检索及交付亦有记录；但 verified_check_receipts=0，missing_check_evidence 与 workers_without_verified_review 出现于全部 6 次。swarm_used 是遗留策略字段（observer v3 映射 legacy_swarm_used），不是现代分支是否出现的判断。不能靠把这个布尔值改 true 得到合规。
- 最慢的复杂题多分支尝试：339.75s，54 条 logical_stream 合计 324.990s（约 95.7% 墙钟），区间并集同为 324.990s；budget_wait 总和 0.405ms，逻辑流重叠倍数 1.0。对应单 Agent 仅 7 条请求。该样本的主要已观测耗时在串行模型请求，不是预算锁。全组实际思考倍数见表。
- 最慢样本 54 请求分布：主干 11、初始验证模块 worker 15、其三轮 verifier 5+4+3、聚合 worker 5 与 verifier 5、最后验证 worker 3 与 verifier 3。说明拆分与验收重试确实带来额外调用，不能凭分支数量宣称并行；也不能把当前逻辑流测量冒充真实网络 TTFT/物理关键路径。
- 免费预检 36 项已完成，模拟两套各 60 次完成。模拟 ledger 的 cost 是合成估价，不是付费消耗。预检验证的是夹具和判题，未自动覆盖实际运行提示词与角色策略，这正是本次新鲜失败能补足的回归。

## 3. PR A：评测工作区纯净性（C-E1-A）

### 实施

1. 在现有 project_context.agents_md_bootstrap_note 增加显式是否允许自动生成的策略，默认保持生产行为；只在受控评测启动入口禁用。建议现有装配沿用内部只读启动选项，例如 XSGENT_DISABLE_AGENTS_MD_BOOTSTRAP=1，严格解析布尔、默认 false。
2. evals/run.py 与 evals/paired_benchmark.py 统一由共用 runner 构造子进程环境；在复制凭据/配置并完成冻结环境后覆盖该选项，不修改 os.environ 全局。真实、源码、安装 wheel/Web 评测都走同一路。变量是宿主控制面配置，不能由模型工具动态改变当前策略；不要因此新增可被模型访问的环境凭据。
3. prompt_assembly._project_note 的本地 bootstrap 路径受该选项控制；仍正常读取已有 AGENTS.md/XSGENT.md、系统及用户指令。评测 prompt 明示遵守题目允许的文件范围；不创建额外规则文件。远端评测若未支持同等语义则拒绝启用而非假称隔离；正常远端规则不变。
4. 将有效 bootstrap 策略写入 experiment fingerprint 与 job/export，版本随实现换代，禁止旧 checkpoint 接新语义。
5. 不预造 AGENTS.md 到 fixture、不给 check_allowed_changes 添加通用忽略项、不在判题前清理模型违规创建文件。所有任务的 hidden checker 与保护文件维持原合同。

### 免费验收

- test_project_context.py：默认缺档仍提示；评测禁用时无提示；已有规则仍注入；弱值/非法值不会误禁或绕过规则；连续回合、恢复、分支及两个不同评测并行互不污染。
- test_evals.py/test_web_evaluation.py/test_evaluation_wheel_identity.py：两 CLI 路径、受管安装轮、Web 启动与导出均传递同样的冻结选项；用户设置无法覆盖强制评测选项。
- 新增 loopback fake model 捕获**实际序列化系统提示**，确认无 AGENTS.md first；假模型执行允许的 C++ 修复后过判题。反例故意新增 AGENTS.md，checker 仍失败，证明没有放松白名单。
- 不能只测试 prepare_workspace/strict preflight，因为它从未进入真实模型请求构建路径。

## 4. PR B：真正的独立验收与可信回执（C-E1-B）

### 4.1 源码冲突与策略装配

paired_benchmark.STRATEGIES["swarm_verified"] 本已要求指定实际只读验收命令、自动独立 verifier、检索通过的 worker 结果，然而 branch/engine.py 的 verifier prompt 默认要求不要重复已报告的全量检查。loop.py 签发的回执只接受本 run、当前真实 revision、实际完成的独立测试，observer 又必须看到 reran_checks=true 及有效回执。生产节省 Token 原则不应覆盖明确的严格实验合同。

在现有不可变 BranchReviewPolicy 中加入 require_verifier_checks（默认 false），由受控评测策略沿 Agent 的 runtime config → _ensure_branch_engine → BranchReviewPolicy 注入；不要新增平行 Runner 或第二个 Engine。仅 swarm_verified 强制 true；single 等不启用。在冻结实验配置与策略身份中记录该字段及有效角色配置。restore/resume 必须检查一致，防止恢复后偷偷降级。

- 默认生产 verifier 保持 diff/验收/事实优先、避免重复全量检查；明确要求真实检查时，优先执行一条针对目标的可证伪、可见的测试。不需要全仓 pytest/ruff 重跑，不需要模型自行编写新的判题脚本。
- strict verifier prompt 明确必须亲自执行真实检查、读取退出码与回执、再调用 branch_review；不得只看 worker 摘要或伪造 reran_checks。不能获得测试证据则拒绝通过并输出具体原因，而非机械地反馈让 worker 重新实现。
- 在 submit_run_review 与完成验收的确定性门禁校验策略，而非只靠 prompt 或事后 observer：strict approve 必须有同 reviewer/current run/target workspace/current revision 的真实通过回执，未解决失败不得放行；不满足时返回可诊断不合规结果，不能写 approved。取消、超时、过期版本、工作区漂移等按当前结算原则处理。
- 先只支持 isolation=none 的共享工作区独立验收。跨 worktree 真实证据归属另行实现、不跨树借回执；不扩大权限，不跳过人工审批/沙箱/预算门禁。对同一共享工作区写者保持原有安全串行约束。

### 4.2 C++：识别、实际运行和签发必须分开

| 命令/状态 | 可作为验证诊断 | 独立 test receipt |
| --- | --- | --- |
| cmake -S . -B build | 配置 | 否 |
| cmake --build build | 现有分类 L2 构建；真实退出码 | 否；不能证明测试执行 |
| ctest --test-dir build --output-on-failure --no-tests=error | 现有分类 L4；独立测试候选 | 是，前提真实执行至少一项且版本一致 |
| ctest --help/-N/--show-only/空集/不运行测试的参数 | 仅查询 | 否 |
| ./build/指定测试二进制（Windows .exe） | 仅受信任务/项目显式声明后 | 可选后续；不能按任意二进制 exit=0 自动签发 |
| 复合命令、管道、echo、掩盖失败、后台/取消/超时 | 诊断 | 否；拆成独立命令 |

现有 status.is_verify_command 已支持 cmake --build、ctest；review_facts.is_independent_test_command 目前以 L3/L4 及少量黑名单过滤。优先收紧该函数并复用既有 report 归约，识别 CTest 查询/空集/跳过语义（固定 CMake 版本或探测 no-tests=error 能力，不支持则拒绝签发或使用可靠运行计数）。不要用可伪造的文本、命令名字或模型自报单独签发。有需要再支持明确 argv、受信 test manifest 引用的二进制，不允许运行 hidden judge 或把真实测试脚本暴露给模型。

### 4.3 回执生命周期

- 在执行前用 review_facts.verification_revision 捕获完整可观测 Git revision/content digest，执行后复验；现有 loop.py 已有前后摘要、branch_run_id/report_id/status 链路，扩充需要的最小诊断字段，避免新增重复账本。
- 构建/测试产物写入约定可忽略构建目录；不能简单忽略实际源码、测试代码或判题文件的变化。固定受保护基线，任何源码/测试修改均使旧回执失效；只允许受信公开检查任务产生回执。
- 保留同版本失败、不可用、无法归因的真实检查。拒绝用 lint/build 或无关通过覆盖失败；区分验证执行失败（真实红灯）、证据生成失败（基础设施问题）、检查不适用（合同问题）、权限/取消（中断）。拒绝编造检查命令、退回理由和修复任务。
- 避免以 ACTIVE_SPEND_BUDGET 是否存在来推断 strict 合同；现有回执代码受其约束，评测需显式检查能力与预算对象已启用。无可计量/无版本证据则 strict fail-closed，普通模式维持兼容。
- 明确同 run 的测试命令实际执行证据，校验退出状态、非后台、非截断、未掩盖错误、可观察版本，避免跨 run、跨目标、跨 revision、跨 workspace 重放。不得为得到依从率把 verification_ok/verified_review 当作手工布尔开关。

### 免费验收矩阵

扩展 tests/test_e1_observer_verifier_closure.py/test_status.py 与现有 BranchEngine review tests：

1. 默认 verifier prompt 保持不重复全量测试；strict 模式要求独立检查。
2. 真正 C++ 夹具：构建 + CTest 通过，真实回执被 engine 消费，父干在验收后检索且最终交付同 revision，observer strategy_adhered=true。
3. CTest 红灯后 build 绿灯仍拒绝；无测试、只列测试、帮助、合成输出、命令组合/掩盖退出码、timeout/cancel、截断和后台均无有效通过回执。
4. 错误 reviewer/run/目标、不同 worktree、源码执行中变动、测试后源码再改、复用过期回执均拒绝；失败后新版本真实测试可重新验收。
5. verifier 仅口头宣称通过或 reran_checks=true 无回执，engine 禁放行；拒绝环节不会把缺证据误判成 worker 代码一定有错。
6. 装好真实受管 wheel 后使用本地 loopback provider，按公开 CMake/CTest 契约跑完整生命周期，与源代码 CLI、Web 同语义。用实际运行命令而非模拟 telemetry 常量证明回执。
7. 既有 observer 合规测试保持，单 Agent 与现代普通 branch 不得误报为 legacy swarm 或 strict verified。

## 5. PR C：证据口径、可重复与隐私（C-E1-C）

- 判题状态 (task_passed)、进程结算 (execution_ok)、策略合规 (strategy_adhered)、证据可用性 (quality/coverage)、测试失败原因分别显示。现有 passed 不重新定义或篡改历史；本次对照 12 次留作版本化基线，记录「受提示词污染/策略不合规，不用于策略效果推断」。继续保留意向策略全样本与合规子集，后者样本不足须 unknown。
- 复用已有 ledger 的结构化 observer 字段，增加小而明确的 reason（如 bootstrap_conflict、test_not_run、test_query_only、no_test_executed、revision_changed、receipt_unavailable）；不得将输出原文/命令凭据或内部路径写入公共证据。未知原因不猜成命令识别失败。汇总 verifier 创建数、检查尝试数、完成数、有效回执数、验收后交付。
- 判题器有额外文件时仍 fail；可以在保护检查失败之后以隔离只读诊断（不改分数）记录后续检查是否执行，默认 unknown。不要删除违规文件后冒充原始运行。
- 在临时会话销毁前提取最少必要 evidence：去标识化角色/请求序号、时间区间、检查类别、真实状态、同版本布尔事实、回执缺失原因。若将来需原始轨迹，只提供用户显式选用的本地私有留档；默认不保留正文。用现有脱敏/禁止泄露 canary 防止 URL、路径、真实 ID、密钥进入分享包。
- profiling.SPAN_CATEGORIES 已含 logical_stream；补 tests/test_e1_profiling_and_evidence.py 证明其不会被归为 other。按区间并集与覆盖率而非累加重叠计算墙钟；sum/union 是重叠度近似，不等于并行加速，更不等于物理关键路径。缺 TTFT/attempt 数据标 unknown。
- 两个新回归 fixture 使用人工合成的 AGENTS.md、C++ 命令与匿名 verifier 事件，不提交此次 ZIP。将根因分别登记到已有 RSI/故障→to-eval 流程，不增加第二套 RSI；修复前可复现、修复后必过、原安全/判题负例继续失败。

## 6. PR D：独立的编排策略优化实验（C-E1-D）

**本 PR 先设计，不并入 A/B 的真实复测配置。** 当前 serial_admission 保障费用准入和结算；最慢样本只记录不到 1ms 等待，放松锁没有该样本的证据支持。不重写调度器，不修改安全边界。

复用 BranchSpec/BranchSnapshot.reasoning_effort（当前 child model pool 已接收此字段）与 BranchEngineLimits.max_review_rounds、现有 review convergence 机制：
- 基线固定主干、worker、verifier 都 high，保留任务、模型路由、价格、温度、权限、任务超时及对照顺序。先跑通过 A/B/C 的 E1-R1 正确性试点。
- R2 再创建新策略版本，推荐主干 high、worker medium、verifier medium；不是无条件强制 low。确认 provider 真的接受且日志标出 requested/resolved/applied，不能只记录请求参数。unsupported 时透明回退或判定实验不可比，禁止把降档没生效的样本宣称优化。
- R3 独立尝试每 worker 最多 2 轮严格验收（先验阈值非普适），已完备的旧 review_rounds/limit 复用。证据不可用优先反馈父干解决基础设施问题；同因重复且无有效进展升级/停止，不无止境 clone/retry，也不能跳过未通过验收。
- 首轮不同时改档位和退回上限，避免因果混淆。后续有足够样本才比较 direct 与按任务特征分支策略、同模型不同档及跨模型路由；简单题优先 direct，复杂题独立子任务才有委派候选价值。
- 额外记录：角色请求数、实际档位、每次回执耗时、真实通过/失败、审核往返次数、汇总 Token/费用/延迟、每成功任务估价、cache hit 与 prefix breaks。主要指标以正确率/安全合规先行，成本延迟其次；与零有效产出样本区分。不能用减少验收次数换取虚假成功率。

## 7. PR 切片与验收硬门槛

| 批次 | 实际产出 | 合并门禁 |
| --- | --- | --- |
| A | 评测 bootstrap 隔离、指纹 | 真正序列化提示 + checker 负例 |
| B | strict review policy、C++ 实证回执 | 真实本地 CTest 正/反例与 engine/observer 同结论 |
| C | 诊断 evidence 与隐私、样本 | 合成回放、已安装版验收、零敏感 canary |
| D | role effort/返工上限候选 | 冻结新策略、声明非目标；先不进入生产默认 |
| E | 新 E1-R 试点及续跑裁决 | 用户批准费用；不自动续跑 |

免费测试（以下为源码现有入口；新增用例和全部命令需实施时实际运行）：

    uv run ruff check .
    uv run pyright
    uv run pytest -q tests/test_project_context.py tests/test_evals.py tests/test_web_evaluation.py tests/test_evaluation_wheel_identity.py tests/test_e1_observer_verifier_closure.py tests/test_e1_profiling_and_evidence.py
    uv run python evals/run.py --strict-dry-run
    uv run python evals/paired_benchmark.py --tag cpp-engineering --fake --repeat 2

另执行严格预检 36/36（使用 run.py --strict-dry-run 或 Web 免费严格入口）、C++ 编译及隐藏合同、所有策略 288 次模拟结算、loopback 安装 wheel 模式、现有浏览器/Web RPC、Linux/Windows CI 全绿。模拟/预检/loopback 的 $0 外部模型消耗单列；不得把合成估价显示成真实支出。环境缺少依赖时诚实 skip/unknown，不能当成真实跨平台验证。

## 8. 付费复测顺序与停机规则

- R1：全新实验指纹、先冻结现有两题 C++ 版本（cpp-config-crlf 与 cpp-multifile-log-aggregate），两策略各三遍共 12 次，保持 all-high 以隔离合同修复。仅在免费真实链路门禁全部通过后启动。用户需主动确认预算（例如单次上限 $0.50、试点累计上限 $6 与 12M Token，实际以确认的冻结费率/上限为准；这不是预估花费）。坚持原串行准入、计费核验及停止规则。
- 门禁：无由宿主默认提示导致的 AGENTS.md 污染；所有结算身份、计价与用量覆盖；swarm_verified 每次确实按严格合同执行并有可核对回执（最终依从率不足则保留全部失败，先查原因）。任务不要求 12/12 都过；不能把确实能力不足的题当基础设施 bug。任何安全/回执伪阳性、未知计费或证据缺失立即暂停，不继续 48 次。
- 每次结果发布原始分数、原因及有效覆盖。小样本只用于发现问题和估计幅度。即便六对全过也不证明普遍多 Agent 优势；报告配对差异、置信区间及原始样本量，模型/策略效果以重复独立数据判断。
- R2/R3：分别改角色推理档、返工上限，每次独立指纹、预算与确认；只有质量和安全不退化且实际成本/延迟有可重复收益，才考虑候选进入 0048/策略 RSI，并在未见任务族上验证。剩余 48 次不得继承旧 checkpoint；新基线的续跑也不得自动启动。
- 合并后按现有版本规则提升代码版本（文档本身不需要涨运行版本），同步 current-status、既有 E1 联合计划和评测 README，先验证源码/wheel 身份与 CI，再考虑正式 Release。不把 master push 等同于发布。

## 9. 非目标和最终裁决

不做预算并发解锁，不为了通过率容许额外 AGENTS.md，不让 LLM 自己定义奖励或改变隐藏判题，不盲目承认任意可执行文件为测试，不强制日常 verifier 每次全量测试，不新增学习器、重复状态机、常驻遥测工具或全量原始日志上传。

这次首要任务是研究仪器校准。真正要训练的是模型条件化的用户态编排权重/策略，而非稳定内核；错误的成功标签、失败的独立验收和虚假的成本归因会把策略优化推向反方向。稳定内核只提供真实事实、权限、预算、取消、验证和结算机制。

## 10. 本轮合入补充修订

- 非 strict 策略显式传 0，避免用户冻结配置意外开启验收。策略指纹升级 v4；新字段加入严格比对。
- CTest 不仅排除零测试文字，还必须观测非零实际测试汇总；未观测到汇总不签发通过。验收提交后再次检查最终版本；恢复未完整结算的验收必须重新取证。
- 缺回执只能认定证据不可用，不自动归因为测试未跑或版本变化；旧 passed 不推断成 task_passed。
- 新增本地真实 C++ CMake 构建、CTest 通过/查询/空测试三种运行回执测试。仍不开放任意测试二进制、跨 worktree 验收或自动运行付费模型。
