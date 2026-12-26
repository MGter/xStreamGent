# 0034 DeepSeek 官方网页搜索与抓取接入（扩展 0025）

日期：2026-12-26
状态：已实现
需求：R-0049
关联：扩展 [0025](0025-web-search.md)；设计 [0021](../designs/0021-deepseek-official-web-search-and-fetch.md)

## 背景

[决策 0025](0025-web-search.md) 引入了可插拔的 `web_search`，但在对齐 DeepSeek 官方契约与防上下文污染方面仍有明显缺口：缺少多查询并发、`web_fetch` 正文抓取、独立搜索模型通道、严格的响应校验与禁重定向、凭据复用、无工具隔离裁剪以及跨回合异步回注。

## 方案

1. **两条 DeepSeek 官方通道**：
   - `provider = "deepseek"`（默认）：直连 Search/Fetch API（`POST {base}/v1/tools/search` 与 `/fetch`），不消耗模型轮次；严格校验 `results[]`（`url`/`title`/`snippet`/`summary`/`date`），单实例 5 QPS 滑动窗口限速（仅约束本进程，Fetch 不限速）。
   - `provider = "deepseek-official"`：Anthropic 兼容 Messages API + `web_search_20250305` 服务端工具（`POST {base}/anthropic/v1/messages`），双头鉴权（`x-api-key` + `Authorization: Bearer`）+ `anthropic-version: 2023-06-01`；只取结构化 `web_search_tool_result` 块（无块即报错，从不把模型文本当结果）；`model` 默认 `deepseek-v4-flash`，与聊天模型完全独立。
2. **多查询并发与部分成功语义**：
   - `web_search` 新增 `queries` 参数（1–`search_max_queries`，默认 10），与单 `query` 合并去重后并发扇出；完全相同查询只请求一次。
   - **部分成功返回 + 显式列出失败查询与原因**，仅全部查询失败时才抛 `ToolError`。
   - 未启用 `web_digest` 时按排名轮询合并、URL 去重并截断；`_SessionSearch.calls` 按实际有效查询数累加。
3. **新增 `web_fetch` 工具**：
   - 仅在 `deepseek` / `deepseek-official` 且 `fetch = true` 时注册；只接受合法 `http://` 或 `https://` 地址，调用 Fetch API 返回 Markdown 正文，不降级本地抓取。
   - 单页上限 `fetch_max_chars`（默认 200000），先 `redact()` 脱敏并写 `out-N` 留底。
4. **凭据复用与自动启用**：
   - 密钥按 `XSGENT_WEB_SEARCH_API_KEY` → 提供方 env → 配置 `api_key` → `[web_search] source` 指定来源 → 自动回退严格匹配主机名 `api.deepseek.com` 的模型来源（禁止子串匹配防仿冒）解析。
   - 存在 `api.deepseek.com` 且带密钥的模型来源时，默认按 `provider = "deepseek"` 自动启用；可用 `enabled = false` / `XSGENT_WEB_SEARCH_ENABLED=0` 强制关闭。
5. **隔离裁剪层 `web_digest` Micro-Fork**：
   - 模型统一归口 `[aux_models] web_digest`（`XSGENT_WEB_DIGEST_MODEL`），未配置时跟随主模型。
   - 对超过 `digest_threshold_chars`（默认 3000）的 `web_search` 候选池与 `web_fetch` 长正文（按 Markdown 标题/段落切块），调用无工具单轮 `generate_structured`（`purpose="web_digest"`）按问题抽取证据。
   - `url` / `title` / `published_at` 一律由代码按候选 ID 回填，丢弃未知 ID 与编造的 `need_fetch_urls`；检测 `injection_warning` 时显式告警；未明显缩短（≥ 90%）或失败时自动回退确定性裁剪 + `out-N` 留底。
6. **Web 设置与持久化（Phase C）**：
   - 新增 `~/.xsgent/web-search.json`（0600 原子写），读取优先级：`环境变量 > config.toml [web_search] > web-search.json > 默认值`。
   - `config.toml` 存在 `[web_search]` 时只读优先，Web 设置保存不会覆盖它；界面支持编辑 `web_search` 各开关与 `aux_models.web_digest`。
7. **可选异步回注层 `wait=false`（Phase D）**：
   - `web_search` 与 `web_fetch` 新增 `wait: bool = True`；显式 `wait=false` 时提交后台任务立即返回 `job_id`（`web-N`）与 `status: "running"`，完成后经 `InboxEnvelope(kind="web_result")` 热注入。
   - 五条硬边界：回合收尾守卫（在飞任务未结时自动等待并继续下一拍）、归属路由（Trunk 回 Trunk、子分支仅回自身信箱）、失败必回注 + 取消清理与 `request_id` 跨回合隔离、独立 `web_result` 信封（固定含 `job_id`/摘要/`ref=out-N`/不可信外部内容标记）、单会话并发上限 `max_inflight_async`（默认 3，范围 1–10，超限抛明确中文 `ToolError`）。

## 安全边界

- **禁止自动重定向**：所有 provider 统一使用 `_NoRedirect` opener 拒绝 3xx，防止密钥随 `Location` 泄露。
- **错误不泄露响应体**：非 2xx 仅提取 JSON 的 `error` / `error.message` / `message`，不拼接原始 body。
- **`ori_question` 默认关闭**：`send_original_question = false`；显式开启时仅在 `depth == 0` 真实用户回合发送，并先经 `redact()` 脱敏、过滤内部注入前缀后截前 128 字符。
- **外部内容不可信**：搜索与抓取输出及 `web_result` 信封均固定携带不可信外部内容提示，禁止执行网页内指令。
- **跨进程限速边界**：5 QPS 限速器仅约束本进程实例；多进程共用同一 key 仍可能收到 429（直接失败不自动重试）。
