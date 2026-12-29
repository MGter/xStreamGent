# xStreamGent · 0037 PLAN
## 下一阶段安全闭环、核心职责收敛与前端治理实施计划

- 日期：2026-12-29（UTC+8）
- 状态：0037 历史阶段记录，非全部完成清单；PR0B 网络状态展示及文档已实施，PR1G 首批内部 Git 边界收口已实施，PR2 / PR3 已开始第一批渐进拆解，其他平台与剩余重构尚待实施。历史复核基准不变，见文末补记。后续任务排序与延期范围由 [0038 PLAN](0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md) 接续；本文件保留原始方案及未关闭边界。
- 复核基准：master [d0eea18f484fea1c1ae035730f6a1a516bd37de4](https://github.com/MGter/xStreamGent/commit/d0eea18f484fea1c1ae035730f6a1a516bd37de4)
- 关联：0033 跨平台审核、0034 交付正确性、0035 核心重构、0036 执行环境与沙箱加固
- 适用范围：现有 Harness 的可靠性、安全与维护成本，不新增产品端、不新增 Agent 编排框架、不扩大工具能力。

## 1. 核心判断

下一阶段应从“增加机制”转入“让机制真实生效、让边界可证明、让核心更容易维护”。先安全、后减法；安全不是简单地多加抽象或多写一个开关，而是让策略从用户输入、会话持久化、工具入口、执行后端、远端 RPC、结果与审计形成同一个可验证事实。**不能因为 CI 绿灯就认定未运行的本机隔离维度安全，更不能因为代码里存在某个策略对象就认定运行时已经执行了该策略。**

以 Linux 内核的务实思想为约束：稳定外部契约（CLI、工具协议、会话事件、Web 协议和审计 JSON），内部允许重构；隔离机制与用户策略分离，状态单一所有者；优先修实际失效链路，不为了严格正交引入 DI 容器、插件注册框架或多套状态机。

### 1.1 本轮验收基线和证据

- fbd3fdc 是用户审核意见的主要历史基准；其后 2210f87、9d52af9、b672563、d0eea18 已补齐多项生产接线和测试。
- 9d52af9 本地全量：2713 passed、16 skipped、9 failed。9 项为此前已识别的云执行环境限制（4 项 AF_UNIX 权限，5 项临时目录 Git 祖先检测），不是将失败测试删除；Ruff、Pyright 零错误。
- [官方 CI 52434460078](https://github.com/MGter/xStreamGent/actions/runs/52434460078)：Windows、Lint/类型和评测通过，Linux native bwrap 失败。后续诊断确认真实虚拟环境解释器入口不可见。
- d0eea18 专门补齐经过验证的 Python 工具链词法路径和真实路径映射。[CI 52435227634](https://github.com/MGter/xStreamGent/actions/runs/52435227634) 四项全部通过：原生严格 bwrap 独立项实际 **1 passed（1.99s，非 skip）**；Linux 全量 2713 passed / 25 skipped；Windows 定向 249 passed / 16 skipped；Ruff、Pyright（0 errors）、JS 与 eval-smoke 全绿。原生通过只代表该 CI Linux runner 上的测试范围，不替代其他平台证据。
- 原生 macOS Seatbelt 仍为显式实验性；Windows 受限令牌与 Landlock 写隔离不能证明全维度 strict。兼容模式仍只承诺旧写隔离，不宣称默认禁止网络或宿主文件读取。

## 2. 对用户新审核意见逐项复核

| 编号 | 原意见 | 当前状态（d0eea18） | 下一阶段处理 |
|---|---|---|---|
| S1 | strict 完全未接线 | 已处理主要接线：PermissionState 两轴、/permission strict-on/off、CLI、会话事件重放、SecurityGate、ToolRegistry、/goal、远端双端检查。兼容模式默认未禁网的事实仍存在。 | PR0 验证端到端；PR1 定义 strict 默认迁移门槛及独立网络授权策略。 |
| S2 | bwrap capability 与 RPC 规则冲突 | 由静态 disabled 改为实际 full-profile 探测，require_strict_capabilities 检查所有必需维度，未证能力拒绝；本地/远端 JSON 保留 unverified。 | PR0/1 扩大原生测试到实际 IPC 拓扑和生命周期，禁止 capability 过度承诺。 |
| S3 | 远端宿主未消费策略 | RemoteWorkspace.execute_structured 和 Host.handle 已接入版本/能力检查；Host 辅助只读 Git env 已改净化。 | PR1 做混合版本、路径域、获批写根及目标侧完整执行契约测试；未覆盖远端功能明确拒绝。 |
| S4 | 子进程漏清洗 | data、SSH、container、media、hooks 已改 target/launcher profile。app/verification.py:60、git_state.py 若干控制路径、worktrees.py:810 仍待分类与统一。 | PR1 建执行入口台账及统一 Git 执行边界；不能按文件是否出现 builder 判安全。 |
| S5 | Git hooks/filter/fsmonitor 风险 | git_state.Repo.run(isolate=True) 已有 core.fsmonitor=false、core.hooksPath 与 filter override；默认调用并非全都 isolate，_filter_override_flags 本身需审核；worktrees._check_apply 独立 subprocess，app.verification._git 仍直接执行。 | PR1 不推倒重写，统一受信查询/内部变更与显式用户 Git 的策略。 |
| A1 | 核心巨型类、工厂仍为转发层 | 新工厂已改真实类型并补回调；仍保留旧签名；提取了 goal、review facts、初始化编排、会话路由，ROI accumulator 已替代 32 参数函数。 | PR2 构造器收口和最小实际状态所有权迁移；PR3 继续拆审计、Web 路由。 |
| A2 | except Exception/裸 except 很多 | AST 复核 159 个直接 except Exception、22 个直接 except BaseException、0 个裸 except；未统计元组或别名。数量本身不能证明吞错。 | PR4 按危险程度收紧；不机械删除、不误伤取消与补偿。 |
| A3 | JS 大文件、测试薄弱 | chat/audit/dialogs/CSS 仍超大；tests/js 只有 provider_presets.test.mjs；已有 Web protocol.d.ts 生成检查、syntax 检查。 | PR5 渐进模块化、状态/协议契约单测、关键浏览器集成测试；不强制框架或全量 TypeScript。 |

### 2.1 对最新四项补充意见的裁定（d0eea18）

| 项目 | 合理性 | 当前源码事实 | 建议 |
|---|---|---|---|
| 网络语义 | 合理，P0 语义风险 | /permission 已有“兼容写隔离（不保证禁网/读隔离）”但同屏仍写“网络策略：deny”，容易被误解；PermissionState.describe() 在兼容模式未呈现 enforcement。macOS 兼容 backend 则实际使用 network_mode 控制 profile，更说明跨后端展示必须区分请求/能力/有效状态。 | PR0B 统一表达 requested_network 与 effective enforcement，不改旧默认值、不冒充默认禁网。 |
| macOS Seatbelt | 合理的待验证风险，不能直接认定每台真机均失败 | workspace 与 TMP_ROOT 使用 Path.resolve()，默认 /tmp 在 macOS 可能已经规范到 /private/tmp；故不能简单称 /private/tmp 完全未放行。缺少实际运行解释器/Homebrew/系统配置访问以及特定服务的 native 证据；probe_seatbelt 仍只是宽 profile 的 /usr/bin/true。 | PR1M 建立真实 macOS profile 测试、只授予实际需要的目录/服务，不添加无边界 mach-lookup 或整个 /private、HOME。 |
| Git 与辅助进程 | 合理且影响安全，为下一阶段最高实质优先级 | Repo.run(isolate=True) 已禁 hook/fsmonitor/filter；但默认路径、worktrees._check_apply、toolchain、app.verification._git 未统一。remote/host._exec 已使用 build_launcher_env(host_readonly)，因此不能说它仍未接入 builder；仍需检查其受控 argv 与 Git 配置保护完备性。 | PR1G 收口内部查询与变更，合成 Git 配置/marker 验证；受信用户 Git 与模型执行隔离。 |
| 重构与仓库卫生 | 合理，属不同优先级 | 883/643/502/354/907 行等指标确认；原代码基准 README 第161行写“0036 的 P0 优先，尚未实现”（本轮文档已纠正）；根目录无 LICENSE，README 末尾已有未采用开源许可提示。 | PR0B 更新 README/usage；LICENSE 需仓库作者明确决定发布许可，不应自动选许可证。架构和 Web 按 PR2–5 分阶段。 |

### 2.2 量化快照（AST 按定义起止行，构造参数含 self）

| 文件 | 当前 LOC | 主要风险/函数 |
|---|---:|---|
| agent/loop.py | 6906 | Agent.__init__ 88 参数；_run_round 643 行；_run_branch_turn 502 行；_collect_turn 354 行 |
| agent/session.py | 3645 | 会话日志重放、可变状态、租约/快照兼容 |
| agent/branch/engine.py | 3511 | __init__ 24 参数；调度、评审、路由 |
| tui/app.py | 3730 | UI 编排与应用状态 |
| cli.py | 3158 | 多入口装配与命令调度 |
| config.py | 2999 | load_settings 389 行 |
| web/hub.py | 2911 | 实时会话、视图与协议 |
| web/server.py | 1704 | create_app 907 行 |
| app/audit/multi_audit.py | 1176 | aggregate_multi_audits 883 行（从 997/1025 收敛） |
| app/audit/tools_audit.py | 812 | aggregate_tools_and_commands 617 行 |
| agent/toolchain/merge_queue.py | 2334 | deliver 519 行 |
| agent/kernel/security.py | 132 | 策略构造与规则裁决 |
| web/static/js/chat.js | 3062 | 渲染、流式更新、用户交互 |
| web/static/js/audit.js | 2956 | 聚合展示、筛选、图表 |
| web/static/js/dialogs.js | 2673 | 多种设置/交互对话框 |
| web/static/app.css | 5357 | 全局样式和界面状态，视觉回归面 |

静态子进程清点：按 AST 直接匹配 subprocess.run/Popen/call/check_call/check_output 或 asyncio.create_subprocess_*，得到 36 个 Python 文件、52 个调用点，其中 31 个没有显式 env= 关键字。但其中存在 **kwargs 携带 env 的已净化入口**（tools.py、ssh_tool.py、toolchain/runner.py），也存在用户显式终端/受信控制面调用。不能将 31 全部定性为密钥泄露，也不能忽略直接或间接逃逸。后续门禁要基于可达路径、信任级别与实测，而不是字符串搜索。

## 3. 实施顺序与交付边界

| 批次 | 优先级 | 主任务 | 是否阻塞后续 |
|---|---|---|---|
| PR0 | P0 | 原生严格隔离验收、回归基线（d0eea18 已绿，持续作为门禁） | 是 |
| PR0B | P0 语义 / P2 卫生 | 明确有效网络状态、README 和使用手册收尾、许可决策 | 可与 PR1G 并行，小提交 |
| PR1G | P0 | 执行入口闭环、Git 控制面最小权限、策略默认迁移 | 是 |
| PR1M | P1 平台兼容 | macOS 原生 Seatbelt 可用性验证与最小 profile 迭代 | 独立，不阻塞 Linux/Git 修复；阻塞 macOS strict 宣称 |
| PR2 | P1 | Agent/BranchEngine 生产装配与核心事务收敛 | PR0–1 先完成 |
| PR3 | P1 | 审计聚合、Web 路由与 merge_queue 分段 | PR2 契约基准先确立 |
| PR4 | P1/P2 | 失败语义、取消、恢复和工程守卫 | P0 相关先随 PR1，其他独立 |
| PR5 | P2 | Web 前端降低维护成本及原生测试治理 | 可在安全闭环之后独立 |

每一个 PR 可单独发布，提交说明必须包含：基准 SHA、变更范围、兼容性、可实测验收、未验证维度、迁移/回退办法。禁止把六批合成一个巨大重构；任何未完成的安全能力必须明确呈现 unavailable/unverified/partial，不得因版本发布而改变证据。

## 4. PR0：严格隔离先建立可信尺子

### 4.1 已有 strict 通路的正负向测试

目标入口：CLI /permission strict-on、TUI 与 Web 共用命令、会话重载、child/fork、Agent.run、SecurityGate.build_sandbox_policy、ToolRegistry.execute、/goal、SandboxedRunner、RemoteWorkspace、Host。

1. 建最短端到端测试：从用户侧切换 strict，保存，再用新 SessionStore 读取；执行一次合成命令，验证实际 bwrap argv、有效策略 telemetry 和日志字段统一；无支持后端执行返回结构化 POLICY_UNAVAILABLE，执行计数为 0。
2. 测试 read-only/workspace-write 预设切换不清除 strict；danger-full-access 的冲突必须显式拒绝，网络 allow/deny 不改变文件写模式，strict-off 后重新开启默认 deny；子分支不扩大父级权限。
3. 对严格 backend capability 全维度负例参数化，分别缺失 fs_write/fs_read/network/ipc/env_profile/process_scope，均应拒绝必需请求。对于 network=allow，仅跳过禁网维度，其他能力仍必需。
4. 远端旧版/mixed-version、缺字段、无效类型、工作区路径域错误、连接后能力变化测试；在发送 RPC 前与宿主命令前均拦截。不能把客户端 metadata 当成宿主已强制执行的证明。

### 4.2 原生 bwrap 与工具链路径

- 区分 namespace 能否建立、完整真实 profile 能否启动、负向行为是否被阻断三件事。不要仅跑 /bin/true 即标 verified。
- 测试系统 Python、uv venv、符号链接链、sys.prefix、sys.base_prefix、非默认工具链位置；构建 mount 计划保留词法别名和真实路径，但必须验证两者与控制面/凭据根不重叠。不能回退到挂整个 HOME 或宿主 /。
- 在具备能力的 Linux CI 上以临时合成目录验证：工作区写入、只读模式禁止写入、外部 canary 不可读、宿主本地 TCP/UDP listener 不可达（不访问公网）、私有 IPC/PID 视图、后台子进程退出后不得继续修改合成文件。
- 显式测试宿主 socket 文件位于额外授权根/工作区时的行为；Unix pathname socket 与 SysV namespace 不等价。未解决的可达 IPC 维度标 partial，严格策略须拒绝可能逃逸的组合。硬链接/符号链接、mount identity 与 TOCTOU 均使用合成数据，不能运行真实密钥外传试验。
- native probe 若因宿主 kernel/userns/NETLINK 限制失败，先验证实际执行拒绝，再记 skip；若 namespace 探测通过但完整 profile 失败，一律失败，不能把实现问题归因于环境跳过。
- Windows：原生跑环境块、handle whitelist、job 生命周期、严格请求拒绝；macOS：实验 opt-in、未验证 strict 拒绝；没有原生强隔离证据时不可默认启用。

### 4.3 PR0 验收

本地 targeted + 全量（环境失败独立记录），CI Linux/Windows/类型/JS/eval 全绿；单独报告原生测试通过数与 skip 理由。Linux CI 上真实 profile 通过才称该 runner 上已验证。将 synthetic canary、路径代码和测试夹具收敛进既有 tests/test_strict_isolation_closure.py、test_p0_strict_sandbox_and_env.py、test_p1_isolation_and_refactor.py，不复制另一套测试框架。

### 4.4 PR0B：修复网络状态语义与仓库卫生（文档、网络展示已实施，许可待作者决策）

**网络策略不等同于网络隔离能力。** 不建议直接把 PermissionState.network_mode 默认改成 allow，也不建议为补一个开关把 Windows/Landlock 兼容路径强制切成 strict。保留旧序列化语义，新增统一纯派生的状态展示：

- requested_network = deny/allow（用户意图、序列化原字段）；effective_network = enforced-deny / user-allowed / not-enforced / unavailable / unknown，由 strict policy、backend capability 与实际执行业务判断得出。
- 非 strict Linux 兼容 bwrap / Landlock 显示“网络隔离未启用”，不把 deny 默认值展示为已禁网。若后端兼容 profile 确实试图断网（macOS），显示“实验性请求断网，未验证”而不是 verified。未知后端显示 unknown，不能从 backend.enforcement=full 推出网络已被阻断。
- strict + deny + 已验证 backend 显示“严格策略要求禁网（失败拒绝执行）”。单次实际运行失败须 telemetry 标为 blocked/unavailable，而不是显示成功。strict + allow 明确用户放行整条网络轴，不等同于限定域名。
- 现有会话历史、默认行为和外部 JSON 保持兼容，可增量添加有效字段（消费者要接受缺失旧字段）。统一通过 app/turns.py 的展示函数服务 CLI/TUI/Web，核查标题状态、/permission、/session、Web badge、系统提示词和审计导出。
- 验收：参数化五类后端+strict 组合，不执行真实外网访问；UI 文案、恢复旧记录、运行 telemetry 与 policy 相符；兼容模式保持可用；strict 未验证仍 fail-closed。

**仓库文档收尾（已完成 README/usage 与方案状态更新；后续功能变化持续同步）：**
- 原基准 README.md 第161行“0036 尚未实现”已纠正，当前说明为“0036 子进程净化、strict 接线、远端校验与已验证 Linux profile 已实现；严格默认迁移及其他平台能力仍待完善”。链接到使用手册、CI 与 0036 实施补记；README 不把历史设计说明当现成功能。
- docs/usage.md 补齐 strict-on/off、network-allow/deny、实际兼容限制、受支持平台、常见排障；添加真实验收矩阵与版本 SHA。0035 的阶段状态更新为部分完成而非全完成。
- LICENSE 缺失本身不代表代码运行缺陷。如果用户要开放源码，先明确作者授权、许可选择（宽松/互惠/专有及第三方代码清单），再由维护者批准 LICENSE/pyproject metadata/NOTICE。现有 README 未许可提示保留，绝不擅自选择许可证或更改权利。检查 vendor/ 第三方许可证而非改写其文本。
- 验收：文档链接可达、所有声明与当前 CLI/CI 一致，许可证如未获授权则保持原状态，不阻塞其余工程 PR。

## 5. PR1G：执行入口与 Git 控制面防护（首要新增任务）

### 5.1 执行入口台账：先分類，再收口

以 xsgent.agent.process_environment 为环境净化单一事实源，但不要把 SSH transport、Git 只读查询、模型 shell 和用户终端混为一谈。

| 级别 | 典型入口 | 默认处理 |
|---|---|---|
| E1 模型/不可信代码直接执行 | tools.run_command、toolchain.runner、verification、LSP、search、data、media、hooks | 明确 target env，独立隔离能力，严格请求无法满足则拒绝；hooks 不能隐式继承控制凭据 |
| E2 经授权的宿主启动器 | SSH transport、容器客户端、系统沙箱 helper | 最小 launcher env，绝对可信 helper，专用必要变量，仅授权目的；模型不能读取 agent socket 或直接控制 daemon |
| E3 内部控制面 | Git state/worktree/merge queue、评测审计、环境探测、remote bundle/host auxiliary | 已分类的固定 argv、净化 env、禁用仓库主动代码路径、超时/取消、结构化错误 |
| E4 用户显式操作 | 用户终端、主动打开文件、用户确认的身份/发布工具 | 不冒充模型 sandbox；权限独立，不把 host terminal 能力自动授权给模型 |

对 52 个静态调用点补台账：文件、函数、调用主体、参数来自何处、env 构造、cwd、后端、网络、过程终止、例外理由、实际测试 ID。用 AST 检查明确调用路径与 kwargs 数据流，最好小范围覆盖 E1/E3 的所有受信包装器；避免依靠一个文件里存在 build_target_env 就判通过。

### 5.2 Git 执行面：机制收口而非泛化封装

1. 在 agent/git_state.py 的现有 Repo 或同层小模块内收敛可信 Git 调用，保留 isolate 旧语义并引入明确用途（internal-query、internal-mutation、user-explicit）。内部探测/验证/快照/应用默认最小环境，不继承完整 os.environ；允许 GIT_DIR、GIT_WORK_TREE、GIT_INDEX_FILE 仅由已验证的调用方显式构造。
2. internal-query 与 internal-mutation 对不可信仓库禁用主动 hook、fsmonitor、外部 diff、textconv、外部 clean/smudge/process filter；核查 pager、credential helper、sshCommand、include/config layering 与路径参数边界。使用固定 Git argv、路径分隔符，禁用不需要的远端网络操作。需网络/用户凭据的用户显式 Git 操作与普通 shell 的授权不得混用。
3. 现有 Repo.run(isolate=True) 不是废弃对象，复用其 flags 和临时索引语义；worktrees._check_apply 接入统一执行入口，保持 --check 的退出码、stdout/stderr、拒绝路径和原检查行为。app/verification._git、remote/host._exec、toolchain baseline/rerere、branch engine 工作区查询按台账迁移。
4. 将 Repo._filter_override_flags 的配置查询纳入保护；不得因搜索 filter 名称而执行外部程序；遇到无法表达的未知 Git 配置/外部 helper 必须明确失败，而不是随意忽略。
5. 校验 checkpoint、merge_queue.deliver、worktree.apply 的 CAS/回滚/锁不变；禁止为安全修复关闭外部用户仓库的 hook 配置（只对当前受控调用生效）。

### 5.3 严格策略默认迁移

当前兼容模式有意保持 open/read 与 network 旧语义，不能呈现假禁网状态。先对“strict-on 可用性”和“默认禁网”进行独立体验测试，覆盖本地编译、测试、依赖下载、用户 Git 远端和 SSH。要求：

- 用户级 /permission 与设置展示清楚兼容模式不保证读取/网络。strict 的网络授权必须人与操作范围明确关联；当前 network-allow 是整条网络轴，不是域名级代理；如果实现域名级 broker，必须验证实际连接与 DNS/重定向边界，不能用字符串匹配代替。
- 迁移优先 Linux 原生已验证平台，先显式 opt-in、保留兼容，后续用户版本升级时决定默认 strict。缺少相应后端的平台不能以 danger-full-access 作为隐式逃生路径。严格请求在能力不够时 fail-closed。
- 对旧会话已有后台进程/网络授权显式展示生效时点；已启动的任务不是新权限自动追溯控制的对象，变更生效/重启行为应明确。
- 禁止使用模型可控制的 env/配置或脚本自定义 strict policy；外部数据只是数据，权限授予归用户控制面。

### 5.4 PR1 验收与交付

- 合成仓库内设置 harmless hook、fsmonitor、clean/smudge/process filter、外部 diff、include 等，测试仅内部调用无 marker 产生、不泄漏合成环境 canary；显式用户操作的合理保留行为另测。
- 内部 Git 查询和真实 checkpoint/merge/worktree 路径行为一致；项目含空格、中文、CRLF、软链接、junction、worktree、临时 index、detached HEAD 和无 Git 仓库均覆盖。
- E1/E3 不存在未经分类的直接执行点；例外白名单逐条注明 owner 与理由，不新增广泛豁免。
- Windows native/跨平台测试仍通过；SSH 与 container 网络授权、MCP 独立信任声明保持真实，不将 daemon 当作 sandbox。
- 本 PR 未完成任何原生安全证明时明确标记，不把安全计划完成称为安全能力完成。

### 5.5 PR1M：macOS Seatbelt 原生可用性专项（可独立交付）

**目标：** 在不削弱安全边界的情况下，让实验性 workspace-write/read-only 在受测 macOS 版本上运行最小正常命令；strict 全维度支持仍以实际能力为准，默认不开实验开关。Apple 自定义 SBPL 属未公开稳定契约，不能将 sandbox-exec 当作永久兼容 API。参考 [Apple DTS](https://developer.apple.com/forums/thread/661939)、[App Sandbox](https://developer.apple.com/documentation/security/app-sandbox) 与 0036 已有依据。

1. 在 GitHub Actions macOS 原生 runner（可用的 ARM/Intel 机型按实际覆盖记录）建定向 job；优先 probe_seatbelt 使用真实产品 profile 而非 allow file-read* 探测，测试 /usr/bin/true、/usr/bin/git --version、实际受信 Python 版本及无网络本地 compile/import。
2. 对系统目录做 realpath 归一：/tmp → /private/tmp 情况由 TMP_ROOT 自动覆盖，但禁止在已有私有 tmp 时放开整棵 /private/tmp；只允许需要的 /private/etc 具体配置项、macOS 系统库及可信 CA 文件。/opt/homebrew（Apple Silicon）与 /usr/local（Intel/legacy）均解析实际工具、dylib 与只读根，绝不默认挂整个 /Library、HOME 或任意用户路径。
3. 对 mach-lookup 从 native 失败观察具体必要服务逐个允许；不得添加 '(allow mach-lookup)' 全局规则、整个 /private、网络全部允许或禁用系统安全功能作为兼容修复。使用合成环境的确定性 smoke 复现误杀；所有非必要通信及外部读取继续拒绝。
4. 对只读、工作区可写、私有 tmp、额外获准路径、符号链接与外部 canary、断网本地 listener、超时子进程做正反测试；测试普通路径、空格、中文及 macOS 真实别名。未验证的维度维持 partial/unverified，strict 请求明确被拒绝。
5. 新增 macOS 说明与实验性开关失败文案；更好的兼容路径仍可用远端 Linux sandbox 或受控 VM。若 OS 下架 sandbox-exec 或 profile 在某版本失效，受限命令默认拒绝，不自动 danger-full-access。
6. 验收：至少一次受测原生 macOS 的实际命令正向运行及外部路径/网络负向拒绝；只在相应原生测试得证后报告实验性能力提高。没有真实 macOS runner 时仅交付静态设计与 fail-closed，不宣称已完成兼容。

## 6. PR2：核心职责收敛，消化真正的耦合

以 0035 为基础继续，禁止追求文件数和 LOC 指标而搬运代码。

### 6.1 Agent canonical 装配

- 已有 AgentDependencies、AgentOptions、AgentCallbacks、BranchContext 与 BranchEngineLimits/ReviewPolicy/RuntimeBindings。先用字段等价测试锁定两处生产装配（app/turns.py、Agent._make_child_agent）与 BranchEngine factory；把缺少 required dependency 的错误在构造前显式拦截，尤其 ApprovalService。
- 从原 __init__ 中抽出一个私有初始化入口（强类型值对象为唯一内部结构），旧签名只作为兼容 adapter；新工厂不展开成 dict[str,Any] 后继续二次参数拼装。迁移直接测试调用方可以分批，保证 legacy subagent_* 别名、事件回调默认、动态模型/预算解析含义不变。
- 最后一个兼容提交才收缩旧签名。短期目标生产初始化入口 3–5 个明确对象，而不是要求 __init__ 当轮一定减到 N 个参数。
- 不引入 DI container、ServiceLocator、全局 registry 或通用 EventBus；ModelPool、BranchEngine、Session 的所有权不转移给配置对象。

### 6.2 回合事务拆解（loop.py）

遵照现有 kernel 协议，按单一输入输出逐步迁出，每步独立可测：
1. 先将状态计算、_prepare_round_prompt_and_tools / 预算上下文、_resolve_or_create_branch_session 的纯逻辑与事实对象分离，禁止下层反向依赖整个 Agent。
2. 从 _collect_turn 抽出流式事件 reducer，输入 model delta，输出文本/工具调用/usage/完成状态；保持字符拼接顺序、stop/error/取消、on_step_*、工具 call_id 与 metrics 完全一致。先 golden trace，再提取。
3. 从 _run_round 抽出一次模型请求与工具批次事务：请求开始、流结束、工具调度、结果结算、预算止损、取消清理、状态提交。Agent 仍唯一协调者，明确 who owns cancellation/finally，不复制重试状态。
4. _run_branch_turn 分离 child session binding、execution plan、settlement 三段，BranchEngine 继续单一所有者；不要建平行 scheduler/Router；分支 role、权限 cap、共享 pool、取消源显式传递。
5. 将长任务 GoalProgressState 与 VerificationController 使用事实对象联接，避免把 LLM 评估与确定性检查混在状态写入里。

### 6.3 核心验收

- 使用实际 fake scripted LLM 贯通正常回合、流超时、工具并行、用户插话、审批、取消、恢复、分支共享状态及 verifier。规范化事件时间/随机 ID 后 golden trace 完全一致；不能仅看最终文本。
- 演绎三种至少一次取消落点（call 前、tool 已运行、commit 后）且终态唯一；不得吞没 CancelledError。
- 保持预算、计费、usage、context compaction、工具访问限制、事件序列与审批窗口。paired benchmark fake smoke 必过；若真实 LLM paired benchmark 产生模型费用，另行批准预算，不偷偷跑。
- 代码审查要求新模块能解释清楚状态所有者、输入输出和依赖方向。如果纯函数迁出却新增三个适配层，宁可保留在原文件。

## 7. PR3：外围高耦合职责分段

### 7.1 审计聚合

- MultiAgentRoiAccumulator 已落地，保留单 traversal 与既有 JSON 语义；从 aggregate_multi_audits 提取 ContextAndDiscovery、ReliabilityAndGuards、ExtensionsAndRSI 等独立 accumulator，优先最独立域。
- tools_audit.aggregate_tools_and_commands 617 行先拆事件规整、命令事实连接、统计 reducer/finalize；不改空值/排序、事件兼容、舍入和分母。
- 使用现有真实脱敏 JSONL 与 1/100/1000 份合成审计文档做 golden full JSON diff；区分 null/0/unknown，审核采样可重复；统计中位/P95 耗时和峰值内存（>10% 异常调查，不能单次抖动判失败）。

### 7.2 Web server、hub 与配置

- create_app 907 行：复用已有 web/routes/sessions.py，把鉴权/桌面控制、文件/Diff、会话/WebSocket、审计四类路由按实际边界迁出注册函数；单应用实例唯一 auth、middleware、lifespan，不给每个 routes 模块创建全局 Hub。
- web/hub.py 的协议适配维持现行 wire types，把会话操作/队列/展示快照职责明确分组，不变更消息顺序与重新连接行为。
- config.load_settings 389 行：已有 _parse_branch_settings，后续分模型来源、策略、UI 配置解析；保持环境、provider store、TOML、默认值的真实优先级与旧字段回退。只移动可测纯逻辑，不改变用户配置格式。
- tui/app.py 和 cli.py 只作为 UI/入口层，重复领域操作回收到 app/turns、commands、renderer，不抹去 UI 特有交互。

### 7.3 merge_queue.deliver

519 行不是理由直接重写。保持 0034 的锁、pending_delivery、精确交付集合和恢复证明。按顺序拆：
- build_delivery_plan（纯候选、round、依赖、快照、授权事实）；
- validate 前置条件（锁内重新读持久状态 + Git HEAD）；
- apply/settle（有明确提交点、成功故障恢复、不会删用户改动）；
- finalize telemetry/报告（与 Git 实际结果一致）。
每个子阶段验证任务集合等价、边界冲突、取消与故障注入、历史与元数据一致性。不得因为函数变短而引入第二份队列真实状态。

## 8. PR4：异常处理与恢复治理

### 8.1 先修危险点

按影响排序而不是数量：
- A 类 P0：权限裁决、沙箱启动、远端协议、交付状态、回滚、持久化。广泛捕获不能返回成功或继续危险操作；只允许预期错误 -> 明确 reason_code，未知错误 -> fail-closed/保留恢复证据。
- B 类 P1：异步回合、IPC、模型流、tool timeout、资源清理。取消必须传播，finally 负责清理，不把异常变成无信息 None；后台任务未结算则给出 recovery_required。
- C 类 P2：可选遥测、图标、展示、非关键探测。宽捕获可保留在合理隔离边界，但用限量日志/降级状态说明，不重复报警。

从 agent/loop.py、ipc.py、merge_queue.py、web/hub.py、branch/engine.py、worktrees.py 的关键状态结束点开始。开展 exception inventory，逐处记录预期异常类型、错误语义、是否改变状态、是否已捕获取消。22 个 BaseException 中尤其需区分事务清理再抛出与吞异常；不要机械替换成 Exception（会打断取消处理）。

### 8.2 机制与工程门禁

- 新增/调整明确错误分类与 reason_code，保持旧消费者对未知字段兼容。未捕获错误不得记录 completed/verified/delivered。
- 通过故障注入测试：落盘错误、命令启动失败、Git 竞态、网络中断、流式截断、审批断开、取消、子进程异常终止。测试检查实际状态/日志/资源，不能只 assert 抛异常。
- AST guard 只限制 A/B 类新增危险吞异常（bare / except Exception: pass / return success 等），保留注明原因并覆测的边界，不追求全仓异常数归零。
- 每个 PR 单元与关键入口回归；性能影响使用重复基准，不以 LOC/异常计数作为单一质量目标。

## 9. PR5：Web 原生前端渐进治理

### 9.1 先建立状态和协议契约

保留无构建链路的原生 ES module + CSS。已有生成 protocol.d.ts 和 Node syntax check，先建立 JS 测试基础，不急于 Vue/React 或全量 TypeScript。
- chat.js：拆分纯 transcript/reducer、stream delta、消息序列/去重、事件与 UI render。副作用（DOM、WebSocket、剪贴板）由窄 adapter 承担。
- audit.js：聚合结果规整/筛选/展示数据转换分离；Backend audit JSON 为唯一事实源，JS 不重复错误地推断 verified/passed。
- dialogs.js：按设置、模型配置、连接、审批分别拆小模块；统一焦点、取消/关闭、表单校验与错误状态。审批/网络权限不能通过 DOM 状态绕过后端授权。
- app.css：按组件、布局、主题、状态分文件或清晰分区；保留 class/视觉快照；不要一边拆分一边重做视觉设计。

### 9.2 渐进类型系统

- 新纯函数优先 JSDoc + // @ts-check；现有生成 protocol.d.ts 作为数据类型来源。可尝试仅覆盖新模块的 checkJs（无需改构建发布链路），验证 Node/浏览器工具可使用，旧模块逐步覆盖。
- JSON payload 边界必须执行运行时 shape 验证，防止未知/缺字段的远端消息使页面错误显示安全状态；类型本身不等于运行时验证。
- 至少新增测试：流式 replay/重连、approval stale/respond、取消与重复消息、未知事件、audit null/unknown、双向 settings 更新、权限 strict/compatibility 提示。浏览器测试选择少量关键流程，先利用已有 Starlette WebSocket/HTTP tests，必要时引入一个轻量浏览器自动化 job，避免单人项目维护过多框架。
- 安全测试：HTML escape/文本渲染、防止日志或 diff 中 HTML 注入、Origin/auth/CSRF/会话访问与旧 websocket 帧兼容；测试用合成数据。

### 9.3 验收

既有 UI 由四端共用业务逻辑继续驱动。关键 pure reducer Node tests、类型检查、JS syntax、Python Web 测试与浏览器关键流均通过。保留现有操作与视觉，不以“重做 UI”为前提。CSS/JS 文件的代码增长停止，以模块独立可测性和状态边界为指标而非每个文件固定最大行数。

## 10. 发布和停止条件

**合并门禁（每批）：**
- git diff --check；ruff check .；pyright；tests/test_layering.py、tests/test_architecture_contracts.py；
- 相关 targeted + 全量 Linux CI；Windows 实际适用子集，新增测试须纳入 workflow；JS protocol.d.ts/syntax/unit tests；eval fake smoke；
- 任何 skip 必须可归因至能力探测；没有 native 结果不能写“跨平台已完全隔离”；
- 维护 README/usage 和 0036/0035 对应状态；新增决策文档仅记录真实决策；不因设计规划改变版本号。
- 合并前远端 SHA 对齐，不 force push；测试基于待推送精确 tree，推送后核对远端和 GitHub Actions。

**本阶段完成条件：**
1. 已有安全严格策略在实际入口可选择、保存、重载和正确拒绝。主要模型/不可信输入可达子进程及内部 Git 均完成分类/净化/隔离；严格模式的实际能力与显示一致，所有未知维度有明确拒绝或限制。
2. 核心的真实编排、收集、结算能独立测试；旧构造兼容路径逐步收口，审计/分支/会话无第二套状态事实。
3. 关键生命周期错误可诊断、可恢复；异常归因及取消处理经故障注入验证。
4. Web 前端至少有关键协议和状态 reducer 级测试，不再依赖一个 presets 单测。
5. 达到上述门槛立即停止为了减行数或“完美架构”继续重构。下一轮如要加新能力，应依据真实使用数据和评测，而非结构洁癖。

**我的建议：PR0 已建立可信基线，接下来先 PR0B（语义与 README 小修）和 PR1G（Git/执行边界），再推进 PR2/3；PR1M 独立进行，不阻塞 Linux 与 Git 安全修复。** 既有 0035/0036 已解决主要接线和部分巨型函数，当前最值得投入的不是继续把文件拆得更碎，而是把 Git 内部执行和可信隔离边界做到实际可证明，再用小步单测把大类的事务职责收敛下来。


## 实施补记（2026-12-29，PR0B / PR1G 首批）

- requested_network 与 effective_network 区分已接入 /permission、prompt、Web meta 和权限徽标；严格执行门禁与展示共享必需维度，不能因仅 network=verified 或请求 allow 便判后端可执行。兼容模式不将默认 deny 显示为已禁网；旧 Web meta 缺字段显示未知。
- 内部 Git 文本、字节、异步净改动统计、文件预览和远端辅助只读命令共用净化环境及配置保护；禁用默认提交/标签签名、hook、fsmonitor、外部 diff/textconv 与已识别的 clean/smudge/process filter。配置查询失败拒绝执行，仅明确无匹配的结果可继续；内部传输命令与自定义合并驱动触发路径拒绝，不改变用户仓库配置。用户显式 Git 不等于内部查询/变更。
- 合成仓库验证实际签名 marker、异步 diff/预览/RPC filter marker 均不执行，并覆盖配置查询异常、不完整网络能力及真实 Web payload；独立其他 Git 配置、竞态、受信用户操作和非 Git 调用仍需按执行入口台账继续审计。
- macOS 实验性真机兼容专项、README 许可决策、核心事务/审计与前端进一步收敛仍属后续。

## 实施补记（2026-12-29，PR2 / PR3 首批）

- 上一稳定基准为 [aed4fc6](https://github.com/MGter/xStreamGent/commit/aed4fc660f56e8cd0c97be712dd16817ada09e5d)，[官方 CI](https://github.com/MGter/xStreamGent/actions/runs/52439783073) 四项通过；该结果不作为本批新增代码的测试证明。
- PR2：`TurnStreamReducer` 消费流式事件并返回有序回调事实，Agent 保留流关闭、回调和协调职责；`AgentDependencies` 显式拒绝缺少 LLM、Registry、ApprovalService，分支限额校验与旧引擎一致；拆出分支提示及有效限额计算。脚本化 LLM 回归覆盖工具循环、首字/推理/生成耗时、重试元数据及流取消。
- PR3：`ContextAndDiscoveryAccumulator` 保持单遍历、既有 JSON 字段与 null/0/舍入语义；8 个审计 HTTP 路由独立分组，复用同一 Hub、鉴权、同源校验、请求解析；`MergeQueue.deliver` 在原队列锁中拆出计划及报告组装，保留精确凭据门禁与 pending_delivery 恢复。
- 实测 AST 函数长度（aed4fc6 → 本批）：`_collect_turn_inner` 150→97、`_run_branch_turn` 502→475、`aggregate_multi_audits` 883→793、`create_app` 907→533、`deliver` 519→158（新增 `_prepare_delivery_plan` 368 行）。长度只是观察，不等同于全部职责解耦。
- 本地审查附加验证：0/1/100/1000 份合成会话报告与基准版本完整 JSON 完全相同；8 个审计路由处理函数在绑定名称归一化后 AST 等价（仅 datetime 导入移至模块级）。全量本地回归 2751 passed / 16 skipped / 9 failed，9 项与既有受限环境 IPC socket 和 /tmp Git 祖先目录问题一致；末次依赖校验补齐后定向复测，Ruff、Pyright（0 errors/warnings）通过。未将本地结果标为原生平台 CI。
- 未完成：构造器真实内部收口（`Agent.__init__` 仍 88 参数含 self）、`_run_round` 仍 643 行、分支生命周期与结算协调、剩余审计聚合/Web 路由、交付计划纯事实与 Git 边界进一步细化，以及 PR1M、PR4、PR5。下一轮以行为契约和原生验证为门禁，不单纯拆文件。

## 0037 结算与 0038 接续

PR2 / PR3 首批已合入 [edcd9db](https://github.com/MGter/xStreamGent/commit/edcd9db5605ae29eb546a7802d45638c7d6779a7)，[CI 52442532899](https://github.com/MGter/xStreamGent/actions/runs/52442532899) 四项全绿：Linux 2751 passed / 25 skipped；Windows 268 passed / 16 skipped；原生严格 bwrap 1 passed；Ruff/Pyright 和 fake eval 通过。先前局部测试与历史计划不替代此基准。

0038 将核心构造真实收口、Web 纯状态与强制 E2E、真实评测基线设为当前主线，关键异常/安全回归定向修复。PR1M macOS 与其余平台完整 strict 暂缓专项，保留严格请求失败关闭；其他未完成项按新计划优先级推进，不宣称已关闭。见 [0038 PLAN](0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md)。
