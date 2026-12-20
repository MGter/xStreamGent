# 各类 Coding Agent 的 /goal（长任务目标）机制调研

调研日期：2026-12-21

## 0. 范围

这里的 “goal” 指 2026 年多个 coding agent 推出的**长任务目标机制**：用户给出一个可判定的完成条件，harness 在每轮结束后判断是否达成，未达成则自动开下一轮，直到达成、判定不可能、预算耗尽或用户清除。

它和 **todo / plan 清单**（Claude Code TodoWrite、Codex `update_plan`、OpenCode `todowrite`、Cline Focus Chain、Manus `todo.md`）不是一回事：清单是模型给自己看的执行辅助，goal 是 **harness 控制的停止/续跑条件**。两者经常配合，但只有前者不算 goal。本文最后一节单独说明清单与 goal 的关系。

## 1. 各家速览

| 产品 | 形态 | 完成判定者 | 上限 / 预算 | 状态与存储 |
|---|---|---|---|---|
| Claude Code | `/goal <condition>`，会话级 | 独立的快模型（默认 Haiku）只读对话记录，返回 Met / Not yet met / Impossible | 条件里写 “or stop after 20 turns”；无独立预算字段 | 会话内；`--resume`/`--continue` 恢复，轮数/计时重置 |
| OpenAI Codex | `/goal <objective>` + `pause/resume/clear/edit`；app/IDE/CLI | 执行模型自审（prompt 里的 completion audit），运行时只做失败/空转计数 | `token_budget` 可选；连续失败 3 轮、连续空转 3 轮、任何轮次错误 → blocked | SQLite `thread_goals` 表，每线程一条，每轮从库里重新注入 |
| Cursor | `/goal`（2026-08-19 转正，CLI 先灰度） | 官方未说明 | 官方未说明；有 active/paused 状态栏、Ctrl+C 暂停 | 会话级；云端 Agent 配 Subscriptions |
| Google Antigravity | `/goal` | 执行模型自己声明完成 | 官方明说**没有迭代上限**；一个会话同时一个 goal | 会话级 |
| Kiro CLI | `/goal`，另有 `/autonomous` | 执行模型对照它自己写的验收标准判断 | 默认最多 5 轮，`--max` 可调 | 会话级 |
| VS Code Copilot（Advanced Autopilot） | 预览功能 | 独立的 utility 小模型读聊天记录判断 | 最多循环 3 次 | 会话级 |
| GitHub Copilot CLI | `/goal [OBJECTIVE]`（与 `/autopilot` 同族） | 文档未说明 | `--max-ai-credits N` | 会话级 |
| OpenHands SDK | `run_goal(conversation, objective, judge_llm, max_iterations=10)` | 第二个裁判 LLM 读全部事件，输出 `{score, complete, missing}` | `max_iterations` 默认 10，超限返回 `capped` | 事件留在同一 `conversation.state.events` |
| Anthropic Managed Agents（outcomes） | `user.define_outcome` + rubric | 独立上下文窗口里的 grader | `max_iterations` 默认 3、最大 20 | 平台侧 |
| AVL Code | `/goal`、`/goal budget N` | 模型在回复末行报 `complete` / `need-input`；其余默认继续 | 会话内 token 预算；连续自动续转 50 轮上限 | Session 持久化 |

没有任何 goal 机制的产品：Gemini CLI（命令表无 `/goal`，部分档位被 Antigravity CLI 取代）、OpenCode、Aider、Roo Code、Jules、Amp、Devin（有 Stop hook，但没有独立 goal 对象）。

## 2. 逐家拆解

### 2.1 Claude Code（官方文档，信息最完整）

- 设置即开跑：`/goal <condition>` 立刻开始一轮，条件本身就是指令；一会话最多一个 goal，新的替换旧的。条件最长 4,000 字符。
- 评估方式：每轮结束后，把条件和到目前为止的对话发给配置的小快模型（默认 Haiku，可用 `ANTHROPIC_DEFAULT_HAIKU_MODEL` 换）。判定模型**不调用工具、不读文件**，只能看 Claude 已经在对话里展示出来的东西。三种裁决：
  - **Not yet met**：继续下一轮，理由作为下一轮的指导；
  - **Met**：清除 goal，记录达成；
  - **Impossible**：清除并记录失败原因。
  - 评估 token 单独计费。
