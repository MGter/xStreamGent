# 0001 沙箱与升权审批（设计稿，已实现）

日期：2026-12-20（M2 会话持久化完成后的修订）
状态：阶段 1 已实现（2026-12-20）；阶段 2 已实现（2026-12-21）；阶段 3 已实现（2026-12-26，实验性、默认关闭）。
本文是实现约定，阶段 2 的实际落地与少量澄清见文末“阶段 2 实现记录”，阶段 3 的落地见
文末“阶段 3 实现记录”与 [决策 0036](../decisions/0036-tool-pipeline-and-auto-review.md)。

> 以下为阶段 2 完成时的兼容写隔离设计（历史约定）；0036 后实际权限、strict/network 独立策略及当前平台边界以[使用手册](../usage.md#权限预设)与[当前状态](../current-status.md)为准。基础预设仍包括：`read-only` 下
> `write_file` 拒绝、命令可执行但写入被沙箱拒绝；`workspace-write` 工作区和 `/tmp`
> 内写入不再询问；`danger-full-access` 跳过沙箱与审批并放开路径限制。

## 1. 目标与范围

参考 DSH，把 xSGent 从“**审批代替沙箱**”改成“**沙箱先行，审批只用于越权申请和策略钩子**”：

- 普通工作区内的读写由沙箱放行，不逐次询问用户；
- 沙箱拒绝的越界操作，模型可以申请一次更宽的权限（带理由），由审批决定；
- 审批结果是 fail-closed 的封闭枚举，并留下可回放的审计事件；
- 权限状态属于会话，写入会话日志、可恢复、可重放；模型通过运行时上下文知道当前策略。

不在本设计范围内：

- 网络隔离（DSH 的 sandbox 词汇也不包含网络；bwrap 的私有 PID 命名空间只是挂载安全需要）；
- 多租户、Web UI；
- 首期不支持 macOS / Windows 沙箱，先做 Linux；
- 自动审批器（Auto review）首期不做，只在阶段 3 列一个方向。

## 2. 现状（M2 之后）

当前实现（`src/xsgent/agent/permissions.py`、`approval.py`、`loop.py`、`tools.py`、`cli.py`、
`session.py`）：

- `PermissionMode` 一个枚举同时混合“沙箱范围”和“审批策略”。`--permission` 只是进程级
  参数：恢复会话时不会读取上次的权限状态，默认值 `workspace-write` 会覆盖先前的选择；
  权限选择不写会话日志。
- 审批回调是 `Callable[[ToolCall], bool]`：`workspace-write` 下每次写文件/执行命令都
  问 y/n；`run_command` 只设置 `cwd`，shell 本身没有任何隔离；`read-only` 只能把
  `run_command` 整个禁用；`danger-full-access` 跳过所有审批并放开路径限制。
- 审批结果只有允许/拒绝两个布尔值，没有 `cancelled` / `unavailable` 失败语义，也没有
  审计事件。
- 文件工具的路径 fence 在 `ToolContext.resolve_path`，用 `Path.resolve()` 处理 `..` 和
  符号链接；这只约束 `read_file` / `write_file`，不约束 shell。
- 会话日志（JSONL）已有 `meta` / `message` / `usage` 事件，加载时忽略未知事件；没有权限
  或审批事件，也没有显式的 turn 起止事件。
- CLI 的 `--cwd` 解析成绝对路径后交给 `ToolRegistry` 作为工作目录；会话 `meta.cwd` 目前
  只用于展示和 `-c` 选择最近会话，并不决定恢复后的工具边界。

本机（2026-12-20）探测结果：

- `bwrap` 0.9.0 已安装，但非特权用户命名空间不可用：
  `bwrap: setting up uid map: Permission denied`（`unshare -Ur` 同样失败）；
- 内核 LSM 列表包含 `landlock`，`landlock_create_ruleset(NULL, 0, VERSION)` 返回 ABI 8。
- 因此 Landlock 后端不是纸面备选，必须真实可用；bwrap 探测失败时自动降级到 Landlock。

## 3. 目标模型

DSH 把权限拆成两条独立的轴，再用预设打包：

| 轴 | 取值 | 含义 |
|---|---|---|
| `sandbox/mode` | `read-only` / `workspace-write` / `danger-full-access` | 限制文件**写**
效果：只读（只放行 `/dev/null` 等必要 sink）、仅工作区及允许目录可写、不隔离 |
| `approval/policy` | `ask` / `never` | `ask` 交给应答者链；`never` 不询问，直接拒绝所有审批请求 |

内置预设：

| 预设 | sandbox | approval |
|---|---|---|
| `read-only` | `read-only` | `ask` |
| `workspace-write`（默认） | `workspace-write` | `ask` |
| `danger-full-access` | `danger-full-access` | `never` |

关键语义：

- `workspace-write` 下的正常写操作**不**每次询问：写工作区由沙箱允许；审批只在需要越过
  沙箱（升权）或策略钩子要求确认时发生；
- `read-only` 下 `run_command` 仍然可以执行（读、计算类命令不受影响），但文件写入由
  沙箱拒绝；`write_file` 的越界写入直接拒绝；
- 未启用沙箱之前（阶段 1），`workspace-write` 仍保持“写/执行必须审批”，不能因为拆了
  旋钮就提前放开；
- `never` 不是“自动允许”，而是“不询问、直接拒绝审批请求”；
- `allowed-once` 是唯一授权，只对当前这一次工具调用有效；
- `custom` 是派生值：两条轴的当前组合不匹配任何预设时显示为 `custom`，不能作为切换
  目标。

### 3.1 会话状态与事件

权限状态写入会话 JSONL，采用**轴事件为准、预设事件只做审计**的规则：

```json
{"type":"sandbox/mode","mode":"workspace-write","at":"2026-12-20T21:30:00+08:00"}
{"type":"approval/policy","policy":"ask","at":"2026-12-20T21:30:00+08:00"}
{"type":"permission/preset","preset":"workspace-write","at":"2026-12-20T21:30:00+08:00"}
```

- 重放时只由最后一条 `sandbox/mode` / `approval/policy` 事件决定有效轴；没有任何事件时
  回退到内置预设 `workspace-write`（`workspace-write` + `ask`）；
- `permission/preset` 只记录切换意图和审计，不参与投影；当前预设名永远由轴重新推导，
  所以事件被中断、缺失或审计被手工编辑都不会产生错误的权限状态；
- 切换预设时先追加实际变化的轴事件，再追加 `permission/preset`（如果预设名变化）。
  这样即使在两条事件之间崩溃，有效状态也已经是完整的新轴，而不是半套预设；
- 重新选择当前生效的预设不产生任何事件；
- 已知权限事件的取值不合法（例如 `mode` 不在枚举里）时，加载会话直接报
  `SessionError`，不静默回退到更宽权限；未知事件类型仍按现有行为忽略，保证向前兼容。
- `approval/asked` / `approval/decided` 事件同样只记日志，不进入模型 transcript。

### 3.2 CLI 与模型可见性

- `--permission` 仍是预设名，但默认值改为“未指定”：新会话用 `workspace-write`；恢复
  会话时沿用会话日志里的有效轴；显式传入时才切换并追加事件（即使选择当前值也不写）。
- `xsgent chat` 增加 `/permission`（无参数显示当前预设、轴和沙箱后端；`/permission <preset>`
  切换）。切换只影响**下一个用户回合**，不打断正在进行的工具执行。
- `/clear` 创建新会话时继承当前有效轴；若它不是默认值则写入新会话事件。
- 启动时 `danger-full-access` 仍打印警告；沙箱后端不可用时也要有明确提示。
- 模型可见的权限说明放在 system prompt 的运行时上下文里，每个用户回合重建请求时带上
  当前预设/轴/沙箱是否可用；不在会话 transcript 里伪造“用户说权限变了”的消息。
  升级/拒绝等结果通过工具结果文本告知模型。
- 当前预设的轴若为 `custom`，system prompt 只陈述两条轴的实际值，不谎称是某个预设。

## 4. 组件设计

### 4.1 权限状态与预设

`src/xsgent/agent/permissions.py`：

```python
class SandboxMode(StrEnum):
    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    DANGER_FULL_ACCESS = "danger-full-access"

class ApprovalPolicy(StrEnum):
    ASK = "ask"
    NEVER = "never"

@dataclass(frozen=True)
class Preset:
    name: str
    sandbox: SandboxMode
    approval: ApprovalPolicy

@dataclass(frozen=True)
class PermissionState:
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ASK

    @property
    def preset_name(self) -> str: ...   # 匹配内置预设则返回名字，否则 "custom"
```

`PRESETS` 保存上表三个预设；`PermissionState` 与预设之间的转换是纯函数。`Session` 持有
`permission: PermissionState` 并提供 `set_permission(preset_name)`：校验预设名、计算新轴、
按 3.1 的顺序追加事件并更新内存状态。`SessionStore.load()` 重放事件时折叠出有效状态。

阶段 1 的旧工具策略过渡规则（沙箱未就绪）：

- `sandbox=read-only`：有副作用的工具直接拒绝（与现在一致，不询问）；
- `sandbox=workspace-write`：有副作用的工具走审批服务（`approval=never` 时会得到
  `rejected`，等价于拒绝）；读工具放行；
- `sandbox=danger-full-access`：不请求审批，直接执行。

### 4.2 审批服务

替换现有布尔回调。`src/xsgent/agent/approval.py`：

```python
class ApprovalOutcome(StrEnum):
    ALLOWED_ONCE = "allowed-once"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    UNAVAILABLE = "unavailable"

@dataclass(frozen=True)
class ApprovalRequest:
    request_id: str                  # 服务为每次请求新发，用于配对审计事件
    session_id: str
    agent: str = "main"              # 预留子代理身份
    tool_name: str
    call_id: str | None
    reason: str | None               # 审计文本（升权时是 justification）
    display_reason: str | None       # 界面展示文本
    requested_mode: SandboxMode | None = None  # 升权目标；普通审批为 None

class ApprovalResponder(Protocol):
    async def __call__(self, request: ApprovalRequest) -> ApprovalOutcome | None: ...
```

`ApprovalService(session, responders)`：

- 策略在每次请求时从 `session.permission.approval` 读取；
- `request(req) -> ApprovalOutcome`，只有 `allowed-once` 表示继续执行；调用方对
  `rejected` / `cancelled` / `unavailable` 一律拒绝；
- `policy == never` 在任何应答者分发**之前**直接返回 `rejected`，不能被后来注册的应答者
  绕过；
- 应答者链按顺序调用，返回 `None` 表示“不负责”并继续下一个；第一个返回合法结果的应答者
  占位。没有任何应答者、全部返回 `None`、应答者抛异常、返回非法值，统一归为
  `unavailable`（fail-closed）；
- 请求以 `request_id` 作为独立标识，不用 `tool_call_id` 兼任审批 id；`call_id` 只用于把
  提示挂到已经流式展示的工具调用上；
- 请求字段**不复制**工具参数：审批界面应展示已渲染的真实工具调用（命令、路径），
  `display_reason` 只补充“为什么需要审批/升权”；
- 发出前追加 `approval/asked`，所有返回路径（含取消）追加对应的 `approval/decided`，包括
  `rejected`、`cancelled`、`unavailable`；任一审计事件写入失败都按 fail-closed 处理（不
  分发/不返回允许）；
- 任务取消（`asyncio.CancelledError`）时追加 `decided(outcome="cancelled")` 后继续抛出，
  取消后迟到的应答结果丢弃；
- 审批请求必须处于一个打开的 Agent 回合内：`Agent.run` 开始时打开、结束时关闭；空闲时
  调用直接拒绝且不写事件。暂不新增 turn 起止日志事件；进程崩溃留下的孤立
  `approval/asked` 不授予任何权限，重放时忽略即可；
- 首期只需终端应答者：在真正的终端里用 y/n 询问（默认拒绝，EOF/中断视为
  `unavailable`）；非交互 stdin 不注册应答者，因此得到 `unavailable`。以后可加 Web、
  ACP 等应答者；
- 明确不做会话级“以后都允许这个工具/路径”；只有 `allowed-once`。

事件示例：

```json
{"type":"approval/asked","request_id":"apr_3f9c...","call_id":"call_1","tool":"run_command","requested_mode":"danger-full-access","reason":"需要写入工作区外的构建目录","at":"..."}
{"type":"approval/decided","request_id":"apr_3f9c...","outcome":"allowed-once","at":"..."}
```

### 4.3 沙箱策略与 provider

每次工具调用解析一份策略：

```python
@dataclass(frozen=True)
class SandboxExecutionPolicy:
    mode: SandboxMode
    workspace_root: Path                         # 活跃工作区的真实绝对路径
    additional_writable_roots: tuple[Path, ...] = ()  # 首期留空，仅运行期授权
    session_id: str | None = None
```

- `workspace_root` 取**当前进程的 `--cwd` 解析结果**，与 `ToolRegistry` 现有的 root 一致，
  不取会话 `meta.cwd`。恢复一个在别处创建的会话时，权限边界仍以本次调用的工作区为准；
  `--cwd` 与 `meta.cwd` 不同可以在启动信息里提示，但不改变授权边界。这样不会因为“移动
  会话”而意外授权旧目录。
- 解析优先级：本次已批准的升权模式 > 会话 `sandbox/mode` 事件 > 内置默认。
- `danger-full-access` 不调用 provider，直接执行原始 argv。
- `additional_writable_roots` 首期没有 CLI/工具入口，只为将来保留；`workspace-write`
  接受它们，`read-only` 忽略它们。加入时必须已存在、是目录、非符号链接。

Provider 抽象：

```python
@dataclass(frozen=True)
class RunnerFailureRule:
    fatal_signatures: tuple[str, ...]      # 大小写不敏感的 stderr 子串，按行匹配
    allowed_exit_codes: tuple[int, ...] | None = None
    informational_lines: tuple[str, ...] = ()  # 先整行精确排除的无害信息

@dataclass(frozen=True)
class ConfinedArgv:
    argv: list[str]                         # 包装后的启动参数
    enforcement: str                        # "full" | "partial"
    denial_signatures: tuple[str, ...]      # 该后端自己的拒绝方言（不取并集）
    runner_failure_rules: tuple[RunnerFailureRule, ...]

class SandboxProvider(Protocol):
    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv: ...
    def describe(self) -> SandboxBackend | None: ...
```

- Linux 选择顺序 `bwrap` → `Landlock`，候选用一次功能探测（5 秒超时）决定，结果在进程
  生命周期内缓存；探测都失败时 `confine` 以 `SandboxUnavailable` 失败，**禁止静默无隔离
  透传**；
- `enforcement == "partial"` 表示旧 ABI 等只能限制一部分文件写效果；首期允许执行但要在
  `/permission` 和启动信息里显示“部分强制执行”，后续可加“只接受 full”的严格开关；
- 必须区分两类 stderr：**runner 失败**（命令根本没跑：基础设施故障）和**沙箱拒绝**（隔离
  生效、操作被拦）。先按规则匹配 runner failure，再匹配该后端的 denial 方言；
- 超时仍由现有 `run_command` 用独立进程组 + `killpg(SIGKILL)` 处理，与沙箱无关。

### 4.4 后端：bwrap 与 Landlock

**bwrap**（`src/xsgent/agent/sandbox_linux.py`）：

- 探测：用只读 profile 运行 `/bin/true`，非零退出或 stderr 出现 `bwrap: ` 即不可用；
- profile 参数：`--ro-bind / / --dev /dev --unshare-pid --proc /proc --die-with-parent`；
  `workspace-write` 再加 `--tmpfs /tmp` 和每个可写根（工作区 + 额外根）的
  `--bind <root> <root>`；然后 `-- bash -c <command>`；
- 只读模式下宿主文件树可读、所有写入失败（`/dev/null` 由 `/dev` 提供）；工作区根和额外
  根可写，`/tmp` 是命令退出即消失的私有 tmpfs；
- 私有 PID 命名空间让 `/proc` 看不到宿主进程，也避免 `/proc/1/root` 绕过只读挂载；网络
  不隔离；
- 拒绝方言：`read-only file system`（EROFS）；runner 失败规则：任意非零退出且某行含
  `bwrap: `。

**Landlock**：

- 启动 helper 模块 `src/xsgent/agent/sandbox_landlock_exec.py`，用
  `[sys.executable, "-m", "xsgent.agent.sandbox_landlock_exec", ...]` 作为 runner argv；
  helper 在自身进程里创建规则集、`PR_SET_NO_NEW_PRIVS`、`landlock_restrict_self()`，然后
  `os.execvp` 原命令（`bash -c ...`），限制随 exec 继承到所有后代；
- 不引入新依赖，用 `ctypes` 调 Linux syscall（`landlock_create_ruleset` /
  `landlock_add_rule` / `landlock_restrict_self`）和 `prctl`；
- 先探测 ABI 版本（无版本 syscall 或失败 = 不可用）；按 ABI 选择可处理的写类权限：
  `WRITE_FILE`、`REMOVE_DIR`、`REMOVE_FILE`、`MAKE_DIR`、`MAKE_REG`、`MAKE_SYM`、
  `MAKE_FIFO`、`MAKE_SOCK`、`MAKE_CHAR`、`MAKE_BLOCK`，以及高版本 ABI 的 `REFER`、
  `TRUNCATE`（设备 ioctl 视 ABI 和测试结果决定是否纳入）；只处理写类权限，因此读取范围
  不被沙箱收窄；
- 规则（`PATH_BENEATH`）：`read-only` 只允许 `/dev/null`（及必要的设备 sink）；
  `workspace-write` 允许 `/tmp`、工作区根和额外根；其它路径的写操作由内核返回 `EACCES`；
- 旧 ABI 缺少某些写类权限时报告 `enforcement="partial"`；至少要能限制常规文件写入，
  否则视为不可用；
- 拒绝方言：`permission denied`（EACCES）；helper 自身失败使用独立退出码（如 125）和
  以 `xsgent-sandbox: ` 开头的 stderr 行，作为 runner 失败规则；
- 限制不覆盖网络；进程可见性也不隐藏。

### 4.5 工具接入

文件工具（`read_file` / `write_file`）：

- 读策略保持现状：`read_file` 在非 `danger-full-access` 下限制在活跃工作区内；这与
  “沙箱只管写”是两件事，在 README 与系统提示词中明示。
- `write_file` 由**进程内路径 fence**（`resolve_path`，解析 `..` 和符号链接）精确约束，
  **不依赖 OS 沙箱后端**（即使宿主没有可用的 bwrap/Landlock，`workspace-write` 下仍可
  安全写入活跃工作区）：
  - `workspace-write`：工作区及额外可写根内直接写入，不再询问；
  - `read-only`：写入拒绝，返回统一标记；
  - `danger-full-access`：不做路径限制；
  - 越界/只读拒绝返回带标记的错误，如
    `[sandbox: file-write denied under read-only mode] <path>`，并附一句升权提示。
- `read_file` 不需要审批也不需要沙箱后端。

shell 工具（`run_command`）：

- 通过 OS 沙箱 provider 包装 argv（`bwrap ... -- bash -c <command>` 或 Landlock helper
  包装），在沙箱里执行，`cwd` 仍为工作区根；宿主无可用沙箱后端时 fail-closed，拒绝执行
  （获批升权至 `danger-full-access` 是唯一无沙箱路径）。
- `workspace-write` 下普通命令不再询问用户；写入越界由内核拒绝并返回标记。注意跨后端
  差异：`bwrap` 为 `/tmp` 挂载私有 tmpfs（退出即消失），`Landlock` 放行宿主 `/tmp`；
  且两者均不限制命令对宿主文件的读取。
- `read-only` 下命令仍可执行，写入被拒绝；不授予 `/tmp` 写权限。
- 保持 `stdin=DEVNULL`、30 秒超时、独立进程组清理和 20,000 字符输出截断。
- 捕获 stdout/stderr 分开以做分类（展示时仍可合并/先后输出）；分类**仅在非零退出时执行**，
  顺序为：`runner failure` 规则 → 该后端 `denial` 方言（Landlock 识别
  `permission denied` / `权限不够` / `权限被拒绝`，bwrap 识别
  `read-only file system` / `只读文件系统`）。命中 `runner failure` 报“沙箱启动失败，
  命令未执行”；命中 `denial` 返回 `[sandbox: command-write-denied under <mode>]` 加输出
  和升权提示；无法确认时按普通命令失败返回，避免误导模型申请升权。
- 工具描述、`/permission` 输出和系统提示词同步说明：普通写不再询问、何时需要升权、
  `bwrap` 与 `Landlock` 的 `/tmp` 差异、`read_file` 与 shell 读权限的边界，以及网络不在
  沙箱范围内。

### 4.6 升权（escalation）

`write_file` / `run_command` 的参数模型增加成对字段（**只要当前有效模式不是
`danger-full-access` 就公布到 schema**，以便宿主无可用沙箱后端时仍保留获批升权到
`danger-full-access` 的唯一逃逸路径）：

- `sandbox_permissions`：目标模式，必须是比当前有效模式更宽的 `SandboxMode`；
- `justification`：非空的一句话理由（限制长度），用于审批展示和审计 `reason`。

执行前校验：

- 只能向更宽的模式升权（`read-only` → `workspace-write`/`danger-full-access`，
  `workspace-write` → `danger-full-access`）；
- 请求当前模式或更窄的模式是 no-op：不需要审批，也不缩小权限；
- 两个参数必须成对出现，理由去掉空白后非空；只给一个、非法模式、理由过长都按参数错误
  拒绝，不弹审批；
- 需要审批时用 `requested_mode` 构造 `ApprovalRequest`，`allowed-once` 才允许本次调用，
  并把策略覆盖为升权模式；覆盖不写入会话、不影响下一次调用；
- `rejected` / `cancelled` / `unavailable` 一律拒绝，错误文本明确告诉模型“停止并解释，
  不要绕路重试”；不同错误码区分参数错误、无审批通道、被拒绝、被取消；
- 没有可用沙箱后端时，受约束模式的 `run_command` fail-closed；显式申请并获批升到
  `danger-full-access` 是唯一不经沙箱执行的路径；
- `justification` 只是模型文本，不是可信事实；审批界面必须同时展示真实工具调用参数
  （命令/路径），审批只对这一次调用有效。

### 4.7 工具管线钩子与 Auto review（阶段 3，实验性、默认关闭）

工具执行前可增加 waterfall 钩子 `tools/pre-execute`，返回 `allow` / `ask` / `deny` /
`cancel`；`ask` 进入审批服务。`auto` 预设可以挂一个实验性的 LLM 评审器：

- 固定 `danger-full-access + ask`；
- 按实际效果分 low / medium / high：low 允许，medium 需要审批，high 永远拒绝；
- `never` 下评审器拒绝即拒绝；评审器失败 fail-closed；
- 只对当前会话生效，默认关闭（`[auto_review] enabled = true` 才启用）。

> 实现记录（2026-12-26）：`src/xsgent/agent/tool_pipeline.py`（waterfall 管道与
> 封闭决定）、`src/xsgent/agent/auto_review.py`（LLM 评审器与 `AutoReviewHook`）、
> `[auto_review]` 配置与 `[aux_models].auto_review`、`auto_review/decided` 审计与
> `purpose="auto_review"` 用量记账。`danger+ask` 的推导预设名从 `custom` 改为 `auto`；
> 评审器未启用时 auto 会话按 fail-closed 拒绝全部工具。详见
> [决策 0036](../decisions/0036-tool-pipeline-and-auto-review.md)。

## 5. 实施阶段

### 阶段 0：设计（已完成）

不改代码。本文档即阶段 0 的交付物。

### 阶段 1：权限状态与审批语义（已完成）

改动文件与内容：

- `permissions.py`：轴枚举、`Preset`、`PermissionState`、预设映射与预设名推导；
- `session.py`：权限事件重放/投影、`set_permission`、非法值报错、`/clear` 所需接口；
- `approval.py`：`ApprovalOutcome`、`ApprovalRequest`、`ApprovalResponder`、
  `ApprovalService`、审计事件、终端应答者；
- `loop.py`：回合内审批开关、用审批服务替换布尔回调、拒绝结果文本；工具策略按 4.1 的
  过渡规则；
- `cli.py`：`--permission` 默认未指定、恢复会话沿用持久状态、`/permission`、`/clear`
  继承、启动警告；`/tools` 显示当前轴；
- `prompt.py`：system prompt 从有效轴生成运行时说明；
- `README.md`、`docs/requirements.md`；测试覆盖在阶段验收里。

阶段 1 验收：

- 重启/恢复后权限状态一致；显式 `--permission` 才改变恢复会话的状态；
- `approval/policy == never` 时任何审批请求都不弹提示并返回 `rejected`；
- 没有应答者时返回 `unavailable`，工具被拒绝且循环不崩溃；
- 审计事件按 `request_id` 成对出现（含拒绝/取消/不可用），不进入模型 transcript；
- 阶段 1 下 `workspace-write` 的写/执行仍然必须审批，`read-only` 行为不变；
- 会话日志中被破坏的权限事件导致加载报错而不是静默放宽权限。

### 阶段 2：Linux 沙箱与升权

改动文件与内容：

- 新增 `sandbox_linux.py`（策略、provider 协议、bwrap/Landlock 选择与探测、分类规则）、
  `sandbox_landlock_exec.py`（Landlock helper）；
- `tools.py`：`ToolContext` 携带逐调用策略；`write_file` 模式/fence 检查；`run_command`
  provider 包装、stdout/stderr 分类、参数 schema 成对字段；
- `loop.py`：升权参数校验、策略覆盖、审批接入、错误文本；
- `prompt.py` / 工具描述：说明新的写行为、升权参数、`/tmp` 规则；
- `cli.py`：探测后端、启动提示、`/permission` 显示后端与 enforcement；
- `README.md` 标注行为变化；新增决策记录（如 0007）说明沙箱后端选型与限制；
- 测试：fake provider 单测 + 宿主可用的真实后端集成测试。

阶段 2 验收：

- `workspace-write`：工作区内写文件、`bash -c 'echo x > inside'` 不询问，直接成功；
- 写工作区外（`$HOME` 下）被拒绝并返回标记，不落盘；带理由升权、批准后只成功一次，
  下一次仍需升权；
- 升权被拒绝/取消/无审批通道时文件不被修改，模型收到明确错误；
- `read-only`：命令可执行，但写入被内核拒绝（文件工具写入也被拒绝）；
- 宿主没有 bwrap/Landlock 时受约束模式明确失败，不静默无隔离执行；bwrap 探测失败时
  自动切到 Landlock（本机就是这种情况）；
- runner 失败与沙箱拒绝错误可区分；超时命令仍被整组杀掉；
- 双向路径逃逸测试：`../`、符号链接父目录逃出工作区；`additional_writable_roots`
  缺失/非目录/符号链接被拒绝（即使首期没有入口）。

### 阶段 3：钩子与 Auto review（可选、实验性）

按 4.7 实现，默认关闭：`tools/pre-execute` 管道与实验性 `auto` 预设在 2026-12-26 实现，
验收见 `docs/requirements.md` R-0052 与决策 0036。

## 6. 测试策略

- 纯单测（无需沙箱）：权限投影与事件顺序、`custom` 推导、非法事件、`set_permission`
  去重、审批服务各结果（never 不调应答者、无应答者、异常、非法返回值、取消）、审计成对、
  升权参数校验、文件 fence、错误文本。
- provider 单测用 fake：选择顺序、探测缓存、无后端 fail-closed、enforcement 透传、
  runner failure 优先于 denial、`workspace_root` 取当前 `--cwd`。
- 集成测试按宿主探测结果跳过：`@pytest.mark.skipif(not probe(...))`；本机 Landlock 应
  运行，bwrap 测试会被跳过。测试覆盖读写成功/拒绝、升权一次性、超时进程组清理。
- 不为测试引入网络依赖；不要求 CI 一定装 bwrap；Landlock 缺失时集成用例明确 skip 并
  在测试摘要中报告，fake provider 单测必须始终运行。

## 7. 已定决策与遗留问题

已定：

1. **读策略**：保持 `read_file` 限制在活跃工作区（非 `danger-full-access` 模式）；
   沙箱只管写。`read-only` 下 shell 仍可读取宿主文件，此差异在 README、`/permission`
   和提示词中明示。
2. **不可用回退**：受约束命令 fail-closed，不静默退化成“审批代替沙箱”；显式升权到
   `danger-full-access` 是唯一无沙箱路径。`write_file` 由路径 fence 保护，不强依赖 OS
   后端。
3. **工作区根**：取本次调用的 `--cwd`，不随会话 `meta.cwd` 移动；恢复会话在别处启动时
   提示工作区变化。
4. **`/tmp`**：`workspace-write` 下 `bwrap` 用私有 tmpfs，`Landlock` 允许宿主 `/tmp`；
   `read-only` 不授予 `/tmp` 写权限。
5. **部分强制执行**：Landlock ABI 1/2 报告 `partial`（ABI >= 3 报告 `full`，处理 `REFER`
   与 `TRUNCATE`，未纳入 `IOCTL_DEV`），允许执行并显式展示；后续可按需加严格开关。
6. **turn 边界**：暂不把 turn 起止写进会话日志；用进程内“回合打开”守卫保证审批事件
   成对，崩溃遗留的 `asked` 事件不授予权限。
7. **模型通知**：不向 transcript 注入权限变更消息；每个用户回合的 system prompt 重新
   携带当前状态，工具结果携带拒绝/升权提示。
8. **审计与隐私**：`approval/*` 的 `reason` 可能含命令片段；会话文件按 M2 的敏感内容
   约定处理，不进仓库。

遗留与后续触发条件：

- **CI 沙箱后端配置**：当前本机以 Landlock ABI 8 验证，`bwrap` 测试跳过；触发条件：
  若 CI 环境需要验证双后端一致性，再引入带 userns 的 `bwrap` 测试容器。
- **Landlock 最低内核/ABI 兼容矩阵**：当前按 ABI >= 3 为 `full`、ABI 1/2 为 `partial`
  处理；触发条件：在旧内核发行版出现规则集创建失败或权限位不匹配时，补齐 ABI 与 flag
  掩码的逐项对齐测试。
- **自定义轴切换命令（`/permission sandbox <mode>` / `approval <policy>`）**：当前仅
  支持预设切换与展示 `custom`；触发条件：实际使用中出现频繁组合非预设双轴的需求时再
  开放。
- **Auto review（阶段 3）**：已按 4.7 实现为实验性功能且默认关闭（需显式启用
  `[auto_review] enabled = true`），详见决策 0036；后续只在真实使用反馈下调整评审提示与
  严格开关。
- **macOS / Windows 后端（Seatbelt / 受限令牌）**：接口已预留，暂不实现；触发条件：
  正式支持非 Linux 开发环境时启动。

## 8. 参考

DSH 源码与文档（当前安装版本，2026-12-20 核对）：

- 审批评测：`dsh-user-approval/src/index.ts`、
  `docs/subsystems/approval.zh.md`
- 权限预设：`dsh-permission-presets/src/index.ts`、
  `docs/subsystems/permission-presets.zh.md`
- 沙箱策略与后端：`docs/subsystems/sandbox.zh.md`、
  `dsh-sandbox-local/src/index.ts`、
  `dsh-sandbox-local/src/profiles.ts`
- bwrap profile 与诊断：`dsh-util-bwrap/src/index.ts`
- 工具接入与升权：`dsh-tool-fs/src/sandbox.ts`、
  `dsh-sandbox/src/escalation.ts`
- 工具管线与 Auto review：`dsh-tools/src/pipeline.ts`、
  `dsh-experimental-auto-review/src/index.ts`

## 9. 阶段 2 实现记录（2026-12-21）

落地文件：`src/xsgent/agent/sandbox_linux.py`、`sandbox_landlock_exec.py`、`tools.py`、
`loop.py`、`prompt.py`、`cli.py`、`permissions.py`；测试见 `tests/test_sandbox.py`、
`tests/test_agent.py`、`tests/test_tools.py`、`tests/test_cli.py`、`tests/test_prompt.py`。

实现时对设计稿做了以下澄清/取舍：

1. **升权字段的公布时机**：设计稿写“只在沙箱后端可用且当前不是 danger 时公布”，但
   没有后端时又需要保留获批升到 `danger-full-access` 的逃逸路径。实际实现为：只要当前
   模式不是 `danger-full-access` 就公布 `sandbox_permissions` 与 `justification`；
   没有后端时受约束命令仍然 fail-closed，只有获批的显式升权才能绕过。
2. **write_file 不依赖 OS 后端**：文件写入由进程内路径 fence 精确约束，所以即使没有
   bwrap/Landlock，`workspace-write` 下的 `write_file` 仍可安全写入活跃工作区；
   fail-closed 主要约束会执行任意代码的 `run_command`。`read-only` 的 `write_file`
   返回 `[sandbox: file-write denied under read-only mode]` 与升权提示。
3. **拒绝方言与本地化**：Landlock 的 `EACCES` 由 shell 本地化输出，除
   `permission denied` 外还识别中文 `权限不够` / `权限被拒绝`；bwrap 的 `EROFS` 识别
   `read-only file system` / `只读文件系统`。分类仍只在非零退出时按行做启发式匹配。
4. **Landlock ABI 与 enforcement**：ABI >= 3 视为 `full`（可处理 `REFER` 与
   `TRUNCATE`），ABI 1/2 报告 `partial`；未纳入 `IOCTL_DEV`，只限制写类文件权限，
   读取范围与网络不受限。helper 自身失败固定退出码 125 并输出
   `xsgent-sandbox: ` 前缀，上层优先按 runner failure 处理。
5. **逐调用策略**：`Agent` 每个工具调用构造 `SandboxExecutionPolicy`，工作区根始终取
   `ToolRegistry.root`（本次进程的 `--cwd` 解析结果），不随会话 `meta.cwd` 移动；
   `approved-once` 的升权模式只覆盖当前调用。
6. **验证环境**：本机 bwrap 探测失败（非特权 userns 不可用），Landlock ABI 8 可用；
   真实 Landlock 集成测试在宿主可用时运行，否则跳过；fake provider 单测始终运行。

## 10. 阶段 3 实现记录（2026-12-26）

落地文件：`src/xsgent/agent/tool_pipeline.py`、`auto_review.py`、`permissions.py`、
`telemetry.py`、`loop.py`、`config.py`、`app/turns.py`、`cli.py`、`prompt.py`、
`web/hub.py`、`web/ops/settings.py`；测试见 `tests/test_tool_pipeline.py`、
`test_auto_review.py`、`test_agent.py`、`test_cli.py`、`test_config.py`、`test_prompt.py`。

实现要点与取舍：

1. `auto` 预设 = `danger-full-access + ask`，因此 `danger+ask` 的推导预设名从 `custom`
   改为 `auto`；`read-only+never` / `workspace-write+never` 仍为 `custom`。
2. `tools/pre-execute` 是进程内程序化 waterfall（独立于 `~/.xsgent/hooks.json` 的
   shell `pre_tool` 钩子），放在权限规则 `deny` 之后、审批分支之前；钩子异常 fail-closed。
3. 评审器默认关闭：`[auto_review] enabled = true` 才装配；否则 `--permission auto`、
   `/permission auto`、Web 切换均被拒绝并提示，已存在的 auto 会话按 fail-closed 拒绝全部工具。
4. 评审映射：low → 继续后续链/放行，medium → ask（`force_ask=True`、`rule=None`，
   审批记忆不能绕过），high 与任何失败 → deny；只读工具短路不花 LLM 额度也不写审计。
5. 审计事件 `auto_review/decided` 记录 verdict/decision/reason/model/latency/error；
   遥测 `tool/executed` 增加 `auto_review` 与 `review_wait_ms`，`exec_ms` 扣减评审耗时。
6. 0025 衔接：`ToolGateRequest.requested_writable_roots` 已预留，留给作用域写授权填充。

验证环境：本机 Landlock ABI 8（bwrap 探测失败，跳过 bwrap 集成）；全量 pytest、ruff、
pyright 结果见 `docs/requirements.md` R-0052。
