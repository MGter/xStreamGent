# 各类 Coding Agent 的任务状态指示（spinner / 阶段 / 计时器）调研

调研日期：2026-12-21

## 0. 范围与结论

本文调研主流命令行 coding agent 在**任务执行期间**如何在终端里告诉用户「现在在做什么、做了多久、是不是卡住了」：忙碌行（spinner + 文案 + 计时器 + token 数）、阶段状态（等待模型 / 思考 / 输出 / 调用工具 / 等待审批）、工具调用行状态、思考过程展示、耗时与用量，以及非 TTY / 跨终端状态信号的降级方式。

结论先写在前面：

1. **「有反馈」和「有进展」是两件事。** 领先的实现（Claude Code、Codex CLI）不停留在转圈：用**阶段文案 + 计时器 + 可选 token 计数**证明在动；超过阈值没有新 token 时用**缓慢变色**提示可能卡住；工具运行期间不算 stalled（等待对象是工具，不是模型）。
2. **状态是一个小状态机，不是一句 spinner 文案。** 典型阶段：`等待首 token → 思考 → 输出正文 → 调用工具 → 等待工具结果 → 下一轮`，另外有 `等待审批 / 提问`（阻塞在用户，不应当算 agent 在忙）、`压缩上下文`、`重试 / 限流等待`。
3. **计时器必须独立于工作线程。** Gemini CLI 的 Windows 冻结 bug 就是同步 PowerShell 解析阻塞了 Node 事件循环，导致 spinner 和计时器一起停摆；Claude Code 把时钟放进共享的动画时钟，并自动跳过阻塞工具活跃时段。计时器应该用单调时钟在渲染刷新时现算，不能靠业务代码每轮手动 `+= 1`。
4. **瞬态状态不写进会话历史。** DeepSeek Harness 明确把运行阶段定义为 TUI 从事件流现算的展示状态，不新增会话事件；Claude Code 只在结束时给一行 `Cogitated for Ns`。状态是展示层的事，持久化只存真正有长期价值的东西。
5. **终端能力差异决定了必须有无动画降级。** 非 TTY / `TERM=dumb` 下关闭动画（Aider 在 emacs comint 下直接不建 spinner）；Rich/Live 类库在非终端下不输出，也能保证管道与测试输出干净。
6. **审批与等待用户输入是独立状态，必须先停掉动画再弹提示。** 否则 spinner 的刷新会和 `input()` / `click.confirm` 抢光标，把提示行冲掉。
7. **跨终端信号（OSC 7501 Program Status Protocol、窗口标题、iTerm2 OSC 21337）是加分项。** Codex 0.163 与 Claude Code 2.1.295+ 已接入；对 tmux / 多 pane / 通知工具友好，但不是第一版必须。

## 1. 各家速览

| 产品 | 终端栈 | 忙碌行 / 状态形态 | 计时 | 实时用量 | 思考展示 | 工具行 | 等待用户 | 跨终端信号 |
|---|---|---|---|---|---|---|---|---|
| Claude Code | TypeScript + 自研 Ink | `✻ Pondering… (10m 27s · ↓ 5.5k tokens · esc to interrupt)`，60+ 动词随机 | 墙钟，扣暂停 | 30s 后出现，含 thinking，插值追赶真实值 | 默认不流式展示正文，只有 shimmer / thinking 占位 | `⏺` 圆点闪烁→绿/红，`⎿` 结果前缀，四态组件，可分组折叠 | `Waiting for API response`、重试倒计时、限流续跑提示 | OSC 7501、自定义 statusLine、窗口焦点暂停动画 |
| Codex CLI | Rust + ratatui | `• Working (Xm Ys • esc to interrupt)`，shimmer | 墙钟 | TPS 仍是 open feature request（#60401） | reasoning 粗体标题进状态栏，正文只进 transcript overlay | `• Called ReadFile(...) (0.3s)`、bullet 完成后变色；后台任务独立分区 | `Reconnecting... 2/5 (7m 20s)`、blocked 状态 | OSC 7501（0.163.0 预发布，锁存到用户交互）、status_line 配置 |
| Gemini CLI | Node + Ink | `⠴ <短语> (esc to cancel, 14s)`，短语来自 tips/witty 词库 | 墙钟，独立 UI 时钟 | 无 | 提取 thought 里第一个 `**粗体**` 作 subject 显示；`inlineThinkingMode` 默认关 | radio 风格确认列表，运行中静态 spinner | `WaitingForConfirmation` 用静态字符 | 窗口标题图标 `◇ ✋ ✦` |
| OpenCode | OpenTUI / SolidJS | footer 左侧 `[spinner] esc interrupt`，二次 Esc 进 `aborting…` | 工具 badge `· Xs` 每秒 tick，完成冻结 | 指标行含 `tok/s`、tokens、cache%、ctx 占用 | 可折叠 thinking 块，默认低噪音折叠 | Inline / Block 两种工具组件，子 agent 折叠汇总 | 同 footer 提示 | OSC 7501 实验特性（仅 done/error） |
| Aider | Python + prompt_toolkit / rich | 仅流式开始前的 `WaitingSpinner` | 无 | 回合后打印 sent/received/cost | 无 | 普通输出 | 输入阻塞 | 无（外部工具只能解析屏幕输出） |
| Cline CLI | Ink → OpenTUI | `▸` 步骤行，进度指示 | 未见明确文档 | 退出时 summary | `ReasoningBlock` 可展开折叠 | `▸ read / ▸ write / ▸ run` | 未见明确文档 | 未见明确文档 |
| DeepSeek Harness（参考） | TUI | 状态行：阶段标签 + `阶段耗时 · 总耗时`，如 `Thinking 4s · total 8s` | 每秒 `setInterval` 刷新，阶段事件立即刷新 | 无 | 四阶段：waiting / thinking / responding / executing | executing 阶段显示工具运行 | 同上，回合结束清定时器 | 无 |

