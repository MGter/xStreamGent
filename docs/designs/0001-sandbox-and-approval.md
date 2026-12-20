# 0001 沙箱与升权审批（设计稿，未实现）

日期：2026-12-20

> **状态：设计稿，未实现。** 本文只记录方向，当前代码、CLI 和权限行为都不改。
> 现行行为仍是 README「权限预设」里的三档：`workspace-write` 每次写文件/执行命令都询问，
> `read-only` 拒绝写文件和执行命令，`danger-full-access` 跳过审批并放开路径限制。

## 1. 目标

参考 DSH，把 Gent 从“**审批代替沙箱**”逐步改成“**沙箱先行，审批只用于越权和策略钩子**”：

- 普通工作区内的读写在沙箱允许范围内直接执行，不需要每次询问用户；
- 沙箱拒绝的越界操作，模型可以申请一次更宽的权限（带理由），由审批决定；
- 审批结果是 fail-closed 的封闭枚举，并留下可回放的审计记录；
- 权限状态属于会话，可持久化、可回放，模型通过运行时上下文知道当前策略。

不在本设计范围内：

- 网络隔离、进程可见性（DSH 的 sandbox 也明确不管这两项）；
- 多租户、Web UI；
- 首期不支持 macOS / Windows 沙箱（先做 Linux）；
- 自动审批器（Auto review）首期不做，只在最后阶段列一个方向。

## 2. 现状与要解决的问题

当前实现（`src/gent/agent/permissions.py`、`loop.py`、`tools.py`）：

- 一个 `PermissionMode` 枚举同时混合了“沙箱范围”和“审批策略”两件事；
- `workspace-write` 下每次 `write_file` / `run_command` 都问 y/n；
- `run_command` 只设置 `cwd`，shell 本身并不受限制，边界完全靠审批；
- `read-only` 因此只能把 `run_command` 整个禁掉；
- 审批结果只是 bool，没有 `cancelled` / `unavailable` 之类的失败语义，也没有审计事件；
- 没有会话持久化（M2 才做），权限状态只在一次进程内有效。

## 3. 目标模型（对照 DSH）

DSH 把权限拆成两条独立的轴，再用预设打包：

| 轴 | 取值 | 含义 |
|---|---|---|
| `sandbox/mode` | `read-only` / `workspace-write` / `danger-full-access` | 限制文件写效果：只读、工作区内可写、不隔离 |
| `approval/policy` | `ask` / `never` | `ask` 交给应答者链；`never` 不询问，直接拒绝所有审批请求 |

预设（内置）：

| 预设 | sandbox | approval |
|---|---|---|
| `workspace-write` | `workspace-write` | `ask` |
| `danger-full-access` | `danger-full-access` | `never` |
| `auto`（实验性） | `danger-full-access` | `ask` + Auto review 自动审批器 |

关键语义（容易误解的点）：

- `workspace-write` 下的正常写操作**不会**每次都询问：写工作区由沙箱允许；
- 审批只在“需要越过沙箱”或“策略钩子要求确认”时发生；
- `never` 不是“自动允许”，而是“不询问、直接拒绝审批请求”；
- `allowed-once` 是唯一授权，只对当前这一次调用有效；
- `custom` 是派生值：两条轴当前组合不匹配任何预设时显示为 `custom`，不能作为切换目标。

权限状态保存在会话日志里：切换时追加 `permission/preset` 事件，再分别追加
`sandbox/mode`、`approval/policy` 事件；这些是只记日志的持久事件，不进入模型 transcript。
有效值由 session projection 折叠事件得到，重启/恢复后可以重放。模型通过 system prompt
的运行时上下文（“当前文件策略是 xxx”“审批提示已启用/禁用”）得知当前状态。

## 4. 组件设计

### 4.1 权限状态与预设

拆成两个枚举，预设只负责打包：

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
    sandbox: SandboxMode
    approval: ApprovalPolicy
```

- 运行时由 `current` 状态推导预设；两条轴状态与预设事件都由会话日志折叠；
- CLI 的 `--permission` 仍选择预设名，后续 `gent chat` 里对应 `/permission <preset>`；
- 切换预设时：若预设变化则追加 `permission/preset`，再对实际变化的轴各追加一条事件；
- 重新选择当前生效的预设不产生任何事件；
- 默认预设仍是 `workspace-write`，与现在保持一致。

### 4.2 审批服务

`ApprovalService.request(request) -> ApprovalOutcome`：

- 申请字段：`agent`（会话/代理身份）、`toolName`、`callId`、`reason`、`displayReason`、`signal`；
  **不重复放工具参数**，界面用 `callId` 把提示挂到已经流式展示的工具调用上；
- 结果（封闭枚举）：`allowed-once` / `rejected` / `cancelled` / `unavailable`；
  只有 `allowed-once` 继续执行，其余全部拒绝；
- 没有应答者、应答者抛异常、返回非法值 → `unavailable`（fail-closed）；
- `signal` 被取消 → `cancelled`，之后迟到的回答丢弃；
- `approval/policy == never` 在任何应答者分发之前直接返回 `rejected`，不能被后注册的应答者绕过；
- 审批过程追加 `approval/asked` + `approval/decided` 审计事件（只记日志，不进模型上下文）；
- 审批请求必须处于一个打开的 turn 内，保证审计事件成对且可回放。

应答者链：后续可以是 CLI 终端（现在就有）、Web UI、ACP 机器决策；第一个给出结果的应答者占位，
否则 `next()` 继续往后。Gent 首期只需一个终端实现，但接口按回调链设计，方便以后加。

明确不做：会话级“以后都允许这个工具/路径”。DSH 只给 `allowed-once`；如果以后需要，再单独设计。

### 4.3 沙箱策略与 provider

每次工具调用解析出一份策略：

```python
@dataclass(frozen=True)
class SandboxExecutionPolicy:
    mode: SandboxMode
    workspace_root: Path              # 来自会话当前工作目录，移动会话则边界跟着移动
    additional_writable_roots: tuple[Path, ...] = ()  # 仅运行期授权，不持久化
    session_id: str | None = None
