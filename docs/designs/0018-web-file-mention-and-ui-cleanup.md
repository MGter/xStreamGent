# 0018 Web 文件 @ 引用、系统提示词折叠提示与界面清理设计

- **日期**：2026-12-25
- **状态**：已实施（2026-12-27；系统提示词折叠提示、热力图紧凑单位、顶栏/页脚清理与 `@[路径]` 引用芯片 + 输入框镜像高亮全部落地；对应需求 `R-0062`）
- **定位**：一次 Web 前端交互打磨：目录/搜索结果支持把工作区文件以 `@[路径]` 引用到输入框并在消息里渲染为可跳转文件芯片；系统提示词等长系统消息的「点击展开 ↔ 点击收起」改为由渲染层按展开状态输出；热力图明细 token 改用紧凑单位；清理左上角搜索图标与左下角入口。
- **关联源码**：
  - 对话输入与消息：`src/xsgent/web/static/js/chat.js`、`viewer.js`、`panels.js`、`app.js`、`util.js`
  - 系统消息渲染：`src/xsgent/app/view/formatting.py`、`app/renderer.py`、`app/turns.py`、`web/transcript.py`、`tui/renderer.py`、`tui/widgets.py`、`tui/app.py`、`render.py`
  - 待机页：`src/xsgent/web/static/js/welcome.js`、`app.css`
  - 文件接口：`src/xsgent/web/hub.py`（`files.*`）、`src/xsgent/app/view/files.py`、`src/xsgent/app/downloads.py`
  - 样式：`src/xsgent/web/static/app.css`

---

## 0. 需求与最终结论

| # | 原始需求 | 最终结论 |
| --- | --- | --- |
| 1 | 目录里搜到的文件不只能下载，还能 @ 引用到输入框 | **做**：语法 `@[工作区相对路径]`，只提示路径、不填充内容 |
| 2 | 系统提示词的「点击展开 - 点击折叠」对应出现 | **做**：提示移出正文，UI 按展开状态渲染「点击展开 / 点击收起」，TUI 与 Web 同步改 |
| 3 | 重新画头像 | **本轮不做**（用户明确搁置） |
| 4 | 新会话界面的那个框加折叠按钮 | **取消** |
| 5 | 活跃热力图和个人等级合并到一行；热力图 token 带单位 | 合并**取消**；只改热力图 hover/置顶明细与 aria 的 token 单位（沿用 K/M，完整数字留在 title） |
| 6 | 新建会话界面上面几个框都能收缩 | **取消**（与 #4 一并取消；折叠状态记忆按会话也不再需要） |
| 7 | 左上角搜索与右侧面板搜索同功能，去掉左上角那个 | **做**：只删顶栏搜索图标按钮；左栏「搜索会话」过滤框保留，右栏面板搜索不变 |
| 8 | 左下角的设置、快捷键与命令挪到右上角 | **做**：删左下「设置」按钮（右上齿轮已有）；右上加独立 `?` 图标打开「快捷键与命令」；左下环境/版本条保持原位 |

> 明确不做：头像重画、各类折叠按钮、热力图与书籍等级并排、`files.search` 增加行号返回、TUI 目录面板的 @ 引用、旧会话「点击展开」正文兼容。

---

## 1. 文件 @ 引用（需求 #1）

### 1.1 语法与发送契约

- 引用标记统一为 **`@[工作区相对路径]`**：
  - 路径相对工作区根、POSIX 分隔符、不带前导 `./`（与 `files.list` / `files.search` 返回的 `path` 一致，见 `web/hub.py:2944-2954`、`3039-3048`）。
  - 路径含空格原样放在方括号内：`@[docs/Design Notes.md]`。
  - 目录同样引用，保留原路径即可（如 `@[src/agent]`）；不在方括号外补斜杠。
  - 路径本身含 `]` 时插入时转义为 `\]`（解析侧允许 `\]`）；仅影响极端文件名。
- **发送给模型的内容就是字面文本 `@[路径]`**：不改用户消息文本、不读取/填充文件内容、不改 agent 工具参数解析（模型自行把路径交给 `read_file` 等工具）。
- 远程工作区同样允许引用：只插相对路径文本，不碰远端磁盘，不依赖 `files.read`。
- 本期**不改 `files.search` 返回结构**：`search_text` 只返回路径（`app/view/files.py:219+`、`web/hub.py:3042-3048`），`[文本]` 与 `[文件名]` 命中一律插纯路径，不带行号。

