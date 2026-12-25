# 0019 交互式提问弹窗（ask_user）设计

- **日期**：2026-12-25
- **状态**：已实施（v0.13.0）
- **定位**：让 Agent 在回合中途可以**暂停并弹窗向用户提问**，用户从 **3–4 个互斥选项里单选一个**（可附带「其他…」自定义回答与「跳过」），回答作为工具结果让当前回合继续；弹窗里对推荐项加 `✦ 推荐` 徽标并默认选中，视觉语言与「下一问建议」一致。用户不再需要从回答正文里复制粘贴选项。
- **参考机制**：
  - Google Antigravity（反重力）`ask_question` 工具 / `/grill-me`：回合中途阻塞式工具调用；消息输入框上方卡片，选项 + Other + Skip + Submit；推荐项排第一并加 `(Recommended)`；root 会话无限等待，子代理提问有超时。
  - Claude Code `AskUserQuestion`（1–4 题、每题 2–4 选项、始终有 Other、超时可配）、Codex `request_user_input`（1–3 题、2–3 选项、`None of the above`）、Cursor `AskQuestion`（选项 + Other、超时自动跳过的坑）。
  - 共同结论（本设计直接吸收）：**独立工具 + 阻塞等待**（不要塞进权限审批 UI）；**推荐项用结构字段**；**按 option id 回传**；**skip / cancel / unavailable 分开**；**固定选项上限且不要因超限让模型只收到“已跳过”**；**控制提问频率**（每回合上限）。
- **关联源码**：
  - 阻塞交互与审批模板：`src/xsgent/agent/approval.py`、`src/xsgent/app/turns.py`（`ApprovalService` 与 `responders` 注入）、`src/xsgent/agent/loop.py`
  - 工具注册与分派：`src/xsgent/agent/tools.py`、`src/xsgent/agent/loop.py`（`_turn_tools` / `_execute_tool_inner` 内建控制工具分派）
  - 下一问建议（推荐样式与辅助模型参考）：`src/xsgent/agent/suggest.py`、`web/static/js/chat.js`（`.suggestions` / `✦`）
  - TUI：`src/xsgent/tui/screens.py`（`ApprovalScreen`、`OptionList` 用法）、`src/xsgent/tui/app.py`、`src/xsgent/tui/widgets.py`
  - Web：`src/xsgent/web/hub.py`（`view.approvals`、`_respond`、`_snapshot`、`op_approve`）、`web/static/js/dialogs.js`（审批队列与 `modal`）、`app.js`、`chat.js`、`app.css`
  - 状态与遥测：`src/xsgent/status.py`、`src/xsgent/agent/settlement.py`、`src/xsgent/agent/telemetry.py`
- **关联设计**：[0018 Web 文件 @ 引用与界面清理](./0018-web-file-mention-and-ui-cleanup.md)（同期独立特性，互不依赖）。

---

## 0. 范围与结论

**做什么**

1. 新工具 `ask_user`：模型在一次工具调用里给出 1 个问题 + **3–4 个互斥选项**（每项 `label`、可选 `description`、`recommended`），仅主会话可用。
2. 阻塞式交互服务 `AskService`（与 `ApprovalService` 同构）：`ask_user` 执行时暂停，向 TUI / Web / CLI 应答者请求；用户选定/自定义/跳过后写审计事件，并把结果作为工具结果交还模型，当前回合继续。
3. TUI 模态屏 `AskScreen` 与 Web 模态弹窗：展示问题与选项，推荐项带 `✦ 推荐` 徽标并默认高亮/选中；支持键盘 `1–4`、`↑/↓ + Enter`、点击、`其他…` 自定义输入、`跳过`。
4. 推荐项：由主模型在生成选项时用结构化字段 `recommended: true` 标注（至多一个），不新增额外模型调用；样式与「下一问建议」的 `✦` 一致。
5. 配套：新状态阶段「等待回答」（计时与动画暂停）、等待耗时从工具执行耗时中扣除、审计与遥测字段、会话列表/任务面板「待回答」角标、取消/跳过/不可用语义、并发只读工具不与其并行。

**不做什么（本期）**

- 多选题（`multiSelect`）、单次调用多题（一次只问一个核心问题）。
- 超时自动提交选项（root 会话像审批一样无限等待；子代理不支持提问）。
- 回答后追加用户消息气泡或回填输入框（只作为工具结果进入模型历史；气泡里用提问工具行展示）。
- 用辅助模型给选项兜底排序/推荐（后续可复用 `suggest` 的辅助模型管线，新增 `purpose="ask_recommend"`，本期不做）。
- 选项图片 / Markdown 预览、移动端/通知栏回答。
- 修改会话日志格式（问题与回答就是普通的工具调用与工具结果消息）。

---

## 1. 工具契约：`ask_user`

### 1.1 Schema

