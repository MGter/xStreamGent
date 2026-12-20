# 0004 M2 的取舍：会话持久化、chat 与上下文预算

日期：2026-12-20

## 背景

M2 要让 gent 日常可用：连续对话、退出后能续上、能看到 Token 用量，
并有处理长上下文的办法。核心约束是不能引入 agent 框架，且保持实现可读。

## 决定

### 1. 会话是只追加的 JSONL 事件日志

每个会话一个文件：`$XDG_DATA_HOME/gent/sessions/<id>.jsonl`
（默认 `~/.local/share/gent/sessions/`）。事件三种：

- `{"type": "meta", "version": 1, "id", "created_at", "cwd"}`：第一行；
- `{"type": "message", "message": {...}}`：一条 OpenAI 格式的消息（user / assistant / tool）；
- `{"type": "usage", "prompt_tokens", "completion_tokens", "total_tokens"}`：一次模型调用的用量。

只追加、不覆盖；加载时逐行重放。未知事件类型忽略（留给未来版本），
非法 JSON、缺少 `meta`、消息格式不完整都报 `SessionError`。
会话 id 用 `YYYYMMDD-HHMMSS-xxxxxx`，加载和生成路径时用正则
`^[A-Za-z0-9_-]{1,128}$` 校验，拒绝 `../`、`/` 等路径穿越。

**不保存 system 提示词**：它依赖当前权限模式，每次运行由 `build_system_prompt()`
重新生成。会话文件里只有真正的对话内容（user / assistant / tool）。恢复会话时
工作目录取本次命令的 `--cwd`，`meta.cwd` 只用于展示。

单次任务也会创建会话并打印 id（`--session <id>` 可继续），这样单次执行和 chat
共享同一套持久化逻辑。

### 2. chat 的结构：同步循环 + 每回合一个新的事件循环和 LLM 客户端

`gent chat` 用一个同步 `while` 循环读取输入（`input()`），每收到一条用户消息
就 `asyncio.run(_run_agent_turn(...))` 跑完这一回合。这样做的原因是：

- `AsyncOpenAI` 的底层客户端绑定在第一次使用它的事件循环上；
  实测用同一个客户端连续跑两次 `asyncio.run` 会报 `Event loop is closed`；
- 每回合新建 `LLM` 客户端、结束 `await llm.aclose()` 最简单，也不会跨循环复用连接；
- 按回车/D 退出聊天、Ctrl-C 取消当前回合而不退出聊天，逻辑都在同步循环里处理。

代价是每回合重新建立 HTTP 连接（无 keep-alive 复用），当前阶段可以接受。

chat 进入条件是 `gent chat`（只有一个参数且是 `chat`）；其他参数都按单次提问处理。
这是一个折中：`gent "chat"` 单次提问会被当成交互模式。

斜杠命令在本地处理、不发给模型：

- `/tools`：列出工具、描述和当前权限模式下的处理方式（允许/需确认/拒绝）；
- `/session`：显示会话 id、文件、消息数、累计用量、工作目录、权限模式和恢复命令；
- `/clear`：创建一个新的会话文件，旧会话保留；
- `/exit`：退出；`/help`：列出命令。

### 3. Token 用量

`LLM.stream_turn()` 请求时带 `stream_options={"include_usage": True}`，
SDK 会在最后一个只有 `usage` 的 chunk 里返回用量；把它收集到
`TurnComplete.usage`（`TokenUsage` 数据类，支持相加）。

`Agent` 每次模型调用后：

1. `session.record_usage(usage)` 累加并写一条 `usage` 事件；
2. 调用 `on_usage(本次用量, 累计用量)`，CLI 打印：
   `[用量] 本次 输入 X / 输出 Y / 合计 Z；累计 ...`。

   > 后续调整：展示格式已由 [0006](0006-terminal-rendering.md) 改为
   > `· 用量  本次 ...`，数值内容不变。

服务端没返回用量时不猜数字，只提示一次“服务端没有返回 Token 用量”。
恢复会话时累计值从 usage 事件重放得到。

### 4. 上下文预算与裁剪（不调用模型做摘要）

配置 `max_context_tokens`（`GENT_MAX_CONTEXT_TOKENS`，默认 128000）是输入侧预算。
估算不依赖具体分词器：ASCII 约 3 字符 1 token，非 ASCII（中文等）按 1 字符 1 token，
每条消息加 4 的固定开销；宁可高估。

`build_request_messages(system_prompt, history, max_tokens)` 每次请求前构造视图：

1. 按 user 消息把历史切轮；
2. 从最新一轮往前保留，装不下的旧轮整轮丢弃；
3. 如果最新一轮单独就超预算：先把超过 2000 字符的工具输出截断并加提示，
   再把更早的工具输出替换成占位符，仍超预算则把当前轮里最早的
   “assistant(tool_calls) + 其后的 tool 结果”整组丢弃（保持 tool_call 配对）；
4. 当前用户消息永远保留；如果它自己就超预算，不截断用户输入，让 API 报真实错误。

裁剪只作用于发给模型的请求视图，**不修改**会话文件里的完整历史。
发生裁剪时通过 `on_notice` 提示一次（省略了多少轮、缩短/丢弃了多少消息）。
工具输出在工具层另有 20,000 字符的硬上限（`MAX_OUTPUT_CHARS`），
两层限制相互独立。

### 5. 消息记录的时机

- 用户消息在调用模型前就写入会话：即使请求失败/被取消，重启后也能看到用户问过什么；
- assistant 回复在流式结束、拿到完整 `TurnComplete` 后写入；
- 每个 tool 结果执行完立即写入；
- 因此取消一轮后，会话里可能留下“用户消息没有对应回复”，这是可接受的；
  下次请求时模型会看到最后一条是 user。

## 已知限制 / 待改进

- 没有 prompt_toolkit：没有输入历史、补全，行编辑能力取决于终端；
- 没有 `/compact` 和模型摘要式压缩；裁剪是确定性的，可能丢掉旧轮里的有用信息；
- Token 估算是启发式，不是模型精确分词；
- 预算只估算消息内容，不包含工具 Schema 和模型输出预留；
- 会话文件尾部的半行（写盘过程中崩溃）目前按损坏报错，不自动修复；
- 没有删除/列出会话的命令，用户需要手动管理 `~/.local/share/gent/sessions/`；
- 恢复会话时若工作目录与 `meta.cwd` 不同，没有任何警告（工具以本次 `--cwd` 为准）。

## 验收记录

- `uv run ruff check .`：通过
- `uv run pyright`：0 errors
- `uv run pytest`：92 passed（新增 session / context / chat / usage 相关测试）
- Magpie `group/swam` 真实模型验收：
  - 单次任务记住“幸运数字 42”，打印 `[用量]` 与会话 id，JSONL 文件里
    `meta` / `message` / `usage` 事件顺序正确；
  - 用 `--session <id>` 恢复再问“我的幸运数字是多少”，回答 42，
    累计用量从 796 增长到 1575；
  - `gent chat` 两轮对话（7 被记住），`/tools` 显示三档处理方式，
    `/session` 显示消息数与累计用量，`/clear` 用新 id 开始空会话，`/exit` 退出 0。
