# 0033 跨平台确定性机制与平台适配收口实施及审核手册

> **历史审核基准与当前验收区分**：本手册的跨平台问题编号与测试方法保留；原基准不是当前 master 的状态。已追加 Windows 句柄白名单、环境净化、严格 Linux 原生 profile 测试和远端能力门禁；具体提交与验证覆盖见 [当前状态](../current-status.md)。macOS 仍是实验性后端、无真机完整验收；Windows 原生定向通过不代表全部边缘条件已验证。

> 状态：审核修订完成（基于 `b21af15` 逐项审校，按修订后顺序启动实施）
> 调研基准：`3ed2d49`；本手册随 06 代码提交 `e2a0950` 入库，2026-12-28
> 适用范围：Python ≥ 3.12；Windows 原生、Linux、macOS；本地与 SSH 远端工作区；CLI/TUI/Web/Desktop。
> 注意：本文提出工程目标和验收标准，不将尚未实现的能力宣称为已完成。Windows 06 补丁已通过本地审查与验证入库；不等同于全部平台适配完成，仍须按本文清单审核。

## 0. 结论与目标

xStreamGent 的主体 Harness 已完成文件状态单源、结构化执行结算、上下文与预算机制的收口。下一阶段不宜继续增加通用内核抽象，而应集中消除平台差异引起的不确定性。

**核心原则：内部数据统一、外部数据保真、操作域明确、平台差异在机制边界适配、能力不足时诚实降级。**

跨平台不是让所有系统表现得像 Linux，也不是借 Windows 兼容之名降低权限要求。上层 Agent 只需理解稳定的工具语义、当前执行环境和结构化事实；底层承担编码、文件身份、路径、进程、IPC 和沙箱的确定性细节。

本方案目标：

1. Windows/Linux/macOS 上相同语义的工具具有一致的契约，不要求底层实现一致。
2. 本地与远端路径、环境、权限和进程所有权不会相互混淆。
3. 用户文本与文件属性不因平台转换无意损坏；应用自己的持久化格式可重复读取。
4. 主动取消、超时、输出超限、异常和崩溃都有明确的清理责任和可审计结算。
5. 真实平台能力、限制、已有回归覆盖和发行产物验证可见；不把模拟测试等同于真实平台验收。
6. 按可独立合并、可回滚的补丁实施，不引入大型 PlatformAdapter、VFS 或额外事件总线。

## 1. 当前状态及证据分类

| 项目 | 已有实现 / 基准证据 | 未完成或需验证 |
|---|---|---|
| 工具运行时 | ToolRuntime + ToolRegistry + ToolResult；前台子进程有界采集；后台独立字节/日志预算与会话归属 | Windows 标签清理尚未覆盖所有终态；工具链中存在重复进程帮助函数 |
| 文件状态 | FileStateTracker + WorkspaceState；摘要、磁盘版本、读取范围、上下文可见性；同 tick 快速判定补强 | Windows ctime 语义、跨卷及网络文件系统时间精度；完整属性保真 |
| 文件写入 | 共同原子替换入口；同步失败中止；提交前版本复核；有界编辑读取 | write_file CRLF 重复转换、BOM/编码策略、共享冲突及 ACL/链接语义 |
| 沙箱 | Linux bwrap/Landlock；Windows 受限令牌、Low IL、NTFS ACL、Job Object；Windows 明示 partial | 标签原始状态、重叠目录、异常恢复、Win32 API 错误和实际能力探测 |
| 远端 | SSH 宿主、RemoteWorkspace、结构化结果、平台标识 | 远端路径仍可能经过本机 Path.resolve；工具描述的 shell 方言可能按本机生成 |
| 桌面 | 独立服务、托盘、WebView2、PyInstaller/NSIS、Windows IPC | 可选 ConPTY 依赖和实际冻结 exe 的持续验证 |
| 验证 | 基准 CI 四项通过；Windows 144 passed / 12 skipped；另有 54 项本地模拟测试通过 | macOS、真实双向 SSH 与不同文件系统不是现有 CI 的充分覆盖 |

已在隔离环境复现的现象：完整性标签按精确目录计数，父子重叠时会独立恢复；未登记目录也可触发 Medium 恢复；通用授权入口未沿祖先目录分量校验 junction/reparse point 且 `permissions.py`/`tools.py` 常规路径解析未统一拦截；Linux 上模拟 Windows 远端注册表会把远端路径本地化；后台采集不能正确还原 CP936 中文字节。以上是源码行为和受控模拟，不是实际 Windows ACL 越权攻击证明。

### 1.1 06 补丁纳入状态（`e2a0950`）

补丁基于 `3ed2d49`，本地完成审查、Lint、Pyright（零错误）以及适配相关回归。CI 扩展了 Windows 桌面、终端、冻结与工作树接管测试；真实 CI 状态以本手册所在提交的 Actions 为准。下表是代码覆盖核对，不是待办关闭声明。

| 审核议题 | 06 已覆盖或增强 | 尚待审核/实施 |
|---|---|---|
| XP-01 | Win32 API 明确签名、LockFileEx、同根引用计数、先终止 Job 再清理标签/私有临时目录 | 原始 IL/ACL 的事务记录与准确恢复、祖先/后代根冲突、PID 创建时间纳入标签持有记录、所有异常终态回收 |
| XP-02 | 进程查询/句柄封装收口，ConPTY 读背压、增量 UTF-8 输入与异步写队列（输入队列有界，读取回调有背压） | 前后台、验证器、洪泛/取消的统一进程生命周期和 Windows 标签恢复 |
| XP-03/04 | Windows 远端编辑器 PowerShell 模板，askpass UTF-8 与明确 CRLF；跨块终端输入保真 | 用户文件编码/BOM、write_file 全文换行转换和混合换行编辑契约；后台 OEM 输出 |
| XP-05 | 临时目录释放延迟的有限重试、桌面日志占用时安全降级 | 文件替换共享冲突、ACL/属性/文件系统证据完备性 |
| XP-06/07 | Windows 远端 editor_argv 使用远端 PureWindowsPath 语法及 PowerShell 安全引用 | RemoteWorkspace/ToolRegistry 整体 root 隔离、远端 shell schema、通用 junction 授权入口 |
| W06 | 共享/独占文件锁、锁失败显式拒绝、Win32 句柄签名、Win32 进程身份、桌面与终端回归 | 真实冻结 exe/安装包验证、pywinpty 发行策略、真实双向 SSH 和原生平台能力矩阵 |