`src/xsgent/agent/ask_tool.py` 新增 Pydantic 模型 `AskUserArgs`、`AskOptionArgs` 与 `ask_tool_schema()`（风格对齐 `todo.py` / `sleep_tool.py`）：

```json
{
  "question": "要把配置存储换成哪种方案？",
  "header": "配置存储",
  "options": [
    { "label": "沿用 ~/.xsgent/settings.json", "description": "改动最小，兼容现有用户", "recommended": true },
    { "label": "迁移到 SQLite", "description": "支持多进程并发写，但要写迁移脚本" },
    { "label": "拆成按项目分文件", "description": "便于仓库内共享项目配置" }
  ]
}
```

| 字段 | 规则 |
| --- | --- |
| `question` | 必填，非空，≤ 500 字符；一句话说清要用户决定什么 |
| `header` | 可选，≤ 12 字符；弹窗标题与工具行摘要 |
| `options` | 必填，**严格 3–4 项**（<3 或 >4 直接返回参数错误让模型重试，不在宿主侧静默增删） |
| `options[].label` | 必填，非空，≤ 40 字符；写用户能直接选的答案内容，不写「选项 A」 |
| `options[].description` | 可选，≤ 200 字符；一句取舍说明 |
| `options[].recommended` | 可选布尔，**至多一个为 `true`**；多个 `true` 时参数错误（`至少…`），零个允许 |
| 选项 id | 宿主按序生成 `o1..o4`，不信任模型给 id；回传与审计只认宿主 id |

校验失败返回 `错误：ask_user 的参数不合法：...`（`ReasonCode.INVALID_ARGS`），模型可立即修正重试，弹窗不出现无效内容。

### 1.2 工具说明（写进 schema `description`，不改系统提示词主体）

- **何时用**：仅当推进任务确实缺少用户才能拍板的信息（产品取舍、外部约束、偏好），且无法通过读代码/搜索/命令查证时。
- **何时不用**：能用工具查证的、或只是确认危险操作（那是审批弹窗）、问候/闲聊/汇报进度时都不要提问；不要为了「看起来在协作」而提问。
- **选项质量**：3–4 个互斥、具体、可执行；至少一个能推进当前任务；有明显最优时把该选项**放第一位**并标 `"recommended": true`。
- **收到跳过**：不要再追问同一问题，按合理默认继续，并在回复里说明假设。
- **频控**：同一回合最多调用 3 次（代码常量 `MAX_ASKS_PER_TURN = 3`，主 Agent 内计数，`_run` 开头清零）；超限直接返回错误文本，提示模型自行决断。
- **不暴露写操作**：`ask_user` 本身无副作用，但不标 `read_only`，保证串行执行（见 §2.4）。

### 1.3 返回给模型的文本（固定格式，前端也据此渲染）

| 结果 | 工具结果文本 |
| --- | --- |
| 选中选项 | `用户选择了：<label>\n<description>`（描述为空则只有首行）；若选中的是推荐项，前缀改成 `用户选择了推荐项：<label>` |
| 自定义回答 | `用户选择了自定义回答：<text>` |
| 跳过 | `用户跳过了这个问题。请基于现有信息与合理默认自行决定并继续，不要重复提问。` |
| 不可用（无应答者/headless） | `错误：当前环境不支持交互式提问（没有可用的回答界面）。请自行做出合理默认并说明假设。`（`ReasonCode.ASK_UNAVAILABLE`） |
| 取消（回合被中断等） | 正常路径直接向上传播 `CancelledError`；若应答者返回取消但回合未取消：`错误：用户取消了提问`（`ReasonCode.ASK_CANCELLED`） |

---

## 2. 核心链路：阻塞等待（仿审批）

### 2.1 新模块 `src/xsgent/agent/ask.py`

与 `agent/approval.py` 对称（**不塞进审批 UI，也不复用 `ApprovalService`**）：

```python
class AskOutcome(StrEnum):
    ANSWERED = "answered"      # 选中某个选项（option_id）
    CUSTOM = "custom"          # 自定义回答（text）
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    UNAVAILABLE = "unavailable"

@dataclass(frozen=True)
class AskOption:  id: str; label: str; description: str; recommended: bool

@dataclass(frozen=True)
class AskRequest:
    request_id: str; session_id: str; call_id: str | None
    agent: str; header: str; question: str; options: tuple[AskOption, ...]
    allow_custom: bool = True; allow_skip: bool = True

@dataclass(frozen=True)
class AskResponse: outcome: AskOutcome; option_id: str | None = None; text: str = ""

AskResponder = Callable[[AskRequest], Awaitable[AskResponse | None]]
```

`AskService`（字段：`_session`、`_responders`、`_turn_open`、`_dispatch_lock`）：

