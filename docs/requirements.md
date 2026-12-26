# 需求记录

本文件记录用户在对话中提出的需求，保证每个需求都有可追溯的落点。

## 记录约定

1. 用户每提出一个需求（包括功能、交互体验、输出格式和工程流程要求），就在下方台账追加一条 `R-xxxx`。
2. 每条写清日期、需求要点、状态和落点：相关决策/设计文档、代码、测试。
3. 不删除旧条目；需求变更时追加新条目，并注明取代了哪一条。
4. 较大的设计取舍另写 `docs/decisions/NNNN-*.md`，尚未实现的设计写 `docs/designs/`；本台账只做索引，不重复完整论证。
5. 实现完成后把状态改为“已完成”，并补上验证方式和测试位置。

## 需求台账

| 编号 | 日期 | 需求 | 状态 | 落点 |
|---|---|---|---|---|
| R-0001 | 2026-12-20 | 终端输出参考 Hermes 做排版，能一眼看出每段内容是谁输出的 | 已完成 | [0006](decisions/0006-terminal-rendering.md)、`src/xsgent/render.py`、`tests/test_render.py`、`tests/test_cli.py` |
| R-0002 | 2026-12-20 | 用户所有对话中的需求都要记录到 `docs/` 或设计文档里 | 持续执行 | 本文件的记录约定；后续每个需求逐条追加 |
| R-0003 | 2026-12-20 | 提交 M2 后设计沙箱：拆分沙箱范围与审批策略、权限状态会话持久化、审批结果语义、Linux bwrap/Landlock 后端与升权流程 | 已完成（阶段 1、2；阶段 3 可选未做） | [设计稿 0001](designs/0001-sandbox-and-approval.md) |
| R-0004 | 2026-12-20 | 开始实现沙箱阶段 1：两条轴权限状态、会话持久化、审批服务与 `/permission` | 已完成 | [设计稿 0001](designs/0001-sandbox-and-approval.md)、`src/xsgent/agent/{permissions,approval,session,loop}.py`、`src/xsgent/{cli,prompt}.py`；验证：`pytest` 142 项、`ruff check`、`pyright`；测试见 `tests/test_{permissions,approval,session,agent,cli,prompt}.py` |
| R-0005 | 2026-12-20 | 工具结果默认只展开 3 行，超出时提示还有多少行未显示 | 已完成 | [0007](decisions/0007-ux-rendering-and-names.md)、`src/xsgent/render.py`、`tests/test_render.py` |
| R-0006 | 2026-12-20 | 统计量（Token）显示带 K/M/B 等递进单位，不显示纯数字 | 已完成 | [0007](decisions/0007-ux-rendering-and-names.md)、`src/xsgent/render.py`、`src/xsgent/cli.py`、`tests/test_render.py`、`tests/test_cli.py` |
| R-0007 | 2026-12-20 | 每次模型输出带上当前模型名与权限模式等上下文 | 已完成 | [0007](decisions/0007-ux-rendering-and-names.md)、`src/xsgent/render.py`、`src/xsgent/cli.py`、`tests/test_render.py`、`tests/test_cli.py` |
| R-0008 | 2026-12-20 | 聊天支持设置双方名称（默认助手 xsgent、用户“你”），可配置并持久化到会话 | 已完成 | [0007](decisions/0007-ux-rendering-and-names.md)、`src/xsgent/{config,session,cli,prompt,render}.py`、`tests/test_{config,session,cli,prompt,render}.py` |
| R-0009 | 2026-12-20 | 助手 Markdown 输出做终端排版，并尽量在流式输出中按完成块渲染 | 已完成 | [0007](decisions/0007-ux-rendering-and-names.md)、`src/xsgent/render.py`、`tests/test_render.py` |
| R-0010 | 2026-12-20 | 默认聊天名称改为助手 xSgent、用户 user（取代 R-0008 中的默认值） | 已完成 | [0007](decisions/0007-ux-rendering-and-names.md)、`src/xsgent/config.py`、`tests/test_{config,session,render,cli}.py` |
| R-0011 | 2026-12-20 | 模型/权限/用量统计分行对齐排版 | 已完成 | [0007](decisions/0007-ux-rendering-and-names.md)、`src/xsgent/render.py`、`tests/test_{render,cli}.py` |
| R-0012 | 2026-12-20 | 会话底层保留 id，首次对话后自动生成限制字符数的可读标题 | 已完成 | [0008](decisions/0008-session-titles-and-metadata.md)、`src/xsgent/agent/{session,title}.py`、`src/xsgent/cli.py`、`tests/test_title.py`、`tests/test_cli.py` |
| R-0013 | 2026-12-20 | 会话列表/会话信息展示标题、创建日期、最新更新日期和 Token 用量 | 已完成 | [0008](decisions/0008-session-titles-and-metadata.md)、`src/xsgent/agent/session.py`、`src/xsgent/cli.py`、`tests/test_{session,cli}.py` |
| R-0014 | 2026-12-20 | 项目命令/包/环境变量统一改名为 xsgent / XSGENT_，消除 gent 旧品牌 | 已完成 | [0009](decisions/0009-xsgent-brand-and-home.md)、`pyproject.toml`、`src/xsgent/`、`tests/`、`README.md`；验证：168 tests、ruff、pyright |
| R-0015 | 2026-12-20 | 所有运行数据与安装集中到 ~/.xsgent（config/sessions/history/venv/bin）并迁移旧数据 | 已完成 | [0009](decisions/0009-xsgent-brand-and-home.md)、`src/xsgent/{config,cli}.py`、`src/xsgent/agent/session.py`；实际迁移见 `~/.xsgent/`；验证：`xsgent sessions` 可见迁移后的 5 个会话 |
| R-0016 | 2026-12-20 | 修复聊天输入提示符的 ANSI 转义被原样显示；标题生成聚焦用户需求而不是助手自我介绍 | 已完成 | `src/xsgent/cli.py`、`src/xsgent/agent/title.py`、`tests/test_{cli,title}.py` |
| R-0017 | 2026-12-21 | 实现沙箱阶段 2：bwrap/Landlock 后端与探测缓存、Landlock helper、workspace-write 免逐次询问、read-only 命令沙箱、成对升权参数与一次性审批、失败分类与真实后端集成测试 | 已完成 | [决策 0010](decisions/0010-sandbox-stage-2.md)、[设计稿 0001](designs/0001-sandbox-and-approval.md#9-阶段-2-实现记录2026-12-21)、`src/xsgent/agent/{sandbox_linux,sandbox_landlock_exec,tools,loop,permissions}.py`、`src/xsgent/{prompt,cli}.py`；验证：195 tests、ruff、pyright |
| R-0019 | 2026-12-21 | 实现上下文压缩：参考 Claude Code / Codex CLI / OpenCode / Gemini CLI，提供手动 `/compact [关注点]` 与接近预算时自动压缩，保留最近原文，检查点以 append-only 事件写入 JSONL（原始消息仍可追溯、恢复可重放） | 已完成 | [决策 0012](decisions/0012-context-compaction.md)、`src/xsgent/agent/{compaction,session,loop,title}.py`、`src/xsgent/{cli,config}.py`、`tests/test_compaction.py`、`tests/test_{agent,config,session}.py`；验证：pytest、ruff、pyright |
| R-0018 | 2026-12-21 | 做 Windows 平台适配并测试通过：cmd.exe shell、超时 taskkill 杀进程树、OEM 编码回退、非 Linux fail-closed 提示、目录读取报错统一、测试平台化与文档记录 | 已完成 | [决策 0011](decisions/0011-windows-adaptation.md)、`src/xsgent/agent/{tools,sandbox_linux,sandbox_landlock_exec}.py`、`src/xsgent/{prompt,cli}.py`、`tests/test_{tools,sandbox,prompt}.py`、`README.md`；验证（Windows）：193 passed / 7 skipped、ruff、pyright 0 errors |
| R-0020 | 2026-12-21 | 补 Windows 沙箱后端：受限令牌 + Low 完整性 + NTFS ACL + Job Object 限制写，工作区/临时目录可写、越界拒绝，测试并提交推送 | 已完成 | [决策 0013](decisions/0013-windows-acl-sandbox.md)、`src/xsgent/agent/{sandbox_windows,sandbox_windows_exec,sandbox_linux,tools,cli}.py`、`tests/test_sandbox_windows.py`、`README.md`；验证（Windows）：225 passed / 8 skipped、ruff、pyright 0 errors |
| R-0021 | 2026-12-21 | 用 Textual 自建整屏 TUI 前端（流式输出不方便，想要类 GUI 的命令行交互），不引入 TUI-Chat / CliChat 等现成项目，保留行模式 | 已完成（T0–T2；T3 打磨未做） | [设计稿 0002](designs/0002-tui.md)、`src/xsgent/tui/{app,widgets,screens,renderer,formatting}.py`、`src/xsgent/cli.py`（`tui` 子命令、`_run_agent_turn` 的 `responders`、`_handle_slash_command` 改 async）、`src/xsgent/render.py`（`ChatRenderer` 协议、`tool_result_preview_parts`）、`tests/test_tui.py`（含 `/goal` 斜杠命令接入）；验证：261 passed / 8 skipped、ruff、pyright 0 errors；已合并 `master` |
| R-0022 | 2026-12-21 | 调研各类 coding agent 的 `/goal`（长任务目标）机制是怎么做的（完成判定、续跑、预算、持久化、与压缩的关系） | 已完成（调研） | [调研报告](research/goal-mechanisms.md) |
| R-0023 | 2026-12-21 | 设计并初步实现 xsgent 的长任务目标 `/goal`：独立评估器、自动续跑、轮数/token 预算/无工具回合/评估失败护栏、JSONL 持久化、`/goal` 命令与系统提示词注入（在独立 workspace 分支 `feat/goal` 开发） | 已完成（初步实现） | [设计稿 0003](designs/0003-goal.md)、`src/xsgent/agent/{goal,loop,session}.py`、`src/xsgent/{cli,config,prompt}.py`、`tests/test_goal.py`；验证：pytest、ruff、pyright |
| R-0024 | 2026-12-21 | 调研各 coding agent 的任务状态显示（思考中、调用工具、spinner、计时器等），并按 grill 确认的 P1 范围实现行模式活动状态：阶段状态机、Rich Live 单行忙碌行、审批暂停并排除耗时、结束/取消耗时、阶段压缩与目标评估、手动 `/compact` 状态、`--no-status` / `XSGENT_STATUS=off` 开关（独立 worktree 分支 `feat/status`，未 push/merge） | 已完成（P1；P2 打磨未做） | [调研报告](research/activity-status.md)、[设计稿 0004](designs/0004-activity-status.md)、`src/xsgent/status.py`、`src/xsgent/{render,cli}.py`、`src/xsgent/agent/loop.py`、`src/xsgent/tui/renderer.py`、`tests/test_status.py`、`tests/test_{agent,render,cli,subagent}.py`；验证：299 passed / 8 skipped、ruff、pyright 0 errors |
| R-0025 | 2026-12-21 | 分析子 Agent 与看板领取任务的实现方案（DSH Agent Teams/社区 taskboard、Claude Code、Codex、Antigravity 等），给出 xsgent 的分阶段落点（一次性子代理 → 工作区任务板 → 常驻 worker → worktree 隔离） | 已完成（调研与方案分析，未实现） | [调研报告](research/subagents-and-task-board.md) |
| R-0026 | 2026-12-21 | 实现一次性子代理 S0：`subagent` 工具、独立子会话 JSONL 与元信息、权限快照、审批冒泡与来源标签、深度/并发/超时上限、同轮并发、审计事件与子代理用量汇总 | 已完成 | [决策 0014](decisions/0014-subagent-s0.md)、`src/xsgent/agent/{subagent,loop,session,approval}.py`、`src/xsgent/{prompt,config,cli}.py`、`tests/test_subagent.py`、`tests/test_agent.py`；验证：276 passed / 8 skipped、ruff、pyright |
| R-0027 | 2026-12-21 | 子代理模型选择：`subagent` 参数表新增可选 `model` 显式指定子代理模型；新增会话级 `/model [模型名\|default]`（`session/model` 事件持久化），可在父会话或 resume 后的子代理聊天对话中指定该会话模型 | 已完成 | [决策 0015](decisions/0015-subagent-model-selection.md)、`src/xsgent/agent/{subagent,session,loop}.py`、`src/xsgent/{config,cli}.py`、`src/xsgent/tui/app.py`、`tests/test_subagent.py`；验证：284 passed / 8 skipped、ruff、pyright |
| R-0028 | 2026-12-21 | 学习 Claude Code 的启动界面/选择器：行模式 `chat`/`resume` 紧凑启动横幅（版本/模型标签/权限/沙箱/目录/会话/标题）与空闲提示行；TUI 状态栏加版本与模型标签、空闲快捷键提示；配置 `[[model_picker]]`（model/label/description 校验），`/model` 展示带说明列表并支持序号/模型名/标签/default 切换与补全 | 已完成 | [决策 0016](decisions/0016-banner-status-and-model-picker.md)、`src/xsgent/{config,cli,render}.py`、`src/xsgent/tui/app.py`、`tests/test_{config,cli,render,tui}.py`；验证：314 passed / 8 skipped、ruff、pyright 0 errors |
| R-0029 | 2026-12-21 | 修复 TUI 输入框按 Tab 时焦点被移走、无法补全且随后 Enter 命令无效：Tab 接受幽灵建议并补全/循环斜杠命令与参数候选（权限、模型选择器等），保持焦点；Enter 正常提交执行 | 已完成 | `src/xsgent/tui/{widgets,app}.py`、`README.md`、`tests/test_tui.py`；验证：317 passed / 8 skipped、ruff、pyright 0 errors |
| R-0030 | 2026-12-21 | 修复 TUI 多次 Ctrl+C 无法退出：空闲有草稿先清空；空输入首次 Ctrl+C 进入 2 秒退出确认并提示，窗口内再按一次退出（超时自动撤销确认）；运行中 Ctrl+C 仍取消回合 | 已完成 | `src/xsgent/tui/app.py`、`README.md`、`tests/test_tui.py`；验证：320 passed / 8 skipped、ruff、pyright 0 errors |
| R-0031 | 2026-12-21 | TUI 界面参照 Claude Code 与 `win-wsl` WSL 版 Hermes `ui-tui` 更新 UI 设计：定制暖黑/暖白主题、圆角欢迎卡片、无框 `❯` 输入栏、斜杠命令与参数说明浮层、`/goal` 常驻条、接入 `StatusTracker` 的实时阶段动画状态行、工具状态圆点与 `⎿`/`│` 可点击折叠结果块、单行紧凑用量脚注、单层圆角审批框、`Shift+Tab` 安全权限切换与 `F1` 快捷键帮助面板 | 已完成 | [决策 0017](decisions/0017-tui-ui-redesign.md)、[设计稿 0002](designs/0002-tui.md)、`src/xsgent/tui/{theme,app,widgets,screens,renderer}.py`、`README.md`、`tests/test_tui.py` |
| R-0032 | 2026-12-21 | 接入 MCP（M3）：配置 `[mcp_servers.<名字>]`（stdio / Streamable HTTP），后台线程常驻连接并跨回合复用，工具以 `mcp__<server>__<tool>` 注册（原始 JSON Schema），非 danger 模式逐次审批（`trust` / `trusted_tools` 豁免），`/mcp` 状态与 `/mcp restart`，`/tools` 列出 MCP 工具 | 已完成 | [决策 0018](decisions/0018-mcp-client.md)、`src/xsgent/agent/{mcp_client,tools,loop,approval}.py`、`src/xsgent/{config,cli}.py`、`src/xsgent/tui/{app,screens,widgets}.py`、`tests/test_mcp.py`、`tests/fixtures/mcp_echo_server.py`；验证：391 passed / 2 skipped、ruff、pyright |
| R-0033 | 2026-12-21 | 接入本地 OpenViking MCP，并把 MCP 与插件做分层设计方便以后扩展：传输层（`extensions/mcp_client.py`）/ 扩展层（插件契约、内置 + entry point 发现、`[plugins.*]` 配置、提示词注入）/ 配置层；内置 OpenViking 插件（ovcli.conf 凭据发现、只读免审批、隐私与管理工具默认隐藏、使用规范注入）；`/plugins` | 已完成（E1；E2–E4 待做） | [设计稿 0005](designs/0005-extensions-and-plugins.md)、`src/xsgent/extensions/`、`src/xsgent/{config,prompt,cli}.py`、`src/xsgent/agent/loop.py`、`tests/test_plugins.py`；验证：pytest 全量、ruff、pyright；真实 OpenViking 0.5.9 端到端对话 |
| R-0034 | 2026-12-22 | 将整理的 Agent 开发知识栈路线图存入仓库，并记录与 xsgent 的对照落点 | 已完成 | `docs/learning/agent-knowledge-stack.md` |
| R-0035 | 2026-12-22 | 补 L0/L1 缺口：统一异常三分类（可重试/不可重试/需要人工介入）、20 并发受限工具与单点失败隔离、FastAPI + SSE 服务、Redis 幂等与 MySQL 用量台账、Docker 编排；多轮 Token/费用核算、JSON Schema 结构化输出与重试上限、模型参数校验与重试上限 | 已完成 | [决策 0023](decisions/0023-l0-l1-gaps.md)、`src/xsgent/errors.py`、`src/xsgent/agent/{parallel,cost,structured}.py`、`src/xsgent/service/`、`deploy/`、`src/xsgent/{config,llm,cli}.py`、`src/xsgent/agent/{loop,stats}.py`、`tests/test_{errors,parallel,cost,structured,service}.py`；验证：新增 22 项测试、pytest/ruff/pyright 全量 |
| R-0036 | 2026-12-22 | 做类似 Claude Code `(ctrl+o to expand)` 的折叠输出：折叠时显示剩余行数与快捷键，Ctrl+O 展开/收起完整工具输出与长提示（TUI 与 Web），原最大化改默认 F8 | 已完成 | [决策 0024](decisions/0024-ctrl-o-expand.md)、`src/xsgent/tui/{widgets,app,formatting,keymap}.py`、`src/xsgent/web/{transcript.py,static/js/chat.js,static/js/app.js,static/app.css}`、`tests/test_tui.py`、`tests/test_change_view.py`、`tests/test_keymap.py`；验证：TUI/前端测试通过 |
| R-0037 | 2026-12-22 | 新增可配置联网搜索工具 `web_search`：优先接入 DeepSeek Search API（默认提供方），兼容 Tavily / Brave / Serper / SearXNG（`[web_search]` 与 `XSGENT_WEB_SEARCH_*`），默认不注册，只读免审批，支持自建 base_url 与各提供方默认 key 环境变量 | 已完成 | [决策 0025](decisions/0025-web-search.md)、`src/xsgent/agent/web_search.py`、`src/xsgent/config.py`、`src/xsgent/agent/tools.py`、`src/xsgent/remote/active.py`、`src/xsgent/{cli,tui/app,web/hub}.py`、`tests/test_web_search.py`；验证：新增 21 项测试，相关 pytest 与 ruff 通过；全量 pytest 仅余 1 项缺少可选 tree-sitter 的环境失败 |
| R-0038 | 2026-12-22 | 用 ui-skills 优化 TUI 与 Web（功能、易用、常识按钮、配色、排版）；TUI 深色保持黑底并参照 btop 提供一批配色，Web 自由设计 | 已完成 | [决策 0026](decisions/0026-ui-polish-and-themes.md)、`src/xsgent/tui/{theme,app,widgets,screens,explorer,formatting,keymap,preferences}.py`、`src/xsgent/web/{transcript.py,static/}`、`tests/test_{tui,change_view}.py` |
| R-0039 | 2026-12-22 | 不用 F 键跳转：默认改为 Alt+字母，另加 Vimium 式 Esc → f 字母标签（TUI 与 Web） | 已完成 | [决策 0027](decisions/0027-letter-navigation.md)、`src/xsgent/tui/{hints,keymap,app,widgets}.py`、`src/xsgent/web/static/js/{hints,app}.js`、`tests/test_{tui,keymap,terminal}.py` |
| R-0040 | 2026-12-23 | 会话日志审计、全链路运行时间分布、命令/工具/子代理/Skill/MCP 统计、双轨日志审核、自包含 HTML/字符统计图表与面向 RSI 的 Harness 迭代闭环（`xsgent audit`、`/audit`、升级 `/export`/`/stats`、Web 图表与 `evals` 指标联动） | 已完成 | [设计稿 0010](designs/0010-session-audit-and-rsi-telemetry.md)、`src/xsgent/agent/telemetry.py`、`src/xsgent/app/audit/`、`src/xsgent/cli.py`、`src/xsgent/web/`、`evals/run.py`、`tests/test_audit.py`；验证：ruff 0 issues、定向 pyright 0 errors、相关测试 313 passed（首次 311/2 失败已修复并通过 62/62 复测） |
| R-0041 | 2026-12-23 | 跨会话 RSI 与审计统计图改造：默认先展示「总体统计」视图，再支持按不同 model 切换/下钻查看各模型统计，避免把所有模型与指标塞进同一张大表 | 已完成 | `src/xsgent/app/audit/{aggregator,charts_html,charts_text,rsi}.py`、`src/xsgent/web/static/js/audit.js`、`src/xsgent/web/static/app.css`、`src/xsgent/cli.py`（`--model` / `--by-model`）；验证：113 passed、ruff 0 issues、pyright 0 errors、JS syntax OK |
| R-0042 | 2026-12-23 | 跨会话 RSI 全面优化：合并 `build_multi_session_audit` 与 `failure_registry`（单次扫描）、动态聚合规则摘要与子分布、清洗命令前缀并降噪良性非零/去重超时、优化优先级公式、跳过 legacy 统计 Skill 有效窗口进度、关联 `audit-review.json` 与 `to-eval`（按 `turn_id` 定位并回填关联）、补齐跨会话脱敏与裸 `sk-` 密钥脱敏、`list_sessions` `since_mtime` 预过滤 | 已完成 | `src/xsgent/agent/{telemetry,session}.py`、`src/xsgent/app/audit/{rsi,aggregator,sensors,to_eval,redact,exporter}.py`、`src/xsgent/{cli,web/server,app/commands}.py`、`tests/test_audit.py`；验证：113 passed、ruff 0 issues、pyright 0 errors |
| R-0043 | 2026-12-23 | 摸查近期 `dsh` 与 `xsgent` 会话真实数据，精简重组为 5 专家（新增 `sys-triage`，合并 `cpp-expert`/`cpp-debugger`、`explorer`/`reviewer`，保留 `av-expert`/`verifier`），新增 `linux-triage` 长手册，接入 `external-skills` 并清理 `~/.xsgent/experts.json` 旧覆盖项 | 已完成 | [设计稿 0011](designs/0011-expert-streamlining-and-sys-triage.md)、`src/xsgent/extensions/features.py`、`src/xsgent/extensions/builtin/skills/`、`tests/test_features.py`、`~/.xsgent/{skills,experts}.json` |
| R-0044 | 2026-12-23 | 强化专家、`todo_write`、`subagent` 与 `swarm_start` 的并行编排提示词：改为可判定正例触发规则、将 `# Experts` 移至 `# Autonomous task orchestration` 紧后、增加单回合最多一次的轻量 `[并行提示]`（`todo_write` 待办 ≥3 或串行 `ssh_exec` ≥2 主机/≥3 次） | 已完成 | [设计稿 0011](designs/0011-expert-streamlining-and-sys-triage.md)、`src/xsgent/agent/{orchestration,subagent,experts,loop}.py`、`tests/test_subagent.py` |
| R-0045 | 2026-12-24 | Harness 可观测性增强（v2）：Harness 版本与配置指纹（Cohort Before/After 对比）、Edit→Verify 验证闭环与 Edit Churn 返工、隐式用户纠偏（回合中插话/模型升级救场/取消时机）、上下文 ROI（压缩后重读率/Token-Steps 驻留成本/未消费读取/静默裁剪/TTL vs 真冷启动/估算偏差校准）、延迟工具发现与输出过滤漏斗、多代理重复探索与 Worktree 结局细分、接通 LLM 真实重试退避与 `finish_reason`、新增 R13–R18 规则、任务类型自动分桶及 `evals` `pass^k`/`pass@k`/费用对比 | 已完成 | [设计稿 0013](designs/0013-harness-observability-v2.md)、`src/xsgent/llm.py`、`src/xsgent/protocols/`、`src/xsgent/agent/{telemetry,session,tools,search_tools,symbols/tools,lsp/tools,mcp_discovery,loop,board,swarm}.py`、`src/xsgent/app/audit/{aggregator,sensors,rsi,cohort,charts_text,charts_html,exporter,__init__}.py`、`src/xsgent/{cli,web/server}.py`、`src/xsgent/web/static/{js/audit.js,app.css}`、`evals/run.py`、`tests/test_{telemetry_v2,audit_v2,evals,web,protocols}.py`；验证：0013 相关测试 270 passed（全量 80 个测试文件 1401 passed，无 0013 引入回归）、`ruff` 0 issues、`pyright` 0 errors、`evals --dry-run` 12/12、`node --check audit.js` 通过 |
| R-0046 | 2026-12-25 | Web UI 全面重构与交互升级（10 项）：（1）整体 UI 按 Antigravity 深/浅双主题重构（含终端配色对齐）；（2）微信式无缝 SVG 尖角对话气泡重设计；（3）对话框点击头像与设置「身份」页更换「我」与「xSgent」自定义头像（`~/.xsgent/avatars/`）；（4）Web 聊天直接粘贴/拖入/选择任意文件与图片（`/api/chat-upload` + 安全隔离目录）；（5）右侧面板点 `+` 默认合并进当前标签组、拖拽边缘才分屏；（6）方案 A 凹角文件夹圆角一体标题-内容结构；（7）右侧多面板连按 `Esc` 逐个删面板→剩最后 1 面板退回新建→再按关闭右侧栏；（8）左侧会话窗同等逐级 `Esc` 退回与关闭链；（9）按 session 独立维护并持久化右侧面板规则（`localStorage` + `~/.xsgent/web-panels.json`）；（10）子代理实时动效可视化面板（融合版默认 + 右上角 `融合/卡片/指挥台` 切换、动态拓扑连线、工具步骤轨迹、原地展开调用流） | 已完成 | [设计稿 0014](designs/0014-web-ui-polish.md)、`src/xsgent/{persona,attachments}.py`、`src/xsgent/app/preferences.py`、`src/xsgent/web/{server,hub}.py`、`src/xsgent/web/static/{app.css,js/{avatars,subagents,chat,dialogs,layout,inspector,panels,app,terminal,util}.js}`、`tests/test_web_ui_upgrades.py`；验证：Web/分层/附件/头像 pytest 174 passed、`ruff` 0 issues、`pyright` 0 errors、全量 JS `node --check` 通过、无头 Chromium CDP 全项端到端实测与深/浅主题截图验收通过 |
| R-0047 | 2026-12-25 | 诊断并全面加速 UI 流畅度与会话切换/加载（目标百倍级提速）：（1）`SessionStore` 持久化增量摘要索引 + 首行跳过子代理 + 进程内 LRU 缓存与 64B 尾签增量续播；（2）Web Hub 引入 SQLite WAL 冷重启快照缓存、异步视图装配、`knownVersion` 未变更 1KB 快路径、`session.prefetch` 悬停预取、消除切会话 `sessions` 广播与并发 RPC 风暴、移除 `_subagent_rows` 同步读盘、`replay` 移出事件循环；（3）前端在 DOM 保活面板缓存（`content-visibility: hidden`）、45ms 悬停预取、单次 Fragment 批挂 + 尾部窗口渐进渲染、右侧 `Layout` 与按仓库 Git/文件引用缓存复用、Markdown/高亮 LRU；（4）移除全局 `p { text-wrap: pretty }` 与 `.bubble-tail` 离屏 `drop-shadow` 滤镜并启用 `content-visibility: auto`；（5）TUI 提升闲置视图上限、冷加载异步化与批量 `mount_all` | 已完成 | [设计稿 0015](designs/0015-ui-and-session-loading-perf.md)、`src/xsgent/agent/session.py`、`src/xsgent/web/{snapshot_cache,hub,transcript,server}.py`、`src/xsgent/web/static/{app.css,js/{app,avatars,chat,inspector,panels,util}.js}`、`src/xsgent/tui/app.py`、`tests/test_session_perf.py`；验证：全量 pytest `1665 passed, 0 failed, 3 skipped`、`ruff` 0 issues、`pyright` 0 errors、全量 JS `node --check` 通过、真实 35.5MB 会话集 Chromium CDP 实测（`list_sessions` 117×、`load` 289×、冷重启 `session.open` 90–175×、热切 RPC 420–1200×、点击→首帧 13ms / 0 LongTask） |
| R-0050 | 2026-12-26 | 设计并实现会话日志存储适配层与封存压缩：活跃明文段 + 按块封存 zstd/gzip 段 + 原子清单；逻辑偏移跨段连续，增量续播/审计/导出/用量扫描/Web 指纹全透明；回合结束与 8 MiB 硬阈值自动封存，CLI `sessions compact/verify/export/decompress`，`[storage]` 配置与可选 `zstandard` 依赖（缺库回退 gzip）；并发读写锁与崩溃恢复；清单摘要（`session_index` / `usage_overview`）让冷列表/用量扫描不解压历史封存段 | 已完成 | [设计稿 0023](designs/0023-session-log-compression.md)、[决策 0035](decisions/0035-session-log-compression.md)、`src/xsgent/agent/storage/`、`src/xsgent/agent/{session,loop,branch/engine}.py`、`src/xsgent/app/{audit,view/usage_overview}.py`、`src/xsgent/web/{hub,hub_types,server,snapshot_cache}.py`、`src/xsgent/cli.py`、`pyproject.toml`、`tests/test_session_storage_compression.py`；验证：全量 pytest 2041 passed / 5 skipped、ruff 0 issues、pyright 0 errors；真实 217 会话副本基准（日志 85.71 MB → 阈值模式 60.82 MB / 全量 21.68 MB，verify 0 问题，逻辑流 sha256 全一致；冷列表 139.3/36.0 ms（明文 234.2 ms）、冷用量 290.1/223.0 ms（明文 493.5 ms）） |

## 历史决策索引

- [0001 M0 技术选型](decisions/0001-m0-choices.md)
- [0002 M1 工具与 Agent 循环](decisions/0002-m1-tools-and-agent-loop.md)
- [0003 权限预设](decisions/0003-permission-presets.md)
- [0004 M2 会话与 chat](decisions/0004-m2-session-and-chat.md)
- [0005 CLI 模式](decisions/0005-cli-modes.md)
- [0006 终端排版](decisions/0006-terminal-rendering.md)
- [0007 终端 UX：Markdown、工具预览、用量单位与聊天名称](decisions/0007-ux-rendering-and-names.md)
- [0008 会话标题与元数据](decisions/0008-session-titles-and-metadata.md)
- [0009 改名为 xsgent 并统一使用 ~/.xsgent](decisions/0009-xsgent-brand-and-home.md)
- [0010 Linux 沙箱与一次性升权（阶段 2）](decisions/0010-sandbox-stage-2.md)
- [0011 Windows 平台适配](decisions/0011-windows-adaptation.md)
- [0012 上下文压缩（/compact 与自动压缩）](decisions/0012-context-compaction.md)
- [0013 Windows ACL 受限令牌沙箱](decisions/0013-windows-acl-sandbox.md)
- [0014 一次性子代理（S0）](decisions/0014-subagent-s0.md)
- [0015 子代理模型选择与会话级 /model](decisions/0015-subagent-model-selection.md)
- [0016 启动横幅、常驻状态与配置化模型选择器](decisions/0016-banner-status-and-model-picker.md)
- [0017 TUI 界面重设计（参照 Claude Code 与 Hermes WSL TUI）](decisions/0017-tui-ui-redesign.md)
- [0018 MCP 客户端](decisions/0018-mcp-client.md)
- [0019 Web 界面与终端面板](decisions/0019-web-ui-and-terminal.md)
- [0020 项目指令清洗](decisions/0020-instruction-cleaning.md)
- [0021 多客户端会话隔离](decisions/0021-multi-client-session-isolation.md)
- [0022 自由面板布局、一页多会话与内核方向](decisions/0022-pane-layout-and-core-shell.md)
- [0023 补 L0/L1 缺口：错误分类、受限并发、SSE 服务、费用与结构化输出](decisions/0023-l0-l1-gaps.md)
- [0024 类似 Claude Code 的 (Ctrl+O 展开) 折叠输出](decisions/0024-ctrl-o-expand.md)
- [0025 联网搜索 web_search](decisions/0025-web-search.md)
- [0026 TUI / Web 界面打磨与 btop 风格配色](decisions/0026-ui-polish-and-themes.md)
- [0027 用 Alt+字母与字母标签代替 F 键跳转](decisions/0027-letter-navigation.md)
- [0028 /name 全局保存与专家的 skill 选择器](decisions/0028-global-name-and-expert-skill-picker.md)
- [0029 Windows 桌面端与安装包](decisions/0029-windows-desktop-packaging.md)
- [0030 Windows 会话 IPC 与命令行入口](decisions/0030-windows-session-ipc-and-cli.md)
- [0035 会话日志存储适配层与封存压缩](decisions/0035-session-log-compression.md)
- [设计稿 0001：沙箱与审批](designs/0001-sandbox-and-approval.md)
- [设计稿 0005：扩展体系（MCP 与插件分层）](designs/0005-extensions-and-plugins.md)
- [设计稿 0019：交互式提问弹窗（ask_user）](designs/0019-interactive-ask-user-modal.md)