**审核要求**：不要重复实现 06 已有薄层；需要改动时应收口现有调用方并验证。只有实际通过对应 AT 条目的真实平台或故障注入验收，才可以把议题关闭。

### 1.2 07 / W03 补丁审核状态

07 基于 `b21af15`，在后续 CI 修复之上应用。它优先实现本地用户文本严格 UTF-8/BOM 解码、已有文件编码与换行保留、禁止无证据覆盖、后台输出增量解码。审核补强包括：混合换行逻辑无变化不重新落盘，不能安全映射的整文件或跨行变更拒绝；单行替换插入多行时遵循原统一换行；BOM 之后的正文 U+FEFF 保留；旧文件超过读取上限时停止覆盖；后台发生有损解码或已输出非 ASCII 后切换编码时提示文本可能失真；修复 Windows CI 测试清单续行。

本阶段仍为部分覆盖：显式 CP936 用户文件读写入口、FileStateTracker 编码元数据、项目 EOL 配置、前台/后台/工具链/SSH 共用输出编码来源和不确定性、远端写入一致性、真实 Windows 各 shell 和文件系统验收尚未完成。AT-01/02/09 不得因此全部关闭；CI 通过也不等同于全平台实际验收。

### 1.3 综合 W01–W06 补丁（本地候选，尚未通过真实平台验收）

第二份 07 补丁仍以 `b21af15` 为基线，包含前一份 W03 的实现；合并时保留已审查的 `5b67d49` 修复，避免 BOM、换行、超限和 CI 续行回退。下表记录增量及限制，不能据此关闭 AT。

| 阶段 | 此次新增或审核补强 | 阻塞/剩余验收 |
|---|---|---|
| W01 | 全局事务锁、先记后改、同根引用、父子重叠拒绝、PID 创建时间、目录身份校验、未登记不恢复、设置失败保留凭证、损坏/旧版未知记录拒绝、非 Low/Medium 原级别拒绝 | 仅保留有效级别，尚未逐字节保留完整 Mandatory Label ACE 的掩码/继承标志和无显式标签状态；真实 NTFS 权限、错误诊断、崩溃恢复、目录身份和不同卷必须验收，不得宣称 ACL 完整恢复。旧版 .pids 需在升级前结算 |
| W02 | 前台/后台/工具链统一终止树和整段输出解码；仅进程退出已确认时调用标签清理；后台出口与洪泛收口；超时回收设置有限期限 | 终止失败、taskkill 与 Job 所有权、取消竞态、远端输出、cleanup 失败的结构化状态仍待验收 |
| W03 | 保留 §1.2 全部加固 | 流式与整段解码不同策略，显式编码入口及统一来源仍未完成 |
| W04 | Windows 仅明确共享冲突 32/33 有限重试，重验权限/路径/版本；新建文件 Windows no-clobber rename/POSIX hardlink 直接发布已同步临时文件；不支持即失败，不落不完整目标 | ACL/ADS/hardlink 属性保真、平台实际文件系统兼容性、非协作写者 CAS、数据/目录 crash durability 尚待明确 |
| W05 | 远端 registry 跳过本机 resolve，shell schema 随远端系统，RPC root 直接使用 hello 字符串，本地目标和额外/授权根检查 junction | 真实双向 SSH、路径词法与设备/ADS 等边界、完整授权协议仍需专项 |
| W06 | 冻结版缺 pywinpty 提示诚实降级，结构化运行环境诊断 | 诊断不等于 Low IL/ACL/Job/ConPTY 实际可用；冻结 exe/安装包与 macOS 真实验收仍未开展 |

W01 是合并后的优先审核项：明确事务日志的访问控制与异常结算；至少通过原标签精确恢复、崩溃注入、重叠目录、路径替换和实际 restricted token / Job Object 的 Windows 验收，再评价是否达到发布条件。

## 2. 跨平台的十二类风险清单

| 编号 | 风险领域 | 硬性工程要求 |
|---|---|---|
| CP01 | 文本编码 | 应用数据明确 UTF-8；用户文件识别 BOM/声明编码，无法可靠解码时停止写入；展示允许降级但标明 |
| CP02 | 行结束符 | LF、CRLF、CR、混合及无末尾换行；未修改行与原末尾字节保真；禁止无依据的全局换行转换 |
| CP03 | 路径语法 | 按操作域选择本地 Path 或远端纯路径语义；处理 drive-relative、UNC、根路径、绝对段覆盖 |
| CP04 | 文件名与长度 | Windows 设备名、非法字符、尾点/空格、长路径；失败明确，测试中文路径、空格和深目录 |
| CP05 | 大小写/Unicode | 不能通过 lower/casefold/NFC 全局合并身份，实际比较能力由文件系统决定 |
| CP06 | 文件类型/链接 | symlink、hardlink、junction/reparse point、ADS、设备、FIFO、socket；拒绝非普通文本入口；授权目标真实 |
| CP07 | 文件锁/替换 | 先关闭句柄、同步成功、复核版本、原子提交；共享冲突有限重试且每次重验版本；失败保留原件 |
| CP08 | 元数据/时间/权限 | mtime/ctime 等因平台及卷而异；不把相同时间戳当绝对证明；ACL、执行位与文件属性按契约保留 |
| CP09 | Shell/环境 | 明确执行方 shell，内部调用优先 argv；PATH 分隔符、环境变量、CWD、可执行文件查找各自处理 |
| CP10 | 进程生命周期 | 对进程树拥有明确生命周期；返回码、取消、超时、输出截断和清理失败独立表达 |
| CP11 | IPC/异步/时钟 | 区分 Windows 管道/Proactor 与 POSIX fd/PTY；并发排空管道；超时用 monotonic，事件时间用 UTC |
| CP12 | 构建/发行 | 需要验证真实冻结产物、动态模块、DLL、静态资源、helper、依赖与安装环境；不能仅依赖源码 CI |