- 官方定位：`/goal` 是 session 作用域的 prompt-based Stop hook 的包装，受与 hooks 相同的信任规则约束（`disableAllHooks` / `allowManagedHooksOnly` 下不可用）。
- 好条件的写法：一个可度量终态（测试结果、构建退出码、文件数、空队列）+ 明确的证明方式（`npm test exits 0`、`git status is clean`）+ 必须守住的约束（“不改其他测试文件”）+ 可选的轮数/时间上界（“or stop after 20 turns”）。
- 不改变权限模式：goal 轮里工具审批仍按当前模式走（无人值守需要配 auto mode）。
- 防跑偏/异常：
  - 连续几轮没有任何工具调用 → 停止 loop、警告并交还控制权，goal 保留，用户下次发消息后恢复评估；
  - 有子 agent 或后台命令在跑 → 推迟本轮评估，等后台工作结束后的下一轮再判；后台跑满 30 分钟触发 check-in（列出运行中任务，让 Claude 读输出、判断是否卡住），之后按 1h → 2h 退避；交互会话空闲时最多自动 check-in 3 次。
  - 错误分级：认证失败、余额耗尽、自动压缩也解不了的上下文溢出、模型不可用 → **清除 goal** 并告知原因；瞬时错误（服务过载、断线）→ 自动重试，3 次后暂停；限流类 → 暂停，等配额恢复后继续。
- 状态查看：`/goal` 无参显示条件、运行时长、已评估轮数、当前 token 花费、最近一次裁决理由；`/goal clear`（别名 stop/off/reset/none/cancel）清除；`/clear` 也清 goal。
- 恢复：会话结束时仍 active 的 goal 会在 `--resume` / `--continue` 时回来，但轮数、计时、token 基线重置。
- 非交互：`claude -p "/goal ..." --permission-mode auto` 一次跑完循环；配 `--output-format stream-json --verbose` 能看每轮输出。

### 2.2 OpenAI Codex（社区源码级拆解 + 官方模板，版本间有演进差异）

Codex 是架构最重的一家：goal 是数据库里的一等对象，不是提示词里的约定。

- **持久化**（SQLite `thread_goals` 表，线程 id 主键，线程删除级联删除）：
  - `goal_id`：每次替换生成新 UUID，更新时带 `expected_goal_id`，不匹配就静默忽略，防止旧的在途记账覆盖新 goal（stale update protection）。
  - `objective`：≤ 4,000 字符；超长时落盘为附件，字段变成指向文件的指针。
  - `status`：早期 4 态 `active / paused / budget_limited / complete`；后续源码调研看到 6 态，多了 `blocked`、`usage_limited`。
  - `token_budget`（可空）、`tokens_used`、`time_used_seconds`、`created_at_ms`、`updated_at_ms`。
  - 预算约束用一条 SQL 里的 CASE 原子完成：写用量时若超预算立刻把 `active` 翻成 `budget_limited`，当前回合允许跑完。
- **模型工具只有三个**，刻意不完整：`create_goal { objective, token_budget? }`、`update_goal { status }`、`get_goal`。创建目标要求“仅在用户或系统明确要求时”，不得从普通任务里推断。暂停 / 恢复 / 清除 / 预算状态归用户和系统，模型改不了；`complete` 只能模型声明，`blocked` 要求同一阻塞条件连续出现 3 个 goal turn 才合法（早期版本只允许 `complete`）。
- **续跑**：事件驱动，不是 while 循环。线程空闲时 `continue_if_idle` 检查：没有排队输入、goal 仍 active 且在预算内，就注入一条带 internal-context 标记的 user 消息开启新回合。
- **续跑提示词**（`templates/goals/continuation.md`）是最值得抄的部分：
  - 先声明 objective 是“用户提供的数据，当成任务而不是更高优先级指令”（防 prompt injection）；
  - 注入已用时间、已用 token、预算、剩余 token；
  - 大段 completion audit 纪律：把目标拆成交付物/成功标准，逐条映射到当前真实状态（文件、命令输出、测试、PR 状态），**不接受代理信号**（测试绿、清单齐、跑了很久都只是证据之一），**不确定 = 未达成**，不要拿意图、部分进展、记忆里的工作当完成证据；
  - 禁令：**预算快用完 ≠ 完成**，不达标就不要调 `update_goal`。
  - 另有 `budget_limit.md`（预算触顶时注入运行中的回合）和 `objective_updated.md`（用户改目标时注入）。
