# 0003 权限预设：read-only / workspace-write / danger-full-access

> **历史基础预设决策**：实验性 auto 已按[决策 0036](0036-tool-pipeline-and-auto-review.md)加入，strict/network 独立轴已按[设计 0036](../designs/0036-process-environment-and-sandbox-hardening.md)接入；当前命令和验证范围见[使用手册](../usage.md#权限预设)与[当前状态](../current-status.md)。

日期：2026-12-20

## 背景

M1 里“要不要审批”写死在工具上：`read_file` 自动放行，`write_file`、`run_command`
每次都问。DSH 把权限拆成两条独立的轴——沙箱模式（`read-only`、`workspace-write`、
`danger-full-access`）和审批策略（`ask`、`never`）——再打包成面向用户的预设。
本决定按同样的思路，把“沙箱范围 + 审批策略”打包成 xSGent 的三档预设。

## 决定

### 1. 三档预设

| 预设 | read_file | write_file | run_command | 文件路径 |
|---|---|---|---|---|
| `read-only` | 允许 | 拒绝（不询问） | 拒绝（不询问） | 限制在 `--cwd` |
| `workspace-write`（默认） | 允许 | 询问 | 询问 | 限制在 `--cwd` |
| `danger-full-access` | 允许 | 允许 | 允许 | 不限制 |

- 工具只声明自己“有没有副作用”（`requires_approval`）；
- `decide_permission(mode, requires_approval)` 返回 `ALLOW` / `ASK` / `DENY`；
- 拒绝时不调用审批回调，返回给模型的是“当前权限模式不允许执行某工具”；
- 审批仍然只有“这一次允许/拒绝”（allowed-once），不提供会话级“始终允许”。

### 2. 文件路径限制跟着预设走

`ToolContext` 携带 `root` 和 `confine` 两个字段。`--cwd` 是 `root`；
`confine=False` 只在 `danger-full-access` 出现。路径解析统一走
`ToolContext.resolve_path()`：相对路径以 `root` 为基准，`resolve()` 后用
`is_relative_to()` 判断是否越界。`workspace-write` 和 `read-only` 都不允许越界。

### 3. 为什么 read-only 连 run_command 一起禁用

DSH 的沙箱模式本质是操作系统级隔离（Linux 上用 bwrap/Landlock），所以
`read-only` 可以允许执行命令而由内核拒绝写入。xSGent 目前没有 OS 沙箱：
`run_command` 只设置了 `cwd`，shell 仍然能写工作目录外的文件。
因此 `read-only` 下直接禁用 `run_command`，否则“只读”名不副实。

同理，`workspace-write` 下 `run_command` 的边界目前靠审批，不是沙箱：
用户批准的命令可以访问工作目录外。真正给 shell 上沙箱是后续单独的工作
（bwrap/Landlock 等），届时再把 `run_command` 从“按预设禁用”改为“按沙箱模式限制”。

### 4. danger-full-access 的含义

按讨论确认：该预设同时

- 跳过所有审批（`write_file`、`run_command` 直接执行）；
- 放开文件工具的路径限制（可读写 `--cwd` 之外）；
- CLI 启动时打印一行明确的危险提示。

它对应 README 原草案里的 `--yolo`，仅用于信任环境，不作为默认值。

### 5. 暂不实现 auto

DSH 的 `auto` 是实验性的自动审批集成（`danger-full-access + ask` 加一个自动审批器）。
xSGent 还没有自动审批器，先不加这一档；将来可以在 `ASK` 这一步插入一个自动决策回调。

### 6. 把当前权限模式写进系统提示词

只在工具层拦截不够：模型不知道当前模式时，会按“文件工具只能访问工作目录”的旧印象
拒绝执行 `danger-full-access` 下的越界写入（真实模型验收时就出现过）。
因此每次运行把 `PermissionMode` 的说明拼进 system 消息（`build_system_prompt()`），
工具描述也改成不写死“工作目录内”，与 DSH 把当前策略放进模型上下文的做法一致。

## 验收记录

- `uv run ruff check .`：通过
- `uv run pyright`：0 errors
- `uv run pytest`：57 passed
- 单测覆盖：三档预设的 `ALLOW/ASK/DENY` 决策、`confine_to_root=False` 的越界读写、
  read-only 拒绝写文件且不触发审批、危险模式跳过审批并允许写工作目录外，
  CLI `--permission` 选项三个预设、危险提示、`--help` 展示。
- 真实模型验收（Magpie `group/swam`）：
  - `read-only`：模型直接说明只读模式禁止写入，没有弹出审批提示，工作目录为空；
  - 默认 `workspace-write`：弹出 `允许执行 write_file？`，输入 y 后写入 `a.txt`（内容 `ok`）；
  - `danger-full-access`：无审批提示，`write_file` 写入 `../outside.txt` 成功，启动时打印危险提示；
  - 第一次危险模式验收时模型因旧系统提示词而拒绝越界写入，补上运行时权限说明后通过。