## 3. 架构方向：按边界收口，不新增巨型适配层

```text
Agent / Loop / Budget / Context                    ← 不感知底层实现差异
             │ ToolCall / ToolResult / SecurityGate（现有稳定契约）
             ▼
确定性机制：
 File IO + FileState       WorkspaceBackend       Process execution
 编码/换行/原子提交         本地 / 远端             spawn / drain / stop / reap
             │                      │                      │
     本地文件系统 API          SSH host 事实权威          已有 SandboxProvider
                                                        ├─ bwrap/Landlock
                                                        └─ Windows ACL/IL/Job
             │
     Windows 低层 Win32 辅助、POSIX 标准库、独立 PTY/ConPTY、桌面运行壳
```

### 3.1 模块映射（建议按实际代码调整名称）

- 保留 `agent/kernel/tool_runtime.py`、`agent/kernel/security.py`、`agent/kernel/workspace_state.py`：不新增平行工具协议、权限引擎、缓存表。
- `agent/tools.py` 内当前的有界读取、原子写辅助可按职责迁移到一个小型文件 I/O 私有模块；`FileStateTracker` 只维护事实与摘要，不负责选择编码或业务编辑。
- `winconsole.py` 已存在，适合 Win32 控制台、句柄、锁、进程身份等底层薄封装；其依赖维持标准库，不导入 Agent。其他通用子进程机制可迁移至小型 `agent/process_runtime.py`（暂拟名）。
- `agent/sandbox_linux.py` 现有公共 policy/provider 契约同时被 Windows 使用。短期保留接口与导入兼容；将来有真实必要才考虑把跨平台契约移到名称中性的文件，不做无价值大迁移。
- `remote/client.py`、`remote/registry.py`、`remote/host.py` 与已有 WorkspaceBackend 是远端操作域，不创建第二套 RPC。
- `terminal.py` 的交互终端属于用户自己的操作，不等同于 Agent 沙箱执行入口；不要因为统一进程辅助函数就改变其授权语义。
- `desktop/`、`packaging/windows/`、`scripts/build-windows.ps1` 维持壳与发行的职责。

### 3.2 公共不变量

- 文件身份、原始字节/摘要、交付行范围、当前上下文可见性是不同的事实。
- 执行结果、输出完整性、验证覆盖、实际副作用、清理结果分别记录；不得用 exit 0 掩盖截断或清理失败。
- 在正确的主机和权限范围内操作；未经可信授权不得扩大根目录或把危险模式作为默认降级。
- 允许内核内部直接协作；只有确实有两个实现，才提取接口。不要为模拟测试新造生产抽象。

## 4. 第一阶段（P0）：安全与数据保护不变量

### XP-01 Windows 沙箱完整性标签与 ACL 生命周期

**现状定位**：`agent/sandbox_windows.py`、`agent/sandbox_windows_exec.py` 的 `_run`、`acquire_integrity_label`、`release_integrity_label`、`restore_labels`、`_il_lock`；`tools.py` 的 `_restore_windows_labels`。

现状风险：精确路径锁只保护同一目录，不能处理父子目录重叠；以 PID 代替完整进程身份会受到 PID 重用影响；记录在设置 Low 之后写入，崩溃时可能留下未记录修改；恢复时固定 Medium 而非原始安全状态；清理入口多且不完整。

**实施步骤（独立补丁）**：

1. 统一获取已校验的可写根，在解析前识别联接和其他不支持的 reparse point。记录原始路径、真实目录身份及规范路径；拒绝危险根和不可证明的父子关系。
2. 短期优先采取保守的重叠策略：同一个根并行持有可计数；跨进程的祖先/后代重叠操作序列化或明确拒绝，避免复杂的递归覆盖合并。按确定顺序持锁；不可只按字符串前缀判断祖先。
3. 通过 Win32 API（`GetNamedSecurityInfoW(..., LABEL_SECURITY_INFORMATION, ...)`）读取原 Mandatory Label RID（单个 `DWORD`：Low/Medium/High/无显式标签），不做通用 DACL 快照与 diff；capability SID 写 ACE 按独立 SID 精确移除，不解析本地化 icacls 文本猜测结果。
4. 持久化事务记录先于实际修改（同目录原子写入并 `fsync`）。记录稳定操作 ID、目录身份、持有者 PID 与创建时间、原标签 RID、进度与恢复结果。记录存于受保护的应用私有目录，拒绝低完整性子进程篡改。无记录或身份不符时不得擅自恢复 Medium。
5. 状态机精简为 3 态：`ACTIVE` / `RESTORED` / `RECOVERY_REQUIRED`。恢复前验证目录未换身份；必须处理操作中途 crash、日志写入失败、恢复失败。恢复失败不得提前删除凭据，保留可诊断记录供启动恢复检查。
6. 退出时先确保受控进程树完全终止，再释放 ACL/IL 占用与私有临时目录；在独立 finally 清理句柄，清理某一资源失败不得阻断其余资源回收。禁止用固定权限覆盖未知用户原始状态。
7. 覆盖前台、后台、自动后台验证、命令超时、取消、输出超限、宿主断连、helper 失败和启动恢复。保留 Windows enforcement=partial 的诚实语义，不暗示网络与读隔离或完整 OS 安全边界。
8. 能力探测包括 Windows 版本、实际文件系统、ACL 支持、受限令牌/Job 能力、必要系统工具。验证失败时拒绝受约束命令，不能自动升级到 danger-full-access。必要时显示明确诊断和可选 WSL 方案。

