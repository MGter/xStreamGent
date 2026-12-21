# 0018 MCP 客户端

日期：2026-12-21
状态：已实现
前置：M3「MCP 客户端：连接一个现成 MCP server 并把其工具加入注册表」、
[0002 M1 工具与 Agent 循环](0002-m1-tools-and-agent-loop.md)、
[0010 Linux 沙箱与一次性升权](0010-sandbox-stage-2.md)

## 1. 范围

- 只做 MCP **工具**（`tools/list` + `tools/call`）。resources / prompts / sampling /
  elicitation / roots 暂不接入。
- 传输：stdio（`command` + `args`）与 Streamable HTTP（`url`）。旧版 HTTP+SSE 不支持。
- 依赖官方 `mcp` Python SDK（2.x，`mcp.Client`），协议版本由 SDK 自动协商。

## 2. 配置

```toml
[mcp_servers.<名字>]          # 名字：[A-Za-z0-9_-]{1,32}，会拼进工具名
command = "..."               # stdio；与 url 二选一
args = ["..."]
env = { K = "v" }             # 明文环境变量
env_vars = ["GITHUB_TOKEN"]   # 从当前环境转发
cwd = "."                     # 相对 --cwd；默认 --cwd
url = "https://..."           # Streamable HTTP
headers = { K = "v" }
bearer_token_env_var = "TOKEN"
enabled = true
trust = false                 # 整个服务器免逐次审批
trusted_tools = []            # 单个工具免逐次审批（原始工具名）
enabled_tools = [...]         # 白名单；省略 = 全部
disabled_tools = []           # 黑名单
startup_timeout_seconds = 30
tool_timeout_seconds = 120
```

- 只从配置文件读取，不提供环境变量覆盖（结构化表不适合环境变量）。
- 未知键、command/url 同时出现或都缺、stdio 专用键用于 HTTP 服务器（反之亦然）都直接
  报 `ConfigError`：拼错键名静默忽略会让人以为配置生效了。
- 密钥不进配置：用 `env_vars` / `bearer_token_env_var` 在**连接时**从环境读取。

## 3. 连接生命周期：后台线程 + 专用事件循环

问题：行模式每个回合都是一次新的 `asyncio.run`（见 0004），而 MCP 连接由 anyio 任务组
持有，必须在同一个事件循环、同一个任务里打开和关闭。每回合重连 stdio 服务器（`npx`
冷启动常常数秒）不可接受。

决定：`McpManager`（`src/xsgent/extensions/mcp_client.py`）

- 按需启动一个守护线程跑专用事件循环；每个服务器一个常驻任务，按
  `AsyncExitStack → transport → Client(...)` 打开，等待 stop 事件，退出时在同一任务里关闭。
- 调用方在任意事件循环里通过 `run_coroutine_threadsafe` + `asyncio.wrap_future` 转发请求；
  调用方被取消（Ctrl-C、TUI 中断）时，`wrap_future` 会把取消传到后台任务。
- `chat` / `resume` / `run` / `tui` 启动时创建管理器并 `warm_up()`（后台并发连接，不阻塞
  横幅和输入）；每回合开始 `await start()` 等连接结束，把就绪服务器的工具注册进本回合的
  `ToolRegistry`。
- 退出时 `close()`：通知各服务器停止，最多等 5 秒后取消，再停事件循环；同时注册 `atexit`
  兜底。
- 行模式与 TUI 共用同一套代码；子代理复用父级注册表，因此也能用 MCP 工具。

stdio 服务器的子进程由 SDK 以 `start_new_session=True` 启动，终端 Ctrl-C 不会误杀它们；
服务器 stderr 写入 `~/.xsgent/logs/mcp/<名字>.log`，避免搅乱行模式输出或 TUI 画面。

## 4. 工具映射

- 工具名：`mcp__<server>__<tool>`。OpenAI 兼容接口要求 `^[a-zA-Z0-9_-]{1,64}$`：非法字符
  替换成 `_`；被改写或超长时截断并附 8 位 sha1 后缀，避免两个原始名映射到同一名字。
- 参数：直接使用服务器的 `inputSchema`（补齐 `type: object` / `properties`）。`Tool` 新增
  `parameters`（原始 JSON Schema）与 `args_model=None` 的分支：注册表只校验“是 JSON 对象”，
  其余交给服务器校验并把错误回传模型。
- 描述：前缀 `[MCP 服务器 X 的工具 Y，在 xsgent 沙箱之外执行]`，截断到 1000 字符
  （有些服务器描述很长，会撑大每轮请求）。
- 结果：`text` 原样拼接；`image`/`audio` 只给类型和大小；嵌入资源有文本则展开，二进制只给
  URI；`resource_link` 给名字和 URI；无内容块时回退 `structuredContent` 的 JSON。
  `isError=true`、超时、连接断开都转成 `ToolError`，作为错误文本回传模型，不让循环崩掉。

## 5. 安全：审批而不是沙箱

MCP 服务器是用户自己配置的外部进程/远程服务，xsgent 的 bwrap/Landlock/ACL 沙箱管不到它
（它本身就是“工作区之外的能力”）。决定：

- `Tool.requires_approval`：MCP 工具默认 `True`。Agent 循环在 **非 danger 模式**下每次调用前
  发起普通审批（`requested_mode=None`，`display_reason` 说明“在沙箱之外执行”），只有
  `allowed-once` 才执行；拒绝/取消/无应答者都不调用服务器。
- `danger-full-access` 不询问（与该预设“跳过沙箱与审批”的语义一致；它的审批策略是
  `never`，若仍走审批会把所有 MCP 调用拒掉）。
- `trust = true` / `trusted_tools` 豁免逐次审批，由用户显式声明。服务器自报的
  `readOnlyHint` 只作展示信息，**不**作为放行依据（规范也明确不可信）。
- stdio 服务器只继承 SDK 的安全环境变量白名单（`HOME`、`PATH` 等）加配置里显式给出的
  变量，拿不到 `XSGENT_API_KEY` 等。

## 6. 失败处理与命令

- 某个服务器启动失败/超时不影响其它服务器和内置工具；失败在下一回合开始时以 notice 提示
  **一次**，之后静默（`/mcp` 可查看错误与日志路径）。
- `/mcp`：列出服务器、传输与目标、状态、服务器信息、工具及是否需确认。
- `/mcp restart [名字]`：断开并重连全部或指定服务器（运行中进程崩溃后用它恢复）。
- `/tools` 追加 MCP 工具，并按当前权限显示 `[允许]` / `[需确认]`。

## 7. 暂不做

- resources / prompts 与 `notifications/tools/list_changed` 的自动刷新（目前 `/mcp restart`
  手动刷新）。
- OAuth（SDK 有 `mcp.client.oauth`，需要浏览器回调流程，等有真实需求再接）。
- 按会话/工作区的 MCP 配置（目前只有全局 `config.toml`）。
- 把 MCP 工具调用写进专门的审计事件（目前审批事件 `approval/asked` 已记录工具名）。
