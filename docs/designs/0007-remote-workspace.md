# 0007 远程工作区：通过 SSH 把本地操作映射到远端（“远程映射本地虚拟化”）

> **当前补充**：原 R1–R10 记录的是当时 SSH 真机验证，不代表所有当前平台组合。policy v2 已接入客户端与宿主严格能力校验；旧宿主、未验证能力或工作区不匹配时拒绝 strict。实际用户用法见[使用手册](../usage.md)，待验证授权及路径域见 [0036](0036-process-environment-and-sandbox-hardening.md) 与 [当前状态](../current-status.md)。

日期：2026-12-22
状态：R1–R10 已实现并在真机验证（2026-12-22）。

## 1. 目标

用户在本机运行 xsgent（模型、会话、审批、TUI 都在本地），但**工作区在另一台机器上**。
给出 `user@host:/path`（和可选的密码）后，所有“碰工作区”的操作——读写编辑文件、grep/glob、
符号导航、LSP、执行命令、后台命令、git 状态、项目指令、环境信息——都在远端原生执行，
模型看到的工具、路径和结果与本地工作区完全一致（“本地以为是在本地操作”）。

非目标（第一版）：远端 Windows / macOS；端口转发、文件同步、远端 GUI；子代理 worktree 隔离
（远端模式下降级为共享工作区）；`/rewind` `/history` 等在本地跑 git 的斜杠命令。

## 2. 方案：远端工具宿主（tool host）

```
本地 xsgent ──(模型/会话/审批/TUI)──┐
                                     │ JSON Lines RPC（ssh 的 stdin/stdout）
ToolRegistry: 工作区工具 handler ────┼──► ssh user@host python3 -m xsgent.remote.host --root /path
  = 转发到远端                       │      └─ 远端用同一份 xsgent 代码构建工具注册表，原生执行
本地工具（todo_write、subagent、MCP…）留在本地
```

为什么不是 sshfs 或逐工具改 SFTP：grep/构建/clangd 必须跑在远端真实环境里才对；
工具代码已经按 ToolRegistry 组织，换“执行位置”比改 60 多处文件/进程访问更完整、更小。

## 3. 条目

- [x] **R1 远端宿主包（bundle）**：本地把 `xsgent` 源码 + 远端需要的第三方依赖
  （只有 `pydantic` / `pydantic_core`，按远端 Python 版本与架构用 `uv pip install --target
  --python-platform --python-version` 下载对应 wheel）打成 tar.gz，以内容哈希命名；
  本地缓存在 `~/.xsgent/remote/bundles/`，远端放在 `~/.cache/xsgent-host/<hash>/`，
  已存在则不重复上传。
  验收：首次连接上传、第二次跳过；远端 `python3 -I` 只靠该目录能 `import xsgent.agent.tools`。
  *实施调整*：项目要求 Python ≥3.12（`StrEnum`、`tomllib` 等），而目标机只有 3.10。没有把代码降级，
  而是远端没有 ≥3.12 时上传 uv 管理的独立 CPython 3.13（去掉 test/tkinter 等后约 28 MB，只传一次），
  远端因此**不需要预装任何东西**。本机装了的 tree-sitter 可选依赖按同版本一并带上（失败不阻塞），
  远端的符号导航与本机能力一致；app 目录只保留最近 3 个。
- [x] **R2 宿主进程 `xsgent.remote.host`**：在远端 `--root` 下构建默认工具注册表
  （远端自己选择沙箱后端 bwrap/landlock），按行读 JSON 请求、按行写 JSON 响应，并发执行请求。
  方法：`hello`（协议版本、平台、Python、工具清单、沙箱后端）、`execute`（工具名 + 原始参数 +
  沙箱策略）、`context`（项目指令 + 缺 AGENTS.md 提示 + 环境信息）、`stat`（read_file 去重用）、
  `checkpoint`（回合前 git 检查点）、`shutdown`。stdout 只走协议，日志走 stderr。
  验收：本地用子进程直接跑宿主（不经 ssh）完成 hello/execute/context 往返。