**验收**：同目录 A/B 任一退出不中断另一持有者；父子重叠不互相恢复；未登记目录不改标签；原 Low/Medium/非预期标签按事务恢复或安全拒绝；模拟从设置到日志写入之间失败、恢复失败、PID 重用、路径被替换、拒绝访问、强杀后重启；真实 Windows NTFS 临时夹具验证原始 ACL/IL 与清理前后一致，不在真实用户工程中注入故障。

### XP-02 统一进程树所有权与回收

**定位**：`agent/tools.py`、`agent/background.py`、`agent/toolchain/runner.py`、`agent/ssh_tool.py`、`agent/search_tools.py`、`extensions/builtin/{container,media}.py`、`remote/host.py`。

1. 提取现有重复的 spawn 参数、输出采集、终止与等待函数，保持现有 ToolResult 和 CheckRunner 接口。先迁移工具链 runner，再逐个迁移调用点；禁止再次复制同名 private helper。
2. 把执行会话、工作区、策略与终态清理钩子（如 Windows 标签释放）直接绑定到进程句柄生命周期，避免 `background.py` 等调用方漏调。后台保留长期运行策略和环形缓冲，不强行套用前台退出模型。共享底层有界采集与安全终止机制，而不是共享一个庞大 Job 类。
3. POSIX 使用单独进程组；Windows 对受控进程优先使用已存在的 Job Object 能力，明确定义句柄所有权、继承策略和关闭顺序；taskkill 为经验证的回退而非绝对保障。禁止杀未经验证的 PID，必要时确认创建时间。
4. 同时排空两个输出流，使用字节上限和独立的总输出保护。超限/取消/超时后继续有限排空，避免 wait 由于管道背压阻塞。清理必须有 deadline；若不能确认副作用已结算，结果 UNKNOWN/已有 pending_settlement。
5. 把输出完整性、明确的退出状态和清理异常传给 ToolExecMeta/RawExecution/后台完成事件；不把超限部分输出当完整 pytest 结果；旧远端协议未知处理不变。
6. 利用已有后台 job session/workspace 所有权边界，模型只能管理获授权任务；可信 UI 可保留全局管理。后台退出清理要独立于回调和 UI。

**验收**：成功/非零/拒绝/超时/取消/输出洪泛/长单行/异常清理/子进程嵌套；Windows 与 POSIX 各运行真实无害 fixture；跨 session 禁止查看/结束；杀父进程后无延迟写入；真实 Windows helper 退出后没有残余标签和子进程。

## 5. 第二阶段（P0/P1）：文本与文件写入保真

### XP-03 编码契约

分清三种文本，不能统一用一个“自动判断编码”的函数：

| 对象 | 默认策略 | 遇到不可解码内容 |
|---|---|---|
| xStreamGent 自有 JSONL/JSON/Markdown、RPC | 明确 UTF-8、无 BOM，固定协议换行（LF） | 表示协议/数据错误，不静默替换 |
| 用户工作区文本文件 | BOM/显式编码优先；无声明优先严格 UTF-8；需要时接受明确指定的 CP936/GB18030 等 | 未知/二进制明确报告；不猜测后覆盖 |
| 命令/日志输出 | 根据已知子程序/远端协议选择编码；UTF-8 优先在合理场景适用；Windows OEM/代码页回退是展示策略非文件编辑策略 | 安全可控的替代符显示，标记有损/截断；证据解析不把有损输出认定为可靠完整 |

实现建议：

- 现有 `_read_regular_file_bounded` 负责有界普通文件字节读取；如要支持多编码，拆为读取原始 bytes 与只在明确策略下解码两步，摘要始终基于原字节。
- 小型内部值对象（名称随项目现有惯例）记入 `FileStateTracker` 元数据，包含 encoding、BOM、newline profile、digest、observed version、lossless。`edit_file`/`multi_edit` 仅在 `lossless=True` 且编码明确（BOM 或显式指定）时按原编码回写，否则显式拒绝写入；没有证据的猜测不作为写保护依据。
- BOM 检测顺序避免 UTF-32 与 UTF-16 前缀冲突；解析 BOM 与文字数据分开；禁止把 BOM 变成正文字符或重复写入；不能解码时不使用 errors="replace" 后再编码写回。
- 操作模型仍使用 Unicode 字符串；对已有文件按原明确编码写入，不能表示的字符显式失败；编码转换必须明确用户意图。
- 前后台、工具链与 SSH 输出共享流式解码策略。跨 chunk 维护增量 decoder，不能对每个 chunk 独立冗余猜测编码。stdout/stderr 各自状态；UTF-8 与 OEM 的选择要避免“先输出 UTF-8，遇到无效字节后整体改读另一编码”的无提示破坏。记录编码来源及 uncertain/lossy。
- 保持 GBK/UTF-16 等支持为有真实用户需求的输入能力，不引入无限候选编码检测器。可先支持 BOM 和严格 UTF-8；其余通过明确编码参数/配置按兼容性演进。

### XP-04 换行及全文写入、编辑行为

关键例子：在 Windows 上执行 `content.replace("\\n", os.linesep)`，若输入原本已有 CRLF，会形成 CRCRLF；反之无依据地把文件全部转 LF 会造成 Git 大面积 diff。

**契约**：