### 1.2 入口按钮（目录行与搜索结果行）

- `panels.js` 的 `fileRow(path, label, folder, note)`（`panels.js:897-905`）生成的目录行与搜索结果行，在右侧 `span.actions` 中**在下载按钮左侧并列增加 `@` 按钮**（悬停/触屏常显规则沿用现有 `.row.file .actions`）：
  - 图标：`util.js` 的 `ICONS` 新增 `at`（`@` 线条图标），用现有 `iconButton("at", ...)`。
  - `title` / `ariaLabel`：`引用 ${label} 到输入框`。
  - 出现条件：`label !== "../"`；远程目录不能下载（`panels.js:902` 现有逻辑）但**仍显示 `@` 按钮**；文件与目录都给。
  - `..` 行、文件预览头部（`showFile`）、编辑态不加入口。
- 点击行为：通过 `panels.js` 既有的 `hooks` 注入机制（`initPanels(options)`，`panels.js:11-13`）调用新 hook `quoteToInput(path)`，不引入 `panels.js → app.js` 的反向导入。

### 1.3 插入到哪个输入框、插在哪

- **目标面板**：当前聚焦的对话面板。实现取 `app.js` 的 `targetChat()`（`app.js:154-157`），其依据 `activeChat` 由居中布局 `Layout.onActivate` 跟踪（`app.js:130-137`）；点左侧栏按钮后焦点虽离开对话，`activeChat` 仍指向刚才聚焦的面板，正好符合“分屏时插入当前聚焦面板”。
- **插入位置**：光标处（选区被替换）：
  - `ChatPane` 新增 `insertAtCursor(text)`：用 `prompt.setRangeText(text, selectionStart, selectionEnd, "end")` 插入并把光标放到 token 之后，随后 `prompt.focus()` + `onEdited()`（`onEdited` 负责发送按钮、自动高度、草稿保存、菜单刷新，`chat.js:2396-2409`）。
  - 若输入框处于斜杠命令菜单态（值以 `/` 开头且无换行，`refreshMenu` 条件 `chat.js:2411`），先按 `toggleCommands` 同款逻辑退出命令态（还原 `beforeSlash`、清空菜单），再在光标处插入，避免 `@[...]` 被当成命令参数。
- `app.js` 新增 hook 实现：

  ```js
  quoteToInput(path) {
    const chat = targetChat();
    if (ui.rightMax) setRightMax(false);
    chat.insertAtCursor(`@[${path.replaceAll("]", "\\]")}]`);
  }
  ```

  路径由服务端返回的工作区相对路径直接拼接，不做额外规范化。

### 1.4 输入框内高亮（不可点击）

- 输入框仍是 `<textarea class="prompt">`（`chat.js:861`），**不改成 contenteditable / chip 编辑器**，草稿、选区、快捷键、输入法全部保持原样。
- 高亮实现：在 `composer-box` 内、`prompt` 下层增加 `div.prompt-mirror`（`aria-hidden="true"`、`pointer-events: none`）：
  - 与 textarea 使用相同字体、行高、内边距、宽度与 `white-space: pre-wrap; overflow-wrap: break-word`，只负责绘制背景高亮；textarea 自身文字保持可见。
  - 镜像内容由草稿文本生成：文本节点 + 对 `@\[(...)\]` 匹配段包一层 `<mark class="at-ref-mark">`；末尾补一个与草稿尾部换行等量的占位，保证最后一行高度一致。
  - 在 `onEdited`、`resize`、`scroll`、窗口尺寸变化时同步文本与 `scrollTop`；`setPrompt` / 建议填入 / 历史回填 / 草稿恢复都经由 `onEdited` 或显式调用同步函数。
- 降级：镜像层属于纯装饰；同步函数内部出错或布局异常时隐藏镜像层，功能不受影响。
- 光标/选区不可见等交互问题不在设计内引入——镜像层永不接收指针事件。

### 1.5 消息气泡里的文件芯片渲染

