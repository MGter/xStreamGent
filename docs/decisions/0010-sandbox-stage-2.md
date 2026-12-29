# 0010 Linux 沙箱与一次性升权（阶段 2）

> **历史写隔离决策**：本稿描述兼容阶段 2 行为；strict 接线、网络与读取边界、后端能力验证详见[当前状态](../current-status.md)与[设计 0036](../designs/0036-process-environment-and-sandbox-hardening.md)。

日期：2026-12-21

## 背景

阶段 1 完成了权限两条轴、会话持久化和审批服务，但 `workspace-write` 仍靠“每次写/执行
都问 y/n”兜底，`run_command` 只设置了 cwd，shell 可以绕过文件路径 fence。本机探测：
`bwrap` 已安装但非特权 userns 不可用，Landlock ABI 8 可用。因此阶段 2 需要真正可用的
Linux 沙箱，并保留“显式申请、只批准一次”的升权通道。

## 决定

1. **后端选择**：启动时探测 `bwrap` → `Landlock`，结果进程内缓存；都用不了时受约束
   命令 fail-closed，禁止静默无隔离透传。`danger-full-access` 不调用 provider。
2. **Landlock 实现**：新增 `sandbox_landlock_exec.py`，用 `ctypes` 调
   `landlock_create_ruleset` / `landlock_add_rule` / `landlock_restrict_self` 与
   `prctl(PR_SET_NO_NEW_PRIVS)`，先安装规则再 `execvp` 原命令。只处理写类 FS 权限，
   读取范围不缩窄；ABI>=3 报告 `full`，ABI 1/2 报告 `partial`；helper 失败固定退出码
   125 并输出 `xsgent-sandbox: ` 前缀。
3. **可写范围**：`workspace-write` 允许活跃工作区、额外可写根和 `/tmp`；`read-only`
   只允许 `/dev/null` 等必要 sink。额外可写根必须存在、是目录、非符号链接（首期没有
   CLI/工具入口）。
4. **文件工具与 shell 分开**：`write_file` 由进程内路径 fence 精确限制，不依赖 OS
   后端；`run_command` 必须经过 provider 包装。`read-only` 下 `write_file` 直接拒绝，
   shell 仍可执行但写入被内核拒绝。读取策略保持不变：shell 不限制读，`read_file`
   在非 danger 模式下仍限制在活跃工作区内。
5. **逐调用策略**：`Agent` 为每个工具调用构造 `SandboxExecutionPolicy`，工作区根取
   本次进程的 `--cwd`，不随会话 `meta.cwd` 移动；模型看不到伪造的权限变更消息，
   每回合 system prompt 重新携带当前轴、预设、后端与 enforcement。
6. **失败分类**：命令非零退出后先匹配 runner failure 规则，再匹配该后端的拒绝方言；
   Landlock 的拒绝方言除英文外兼容中文本地化输出（`权限不够` / `权限被拒绝`）。
7. **一次性升权**：`write_file` / `run_command` 增加成对字段
   `sandbox_permissions` + `justification`。参数校验失败不弹审批；只能向更宽模式升权，
   当前或更窄模式是 no-op；获批的 `allowed-once` 只覆盖当前这一次调用，不写入会话的
   长期权限状态。只要当前不是 `danger-full-access` 就公布这两个字段，即使后端不可用
   也保留获批升到 danger 的逃逸路径。

## 影响

- `workspace-write` 下工作区和 `/tmp` 内的写操作不再逐次询问，这是阶段 1 的显式行为
  变化。
- `read-only` 不再拒绝整个 `run_command`，而是允许执行、由内核拒绝写入；模型需要知道
  “命令可以跑，但写入会失败”。
- 没有可用后端时，受约束的 shell 命令报 `[sandbox: unavailable under ...]` 并提示
  升权；已在当前沙箱允许范围内的写法仍按模式执行。
- 不隔离网络、不隐藏进程可见性；`read_file` 与 shell 的读取范围仍不一致（shell 可读
  宿主任意路径），与设计稿的已定决策一致。

## 验证

- `pytest`：195 passed（fake provider 单测 + 本机真实 Landlock 集成测试；本机 bwrap
  探测失败，只验证了 profile 构造与探测降级逻辑）
- `ruff check src tests`：通过
- `pyright --pythonpath .venv/bin/python`：0 errors
- 本机实测：`workspace-write` 下工作区写成功、`$HOME` 写被拒；`read-only` 下命令可跑、
  写被拒；超时命令整组被杀；无后端时命令 fail-closed。
