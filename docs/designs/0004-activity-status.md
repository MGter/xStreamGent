# 0004 任务活动状态显示（忙碌行 / 阶段 / 计时器）

日期：2026-12-21
状态：P1 已实现（2026-12-21，分支 `feat/status`，独立 worktree `D:/Project/xStreamGent-status`；验证见第 9 节）。

## 1. 目标与边界

给 xsgent 的行模式终端加一层**任务活动状态**：从用户提交问题到回合结束，终端底部持续显示当前阶段（思考中、生成中、调用工具、压缩上下文、评估目标）、阶段耗时与本轮主动耗时，让用户随时知道 agent 是在等模型、在输出、在跑工具，还是卡住了。

调研见 [docs/research/activity-status.md](../research/activity-status.md)。

**做（P1）：**

- 单行瞬态忙碌行：spinner + 阶段文案 + 阶段耗时 + 本轮耗时 + `Ctrl-C 取消`。
- 阶段状态机：`思考中 → 生成中 → 调用工具 <工具名> → 思考中 …`，另覆盖自动压缩、手动 `/compact`（`压缩上下文`）与 `/goal` 评估（`评估目标`）。
- 审批等待期间暂停状态行并暂停计时，审批等待不计入耗时；状态行让位给 `click.confirm` 提示。
- 正常完成时在 `finish()` 打印独立暗色耗时脚注 `  · 耗时  4.2s`（仅启用状态行的 TTY）；取消提示带耗时（`已取消本轮（耗时 12.3s）。`）；报错不附耗时。
- `chat` / `run` / `resume` 在 TTY 下默认开启；非 TTY、`TERM=dumb`、`--no-status` 或 `XSGENT_STATUS=off` 关闭，输出与现有测试逐字节一致。
- 状态只活在内存里，不写会话 JSONL。

**不做（首版）：**

- 不把思考 / reasoning 正文流式打印出来；P1 不解析 `reasoning_content` / `reasoning` 字段（接口多数不返回，且首版没有消费方）。
- 不做实时 token / TPS 精确计数或近似估算（服务端只在流末尾给 usage）。
- 不显示"第 N 轮"（每次模型请求都 +1 会造成噪音；`/goal` 续跑已有通知轮次）；不区分"等待首 token"与"思考中"。
- 不做长时间无新 token 的卡顿变色提示。
- 不做 OSC 7501、窗口标题、自定义 statusLine 等跨终端协议。
- TUI（[设计稿 0002](0002-tui.md)）不接入状态事件，只实现同名空方法保持接口兼容；TUI 状态栏留作后续。
- 不做多行状态面板、任务清单、后台任务分区。

## 2. 现状与缺口（代码事实）

| 位置 | 原状态 | 缺口 |
|---|---|---|
| `render.py:TerminalRenderer` | 只有 `user/text/tool_call/tool_result/usage/notice/warning/error/info/finish`，全是永久块 | 没有瞬态状态行、没有阶段概念、没有耗时 |
| `llm.py:stream_turn` | 事件只有 `TextDelta`、`TurnComplete` | 等待首 token 与工具参数拼装期间无事件；P1 不扩展 llm 层 |
| `loop.py:Agent` | 回调只有 `on_text/on_tool_call/on_tool_result/on_usage/on_notice` | 没有阶段事件与时间戳；等待首 token、工具执行、审批等待期间终端无任何反馈 |
| `cli.py:_run_agent_turn` | 创建 `Agent` 并 `asyncio.run(agent.run(...))`，`finally` 调 `printer.finish()` | 没有状态行的启动 / 停止点；审批 `click.confirm` 在后台线程直接写 stdout |
| `cli.py:_compact_session_turn` | 只在结束时打印结果 | 压缩大上下文期间静默 |
| `session.py` | `usage` 事件只有 token 数 | 不需要记录耗时（首版明确不写盘） |

## 3. 状态模型

新增独立模块 `src/xsgent/status.py`，只依赖标准库，**不依赖 agent / render / llm**；行模式渲染器、未来的 TUI 状态栏可复用同一份快照。

### 3.1 阶段枚举与文案