## 2. 逐家要点

### 2.1 Claude Code

- 忙碌行在输入框上方，glyph 在 `· ✢ ✳ ✶ ✻ ✽` 间每 120ms 换帧，动词每回合随机；用户可通过 `spinnerVerbs` 自定义。
- 计时从回合开始按墙钟算，暂停时间扣除；`SHOW_TOKENS_AFTER_MS = 30_000`，30 秒后才显示输出 token 近似计数，并用视觉插值逐步追上真实值。
- stalled 检测：超过 3 秒无新 token 开始 2 秒淡入深红（`interpolateColor` 24bit 真彩插值，每帧吃掉 10% 差值），`hasActiveTools` 为真时不计 stalled。
- 思考开始时显示 `thinking` shimmer；结束时计算耗时并至少显示 2 秒 `thought for Ns` 类结果。extended thinking 正文默认不进主界面。
- 工具调用：`ToolUseLoader` 圆点未决灰、成功绿、失败红；结果带 `⎿` 前缀，分 Success / Error / Rejected / Canceled 四种组件；相同工具可折叠为 “Reading 5 files”。
- 等待类状态文案齐全：`Waiting for API response`（20 秒无数据）、`Retrying in Ns · attempt x/y`、`Compacting`、`Usage limit reached · limit resets 3:45pm`。
- 渲染优化：已结束消息标记为 static 交给 Ink `<Static>`，只有尾部 transient 消息随状态重绘；终端失焦时暂停动画与流式渲染。
- 自定义 statusLine 由 JSON 输入驱动（model、workspace、context 百分比、cost、total_duration_ms 等），300ms 去抖，可输出多行与 ANSI 色。
- OSC 7501：终端原生显示会话状态（working / waiting / done），v2.1.295+。

### 2.2 Codex CLI

- 忙碌行 `• Working (Xm Ys • esc to interrupt)`，带 shimmer；目前无实时 TPS（issue #60401 提议在 Working 后加 5s 滑动窗口的 tok/s）。
- 已知坑：流式渲染是 **newline-committed**，遇到不含换行的超长文本时 TUI 一直停在 `Working` 不吐字（issue #44956）；resume 历史里的旧 `InProgress` 状态会让 footer 永久停在 `Working`（issue #43952）。说明**状态恢复必须以当前活动回合为准，不能沿用历史记录**。
- reasoning delta 实时驱动状态栏标题：取 reasoning 中第一个 `**粗体**` 作标题，正文只进 `Ctrl+T` transcript overlay。
- 工具行带耗时如 `• Called ReadFile("src/main.rs") (0.3s)`，完成后 bullet 变绿，失败变红并显示 exit status；shell 命令用有上限的滚动缓冲渲染实时输出。
- `[tui] status_line` 内置字段可配置（context-used、used-tokens、run-state、task-progress、限流等）。
- OSC 7501 状态：`working` / `blocked`（带 `permission` / `question` / `auth`）/ `done` / `error`；`done`/`error` 锁存直到真实交互（点击/按键，鼠标移动不算）；中断和回放的旧回合归 idle。