- 读取展示可投影成 LF；版本、字节摘要和编辑来源仍对应原文件内容。
- edit_file/multi_edit 仅改变匹配目标。匹配可基于规范化逻辑行，但需映射到原字节/原文本位置；未修改区域、末尾有无换行、BOM、混合换行须保持。对无法安全映射的混合换行，明确拒绝或要求具体策略，不能强制全文件转换。
- write_file 创建新文件：默认 LF（输入明确携带原始 CRLF 时保持原样，不再机械二次转换）；如需遵循项目约定，仅做轻量 `.editorconfig` `end_of_line` 支持，不手写完整 `.gitattributes` 规则解析器。
- write_file 覆盖已有文件：保持既有明确编码及换行约定。如为混合换行/存在复杂转换，只有用户明确选择全文改写/换行策略才允许相应改变；不得声称文件其余字节不变。
- 成败以字节、摘要和真实替换动作判断；无变化不重新写入，不无意义改变文件版本或 ACL。Git diff 应仅展示语义变化。
- Git 项目可以用 `.gitattributes` 明确文本 EOL、二进制文件规则和必要的 working-tree-encoding。不要改变用户全局 Git 配置，不要替用户重归一化全仓，除非单独批准。

**验收 fixture**：LF、CRLF、CR、混合行、无末尾换行、空文件、中文+emoji、UTF-8 BOM、UTF-16 BOM、明确的 CP936、未知编码/损坏字节；横跨分页和 chunk 边界。断言预期 bytes、BOM、digest、未编辑区域、版本、拒绝后原文件完好。特别断言已是 CRLF 的输入不出现 CRCRLF。

### XP-05 文件替换、异常与资源边界

- 继续复用同目录临时文件 + 同步成功 + 提交前版本与真实路径复核 + 原子替换。现有乐观复核不是对非协作外部写者的 CAS；文档不得过度承诺。
- Windows 杀软/编辑器可能以不支持 delete sharing 的方式打开文件。识别明确的暂时 sharing violation；最多数次短退避，每次重新核验版本、真实文件身份、权限与目标仍一致；遇到明确权限拒绝或外部修改立即失败。不可通过删除旧文件再复制作为退路。
- 新建文件如需严格 no-clobber，应使用系统能保证“不存在才创建”的原语；平台无法实现时明确降级/拒绝，不能把 exists + replace 说成严格无竞争保证。
- 保存尽可能必要的文件属性（POSIX mode 等）；Windows 第一版继续使用 `os.replace` + 共享冲突有限重试，并诚实记录其不保留目标文件自定义显式 NTFS ACL 的局限，仅在有明确需求与实机夹具后再引入 `ReplaceFileW`。对 hardlink、ADS、特殊文件定义明确拒绝或降级行为。
- 所有实际加载（read/edit/preview/diff/摘要/远端）应有容量与特殊文件检查。避免只限制渲染字符却无界读内存。新建文件内容、编辑结果扩张与输出留底也需合理上限；失败写入应清理临时文件。
- FileStateTracker 以原始内容摘要为兜底。Windows st_ctime 不等价 POSIX 元数据更改时间；20ms racy-stat 窗口只是局部优化，无法覆盖 FAT/SMB/NFS 等全部精度和缓存语义。不可信文件系统下优先禁用快速正文缓存/重新计算摘要；禁止以固定任意窗口证明绝对一致。
- 验证候选快照继续包含内容、执行权限、子模块、相关输入；读取不完整、枚举失败、权限变化无法核实则 UNKNOWN，不产生通过证据。

**验收**：注入 EIO/ENOSPC、锁定目标、失败 chmod/ACL、临时文件被占用、同戳异内容、并发删除/创建、符号链接或目录联接变化，以及大文件/特殊文件拒绝。测试保留原文件、清理、合理 reason code，实际副作用如有不得谎称未写入。

## 6. 第三阶段（P1）：本地/远端路径与命令语义

### XP-06 明确操作域和路径身份

问题：`RemoteWorkspace.root` 当前以本机 Path 构造，`build_remote_registry` 再经本机 ToolRegistry 的 resolve 可能污染远端根；将分隔符机械 replace 同样不是路径语义转换。

实施：

1. 由远端 hello 返回可信的 root、os、路径语法与 shell 方言，绑定连接和工作区身份；只在远端宿主做真实路径 resolve/stat/授权。
2. 本地用 Path；远端纯字面运算按目标平台选 PureWindowsPath/PurePosixPath（或保留经验证的原始远端路径字符串）。对远端不得调用本机 exists、resolve、stat、expanduser、abspath。PurePath 是语法工具，不是安全校验。
3. 使用已有 WorkspaceBackend/RemoteWorkspace 承载远端 stat/list/read/exec/显示路径；尽量只改跨域调用点，避免全仓换类型。给 `build_default_registry` 提供轻量的 `remote_os` / 跳过本地 `Path.resolve()` 入口供 `build_remote_registry` 复用，同时透传远端 shell 方言；本地专用 calculate 等不需要远端路径。
4. RPC 策略发出的 workspace_root 应严格等于可信远端 root；不同系统客户端不能把本机根、home、授权路径直接投射给远端。连接/根变化时使对应远端上下文证据失效。
5. 通用路径授权统一校验额外根、临时授权根、readonly roots 的原始 symlink/junction；Windows 路径中 `C:foo`、盘符切换、UNC、设备路径、ADS、尾点/空格、保留设备名、长路径在相应操作边界明确允许或拒绝。规范化后比较组件与实际文件身份，不使用 startswith 进行授权。
6. 大小写/Unicode 不全局 lower/normalize：大小写敏感目录、Linux 独立文件及 macOS Unicode 规范化语义不同；仅在明确知道卷/目录语义时消歧，必要时由宿主提供身份。禁止把两个真实文件合并为一个状态记录。
7. 远端 Windows 连接 Linux 的反向组合也验证；POSIX 文件名允许字面反斜杠时不要机械替换。若特定异构路径不支持，显式失败而非猜测。

**验收**：

| 客户端 | 宿主 | 样例 |
|---|---|---|
| Linux | Windows | `C:\\Users\\用户 名\\project` 不混入本机 cwd；读/写/列表/编辑器路径相符 |
| Windows | Linux | `/home/dev/project` 不混入 C 盘符；POSIX 路径保真 |
| Windows | Windows | UNC、盘符大小写、空格和中文；仅在支持的卷上启用沙箱 |
| Linux/macOS | Linux/macOS | 大小写差异、Unicode 组合字符、路径含字面特殊字符 |
| 所有组合 | 所有组合 | 越界、联接、绝对段覆盖、连接重建、根切换、授权撤回 |

