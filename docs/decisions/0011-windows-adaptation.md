# 0011 Windows 平台适配

日期：2026-12-21

## 背景

项目原先按 Linux 开发和验证：`run_command` 固定用 `bash -c`，超时用
`os.killpg(..., SIGKILL)` 杀进程组，沙箱只有 Linux 的 bwrap/Landlock 实现。在 Windows
上实测发现：命令超时时 `os.killpg` 抛 `AttributeError` 且子进程不会被杀；
`read_file` 读目录抛 `PermissionError` 而不是按目录报错；新增的沙箱测试直接创建符号
链接，在未开启开发者模式时因权限不足失败；`run_command` 默认预设
`workspace-write` 因没有沙箱后端而 fail-closed，但错误信息没有说明原因。用户要求
做 Windows 适配并测试、提交。

## 决定

1. **平台 shell**：POSIX 继续用 `bash -c`；Windows 用 `%COMSPEC% /d /s /c`
   （默认 cmd.exe，返回 argv 的辅助函数为 `shell_argv`）。不经过沙箱的 Windows
   命令通过 `create_subprocess_shell` 启动，避免 `list2cmdline` 把命令里的双引号
   转义成 cmd 不认识的 `\"`；经过 provider 包装或 POSIX 的命令仍用
   `create_subprocess_exec`。工具描述和系统提示词随平台说明 shell 方言（cmd.exe /
   bash）。
2. **超时终止**：POSIX 保持 `start_new_session=True` + `os.killpg(SIGKILL)`；
   Windows 用 `CREATE_NEW_PROCESS_GROUP` 启动，超时后调用
   `taskkill /PID <pid> /T /F` 杀整棵进程树，失败再退回 `proc.kill()`，最后统一
   `await proc.wait()` 回收。两条路径都避免留下仍然运行的子进程。
3. **输出解码**：POSIX 仍按 UTF-8 容错解码；Windows 先试 UTF-8（Python 等子进程），
   失败再按 `GetOEMCP()` 得到的控制台 OEM 代码页（中文系统为 cp936）解码。不能用
   `locale.getpreferredencoding()`：`PYTHONUTF8=1` 时它返回 utf-8，而 cmd 仍按 OEM
   代码页输出。
4. **沙箱边界**：本轮不实现 Windows 原生沙箱。`select_sandbox_provider()` 在非 Linux
   平台显式返回 `None`，不再做无意义的 bwrap/Landlock 探测；受约束模式（
   `workspace-write` / `read-only`）的 `run_command` 继续 fail-closed，错误信息明确写出
   “当前平台没有可用的沙箱后端（仅 Linux 支持 bwrap/Landlock）”，并保留升权到
   `danger-full-access` 的提示。CLI 启动警告给出 WSL 或一次性升权两条路径。文件工具
   的路径 fence 与审批逻辑不变。
5. **目录错误统一**：`read_file` 在读取前检查 `path.is_dir()`，让 Windows 与 POSIX
   都返回“目标是目录，不是文件”（Windows 对目录 `open()` 抛 `PermissionError`）。
6. **测试平台化**：需要 shell 语法的命令按平台选择（cmd 用
   `echo oops 1>&2 & exit 3`、`ping -n 6 127.0.0.1 >nul`，POSIX 保持原命令）；fake
   provider 改用 `sys.executable -c` 避免依赖 bash；符号链接用例拆出并在无法创建
   链接时 skip；沙箱探测顺序用例仅在 Linux 运行，另加非 Linux 返回 `None` 的用例；
   新增 `shell_argv`、OEM 解码回退与提示词 shell 说明的单元测试。
7. **类型检查**：Windows 上 pyright 的类型存根缺少部分 POSIX 属性
   （`os.killpg`、`signal.SIGKILL`、`os.O_PATH`、`os.O_CLOEXEC`、readline 的历史 API），
   用带说明的定向 `pyright: ignore` 标注，不关闭全局检查。

## 影响

- Linux 行为保持不变；Linux 沙箱后端、探测与集成测试逻辑未改动。
- Windows 上默认预设下 `run_command` 仍会 fail-closed：要执行命令需单次升权到
  `danger-full-access`（此时无沙箱隔离），或改在 WSL 里运行以获得完整沙箱能力。
- Windows 上命令使用 cmd.exe 语法，模型通过系统提示词与工具描述得知这一点。
- Windows 自带 Python 没有 `readline` 模块，输入历史与斜杠命令补全保持原有降级行为
  （`ImportError` 时返回 None），本轮未引入额外依赖替代它。
- 适配后 Windows 上 `pytest`、`ruff`、`pyright` 均可直接通过；之前 3 个环境相关的
  失败全部消除。

## 验证

- Windows 本机：`uv run pytest -q` → 193 passed, 7 skipped（5 个 Landlock 集成测试
  + 符号链接权限 skip + Linux 沙箱探测顺序 skip）；`uv run ruff check src tests` →
  All checks passed；`uv run pyright` → 0 errors。
- Windows 实测：cmd 回显中文正确解码；超时命令通过 `taskkill /T /F` 连同子进程一起
  终止（子进程延迟写文件未出现）；默认预设下 `run_command` 返回带平台原因的
  fail-closed 错误与升权提示。
- POSIX 分支保持原逻辑；本机为 Windows，未重跑真实 Linux 沙箱集成测试。

## 后续

2026-12-21 补充了 [决策 0013](0013-windows-acl-sandbox.md)：Windows 不再只有
fail-closed，新增受限令牌 + Low 完整性 + NTFS ACL + Job Object 的写隔离后端；
本文第 4 条“非 Linux 平台返回 None / Windows 命令只能 fail-closed”的内容由 0013
取代。