### 2.3 Gemini CLI

- `⠴ <短语> (esc to cancel, Ns)`；短语来自 `ui.loadingPhrases`（tips / witty / all / off）与 `ui.customWittyPhrases`，`ui.showSpinner` 总开关。
- 思考事件 `ThoughtEvent`：从 thought 文本提取第一个 `**粗体**` 作 subject 显示在 LoadingIndicator，其余作 description；思考不进对话历史。`ui.inlineThinkingMode` 默认 off，`ui.showStatusInTitle` 可在窗口标题显示 thoughts；`ui.dynamicWindowTitle` 用 `◇ / ✋ / ✦` 表示 Ready / Action Required / Working。
- 已知优先级 bug #28340：`currentLoadingPhrase` 同时被装饰短语与重试状态复用，thought 的 `Thinking...` 压过重试提示，导致重试进度不可见。教训：**状态文案需要优先级，阻塞性/异常态压过普通装饰态**。
- 状态机 `StreamingState`: `Idle → Streaming → Cancelled`，由 `useGeminiStream` 驱动；事件分类 Content / ToolCallRequest / ToolCallConfirmation / Thought / Error / Finished。
- 计时器是独立于工作线程的 UI 时钟：Windows 上同步 PowerShell 解析（`spawnSync`）曾把 spinner 和计时器冻结 10–15 秒（#30249，v0.71.0 修复）。教训：**耗时显示必须由渲染时钟计算，不能被同步工作阻塞**。

### 2.4 OpenCode

- footer 左侧工作时显示 `[spinner] esc interrupt`；二次 Esc 进入 `aborting…` 直到 session idle 才清除。
- 指标行示例：`T12 S4 · 72.0 tok/s | 23.6k tokens · cache 63% | 8.4k/64k (13%)`，把 TPS、token、cache 命中、上下文占用放在一行。
- 工具与消息耗时：工具标题带 `· Xs` badge，运行时每秒 tick，结束冻结为总时长；Thinking 行完成后保留冻结总时长；数据来自 part 的 `time.start/time.end`。
- 默认低噪音折叠：连续 read/search/shell/thinking 折叠成 `+ 3 commands, 1 edit, 2 thoughts, 4 reads`，运行中显示 `Running command…` / `Thinking…`，verbosity 控制展开粒度。
- 社区 issue #65065 指出：仅有 spinner 不能说明当前阶段、在跑哪个工具 / 子 agent、为什么做、跑了多久，要求 indeterminate 指示器带阶段名与耗时。

### 2.5 Aider

- 只有 `WaitingSpinner`（`aider/waiting.py`），在 LLM 开始流式前转圈；基于 `sys.stdout.isatty()` 决定是否显示，`TERM=dumb` 下不创建。
- 用户评价它「不表示真实进度，只表示系统在跑」；无计时、无阶段、无工具状态。回合结束打印 `Tokens: ... Cost: ...`。
- 反证：缺少状态信号时，外部工具只能靠解析终端输出猜状态。

### 2.6 DeepSeek Harness（思路最接近「轻量实现」）

- 运行状态行在编辑器上方，显示阶段标签与两个时钟：`Thinking 4s · total 8s`（阶段耗时 + 本轮总耗时），并带 `Enter sends steering · Esc cancels` 提示。
- 四阶段：`waiting → "Waiting for the first token"`、`thinking → "Thinking"`、`responding → "Responding"`、`executing → "Executing tools"`；阶段由 TUI 从实时事件（step/start、reasoning delta、text delta、tool/call）**派生**，不写入会话事件。
- 一个 `RunningStatus` 控制器只在一轮运行时存在，1 秒 timer 刷新耗时，阶段事件立即刷新；任何 idle/dispose 都清掉定时器，避免定时器泄漏。

## 3. 提炼：共同设计与容易踩的坑

### 3.1 共同模式