- [x] **R3 本地客户端 `RemoteWorkspace`**：解析 `user@host[:port]:/path`；用系统 `ssh`
  （沿用 `~/.ssh/config`、密钥、ssh-agent、known_hosts）启动宿主；请求 id 复用一条连接并发；
  探测远端 Python/架构 → 部署 bundle → 启动；连接断开时下次调用自动重连一次；
  密码认证：`XSGENT_SSH_PASSWORD` 或交互输入，通过临时 `SSH_ASKPASS` 脚本交给 ssh，
  密码不写进磁盘上的配置和日志。
  验收：错误主机/路径给出可读错误；kill 掉宿主后下一次调用重连成功。
  *实施调整*：ControlPath 放在 `~/.xsgent/remote/cm/%C`；目录太长（Unix socket 路径上限）时退回
  临时目录下按 uid 区分、权限 700 的短目录。断线后 `execute` 不自动重放（避免重复写），其他方法重连重试一次。
- [x] **R4 远程注册表**：`build_remote_registry(workspace)` 生成与本地同名同 Schema 的工具，
  handler 替换为转发（参数校验仍在本地做，转发 `model_dump_json`）；以远端工具清单为准
  （远端有 clangd 就注册 lsp_*，本地没有的工具不出现）；`registry.remote` 指向客户端，
  `registry.provider` 换成只报告远端沙箱后端的描述对象。
  验收：read/write/edit/grep/glob/run_command/后台命令在远端生效，读后写校验在远端成立。
- [x] **R5 提示词与上下文**：远端模式下系统提示词的项目指令（AGENTS.md）、“先写 AGENTS.md”
  提示和 Environment 段都取自远端（`context` 方法），并在 Environment 里注明
  `Remote workspace via SSH: user@host:/path`；read_file 去重、git 检查点走远端；
  子代理 `isolation=worktree` 在远端模式下降级为共享工作区并说明原因。
  验收：`/prompt` 预览里看到远端的平台、分支和 AGENTS.md。
  *追加*：TUI 文件浏览器（列目录、预览、Git 面板、文件搜索）经宿主的 `listdir` / `read_bytes` /
  `exec`（只允许 git、rg）在远端执行；外部编辑器用 `ssh -t` 在远端打开。
- [x] **R6 CLI 接入**：`run`、`chat`、`tui` 增加 `--remote user@host:/path`（也读
  `XSGENT_REMOTE`）；新增 `xsgent remote check <target>`：部署并做一轮只读自检
  （hello、读文件、grep、执行 `uname -a`），打印结果。会话的工作区记录为 `ssh://user@host/path`。
  验收：`xsgent remote check` 对真机通过；`xsgent run --remote … "问题"` 能完成一回合。
- [x] **R7 权限与安全**：审批仍在本地；远端写入/命令受远端沙箱约束（远端无后端时 fail-closed，
  与本地规则一致）；宿主只接受协议内方法；bundle 目录权限 700；不在远端留下密码。
  验收：read-only 下远端写入被拒；越界路径被拒。
- [x] **R8 自动化测试**：传输层可替换（测试里用本机子进程代替 ssh），覆盖协议往返、
  并发请求、错误传递、重连、注册表转发、提示词远端化、bundle 缓存命中。
  验收：`uv run pytest` 全绿，`ruff`、`pyright` 无错误。
- [x] **R9 真机验证**：对 `user@192.0.2.10`，只读测试用已有子目录，写入测试在新建的
  `~/xsgent-remote-test`（git 仓库）里进行，不改动其它已有文件；跑 `remote check` 与
  一回合真实模型对话（读文件、grep、改文件、跑命令）。
  验收：记录在本文 §5。