```python
class StatusPhase(StrEnum):
    IDLE = "idle"
    THINKING = "thinking"                 # 「思考中」：请求已发出，尚未输出可见正文
    RESPONDING = "responding"             # 「生成中」：正文文本增量到达
    TOOL_RUNNING = "tool_running"         # 「调用工具 <工具名>」：工具执行中
    AWAITING_APPROVAL = "awaiting_approval"  # 「等待审批 <工具名>」：暂停计时与动画
    COMPACTING = "compacting"             # 「压缩上下文」：自动或手动压缩
    EVALUATING = "evaluating"             # 「评估目标」：/goal 评估器调用
```

- 统一叫「思考中」：OpenAI 兼容接口多数不返回 reasoning 内容，无法区分网络等待首 token 与模型推理；这也与 Claude Code 的默认体验一致。
- 工具阶段与审批阶段的标签后附工具名（`phase_label()`）；其余阶段只用固定文案。
- 阶段是展示派生状态，不引入会话层状态，不写 JSONL。

### 3.2 快照与追踪器（`status.py`）

```python
@dataclass(frozen=True)
class StatusSnapshot:
    phase: StatusPhase = StatusPhase.IDLE
    detail: str = ""
    turn_elapsed: float = 0.0    # 本轮主动耗时（排除审批等待）
    phase_elapsed: float = 0.0   # 当前阶段耗时（排除审批等待）
    active: bool = False

class StatusTracker:
    def __init__(self, now: Callable[[], float] = time.monotonic) -> None: ...
    def begin_turn(self) -> None: ...            # 重置计时，进入 THINKING
    def enter(self, phase: StatusPhase, detail: str = "") -> None: ...
    def finish(self) -> float: ...               # 冻结最终耗时并回到 IDLE；之后 event 忽略
    def snapshot(self, now: float | None = None) -> StatusSnapshot: ...
```

规则：

- **耗时用单调时钟在读取快照时现算**，不靠业务代码累加秒数；渲染线程可安全读冻结快照（写入整体替换引用）。
- `phase_elapsed` 在阶段切换时重置；同一阶段换 detail 不重置；但 `TOOL_RUNNING` 换工具名时重置（新工具重新计时）。
- **审批等待**：`enter(AWAITING_APPROVAL, name)` 设置暂停起点；期间墙钟被排除在 `turn_elapsed` 与 `phase_elapsed` 外；任何非审批阶段 `enter` 自动累加暂停总时长并恢复计时。`finish()` 时若仍在暂停也会冻结排除后的耗时。
- `finish()` 后 `enter()` 全部忽略；`snapshot()` 返回 `IDLE` 且 `turn_elapsed` 保留最终值，供结束脚注使用。
- 时钟可注入（测试用假时钟），不 sleep。

### 3.3 事件产生点（`loop.py`）

`Agent` 新增 `on_status: OnStatus = _ignore_status`，签名 `Callable[[StatusPhase, str], None]`；`_emit_status` 对相邻重复的 `(phase, detail)` 去重，并重置于每次 `run()` 开始。回调在事件循环线程同步执行，只改内存状态，不做 I/O。

| 触发点 | 发出事件 |
|---|---|
| `_run_round` 开始 | `THINKING, ""` |
| 需要自动压缩、调用 `compact_session` 前 | `COMPACTING, ""` |
| 压缩结束/失败、进入 `_collect_turn` 前 | `THINKING, ""` |
| `_collect_turn` 本轮首个 `TextDelta` | `RESPONDING, ""`（先于 `on_text`） |
| `_execute_tool` 开始 | `TOOL_RUNNING, call.name` |
| 升权审批 `approval.request` 前 | `AWAITING_APPROVAL, call.name` |
| 审批通过后、继续执行工具前 | `TOOL_RUNNING, call.name`（审批拒绝/取消则等待结果后的 `THINKING` 恢复） |
| 一个回合的工具批次全部执行完 | `THINKING, ""` |
| `/goal` 调用 `evaluate_goal` 前 | `EVALUATING, ""` |

`llm.py` P1 不改；不解析 reasoning 字段。

**与一次性子代理的兼容（合并 master `3a3dae0` 后）**：子代理 `child_agent` 的内部阶段不直接覆盖父级状态行。`_run_subagent` 传入包装回调 `child_status`：只有 `AWAITING_APPROVAL` 原样冒泡到父级（暂停父级状态行并排除审批等待耗时），其余子代理阶段统一映射回父级的 `TOOL_RUNNING, "subagent"`（与父级去重后等价于保持「调用工具 subagent」）。子代理并发执行时父级仍只显示一条工具状态。

