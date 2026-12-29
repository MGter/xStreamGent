# 0036 子进程环境、网络、敏感数据与跨平台沙箱边界加固实施方案

> 当前状态（2026-12-29 / d0eea18）：关键接线、严格 Linux 原生 profile 和部分执行面净化已实现；剩余 Git/辅助子进程、有效网络展示、IPC/路径身份及其他平台仍待加固。最新验证见 [当前状态](../current-status.md)，后续见 [0037 PLAN](0037-next-stage-hardening-and-core-consolidation-PLAN.md)。
> 日期：2026-12-29（UTC+8）
> 基准：[965a06c727d3115b15d659c3da433187d13183fe](https://github.com/MGter/xStreamGent/tree/965a06c727d3115b15d659c3da433187d13183fe)，[对应 CI](https://github.com/MGter/xStreamGent/actions/runs/52420006415) 全绿（Linux 2671 passed / 25 skipped；Windows 定向 229 passed / 16 skipped）。
> 适用：[0001 沙箱审批](0001-sandbox-and-approval.md)、[0025 写入授权](0025-scoped-write-grants.md)、[0033 跨平台审核](0033-cross-platform-implementation-review.md)、[0034 交付与运行时](0034-delivery-verification-runtime-audit.md)、[0035 核心职责重构](0035-core-responsibility-refactor-plan.md)。
> 性质：下文原审核段落及行号对应历史基准，合成探针未读取真实凭据、未向外部发送数据。后续实施记录见文末。
> 当前验证：[CI 52435227634](https://github.com/MGter/xStreamGent/actions/runs/52435227634) 全绿，Linux 2713 passed / 25 skipped，Windows 定向 249 passed / 16 skipped；Linux 原生 strict bwrap 独立 1 passed（非 skip）。macOS 未有实机结果；未验证的能力不得宣称已实现。

## 0. 结论与优先级

三项审计意见均指向实际缺口，但其性质不同：

| 编号 | 结论 | 级别 | 优先措施 |
|---|---|---|---|
| S1 | 模型控制的普通命令、后台命令和工具链执行继承全部进程环境。可将不属于任务的认证信息传入子进程。 | **P0** | 正向环境白名单；控制面与模型执行面隔离；覆盖所有真实启动入口 |
| S2 | bwrap/Landlock 当前主要约束文件写入，不提供严格网络断开与宿主敏感读取隔离；现有安全文档其实已明确此限制。 | **P0（涉及不可信代码）** | 默认禁网、受控读取范围，建立按能力选择与不降级门禁 |
| S3 | darwin 未实现 OS 沙箱后端；正确的当前行为是 fail-closed，而不是静默执行。 | **P1** | 先做 macOS 能力探测和实验性后端；严格配置不能满足则拒绝或转受控 SSH/VM |
| S4 | 旁路启动点、远端协议、授权与输出审计还有一致性问题；仅修 run_command 不足以完成安全边界。 | **P0/P1（按入口性质）** | 建立清晰执行主体与能力分级，覆盖工具链、远端、扩展及可信宿主控制面 |

S1 和 S2 不是要引入更大的 Harness 框架，而是当前内核应该负责的确定性机制。模型的“知道不要读取密钥”不是安全边界，提示词、自动评审和输出脱敏也不能代替 OS 限制。

实施优先级：先冻结安全测试 P0 → S1 → S2 → S4 的远端与旁路闭环，再做 S3 实验性 macOS。与 0035 的关系：先建立双方共同的行为/安全基线；本方案 P0 在揉动 Agent 构造、权限工具执行路径之前落稳，防止同时重构和更改授权语义。两方案不要合为一个巨型 PR。

## 1. 源码复核与证据

所有位置对应基准 SHA；下表是候选修复路线图，而不是已修复声明。

| 位置 | 现状与结论 |
|---|---|
| agent/tools.py:1340–1369，1549–1642 | _spawn_command 构造 cwd/stdio；无 env_tmp_dir 时不传 env，传了 env_tmp_dir 时复制整个 os.environ 并改三个临时目录变量。前台与后台共用该入口，后者在启动之后登记 JOBS。因此两个分支均继承环境。 |
| agent/toolchain/runner.py:101–145 | SandboxedRunner 使用真实 provider 包装命令，但 spawn 未显式传 env。组合验收、worktree 等走此通道，需一起收口，不建立第二套净化规则。 |
| agent/verification/runner.py:130–174；app/verification.py | 另有不经 OS 沙箱的默认本地 subprocess runner，且合并 os.environ 与 overrides。必须逐调用点分清可信用户直接执行和模型自动执行；严禁模型在受限策略下调用不受限 runner。 |
| agent/sandbox_linux.py:36–43，221–249，306–329，342–356 | 策略字段主要为 mode、工作区、额外/一次写根、临时目录、session。bwrap 挂只读宿主根并隔离 PID，没有网络 namespace；探测仅测试 /bin/true，无读/网反例验证。select_sandbox_provider 在 Linux 优先 bwrap/Landlock，Windows 单独分支，其他系统 None。 |
| agent/sandbox_landlock_exec.py:35–95，120–219，约 269 | 代码仅处理文件写类 rights、no_new_privs 和可写路径；execvp 沿用启动器环境。ABI >= 3 可报告 full，仅代表既有写限制，不代表经验证的全功能沙箱。 |
| agent/tools.py:337–385 | resolve_path 根据 confine、额外根、授权根和路径身份判断文件工具的范围。现有机制不是统一的敏感数据读取政策，不能保证任意根目录选择、文件工具、shell、Git/LSP 读取等价。 |
| agent/sandbox_windows_exec.py:1047–1060，1197–1280 | _environment_block 从 os.environ 构造受限子进程环境；现有 Windows Job 与句柄白名单是一道独立防线，不自动保护环境变量、普通读取或出网。 |
| remote/protocol.py:68–104；remote/host.py:55、257–261 | 远端协议序列化 mode/根与 session_id 等有限字段，没有网络/read/env 新维度；由远端选择后端。旧协议不应默认为满足新策略。 |
| agent/lsp/client.py:113–120；agent/search_tools.py:156 | LSP 显式复制全环境，rg 子进程未传 env；尤其 LSP 属于可加载项目配置/扩展的持久进程，不应仅因“只读”标签而视为无风险。 |
| extensions/features.py:365–391；extensions/builtin/{container.py,media.py} | 用户配置的 hook、容器及媒体适配另有启动入口。容器 daemon/宿主 IPC 权限与普通 shell 不等价，需要明确可信 broker、策略判定及子进程净化；不能伪称被普通 OS 沙箱保护。 |
| agent/ssh_tool.py:266–274；remote/client.py；terminal.py:204–249 | SSH 和人手终端也有自己的进程启动。用户直接操纵的终端与模型可发起的 SSH 命令要分开；可信 SSH transport 可使用用户明确授权的认证机制，但不得把认证环境顺带交给远端任意命令。 |
| extensions/mcp_client.py:159–175、549 | MCP 具有单独的用户配置 env 解析和 SDK 的环境机制；应保持显式信任与必要凭据注入，不能一刀切断已授权服务，也不能把普通 run_command 的策略视为 MCP 本身的隔离。 |
| agent/git_state.py:122–155 等 | Git/构建、探测、编辑器、媒体、TTY 与 Web 子进程不止一个启动点。可信固定 argv 的控制面命令与可执行不可信项目代码的命令需分级。Git hooks/filter 等有执行副作用的路径不能因为使用 Git 就默认可信。 |

### 1.1 合成探针实际观察

在独立临时目录、清空并替换为仅含测试 canary 与必要 PATH 的合成环境中，直接调用真实 _spawn_command 和 SandboxedRunner（仅用于非沙箱启动通道复核的显式 fixture 策略），子进程只判断该 canary 是否存在并输出布尔事实：

| 项目 | 结果 |
|---|---|
| _spawn_command，无临时目录覆盖 | fixture-inherited |
| _spawn_command，有临时目录覆盖 | fixture-inherited |
| SandboxedRunner，合成直接执行 fixture | exit 0；fixture-inherited |
| BwrapProvider 生成普通 workspace-write argv | host root 只读挂载=True；network namespace=False |
| LandlockProvider(4) 声明 | landlock / full / ABI 4（现有写类实现的标签，不是网络保护实测） |

探针没有读取、打印或传输任何真实密钥；没有对真实宿主敏感目录做访问测试。restricted helper 的环境和网络边界判断依据源码及参数，不宣称完成 native escape 测试。现有 0033 Windows 真实用例和 0034 句柄测试仍应保留。

### 1.2 威胁模型和边界

- 可信控制面：模型客户端、经用户授权的模型/搜索/MCP 连接器、审批与配置存储、网络/路径策略决策、可信本地 UI。
- 不可信执行面：模型给出的命令和参数、仓库代码与测试脚本、构建脚本、外部搜索/网页结果、工具输出和供应链依赖；它们不能因位于当前工作区而天然受信。
- 资产：模型连接密钥、私有仓库凭据、SSH agent、云账户认证文件、浏览器/登录及 Harness 的本地配置、会话和审批日志。控制面需要部分凭据不意味着执行面可看到它们。
- 一次文件写许可不等于宿主读许可，不等于网络许可，更不等于任意凭据使用权。批准必须绑定目的、目标工作区、执行主体与当前调用。
- 本项目不是恶意程序绝对安全容器。OS 内核漏洞、同用户宿主服务、插件宿主进程、用户明确高权限以及外部连接器另有信任边界。诚实报告 enforcement，并按能力不足拒绝执行。

## 2. 架构原则：分离五个访问维度，不设置一套万能 Sandbox Mode

沿用 SecurityGate、SandboxProvider、ToolContext、ApprovalService、SandboxedRunner 与 process_runtime，尽量扩大契约而非另做执行框架。权限模式仍面向用户，内部规范化为单调用不可变事实：

| 维度 | 默认行为（目标） | 审批边界 |
|---|---|---|
| 文件写入 | 沿用 read-only/workspace-write 实际允许范围和已有精确写根，私有临时目录按能力授权 | scoped write grant，仅当前操作及明确路径 |
| 文件读取 | 系统运行依赖 + 明确工作区/只读项目依赖；宿主认证与 Harness 状态目录不可默认读取 | 额外明确读根需用户授权；凭据资产不能因普通读授权进入 |
| 环境 | allowlist，由控制面生成新映射；模型执行默认不继承凭据 | 仅受信用户配置的用途限定非秘密值；认证用独立 broker |
| 网络/IPC | 不可信命令默认禁外网、宿主本地服务和受保护 IPC | 通过 OS 或受控代理提供独立、有范围的网络许可，不升级文件权限 |
| 进程/所有权 | 显式 stdin、stdout、stderr、fd/handle 白名单、进程树托管和清理 | 不允许普通模型命令控制宿主进程/服务 |

先将现有有效写入策略映射成上述五个维度，默认值按迁移阶段切换；不是要求现在就新增所有 UI 和字段。能力描述至少可分别表达 fs_write、fs_read、network、ipc、env_profile、process_scope，每维为 verified / partial / unavailable / disabled（disabled 是用户明确选择的状态，不是 unavailable 的同义词），附已知限制与探测依据。原来的 backend.name/enforcement/detail 保留兼容，不再把写限制的 full 显示成全部能力 full。

### 2.1 策略的来源与优先级

全局强制边界（可信安装/用户级配置） > 用户明确会话/单次授权的窄范围 > 项目声明的进一步收紧 > 默认。项目内配置、AGENTS.md、搜索内容及工具参数只能提出请求/收紧策略，不能扩大父权限。子分支权限从父级窄化继承；后台任务创建时固定批准和执行策略，后续权限变化按现有生命周期规则处理，禁止复用已过期或跨 session 的许可。

一旦策略要求 strict，provider 不支持其中某项时应返回 POLICY_UNAVAILABLE（映射现有 SANDBOX_UNAVAILABLE/结构化原因），而不是偷偷切换到 danger-full-access、只约束写入或重新放开网络。整个策略的变更事件不落盘环境值或 token。

## 3. S1（P0）：子进程环境白名单，先完成最小安全收益

### 3.1 数据流

新增一个纯函数层（可在 agent/process_runtime.py 或相邻小模块，例如 process_environment.py）。输入是控制面已知的当前平台、受信宿主环境映射、单调用环境 profile、工作区及私有 tmp/home、预先审核的例外；输出为**显式子进程 env 映射**与不含值的诊断。每个模型执行启动点都显式传 env，不以 None 表示安全值，不在执行时重读全量 os.environ。

区分两类环境：

- launcher_env：可信沙箱启动器、远端连接器或 OS helper 自身所需的最小环境，比如系统库定位、控制面私有状态路径；仅供该 helper，不能隐式传给受限 target。
- target_env：将执行模型控制内容的最终进程环境，严格白名单、独立 tmp/home 和必要工具链路径。Windows helper 的 environment block、Landlock exec 以及 remote host 最终启动均按这一边界处理。

不要全局清理父进程 os.environ：模型客户端、用户 UI、MCP 显式配置和授权 SSH transport 仍需各自必要数据。

### 3.2 白名单的务实设计

| 分类 | 策略 |
|---|---|
| 通用运行 | PATH（按真实工具链需求规范化）、LANG/LC_*、TZ、TERM/NO_COLOR、非秘密 CA 证书路径（`SSL_CERT_FILE`、`SSL_CERT_DIR`、`REQUESTS_CA_BUNDLE`、`NODE_EXTRA_CA_CERTS`）及当前虚拟环境只读指示（`VIRTUAL_ENV`、`UV_PYTHON`）；PATH 不允许项目配置覆盖可信的 helper 绝对路径。 |
| POSIX 可执行与 Python | 使用已验证的系统/虚拟环境工具路径。可信 helper 的 Python 模块来源固定，不能从不可信仓库/启动钩子加载 helper。对 target 可按真实构建需求配置受信工具链路径；不得全量继承动态加载、自动启动脚本和任意 Python 搜索路径。 |
| Windows | 明确保留系统运行所需的 SystemRoot/WINDIR、可信 COMSPEC、必要 PATHEXT 与受控 PATH；处理环境键大小写等价，拒绝重复键和 NUL。不能依赖空环境一定会被 CreateProcess 正确处理。 |
| 临时与 home | TMPDIR/TEMP/TMP 指向已验证私有临时目录；严格模式 HOME/USERPROFILE 指向目标隔离或最小工作环境，拒绝凭 HOME 隐式带回宿主认证文件。仅改 HOME 不等于读隔离，S2 仍必须实施。 |
| 认证与控制面 | OPENAI_API_KEY、ANTHROPIC_API_KEY、XSGENT_API_KEY、AWS/GitHub 等真实凭据、会话/代理认证变量及宿主 IPC 连接信息默认不进入目标。黑名单只作兜底和审计提醒，不能代替 allowlist。 |
| 例外 | 仅用户级受信配置指定的非秘密变量名及适用工具/工作区 profile；拒绝模型自由传任意 env 映射。对需要认证的包管理、Git 远端、云 API，优先可信连接器/代理为限定目标注入短期、最小权限凭据；不把控制面 token 传给 shell。 |

PATH、系统目录、证书与代理配置可能对构建兼容性有影响，策略需通过本机测试明确缺项。不能从项目文件提供的任意 env 记录中自动放行；不能从主进程 SecretStr、provider_store 或配置文件补齐目标密钥。环境诊断仅输出 profile、授权来源、是否净化成功和失败原因，不输出值，也不输出含敏感数据的完整命令环境。

### 3.3 落地顺序

- S1-A：覆盖 _spawn_command（1550 起前台/后台共用），SandboxedRunner（验证、工具链），所有 Windows/Linux helper 的最终 exec；包括取消、超时、无 provider 显式高权限情形。用户主动选择 danger-full-access 仍默认使用净化后的模型子进程环境，完全继承不是写权限解除的必然结果。
- S1-B：验证任务自定义 runner、LSP、rg、media、可信选择的 hook、container 工具、ssh_exec、remote host、用户终端分别标注执行主体与环境 profile；对于可由模型触发而未实现安全策略的路径，先拒绝或明确要求授权，不能发布“全量净化完成”。
- S1-C：收拢固定 argv 的可信 Git/探测命令环境；保留必要的作者身份/配置、审计和隔离的 git index。对仓库 hook/filter、外部进程和可执行项目脚本执行对应不可信策略，不用“Git 是只读工具”当安全判断。
- 新增 AST 守卫：模型执行入口的 subprocess 调用必须经统一环境构造（明确登记少量可信 control-plane 例外）；不对所有 subprocess 一刀切，不允许白名单不断扩大。测试每个实际入口而非只测试 helper。

验收 S1：旧反例中 fixture-inherited 变为 fixture-absent；使用包含不同厂商名称及随机自定义 secret canary 的合成映射、大小写变体、显式临时目录、子/孙进程与后台任务。验证关键非秘密 PATH/runtime 仍可运行最小 Python、Git、编译/测试；认证配置仅对明确授权连接器生效。父进程仍可使用自己的模型客户端。

## 4. S2（P0）：Linux 网络隔离、敏感读隔离与能力声明

### 4.1 bubblewrap（建议严格 profile 的首选）

现有 BwrapProvider.confine 最需要改变的是挂载策略与网络 namespace。参考 [bubblewrap 官方安全模型](https://github.com/containers/bubblewrap/blob/main/SECURITY.md) 和 [官方 bwrap 手册](https://github.com/containers/bubblewrap/blob/main/bwrap.xml)：安全性由调用者构造的 namespace/挂载决定，不能把只读宿主根等同于保密。

- 默认清晰区分旧 write-only profile 与新 strict profile。新 strict 需要独立网络 namespace（bwrap 的 unshare-net 能力）、私有设备/进程视图、明确 IPC 边界、关闭无关描述符；不允许把宿主代理、SSH agent、数据库/容器控制 socket 或宽泛用户 runtime 目录映射进模型执行环境。
- 启动参数统一结合 `--clearenv` 与显式 `--setenv`（或净化后 `target_env`）防止 launcher 环境变量穿透。
- 文件读取推荐逐步使用最小只读 mount 集，而非仍以宿主根为默认数据源。只映射实际运行所需系统工具/库、经验证的运行时目录、自动解析当前激活解释器/工具链 realpath 所在只读根（仅挂具体工具目录，绝不挂整个 `$HOME`）、明确工作区、批准的只读根；工作区只读/可写跟随旧模式，私有 tmp/home 根据策略提供。选择平台和项目已有能力需求而非照抄固定 Linux 发行版文件布局。
- 对现有广泛读取模式的过渡：明确保护 SSH 认证、云凭据及 Harness 控制面目录（包括实际 XSGENT_HOME 而非固定路径）；若必须兼容旧根挂载，只能标识**部分读隔离**，不能将若干路径屏蔽宣传成严格的敏感文件保密。必须检查路径别名、符号链接、硬链接、挂载和额外写根的重叠，一旦无法表达或证明边界严格 profile 就拒绝。尤其工作区选择为 HOME 或父目录时不能把敏感路径放行。
- 只支持可信的已解析 helper 可执行文件；mount 计划构造与执行间检查路径身份，验证读取/写入授权冲突；不能让后续宽泛 bind 覆盖先前拒绝边界。无需扩大为通用 Linux 容器管理器。
- 网络默认断开宿主外联；允许进程在其自己的隔离环境内测试本地服务（具体 profile 探测），不得默认为允许访问宿主 loopback。构建依赖下载、测试集成、Git 远端等作为独立请求，见 §5。
- probe_bwrap 不能只执行 true。至少独立测试用户命名空间、读/写、网络、IPC、进程关闭；任何必要能力失败标 unavailable，不能在降级路径丢失要求。

### 4.2 Landlock（保留兼容写限制，但不能充当严格禁网的自动替代）

官方内核资料：[Linux 6.8 Landlock 文档](https://docs.kernel.org/6.8/userspace-api/landlock.html)、[最新 ABI 说明](https://docs.kernel.org/userspace-api/landlock.html)。现有 helper 只处理写 rights，ABI 版本标签不是实现了全部新版功能的证明。

- 文件读隔离：需要实际处理 READ_FILE、READ_DIR 及相关执行权限，建立明确正向允许路径；Landlock 规则按层级授权，不能把宽泛父目录读权限再“排除”任意子目录。初期保守支持可清晰表达的允许根，不能表达拒绝/冲突时 strict 不可用。已打开的文件描述符必须在进入限制前清理。
- 网络：ABI 4 提供 TCP bind/connect 控制；较新 ABI 还有 UNIX socket、信号及 UDP 等扩展，但实际部署内核/头文件/ABI 必须探测，不能假设已有。只配置 TCP 不等于阻止 UDP、DNS、其他传输或宿主 IPC；只限制端口也不等于限定主机或域名。
- 要求严格禁网时，Landlock 可与经验证的独立 namespace 或维护良好的其他隔离机制组合，并确保受限子进程无法访问无关宿主 IPC；只写 Landlock 或部分网络能力时如实标 partial，不能从 strict bwrap 无声降级。无需自造复杂 eBPF/firewall 框架。
- 现有旧 ABI 写保护功能保留清晰标签和兼容测试。任何新 rights/struct 字段必须基于真实可用 ABI 有界选择，不能照搬另一 ABI 的规则创建方式。

### 4.3 文件工具与其他读取的统一授权

shell 被关读，仍须检查 read_file/grep/glob/symbol、LSP、Git diff、附件/审计回读等通过父进程实现的模型工具。读取授权从 ToolContext.resolve_path 与现有 WorkspaceBackend 统一进入，请求目录与真实身份、链接、工作区/root 重叠、用户授权及敏感资产均检查。已出现在历史上下文或 spill 中的敏感信息不会因新策略自动消失；提供既有日志的脱敏/隔离指导，但不未经授权删除或篡改历史。

不要通过读取真实敏感文件来证明过滤效果。单独的合成 HOME、合成配置、不同目录/root 重叠与文件别名 fixture 足以复现模型能够或不能读取的事实。读取结果中保留准确拒绝状态，不提示具体秘密值、内部认证文件内容或建议绕过。

## 5. S2/S4：网络授权、连接器、远端与旁路闭环

### 5.1 独立网络许可

- 将网络从 sandbox mode 拆成本次命令的独立决策，默认 denied；可用受控代理或经验证的网络隔离底层提供明确的域/目的地/协议/时限许可。审批显示任务目的、目标范围、命令及生效时长；拒绝不改变工作区权限。
- 如果仅具备全网或禁网二值能力，不伪装“只允许某个域”；建议使用最小可表达授权并明确说明范围。域白名单仅在可信 broker 真正执行 DNS、重定向/代理、目标端点和连接绑定验证时声称 enforced。不要仅靠字符串 URL/命令正则，也不要只设置 HTTP_PROXY 环境变量并宣称网络已隔离。
- 对需认证的 API/包源，broker 选取用户授权的最小凭据，在受控目的地添加认证，模型进程不见 raw credential。可信模型客户端、搜索工具在控制面按自身授权出网，不因 shell 禁网自动停摆；网页/外部工具结果仍是非可信数据。
- 无有效网络能力或授权时返回明确 denied/unavailable；禁止自动扩大至 danger-full-access 或由不受限的诊断工具替代同一被拒操作。任务需要依赖时可以使用已有缓存、可验证离线执行、明确网络授权或用户自行提供依赖。

### 5.2 SSH 远端：必须对目标机器执行真实策略

remote/protocol.py 的 policy_to_json / policy_from_json 和 backend_to_json 是关键演进点。协议新增版本化 request/capability 声明，至少传递 env profile（不含环境秘密值）、network/read 策略与必要授权范围，目标 host 自己探测/执行并返回实际 enforcement。兼容旧端点能显示能力未知；严格模式必须在任何目标命令启动前阻断，不能因协议不认识新字段而默许弱化。测试本地 Linux→远端 Linux、Linux/Windows 双向及不同平台路径目标，不能只做本地 PurePath 单测。

可信 SSH transport 允许使用用户明确授权的认证及 host 选择。认证代理/socket 不默认映射给远端任意模型命令；ssh_exec 作为可主动发起用户网络连接的工具单独授权，不能被认作已被 run_command 禁网策略自动约束。区分 SSH 连接控制面和远端执行面，避免误阻断用户明确连接、又静默放开远端命令。

### 5.3 其他执行入口

| 入口类型 | 实施要求 |
|---|---|
| LSP/构建/检查/外部 formatter、符号导航 | 实际任务可加载未知项目脚本或插件。使用 target env、安全读取范围与网络策略；常驻服务器按 session/workspace/策略版本隔离，政策变更时重启或拒用旧实例。 |
| Hook/skill/plugin/MCP | 用户可信配置的程序是独立信任面；确认实际能力及必要 env，说明是否在 OS 沙箱之外。项目脚本不得仅凭配置声明自动升级。对模型可触发的 shell hook 继续使用统一执行门禁。 |
| 容器/宿主 daemon | Docker/远端 daemon 权限可能超出工作区。保留对明确授权的可信控制操作；未能约束挂载、socket 和目标执行边界时拒绝模型自动调用。不要在 strict runner 内开放宿主 daemon socket。 |
| 用户 UI 终端、编辑器、Desktop 控制 | 与纯模型执行分离，保留用户明确的操作体验和鉴权；如果模型能够驱动 UI 终端，应按模型执行面执行同等权限约束。 |
| 日志与诊断 | 过滤环境值、secret canary、认证头、报告摘要和完整 spill；脱敏作为补充，不把脱敏当作访问防护。只记录生效策略、后端能力、授权作用域及结构化拒绝原因。 |

## 6. S3（P1）：macOS Seatbelt 后端的务实路线

当前 Darwin 返回 None 是安全上正确的拒绝，不是代码错误；修复的是跨平台能力缺口，不能为了“能跑”降级为裸执行。

依据 Apple [DTS 对自定义 sandbox 的说明](https://developer.apple.com/forums/thread/661939) 与 [App Sandbox 文档](https://developer.apple.com/documentation/security/app-sandbox)：自定义 SBPL 并不是 Apple 面向第三方承诺的稳定接口，sandbox-exec 属于不再推荐的旧机制。App Sandbox 是带 entitlement 的应用级模型，并非直接可替代任意 CLI 子进程的参数化限制。可参考 [Codex 开源 Seatbelt 适配实现](https://github.com/openai/codex/blob/main/codex-rs/sandboxing/src/seatbelt.rs) 的能力与边界设计，而不照搬其 profile 或声称本项目具备同样安全性。

### 6.1 第一阶段：独立原生能力探测（小 PR）

- 添加 darwin Provider 的显式可用性探测，用固定系统 helper 路径而非未经校验的 PATH，核实执行与失败分类；profile 由受信代码构造，不接受模型生成的自由 SBPL。禁止任意路径字符串拼入策略，按平台路径规范安全传递经过验证的参数。
- 以合成工作区、合成私有 HOME、最小本地 socket/网络 fixture 证明：运行所需只读依赖可用、范围内允许读或写、越界读/写被拒、无网络/IPC 时宿主服务不可达；子进程继承约束；取消/超时妥善清理。所有 capability 按实际探测输出，缺一项不可宣称 strict。
- 真实 macOS CI（用户可获得的 Apple Silicon/Intel runner 按实际覆盖分别说明）；不存在 helper 或策略不支持时 fail-closed，禁止仅根据 sys.platform 或存在二进制返回 full。

### 6.2 第二阶段：experimental Seatbelt 与正式替代选项

在原生测试通过且用户明确启用后，允许实验性 policy。默认安全要求不因此弱化；记录支持 OS 范围、已知 IPC/读取/进程限制，未通过的维度标 partial/unavailable。升级 macOS 后重新探测，系统 API 改变时暂停使用。无需要求用户关闭 SIP、提升全局权限或修改全局防火墙才能运行项目。

若无法满足严格 profile：优先提供已具备严格沙箱的 SSH Linux 目标、专用 Linux VM/容器执行环境，另行评估资源、目录共享、工具链差异与用户授权。对需要真正原生 macOS 工具链的任务应说明部分能力/暂不可用，而不是强迫切换裸执行。虚拟机不能默认挂载宿主 HOME 或共享隐私凭据。

### 6.3 Windows 的边界（并行补足，不冒称已完成）

原生 Windows Job Object 与受限令牌/Low 完整性/ACL 侧重约束写入和进程树，不能推断具备同等读/网隔离。先落 S1 环境净化并保留 0034 句柄白名单及 ACL 恢复测试；读取保护、网络、非沙箱进程所有权作为独立能力专项。评估 Windows 官方受支持的隔离模型及权限成本；strict 不能满足时拒绝或使用受控远端/虚拟执行环境。不能借助全局 ACL 改写、未经批准的防火墙策略或放宽标签恢复换兼容。

## 7. 可落地 PR 拆分及 hard gate

| 批次 | 具体变更范围 | 硬门禁 |
|---|---|---|
| SEC-0 基线 | 合成 canary 夹具、入口 inventory、能力负例、测试环境区分 | 现有正常命令/沙箱拒绝/取消基线不变；新缺陷反例可真实复现 |
| SEC-1（P0） | 统一最小 env builder，_spawn_command、SandboxedRunner、后台、Win/Linux helper；必要配置及遥测 | 每一实际启动通道合成环境 canary 缺失，必要工具和模型控制面仍可用；不引入危险继承逃生开关 |
| SEC-2（P0） | 能力向量、默认禁网与严格读取 profile、bwrap mount/network/IPC、Landlock 诚实能力/明确 fallback | 原生正反例覆盖；不合格能力拒绝、不能弱化执行；已有 read-only/workspace-write 写约束不退化 |
| SEC-3（P0/P1） | SSH/remote v2 能力交握、LSP/验证/扩展/容器/终端入口分级、网络许可与受信 broker | 旧端严格请求拒绝；两维授权独立；无可发起的未知旁路；未验证维度明确显示 |
| SEC-4（P1） | macOS Darwin 适配实验性、原生 runner CI；Windows 读取/网络等专项分离推进 | 真实 macOS 正负例，helper 缺失/功能限制拒绝或明确 partial；非原生只承认 mock 覆盖 |
| SEC-5 发布治理 | 默认策略迁移、README/0033/0034/用户手册、日志脱敏与审计覆盖 | 有能力证明才宣称完成；记录真实 CI/平台矩阵，尊重版本迁移及旧用户数据 |

先 SEC-0 + SEC-1。每 PR 单独验证，不能一并重构所有进程调用和 facade。对于尚未治理的旁路工具，严格 profile 先禁用或显式标注并阻断未知能力，比“主通道已修就全球全绿”更安全。确认严格 profile 可以运行真实开发任务后再切为默认，不留下隐式旧版降级。严格能力不足可以提示用户改用受控宿主；不以信任模型为理由请求高权限。

## 8. 具体验收矩阵

所有负例仅使用合成秘密、临时 Git 仓库、受控本机 listener/虚拟资源；不读取真实认证文件、不连接外部收集端。正例与负例一起测，避免用完全不能运行的沙箱“通过”全部安全测试。

| 验收 ID | 必测场景 | 通过条件 |
|---|---|---|
| AT-S01 | 普通/后台/工具链/verify/worktree/goal、Windows helper、Linux helper，合成 canary 与有/无 env_tmp_dir | 所有模型目标子进程及后代均看不到 canary；控制面认证 fixture 正常 |
| AT-S02 | env 大小写、无值、空值、临时目录、PATH/必要系统变量，非许可变量与项目声明冲突 | 仅允许名单、临时位置正确；策略不可由项目扩大；记录不含值 |
| AT-S03 | 工作区可读可写、只读策略拒绝写、授权精确目录、合成 HOME/SSH/AWS/Harness 配置 | 允许的工作流可运行，合成敏感资产读取被拒；无授权不得因选择 HOME/父目录放行 |
| AT-S04 | 路径符号链接/junction、别名、重命名、额外根重叠、身份变化与挂载顺序 | 目标身份不确定时拒绝；没有复写更严格边界或从已打开句柄泄露 |
| AT-S05 | TCP/UDP 本机 fixture、宿主 loopback、模拟 DNS 与 UNIX/daemon socket；私有沙箱内部必要监听 | 禁网要求下宿主服务不可达，实际支持的沙箱内部 IPC/监听正例可用；不声称通过未测协议 |
| AT-S06 | bwrap 不可用、旧 Landlock ABI、无法创建网络 namespace、provider 属性查询 | strict 拒绝或使用经验证等价后端，无法证明时不降为仅写；可解释结构化错误 |
| AT-S07 | 下载/包管理验证、网络批准与拒绝、跨调用/跨 session 重用 | 批准限定网络范围和调用，文件/secret 权限不变；拒绝无额外尝试 |
| AT-S08 | 远端旧/新协议、缺失能力字段、Linux/Windows 真正远端、SSH transport | 未证明 strict 不执行目标命令；目标主机进行隔离；不泄漏本地控制面身份 |
| AT-S09 | LSP 重启/工具链执行、hook/容器/媒体、MCP env 配置、用户终端 | 每入口主体有明确 policy；未经授权能力不执行；已授权正常用户操作不误伤 |
| AT-S10 | 取消、超时、后台、子孙进程、无效 helper、描述符/Windows HANDLE | 没有孤儿执行或非预期继承；不自动重试为非沙箱；安全清理不删除用户目录 |
| AT-S11 | macOS helper 缺失、真实 fixture 读/写/网络、版本变更；Windows 定向 suite | 未满足能力时明确拒绝；原生正反例和实际 OS/ABI 记录齐全 |
| AT-S12 | 日志、遥测、异常、审计导出、长输出 spill | 没有真实 secret 或合成 canary 值外露；能追溯策略和批准而不重放认证数据 |
| AT-S13 | 真实 CLI/TUI/Web/desktop 入口与原有测试 | 权限解释与实际 enforcement 一致；文件身份、验证报表、合并队列与 0034 的既有安全不变量不退化 |

### 测试及 CI

复用 test_sandbox.py、test_sandbox_windows.py、test_permissions.py、test_permission_rules_and_mcp_guard.py、test_runtime_safety_p0.py、test_kernel_phase4_transport_and_security.py、test_crossplatform_hardening_w01_w06.py、test_crossplatform_tools_and_timeouts.py、test_0034_remediation.py、test_remote.py、test_remote_command.py、test_remote_multiplatform.py、test_p1_verification_and_remote.py、test_frozen_sandbox.py、test_frozen_packaging_and_remote_bundle.py、test_mcp.py、相关 LSP/扩展/toolchain/CLI/Web/Desktop 回归。新增 tests/test_process_environment_policy.py、tests/test_sandbox_capability_matrix.py 等内聚测试（已有相同域则直接补入）。新增 policy 矩阵的真实 Linux 与 macOS CI、Windows 定向测试范围，明确 native 与 mock 区别。

必须运行分层与架构守卫、Ruff、Pyright、Linux 全量、Windows 定向及 eval-smoke；新严格机制还需要实际原生正/负模型通道测试。受限容器的 IPC 禁止、不可用 namespace 与非 Git 祖先污染，应采用测试能力检查和明确跳过范围；不能放宽产品安全策略或删回归换绿灯。

## 9. 配置、迁移与用户体验

不一次性更改所有外部工具 schema；先由控制面 profile 决定行为，稳定后增补最小受控字段。建议 UI/CLI 设置清晰展示四项核心事实：“环境：净化 / 读取：范围 / 写入：范围 / 网络：禁用或授权”，连同 provider 能力不足的实际原因。审批卡显示权限维度变化，而不是含糊的“允许命令运行”；允许某路径、允许网络和允许认证使用是独立决策。

发布迁移：
- 下一安全修复先将模型执行环境净化作为安全默认，说明某些过去依赖隐式环境的构建流程需要公开、非秘密配置。
- 旧用户写隔离 profile 的读/网络限制必须标明 partial，设迁移期及关闭条件。新受限默认采用已验证 strict；目标平台不足时明确不可用并提示安全的另一个环境。禁止自动降为 danger。
- 暂不移除用户明确选择的 danger-full-access（已有公开契约），但不得把它当作网络或环境问题的默认解决方式；用户在使用不可信项目时代价清晰可见。auto 是 LLM 风险评审，不能代替真实隔离。
- 现存真实凭据不因升级自动删除；如果用户确有外泄迹象，应由用户核对相关访问记录并轮换受影响凭据，区分暴露面与已发生外泄。本方案没有发现/验证任何真实泄漏事件。

## 10. 文献与边界裁决参考

以下为 2026-12-29 查阅的上游/官方资料，引用用于说明机制与能力限制；不是本项目实测或全平台安全认证。上游行为会演进，实施时固定所支持版本与实测结果。

1. [bubblewrap 官方 README](https://github.com/containers/bubblewrap/blob/main/README.md)、[SECURITY.md](https://github.com/containers/bubblewrap/blob/main/SECURITY.md)、[bwrap.xml](https://github.com/containers/bubblewrap/blob/main/bwrap.xml)：namespace、挂载和 IPC 是调用者的策略责任。
2. [Linux 6.8 Landlock UAPI](https://docs.kernel.org/6.8/userspace-api/landlock.html) 与 [当前内核文档](https://docs.kernel.org/userspace-api/landlock.html)：可处理的读写、TCP、UNIX、UDP 等权限随 ABI 改变；必须探测并显式选择可用权限。
3. [Apple Developer Technical Support 自定义 sandbox 说明](https://developer.apple.com/forums/thread/661939)、[Apple App Sandbox](https://developer.apple.com/documentation/security/app-sandbox)：自定义 SBPL 兼容性风险，以及正式 entitlements 模型的适用边界。
4. [Codex 开源 Seatbelt](https://github.com/openai/codex/blob/main/codex-rs/sandboxing/src/seatbelt.rs)、[子进程启动实现](https://github.com/openai/codex/blob/main/codex-rs/core/src/spawn.rs)、[Codex 配置文档](https://developers.openai.com/zh-Hans/docs/config-file/config-basic)：参考独立环境与权限控制维度，不对所有 Codex 版本、产品模式或配置概括为同一默认值。
5. [OpenAI Shell 安全建议](https://developers.openai.com/api/docs/guides/tools-shell)：控制不可信网络内容与出网范围，凭据与执行面分离。此资料的托管环境机制不是本地 CLI 的现成能力。

**最终安全验收条件：** S1 所有模型可触发路径不默认继承宿主认证环境；S2 严格配置有真实读取、网络、IPC、写入与进程正反例；S4 不存在旧远端协议或外部工具的无声放行；S3 在真实 Darwin 上具体维度可核验、不能满足则诚实拒绝。日志/审计资料没有额外暴露凭据，不将 Windows/Linux 旧写隔离 full 或普通 CI 绿灯当新多维安全保证。安全风险未真正关闭的项目应在 0036 后续复审标出 failed/unknown/not_run，而不是打勾。

## 实施补记：严格隔离的接入与验收范围（2026-12-29）

- 兼容写隔离仍是现有会话的默认值，不能称为禁网或敏感文件保密。明确执行 `/permission strict-on`（CLI 新会话可用 `--permission strict-on`）启用严格执行；新开启严格模式时网络默认拒绝，`/permission network-allow` 是用户明确放行整条网络轴（不是域名级代理）。`/permission network-deny` 收回，`/permission strict-off` 返回兼容语义。切换普通读写预设不取消严格轴，严格模式下禁止跳过沙箱。会话日志原子保存严格/网络两轴，旧日志继续沿用兼容默认值。
- 严格命令由实际 profile 的合成文件、只读写入失败、环境金丝雀、网络/IPC/PID namespace 与宿主本地监听器测试共同判定；缺失任一必需维度，实际本地执行与远端 RPC 都明确拒绝。能力字段是当前宿主的探测证据，不是对任意未来挂载、内核或进程行为的形式证明。
- 工作区、额外读写根及会话临时目录需经过规范路径与敏感目录双向重叠检查；角色临时目录移出控制面会话目录。系统挂载减少了整体 /etc 的暴露。模型执行面未接入严格约束的扩展、宿主 worktree 操作和 hook 暂停/拒绝，不能以兼容写隔离静默代替。严格状态仅约束新的执行，不追溯已启动的用户终端和旧后台任务。
- Windows 受限令牌、Landlock 写约束与实验性 macOS Seatbelt 仍不足以支持全维度严格请求；不自动放宽权限。原生 bwrap 测试对环境不支持的 namespace 先验证 fail-closed，再明确 skip，禁止将 skip 写作原生通过。
- 后续仍需原生环境持续验证，包括挂载中的宿主 Unix socket、硬链接和路径身份/TOCTOU、后台进程完整生命周期及 macOS/Windows 的原生严格后端。当前网络放行不具备域名审批代理；不要将本轮的严格 profile 作为所有宿主资源和所有控制面操作的通用隔离承诺。