先用 fake loopback 覆盖路径和策略序列化，再用真实 SSH Windows↔Linux 双向最小场景。模拟测试通过不能替代后一项。

### XP-07 Shell、环境变量和命令描述

- 业务工具优先 argv，不经过 shell；只有用户/模型明确需要 shell 语法才选择对应 shell。POSIX shlex 不适合 Windows cmd/PowerShell。采用实际执行方 shell 标签与提示词和工具 schema 一致。
- 区分用户交互终端偏好（Windows PowerShell 7/5.1/cmd）与 Agent run_command 的执行 shell；不能因用户打开 PowerShell 就宣称后台工具改用它。
- 工具内部的 Git/RG 辅助命令只接受已定义的只读形状，加输出上限；远端执行结果无法确认时 UNKNOWN，禁止盲重试可能已产生副作用的操作。
- 环境变量、PATH（pathsep）、HOME/TEMP/TMP、大小写、可执行文件查找、代理、CWD 按实际执行方处理。环境应为逐调用快照，不修改父进程的全局环境来模拟某个平台。
- Windows askpass 与冻结 exe helper 明确编码及精确换行（`write_text(..., newline="")` 避免 Windows 文本模式将 `\r\n` 叠加为 `\r\r\n`），不输出密码到日志；检查引号、路径含空格/中文、交互取消，保持凭据在既有边界内。
- 对 PowerShell EncodedCommand 等平台已有机制，仅使用固定受控模板和安全参数；不要将模型任意字符串插入高权限命令，不为 shell 方言另造通用翻译器。

## 7. 第四阶段（P1/P2）：锁、IPC、时钟、能力探测

- Win32 ctypes 调用统一明确声明 argtypes/restype，使用指针宽度正确的 HANDLE 与适当 WinDLL/错误码处理；区分 ERROR_ACCESS_DENIED 与进程已退出等语义。避免依赖全局 windll 签名的偶然状态。
- 复用 `agent/storage/locks.py` 等已有跨平台锁入口。Windows 文件锁与 POSIX flock 的共享/独占和等待语义分别落地；非阻塞获取失败必须由调用者处理，禁止未持锁继续改状态。锁范围、持有时间、退出释放、进程崩溃恢复均测试。
- IPC 保持 Windows 命名管道、POSIX UNIX socket；区分绝对路径长度、认证、权限、监听/连接失败、重连。Windows 默认 Proactor 支持 subprocess，不能无条件使用 POSIX add_reader/fd 行为。
- 可取消的 deadline、耗时及速率用 monotonic；外部持久化记录用带时区 UTC 时间。系统时间变化不应破坏超时或跨会话顺序；文件系统版本时间单独处理。
- Windows、Linux、macOS 和具体文件系统支持能力分别描述：探测失败不能自动高权限运行。没有原生安全后端的平台只能按既有策略 fail-closed，或提供用户明确授权的模式。WSL 是独立执行环境，不等同 Windows 原生。
- 冻结 exe 场景中 `sys.executable` 是应用自身，并不总是 Python 解释器；W06 前须完成全仓 `sys.executable` 调用点静态审计（区分内置子命令入口与 Python 脚本执行），避免递归启动 UI；multiprocessing 使用适配的 `freeze_support` 与实际入口验证。不要用“路径存在”替代可运行测试。

## 8. 第五阶段（P2）：桌面与发行物验收

定位 `desktop/app.py`、`desktop/service.py`、`desktop/window.py`、`terminal.py`、`packaging/windows/xsgent.spec`、`packaging/windows/launcher.py`、`scripts/build-windows.ps1`、`.github/workflows/ci.yml`。

1. 先明确 Windows 原生最低支持版本、Python 版本、x64/ARM64、NTFS/非 NTFS、是否支持网络卷、PowerShell 5.1/7、ConPTY、WebView2 和 WSL 的支持层级。初期只承诺实际验收的组合。
2. W06 前先明确拍板 `pywinpty` 发行策略：若作为发布版承诺功能，纳入 Windows 条件依赖、锁文件、PyInstaller 收集与可用性测试；若保持可选，冻结版本（`sys.frozen`）在 UI/报错中明确提示“打包版暂不支持内置终端”，不得再提示用户执行 `uv add pywinpty`。
3. 增加 Windows CI 的实际冻结应用 smoke（与常规源码快测拆分，可先对 release 或相关文件改动触发）：构建目录版 exe，检查静态资源和 DLL，运行控制台帮助、服务端绑定回环地址及身份校验、内部 sandbox/helper/askpass/regex-helper 分发、PTY 最小启动与退出（承诺支持时）。
4. 再检查 NSIS 安装、升级、卸载、非管理员、中文用户名/安装路径、程序目录有空格、WebView2 缺失降级、离线启动和旧状态文件恢复。卸载/升级保留用户配置、会话、凭据，除非用户明确选择清除。
5. 版本号、依赖锁、产物 SHA-256、签名状态写入发布记录。不得把源码测试从成功直接推断为安装程序、签名或 ARM64 可用。
6. UI 退出与服务保活策略不混淆 Agent 任务所有权；止损时仅结束经过 PID+创建时间及服务身份验证的本应用进程。日志轮转/删除遇共享冲突安全降级，不导致桌面无法启动。Windows 句柄/托盘/窗口重启需要真实运行验收。

## 9. 统一测试矩阵与发布门槛

### 9.1 最小平台矩阵

