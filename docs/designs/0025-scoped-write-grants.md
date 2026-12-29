# 设计稿 0025：作用域化升权（Scoped Write Grant）与只读角色临时目录

> **当前补充**：原 Phase 1–3 的审批/授权设计和日志保持兼容。0036 严格隔离开启时，角色私有临时目录移到控制面会话目录之外，挂载根需通过敏感路径检查；不能把历史三后端写授权等同于三后端全维度 strict。参见[使用手册](../usage.md#权限预设)、[当前状态](../current-status.md)与 [0036](0036-process-environment-and-sandbox-hardening.md)。

- **日期**：2026-12-26
- **状态**：Phase 1–3 已全部实施（2026-12-27；Phase 1–2 按 §7 推荐方案落地 `writable_roots` + `justification`、`granted_writable_roots` 三后端支持与只读角色默认会话私有 `tmp`，Phase 3 落地目录写授权会话级审批记忆 `write_grant_rule_for`；提交 `2cb45f5` / `277759a`，对应需求 `R-0063`）
- **关联**：
  - [设计稿 0001：沙箱与升权审批](0001-sandbox-and-approval.md)（两条轴、审批语义、`additional_writable_roots` 预留）
  - [决策 0003：权限预设](../decisions/0003-permission-presets.md)（三档预设，明确暂不实现 auto）
  - [决策 0010：沙箱阶段 2](../decisions/0010-sandbox-stage-2.md)
  - 相关提交：`c76003d`（切换权限同步子分支、修复只读分支 never 死锁）
  - 触发案例：会话 `20261226-203549-c9a19e`（`verify-agent-eng-p2b-r2`，父会话 `danger-full-access`，20:37–20:47 连续 7 次升权审批）

---

## 1. 背景与问题

### 1.1 触发案例（本机日志，2026-12-26）

父会话 `20261226-182934-636ab2` 在 18:30:38 已经切到 `danger-full-access`（`sandbox=danger-full-access, approval=never`）；它派发的验证分支 `verify-agent-eng-p2b-r2`（只读角色）在 20:36–20:47 仍连续弹出 7 次审批：

| 时间 | 命令 | 结果 |
|---|---|---|
| 20:36:40 | `cd .xsgent/worktrees/wt-agent-eng-paradigms && ... pytest ...` | 20:37:29 失败：`tempfile.py` 创建临时文件失败（`/tmp` 不可写） |
| 20:36:40 | `cd ... && .venv/bin/ruff check . ...` | 20:37:29 失败：`Permission denied ... .ruff_cache/0.17.8/.tmpQDpQGw` |
| 20:37:36 | 同一命令附 `sandbox_permissions=workspace-write` + `justification` | 触发审批（`requested_mode=workspace-write`） |
| 20:39:19–20:46:43 | 后续 6 次同类 `run_command` 升权 | 每次重新审批，全部只拿到 `allowed-once` |

### 1.2 根因拆解

1. **只读沙箱连临时目录都封死**：`read-only` 的 Landlock 规则只放行 `/dev/null` 等 sink（`sandbox_landlock_exec.py:142-162`、`_READ_ONLY_SINKS`）；`workspace-write` 才允许 `/tmp` 与工作区。`pytest`、`ruff` 等验证工具必然写临时文件/缓存，因此只读模式下**必然失败**，模型按系统提示词主动申请升权（`prompt.py:94-99`、`tools.py:96-110`）。
2. **升权粒度只有“整档”**：`SandboxMode` 只有 `read-only` / `workspace-write` / `danger-full-access`（`permissions.py:29-41`）。只读分支能申请的下一档是 `workspace-write`，而它没有绑定 worktree（该分支 `worktree_id: None`，`cwd` 是主仓库），批准后沙箱可写**整个主工作区 + `/tmp`**（`loop.py:4588-4592`、`sandbox_linux.py:199-207,242-249`）——实际只需要写临时目录，却扩权了整个仓库。
3. **角色定位与能力需求冲突**：verifier 与只读专家被硬编码 `sandbox_cap=READ_ONLY`（`loop.py:1437-1441`）；父级是 `danger-full-access + never` 时，子会话被改成 `read-only + ask`（`permissions.py:141-160`），保留 `ask` 本意是避免“只读 + never”无法申请升权的死锁，但结果是每次验证都要人工同意。
4. **复合命令无法审批记忆**：`command_prefix()` 遇到 `&&`、`|`、重定向等直接返回空串（`approval.py:80-101`），`approval_rule_for()` 返回 `None`（`approval.py:112-118`），因此连“本会话始终允许”都没有，只能每次 `allowed-once`。

### 1.3 必须保留的不变量

- 两条轴（`sandbox/mode` × `approval/policy`）与三档预设、`custom` 派生规则（`permissions.py:53-92`）不变。
- 审批结果封闭枚举（`allowed-once` 等）与 `request_id` 配对审计不变（`approval.py`、设计 0001 §4.2）。
- `approval=never` 仍然是“不询问、直接拒绝”，不是自动允许；`deny` 规则不可被覆盖（`loop.py:4408-4425`）。
- 权限状态只通过轴事件持久化在会话日志（`session.py:1013-1045`）；**本设计的授权只在单次调用内生效，不写会话状态**。
- 没有可用沙箱后端时受约束模式 fail-closed（`sandbox_linux.py:305-326`）。
- 现有 `additional_writable_roots` 的语义（`workspace-write` 专用，只读模式忽略，`sandbox_linux.py:111-127`）不得被无意放宽。
- **阶段 3（Auto review）衔接**：`tools/pre-execute` 门控的 `ToolGateRequest.requested_writable_roots` 已预留（默认空）；本设计落地时把获批/申请的目录传入评审器 prompt，`deny` 优先、`never` 直接拒绝与 fail-closed 语义保持不变。见 [决策 0036](../decisions/0036-tool-pipeline-and-auto-review.md)。

---

## 2. 目标与非目标

**目标**

- 把“升权”从“只能抬整档 sandbox mode”扩展为**优先按目录授权（最小权限）**、整档升权保留兜底。
- 只读角色（verifier、`tools in ("inspect","read_only")` 的专家）的“运行验证必须的临时写入”从“提权”中剥离：可以只写**会话私有临时目录**，不写仓库、不弹审批。
- 审批界面/提示词/审计明确展示“允许写入哪些目录”，而不是只说“提升到 workspace-write”。
- 不新增 `SandboxMode`、不新增预设、不改会话日志权限事件；旧会话日志与旧会话恢复完全兼容。
- Linux（bwrap / Landlock）与 Windows（受限令牌 ACL）后端都支持，文件工具与 `run_command` 一致。

**非目标（本稿不做）**

- 不做 LLM 自动审批器 / `auto` 预设（设计 0001 阶段 3 仍搁置；本设计只让将来的自动放行可按目录判定风险）。
- 不改网络隔离、进程可见性、SSH 远端（`ssh_exec` 不支持目录授权）。
- 不改统一权限规则表的语义（`[[permissions.rules]]`）。
- 不做会话级持久化目录授权（是否支持“本会话始终允许某目录”见 §7 决策点）。
- 不解决工作区内“越界改代码”的验收问题（由分支/worktree/write_scopes 机制负责）。

---

## 3. 方案总览

两条腿，分两个可独立落地的阶段：

1. **Phase 1：作用域写授权（Scoped Write Grant）**
   工具调用新增成对参数 `writable_roots: string[]` + `justification`，申请**当前这一次调用**额外的可写目录。与现有 `sandbox_permissions` + `justification` 互斥，二选一。批准后只影响该次调用的 `SandboxExecutionPolicy`，不改会话权限轴。
2. **Phase 2：只读角色的私有临时目录（推荐，需拍板）**
   为 verifier/只读专家在创建会话时提供一个**会话私有临时目录**（默认写根，无需审批），并在受约束命令里注入 `TMPDIR`/`TEMP`/`TMP`；只读的“仓库只读”语义不变。这样 `pytest` / `tempfile` 直接可用，不再为了临时文件把权限抬到 `workspace-write`。

核心策略对象仍是现有 `SandboxExecutionPolicy`（`sandbox_linux.py:35-43`），但新增一个字段区分来源，避免破坏“只读模式忽略 `additional_writable_roots`”的不变量：

```python
@dataclass(frozen=True)
class SandboxExecutionPolicy:
    mode: SandboxMode
    workspace_root: Path
    additional_writable_roots: tuple[Path, ...] = ()  # 现有：仅 workspace-write 生效
    granted_writable_roots: tuple[Path, ...] = ()     # 新增：已批准的逐调用/角色写根，read-only 也生效
    session_id: str | None = None
```

`granted_writable_roots` 只能由两个受信任入口填充：**审批通过的 `writable_roots`**（Phase 1）与**会话私有 tmp**（Phase 2）。模型无法直接写 `additional_writable_roots`。

---

## 4. 详细设计

### 4.1 模型参数与解析（Phase 1）

- 工具 schema 新增可选字段（仅对 `run_command`、`write_file`、`edit_file`、`multi_edit` 公布；`ssh_exec` 不公布）：
  - `writable_roots: list[str]`：申请本次调用额外可写的目录；特殊别名 `"tmp"` 映射会话私有临时目录（仅 `run_command` 可用，见 §4.2）。
  - 仍配合现有 `justification` 使用，必须成对出现。
- 校验（新增 `parse_write_grant()`，与 `parse_escalation()` 并列，`loop.py:533-573`）：
  - `sandbox_permissions` 与 `writable_roots` **不能同时出现**；只给其一按参数错误返回，不弹审批。
  - `writable_roots` 必须是非空字符串数组，最多 4 项，单路径长度上限（如 512 字符）；`justification` 沿用现有非空/长度上限。
  - 每项经规范化（展开 `~` 后 `Path.resolve()`）：拒绝 `/`、用户主目录本身、工作区根的祖先/自身（已由 `workspace-write` 覆盖）、当前已有可写根；拒绝符号链接；Phase 1 要求目录**已存在**（Phase 2 的 `tmp` 别名由宿主创建）。
  - 当前模式为 `danger-full-access` 时不公布这些字段；若模型仍传入，按 no-op 处理（与现有“申请当前或更窄模式是 no-op”一致），不缩小权限也不弹审批。
  - 事务语义：授权只对本次 `ToolContext`/`SandboxExecutionPolicy` 生效，不写 `sandbox/mode` 或 `approval/policy` 事件，不写入 `session.approval_rules`（除非 §7 决策开启记忆）。
- 审批接入（`loop.py:4479-4525` 附近）：
  - 文件工具路径 fence 与读/写判定、`run_command`/`ssh_exec` 策略执行前，先解析 grant；需要审批时构造 `ApprovalRequest(requested_mode=None, requested_roots=...)`（新字段见 §4.4），沿用 `ApprovalService.request()` 的 fail-closed 与审计语义。
  - `rule_action == "deny"` 的规则仍然先拦截，任何目录授权都不能绕过 `deny` / `ask` 规则。
  - 只读模式下 `write_file`/`edit_file`/`multi_edit` 的现有直接拒绝（`tools.py:478-482,594-598`）改为：“目标解析路径位于某个已授予写根内则放行，否则仍报 `[sandbox: file-write denied under read-only mode]` + 新提示”；`run_command` 的 `[sandbox: command-write-denied ...]` 与 `escalation_hint()`（`tools.py:96-110`）同步改为“优先建议 `writable_roots`（如 `tmp` 或缓存目录），确实需要更大范围再申请 `sandbox_permissions`”。

### 4.2 临时目录别名 `tmp` 与三后端

- **`tmp` 的物理位置**：优先使用会话旁路目录 `<sessions_dir>/<id>/tmp/`（已有旁路目录已存放 `tool-outputs/` 等，`session.py` 会话路径约定），由宿主在首次使用时创建，权限 0700。好处：随会话隔离、可随会话导出/清理，不把共享 `/tmp` 敞开。
- **`tmp` 的语义**：
  - 别名只对 `run_command` 生效；审批通过后，在 `_spawn_command()`（`tools.py:702-723`）为子进程环境注入 `TMPDIR`/`TEMP`/`TMP` 指向该目录（仅在本次调用），因此 `tempfile`、`pytest tmp_path` 自动落在这里。
  - `.ruff_cache` 这类“默认写项目目录”的工具需要模型在命令里显式改路径（例如 `ruff check --cache-dir "$TMPDIR/ruff"` / `RUFF_CACHE_DIR="$TMPDIR/ruff"`），并在 verifier 提示词中说明；`pytest` 可加 `-p no:cacheprovider` 避免写 `.pytest_cache`。
- **后端接入**（`SandboxExecutionPolicy.granted_writable_roots`）：
  - **bwrap**（`sandbox_linux.py:183-213`）：`workspace-write` 已有 `--tmpfs /tmp` 与 workspace/额外根 `--bind`；`read-only` 在 `--ro-bind / /` 之后对每个 granted root 追加 `--bind <root> <root>`；`workspace-write` 同样 bind granted roots。
  - **Landlock**（`sandbox_linux.py:231-259`、`sandbox_landlock_exec.py:142-162,229-253`）：新增 helper 参数 `--grant-writable <path>`（与现有的 `--writable` 区分语义，避免只读模式被无意放宽）；`_build_rules` 在 `read-only` 与 `workspace-write` 下都为 granted roots 添加 `PATH_BENEATH` 写类权限；`_READ_ONLY_SINKS`（`/dev/null` 等）仍保留。
  - **Windows**（`sandbox_windows.py:49-91`、`sandbox_windows_exec.py:659-676,782-808`）：helper 参数同样新增 `--grant-writable`；`_run` 在 `read-only` 与 `workspace-write` 下都把这些目录加入可写根（Low 完整性 + ACL + 清理恢复），`workspace-write` 现有私有 temp_root 行为不变。
  - 校验沿用 `validated_additional_writable_roots` 的规则（存在、目录、非符号链接），抽出 `validated_granted_writable_roots(policy)`：对 `granted_writable_roots` 在非 danger 模式下校验；`additional_writable_roots` 保持原语义（只在 workspace-write 下生效）。
- **文件工具**：
  - `ToolContext.resolve_path()`（`tools.py:324-354`）：`for_write=True` 时把 granted roots 加入允许列表（read-only 也允许）；读取路径是否放行 grant：Phase 1 仅允许会话私有 tmp 与已授予根（与现有 `additional_writable_roots` 读取逻辑对齐，`tools.py:350-351`），其它越界读仍拒绝。
  - `write_file` / `edit_file` / `multi_edit` 在只读模式下先判是否是 granted root 内路径，再走原拒绝逻辑；`write_file` 的 `FileStateTracker.check_writable` 仍生效，防止覆盖未读文件。
- **`verify`/`diagnose` 等内部调用 `run_command` 同路径的工具**：需在调用时携带当前 grant policy（`loop.py:4588-4592` 统一构造 `SandboxExecutionPolicy`，补上 `granted_writable_roots`）；工具链内部 `ExecutionLayer` 走同一 policy 构造点，不另开入口。

### 4.3 Phase 2：只读角色的私有临时目录（默认授权）

- 创建条件：子会话带 `sandbox_cap=READ_ONLY`（verifier 与只读专家，`loop.py:1437-1441`），或会话本身 `sandbox=read-only` 的角色。宿主创建 `<sessions_dir>/<id>/tmp/`，会话有效权限仍为 `read-only + ask`，但每次构造 policy 时默认 `granted_writable_roots=(session_tmp,)`。
- 效果：`pytest`、`tempfile` 等默认可用；不再为了临时文件申请 `workspace-write`。写仓库仍需审批（例如确实要写入时走 `writable_roots=[工作区路径]` 或整档升权）。
- `run_command` 对该会话所有受约束命令注入 `TMPDIR/TEMP/TMP=<session_tmp>`（不只升权调用）；`read_file` 允许读取该目录（会话自己的临时产物）。
- 只读沙箱本身不改：仓库、工作区外其它路径仍不可写；`approval=never` 下所有真正的升权/写仓库请求仍直接拒绝。
- 提示词：`prompt.py:94-99` 对只读角色补充“私有临时目录可写 + 可用 `writable_roots` 申请额外目录；不要再为跑测试申请整档 `workspace-write`”，verifier 提示补 `ruff --cache-dir "$TMPDIR/ruff"` / `-p no:cacheprovider` 指引。
- 需要你在 §7 决策点 1 拍板是否默认开启（建议作为只读角色的角色级能力，不通过配置暴露给主会话）。

### 4.4 审批、界面与审计（Phase 1）

- `ApprovalRequest`（`approval.py:147-159`）新增字段：
  - `requested_roots: tuple[str, ...] = ()`（展示/审计用规范化路径或别名）；
  - `grant_kind: Literal["mode", "roots"] | None`（内部展示/聚合用，可选）。
- 终端应答者（`approval.py:367-407`）：`requested_roots` 非空时提示改为
  `申请为本次调用开放写入目录：<路径列表>（理由…）。允许执行 <tool>？`，仍提供 `y / a / n`
  （`a` 的规则键见 §7 决策点 3，Phase 1 先不提供 `a`，`rule=None`，只允许一次）。
- Web/TUI 审批展示：`web/hub.py:1591-1600`、`tui/screens.py:138-180` 补充目录列表（红色/警告样式），真实命令参数仍照旧展示；`menu`/历史渲染不显示裸 JSON。
- 审计事件（`approval.py:290-299` 与 `app/audit/aggregator.py:132-142`）：
  - `approval/asked` 可增可选字段 `"writable_roots": [...]`（旧日志无此字段仍兼容）；
  - `approval/decided` 结构不变；不进入模型 transcript；
  - 不写入新的会话事件类型，不改变重放。
- 权限规则与策略：`approval=never` 下目录授权请求仍被 `ApprovalService` 直接拒绝（`approval.py:323-325`）；`ask` 规则仍强制逐次确认；`allow` 规则只影响普通审批，不能跳过目录授权审批（与现有升权一致，`loop.py:4513-4524`）。
- 审批记忆（可选 Phase 3）：若启用 `a`，规则键建议包含 roots 维度，例如
  `run_command@roots[tmp]:pytest` 或 `write_file@roots[session-tmp]`，仅对简单命令/固定根生效；不改变现有 `tool@mode[:prefix]` 键的格式。

### 4.5 提示词、工具 schema 与可发现性

- `prompt.py:85-124`：
  - 只读模式说明增加“仓库文件只读；写临时/缓存可带 `writable_roots` + `justification` 申请一次调用；`tmp` 为会话私有临时目录”；
  - `workspace-write` 说明增加“工作区外写入可优先申请 `writable_roots`，不必直接抬到 danger”；
  - `danger-full-access` 不变（不公布 grant 参数）。
- 工具 schema：`loop.py:2058-2062` 在 `include_escalation` 为真时一并为写工具与 `run_command` 公布 `writable_roots`（新增 `include_write_grant` 与 escalation 共用开关）；`tools.py` 的 `WriteFileArgs` / `RunCommandArgs` 等 Pydantic 模型加字段与校验。
- `escalation_hint()`（`tools.py:96-110`）与只读拒绝文案：优先提示 `writable_roots` 示例（`tmp`、缓存目录），最后才提示 `sandbox_permissions`；README「权限预设」补一段新语义（状态仍为三档，不新增预设）。

---

## 5. 安全分析

- **越权申请**：模型（或注入内容）可能申请 `/`、`$HOME`、仓库父目录等；解析阶段黑名单 + 审批界面显示真实路径是闸门；不批准则不执行。与整档升权相比，审批人能直接看到具体目录，误点概率更低。
- **符号链接 / 路径逃逸**：授权根校验拒绝符号链接（沿用 `validated_additional_writable_roots`），文件工具用 `Path.resolve()` 后 `is_relative_to()` 判断；沙箱层由内核/LSM 按最终路径校验（Landlock `PATH_BENEATH` 不会因 root 内符号链接写到 root 外；bwrap bind 覆盖只读挂载）。解析与执行之间仍存在 TOCTOU 窗口（与现有 `additional_writable_roots` 相同），风险不高于现状，需在文档与测试中注明。
- **共享目录隐私**：`tmp` 别名用会话私有目录而不是共享 `/tmp`，避免同机其它用户/进程读取临时文件；命令行显式写入 `/tmp` 仍需审批授权。会话私有目录权限 0700（Windows 依赖 ACL/Low IL），随会话归档/清理。
- **权限边界不被绕过**：只读角色仍不能写仓库；`approval=never` 仍直接拒绝；`deny` 规则优先；grant 只对一次调用生效，不写会话状态；子进程继承的写权限是 OS 沙箱的固有性质（与现有升权相同），需在理由/审批文案里保持“本次命令及其子进程”。
- **Windows partial**：受限令牌/ACL 后端仍是 `partial` enforcement，grant 不能提升其保证级别，`.ruff_cache` 等按同样 ACL 处理。
- **无自动放行**：Phase 1/2 不引入自动审批器；Phase 2 仅把“会话私有 tmp”作为只读角色能力，不扩大到仓库或宿主目录。

---

## 6. 替代方案与取舍

| 方案 | 否决/保留理由 |
|---|---|
| A. 新增 `SandboxMode`（如 `read-only-tmp` / `workspace-write-tmp`） | 需要改枚举、预设、会话事件重放、prompt/schema 与所有工具判断；且仍无法表达任意缓存目录；不采用 |
| B. verifier 直接继承父级 `workspace-write`/`danger-full-access` | 一行改动但丢掉只读隔离（违反 verifier 只读设计）；不采用 |
| C. 导入 LLM 自动审批器（`auto` 预设） | 不可解释、成本高、fail-closed 语义复杂；设计 0001 阶段 3 仍搁置。等 Scoped Grant 落地后可做确定性规则自动放行（仅 tmp 根免问），不需要 LLM |
| D. 只改进审批记忆（修复合命令前缀） | 减少弹窗次数但不解决“授权过宽（整个仓库）”；作为 §7 独立可选项，不替代本设计 |
| E. 直接允许只读角色任意写 `/tmp` | 最省事但失去最小权限且共享目录暴露；用**会话私有 tmp** 替代（Phase 2） |

---

## 7. 待拍板决策点

1. **是否默认给只读角色（verifier/只读专家）会话私有 tmp 写权限（Phase 2）？**
   推荐：**做**。否则 `pytest` 每次仍需一次 `writable_roots=["tmp"]` 审批；“只读”语义改为“仓库只读、私有临时可写”，与只读验收的职责一致。若不做，Phase 1 仍能靠 `writable_roots` 逐次授权，只是会多一次点击（且可后续加记忆）。
2. **允许申请哪些目录？**
   推荐：允许任意“已存在、非符号链接目录”，但强制黑名单（`/`、`$HOME` 本身、工作区根及其祖先、系统关键目录如 `/etc` `/usr` `/home` 顶层等），并要求审批界面显示绝对路径；更保守的选项是仅允许 `tmp` 别名 + 工作区内的子目录。需要你定黑名单严格程度。
3. **是否做“本会话始终允许”对目录授权的记忆？**
   推荐：Phase 1 只 `allowed-once`，先把安全模型和审计做实；Phase 3 再评估把 roots 纳入 `approval_rules` 键（复合命令仍不记忆）。如果很在意重复弹窗，可把“复合命令前缀抽取”单独立项评估。
4. **`tmp` 物理位置**：推荐 `<sessions_dir>/<id>/tmp/`（随会话、可清理、与 `tool-outputs/` 同级）；备选系统临时目录下每会话私有子目录（更贴近工具习惯，但生命周期/清理需另做）。
5. **是否同时支持 `write_file` 写授予根**：推荐支持（模型可能需要把配置/缓存写入授权目录），但只读模式下写仓库仍拒绝；若你只想先限制在 `run_command`，可缩小 Phase 1 范围。

---

## 8. 实施计划（若决定做）

### Phase 1：Scoped Write Grant 基础（预计主要工作量）

改动面：

- `src/xsgent/agent/sandbox_linux.py`、`sandbox_landlock_exec.py`、`sandbox_windows.py`、`sandbox_windows_exec.py`：
  `SandboxExecutionPolicy.granted_writable_roots`；校验函数；bwrap/Landlock/Windows helper 参数与规则。
- `src/xsgent/agent/tools.py`：`WriteFileArgs`/`EditFileArgs`/`MultiEditArgs`/`RunCommandArgs` 的 `writable_roots` 字段；`resolve_path` 写/读允许列表；只读写拒绝分支；`escalation_hint`；`_spawn_command` 的 `tmp` 环境注入；`ExecutionPolicy` 构造点。
- `src/xsgent/agent/loop.py`：`parse_write_grant` 与互斥校验；审批请求构造；`needs_ordinary`/升权分支；`include_write_grant` schema；`SandboxExecutionPolicy` 构造点；`ToolContext` 传递。
- `src/xsgent/agent/approval.py`：`ApprovalRequest.requested_roots`、审计 `writable_roots`、终端提示；`approval_rule_for` 暂不扩展（Phase 3）。
- `src/xsgent/prompt.py`：`_permission_note` 与只读/工作区说明；工具描述更新。
- Web/TUI/审计展示：`web/hub.py`、`tui/screens.py`、`app/audit/aggregator.py`（可选展示列）。
- 文档：README「权限预设」小节、决策记录（如 `docs/decisions/0036-scoped-write-grants.md`）；`docs/requirements.md` 新增需求行（若需要）。
- 测试：见 §9。

### Phase 2：只读角色私有 tmp（在决策点 1 通过后）

- 会话创建/子会话创建（`session.py:3269-3307`、`loop.py:1437-1497`）创建 `<id>/tmp` 并设置角色默认 grant；
- policy 构造处默认携带该 grant；`_spawn_command` 注入 `TMPDIR/TEMP/TMP`；
- verifier/只读专家提示词与 README 说明；
- 测试覆盖“父级 danger 下 verifier 跑 pytest 不弹审批、写仓库仍被拒”。

### Phase 3（可选）

- 审批记忆支持 roots 维度；
- 复合命令（`cd x && prog`）前缀抽取规则（需单独安全评估）；
- 确定性自动放行策略（仅 `tmp`/私有目录根，无需审批）。

---

## 9. 测试与验收清单

**单测（fake provider，Linux/Windows 不依赖真实后端）**

- `parse_write_grant`：成对校验、与 `sandbox_permissions` 互斥、非法路径/符号链接/黑名单拒绝、`danger` 下 no-op、参数错误不弹审批。
- 只读 + `writable_roots=["tmp"]`：`run_command` 成功写 `TMPDIR`、`write_file` 写根内成功、写根外仍 `file-write denied`。
- `workspace-write` + grant：工作区外目录可写，其它越界仍拒绝；`approval=never` 下 grant 被拒绝且无审计泄漏。
- 规则表：`deny` 规则优先于 grant；`allow` 规则不能跳过 grant 审批；`ask` 规则仍逐次确认。
- 审批审计：`approval/asked` 带 `writable_roots`，`request_id` 与 `decided` 成对；旧日志（无该字段）加载/导出正常。
- `resolve_path`：grant 内 `..`/符号链接不可逃逸；读允许列表边界。
- 现有回归：三档预设、`custom`、`effective_child_permission`（只读+ask）、`never` 死锁修复、approve 记忆旧格式。

**集成（宿主可用后端）**

- Landlock：read-only + granted root 写成功、根外写 `EACCES`；workspace-write + granted root 根外写成功；bwrap 可探测时同样验证。
- Windows：受限令牌后端（在 Windows 机器或 CI）验证 read-only + grant 的 ACL 行为；`.ruff_cache` 等示例。
- 旧会话：加载现有 `~/.xsgent/sessions/*.jsonl` 不报错，恢复权限轴不变。
- 真实模型回归（可选）：在 `danger-full-access` 父会话下启动 verifier，只读运行 pytest 不弹审批，写仓库时仍触发 `writable_roots`/整档审批。 

**验收标准**

- 触发案例场景（父 `danger-full-access` 的 verifier）不再为 `pytest`/`ruff` 的临时文件反复弹 7 次审批；
- 任何目录授权都只对单次调用生效、可审计、拒绝后 fail-closed；
- 无新增 `SandboxMode`，旧会话日志与旧 `sandbox_permissions` 调用完全兼容；
- `uv run ruff check .`、`uv run pyright`、`uv run pytest` 全绿。

---

## 10. 风险与开放问题

- **工具不遵守 `TMPDIR`**：某些构建/测试工具硬编码 `/tmp` 或写项目目录缓存；Phase 2 可能仍有少量失败，兜底为 Phase 1 的 `writable_roots=["tmp"]`/指定缓存目录审批。
- **TOCTOU 与符号链接竞态**：沿用现有校验模型，不在本次放大保证；安全审查时需确认 Landlock/bwrap/Windows helper 对 grant 根校验一致。
- **Windows enforcement=partial**：目录授权不等于完整隔离，文档需继续标注；
- **审批记忆与根组合**：若 Phase 3 开启记忆，需定义规则键长度/规范化，避免“允许一次目录”被误记成长期宽权限。
- **提示词膨胀**：新增可选参数需控制工具 schema token 预算，仅在 `include_write_grant` 时公布。