- [x] **R10 文档**：README 增加远程工作区用法；本文标记完成状态。
- [x] **R11 会话中连接（`/remote`）**：TUI 弹表单（主机、账号必填；密码、端口、工作区可留空），
  未填工作区时连上后用目录选择框挑选；`chat` 模式逐项询问，密钥被拒才问密码。
  `/remote cd [目录]` 换目录，`/remote off` 断开回到本机，`/remote status` 查看。
  连接后总是新开会话；远端会话正在运行时不允许切换或断开。
  *随之调整*：`workspace_registry(root)` 按 root 判断走远端还是本机（此前连着远端时一律走远端，
  本机会话会被误送到远端）；会话 meta 增加 `remote`（`ssh://user@host`），打开会话前核对机器。
  *追加*：在会话列表选中未连接的远端会话时直接连接并打开（原来只提示“请先连接”）；
  同一台机器换目录时沿用已有凭据，其他情况弹出锁定了机器与目录的表单并立即用密钥连接。
  命令行恢复远端会话（`resume`、`--resume`、`--session`）也先自动连接，不再落到本机当前目录执行；
  `--remote` 指向另一台机器时报错退出。

## 4. 协议

一行一个 JSON 对象（UTF-8）。请求 `{"id": 1, "method": "execute", "params": {...}}`；
响应 `{"id": 1, "result": ...}` 或 `{"id": 1, "error": {"type": "ToolError", "message": "..."}}`。
界面辅助方法：`browse`（选工作区用，任意目录的子目录名，不限工作区内）、`listdir`、`read_bytes`（base64）、`exec`（`argv[0]` 只能是 git / rg，cwd 为工作区根）。
`ToolError` 在本地还原成 `ToolError`，其他错误包装成 `ToolError("远端错误：…")`。
`execute.params`：`name`、`arguments`（JSON 字符串）、`policy`（`mode`、`workspace_root`、
`additional_writable_roots`、`session_id`）。协议版本不一致时 `hello` 报错并提示重新部署。

## 5. 真机验证记录

目标机：`user@192.0.2.10`（Ubuntu 22.04，Linux 5.19，x86_64，系统 Python 3.10，有 bwrap、clangd、rg、gcc）。
只读测试用已有目录 `~/mediatransform`（属 root，对 user 只读）；写入测试只在新建的
`~/xsgent-remote-test`（git 仓库，`calc.c` + `Makefile`）里进行。

| 项目 | 结果 |
|---|---|
| `xsgent remote check …:~/mediatransform` 首次 | 上传运行时 + app，约 20 s；宿主 Python 3.13.18，沙箱 bwrap（full），远端有 clangd 故注册 lsp_* |
| 再次 `remote check` | 缓存命中不上传，约 1.1 s |
| glob / read_file / grep / run_command | 全部在远端执行，单次 20–190 ms |
| `xsgent run --remote …:~/xsgent-remote-test "加 mul 并 make test"`（真实模型） | 模型先按新规则写 AGENTS.md，再 `edit_file` 改 calc.c，远端 `make test` 输出 5 / 20；报告主机名 ubuntu22、gcc 11.4.0 |
| read-only 下 write_file / `touch` | 被拒 / 被远端 bwrap 拦截（Read-only file system），未留下文件 |
| workspace-write 下写工作区外 | 被远端 bwrap 拦截，未留下文件 |
| 越界读取 `/etc/passwd` | 被拒（路径越界） |
| 后台命令 + `command_output` | 正常（tick1–3，退出码 0） |
| 5 个 `sleep 1` 命令并发 | 1.1 s 完成（同一条连接并发） |
| 远端 clangd `lsp_definition` | 正常定位 `mul` 定义 |
| 远端 `pkill` 宿主后再调用 | 自动重连成功 |
| 无头 TUI（Textual pilot） | 文件列表、`calc.c` 预览、Git 面板（`main@af9867a` 与改动文件）均为远端内容 |
| 收尾检查 | 远端无残留文件、无残留宿主进程；`~/.cache/xsgent-host` 只留 3 个 app 目录 + 1 个运行时 |

实施中发现并修复：`--remote` 包装器闭包引用被重新赋值导致无限递归；XSGENT_HOME 较长时
ControlPath 超出 Unix socket 上限。未在真机验证：密码认证（目标机用密钥登录；`SSH_ASKPASS`
流程有单元测试覆盖参数与环境）。