- `begin_turn()` / `end_turn()`：与 `ApprovalService` 一样由 `Agent._run()` 开关；回合未打开时 `request()` 直接返回 `UNAVAILABLE`，不写事件。
- `child(session)`：子代理继承同一组 responders（即使本期子代理不暴露 `ask_user`，保持结构对称）。
- `async request(request) -> AskResponse`：
  1. 写审计 `ask/asked`（含 `request_id`、`call_id`、`agent`、`header`、`question`、`options` 摘要、`recommended_id`）；写失败只记日志、不影响提问（与审批 fail-closed 不同，提问不是放行权限）。
  2. 在 `_dispatch_lock` 内依次调用 responders：返回 `None` 表示不负责，返回 `AskResponse` 即采纳；异常/非法返回 → `UNAVAILABLE`；`CancelledError` 先补写 `ask/decided`（`outcome="cancelled"`）再向上抛。
  3. 写审计 `ask/decided`（`request_id`、`outcome`、`option_id`、`is_custom`、`recommended_taken`（选中了推荐项）、耗时 `wait_ms`）。
- `terminal_ask_responder()`：CLI 行模式的终端应答者（真 TTY 才挂）：打印带编号选项，`click.prompt` 接受 `1–4` / `o`（自定义）/ `s`（跳过），Ctrl+C 走取消。非 TTY 不挂。
- 审计事件只进 `session.append_audit_event`（同 `approval/asked` / `approval/decided` 的配对约定），**不进模型 transcript**。

### 2.2 注入路径（`app/turns.py`）

- `run_agent_turn` / `run_agent_turn_unlocked` 新增关键字 `ask_responders: Sequence[AskResponder] | None = None`，与 `responders`（审批）平行透传，包括 `unlocked_runner` 透传参数；`cli.py` 既有签名不需改动。
- 装配规则：
  - `ask_responders is None`：仅当 `responders is None` 且 `stdin_interactive()` 为真，挂 `terminal_ask_responder()`；若调用方传了审批 `responders`（TUI/Web）但漏传 `ask_responders`，保持空链，**绝不回退终端提示**（避免污染全屏界面），工具返回 `UNAVAILABLE`。
  - `ask_responders` 非空：直接使用。
- 构造 `ask = AskService(session, responders=ask_chain)` 并传给 `Agent(..., ask_service=ask)`；`read_only_turn` 时也传（只读回合仍可能向用户提问）。

### 2.3 Agent 构造与子代理

- `Agent.__init__` 新增 `ask_service: AskService | None = None`；`None` 时视为不支持（`UNAVAILABLE`）。
- `Agent._run()` 起始：`self._ask.begin_turn()` 与计数清零；`finally`：`self._ask.end_turn()`（与 `self._approval.begin_turn()/end_turn()` 同位置）。
- 子代理（`loop.py` 内 `Agent(...)` 子构造点，约 `loop.py:1188` 附近）传 `ask_service=self._ask.child(child_session)`；同时 `_turn_tools(session)` 里 **`include_ask = session.depth == 0`**，子代理看不到 `ask_user`；运行期再兜底：`session.depth > 0` 返回 `错误：子代理不能向用户提问`。

### 2.4 工具集与执行分派（`agent/loop.py`）

- `_turn_tools(session)`：`include_ask = session.depth == 0`，`tools.append(ask_tool_schema())`；`cache_key` 元组加入 `include_ask`。**不加入** `DEFERRED_BUILTIN_TOOLS`（核心交互工具始终可见）。
- `_execute_tool_inner`：在进入审批逻辑与 `registry.execute` 之前分派：

  ```python
  if call.name == ASK_TOOL_NAME:
      return await self._run_ask_user_tool(call, session, meta=meta)
  ```

- `_run_ask_user_tool(call, session, meta)`：
  1. 子代理 / 计数超限 → 返回错误文本；
  2. `AskUserArgs.model_validate_json` → 失败返回 `INVALID_ARGS` 错误；
  3. 生成 `AskRequest`（`_ask.create_request(...)` 风格的新 id `ask_xxxxxxxx`）；
  4. `self._emit_status(StatusPhase.AWAITING_USER, "ask_user")`；结算器 `mark_ask_pending`；`meta` 计时开始；
  5. `await self._ask.request(request)`；
  6. 等待耗时记入 `meta.ask_wait_ms` 与 `self._active_turn.ask_wait_ms`（不进 `approval_wait_ms`，避免审批统计被污染）；`asks_asked += 1`；
  7. 按 §1.3 生成结果文本，填 `meta.status` / `meta.reason_code`。
- **并行与串行**：`ask_user` 不在 registry 里、`tool_call_may_have_side_effects` 找不到它时按“可能有副作用”处理（`settlement.py` 默认分支 `name not in _READ_ONLY_BUILTIN_TOOLS` 返回 `True`），天然归入非只读串行批次，不会和相邻只读工具并发。