```

解析优先级：本次已批准的升权模式 > 会话 `sandbox/mode` 事件 > 部署默认。
`danger-full-access` 不调用 sandbox provider，直接执行原始 argv。

Provider 抽象：

```python
@dataclass(frozen=True)
class ConfinedArgv:
    argv: list[str]                 # 包装后的启动参数（如 bwrap ... -- bash -c ...）
    enforcement: str                # "full" | "partial"：后端是否完整兑现该模式承诺
    denial_signatures: tuple[str, ...]       # 哪些 stderr 文本说明“沙箱拒绝”
    runner_failure_rules: tuple[object, ...] # 哪些说明“runner 自己挂了，命令没跑”

class SandboxProvider(Protocol):
    def confine(self, argv: list[str], policy: SandboxExecutionPolicy) -> ConfinedArgv: ...
```

- Linux 首选 `bwrap`，不可用时回退 Landlock；没有可用后端时**拒绝执行**（fail-closed），
  不能静默地无隔离执行；
- runner 失败（命令根本没跑）与 sandbox 拒绝（隔离生效、操作被拦）必须区分，
  否则会把基础设施故障误报成权限问题；
- 超时仍由现有 `run_command` 用独立进程组 + `killpg(SIGKILL)` 处理，与沙箱无关。

### 4.4 工具接入

文件工具（`read_file` / `write_file`）：

- 写入先用工具内的路径 fence 检查（现在已有），再写入；
- `workspace-write`：工作区及额外可写根的写入直接允许，不再询问；
- 越界写入被拒绝时，返回统一标记（类似 `[sandbox: file access denied under ... mode]`）
  并附一条升权提示，让模型决定是否申请一次更宽的权限；
- `read-only`：写入直接拒绝；
- `danger-full-access`：不做路径限制。

读权限单独考虑：DSH 的 sandbox 模式只约束**文件写效果**，读取范围不在它的词汇里；
Gent 现有 `read_file` 限制在 `--cwd`，这是另一条安全约定。设计上建议把它拆成独立的
读策略，是否继续限制读取属于待定问题（见第 6 节），不混进 `sandbox/mode`。

shell 工具（`run_command`）：

- 通过 provider 包装 argv（`bwrap ... -- bash -c <command>`），在沙箱里执行；
- `workspace-write` 下普通命令不再询问用户；写入越界由内核/沙箱拒绝并返回标记；
- `read-only` 下命令仍然可以执行，但文件写入会被沙箱拒绝（不需要像现在这样直接禁用）；
- 命令本身仍保持：`stdin=DEVNULL`、30 秒超时、进程组清理、输出 20,000 字符截断；
- 网络访问、进程可见性不在文件沙箱范围内，文档和工具描述要写清楚。

### 4.5 升权（escalation）

写文件/执行命令的工具 schema 增加两个成对参数（只在有沙箱后端时公布）：

- `sandbox_permissions`：目标模式，只能是更宽的模式；
- `justification`：一句话说明为什么需要更宽权限，审批提示会展示给用户。

执行前校验：

- 只能从 `read-only` 升到 `workspace-write` 或 `danger-full-access`，
  从 `workspace-write` 升到 `danger-full-access`；
- 请求当前模式或更窄的模式是 no-op，不需要审批，也不缩小权限；
- 两个参数必须成对出现，理由非空；
- 需要审批时调用审批服务，理由写入 `reason` 审计；
- `allowed-once` 只给这一次调用的策略覆盖；`rejected` / `cancelled` / `unavailable`
  全部报错拒绝，错误信息告诉模型“停止并解释，不要绕路”；
- 审批错误用独立错误码区分：参数错误、无审批通道、被拒绝、被取消。

### 4.6 工具管线钩子与 Auto review（后置）

工具执行前增加 waterfall 钩子 `tools/pre-execute`，返回
`allow` / `ask` / `deny` / `cancel`；`ask` 进入审批服务。
`auto` 预设可以在这个钩子上挂一个实验性的 LLM 评审器（DSH 的做法）：

- 固定 `danger-full-access + ask`；
- 每次工具调用前按实际效果分 low / medium / high：low 允许，medium 需要当前用户明确授权，
  high 永远拒绝；
- 在 `ask` 策略下评审器拒绝 → 询问用户；在 `never` 策略下直接拒绝；
- 只对当前会话生效，插件卸载后回退到普通预设。

这项是实验性质，放在最后阶段，首期不实现。

## 5. 实施阶段（建议顺序）

### 阶段 0：只写设计（当前）

不改任何代码。现有三档预设和 `--permission` 行为保持原样。

### 阶段 1：会话状态与审批语义（依赖 M2 会话持久化）

- 会话日志加入 `permission/preset`、`sandbox/mode`、`approval/policy`、
  `approval/asked`、`approval/decided` 事件；projection 折叠出有效值，支持恢复回放；
- 审批结果改成封闭枚举，`never` 在分发前直接拒绝，无应答者 fail-closed；
- **在沙箱就绪之前，`workspace-write` 仍保持“写/执行必须审批”**，
  不能因为拆了旋钮就提前放开；此时可以只做状态与审计，工具策略不变；
- 模型运行时上下文加入当前 sandbox/approval 说明，切换时追加一条模型可见的通知。

验收：重启/恢复后权限状态一致；`never` 下任何审批请求都不弹提示并返回拒绝；
审计事件成对出现；没有应答者时工具被拒绝且循环不崩溃。

### 阶段 2：Linux 沙箱与升权

- 实现 `SandboxProvider`（bwrap 优先，Landlock 回退），探测与 fail-closed；
- `run_command` 用包装后的 argv；文件工具的写入路径 fence 与模式对齐；
- 被拒绝时返回标记 + 升权提示；模型用 `sandbox_permissions` + `justification` 重试；
- 工具描述、系统提示词同步更新（说明普通写不再询问、何时需要升权、网络不在范围内）；
- **默认预设的语义随之切换**：`workspace-write` 下工作区内写入/命令不再询问，
  只有越界升权才问用户。README 要标注这是行为变化。

验收：

- `workspace-write`：工作区内写文件、`bash -c 'echo x > inside'` 不询问，直接成功；
- 写工作区外被拒绝并返回标记，不落盘；带理由升权、批准后只成功一次，下一次仍需升权；
- 升权被拒绝/取消/无审批通道时，文件不被修改，模型收到明确错误；
- `read-only`：命令可执行，但写入被内核拒绝；文件工具写入被拒绝；
- 宿主没有 bwrap/Landlock 时，受约束模式明确失败，不静默无隔离执行；
- 超时命令仍被整组杀掉；runner 失败与沙箱拒绝的错误可区分。

### 阶段 3：钩子与 Auto review（可选、实验性）

- 增加 pre-tool 钩子；实现 `auto` 预设的 LLM 评审器；
- `auto` 只对当前会话有效，卸载后回退；评审器失败按 fail-closed 处理。

## 6. 待定问题

1. **读权限**：Gent 现在把 `read_file` 限制在 `--cwd`。DSH 的 sandbox 只约束写效果。
   是继续保持读限制，还是允许只读模式下读取任意路径？建议首期保持限制，把“读策略”做成独立开关。
2. **沙箱不可用的回退**：建议 fail-closed（报错并提示安装/启用 bwrap/Landlock），
   不做“自动退回审批模式”的静默回退；如果确实需要，应显式加 `--unsafe-approval-only` 之类的开关。
3. **bwrap 依赖**：bubblewrap 需要用户命名空间等内核能力，容器里可能不可用；
   CI 是否安装 bwrap 或只用 Landlock 跑测试，需要单独确认。
4. **升权的局限**：`justification` 是模型给的文本，不是可信事实；审批界面必须展示真实命令/路径；
   升权只对单次调用生效。
5. **路径与符号链接**：`workspace_root` 和额外可写根要多层校验（必须存在、是目录、不是符号链接）；
   `../`、符号链接逃逸都要有测试。
6. **Windows / macOS**：首期不做；后续分别对应受限令牌 / Seatbelt，接口不变。
7. **审计与隐私**：`approval/asked` 里的 `reason` 可能包含命令片段；会话文件按 M2 的
   敏感内容约定处理，不进仓库。

## 7. 参考

DSH 源码与文档（当前安装版本）：

- 审批服务：`dsh-user-approval/src/index.ts`、`docs/subsystems/approval.zh.md`
- 权限预设：`dsh-permission-presets/src/index.ts`、`docs/subsystems/permission-presets.zh.md`
- 沙箱策略：`dsh-sandbox-policy/src/index.ts`、`dsh-sandbox-local/src/index.ts`、`docs/subsystems/sandbox.zh.md`
- 工具接入与升权：`dsh-tool-fs/src/sandbox.ts`、`dsh-sandbox/src/escalation.ts`
- 工具管线与 Auto review：`dsh-tools/src/pipeline.ts`、`dsh-experimental-auto-review/src/index.ts`
