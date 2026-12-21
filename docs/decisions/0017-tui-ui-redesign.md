# 0017 TUI 界面重设计（参照 Claude Code 与 Hermes WSL TUI）

日期：2026-12-21
状态：已实现
背景：首版 Textual TUI（[设计稿 0002](../designs/0002-tui.md)）仅完成了功能连通，沿用 Textual 默认高饱和蓝底主题、三行粗边框输入框、三层嵌套 Rich ASCII Panel 审批框、无动画忙碌文案以及重复冗余的「▸ 工具调用 / ↳ 工具结果」与三行用量脚注，视觉层次粗糙。对照本机 Claude Code v2.1.351 与 `win-wsl` WSL 上的 Hermes `ui-tui` 进行整体视觉与交互升级。

## 1. 核心设计改动

### 1.1 双极定制主题（`src/xsgent/tui/theme.py`）

- 注册 `xsgent-dark`（默认）与 `xsgent-light` 两套主题，替换 Textual 默认 `textual-dark`：
  - 深色底采用深石板黑 `#0d1117`、卡片层 `#141a22`、消息强调底 `#1b2330`；
  - 主色采用 Claude Code 风格的赤陶暖橙 `#d97757`，交互提示与焦点用 Hermes 暖金 `#e5a93c`，路径与参数用冷青蓝 `#6cb6ff`，成功/警告/错误分别对应 `#3fb950` / `#d29922` / `#f85149`。
- 权限状态统一映射为带色徽标：`● workspace-write`（绿）、`◈ read-only`（青蓝）、`⚠ danger-full-access`（红）、`◆ custom`（琥珀）。

### 1.2 启动欢迎卡片与清晰的消息层级（`widgets.py`）

- **`WelcomeBanner`**：启动（及 `/clear` 新建会话）时在对话区顶部挂载单层圆角欢迎卡片（边框标题 `✦ xSgent v0.1.0`），对齐展示模型标签、带色权限与沙箱后端、折叠 `$HOME` 后的工作目录、会话 ID / 历史条数 / 标题及常用操作提示，取代原先散落的三条纯文本 `SystemLine`。
- **`UserMessage`**：采用左侧暖橙厚竖线 + `$panel` 浅底色高亮条，前缀 `❯`，多轮长对话中一眼区分用户提问边界。
- **`AssistantMessage`**：标题行改为 `✦ <助手名称>`，正文 `Markdown` 左缩进 2 列贴齐星标文字，消除默认大外边距造成的脱节。
- **`ToolCallLine` & `ToolResultBlock`**：
  - 去掉每行重复的「工具调用 / 工具结果」字面标签与 12 空格硬缩进；
  - 工具调用行带实时状态圆点（执行中 `◐` 暖金 → 完成 `●` 绿 / 报错 `●` 红）与精确到 0.1s 的执行耗时；
  - 工具结果采用 Claude Code 风格的 `⎿` 首行连接符与 `│` 续行竖轨，`read_file` 的 `Syntax` 设为透明背景（`background_color="default"`）融入主题底色；
  - 超出默认 3 行（diff 12 行）被折叠的结果附 `[点击展开]` 提示，鼠标点击可在折叠预览与展开视图（最多 80 行 / 6000 字符）间切换；控件保持 `can_focus = False`，不抢输入框 Tab 焦点。
- **`UsageFooter`**：由原先占 3 行的散乱文本收敛为单行紧凑元数据脚注：`✻ 耗时 1.4s · 本次 ↑1.2K ↓380 (1.6K) · 累计 17.2K · <model> · <permission>`。

### 1.3 输入区上方常驻/动态停靠区（斜杠浮层、目标条、实时活动行）

- **无框输入栏（`#composer`）**：去掉 Textual 默认 `Input` 的三行粗框，改为上下细分隔线包裹的 `❯ ` 提示符 + 无框 `PromptInput`；下方紧贴与 Claude Code 一致的常驻模式提示行 `#hint`。
- **斜杠命令与参数浮层（`SlashMenu`）**：输入 `/` 时在输入栏上方自动弹出圆角候选面板，列出匹配的斜杠命令、参数语法与中文说明；输入 `/model `、`/permission `、`/goal `、`/name ` 时展示参数候选及选择器标签/说明与「（当前）」标记，按 `rich.cells.cell_len` 计算中英文终端显示宽度对齐列，并与 `Tab` 循环高亮同步。
- **`/goal` 常驻目标条（`GoalBar`）**：借鉴 Hermes WSL `GoalBar`，会话存在长任务目标时自动在输入栏上方展示 `⊙ 目标 (active) · 2/10 轮 · 用量 4.2K · <objective>`，清除目标后自动隐藏。
- **实时任务活动行（`ActivityBar`）**：在 `TuiRenderer` 中正式接入 `src/xsgent/status.py` 的 `StatusTracker`，以 10Hz 刷新动画帧展示 `⠋ 思考中 / 生成中 / 调用工具 <name> / 压缩上下文 / 评估目标` 及阶段耗时、本轮主动耗时；进入 `AWAITING_APPROVAL` 时切换为 `⏸ 等待审批` 并暂停计时，回合结束自动收起。

### 1.4 快捷键增强与单层圆角模态框（`screens.py`、`app.py`）

- **`Shift+Tab` 安全权限切换**：空闲时在 `workspace-write` 与 `read-only` 两档安全预设间一键切换并实时刷新顶部状态栏与底部徽标；**不通过快捷键切入 `danger-full-access`**（若当前处于 `danger-full-access` 或 `custom`，按 `Shift+Tab` 会安全收回到 `workspace-write`），避免误触跳过沙箱。
- **`ApprovalScreen` 重排**：去掉原先三层嵌套的 Rich ASCII `Panel`，改为单层 Textual 圆角模态卡片（`border_title = " ⚠ 需要审批 "`），内部用轻量分隔线组织元信息、透明底色 JSON 语法高亮参数与带 `│` 导轨的红绿 diff 预览，底部配单行紧凑按钮（默认焦点仍在「拒绝」，保持 fail-closed）。
- **`HelpScreen`（`F1`）**：新增可滚动圆角快捷键与斜杠命令速查弹窗，`Esc` / `Enter` / `F1` / `q` 关闭。

## 2. 兼容性与边界

- 核心循环（`agent/`）、会话 JSONL 事件格式、审批语义与行模式（`xsgent chat` / `run` / `resume`）零改动。
- 保留现有全部 TUI 键盘契约：`Tab` 接受幽灵建议与循环候选不丢焦点、`Enter` 提交、运行中 `Ctrl+C` 取消回合、空闲有草稿 `Ctrl+C` 清空、空输入 2 秒内双击 `Ctrl+C` 退出、`Ctrl+Q` / `/exit` 退出。