| 层级 | 频率 | 组合 |
|---|---|---|
| T0 静态与确定性单测 | 每次提交 | Ruff、Pyright、现有 layering/kernel contract、路径纯函数、编码与换行 fixture、事务故障注入 |
| T1 真实源码运行 | 每次提交或 PR | Linux + Windows runner；macOS 在增加明确支持承诺前补齐独立 smoke |
| T2 真实系统边界 | 平台相关 PR / 定期 | Windows NTFS + POSIX；文件锁、真实 Job/进程组、沙箱允许/拒绝、真实文件身份、PTY/IPC |
| T3 跨主机 | 远端相关 PR / 定期 | Windows→Linux、Linux→Windows、同平台 SSH；不依赖真实生产机器或长期凭据 |
| T4 发行产物 | 发布或打包相关 PR | Windows 冻结 exe 及安装包、CLI/Desktop/服务/helper 路由；干净测试环境、版本和资源可用性 |
| T5 Harness 真实任务 | 功能冻结里程碑 | 固定模型/设置/OS、固定任务与重复次数；记录完整用量、失败、验收和资源成本；先确认费用 |

T0/T1 快测保持原来测试规模，不为每种边缘组合复制整套业务测试。组合风险用定向参数化或最小真实 fixture 覆盖。平台专属失败不应通过新增永久 skip/xfail 掩盖；仅在确实缺少能力时说明特性和条件。

### 9.2 可直接建立的验收清单

| ID | 输入/动作 | 必须成立 |
|---|---|---|
| AT-01 | UTF-8/BOM、UTF-16LE/BE BOM、明确 CP936、不合法字节、emoji 横跨 chunk | 解码策略明确；严格读写保真；不可解码拒绝修改；展示降级有标识 |
| AT-02 | LF、CRLF、CR、混合、无结尾换行、多个替换 | 未修改区域 bytes 一致；无 CRCRLF；原 digest/新 digest 正确；diff 无噪声 |
| AT-03 | 文件名中文、空格、引号、大小写相异、Unicode 组合形式、保留名 | 不混合文件身份；合法名称可使用；非法/不支持名称明确拒绝 |
| AT-04 | `C:foo`、UNC、绝对段、目录联接、symlink、跨卷、网络目录 | 工作区身份正确；不因字符串欺骗越界；未知能力失败关闭 |
| AT-05 | 锁住文件、ENOSPC/EIO、外部同戳修改、特殊文件、大文件 | 有界执行；原文件保留；仅有限合法重试；结果与实际副作用一致 |
| AT-06 | 子进程树、取消、启动异常、超时、超长单行、洪泛 | 资源有界；避免管道死锁；终态与清理事实一致；后台隔离 |
| AT-07 | 并行/嵌套可写根、原始标签不同、helper crash/恢复错误/PID 重用 | 正确事务持有与恢复；无记录不擅自修改；异常可修复；真实 ACL/IL 验证 |
| AT-08 | Linux/Windows 双向远端、断开、根切换 | 远端路径和方言不本地化；不跨会话或主机复用授权；执行结果未知不盲目重试 |
| AT-09 | PowerShell 5.1/7、cmd、bash；不同 PATH、环境和 CWD | 内部 argv 正确；shell 选择与 schema 一致；中文输出不乱码 |
| AT-10 | IPC 冲突、锁获取失败、会话重放、系统时钟变化 | 无锁不写；重放完整；没有依赖可调时钟的超时；进程身份核对 |
| AT-11 | Windows 冻结 exe / CLI / helper / 终端 / 安装卸载 | 入口分发、依赖与资源可用；无普通控制台闪烁/递归启动 UI；安全清理 |
| AT-12 | 性能与用量覆盖 | 正常分页无无谓重复 I/O；成本/成功率有完整分母；未知缓存覆盖不当零；不得将 dry-run 视作真实模型收益 |

### 9.3 命令与 CI 检查

基准仓库命令（实际工作分支按现有 AGENTS.md 调整）：

```bash
uv sync --frozen --dev --extra cpp --extra web --extra langs
uv run ruff check .
uv run pyright
uv run pytest -q tests/test_layering.py tests/test_kernel_contracts.py
uv run pytest -q tests/test_unified_file_state.py tests/test_execution_boundaries.py
uv run pytest -q tests/test_resource_bounds_and_cache_reporting.py
uv run pytest -q tests/test_crossplatform_tools_and_timeouts.py tests/test_windows_adaptation_fixes.py
uv run pytest -q tests/test_remote.py tests/test_remote_multiplatform.py
uv run pytest -q tests/test_sandbox_windows.py tests/test_terminal.py tests/test_desktop_app.py
uv run pytest -n auto --dist worksteal -q
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
uv run python evals/run.py --strict-dry-run --filter py-edit-config,hard-large-output-triage,hard-compaction-long-context
```

Windows 真实发行物构建在 Windows 环境执行 `scripts/build-windows.ps1 -SkipInstaller`，先验证冻结目录版再决定是否构建安装程序。Linux 环境跳过 Windows 原生用例时记录缺口，不冒称验证了 Win32。

### 9.4 合并门槛与效能衡量

- P0：必须同时通过可复现的错误回归和真实受影响平台验收，新增/改变安全语义要有文档与失败码测试；真实路径、沙箱、进程清理不存在已知未结算副作用。
- P1：至少涉及入口集成回归及跨平台对照；非受影响平台行为不退化。
- P2：有实际发行物或运行环境证据；没有产物时作为明确未完成事项。
- 真实评测选三个现有 fixture，各版本相同模型及配置、小样本配对尝试（样本 3 次/任务为试点）；对所有尝试统计 token 成本，成功数为分母，零成功/缺用量为空。先经过用户确认的费用预算与模型凭据；CLI 预算不是硬账单上限。不要把 fake/dry-run、CI 或净行数用作成功率/性能收益证明。

## 10. 推荐 PR 顺序、依赖与停止条件

