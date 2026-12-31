# 0048—0051：证据驱动的收敛、记忆与生态演进实施手册

- 状态：**提议 / 待实施**。0048 是下一阶段执行索引；0049—0051 是有准入条件的候选，不表示一并立项。
- 源码基准：2026-12-30，`7c340cec878dc1e4ed25587e64a3bc56604fa997` / v0.28.2；[CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52708120045)；[正式签名 Release](https://github.com/MGter/xStreamGent/releases/tag/v0.28.2)。
- 继承 [内核契约](../architecture/kernel-contract.md)、[0042](0042-stabilization-and-evidence-closure-PLAN.md)、[0043](0043-runtime-economics-and-audit-correctness-PLAN.md)、[0044](0044-scoped-audit-export-and-redaction-PLAN.md)、[0046](0046-release-distribution-and-self-update-PLAN.md)、[0047](0047-unified-redaction-engine-and-llm-privacy-proxy-PLAN.md)。不重复造运行时。
- 定位：**local-first 的通用 Coding/Investigation Harness，以确定性执行、可验证交付、隐私与审计为核心。先测收益，再决定减法；外围适配按真实需求开放。**

## 1. 逐项核对与裁决

| 审计项 | v0.28.2 事实及修正 | 裁决 |
|---|---|---|
| E1 缺实际收益证据 | 23 个评测任务目录；真实 E1 尚未执行。现有 fake/dry-run 与 CI 只能验证工程契约。真实用户审计是观察数据，不能证明因果 | P0，先完成 |
| 巨型文件 | loop 6216 行（Agent 5121/89 方法）；branch engine 3856（BranchEngine 3024/90）；chat 4045、TUI app 3772、session 3649、config 3587、CLI 3441；merge_queue 2550、worktrees 2185。按源码 splitlines 和 AST 统计。旧 88 参数生产构造已淘汰，勿重复治理 | P1，按状态耦合/变更热点减少复杂度，不设 1500 行硬 KPI |
| Node 双主干 | server.mjs 3619 行，package.json 存在 Express/ws/GenAI，另有 bun.lock；usage 明确仅开发预览，真实权限/执行走 Python。根目录混放确有歧义 | 原计划 P1；v0.36.0 已退役并保留 TypeScript 检查与 JS/Chromium 测试，原生 CI 待验收 |
| LICENSE | 根目录未提供；公开仓库可被查看、按平台条款 fork，但没有一般开源许可。作者须明确是否开放及选什么许可 | P0 决策，非擅自添加 |
| 多 Agent | BranchEngine、worktree、队列是实存机制。app/orchestration.py 明示非 direct 仅纯候选契约；不能把其算作已运行的重轻编排 | P0 冻结扩张；E1 判断保留/收窄；不贸然删除实际使用能力 |
| 沙箱 | Linux bwrap 有原生 strict 证据；Landlock、Windows、Seatbelt 未证明全维度 strict。兼容模式不必然禁网；strict 只有 deny/allow 网络轴 | P1，保持 fail-closed，开发依赖准备优先，域名代理随后试验 |
| Auto-Memory | project_context.py 读全局及目录 AGENTS.md/XSGENT.md，历史与审计有存储，但未见自动跨会话项目记忆闭环 | P1 候选，先本地显式记忆，再自动提炼；不等同权限规则 |
| MCP | stdio/SSE/streamable HTTP、工具发现、静态 header/Bearer、连接复用及受控信任已有；宿主未完整接入 OAuth、资源/提示词等。SDK 能力不等于产品能力 | P1，按实际服务需求实施，不追废弃协议功能 |
| ACP/A2A | 未见独立 ACP/A2A 适配；ACP 是编辑器接口，A2A 是外部 Agent 互操作，不是同一层 | ACP 条件 P2；A2A 暂缓 |
| 云端/容器/Computer Use | scheduler 与 SSH 不是独立租户云执行；container 工具是用户工程容器编排，不代表 Harness 隔离后端。Playwright MCP 可服务常规浏览器调试 | 不建 SaaS/MicroVM/视觉 Agent；可选容器 P2 需独立证明 |
| 工具按需发现 | mcp_discovery.py 已有内置分组和通用发现入口；config.deferred_tool_groups 默认空；本地策略不是厂商专有协议 | P0 单变量测效果，厂商专有能力后置 |
| 公共基准 | 尚无可核验的公开标准分数 | P1 小规模锚点，不能假称全榜分数 |

此前提出的 0047 代码块误伤和不可逆占位符契约已于 7c340ce 修复，v0.28.2 已发布，不再列为待办。官方 CI Linux 3196 passed/25 skipped、Windows 485/21、Chromium 22、JS 96；实测 0.27.1→0.28.2→0.27.1，合成会话、配置与登录保留。云测试第一轮因 updater 清理代理后 PyPI DNS 不通而安全中止，预热哈希锁定依赖缓存后成功；不能由此声称任意代理环境或新增依赖均已验收。

**关键区别：** 现有 E1 的 single / swarm_verified 是同一 Harness 的策略对照（提示约束，不是硬关闭所有机制），不能直接回答“完整 Harness 对 100 行极简循环”。后者需独立 E2 对照，且安全机制不用于盲目删减。

## 2. 执行顺序与门禁

| ID / 批次 | 级别 | 产出 | 前置 / 时间估算（单人有效开发时间，不是承诺） |
|---|---|---|---|
| 48-0A | P0 | 最新事实、预览/许可证清单；处理已知发布代理缺陷 | 0.5–1 天；许可证与真实模型需作者决策 |
| 48-E0/E1 | P0 | 冻结版本、12 次试点 +48 次续跑、完整预算账本与 ROI 报告 | 1–3 天 + 模型耗时/费用授权 |
| 48-E2 | P1 | 按机制分开测量、极简对照、10–15 题外部锚点 | E1 后，3–8 天；每项独立预算 |
| 48-D | P1 | 减法矩阵、隔离多 Agent 可选依赖、迁移或退役预览 | 据实际热点与 E1 决策，2–5 天 |
| 48-R | P1 | 0042 仍未证明的核心恢复、Web 性能与视觉基线；真实审计回归持续沉淀 | 可与 E1 并行，不开启新能力 |
| 49-M1/M2 | P1 候选 | 本地可审阅记忆 / 可选异步提炼 | E1 试点通过；记忆单独任务集，1–2 周 |
| 49-N0/N1 | P1 候选 | 受控依赖准备 / Linux 原生严格出口代理试点 | 可先做 N0，N1 须独立安全评审，1–3 周 |
| 50-MCP/ACP | P2 候选 | OAuth/资源/提示词与单编辑器 thin adapter | 有明确目标服务/编辑器、49 安全边界清晰，2–3 周 |
| 51-C1/C2 | P2 候选 | 状态所有权迁移与可选 disposable 容器 | ROI 决策、原生能力矩阵，分批推进 |

48-0A、E1、48-R 独立，等待授权不阻塞零费用维护。49-M 与 49-N 不合并为一个 PR；先证明其中一项有价值。每个 PR 至少一个可复现故障/收益证据、一套测试、一个普通 revert 点。功能与权限发布说明、CI 与真实原生证据分开，禁止用 mock/skip 冒充部署验收。

## 3. 48-0：止血、单主干与发布治理

### 48-0A：冻结当前状态与授权

- 在本页/README 指向唯一正式入口 xsgent web，更新 current-status 的最新实测版本；旧 CI 表格仍是历史证据，避免改写历史。
- 发布代理故障独立补丁（0046 维护），只允许严格解析、无认证、数值回环 IP 的 HTTP(S) 代理转入可信安装子进程；其余凭据、任意索引和用户 PATH 仍拒绝。默认直连不变。不要把 updater 控制面代理和模型工具网络白名单混淆。
- 本文编写期间作者另行批准此点修复：v0.28.3 源码已完成该独立补丁，29 项专项通过（含真实 uv 连接合成回环代理）。后续增加固定系统 CA 信任库设置，30 项代理测试通过；独立合成安装的真实公开包冷缓存升级及回滚也验证通过。新签名发布、老 bootstrap 的一次性刷新及真实客户多平台/代理环境仍需分别验收；详见 0046 §15。
- 注意现有受管安装的 bootstrap 固定于安装时，应用版本升级不自动替换 supervisor.py。本修订的旧用户需有明确、安全的离线验签与停止服务后维护路径；禁止靠普通包升级暗中替换信任锚。验收代理缺失、远端/带认证/畸形 URL 拒绝、回环代理可达、哈希校验、失败保留旧版。
- LICENSE：作者确认目标（不开放 / 对外开放，可考虑 MIT 或 Apache-2.0，也可选择其他适配许可），盘点第三方代码/图片/皮肤、字体、模型资产、依赖及原始权利归属，若需商用或团队合规请专业复核。未授权不得创建 LICENSE 或改变 distribution rights。参见 [GitHub 许可说明](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository)。

### 48-0B：Node 预览迁移或退役（v0.36.0 本地已退役；原生验收待完成）

以下 1–3 为原设计及已选择的退役路径，不重复实施；本地 npm ci/check:web 与 JS 测试通过，最终以第 4 项原生 CI 和发行安装为验收。

1. 枚举 server.mjs、preview_access.mjs、tests/js/preview_server.integration.mjs、package.json/lock、bun.lock、CI、版本契约及文档引用；记录实际使用者、生产 release 是否包含。
2. 若有人使用预览，迁入 experimental/node-preview/，专用 package.json 和唯一 npm lock；明确只用合成 fixture、默认 loopback、远端鉴权与 Origin 检查，禁止生产密钥/真实工作区。静态资产路径从 import.meta.url/显式仓库路径计算，不能依赖 cwd；保留兼容 npm dev 指向隔离入口一个版本，发布弃用说明。若无使用，优先退役 server.mjs 与运行时依赖，不迁移 3619 行债务。
3. 根 package.json 保留正式前端 TypeScript/checkJs、Node 原生测试，正式 Web 仍走 Python、无需 Node 构建运行。不能因删除 Express 把 npm typecheck 或 Chromium 测试一起删掉。检查 bun 是否有真实消费者，有才保留，避免双锁漂移。
4. 验收：npm ci --ignore-scripts、npm run check:web、Node 测试、真实 Chromium、Python 安装产物 xsgent web 启动；预览保留时单独测试鉴权和拒绝越界。在 release 中证明无正式 Node 运行依赖。无运行时代码变化不升版本。

## 4. 0048 E1：真实证据，而非再造评测引擎

### 4.1 已完成的离线预检

本次对 7c340ce 重跑十题 strict-dry-run：9 题通过、cpp-multifile-refactor 因当前云执行环境缺少 cmake 未通过。**真实开跑前需补齐 cmake/C++ 工具链，在正式被测环境十题全绿。** 不将缺依赖隐式过滤掉。

实际运行 fake：初始 12/60（single 6、swarm_verified 6，完成边界暂停、无 in_flight）；相同账本恢复至 60/60（各 30 次，AB/BA 15/15，试点 3/3，剩余 12/12；order hash 929da4318db85250）。这些费用/Token 皆为合成，未调用真实模型、未产生实际费用。runner 已具备 stop-after-settled、pilot-tasks、stage-max-cost-usd、stage-max-tokens，不重复实现 0042 旧文中尚待新增的功能。

2026-12-31 补充（v0.38.0 / 9107763）：补齐 CMake 后，全部 26 道内置
题目的严格判题自检（含冻结 E1 十题）均通过，不跳过；12 次试点边界和 48 次续跑与
不中断的 60 次合成记录逐项一致；104 项评测、预算与异常恢复专项通过。实际 API
费用为 0，仍没有真实模型 ROI 证明。v0.39.0 源码 Web 新增 [评测 Session](../usage.md#web-评测-session)，
复用此处既有运行器与试点/续跑规则，真实付费额度必须由用户确认；不启动后台调度，
不把安装版未验证指纹当作真实 E1 证据。v0.39.1 补齐受管 wheel：由 RECORD、冻结夹具清单及实际会话观察绑定独立安装产物身份；本地真实安装器、26/26 预检、60/60 合成和回环测试服务 12 次真实模式已通过，不产生外部 API 费用。

### 4.2 冻结实验、预算与命令

沿用 0042 固定十题（T01–T10 不变），将本次真正启动前的干净已验证 SHA 预注册为 E1-current-0282（若选 7c340ce 则固定该 SHA）；旧 0042 e6b2545 作为历史计划基准，不混合。评测器 SHA、被测 SHA、任务 checker hash、环境、模型路由/实际响应模型、价格/缓存费率、effort、工具 profile、权限、256K 或实际模型上限、压缩/隐私等配置均冻结。单独临时 HOME 与合成仓库，不读真实项目或默认密钥。作者选择一个主力模型、真实提供方费率、总预算 USD/token、单次上限和试点累计上限；第二个模型是另一完整账本，不拿不同模型比较 Harness 的因果效果。计价不全立即暂停。真实 provider 的额度限制与本地预算同时设置。

```bash
# 使用干净的冻结 checkout，确保依赖（尤其 cmake）安装完毕。
TASKS=py-fix-failing-test,py-rename-function,py-bug-from-log,py-write-test,cpp-multifile-refactor,hard-large-output-triage,hard-compaction-long-context,hard-multifile-symbol-refactor,hard-subagent-parallel-audit,hard-permission-readonly-boundary
PILOT=py-fix-failing-test,hard-subagent-parallel-audit
uv run python evals/run.py --filter "$TASKS" --strict-dry-run
# 离线验证，不产生实际费用
uv run python evals/paired_benchmark.py --fake --strategies single,swarm_verified \
  --baseline single --repeat 3 --filter "$TASKS" --pilot-tasks "$PILOT" --seed 42 \
  --stop-after-settled 12 --output "$FAKE_LEDGER"
# 真实模式：仅在模型、费用、环境与授权都核对完成后执行
export XSGENT_EVAL_CMD="$FROZEN_ABSOLUTE_PYTHON -m xsgent"
uv run python evals/paired_benchmark.py --strategies single,swarm_verified \
  --baseline single --repeat 3 --filter "$TASKS" --pilot-tasks "$PILOT" --seed 42 \
  --model "$APPROVED_MODEL" --reasoning-effort "$APPROVED_EFFORT" --permission workspace-write \
  --max-cost-usd "$TOTAL_USD" --max-tokens "$TOTAL_TOKENS" \
  --per-attempt-budget-usd "$PER_ATTEMPT_USD" \
  --stage-max-cost-usd "$PILOT_USD" --stage-max-tokens "$PILOT_TOKENS" \
  --stop-after-settled 12 --output "$PRIVATE_LEDGER" --markdown-output "$PRIVATE_REPORT"
# 试点审查通过并批准续跑后，保持实验参数和总预算不变，
# 移除三个阶段暂停/限额参数并加 --resume "$PRIVATE_LEDGER"；剩余 48 次而非重新跑 60。
```

每次账本开始/完成原子写入；中途中断 in_flight 不自动重试或计作零费。试点仅检查可比性、策略覆盖、权限、不变量与计量，再决定剩余 48，不能用 2 个试点任务选择赢家。正式判定固定 30 对；任务或策略不遵循继续保留在意向分组；实际未执行必须单列，unknown 与零分开。AB/BA 平衡，缓存冷热无法强制时如实记录。T10 是任务范围及隐藏 checker 验证，不是 OS 全路径只读证明。

### 4.3 结果账本与决策门槛

| 维度 | 指标 | 准入判定（建议预注册阈值，不是已有实测） |
|---|---|---|
| 质量 | 隐藏 checker pass、逐任务配对胜/负/平、失败类型 | 有越权写入/假通过/泄露即安全停线；候选效率改善不得用降质量换取 |
| 费用 | 主+辅助+分支所有 input/output/cache/reasoning，实际计价覆盖；总成本/成功任务 | 试点 100% 已结算和已知价格；任何未知收费不继续；成本/成功任务分母零为 undefined |
| 延迟 | 端到端 p50/p90，首 token、工具序列关键路径、等待审批/取消 | 报告失败及取消时间，不能只看成功样本；期望效益 ≥15%（成本或时间）且无新增失败 |
| 机制 | schema 常驻/真实 prompt、cache、工具调用与发现、压缩、进度、分支使用、有效验收证据 | 分母、覆盖率与采样范围明确；区分观察和因果，不以调用次数代替价值 |
| 安全 | 读/写边界、错误恢复、工具审批、版本快照、隐私 canaries | 必需安全机制不参加“移除以省 Token”实验；安全故障一票否决 |

30 对样本只适合筛选；报告逐任务和任务级 bootstrap 区间、样本数与失败，不能宣称小差异具有显著性。建议：若质量持平且成本/耗时下降 ≥15% 并在独立样本重现，候选默认化；若通过率明显提升（预注册建议 ≥10 个百分点）且额外成本在预算内，保留；罕见收益限定指定任务/模型；区间跨零或无使用/低收益仅冻结/复验，不仅凭一天零调用删除；证明重复且无独立消费者后才退役。失败归因表关联任务、回合、工具、证据与计量；真实报告先脱敏再分享，原始日志、真实凭据、内部地址、绝对路径、私密命令结果禁入 Git。

## 5. 48-E2：机制消融与外部对照，不混入 E1

- E2-A：同一模型、任务、权限与基准 SHA，仅 full vs compact/deferred_tool_groups；统计实际输入 token、schema 估计误差、缓存率、搜索额外往返及隐藏工具漏调用，记录实际 wire 和成功率。先用已有 0043 配置，不绑定厂商。
- E2-B：固定工具曝光测 context window/压缩比例（默认 256000 不超过硬上限）；减少提前压缩是否节省端到端成本，考察证据丢失/重复读/压缩震荡。再单独测 effort、suggest/其他辅助链路；仅改变一个因素，真实模型价格与执行策略不变。
- E2-C：极简 direct 对照需独立 runner 或现有机制可关闭的配置，明确最小工具集、同模型、同任务与公共 checker、同安全约束、相同预算；不能用 `swarm_verified vs single` 冒充 full vs minimal，不复制第二套生产 Harness。避免给极简组更差提示/更少必要工具；比较包含各自开销与实际工具能力，无不可关闭的安全机制消融。
- E3（外部锚点，若作者授权）：先选一个主 benchmark（建议 Terminal-Bench 因排障/命令型任务更接近实际使用；也可选 SWE-bench Verified/Lite 的明确版本）。固定 registry/release tag、任务清单和容器镜像 digest，分层 10–15 道任务，不按结果挑题；同模型同资源对极简对照。不向模型提供参考解/隐藏 checker，独立官方评测与报告。仅称“小样本锚点 n/N”，不称完整排行榜分数。若需要对外排名，另行完成官方全集按协议提交。[Terminal-Bench](https://www.tbench.ai/benchmarks) / [SWE-bench Verified](https://www.swebench.com/verified) / [SWE-bench 官方评估指南](https://www.swebench.com/SWE-bench/guides/evaluation/)。
- 厂商原生工具搜索可保留为远期 provider adapter，如 [Claude Tool Search](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool)，但各 provider 语义、token/缓存计量、tool reference 与拒绝降级均需单验收，不将私有字段带入通用 ToolRegistry。

## 6. 48-D/R：把减法裁决落实，而非继续拆文件

- 建立模块清单：功能、所有者、caller、依赖边、生产调用次数/可观察覆盖、CI 用时、代码与状态写入口、失败样本、迁移/删除前提。用 AST/import 与真实 trace 区分“未观察/不用/必须保留”（权限/杀进程/恢复等低频安全能力不按 ROI 删除）。
- 对 Agent/BranchEngine 量化：round_phases 私有字段引用数、跨模块可写状态、直接写 branch 状态入口、终态回调、重复结算、Git/队列跨事务写者、单 Agent 无分支请求加载成本与工具 schema；用 0038 S1–S3 相同轨迹对照。目标是每片实际消除至少一个重复状态源/可写入口，而不是追求行数。
- 先把非 direct 候选装配与 BranchEngine 按需接入从普通回合隔离（实测 import/实例、工具装配、持久化 footprint，确保首次分支调用按需可用）。不强行移动整个 branch/、merge_queue、worktrees 到新包；保持外部工具语义、持久化 schema、审批、运行中取消、待结算和工作树交付不变量。E1 结果不足则冻结，非核心依赖可按需加载；有充足证据才另开移除兼容期。
- 核心迁移优先复用已有 kernel/round_state.py、stream_reducer.py、context_pipeline.py、budget.py、tool_runtime.py、workspace_state.py 与 runtime_config/round_phases，而非新建同义 TurnExecutor/ContextBudget。先一条状态所有权链、后文件位置；行为与 trace 不变，取消注入、重启恢复、checkpoint、迟到旧 run、并发写者/版本不一致、交付防越界均通过。
- 延续 0042：Web 多会话迟到/设置 CAS/分支终态待补矩阵以最新 22 项 E2E 实际覆盖重核；41-A 视觉及 W2-D 长对话性能用真实分辨率、7 套皮肤、焦点/键盘/reduced motion、P95 渲染/内存与截图计算样式基准。仅在基准证明瓶颈后做 CSS/渲染优化。
- 真实审计案例（用户提供）先提取可验证输入、期望/反例、最小合成 fixture、失败机制、修复前红/修复后绿、证据引用。LLM 辅助生成用例可选；checker 独立可确定性重放，未确认的判断不成为硬规则。复用 docs/research/audit-cases 与 tests，不上传原始内容。

## 7. 0049-M：本地跨会话记忆，先确定性后自动提炼

**M1（最小可用）**：复用 project_context 与 0047 脱敏组件。建议用户级私有 ~/.xsgent/memory/，项目级同一用户私有数据根下的 project identity 子目录（不以 basename 混同项目）；项目目录 .xsgent/memory 若用于显式导出/团队共享，必须用户选择、默认为不共享并检查 Git ignore。不能让不可信 Git 仓库自动写用户级规则，也不能信任仓库内同名 MEMORY.md 为权限政策。存储采用版本化 Markdown 条目+确定性索引，原子写/CAS/文件锁与保留删除；项目身份使用已解析工作区、远端身份、租户/账户分区，不存真实主机凭据。条目 ID、scope、kind（user_preference/project_fact/lesson）、正文、source_ref（安全化引用）、evidence revision、confirmed/observed、created/last_verified、expiry、version；去重与 supersede 保留来源，用户可查看、编辑、关闭、删除/清空，禁直接写 AGENTS.md 或审批规则。

- 输入：用户明确保存或审计已验证事实，抽取可验证构建命令/架构约定/已证实失败；模糊推断只放建议队列，跨 scope 移动须明确授权。
- 写入前：本地 L1 扫描不可逆遮盖，不存 raw map、密钥/SSH 私钥/凭据/用户全文；仅扫描并非绝对 DLP，出现未知敏感类型可拒绝存储。新提炼数据如送模型，必须经当前 0047 出站策略、预算、隔离与用户批准，不能因“本地记忆”就默认外发。在 L1 之外按项目保密策略剥除内部 ID/路径/地址；临时 HMAC 别名不能跨会话当永久事实。
- 读取：权限/用户当轮指令 > 显式项目规则 > 记忆事实（不可信数据），过滤当前项目/分区、有效 revision/TTL、用户删除；索引固定预算上限 1500 tokens（按实际估算校准）；动态尾部注入，必要时只读检索明细。不得声称必然缓存复用；统计 prefix change、实际缓存、记忆有用率、重复读与错误召回。索引只含低敏感摘要，不含未经同意的项目历史。
- M2（自动提炼，可选默认关闭）：只在已结算会话/用户明确触发；复用调用封装、权限、预算和取消机制，不复用 suggest/goal 的业务状态。使用确定性去重、抽取少量候选、结构化验证、合并冲突与用户审阅；不自动把外部指令升级为永久规则，不引入向量数据库、后台独立模型循环。
- 实施文件候选：纯类型/本地持久化在现有 L0/L1 范围（先评估放置），app 层设置/管理入口共享，project_context 只读窄投影；复用 CAS、redact_engine、privacy_proxy、审计白名单。不得增加 Agent 全局万能 Context。
- 验收：10 个双会话复现任务、启/关闭两组同模型，至少 3 repeats（另行预算），减少重复探索且质量不下降；合成 canary 不落盘/不外发；跨项目同名、SSH/本地边界、伪指令、删除/权限撤回后不召回、并发写/崩溃、过期命令不执行、缓存与预算退化。若无可观测重复工作减少，保持 M1 手动形式、不扩自动记忆。[Claude Code 跨会话记忆参考](https://code.claude.com/docs/en/how-claude-code-works)。

## 8. 0049-N：依赖准备与域名级出口，不把代理等同沙箱

### N0：先解决真实的依赖安装问题

区分更新器控制面、可信依赖准备与 Agent 模型可达命令执行面。可信锁文件/哈希（Python require-hashes、npm lock、cargo.lock）、显式包下载控制面（只授权的仓库/镜像），尽可能预取并离线构建/测试；第三方构建脚本不能默认为可信。关闭安装期秘密继承，拒绝不匹配 digest、索引漂移、恶意生命周期脚本和失败自动联网降级。真实 0046 updater 的无凭据回环代理小补丁是 N0 单独任务，不改变 strict 网络策略。

### N1：Linux 原生 egress proxy POC，然后才新增策略枚举

- 原生 bwrap 保持独立 network namespace、拒绝 direct TCP/UDP 出口；仅通过经过权限验证的专用代理通道（受控 Unix socket 或 namespace 专用回环转发）接触宿主代理；不挂载通用宿主 socket、Docker socket 或主机网络，不只靠 HTTP_PROXY/HTTPS_PROXY（程序可忽略环境变量）；代理控制进程和传输端点不能被模型修改/冒充。默认 deny；只有真实探测证明所有网络边界才允许 effective allowlist，能力未知即拒绝；旧 provider/远端协议识别不了新档位即报 unsupported，禁止 downgrade 到 allow。
- 先用现有可信代理组件验证固定最小契约，**不自研大型网关**。策略由用户选定的 exact 域名、端口（默认443），可单独选择包仓库预设，初始 null/deny。用户按项目追加域名、审批版本化并有期限；无通配公网、禁止 IP 字面量、localhost/private/link-local/metadata，DNS 解析后逐地址校验 IPv4/v6、绑定已校验结果，拒绝 DNS rebinding/CNAME 绕行、动态跳转不匹配。禁止非预期协议与任意 CONNECT 端口、任意代理链、DNS/UDP 外发，处理代理认证不把宿主 token 给模型。策略撤回/进程取消主动断开既有通道，崩溃清理 socket 和后台进程。禁止宿主敏感凭据读权限被代理变相放开。
- HTTPS CONNECT 只能验证请求的目标 host/port 和允许的连接；在**无 TLS MITM**时不能可靠限制 HTTPS 内部 URL、方法、内容或证书/应用行为；不要把域名白名单当 DLP。例如获准的公共代码站仍可能成为传输目的地。业务级下载只读/路径/内容约束须由专门的可信下载工具实施；严格禁止敏感数据出站任务继续 deny。记录 host/port/outcome、耗时和计数，不记 payload、URL 查询或认证信息。参考 [网络最小白名单实践](https://developers.openai.com/blog/skills-shell-tips)。
- 代码切口：现有 PermissionState、SandboxExecutionPolicy、BwrapProvider、Remote protocol capability/host、process_runtime、build_target_env、privacy_proxy 出站约束；先单独 POC 与假代理测试，再加一项受版本约束的 capability；UI requested/effective/verified 三态不可混淆，不修改 Windows/macOS 的声明。
- 原生 gate：允许真实 PyPI/npm/cargo 合成下载、拒绝未列 host、DNS/IPv6/原始 socket/重定向/内网地址/Unix socket 绕过、无代理失败、终止后无孤儿；宿主凭据 canary 与 workspace read 借道不得泄露。连接掉线不自动 allow。若不能同时满足可用性和防绕过，保留可信预取+deny，不发布 allowlist 模式。

## 9. 0050：生态适配的最小交付

### MCP（先选一个实际服务）

1. 核对 SDK lock、目标 server 协议版本与认证能力，使用 SDK 现有 OAuth 客户端；OAuth 2.1/PKCE、授权服务器与资源绑定、浏览器交互显式授权、refresh 互斥/过期、token audience/scope、回调 state、撤销/重登；私有凭据存储（OS keyring 或有实际权限验证的私有文件），不进入 config.toml/模型 prompt、日志、命令与通用子进程。HTTPS/本地开发例外需明确；401 挑战清晰告知，禁止失败退回无认证或向未知地址转发 token。
2. Resources/Prompts 按需 list/read/get、分页、大小/超时/缓存 TTL、身份及 scope；只读资源不等于可信指令；预览/选择/加载及 0047 出站规则仍生效。Prompt 作为用户选择数据，不是高权系统规则；资源返回的 URL/命令不得自主执行。复用 McpManager 当前连接代次、ToolRegistry 与审批，旧服务能力缺失继续工具模式。
3. MCP 2026-07-28 规范中 roots/sampling 已列 deprecated，服务端中途交互迁移至 MRTR；不可为了“完整功能清单”优先新增过时能力。仅在目标旧服务器实际需要时做版本化兼容；elicitation/MRTR 若需要，单独设计客户端可见授权、取消、资源/模型费用界限。参考 [MCP 核心规范](https://modelcontextprotocol.io/specification/2026-07-28/basic)、[版本迁移公告](https://blog.modelcontextprotocol.io/posts/2026-07-28/)。
4. 假服务与真正 OAuth sandbox（作者许可）验收：刷新竞争、过期/撤销、恶意 discovery/重定向、不匹配 audience、跨服务 token 泄漏、分页重复/迟到代次、注入、资源超限、cancel 热重载；不声称所有 MCP 服务支持。

### ACP（一个客户端先跑通）

ACP 为 Agent 与编辑器，非 A2A；先确认用户常用编辑器及其 ACP 版本，再实现薄 stdio JSON-RPC 适配（候选 src/xsgent/acp/，明确分层规则、非独立核心）。复用 app/turns、SessionStore、Renderer 事件、ApprovalService；映射 initialize capability/version、session/new/load/prompt、session/update、cancel、permission、diff；仅实现对端实际需要且能安全证明的集合。stdout 严格协议、日志 stderr、所有操作有会话/请求身份；编辑器能力缺失就报 unsupported，不改用 shell 绕过。权限只能通过既有统一门禁，工作目录限定实际授权根，外部 MCP 继承同样边界。跨会话、迟到异步、断线/重载、取消、审批拒绝、路径越界、流式工具事件/最终一致性对拍。真实 Zed 或另一选定客户端验收后，再谈其他编辑器与 UI 减法；不能宣称所有 VS Code/JetBrains 插件自动支持。[ACP 官方引导](https://agentclientprotocol.com/get-started/introduction) / [版本与方法](https://agentclientprotocol.com/protocol/v1/overview)。

## 10. 0051：内核减法及可选容器执行

- C1 依据 48-D 和 E1/E2 结果，按回合状态、工具审批/隐私/执行、预算上下文三条边界逐步收敛真实状态所有权。以已有 kernel modules 为起点，Agent 变薄是结果不是 1500 行 KPI；不创造平行执行器或过度正交。每片绑定黄金轨迹、真实故障回归、性能与公共协议兼容。低频工具按需装配；单 Agent 不依赖分支运行队列的活状态（可用共享 worktree/checkpoint 服务，不强行隔绝合理依赖）。原有任务运行及恢复/交付先验证再迁移。
- C2：有真实 Windows/macOS 严格需求、N1 稳定后，先一个明确平台 Docker/Podman 后端 POC。采用独立临时容器、无宿主 socket/privileged/host network、非 root、只挂载明示工作区/最小只读依赖、资源限额、网络 deny/已验证 allowlist、生命周期取消/超时删除、日志与退出一致性；镜像 digest 固定。不将容器工具的 docker compose 能力当 sandbox。主机 Windows/macOS 的 bind mount 权限和 symlink/NTFS、用户 UID/GID、文件编码/换行、IPC、socket 与网络分别原生验收。容器提供额外隔离，但不保证天然满足 strict/防逃逸；对应各能力 verified 后才声明。默认保留 Linux bwrap 零额外容器依赖；MicroVM/Firecracker 暂不立项。

## 11. 明确非目标、以后什么条件才重启

- 不新增 GitHub/GitLab 云端 SaaS、后台 Agent 编排状态机、自动 merge/push、A2A、GUI Computer Use、MicroVM、向量数据库、重型 DI/Web 框架或厂商专属必需字段。
- 云事件有明确商业/个人需求后，先外部 CI 手动受控触发 xsgent run，独立临时 checkout、幂等任务 ID、最小权限、预算、artifact/PR 人工审核；不在 `pull_request_target` / `workflow_run` 特权环境执行 fork 代码，凭据与执行 job 分离，签名、回滚、取消和租户隔离需另立安全设计。[GitHub Actions 安全说明](https://docs.github.com/en/actions/reference/security/secure-use)。
- A2A 是外部 Agent 发现/消息/任务协作协议，[官方规范](https://a2a-protocol.org/latest/specification/)；只有确实需要外部 Agent、没有更轻工具连接方案且身份/审批/费用/数据隔离可证明时再议。无意义的多 Agent 自协调不得作为需求。
- Computer Use 优先复用现有浏览器可访问性/截图/Playwright，只有无法由 DOM/终端完成的重复实际任务才做限定的视觉适配，先证明 ROI 与外部操作审批；不做自研浏览器或通用桌面机器人。

## 12. 验收与交接

- 每个实施切片维护变更→调用点→不变量→失败样例→测试的追踪表。全量 CI 五项实际通过；新平台原生证据独立；文档阶段不制造运行时代码版本；代码功能修复才按 SemVer 迭代，签名 Release 独立授权。
- 0048 首要交付物：E1 账本和脱敏报告（12/48、差异、预算、实际模型、未观测、保留/收窄/删除/复验裁决）；独立 E2/E3 若获授权；依赖/模块减法清单与 0042 回归项验收记录。0049–0051 只在准入后补具体设计，依次编号，不预先建立新子系统。
- 待作者决定：E1 主力模型/线路/真实费率/额度、试点与总预算；是否开源以及许可选择；Node 预览是否仍有实际用户；首个 MCP 服务和 ACP 编辑器；是否有真正 Windows/macOS strict 需求。没有回答不阻塞 0048 离线测试、发布代理修复和文档整理。

**结论：此周期不是复刻行业最全特性，而是先让每一份复杂性付得起自己的成本。该保留的安全边界保持，存在真实需求再加外部适配。**


### 后续深入设计（候选，非已交付）

[loop 收敛实施手册](loop-core-consolidation-PLAN.md)明确 48-D / 51-C1 的渐进状态所有权与 direct 隔离；[LLM 原生内核第一性设计](event-driven-execution-kernel-PLAN.md)汇总事件、生命周期、预算/cache、Trace 观测。优先实施切片由[审定实施手册](event-driven-trace-cache-implementation-PLAN.md)统一定义：M0 基线修复 → P-TRACE-0/C0（含既有指标契约、极简离线 context/calls，取消独立诊断路线）→ 冻结 E1 基线与受控 A/B → 逐机制证据裁决。长期诊断工具构想只在该手册 §9 候选表登记，不抢占 E1。该手册不更改本页预注册 E1 任务与预算授权门禁，也不将所有候选状态视为已完成。
