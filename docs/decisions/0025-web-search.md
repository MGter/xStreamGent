# 0025 联网搜索工具 web_search（可配置外部搜索 API）

日期：2026-12-22
状态：已实现（已被 [0034](0034-deepseek-official-web.md) 扩展）
需求：R-0037

> **扩展说明**：本决策后续已由 [0034 DeepSeek 官方网页搜索与抓取接入](0034-deepseek-official-web.md) 扩展，新增 `deepseek-official` 原生通道、多查询并发、`web_fetch`、`web_digest` Micro-Fork、Web 设置 `web-search.json` 与 `wait=false` 异步回注。

## 背景

xsgent 之前只有工作区内的 `grep` / `glob` / `outline` / 符号检索和通过 MCP 接入的外部工具，
没有内置联网搜索。模型需要最新信息或工作区外的文档时无法主动检索。

## 方案

- **提供方可插拔**：`src/xsgent/agent/web_search.py` 内置五家，默认 DeepSeek：
  - `deepseek`（默认）：`POST {base_url}/v1/tools/search`，Bearer 鉴权，body `query / count / need_content=false`，解析 `results` 并优先取 `summary`、其次 `snippet` / `content`；默认 base `https://api.deepseek.com`，参考 <https://api-docs.deepseek.com/zh-cn/guides/search/>
  - `tavily`：`POST {base_url}/search`，Bearer + body `api_key`
  - `brave`：`GET {base_url}/res/v1/web/search`，头 `X-Subscription-Token`
  - `serper`：`POST {base_url}/search`，头 `X-API-KEY`
  - `searxng`：`GET {base_url}/search?format=json`，无需 key，必须配置 `base_url`
  默认 `base_url` 指向各家官方地址，可用配置/环境变量改成代理或自建实例。
- **配置驱动注册**：`~/.xsgent/config.toml` 的 `[web_search]` 或 `XSGENT_WEB_SEARCH_*`
  任一出现才启用；也支持 `DEEPSEEK_API_KEY` / `TAVILY_API_KEY` / `BRAVE_SEARCH_API_KEY` /
  `SERPER_API_KEY` 作为默认 key。未显式写 `provider` 时按已设置的提供方 key 推断，否则默认
  `deepseek`。未配置时 `web_search` 不注册，默认 14 个工具的列表与测试保持不变。
- **HTTP 客户端用标准库 `urllib.request`**：避免为单个可选工具引入新依赖；
  `_http_request()` 独立成模块级函数便于测试替换，请求在 `asyncio.to_thread` 中执行，不阻塞事件循环。
- **只读并发**：`Tool(..., read_only=True)`，不读也不写工作区、不需要审批；远端工作区下
  `workspace_registry` 在远端工具表上追加本地注册的 `web_search`。
- **参数与输出**：`query` 1–500 字符；`max_results` 可省略（用配置值，默认 5），范围 1–10；
  输出编号的标题、链接与折叠空白后的摘要（每条最多 500 字符），整体受 `truncate_output` 限制。
- **错误**：缺少/非法参数由 Pydantic 校验；网络异常、401/403、402（余额不足）、408/429（超时/限流）、5xx、非 2xx、非法 JSON、
  顶层非对象都转成中文 `ToolError`，模型可据此决定是否重试或换词。

## 配置示例

```toml
[web_search]
provider = "deepseek"        # deepseek | tavily | brave | serper | searxng
api_key = "sk-..."           # 也可用 DEEPSEEK_API_KEY / TAVILY_API_KEY / ...
# base_url = "https://api.deepseek.com"  # searxng 必填
max_results = 5              # 1–10
timeout_seconds = 20         # 0 < t <= 120
```

环境变量：`XSGENT_WEB_SEARCH_PROVIDER`、`XSGENT_WEB_SEARCH_API_KEY`、
`XSGENT_WEB_SEARCH_BASE_URL`、`XSGENT_WEB_SEARCH_MAX_RESULTS`、
`XSGENT_WEB_SEARCH_TIMEOUT_SECONDS`，优先级为环境变量 > 配置文件 > 默认值。

## 边界

- 未实现网页正文抓取、缓存或结果去重，返回的是搜索 API 的摘要；模型不应把摘要当作已验证事实。
- 搜索内容会发送给所选外部搜索服务，需自行评估隐私与配额。
- 历史 Docker/HTTP 示例服务 `xsgent-service` 不读取该配置（已按 [0044](0044-retire-reference-http-service.md) 退役）；正式 Harness 的 `workspace_registry` 接入。
- 不依赖真实网络的测试通过 monkeypatch `_http_request` 覆盖四家解析与错误映射。