- 用户消息当前是 `div.body.plain` 直接 `textContent`（`chat.js:535`、`app.css:2350`）。改为新增 `renderUserText(text)`：按 `@[...]` 语法把纯文本切成文本节点与芯片节点，**全部用 DOM 文本节点/`h()` 构造，不拼 `innerHTML`**（避免 XSS）。
- 芯片节点：`span.at-ref`，`data-at-ref="<path>"`，显示 `@` + 路径文本（目录可保留尾斜杠无）；初始不带查看/下载按钮，交给现有「提到的文件」链路解析：
  1. `chat.js` 的 `#collectRefs`（`chat.js:1739`）选择器增加 `.body.plain .at-ref`；`refCandidate(el)`（`chat.js:563-570`）优先读取 `el.dataset.atRef`（保留 `data-ref-candidate` 给工具行预留下载按钮，见 `chat.js:342`、`viewer.js:104`）。
  2. 通过既有 `files.locate` 批量校验（`chat.js:1761-1775`、`downloads.locate`，`app/downloads.py:162-180`）并写入 per-root `refs` 缓存；校验失败（工作区里没有这个路径）时芯片保持普通文字外观、不挂任何按钮。
  3. 命中后调用 `viewer.js` 的 `markFileRef(el, info)`（`viewer.js:101-137`）复用查看/下载能力，按 `data-at-ref` 分支补齐：
     - **文件**：给芯片本身设置 `data-preview=info.path`（复用 `transcriptWrap` 的 `[data-preview]` 点击委托 `chat.js:802-805` → `hooks.openViewer` → 右侧目录面板预览），并追加现有 `.ref-download` 下载按钮；不再额外追加 `.ref-preview` 眼睛按钮。
     - **目录**：给芯片本身设置 `data-open-folder=info.path`；追加现有 `.ref-download` 打包下载按钮。`transcriptWrap` 点击委托新增 `[data-open-folder]` 分支，调用新增 hook `hooks.openFolder`（`app.js` 实现同 `openViewer`：有未保存修改先提示 → 打开右侧「目录」面板 → `openFolder(path)`）。
     - 普通行内代码/链接文件的 `markFileRef` 行为保持不变。
- 新写出的文件、回合结束仍走 `recheckRefs`（`chat.js:1777-1781`），芯片自动重新定位。
- 作用域：只解析**用户消息气泡**里的 `@[...]`；助手消息里的行内代码/链接继续走现有引用机制，不解析 `@[...]`（避免代码块误判）。

### 1.6 边界与不做

- 路径相对工作区根：无论目录面板当前浏览到哪一层，插入的都是工作区相对路径。
- 不检查文件当前是否还存在才允许插入（目录行/搜索结果来自服务端列表，必定存在）；发送时仍只是文本，模型以工具读取结果为准。
- 不改 `files.search`、`downloads.locate`、`files.locate` 的服务端契约。
- 不改 TUI 目录面板（TUI 暂不支持 @ 引用）。

---

## 2. 长系统消息的展开/折叠提示（需求 #2）

### 2.1 现状根因

- 提示被写进正文：`system_prompt_preview(..., hint="；点击展开")`（`app/turns.py:193-220`）拼进摘要首行；Web `hub.py:931` 与 TUI `tui/app.py:3223` 传入 `hint="；点击展开"`。
- 默认折叠判定依赖字符串：`app/view/formatting.py:89-97` 的 `"点击展开" in first`，及前端兜底 `chat.js:387` 的 `!first.includes("点击展开")`。
- 展开后标签无法翻转：Web `<details>` 摘要里是固定首行；TUI `SystemLine` 没有折叠提示，只有工具行写死 `[点击收起]`（`tui/widgets.py:716-717`）。
- 结论：必须把提示移出正文，改为「结构化折叠标记 + 渲染层按状态出标签」。旧会话正文里的“点击展开”不做兼容（按用户确认，当普通长消息按行数阈值判定）。

### 2.2 契约调整