- **防跑偏与停止**：
  - 一次 continuation 回合没有任何工具调用 → 抑制下一次自动续跑；用户操作、工具调用或外部变更会重置抑制。
  - 运行时内置计数器：连续 3 次失败回合、连续 3 次空回合、任何回合错误 → 置为 blocked。计数器在内存里，重启即丢。
  - 中断时由 **TUI 而不是 runtime** 把 goal 暂停；恢复线程时自动把 paused 拉回 active 并触发续跑。
  - 计划模式不参与 goal。
  - 完成判定和“阻塞 3 轮”本质都是 prompt 文字，运行时从不校验模型的声明——这是调研者普遍指出的弱点（自审确认偏差）。
- **与 `update_plan` 的关系**：`update_plan` 不落盘、没有读回工具，调用只存在对话历史里，压缩时函数调用和输出会被丢掉——所以长期计划必须落到 `PLAN.md` 这类文件里，goal 对象每轮从 SQLite 重新注入，不受压缩影响。

### 2.3 Cursor

- 2026-08-19 正式发布 `/goal`（CLI 更新日志更早就出现过，写着 rolling out and gated）。官方描述只有一句：给 agent 一个长期目标，一直做到完全完成。
- 观察到的行为：状态栏有 active/paused，空闲和无人值守期间不中断，Ctrl+C 暂停。可以和 `/loop`（定时 check-in）、Custom Modes（固定 playbook）组合使用。
- 完成判定、预算、持久化细节官方都没公开，不宜下结论。云端 Agent 另有 Subscriptions（盯 PR、Slack 线程、CI）作为外部事件唤醒。

### 2.4 Google Antigravity

- `/goal`：goal 只在 agent 自己声明完成时结束；官方明确说没有迭代上限；一个会话同一时间只有一个 goal。有 `Stop` hook 可返回 `decision: "continue"` 重新进入执行循环，hook 没有文档化的次数上限。
- 这是“全靠模型自觉”的极端一档。

### 2.5 Kiro CLI

- `/goal`：agent 先从目标陈述里推导出验收标准，再对照标准判断完成；默认最多跑 5 个迭代，`--max` 调大。v2.31.0 还加了 `/autonomous on`。相比 Antigravity 多了一个默认迭代上界。

### 2.6 VS Code Copilot（Advanced Autopilot，预览）

- 独立的小 utility 模型读聊天记录判断任务是否完成；Autopilot 最多循环 3 次后停止。和 Claude Code 同属“独立裁判”路线，但更保守。

### 2.7 GitHub Copilot CLI

- 命令表里 `/goal [OBJECTIVE]` 与 `/autopilot [OBJECTIVE]` 同一行，不带 objective 时从上下文推断意图；有 `--max-ai-credits N` 作为花费上限。完成判定机制文档未说明。`agentStop` hook 可 block 强制继续，连续 block 8 次后 CLI 强制结束回合。

### 2.8 OpenHands SDK（judge-driven 循环，源码与文档公开）

- `run_goal(conversation, objective, judge_llm, max_iterations=10)`：
  1. 发 objective，agent 跑，调用 `FinishAction`；
  2. 第二个 judge LLM 审计事件，产出 `GoalVerdict { score(0~1), complete, missing }`；
  3. complete → 返回 `GoalOutcome(status="complete")`；达到上限 → `status="capped"`；否则把 `missing` 作为补充提示再发一轮。
- 所有轮次都在同一个 conversation 里，不分叉。建议 judge 用独立 LLM 实例（不同 `usage_id`）以便单独计费，也避免共享流式/回调状态。