### 2.5 状态、结算与遥测

- **状态阶段**：`status.py` 新增 `StatusPhase.AWAITING_USER = "awaiting_user"` 与 `StatusActivity.AWAITING_USER`：
  - 中文标签「等待回答」，活动图标 `❓`/`💬`（与审批的 `⏸` 区分），与审批一样暂停计时与动画（`status.py` 的 paused/phase 判定、`render.py` 的 `_sync_pause`、`tui/widgets.py:1367`、`web/transcript.py:384` 的 `waiting` 快照、`web/hub.py` 的 `ACTIVE_LABELS`/`activity_for_phase`、`web/static/js/chat.js` 的 `STATIC_GLYPHS`/`PHASE_KINDS` 全部补上）。
- **结算**：`settlement.py` 新增 `ToolCallState.ASK_PENDING = "ask_pending"` 与 `mark_ask_pending(index)`；`settle_cancelled()` 把未完成的 `ask_pending` 按 `aborted` 结算（与 `approval_pending` 相同），便于重启补尾与批次时间线区分“等回答”而非“等审批”。
- **遥测**：`ToolExecMeta.ask_wait_ms`（`telemetry.py:628` 一带）、`TurnStats.asks_asked` 与 `ask_wait_ms`（`telemetry.py:827/848` 一带）；`exec_ms = max(0, duration_ms - approval_wait_ms - ask_wait_ms - ...)`（`loop.py:3569/3576` 两处）；工具遥测 payload 增加 `ask_wait_ms`，回合 payload 增加 `asks_asked`/`ask_wait_ms`；`ReasonCode` 增加 `ASK_SKIPPED`、`ASK_CANCELLED`、`ASK_UNAVAILABLE`、`ASK_LIMIT`。

### 2.6 为什么不做超时

root 会话与审批一致：用户离开期间挂起，回到该会话（TUI 切回 / Web 打开）再弹窗；**不自动提交、不自动跳过**（Cursor 曾因超时丢答案出过事故）。子代理本期不暴露该工具，因此不存在“子代理挂死”。headless/无应答者立即走 `UNAVAILABLE`，让模型自行决断。

---

## 3. 界面设计

### 3.1 TUI：`AskScreen(ModalScreen[AskResponse])`

- 新屏放在 `tui/screens.py`（样式复用 `ApprovalScreen` 的圆角卡片布局）：
  - `border_title`：` 📨 需要你的选择 `（有 `header` 时显示 `header`）；
  - 顶部正文：`question`（自动换行）；
  - 中部：`OptionList`（复用 `ThemeScreen` 的 `OptionList` + `on_option_list_option_highlighted` 写法），每行：
    `1. <label>`；推荐项加 ` ✦ 推荐`（复用下一问建议的 `✦` 语言）；`description` 在列表下方一行 dim 文本里随高亮项切换显示（`N/M · <description>`）；
  - 底部：`Input`「其他回答（可选，输入后 Enter 提交）」+ 按钮 `提交 (Enter)`、`跳过 (Esc)`。
- 键盘：
  - `↑/↓` 移动高亮，`Enter` 提交当前高亮项；默认高亮 = 推荐项（无推荐则第一项）；
  - `1–4` 直接提交对应序号（与列表编号一致；光标在 `Input` 里时数字正常输入，不触发提交）；
  - `o` 聚焦自定义输入框，输入后 `Enter` → `AskResponse(CUSTOM, text)`；空文本不提交并保持弹窗；
  - `Esc` = 跳过（`SKIPPED`），不是中断回合；回合被中断（Ctrl+C / 停止）时由 `push_screen_wait` 取消路径自动关屏。
- 接入 `tui/app.py`：
  - `SessionView` 增加 `asks: list[_PendingAsk] = field(default_factory=list)`；忙态/空闲判断（`view.approvals` 出现的 `289 / 2528 / 2542 / 2576` 一带）一并检查 `view.asks`；`badge()` 增加 `("❓ 待回答", ...)`（优先级在审批之后、运行中之前）。
  - 新增 `_respond_ask(view, request)`：与 `_respond` 同构——当前会话且无模态屏时立即 `push_screen_wait(AskScreen(...))`，否则挂到 `view.asks` 并 `notify("后台会话「…」等待回答")`，切到该会话后弹出。
  - `_pump_approvals` 扩展为交互泵：没有模态屏时**审批优先**，其次 `_view.asks` 中第一个未完成的挂起提问；弹窗关闭后继续泵下一个。
  - 回合调用 `_run_agent_turn(..., ask_responders=[partial(self._respond_ask, view)])`。

### 3.2 Web：模态弹窗