- `app/turns.py`：`system_prompt_preview` 删除 `hint` 参数，摘要首行固定为 `系统提示词（{len} 字符，约 {tokens} tokens）`；`hub.py:931`、`tui/app.py:3223` 去掉 `hint="；点击展开"` 传参。
- `app/view/formatting.py`：`opens_by_default(message: str, *, folded: bool = False) -> bool`：
  - `💭` 思考过程 → `True`（行为不变）；
  - `folded=True` → `False`（显式默认折叠，不再靠正文关键字）；
  - 其余按现有阈值：`rest.count("\n") < 14` 展开，否则折叠（`_OPEN_LINES = 14`）。
- Renderer 协议 `app/renderer.py:47`：`info(self, message: str, *, style: str = "dim", folded: bool = False)`，新增关键字 `folded`（仅用于本次系统提示词预览挂载，其他调用保持默认）。
  - 实现同步：`web/transcript.py:518`（`_system` 透传 `folded`，`_add("system", {..., "open": opens_by_default(message, folded=folded)})`）、`tui/renderer.py:171`（队列携带 `folded`，消费处 `tui/renderer.py:298` 传给 `SystemLine`）、CLI `render.py:630`（接受并忽略）。
  - 测试里的手写 renderer fake 需同步签名（`folded: bool = False` 或 `**kwargs`），当前 `tests/test_commands.py:44` 为精确签名，需补参数。

### 2.3 标签规则（TUI 与 Web 一致）

- **只有默认折叠的长系统消息**（`open` 为 `False` 且多行）显示提示；短的多行系统消息（默认展开，如命令输出）保持现状，不显示「点击收起」。
- 提示文字与状态一一对应：
  - 折叠态：`点击展开`
  - 展开态：`点击收起`
- Web（`chat.js` 的 `systemNode`，`chat.js:380-392`）：
  - 去掉 `first.includes("点击展开")` 兜底；`open` 取 `item.open`，缺省时仍按 `rest.length <= 14` 兜底（`rest` 为全文其余行数组）。
  - 多行折叠项的 `<details><summary>` 追加 `<span class="fold-hint">`；初始文本按 `details.open` 取「点击展开/点击收起」，监听 `details` 的 `toggle` 事件同步切换。仅当该项是默认折叠长文时追加该节点。
  - 样式：延续 `dim` 小字，`summary` 保持可点击。
- TUI（`SystemLine`，`tui/widgets.py:887-943`）：
  - 新增 `folded: bool = False` 构造参数；`_expanded = "\n" in message and opens_by_default(message, folded=folded)`。
  - 记录可折叠长文标记（`not opens_by_default(message, folded=folded)` 且多行）；`_summary` 在首行末尾追加 `  [点击展开]`，`_details` 在第一行末尾追加 `  [点击收起]`，点击/`set_transcript_expanded` 切换时按 `_expanded` 重建（与 `ToolResultBlock` 的 `[点击收起]` 风格一致）。
  - 短消息/思考过程不追加提示。
- Web `item.open` 已由服务端在 `web/transcript.py:507` 计算并下发，前端不重复实现阈值语义；`chat.js` 的兜底仅服务于缺字段的历史条目。

---

## 3. 热力图 token 单位（需求 #5 剩余部分）

- 现状：热力图 hover/置顶明细 `dayDetailContent` 用 `formatFullInt(cell.tokens)` 显示 `12,345 tokens`（`welcome.js:97-111`）；格子的 `ariaLabel` 与 `title` 同样用完整数字（`welcome.js:238`）。
- 调整：
  - 明细可见文本改为 `` `${formatCompactTokens(cell.tokens)} tokens` ``（沿用现有 `K/M/B/T` 规则，`welcome.js:29-39`），如 `12.5K tokens`。
  - 格子的 `ariaLabel` 改为紧凑单位（`welcome.js:238`）。
  - 格子的 `title` **保留完整数字**（`formatFullInt(cell.tokens) tokens`），需要精确值时由原生 tooltip 提供。
  - 明细容器可加 `title` 展示完整数字（与格子 title 一致），不强制。
- 不改 `heatmapSummaryText`、KPI、单日峰值、书籍等级门槛（均已 `formatCompactTokens`）。
- 不合并热力图与书籍等级布局（用户取消）。

---

## 4. 界面入口清理（需求 #7、#8）

### 4.1 去掉左上角搜索图标