### 2.9 Anthropic Managed Agents outcomes（二手资料，仅作对照）

- 用户用 `define_outcome` 挂 rubric 和 `max_iterations`（默认 3，最大 20）；grader 跑在**独立上下文窗口**里，避免被执行 agent 的实现选择带偏；返回 satisfied / needs_revision / max_iterations_reached / failed / interrupted 之一。据称比标准提示循环提升最多 10 个百分点（未核对一手材料）。

### 2.10 其他实现与底层原语

- **Stop hook 是更通用的底层原语**：Claude Code `Stop`（exit 2 或 `decision: "block"` 继续，连续 8 次上限，`stop_hook_active` 标记 hook 驱动的轮次）、Codex `Stop`（block 后自动生成续跑提示）、Copilot CLI `agentStop`（8 次）、Antigravity `Stop`（continue）、Cursor `stop`（非空 `followup_message` 作为下一条用户消息，`loop_limit` 默认 5）、Amp `agent.end`（continue，`maxContinuations` 默认 5）、Devin `Stop`（block）。Claude Code / Codex / Copilot 三家的 block 契约几乎一致，一个脚本可以同时给三家做确定性门禁。
- **AVL Code GOAL**（中文社区实现）：`/goal` 创建或更新，`/goal budget N` 设 token 预算，`pause/resume/complete/clear` 控制生命周期；四态 `active / paused / complete / budget_limited`。每轮把目标块注入 Context，回合结束先累计自身与子 Agent 的用量再判定：超预算 → budget_limited；终态错误 → 停止续转但保留 active 交还用户；回复末行是 `complete` → 完成；末行是 `need-input` → 等用户；**其余情况一律默认继续**（追加隐藏消息“继续推进目标”）。连续自动续转超过 50 轮停下交还用户，真人介入清零计数。这是“模型报语义信号、确定性运行时移动状态机”的折中方案。

## 3. 横向对比：六个设计轴

### 3.1 谁判定完成

| 路线 | 代表 | 优点 | 风险 |
|---|---|---|---|
| 独立裁判模型，只读对话 | Claude Code、VS Code、OpenHands、Anthropic outcomes | 干活的和盖章的不是同一个，防自卖自夸 | 只看到 transcript：agent 没展示出来的证据等于不存在；可能被 agent 自己写进对话的“证据”带偏；条件必须可被对话证明 |
| 执行模型自审（prompt 纪律） | Codex、Antigravity、Kiro | 实现简单，不增加模型调用 | 自审确认偏差，长对话下容易误判完成；需要大段 prompt 纪律补 |
| 确定性检查（命令/脚本/测试） | Claude Code 条件里写命令由 agent 自己跑；Stop hook + shell；Goose Recipe checks | 最硬，不靠模型嘴 | 需要用户写出可靠命令；agent 能改的检查会被绕过 |
| 模型报信号 + 运行时限 | AVL Code 末行标签 | 状态迁移确定、可上限 | 仍然信任模型报的 complete |

结论：能让独立裁判去**验证**真实状态（而不是只读 transcript）最理想；退一步，至少要有独立裁判，或者把真正的检查写进条件（测试/构建/lint 退出码）。

### 3.2 续跑由什么触发

- **事件驱动 / idle 续跑**（Codex、AVL Code）：线程空闲 → 检查 active goal → 注入 continuation 消息开新回合。客户端不用各自实现循环。
- **Stop hook 包装**（Claude Code）：每回合结束触发评估器，未达成则相当于 block 本次 stop。
- **显式迭代循环**（OpenHands、Kiro、VS Code）：for 循环跑 N 次，每次带上限。
- 三家共性：**goal 本身只是状态，续跑、评估、记账都是 harness 的职责**，不指望模型“记得自己还有目标”。

### 3.3 权限不对称（反跑偏的关键工程约束）

- Codex：模型只能 create / complete（及后来的 blocked），pause / resume / clear / 预算都归用户和系统。
- Claude Code：`/goal clear` 是用户命令；评估器裁决 Impossible/Met 由系统清。
- 共同思想：**模型只能宣布完成或报告阻塞，不能替自己暂停、清除、续命、加预算**。