`cli.py:_run_agent_turn` 把 `on_status` 接到 `printer.status`。手动 `/compact` 不使用 `Agent`，在 `cli.py:_compact_session_turn` 中直接 `renderer.start_status()` → `renderer.status(StatusPhase.COMPACTING)` → 结束时 `renderer.stop_status(...)`。

### 3.4 计时口径（已确认）

- **本轮总耗时**：从 `begin_turn()` 起的主动耗时；跨工具调用、跨 `/goal` 自动续跑的多轮连续累加，代表一次用户任务的完整执行。
- **阶段耗时**：当前阶段开始到现在的主动耗时；工具切换重新计。
- **审批等待**：不计入总耗时与阶段耗时（审批弹窗显示期间状态行已暂停；恢复后不跳秒）。工具耗时因此也不含审批时间。
- **精度**：运行中（实时状态行）用整数秒 `3s`；结束汇总 `<60s` 保留一位小数 `4.2s`，`>=60s` 用 `1m05s`，`>=1h` 用 `1h02m`（`format_elapsed(seconds, precise=...)`）。

### 3.5 纯文本格式化（`status.py`）

```python
def format_elapsed(seconds: float, *, precise: bool = False) -> str: ...
def phase_label(phase: StatusPhase, detail: str = "") -> str: ...
def spinner_glyph(frame: int, *, unicode: bool = True) -> str: ...
def format_status_line(snapshot, *, frame=0, unicode=True, width=None) -> str: ...
```

状态行固定格式（单空格分隔、`·` 分隔信息段）：

```text
⠋ 思考中 3s · 本轮 8s · Ctrl-C 取消
⠼ 调用工具 run_command 2s · 本轮 12s · Ctrl-C 取消
⠇ 生成中 1s · 本轮 20s · Ctrl-C 取消
⠋ 压缩上下文 5s · 本轮 40s · Ctrl-C 取消
⠋ 评估目标 3s · 本轮 50s · Ctrl-C 取消
```

- spinner 帧：Unicode braille（`⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏`）；终端编码无法表示时退化为 ASCII `|/-\`（10Hz 刷新按帧号取模）。
- 不显示"第 N 轮"（Q7 已否决）；首版不显示 token 估算。
- `width` 参数按字符数近似截断（超宽加 `…`）；真实渲染交给 Rich 的 `Text(no_wrap=True, overflow="ellipsis")` 按显示宽度裁剪。
- 非活动快照返回空串。

## 4. 渲染层

### 4.1 `render.py` 新增

- `StatusLine`：实现 `__rich__`。每次刷新用 `time.monotonic()` 取快照、`int(now*10)` 取 spinner 帧，读取 `format_status_line` 纯文本；前缀 spinner + 阶段词 `bold cyan`，其余耗时与提示 `dim`，整行不换行、超宽省略。
- `StatusDisplay` Protocol：`start() / pause() / resume() / stop()`。
- `TerminalStatusDisplay`：包装 Rich `Live(StatusLine(...), console=console, transient=True, refresh_per_second=10, auto_refresh=True)`。`start` 仅在启用且 `console.is_terminal` 时创建并 `start(refresh=True)`；`pause` 停止 Live（`transient=True` 会清除临时行）；`resume` 重建 Live；`stop` 停止并清除。Live 刷新线程与 asyncio 事件循环分离，状态行不会因事件循环短暂阻塞而停摆。
- 已有 `console.print` / `Markdown` 打印通过 Rich 的 render hook 显示在 Live 上方，正文、工具调用行、工具结果与用量脚注的排版逻辑不改。

### 4.2 `TerminalRenderer` 接口

```python
def __init__(self, console, *, ..., status_enabled: bool | None = None,
             status_display: StatusDisplay | None = None,
             status_tracker: StatusTracker | None = None) -> None: ...
