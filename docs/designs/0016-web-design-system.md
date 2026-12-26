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
  - **最近任务**：单一 `.ov-box.ov-task-box.ov-recent-box`，纯粹按最近运行时间（`lastRun`）倒序排列未归档的已运行会话；运行中、刚跑完未查看（`unread`）以及刚看完尚未切离到其他会话的任务不放入此栏（避免与上方「正在运行 / 待查看」重复闪烁或提前跳入），待已看过并切到其他任务处于空闲态后再按运行时间排入；已在列表内的任务点击切换仅高亮 `当前`、不剔除不重排；默认展示 3 条（不足补空槽位），支持展开至最多 20 条（限高可滚动）及标题栏整栏折叠，折叠/展开状态写入本地偏好。
  - **改动**：单一 `.ov-box.ov-changes-box`，展示状态计数胶囊、最多 5 条「文件名 + 淡化目录」精简行，超出时以 `查看全部 N 项改动 →` 收尾。
  - **搜索文件结果**：单一 `.ov-box` 承载 `.ov-box-row.ov-file-row`。
- **右侧面板顶栏**：`.pane-body-card > .panel > header`、`.sa-header`、`.metrics-head`、`.viewer-toolbar` 统一 `min-height: 36px; padding: 4px 10px 6px 12px; border-bottom: 1px solid var(--line-soft)`，切换标签无垂直跳动。
- **分段开关**：`.segments`、`.git-scopes`、`.sa-mode-switch`、`.avatar-tabs` 统一使用 `--inset` 凹槽 + `--line-soft` 描边 + `8px` 外圆角、`6px` 按钮圆角与 `--boost` 激活态。

## 4. 对话区与输入岛布局
- **过程折叠栏（`.process-toggle`）**：紧跟助手气泡时停靠于 `.assistant-foot` 操作图标右侧（无默认边框与底色，文字淡化为 `color-mix(in srgb, var(--dim) 74%, transparent)`，悬停/聚焦显现 `--boost` 胶囊底）；无前置文本气泡时缩进 `46px`（窄屏 `38px`）与气泡左沿对齐。
- **系统提示与子代理生命周期事件条**：
  - `.transcript > .system` 统一左缩进 `var(--chat-indent)`（`46px`，窄屏 `38px`），外层继续继承 `.transcript > *` 宽屏居中约束；普通 `notice` / `warning` / `error` 由内层 `.system-card`（多行为 `details.system-card`）承载背景、边框与语义文字色，宽幅约束为 `max-width: min(86%, 100%)`（窄屏 `100%`），嵌套在 `.process-body` 或 `.child-log` 内自动零多余缩进。
  - `level === "notice"` 的单行子代理生命周期消息（`开始` / `完成` / `超时` / `失败` / `已取消`）渲染为专属事件条 `.subagent-event-card`（左侧 `2.5px` 语义色条、短状态徽章、等宽加粗子代理名、单行省略任务描述、可选模型/思考胶囊，相邻事件间距 `4px`）；在对话区可点击联动打开右侧「子代理」面板并定位展开对应子代理。
- **Markdown 本地图片与工作区文件链接**：
  - 渲染阶段通过 `normalizeLocalImageSrc` 将相对路径 / `file://` 图片移出 `src` 并写入 `data-local-src`（附加 `md-local-img` 与 `loading="lazy"`），避免首帧向根路径请求 404，也不污染 `mdCache`。
  - 对话区与右侧 `.md` 文档预览在挂载后分别按工作区根目录或文档所在 `baseDir` 解析为 `/api/file?session=...&path=...`，提供加载失败降级（`.is-broken`）与全屏灯箱放大查看/下载（含表格内缩略图上限）。
  - 所有工作区非目录文件（不仅限于富媒体/PDF）均在 Markdown 链接与行内引用中支持点击查看（`data-preview` + `eye` 按钮，且移除 `target="_blank"` 避免误跳新标签）与下载（`download` 按钮）；目录保持 zip 下载。