- `app.js:500-506` 删除 `searchBtn` 定义与顶栏 `top-cluster` 中的挂载（`app.js:525`），顶栏左簇只保留侧栏开关与布局菜单。
- 保留：左栏「搜索会话」过滤输入框（`panels.js:93`、`112`）；右侧检查器搜索栏（`inspector.js:426-476`）及其 `focusSearch()` 方法（供右侧面板内部/其他调用方继续使用）。
- 无快捷键绑定依赖该按钮，不需要补默认键。

### 4.2 左下角入口迁移

- `app.js:256-260` 的 `sideFooter`：
  - 删除「设置」按钮（右上角已有齿轮 `settings`，`app.js:529`）。
  - 删除「快捷键与命令」按钮。
  - 保留 `footerEnvBtn`（环境状态点 + 版本号，点击打开统计面板）；左侧栏底部只剩版本/环境条。
- 顶栏右簇（`app.js:528-531`）在 `rightToggle` 与主题按钮之间新增独立问号图标：`iconButton("help", labelled("help", "快捷键与命令"), () => runAction("help", true))`；Alt+H 快捷键（`runAction("help")`）不变。

---

## 5. 详细改动清单

| 文件 | 改动 |
| --- | --- |
| `src/xsgent/web/static/js/chat.js` | 新增 `insertAtCursor`；`renderUserText` 解析 `@[...]` 生成 `.at-ref` 芯片；`#collectRefs` 包含 `.at-ref`，`refCandidate` 优先 `dataset.atRef`；`transcriptWrap` 点击委托增加 `[data-open-folder]`；`systemNode` 去掉字符串判定、按 `details.open` 与 `toggle` 切换 `fold-hint`；镜像层同步函数与调用点 |
| `src/xsgent/web/static/js/viewer.js` | `markFileRef` 按 `data-at-ref` 分支：文件芯片本体加 `data-preview`、目录加 `data-open-folder`，只追加 `.ref-download`；普通引用行为不变 |
| `src/xsgent/web/static/js/panels.js` | `fileRow` 增加 `@` 按钮（`../` 除外，远程目录也显示），经 `hooks.quoteToInput(path)` 插入 |
| `src/xsgent/web/static/js/app.js` | `initPanels` 注入 `quoteToInput`；`chatHooks` 增加 `openFolder`（同 `openViewer` 的未保存保护+打开右侧目录面板）；删除 `searchBtn`；顶栏加 `help` 图标；`sideFooter` 删设置与快捷键按钮 |
| `src/xsgent/web/static/js/util.js` | `ICONS` 增加 `at` |
| `src/xsgent/web/static/js/welcome.js` | 热力图明细与 aria 改 `formatCompactTokens`，格子 `title` 保留完整数字 |
| `src/xsgent/web/static/app.css` | `.prompt-mirror` / `.at-ref-mark`；`.at-ref` 芯片与 `.fold-hint` 样式 |
| `src/xsgent/app/turns.py` | `system_prompt_preview` 删除 `hint` 参数与拼接 |
| `src/xsgent/app/view/formatting.py` | `opens_by_default(message, *, folded=False)`，移除 `"点击展开"` 字符串分支 |
| `src/xsgent/app/renderer.py` | `info(..., *, style="dim", folded=False)` |
| `src/xsgent/web/transcript.py` | `info` / `_system` 透传 `folded`；`open` 用 `opens_by_default(message, folded=folded)` |
| `src/xsgent/web/hub.py` | `_mount_system_prompt` 去掉 `hint` 传参，改传 `folded=True` |
| `src/xsgent/render.py` | CLI `info` 接受并忽略 `folded` |
| `src/xsgent/tui/renderer.py` | `info` 队列携带 `folded`，消费处传给 `SystemLine` |
| `src/xsgent/tui/widgets.py` | `SystemLine` 支持 `folded` 与「点击展开 / 点击收起」状态标签 |
| `src/xsgent/tui/app.py` | `_mount_system_prompt` 去掉 `hint`，传 `folded=True` |
| `tests/test_change_view.py` | 更新 `opens_by_default` 断言为结构化 `folded=True` |
| `tests/test_tui.py` | 系统提示词折叠/展开标签断言；新会话挂载用例检查折叠态含「点击展开」、展开后含「点击收起」 |
| `tests/test_web_ui_upgrades.py` | 前端静态/单测：`@` 按钮、芯片解析、`folded` 下发、热力图紧凑单位、顶栏与页脚入口 |
| `tests/test_web.py`、`tests/test_cli.py` 等 | 如涉及 renderer fake 签名或 `system_prompt_preview` 调用，补 `folded` / 去 `hint` |