| PR | 内容 | 进入条件 / 依赖 | 完成判据 |
|---|---|---|---|
| W00 | 合并既有补丁与 baseline 记录 | 审查 06 与后续输入；去重冲突；不重复实现在用机制 | 最新 SHA、平台 CI、已覆盖/未覆盖标注；保持代码工作区干净 |
| W01 | XP-01 沙箱事务与真实清理 | W00；先在 `windows-latest` CI 确认 runner 对 Low IL/Restricted Token/Job 的真实权限 | AT-04、07 真实 Windows 通过；恢复失败可诊断、未修改原标签不会错改 |
| W02 | XP-02 进程管理薄层收口 | W01 约定 cleanup 契约，可先抽现有 helper 并保留兼容 | AT-06、07；前台/后台/检查统一清理入口，无重复树终止实现 |
| W03（前置优先） | XP-03/04 文本编码、换行保真与后台流式解码 | W00 完成后即可独立前置实施（零平台阻塞，立即消除 Windows CRCRLF 损坏） | AT-01、02、09；无 CRCRLF，未知编码不覆盖，前后台输出一致 |
| W04 | XP-05 文件替换与证据 | W03 统一字节/换行处理；W01 权限与身份契约 | AT-05、12；安全失败、版本准确、新冲突回归 |
| W05 | XP-06/07 跨主机路径与环境描述 | 明确远端协议与当前 host 能力；先 fake 再真实连接 | AT-03、04、08、09；双向异构路径/策略正确 |
| W06 | IPC/锁/桌面/发行物 | W00 检查已有 Win32 薄层；W01、W02 原生安全完成 | AT-10、11；冻结 exe smoke；安全降级与清理 |
| W07 | 冻结机制，真实模型与压力评测 | 以上关键阻塞解决、用户确认预算 | 真实成功率/成本/故障数据；只按数据选择进一步减法 |

**推荐实际执行顺序**：`W00 → W03（前置）→ W01 → W02 → W04 → W05 → W06 → W07`（保持稳定议题编号不变）。每个 PR 应独立提交，保留原有测试的意图，仅迁移故障注入点，不通过删除断言让 CI 变绿。出现重复机制时优先删除旧分支、迁移消费者；内部类可以变，外部工具语义、持久化格式、权限政策须有兼容或明确迁移。

**停止条件**：达到核心 AT 验收且跨平台真实测试不出现已知 P0，再冻结新机制；后续优化必须有可复现缺陷、成本/时延证据或新增真实平台需求。暂不新增通用插件框架、全量文件系统虚拟化、跨主机自动授权、任意编码自动检测、复杂调度服务或为了拆分而拆分大文件。尚不支持的平台能力明确公布，不为“全平台支持”降低安全约束。

## 11. 与后续方案合并的约定

- 本文以 XP-01～XP-07、W00～W07 和 AT-01～AT-12 作为稳定议题标识。新增设计可引用对应标识并补充，而不另造一套执行/路径/文件状态机制。
- 每份输入先对照最新 master 的实际实现，标明【已覆盖】【部分覆盖】【仍缺失】【冲突】。涉及已入库 06 补丁时，先对照 §1.1 的覆盖矩阵，不能将其所有变更自动等同于通过全部后续阶段。
- 合并时保留本文准确的安全不变量、验收及非目标；新方案若改变它们，需单独写明理由和新的回归。
- 本手册登记为设计 0033。后续材料应按稳定议题标识追加审核结论、实施提交与验收证据；避免重复编号或另造平行工程规范。

## 12. 官方资料（调研依据）

以下资料仅作为机制语义与风险依据，项目实现结论来自上述源码复审与隔离实验。

- [Python 3.12 io：编码、文本流、newline、EncodingWarning](https://docs.python.org/3.12/library/io.html)
- [Python 3.12 open：编码、newline 与独占创建](https://docs.python.org/3.12/library/functions.html#open)
- [Python pathlib：本地路径与 PureWindowsPath/PurePosixPath](https://docs.python.org/3.12/library/pathlib.html)
- [Python 3.12 os：stat、Windows ctime、rename/unlink 语义](https://docs.python.org/3.12/library/os.html)
- [Python 3.12 subprocess：argv、Windows 命令行与环境](https://docs.python.org/3.12/library/subprocess.html)
- [Python 3.12 asyncio 平台差异](https://docs.python.org/3.12/library/asyncio-platforms.html) / [subprocess](https://docs.python.org/3.12/library/asyncio-subprocess.html)
- [Python 3.12 tempfile](https://docs.python.org/3.12/library/tempfile.html) / [multiprocessing](https://docs.python.org/3.12/library/multiprocessing.html) / [time](https://docs.python.org/3.12/library/time.html)
- [Microsoft PowerShell 字符编码](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_character_encoding?view=powershell-7) / [Windows 控制台代码页](https://learn.microsoft.com/en-us/windows/console/console-code-pages)
- [Microsoft Windows 文件与路径命名](https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file) / [路径格式](https://learn.microsoft.com/en-us/dotnet/standard/io/file-path-formats) / [长路径限制](https://learn.microsoft.com/en-us/windows/win32/fileio/maximum-file-path-limitation)
- [Microsoft Reparse points](https://learn.microsoft.com/en-us/windows/win32/fileio/reparse-points-and-file-operations) / [CreateFileW 共享访问](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew) / [文件时间](https://learn.microsoft.com/en-us/windows/win32/sysinfo/file-times) / [文件系统能力对比](https://learn.microsoft.com/en-us/windows/win32/fileio/filesystem-functionality-comparison)
- [Microsoft Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects) / [WSL 大小写敏感](https://learn.microsoft.com/en-us/windows/wsl/case-sensitivity)
- [Git gitattributes：文本、EOL、working-tree-encoding](https://git-scm.com/docs/gitattributes) / [Git config：autocrlf、filemode、symlinks](https://git-scm.com/docs/git-config)
- [Apple APFS Guide FAQ：文件名与规范化](https://developer.apple.com/library/archive/documentation/FileManagement/Conceptual/APFS_Guide/FAQ/FAQ.html)
- [基准提交](https://github.com/MGter/xStreamGent/commit/3ed2d497ba6d5b4e266eeadd6c83760da0ac24ed) / [基准 CI](https://github.com/MGter/xStreamGent/actions/runs/52319881107)