- **忙碌行三段式**：[动画 glyph] + [阶段/动作词] + [(阶段耗时 · 总耗时 · 可选用量 · 中断提示)]。
- **阶段而非布尔**：至少区分「等模型」「思考」「输出正文」「跑工具」「等审批」。工具运行时把动作词换成工具名，用户才知道是在等模型还是在等工具。
- **等待用户 ≠ 工作中**：审批弹窗、提问、权限确认应当显示为 blocked / action required，并且暂停动画，不能和 prompt 抢屏幕。
- **两个时钟**：单步/阶段耗时重置较快，让人看到「当前这步多久」；本轮总耗时跨工具调用累加，让人知道整体跑了多久。
- **异常有专门文案**：重试倒计时、限流恢复时间、上下文压缩、自动续跑评估，都有明确标签而不是继续转圈。
- **降级彻底**：非 TTY、`TERM=dumb`、管道重定向时关闭动画，输出保持纯净。

### 3.2 容易踩的坑

1. 同步阻塞拖停动画与计时（Gemini #30249）→ 用独立渲染时钟/线程，不在业务循环里累加秒数。
2. 状态文案没有优先级，装饰文案压住重试/报错（Gemini #28340）→ 异常态、等待态高于普通阶段。
3. 历史回合的 `InProgress` 被当成当前活动状态（Codex #43952、#60325）→ 恢复会话时状态一律从 idle 开始，只跟当前活动回合。
4. 流式渲染按行提交导致长时间无输出时看起来卡死（Codex #44956）→ 即使正文没吐字，状态行也必须持续刷新。
5. Live / spinner 与 `print` / `input()` 抢光标 → 打印永久内容时由 Live 让位（Rich 会把 print 放到 Live 上方），弹审批前先停止 Live。
6. 写入频率过高导致终端闪烁 → 10Hz 左右刷新足够；只重绘最后一行，不重绘历史。
7. Unicode glyph 在不支持 UTF-8 的 Windows 控制台乱码 → 检测编码退化到 ASCII `|/-\`。
8. 会话结束、异常、Ctrl-C 后定时器/动画没停 → `finally` 里统一收尾。

## 4. 对 xsgent 的直接启示

- xsgent 目前**完全没有**这些状态：`render.py` 只在收到文本增量、工具调用、工具结果、用量时打印静态块；`llm.py` 只产出 `TextDelta` / `TurnComplete`；`loop.py` 没有阶段/时间事件。
- 最合适的首版是 DeepSeek Harness 那种**轻量派生状态**：`Agent` 发少量阶段事件，`StatusTracker` 记单调时间，渲染层用 Rich `Live`（`transient=True`）画一行忙碌行；不写会话 JSONL，不影响现有管道与测试输出。
- TUI（[设计稿 0002](../designs/0002-tui.md)）可以在同一份状态之上做状态栏，不必重写核心。
- OSC 7501 / 窗口标题 / 自定义 statusLine 留作后续增强，不进入首版。

## 5. 参考来源

- Claude Code Interactive mode：https://code.claude.com/docs/en/interactive-mode
- Claude Code Statusline：https://code.claude.com/docs/en/statusline
- Claude Code Spinner 动画拆解：https://aideep-pi.vercel.app/post/2026-04-20-ux-spinner-animation
- Claude Code 终端界面细节：https://blog.gitcode.com/a5b55b00d9293cfe3ff375fe5ab94f5f.html
- Codex issue #44956（无换行流卡 Working）：https://github.com/openai/codex/issues/44956
- Codex issue #43952（resume 残留 Working）：https://upd.dev/openai/codex/issues/43952
- Codex issue #60401（TPS 提案）：https://upd.dev/openai/codex/issues/60401
- Codex OSC 7501 报道：https://the-codex-changelog-sbicay.jellypod.com/episodes/c1e351ee-2c1d-4869-ba43-7673aa3b24b0
- Gemini CLI issue #30249（spinner 冻结）：https://github.com/google-gemini/gemini-cli/issues/30249
- Gemini CLI issue #28340（状态优先级）：https://github.com/google-gemini/gemini-cli/issues/28340
- Gemini CLI settings：https://gemini.openml.io/cli/settings
- OpenCode issue #65065（长任务状态诉求）：https://github.com/anomalyco/opencode/issues/65065
- OpenCode PR #50892（工具耗时 badge）：https://github.com/anomalyco/opencode/pull/50892
- Aider WaitingSpinner：https://gitmemories.com/tninja/aider.el/issues/92
- DeepSeek Harness 状态行设计记录：https://www.dsh-remote.com/notes/archived/feature/2026-07-21-tui-verbose-status-line