def start_status(self) -> None: ...
def status(self, phase: StatusPhase, detail: str = "") -> None: ...
def stop_status(self, *, completed: bool = True, show_elapsed: bool = True) -> None: ...
def finish(self, *, completed: bool = True) -> None: ...
def cancel_message(self, *, include_round: bool = True) -> str: ...
```

- `start_status()`：清空 `_last_elapsed`，`_tracker.begin_turn()`，`display.start()`。
- `status(phase, detail)`：`_tracker.enter(...)`；进入 `AWAITING_APPROVAL` 时只调用一次 `display.pause()`，离开审批后调用一次 `display.resume()`。未开始或已结束忽略。
- `stop_status(completed, show_elapsed)`：`_tracker.finish()` 取最终耗时并保存到 `_last_elapsed`，`display.stop()`；仅当 `show_elapsed and completed and self._status_enabled` 时打印 `  · 耗时  <precise>`（复用 `_write`，暗色）。
- `finish(completed=True)`：flush Markdown、补行尾、`stop_status(completed, show_elapsed=True)`、再 `_blank_line()`。正常结束（`completed=True`）在 TTY 打印耗时行；错误/取消（`completed=False`）不打印，仅保留 `_last_elapsed` 供取消提示复用。
- `cancel_message(...)`：启用状态行且本轮有耗时时返回 `已取消本轮（耗时 12.3s）。` / `已取消（耗时 12.3s）。`，否则保持原样 `已取消本轮。` / `已取消。`。
- `ChatRenderer` Protocol（行模式与 TUI 共用）新增 `start_status / status / stop_status`，`finish` 改为关键字参数 `completed: bool = True`；`TuiRenderer` 实现同名空方法，`finish` 忽略 `completed`。
- 非 TTY 默认 `status_enabled=False`：`TerminalStatusDisplay` 不创建 Live，`stop_status` 不打印耗时，`finish` 输出与之前逐字节一致；现有 `test_render.py` 断言无需修改。

### 4.3 审批与输入冲突

- `_execute_tool` 在 `await approval.request(request)` 前发 `AWAITING_APPROVAL`；`TerminalRenderer.status` 立即同步 `display.pause()`（`Live.stop()` 清掉状态行并恢复光标显示）。
- `terminal_responder` 用后台线程 `click.confirm` 写 stdout、读 stdin，此时终端上没有 Live，提示与 y/n 输入不被干扰。
- 审批通过发 `TOOL_RUNNING` 触发 `resume()`（重建 Live）；拒绝/取消/不可用时等待结果行打印完、工具批次结束后的 `THINKING` 触发 `resume()`；暂停期间耗时被排除。

### 4.4 结束汇总与取消

- 正常完成：`finish()` 在正文/工具/用量之后打印独立暗色行 `  · 耗时  4.2s`，再留一个空行。
- 手动 `/compact`：`stop_status(completed=True)` 在压缩结果信息之后打印同一格式耗时行；失败或无历史可压不打印。
- 取消（chat Ctrl-C）：`finish(completed=False)` 收掉状态行并记录耗时、不打印耗时行；聊天循环随后调 `renderer.cancel_message()` 输出 `已取消本轮（耗时 12.3s）。`。`run` 模式输出 `已取消（耗时 12.3s）。`。非 TTY / `--no-status` 下保持 `已取消本轮。` / `已取消。`。
- 错误（LLMError / AgentError / 工具异常）：`finish(completed=False)` 收掉状态行，不附耗时，随后照常打印错误块。
- `finish()` 已由 `_run_agent_turn` 的 `finally` 统一调用（`completed` 标记是否成功返回），异常/取消路径同样清理 Live 与定时器。

### 4.5 开关与降级

- `default_status_enabled(console)`：`console.is_terminal` 为真、`TERM` 不是 `dumb` / `unknown`、`XSGENT_STATUS` 不是 `off/0/false/no`（`TERM=dumb`/`unknown` 由 Rich `is_dumb_terminal` 与显式检查共同兜底）。
- CLI 公共选项新增 `--no-status`（`chat` / `run` / `resume` / `tui` 均接受；TUI 忽略该开关，它有独立状态栏）：`_status_enabled(console, no_status)` 在 `no_status` 时返回 False，否则走 `default_status_enabled`。
- 不读 `config.toml`；不增加配置字段。
- 输出重定向、管道、CI 中 `console.is_terminal=False`：不创建 Live、不打印耗时脚注、`cancel_message` 不带耗时。
- spinner 编码探测：`console.file.encoding` / `sys.stdout.encoding` 无法编码 `⠋`（如 cp936 等）时使用 ASCII 帧；阶段文案仍是中文（应用本身已是中文输出）。

## 5. 代码改动清单（P1 已完成）

| 文件 | 改动 |
|---|---|
| `src/xsgent/status.py`（新） | `StatusPhase`、`StatusSnapshot`、`StatusTracker`、`phase_label`、`spinner_glyph`、`format_elapsed`、`format_status_line` |
| `src/xsgent/agent/loop.py` | `OnStatus` 回调、`_emit_status` 去重；`_run_round` / `_collect_turn` / `_execute_tool` / `run` 的阶段与审批等待埋点；子代理 `child_status` 仅向父级透传 `AWAITING_APPROVAL`；不影响现有回调顺序与返回值 |
| `src/xsgent/render.py` | `default_status_enabled`、`_supports_unicode_spinner`、`StatusDisplay`、`StatusLine`、`TerminalStatusDisplay`；`ChatRenderer` 协议扩展；`TerminalRenderer` 的 `start_status/status/stop_status/cancel_message` 与 `finish(completed=...)` |
| `src/xsgent/cli.py` | `_run_agent_turn` 接 `on_status` 与 `start_status`/`finish(completed=...)`；`_compact_session_turn` 复用状态行；`--no-status` 选项；取消文案带耗时；`run`/`chat`/`resume` 传入 `status_enabled` |
| `src/xsgent/tui/renderer.py` | `start_status` / `status` / `stop_status` 空实现，`finish(completed=...)` 兼容 |
| `tests/test_status.py`（新） | 阶段迁移与计时、审批暂停排除、耗时格式、文案、单行格式化与截断 |
| `tests/test_agent.py` | 状态事件顺序（思考 → 工具 → 思考 → 生成）与审批等待事件 |
| `tests/test_render.py` | 审批暂停/恢复顺序、完成/取消/出错耗时脚注、手动压缩 stop_status、`StatusLine`、默认开关、`TerminalStatusDisplay` 启停与假终端 Live 输出 |
| `tests/test_cli.py` | `--no-status` 与耗时脚注开关的端到端测试 |
| `tests/test_subagent.py` | 合并后补充：子代理审批冒泡发出父级 `AWAITING_APPROVAL`，其余内部阶段不覆盖父级 `调用工具 subagent` |

**未改动**：`src/xsgent/llm.py`（P1 不解析 reasoning）、`session.py`（不落盘耗时）、`approval.py`（审批语义不变）、`prompt.py`、`tools.py`、`config.py`。

## 6. 测试策略

- 纯函数与状态机优先：`tests/test_status.py` 用假时钟断言阶段迁移、审批暂停排除耗时、最终冻结、耗时格式（`59.96s` 舍入到 `1m00s` 等）、阶段标签与单行文本/截断。
- 事件序列：`tests/test_agent.py` 用既有 `ScriptedLLM` 断言回调顺序，包括升权审批路径；不依赖真实网络与时间。
- 渲染与生命周期：`tests/test_render.py` 用假 `StatusDisplay` + 假 `StatusTracker` 断言 `start/pause/resume/stop` 顺序和耗时脚注；默认非终端渲染器的输出保持为空。
- 真实 Live 冒烟：`TerminalStatusDisplay` 在字符流 + 假 TTY 环境下启停，`console.print` 的正文位于状态行上方且状态词出现在输出中；关闭时零字节输出。
- CLI 端到端：`tests/test_cli.py` 通过替换 `_status_enabled` 验证开启时输出 `  · 耗时  ` 行、`--no-status` 时不输出；现有非 TTY 测试全部保持逐字节断言。
- 手动验收（需真实终端）：`xsgent chat` 跑带长命令与一次升权审批的问题，观察各阶段切换、审批提示正常且状态行消失/恢复、Ctrl-C 取消信息、`xsgent run ... | cat` 无状态字符与 ANSI 残留。

## 7. 里程碑

- **P0 状态内核（已完成）**：`status.py` + 格式化纯函数 + 单测。
- **P1 行模式接入（已完成）**：`loop.py` 埋点、`render.py` 状态行与耗时、审批暂停、手动 `/compact` 状态、`cli.py` 接入与 `--no-status`、TUI 接口兼容、测试与文档。
- **P2 打磨（可选，未做）**：
  - 近似 token 计数（`≈1.2k`，回合 5s 后显示并插值逼近）；
  - 长时间无新 token 的卡顿变色提示（工具运行时不计）；
  - 工具参数流式阶段显示「准备调用 <工具>」（需 `llm.py` 增加工具增量事件）；
  - 显式开关展示 reasoning 正文（暗色流式，默认关）；
  - OSC 7501 / 窗口标题 / OSC 9;4 进度条；
  - TUI 状态栏消费 `StatusTracker` 与阶段事件。

## 8. 已确认决策（grill 结论）

| # | 决策 | 结论 |
|---|---|---|
| Q1 | 路线 | 共用 `status.py` 内核，先完成行模式；TUI 后续直接复用 |
| Q2 | 默认范围与开关 | `chat`/`run`/`resume` TTY 默认开；`--no-status` 与 `XSGENT_STATUS=off`；不改 `config.toml` |
| Q3 | 思考语义与 reasoning | 统一「思考中」；P1 不解析 reasoning 字段，删掉原计划的 `ReasoningDelta`，挪到 P2 |
| Q4 | 总耗时口径 | 主动耗时：审批等待暂停并排除；goal 续跑连续累加；阶段/工具单独计时，换工具重置 |
| Q5 | 耗时持久化与结束展示 | 不写 JSONL；完成时在终端打印独立暗色行 `  · 耗时  4.2s` |
| Q6 | 审批等待 | 暂停并清除状态行，让 `click.confirm` 提示承担；结束后恢复 |
| Q7 | 状态行字段与轮次 | `spinner + 阶段词(工具名) + 阶段耗时 + 本轮耗时 + Ctrl-C 取消`；不显示轮次 |
| Q8 | P1/P2 切分 | P1 只做内核、基础忙碌行、审批暂停、结束耗时；卡顿提示/token 估算/OSC/reasoning/工具参数阶段/TUI 全留 P2 |
| Q9 | 压缩与目标评估 | 自动压缩、目标评估、手动 `/compact` 都显示对应阶段；手动压缩临时起一行 |
| Q10 | 非 TTY 耗时行 | 耗时脚注与状态显示共用开关：仅 TTY 且未关闭时打印，非 TTY/管道/`--no-status` 不打印 |
| Q11 | 取消与报错收尾 | 取消清状态行并显示 `已取消本轮（耗时 12.3s）。`；报错清状态行，不附耗时 |
| Q12 | 耗时精度 | 运行中整数秒；结束 `<60s` 一位小数、`>=60s` `1m05s`、`>=1h` `1h02m` |
| Q13 | 落地方式 | 更新设计稿与台账后在独立 worktree 分支 `feat/status` 实现 P1；不自动 push/merge |

## 9. 实现记录与验证（2026-12-21，`feat/status`）

- 分支：`feat/status`（worktree `D:/Project/xStreamGent-status`）；首个提交 `510831c` 基于 `795c423`，随后合并 master `3a3dae0`（一次性子代理 S0）与最新 master（支持子代理模型选择与会话级 `/model`），并解决 `loop.py` / `cli.py` / `requirements.md` 冲突；未合并到 master。
- 实现范围：P1 全部内容（第 5 节文件清单）；`llm.py` 无改动，`session.py` 格式无变化。
- 自动化验证（Windows）：
  - `.venv/Scripts/python -m pytest -q`：**299 passed, 8 skipped**（合并最新 master 后基线 284 项 + 本功能新增 15 项：`test_status.py` 5 项、`test_agent.py` 2 项、`test_render.py` 7 项、`test_cli.py` 1 项；`test_subagent.py` 增加审批状态断言）。
  - `.venv/Scripts/python -m ruff check src tests`：所有检查通过。
  - `.venv/Scripts/python -m pyright --pythonpath .venv/Scripts/python.exe`：0 errors, 0 warnings。
- 待人工验收：真实 TTY 下的视觉节奏（Windows Terminal / Git Bash）、升权审批提示与状态行交替、`Ctrl-C` 取消、长输出滚动时 Live 重绘是否舒适；这些无法在无头测试中完全覆盖。