- **历史回放与总用时**：服务端从 `usage`、`llm/call`、`tool/executed` 与 `turn/completed` 还原每步耗时/token、工具耗时、回合摘要与 `activeSec`（排除审批/等待询问）；SQLite 快照缓存 `_SCHEMA_VERSION = 2`。
- **右侧启动器主 / 子 Agent 树状层级**：
  - `View.live_payload()` 与 `Hub._subagent_rows()` 统一提供 `parentId`、`depth` 与 `phaseKind`（`live_payload()` 零磁盘 IO 列出运行中 `subagents`），`_watch_subagents()` 将子代理非计时字段纳入变化签名，避免纯计时触发广播。
  - 「正在运行」区块按主会话分组为 `.ov-task-group`（最多展示 6 个主会话组），标题右侧按需显示 `N 主 · M 子`；L1 主行含左侧 `2.5px` 状态色条、`主` 微标、当前标记与独立可点击的子代理折叠开关（默认展开）；L2+ 子行置于轻凹槽 `.ov-task-children` 内，按 `parentId` / `depth` 先序遍历并渲染连续树干与 L 形分支线，点击子行直达对应父会话并定位展开该子代理。
- **输入岛上下分层**：
  - 上方细条（`.composer-meta-bar`）：仅承载遥测信息（左侧上下文占用与 `tok/s · 缓存 · 用量`，右侧 `总用时`），三者统一 `min-height: 22px / padding: 1px 7px / border-radius: 6px / 11.5px`。
  - 下方底栏（`.composer-bar`）：左侧 `/`、附件、模型、思考强度、权限；右侧「只看对话 / 预测」两个纯图标开关与发送/暂存/插入/停止按钮。
  - 顶栏保持极简，仅保留全局导航、面包屑、对话更多菜单、右侧栏开关、皮肤按钮与设置。

## 5. 空白会话待机仪表盘与新建对话快捷键
- **待机仪表盘（`.welcome-card`）**：`src/xsgent/web/static/js/welcome.js` 渲染个人问候（自定义 `userName` 且非 `你` 时展示）、工作区微标、统一凹槽分段视图开关（`概览` / `模型` / `项目`）、筛选栏（项目下拉、`含归档` 胶囊、时间范围 `全部` / `30 天` / `7 天`、轻量刷新按钮）与底部快捷起手提示。
- **2×3 KPI 与世界经典书海阶梯**：KPI 统一 `tabular-nums`；底部 `.welcome-book` 展示 `Lv.1–Lv.8` 世界级经典著作等价换算（《麦琪的礼物》→《小王子》→《百年孤独》→《莎士比亚全集》→《人间喜剧》全集→《大英百科全书》→《四库全书》→《古腾堡世界书库》），支持展开 8 级书海阶梯（含作者/出处副标、门槛与距下一档差额进度条）。
- **26 周贡献热力图**：周一至周日 × 26 周 CSS Grid，月份表头与「一 / 三 / 五」标签，悬停/键盘聚焦/点击锁定实时查看单日 Token、会话与消息明细；5 档色阶严格使用 `color-mix(in srgb, var(--primary) ...)` 与 `--inset` / `--card-inner`，确保 4 深 2 浅全部 6 套皮肤清晰协调。
- **统计口径**：由 L3 `xsgent.app.view.usage_overview` 聚合（`usage.overview` RPC 调用 `asyncio.to_thread`），跳过 `parent_id` 子会话文件改从根会话 `subagent/completed` 累加子代理用量，避免重复统计；支持 `llm/call` 回填缺失 `model`/`at`，并以 `mtime_ns + size + ino` 两级缓存加速。
- **新建对话快捷键**：全局动作 `session.new` 默认 `alt+n`（避开浏览器拦截，可在设置页改绑），左侧 `.side-new` 右侧 `.kbd-hint` 实时同步当前键位文案；Web 端额外为未占用的 `ctrl+n` / `meta+n` 提供桌面 WebView2 / PWA 兜底触发。
