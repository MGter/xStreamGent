# 0016 · Web 界面设计系统与统一规范

## 目标
统一 `xSgent` Web 端（`src/xsgent/web/static/`）的视觉语言、圆角与字号阶梯、色彩语义与容器模式，消除零散边框与硬编码深色值，使全部 6 套皮肤在深浅模式下保持一致的层级呼吸感与操作质感。

## 1. 皮肤系统与层级（默认 `obsidian` 曜石深蓝）
- `<html data-theme="dark|light" data-skin="...">` 驱动全部令牌；默认 `obsidian`，支持 4 深 2 浅共 6 套皮肤：
  - 深色：`obsidian`（曜石深蓝，默认）、`forest`（深夜松林）、`charcoal`（暖炭赤陶）、`twilight`（暮岚靛青）
  - 浅色：`oat`（燕麦纸感）、`celadon`（青瓷雾岚）
- 顶栏右侧提供 `palette` 皮肤选择弹出面板（原生 `popover="auto"`），支持快捷键与键盘导航；终端（xterm.js）与 DOCX 预览桌布通过 `getComputedStyle(document.documentElement)` 实时同步皮肤令牌。
- 表面层级从底层到浮层依次为：
  `--bg`（对话主画布，叠加极微弱 `--atmosphere`） → `--sidebar`（左右侧栏凹槽） → `--surface`（卡片/悬浮输入岛/激活标签） → `--card-inner`（嵌套容器） → `--boost`（悬停与激活态） → `--raised`（弹窗/菜单/Toast） → `--inset`（输入框/终端/代码底）。
- 禁止在组件样式中硬编码深/浅色文字或徽章底色（如 `#0b111c`、`#262930`、固定 `rgb(...)` 徽章），统一使用 `--primary` / `--on-primary` / `color-mix(in srgb, ...)`。

## 2. 圆角与排版阶梯
- 圆角令牌（定义于 `:root`）：
  - `--radius-xs: 5px`：行内小链接、徽标
  - `--radius: 7px`：按钮、图标按钮、列表行、过程折叠栏、项目组
  - `--radius-md: 10px`：嵌套容器（`.ov-box`、`.ov-goal`、`.side-new`、`.side-footer-env`、`.tool-details`、`.attach-chip`、`.term-finder`、`.folder-list`、`.list-editor .list`）
  - `--radius-card: 12px`：一级面板与数据卡（`.pane-body-card`、`.sa-card`、`.sa-topo`、`.sa-progress`、`.metric-card`、`.chart-card`、`.audit-card`、`.provider-card`、`.codeblock`、`.menu`、`.slash-menu`、`.toast`）
  - `--radius-lg: 16px`：主浮层与输入岛（`dialog`、`.login form`、`.composer-box`）
- 区块小标题（`.side-section-head`、`.sched-head-btn`、`.ov-heading`、`.audit-subhead`、`.avatar-section-label`）：统一 `11.5px / 600 / letter-spacing: .02em / var(--dim)`。
- 数值与耗时字段统一启用 `font-variant-numeric: tabular-nums`。

## 3. 统一容器模式
- **右侧启动器（Launcher）**：区块间距统一 `12px`，所有内容统一装入 `.ov-box`（`--card-inner` 底 + `1px solid var(--line-soft)` + `--radius-md` + 内部 `1px` 分隔线，无嵌套重框）：
  - **工具面板**：2 列紧凑网格 `.ov-box.ov-quick-grid`，奇数末项自动通栏。
  - **正在运行 / 待查看**：单一 `.ov-box.ov-task-box.is-active`，行首以 `inset 2.5px` 语义色条区分状态（无任务时整块自动隐藏）。
  - **最近任务**：单一 `.ov-box.ov-task-box` 承载固定 3 个槽位（含无边框空槽位，点击新建会话）。
  - **改动**：单一 `.ov-box.ov-changes-box`，展示状态计数胶囊、最多 5 条「文件名 + 淡化目录」精简行，超出时以 `查看全部 N 项改动 →` 收尾。
  - **搜索文件结果**：单一 `.ov-box` 承载 `.ov-box-row.ov-file-row`。
- **右侧面板顶栏**：`.pane-body-card > .panel > header`、`.sa-header`、`.metrics-head`、`.viewer-toolbar` 统一 `min-height: 36px; padding: 4px 10px 6px 12px; border-bottom: 1px solid var(--line-soft)`，切换标签无垂直跳动。
- **分段开关**：`.segments`、`.git-scopes`、`.sa-mode-switch`、`.avatar-tabs` 统一使用 `--inset` 凹槽 + `--line-soft` 描边 + `8px` 外圆角、`6px` 按钮圆角与 `--boost` 激活态。

## 4. 对话区与输入岛布局
- **过程折叠栏（`.process-toggle`）**：紧跟助手气泡时停靠于 `.assistant-foot` 操作图标右侧（无默认边框与底色，文字淡化为 `color-mix(in srgb, var(--dim) 74%, transparent)`，悬停/聚焦显现 `--boost` 胶囊底）；无前置文本气泡时缩进 `46px`（窄屏 `38px`）与气泡左沿对齐。
- **历史回放与总用时**：服务端从 `usage`、`llm/call`、`tool/executed` 与 `turn/completed` 还原每步耗时/token、工具耗时、回合摘要与 `activeSec`（排除审批/等待询问）；SQLite 快照缓存 `_SCHEMA_VERSION = 2`。
- **输入岛上下分层**：
  - 上方细条（`.composer-meta-bar`）：仅承载遥测信息（左侧上下文占用与 `tok/s · 缓存 · 用量`，右侧 `总用时`），三者统一 `min-height: 22px / padding: 1px 7px / border-radius: 6px / 11.5px`。
  - 下方底栏（`.composer-bar`）：左侧 `/`、附件、模型、思考强度、权限；右侧「只看对话 / 预测」两个纯图标开关与发送/暂存/插入/停止按钮。
  - 顶栏保持极简，仅保留全局导航、面包屑、对话更多菜单、右侧栏开关、皮肤按钮与设置。