- **服务端（`web/hub.py`）**：
  - `PendingAsk(request, payload, future)` 与 `View.asks: list[PendingAsk]`；`payload`：

    ```json
    { "id": "ask_3f9a1c2b4d5e", "header": "配置存储", "question": "...",
      "options": [ { "id": "o1", "label": "...", "description": "...", "recommended": true } ],
      "allowCustom": true, "allowSkip": true, "agent": "" }
    ```

  - `_respond_ask(view, request)`：与 `_respond` 同构——追加 `PendingAsk`，`_publish(view, {"type": "ask", "ask": payload})`；未被正在查看时 toast「会话「…」等待回答」；`finally` 移除并 `_publish(view, {"type": "ask.done", "id": request_id})`；future 被取消（回合中断）时同样清场。
  - RPC `ask.respond`（`op_ask__respond`）：`{session, ask, outcome: "answer"|"custom"|"skip", option?: "o2", text?: "..."}`；找不到/已完成 → `HubError("这条提问已经处理过了")`；`answer` 必须给出本次请求里存在的 option id；`custom` 文本去空白后非空且 ≤ 500 字符；`skip` 忽略其余字段。映射为 `AskResponse` 后 `future.set_result`。
  - `_snapshot` / `_unchanged_snapshot` / 磁盘快照透传：`"asks": [pending.payload for pending in view.asks]`；`live_payload()` 在 `approvals` 之后检查 `asks`：`{"state": "question", "phaseKind": "awaiting_user", "label": "待回答", "detail": header 或 question 摘要}`；`view.busy`、`_changed` 相关判定（`hub.py:301/628/2813` 一带）补 `or view.asks`；`badge()` 在审批之后返回 `{"kind": "question", "text": "待回答"}`。
  - 回合调用 `_run_agent_turn(..., ask_responders=[partial(self._respond_ask, view)])`。
- **前端（`dialogs.js` / `app.js` / `chat.js`）**：
  - 仿审批队列：`setAsks(session, list)` / `dropAsks(session)` / `addAsk(session, ask)` / `removeAsk(id)`，全局逐个弹出；`app.js` 的 `chatHooks.changed` 里 `setAsks(chat.session, snapshot.asks)`、切会话 `dropAsks(previous)`，`closed` 时 `dropAsks(chat.session)`，WebSocket 事件表增加 `ask` / `ask.done`；`chat.js` 快照缓存占位（`1298` 行）补 `asks: null`。
  - 弹窗（`modal`，`className: "ask"`）：
    - 标题：`需要你的选择`，副标题显示 `header`（若有）；
    - 正文：`question` 段落 + 选项列表（`role="radiogroup"`，每项 `button` 单选行：序号、`label`、`description`、推荐项加 `✦ 推荐` 徽标 `.ask-rec-badge`）；推荐项同时作为默认选中项，不重排模型给的顺序；
    - 「其他回答…」输入框（默认折叠成一行链接，点击或点「其他」展开；已输入的文本切换选项时**保留**，避免 Antigravity 修过的“切换清空 Other”问题）；
    - 底部：`跳过 (Esc)`、`提交 (Enter)`；提交前未选任何项时按钮禁用；
    - 键盘：`1–4` 选中对应项；`↑/↓` 移动；`Enter` 提交当前选中（自定义框聚焦时 Enter 提交自定义文本，要求非空）；`Esc` / 关闭 `X` = 跳过（与 Antigravity 的 Skip 一致，不中断回合）；沿用审批弹窗的 **400ms 防误触**（刚弹出时短暂忽略键盘）；
    - 关闭回调 `onclose(response)`：若 `dataset.done` 为真（服务端已撤下/回合被取消）不再上报；否则调用 `api.call("ask.respond", ...)` 并继续弹下一个；服务端广播 `ask.done` 由 `removeAsk` 关闭弹窗并标 `dataset.done`。
    - 多面板看同一会话：弹窗全局唯一（同一 `ask.id` 去重），与审批队列共用“当前页一个模态”原则；审批与提问同时存在时**审批先弹**。
- **文件**：`app.css` 增加 `.ask-modal`、`.ask-options`、`.ask-option`（选中态/推荐态）、`.ask-rec-badge`、`.ask-custom` 等样式，沿用现有 `--inset/--line/--primary` 变量与 0016 设计系统。

### 3.3 对话记录里的提问行（TUI + Web）

- 模型历史里就是普通的 assistant `tool_calls` + `tool` 结果消息，**不伪造用户消息**；审核/重放/导出自动完整。
- 展示层给 `ask_user` 做专用工具行（`chat.js` 的 `toolNode` / `tool-line` 与 TUI 的 `ToolResultBlock` 按 `call.name === "ask_user"` 分支）：
  - 折叠态摘要：`❓ <header 或 question 摘要>` + 结果摘要 `→ 已选择：<label>` / `→ 自定义：<text>` / `→ 已跳过` / `→ 不可用` / `→ 已取消`；
  - 展开态：完整问题 + 全部选项（标注推荐与最终选中项，未选项 dim）+ 回答文本；不展示原始 JSON 参数；
  - 行样式与普通工具行一致（可复制结果），流式/重放/子代理轨迹里同样生效。