---

## 6. 测试与验收

### 6.1 自动化

- `uv run pytest -q`（全量）
- 重点用例：
  - `tests/test_change_view.py`：`opens_by_default("系统提示词\n短", folded=True)` 为 `False`；普通长文按行数阈值；思考过程始终展开。
  - `tests/test_tui.py`：新会话系统提示词默认折叠且摘要含「点击展开」，点击后含全文与「点击收起」；短系统消息不含提示；`ToolResultBlock` 的 `[点击收起]` 不受影响。
  - `tests/test_web_ui_upgrades.py`：用 Node 跑纯函数——`@[...]` 解析/转义、`formatCompactTokens` 明细文本；静态断言顶栏无搜索按钮/新增 help 图标、页脚无设置按钮、`fileRow` 含 @ 按钮、CSS 含 `.prompt-mirror` / `.at-ref`。
  - `tests/test_web.py`：`system_prompt_preview` 无 hint；Web transcript `system.open` 由 `folded` 决定。
- `uv run ruff check .`、`uv run pyright`；改动的 JS 过 `node --check`。

### 6.2 手工验收

1. 目录面板与搜索结果中，文件/目录行悬停出现 `@` 与下载按钮；远程目录只有 `@`。
2. 点击 `@`：插入当前聚焦对话面板的光标处，输入框高亮 `@[...]`；分屏时插入当前聚焦那一栏；斜杠命令态先退出菜单；带空格路径显示为 `@[docs/xx yy.md]`。
3. 发送后：用户气泡里该段渲染为芯片，点击文件芯片在右侧目录面板预览；存在查看/下载按钮（文件为预览+下载，目录为打开目录+打包下载）；不存在的路径保持普通文字；`[文本]` 搜索结果插入纯路径。
4. 远程工作区同样可插入与识别（不触发远端读全文）。
5. 新会话系统提示词折叠显示「…；点击展开」由 UI 追加，点击展开后改为「点击收起」，再点恢复；TUI 表现一致；短系统消息无提示。
6. 热力图 hover/置顶明细显示 `12.5K tokens`，aria 为紧凑值，`title` 为完整数字；右上角有 `?` 图标，左下无「设置」「快捷键与命令」但保留版本/环境条；顶栏无搜索图标，左栏会话过滤与右栏搜索正常。

---

## 7. 风险与回退

- **输入框镜像高亮**：字体度量/滚动同步偏差会导致高亮错位。缓解：镜像层 `aria-hidden`+`pointer-events:none`，同步失败直接隐藏，功能降级为普通 textarea。
- **模型对 `@[路径]` 的理解**：工具参数不接受该包装，依赖模型提取括号内路径；本期不改 agent 解析，避免展示语法渗入工具契约。若实测失败，后续可在提示词补一句说明或由前端在发送时附加路径清单。
- **renderer 协议新增关键字**：遗漏某个 fake/实现会导致 pyright 报错；以全量 pyright 兜底。
- **`markFileRef` 分支改动**：避免影响工具行预留下载按钮（`data-ref-candidate`）与普通引用按钮，通过独立 `data-at-ref` 属性隔离。
- 各项改动相互独立，可按需求单独回退；无会话格式/持久化迁移。

---

## 8. 实施顺序

1. 系统提示词折叠提示（纯 Python + TUI/Web 渲染 + 测试），不涉及前端交互风险。
2. 热力图 token 单位与顶栏/页脚入口清理（小改动）。
3. 文件 @ 引用：先做插入与消息芯片（`fileRow` 按钮、`insertAtCursor`、`renderUserText`、`markFileRef` 分支、目录跳转），再做输入框镜像高亮。

---

## 9. 取消项记录

- 头像重画（#3）：本轮搁置，后续单独设计。
- 新建会话页各框折叠（#4/#6）及按会话记忆折叠状态：不做。
- 热力图与个人等级并排一行（#5 前半）：不做。
- `files.search` 返回行号：不做。
