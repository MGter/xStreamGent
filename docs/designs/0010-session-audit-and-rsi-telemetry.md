# 0010 会话日志审计、全链路耗时统计、统计图表与 RSI Harness 观测体系设计

- **日期**：2026-12-23
- **状态**：已确认并开始实施（M1–M4）；全部 5 项设计决策按推荐最优方案定稿。
- **前置参考**：[0004-activity-status.md](0004-activity-status.md)、[0006-harness-gaps.md](0006-harness-gaps.md)、[0008-layered-architecture-guide.md](0008-layered-architecture-guide.md)、[0009-interaction-and-model-sources.md](0009-interaction-and-model-sources.md)

## 1. 目标与核心原则

补齐 `xsgent` 在持久化可观测性、会话审计导出、统计图表、双轨日志审核与 RSI Harness 迭代闭环方面的缺口：

1. **全链路时间统计与 MECE 运行时间分布**：回合墙钟、主动耗时、审批等待、LLM（TTFT / 思考 / 生成 / 重试）、工具墙钟与并发加速比、Harness 额外开销（压缩 / 目标评估 / 钩子 / 指令清洗 / 检查点）。
2. **结构化执行状态**：命令退出码、超时、失败原因码、沙箱拒绝、审批拦截、Hook 拦截、精简留底与回读、语法检查命中、重复循环保护；补全子代理与蜂群状态；区分 Skill / MCP 暴露成本（上下文税）与真实使用次数。
3. **审计包导出**：支持单会话（含子代理树与蜂群任务板）或跨会话窗口导出 `json` / `html` / `md` / `bundle`。
4. **整体统计图表**：同一份 `audit.json` 驱动 CLI/TUI Unicode 字符图表、离线单文件自包含 HTML 交互 SVG 图表、以及 Web 端在线面板。
5. **双轨日志审核与 RSI 闭环**：分级脱敏闸门（含 `--dry-run` 预审）+ 安全边界审核 + 12 条确定性坏味道规则 + 失败登记表（Failure Registry）+ `to-eval` 一键生成 `evals/tasks/` 回归用例 + `evals/run.py --compare` 扩展指标。

原则：**单事实源（直接追加至 `<session_id>.jsonl`）、向下兼容旧日志、严格遵守 0008 分层规则（L1 采点 → L2 扩展元信息 → L3 `app/audit/` 归约/脱敏/审核/导出/图表 → L4 三端平等消费）、零重型依赖、默认脱敏 Fail-closed。**

## 2. 已确认的 5 项设计决策

| # | 决策项 | 定稿方案 |
|---|---|---|
| Q1 | 遥测事件存放位置 | 直接追加写入现有 `<session_id>.jsonl`（原子 `O_APPEND`，单文件自包含；旧加载器自动忽略未知事件类型） |
| Q2 | 严格脱敏自定义词表 | `strict` 档位读取 `~/.xsgent/audit_redact.toml`（支持项目专名/内网域名正则列表，配合 `--dry-run` 预审） |
| Q3 | 审核是否预留 LLM 复核 | 默认跑 12 条零成本确定性规则；同时预留 `xsgent audit review --llm` 对 `strict` 脱敏后的 `audit.json` 做根因摘要 |
| Q4 | 旧会话回补 `xsgent.log` | 默认纯读 `.jsonl` 并标记 `data_completeness: "partial (legacy)"`；仅显式传 `--correlate-runtime-log` 时才扫描 `xsgent.log*` 回补耗时 |
| Q5 | 文档落盘 | 定稿归档至本文并登记到 `docs/requirements.md`（R-0040） |

## 3. 分层落点

- **L1 内核**
  - `src/xsgent/agent/telemetry.py`：封闭状态/原因码枚举、执行元信息结构、时间归约器、百分位与直方图纯函数。
  - `src/xsgent/agent/session.py`：高精度毫秒 `at`；追加 `turn/started`、`turn/completed`、`llm/call`、`tool/executed`、`bg_job/completed`、`context/snapshot`、`skill/used`、`hook/executed`、`swarm/completed`；补全 `subagent/*` 字段与 5 维 `usage`。
  - `src/xsgent/agent/{tools,loop,background,compaction,goal,title,suggest,swarm,approval}.py`：零破坏采集结构化元信息（经 `ToolContext.telemetry` 透出）。
- **L2 扩展与适配**
  - `src/xsgent/extensions/{features,mcp_client,runtime}.py`：Skill 暴露/调用元信息、Hook 耗时与退出码、MCP 连接耗时与工具 schema token 估算。
- **L3 应用服务 (`src/xsgent/app/audit/`)**
  - `aggregator.py`：单会话树 + 跨会话归约（含旧会话降级与可选 `xsgent.log` 关联回补）。
  - `redact.py`：分级脱敏（`standard` / `strict` / `none`）+ `audit_redact.toml` + 干跑预审报告。
  - `sensors.py`：12 条确定性坏味道规则（`R01`–`R12`）与健康评分。
  - `review.py`：独立 `<id>/audit-review.json` 留痕与可选 LLM-as-Judge 复核入口。
  - `charts_text.py` / `charts_html.py`：Unicode 字符图表 + 零外链自包含交互 SVG HTML 报告。
  - `exporter.py`：`json` / `md` / `html` / `bundle`（`tar.gz` 含 `manifest.json` SHA-256 校验）。
  - `rsi.py` / `to_eval.py`：跨会话 Failure Registry 聚类与 `evals/tasks/` 回归用例骨架生成。
- **L4 前端与工具**
  - `src/xsgent/cli.py`：`xsgent audit export|stats|review|rsi|to-eval` 子命令组。
  - `src/xsgent/app/commands.py`：升级 `/export`（兼容旧 Markdown，新增 `--format`）、`/stats`（持久化优先）、新增 `/audit`。
  - `src/xsgent/web/{server,hub}.py` + `static/js/audit.js`：`/api/audit/data`、`/api/audit/export` 与在线图表抽屉（严格遵守 `_CSP`）。
  - `evals/run.py`：复用归约指标并扩展 `--compare` 输出。

## 4. 关键口径与阶段验收

- **MECE 时间核算**：`wall_ms = active_ms + approval_wait_ms`；并发工具批次按各子调用 `exec_ms` 占比使用最大余数法分摊 `batch_wall_ms`，并单独给出 `cumulative_ms` 与并发加速比 `speedup`。
- **Skill 4 通路**：`tool_call`、`slash_command`、`expert_auto`、`direct_file_read`。
- **历史兼容**：无新事件的老会话按 `legacy_mode` 降级重建，缺失字段显式为 `null`，不伪造耗时。
- **阶段**：M1（L1/L2 采集）→ M2（L3 归约/脱敏/导出）→ M3（审核/图表/Web）→ M4（RSI/`to-eval`/`evals` 联动）。