### 3.4 会话列表与任务面板

- TUI 会话列表：`badge()` 在审批角标之后显示 `❓ 待回答`（样式同待审批色系）。
- Web 会话列表徽标：`{"kind": "question", "text": "待回答"}`；右侧任务/活动面板的实时状态用 `state: "question"` / `phaseKind: "awaiting_user"`；`chat.js` 顶栏状态点与聊天状态文案增加「等待回答」。

---

## 4. 推荐功能设计

- **来源**：与 Antigravity `/grill-me`、Claude Code、Codex 一致，由**主模型在生成选项时直接标注**（schema 的 `recommended: true`，至多一个）；相比文本前缀 `(Recommended)`，结构化字段不依赖解析文案，也便于本地化与样式；同时要求模型把推荐项放在第一位（与主流工具约定兼容）。本轮**不调用辅助模型**——选项本身是主模型基于完整上下文写的，再让一个看不到工具链的轻量模型排序收益低且增加延迟；后续如需可复用 `agent/suggest.py` 的辅助模型模式（`purpose="ask_recommend"`）做兜底，不影响本契约。
- **展示**：
  - Web：选项行内 `.ask-rec-badge` 显示 `✦ 推荐`（图标复用 `icon("sparkles")`），选项行加轻微高亮底；默认选中该行，`Enter` 可直接确认，但**不自动提交**（防误触，且 400ms 键盘保护）。
  - TUI：列表行尾 ` ✦ 推荐`，默认高亮该行；`1–4` 仍按列表序号（推荐项通常在 1）。
  - 对话记录提问行展开时同样标出推荐项，回答摘要里若是推荐项可显示 `（推荐）`。
- **无推荐时**：不显示徽标，默认高亮第一项；不伪造推荐。
- **数据闭环**：审计 `ask/decided` 记录 `recommended_taken: bool` 与 `outcome`，`ask/asked` 记录 `recommended_id`，后续可直接在审计/RSI 里统计推荐采纳率（与下一问建议的采纳思路一致）。

---

## 5. 取消、跳过与异常矩阵

| 场景 | 服务端行为 | 模型看到 | 界面 |
| --- | --- | --- | --- |
| 用户选中选项 | `AskResponse(ANSWERED, option_id)` | `用户选择了[推荐项]：label…` | 弹窗关闭，工具行显示答案 |
| 用户自定义回答 | `CUSTOM + text`（trim、≤500） | `用户选择了自定义回答：text` | 同上 |
| 用户跳过 / Esc / 关闭弹窗 | `SKIPPED` | 跳过提示文本，要求基于默认继续且勿重复提问 | 同上，标记已跳过 |
| 回合被中断/停止（TUI Ctrl+C、Web 停止、回合取消） | future 取消 / `CancelledError`；补审计 `cancelled`；移除 pending 并广播 `ask.done` | 由批次结算按 `aborted` 补尾（现有机制） | 弹窗自动关闭（`dataset.done`，不再上报） |
| 进程崩溃/重启 | 不持久化 pending；现有崩溃补尾把未完成工具调用结算为中断结果 | 下回合可见中断结果 | 重开会话不显示旧弹窗 |
| 无应答者 / headless / `--print` | `UNAVAILABLE`（不等待） | `错误：当前环境不支持交互式提问…自行决断` | 无弹窗 |
| 子代理调用 | 直接参数/权限错误（且子代理看不到 schema） | 错误：子代理不能向用户提问 | 无弹窗 |
| 同一回合第 4 次调用 | 不弹窗，直接错误 | 错误：本回合提问次数已达上限，请自行决定并说明假设 | 无弹窗 |
| 后台会话提问 | 挂起等待，不阻塞别的会话；会话列表标「待回答」，toast 提醒 | 等用户切过去回答 | 切到会话/刷新快照后弹出 |
| 回合内已有审批弹窗 | 审批与提问各自排队；审批优先弹出 | — | 先处理后弹提问 |

---

## 6. 详细改动清单