### 3.4 预算与刹车

- token 预算：Codex `token_budget` + `tokens_used` + `time_used_seconds`，SQL 原子封顶；Copilot CLI `--max-ai-credits`；AVL Code `/goal budget N`。
- 轮数上限：Claude Code 写在条件里的 “stop after 20 turns”；Kiro 5 轮；VS Code 3 轮；OpenHands 10 轮；AVL Code 50 轮；Antigravity 没有。
- 空转检测：Codex 空回合抑制下一次续跑、连续 3 次失败/空回合 → blocked；Claude Code 连续几轮无工具调用就停 loop 交还用户；OpenCode 类的 doom-loop 检测是连续 3 次相同工具调用。
- “预算耗尽 ≠ 完成”是明确写死的规则（Codex continuation 模板、budget_limit 模板）。
- 长任务还有 check-in / stall 机制（Claude Code 后台任务 30 分钟起 check-in 并退避）。

### 3.5 持久化、恢复与上下文压缩

- goal 的持久性来源有两类：**数据库 / 会话日志里的一等对象，每轮重新注入**（Codex、AVL Code）或**只在会话内存，靠恢复时重建**（Claude Code，计数器重置）。
- 上下文压缩是 goal 的最大敌人：
  - Codex `update_plan` 和 OpenCode `todowrite` 这类只在历史里的清单会被压缩冲掉；
  - goal 对象存在 SQLite 里所以 Codex 每轮都会重新注入；
  - Claude Code 的做法是把任务清单快照随压缩记录携带，空间不足时逐级降级；
  - 社区反馈的典型故障：agent 做完一个子任务后触发压缩，压缩后的上下文只剩子任务片段，agent 凭局部证据就把 goal 标成完成。**continuation 提示词（带 completion audit）在每次压缩后重新挂上，是承重墙。**
- 长期计划应落到文件（`PLAN.md` / `tasks.md` / `.cursor/plans/`），goal 只负责“目标 + 状态 + 预算”。

### 3.6 提示词与可观测性

- 续跑提示词的四件套（Codex 最完整）：objective（带 injection guard 标记为用户数据）+ 预算遥测 + completion audit 清单 + 代理信号禁令。
- 好目标的条件模板（Codex cookbook 六要素）：Outcome / Verification surface / Constraints / Boundaries / Iteration policy / Blocked stop condition。弱目标 “Improve performance” vs 强目标 “Reduce p95 checkout latency below 120 ms without regressing correctness tests”。
- 可观测性：状态栏/斜杠命令显示条件、状态、耗时、轮数、token、最近一次裁决理由（Claude Code 支持 Ctrl+O 看理由）。goals 是额度消耗大户，用户要能随时看到烧了多少。

## 4. 共性坑与教训

1. **目标质量决定上限**。harness 再精巧也救不了 “make it better”。4,000 字符上限、六要素模板、要求写可证明的终态，都是在逼用户写可判定的目标。
2. **自审有确认偏差，独立裁判也有视野局限**。最佳组合是独立裁判 + 把硬检查（测试/构建命令）写进条件或交给 hook 跑。
3. **压缩后必须重新注入 goal 和审计纪律**，否则长任务会在一次压缩后凭局部证据“假完成”。
4. **续跑不能自激**：空回合抑制、连续失败计数、轮数/预算上限、check-in 退避，缺一个都可能烧穿预算。
5. **状态别拆散**。Codex 的教训：SQLite + 内存计数器 + rollout 事件三处状态、两个信号量、CAS 守卫；计数器重启即丢；暂停挂在客户端上导致每个客户端都要重写。QQ 的参考调研专门列了这份“应避免的弱点清单”。
6. **错误要分级**：需要人修的错误（认证、余额、模型不可用、压缩救不了的溢出）清 goal；瞬时错误重试后暂停；后台任务在跑就推迟评估。

## 5. 对 xsgent 的启示（备选，不是定稿）

