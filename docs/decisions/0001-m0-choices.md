# 0001 M0 的取舍：异步、SDK 流式、配置优先级

日期：2026-12-20

## 背景

M0 只要求 `gent "问题"` 流式输出并干净退出，但有些选择会直接影响 M1 的工具循环，
现在定下来可以避免返工。

## 决定

### 1. 从 M0 起就用 `asyncio`

主循环、LLM 调用都是 `async`。M1 的并行工具调用、流式 tool-call 拼装和
用户中断都依赖可取消的异步任务；如果 M0 写成同步版本，M1 需要重写主循环。

代价：单轮问答多了一层 `asyncio.run`。可以接受。

### 2. 用 `openai` SDK，不手写 SSE 解析

`AsyncOpenAI(...).chat.completions.create(stream=True)` 返回异步迭代器，负责
SSE 解析、重试和连接管理。学习重点在 Agent 循环本身，SSE 细节不是 M0 的目标。
后续如果 SDK 行为不满足需求，再用底层 HTTP 客户端手写 SSE。

SDK 的 `max_retries=2`、`timeout=60s` 先在构造客户端时固定。请求失败统一转成
`LLMError`，CLI 以退出码 1 和一行错误信息结束，不打印 traceback。

### 3. 配置优先级：环境变量 > 配置文件 > 默认值

- API key：`GENT_API_KEY`，回退 `OPENAI_API_KEY`；
- base URL：`GENT_BASE_URL`，回退 `OPENAI_BASE_URL`，默认 `https://api.openai.com/v1`；
- 模型：`GENT_MODEL`，默认 `gpt-4o-mini`。

配置文件为 `$XDG_CONFIG_HOME/gent/config.toml`。空字符串视为未设置，允许
环境变量里残留空值时不遮挡文件配置。API key 使用 `SecretStr` 保存，避免意外
出现在日志/报错里。

### 4. 只兼容 OpenAI 接口

M0 只依赖 OpenAI Chat Completions 接口，不做多厂商适配层。任何兼容网关都可以
通过 `base_url` + `model` 接入。

本地开发验收使用 Magpie 的 OpenAI 兼容网关：

- base URL：`http://127.0.0.1:3425/v1`
- 模型：`group/swam`（Magpie 里该路由组的显示名是 `swarm`，id 拼写为 `swam`）
- key：`~/.dsh/.env` 中的 `MAGPIE_GATEWAY_KEY`

key 不写入仓库，也不写进配置文件示例。

### 5. Ctrl-C 语义

`KeyboardInterrupt` 在主入口捕获，输出“已取消。”后以退出码 130 结束。
`asyncio.run` 会取消正在进行的流式任务并关闭 HTTP 流。

## 验收记录

- `uv run ruff check .`：通过
- `uv run pyright`：0 errors
- `uv run pytest`：16 passed
- 通过 Magpie `group/swam` 真实调用，`gent "用一句话介绍 TCP 三次握手"` 流式输出并退出 0
- 本地慢速 SSE 服务：分片按约 1.5s 间隔到达终端，确认不是整体缓冲
- 流式过程中发送 SIGINT：退出码 130，stderr 为空，无 traceback