| 文件 | 改动 |
| --- | --- |
| `src/xsgent/agent/ask.py`（新） | `AskOutcome` / `AskOption` / `AskRequest` / `AskResponse` / `AskResponder` / `AskService`、`terminal_ask_responder()`、审计事件 `ask/asked` / `ask/decided` |
| `src/xsgent/agent/ask_tool.py`（新） | `ASK_TOOL_NAME = "ask_user"`、`AskOptionArgs` / `AskUserArgs`（3–4 选项、label/desc 限长、至多一个推荐）、`ask_tool_schema()`、结果文本格式化、`MAX_ASKS_PER_TURN` |
| `src/xsgent/agent/loop.py` | `Agent.__init__(ask_service=None)`；`_run` 开关 `begin_turn/end_turn` 与计数清零；`_turn_tools` 主会话追加 schema（cache key 加 `include_ask`）；`_execute_tool_inner` 在审批前分派 `ask_user`；`_run_ask_user_tool`（校验、状态、结算、等待计时、结果）；子代理构造传 `ask_service.child(...)` |
| `src/xsgent/agent/settlement.py` | `ToolCallState.ASK_PENDING`、`mark_ask_pending()`，`settle_cancelled` 把 `ask_pending` 结算为 `aborted` |
| `src/xsgent/agent/telemetry.py` | `ToolExecMeta.ask_wait_ms`、`TurnStats.asks_asked`/`ask_wait_ms`、payload 序列化；`ReasonCode.ASK_SKIPPED/ASK_CANCELLED/ASK_UNAVAILABLE/ASK_LIMIT` |
| `src/xsgent/status.py` | 新增 `StatusPhase.AWAITING_USER`、`StatusActivity.AWAITING_USER`、标签「等待回答」/图标/暂停映射/活动-阶段映射 |
| `src/xsgent/render.py` | CLI 暂停判定包含 `AWAITING_USER` |
| `src/xsgent/app/turns.py` | `run_agent_turn` / `run_agent_turn_unlocked` 新增 `ask_responders` 透传与终端 fallback 规则；构造 `AskService` 并传 `Agent` |
| `src/xsgent/tui/screens.py` | 新 `AskScreen`（OptionList + 描述区 + 自定义 Input + 按钮/快捷键） |
| `src/xsgent/tui/app.py` | `SessionView.asks`、`_PendingAsk`、`_respond_ask`、交互泵（审批优先后提问）、忙态/角标、`ask_responders` 调用 |
| `src/xsgent/tui/widgets.py` | 暂停判定包含 `AWAITING_USER`；`ToolResultBlock` 的 `ask_user` 专用摘要/详情 |
| `src/xsgent/web/hub.py` | `PendingAsk`、`View.asks`、快照/不变快照/磁盘快照透传 `asks`、`_respond_ask`、`op_ask__respond`、`live_payload`/`badge`/`busy`、状态文案与 `activity_for_phase` 映射、`ask_responders` 调用 |
| `src/xsgent/web/transcript.py` | `waiting` 快照包含 `AWAITING_USER` |
| `src/xsgent/web/static/js/dialogs.js` | 提问队列（`setAsks/dropAsks/addAsk/removeAsk`）+ `Ask` 模态（选项单选、推荐徽标、自定义输入、跳过、键盘、400ms 防误触） |
| `src/xsgent/web/static/js/app.js` | 导入与接线：快照 `asks`、切会话 drop、事件 `ask`/`ask.done` |
| `src/xsgent/web/static/js/chat.js` | `ask_user` 工具行专用渲染；`STATIC_GLYPHS`/`PHASE_KINDS` 增加等待回答；快照缓存补 `asks: null` |
| `src/xsgent/web/static/app.css` | `.ask-*` 弹窗、选项、推荐徽标、自定义输入、提问工具行样式 |
| `tests/test_ask_user.py`（新） | 见 §7 |
| `tests/test_tui.py` / `tests/test_web.py` / `tests/test_web_ui_upgrades.py` | 见 §7 |

---

## 7. 测试与验收

### 7.1 自动化

- `tests/test_ask_user.py`（新）：
  - 参数校验：2 个 / 5 个选项拒绝；0 / 2 个 `recommended: true` 拒绝；label/desc/question 超长拒绝；id 由宿主生成。
  - `AskService`：回合未打开 → `UNAVAILABLE` 且不写事件；responder 链返回 `None` 跳过继续、异常/非法返回 → `UNAVAILABLE`；审计 `ask/asked` 与 `ask/decided` 配对、包含 `recommended_taken`；取消时补 `cancelled` 审计。
  - Agent 回合（假 LLM + 假 responder）：阻塞后返回选项文本并继续产出最终回答；跳过文本；`UNAVAILABLE` 错误文本；子代理调用被拒且 schema 不含 `ask_user`；每回合上限 3 次；等待不计入 `exec_ms`（`ask_wait_ms` 生效）；`ASK_PENDING` 在取消批次中结算为 `aborted`。
- `tests/test_tui.py`：无头驱动弹出 `AskScreen`，断言题面/选项/推荐标记；`1` 快速提交；`↑↓+Enter`；自定义输入提交；Esc 跳过；回合中断关屏；后台会话 `asks` 角标；审批优先于提问。
- `tests/test_web.py`：快照含 `asks`；`ask.respond` 对选项/自定义/跳过/重复应答/非法 option 的处理；回合中断广播 `ask.done`；`live_payload` 的 `state/question` 与 `awaiting_user` 状态；后台会话挂起直到切过去。
- `tests/test_web_ui_upgrades.py`：静态/CSS 断言（`ask` 弹窗、推荐徽标、`asks` 事件接线）；Node 单测覆盖选项选中/自定义/跳过 payload 逻辑（若抽出纯函数）。
- 命令：`uv run pytest -q`、`uv run ruff check .`、`uv run pyright`；改动 JS 逐个 `node --check`。