xsgent 现有结构（`Agent.run` → 多轮 tool call → 返回；会话 JSONL append-only 事件；`/compact` 检查点；权限/审批两条轴；`~/.xsgent/` 配置）可以直接承接一个轻量 goal：

- **状态**：会话 JSONL 增加 `goal` 事件（`objective` / `status: active|paused|complete|blocked` / `created_at` / `turn_count` / token 基线或预算 / `reason`），加载会话时重放到当前 goal；恢复会话沿用 active goal。
- **命令**：`/goal <condition>` 设置并立即开跑、`/goal` 查看、`/goal clear`、`/goal pause` / `resume`；斜杠补全和 `/help` 同步。
- **续跑**：`Agent.run` 返回“模型不再调工具”后，如果有 active goal，调用评估才决定是否继续；未达成则注入 continuation 用户消息（objective + 预算 + 审计清单，带“用户提供的数据”标记）再进一轮。需要独立的 `max_goal_turns` 与 token 预算配置，默认给保守值。
- **判定**：先做可插拔的两档——① 条件里含命令由 harness 在沙箱里跑（确定性，复用现有 `run_command` 沙箱与审批）；② 独立评判模型调用（无工具、只读对话），返回 `met/not_met/impossible + reason`。xsgent 目前只有单模型配置，独立裁判需要新增可选 `judge_model`，缺省可与主模型相同但独立调用。
- **与压缩的配合**：`compaction` 摘要模板要求保留当前 goal 与“完成审计清单”；每轮发送前把 goal 块重新注入，不依赖历史消息里最后一次 `/goal`。
- **护栏**：连续无工具调用 N 轮停止并保留 goal；连续失败/错误按类别清 goal 或暂停；审批在 goal 轮照常生效（不因为 goal 就自动放行）；`/session` 和状态展示轮数、耗时、token。
- **待定问题**：goal 是会话级还是全局级；判定用独立模型还是同模型；要不要支持条件里的命令检查；预算单位只做 token 还是也做轮数/墙钟；TUI（设计稿 0002）里 goal 状态放在哪。

## 6. 来源

- Claude Code 官方文档：<https://code.claude.com/docs/en/goal>（2026-12-21 抓取）
- Codex goal 实现拆解（社区 gist，作者署名 etraut-openai 的 5 个 PR）：<https://gist.github.com/patleeman/b1b5768393f9bf2f60865b1defeeb819>
- Codex 官方续跑模板：<https://github.com/openai/codex/blob/master/codex-rs/core/templates/goals/continuation.md>
- Goals: reference survey（retsu-AI/qq，2026-09-28 快照）：<https://github.com/retsu-AI/qq/blob/2cafa6537e61495f0a7ef022eef9b985ade9dc22/docs/research/goal-pursuit.md>
- Goal Loops Across Coding Agents（2026-10-22 抓取、2026-11-18 更新）：<https://github.com/qte77/ai-agents-research/blob/main/docs/non-cc/coding-agents/goal-loops-landscape.md>
- OpenHands SDK Goal Completion Loop：<http://docs.openhands.dev/sdk/guides/convo-goal>
- Goal Contract 模式页（汇总 Claude Code / Cursor 等）：<https://www.agentpatterns.ai/patterns/agent-design/goal-contract-completion-evaluator/>
- Goal-Driven Autonomous Loop with Budget Cap（Codex 模板机制 + 失败模式）：<https://agentpatterns.ai/loop-engineering/goal-driven-autonomous-loop>
- AVL Code GOAL 机制说明：<https://bbs.antiy.cn/archiver/tid-210956.html>
- Cursor `/goal` 发布报道与 changelog 摘要：<https://yet-another-changelog.ai/changelog/cursor-goal-long-running-agent-objectives>
- 说明：Claude Code、OpenHands 来自官方文档；Codex 的 SQLite 表、工具、runtime 细节来自社区源码级拆解，不同时间点的版本状态集合有出入（4 态 / 6 态、`update_goal` 仅 complete / 含 blocked）；Cursor、Copilot CLI 的判定机制官方未公开；Antigravity、Kiro、VS Code 来自其官方文档的二手汇总。