### 7.2 手工验收

1. 在 Web/TUI 提问任务里模型调用 `ask_user`：弹窗出现，3–4 个选项与题面清晰；推荐项带 `✦ 推荐` 且默认高亮；不出现权限审批样式。
2. 单选后按 `Enter`/点击提交：弹窗关闭，对话里出现 `❓` 提问行显示问题与所选答案；模型在**同一回合**继续执行（无需用户再发消息）。
3. `1–4` 数字键、`↑/↓`、鼠标点击、`其他…` 自定义、`跳过`/`Esc` 均按 §5 矩阵生效；自定义文本切换选项不丢失；刚弹出 400ms 内按键不误触。
4. 回合运行中点停止：弹窗关闭，本回合结束；重开会话不再出现旧弹窗。
5. `--print`/非交互 CLI：无弹窗，模型收到不可用提示后自行继续；交互 CLI：终端出现编号选项并可选。
6. 后台会话弹出提问：会话列表显示「待回答」，切到该会话后弹窗；审批与提问同时挂起时先弹审批。
7. 子代理任务里模型尝试 `ask_user`：看不到工具；强行调用被拒且不影响回合。
8. 推荐采纳率：审计日志里 `ask/asked` + `ask/decided` 可配对查询，`recommended_taken` 正确。

---

## 8. 风险与回退

- **模型滥用提问**（频繁弹窗打断）：工具描述里写死“何时何地用”，并加每回合 3 次硬上限；后续若仍高频，可在设置里加 `ask_user` 开关或降低上限，不影响协议。
- **用户长时间不答**：root 无超时挂起（与审批一致），状态阶段暂停计时；后台会话以「待回答」角标与 toast 提醒，不会静默卡住无提示。
- **前端弹窗队列与审批交叉**：沿用审批既有队列模式与 400ms 防误触；先审批后提问；`ask.done` 事件负责服务端撤下时关闭弹窗，避免重复上报。
- **协议污染**：问题与回答仍是普通 tool call/result，不新增会话事件格式，回放/导出/压缩/审计链路零迁移；`AskService` 与审批解耦，避免审批策略（`approval=never`/记忆规则）误伤提问。
- **推荐字段缺失/多标**：多标直接参数错误让模型重试；缺失时不伪造推荐，默认高亮第一项。
- 各层改动独立：只做 Agent+CLI（TUI/Web 响应式退回 `UNAVAILABLE`）也能先上，界面随后补齐；可单独回退。

---

## 9. 实施顺序

1. **协议与内核**：`ask_tool.py` + `ask.py` + `AskService` 单测；`loop.py` 分派/校验/计数/结算/遥测；`turns.py` 注入与终端 fallback。
2. **TUI**：`AskScreen`、交互泵与角标、提问工具行。
3. **Web 服务端**：`PendingAsk`、快照/事件/RPC、状态与 `badge`。
4. **Web 前端**：弹窗与队列、接线、`chat.js` 提问行、样式。
5. **收尾**：审计统计字段、文档（`requirements.md` 记录一行需求）、全量测试与无头浏览器/CDP 手工验收。

---

## 10. 主要参考来源

- Antigravity（反重力）SDK 人机提问：<https://antigravity.google/docs/sdk/personas/>、工具表：<https://antigravity.google/docs/sdk/tools/>、API 类型：<https://antigravity.google/docs/sdk/reference/>
- Antigravity `/grill-me`（逐题访谈 + 推荐答案）：<https://antigravity.google/docs/commands/grill-me/>
- Antigravity changelog（question card 折叠/自动取消/子代理超时等）：<https://antigravity.google/docs/changelog/>
- Claude Code `AskUserQuestion`（1–4 题、2–4 选项、Other、超时设置）：<https://code.claude.com/docs/en/tools-reference#askuserquestion-tool-behavior>、<https://code.claude.com/docs/en/settings-reference#askuserquestiontimeout>
- Codex `request_user_input`（1–3 题、2–3 选项、`isOther`、未答二次确认）：<https://github.com/openai/codex/blob/main/codex-rs/protocol/src/request_user_input.rs>
- Cursor `AskQuestion` 与超时教训：<https://forum.cursor.com/t/asktool-timeout-causes-incorrect-behavior-and-leaves-the-chat-in-a-broken-state/163317>、<https://forum.cursor.com/t/confusing-question-answer-ui/167665>
