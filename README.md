# xStreamGent

> 用 Python 从零写一个真正可用的命令行 Agent：自己实现循环、工具调用、审批、会话和上下文管理，而不是套框架。

一个面向有 C++/系统背景工程师的学习项目。目标依次是：搞懂 agent 的核心循环，再把它做成日常愿意用的 CLI，最后按需要把性能关键部分换到 Rust 或复用 C++。

---

## 这个仓库要做什么

- 从零实现一个命令行 coding/通用 agent，核心循环完全自己写。
- 支持流式输出、工具调用、执行前审批、会话保存、上下文压缩。
- 先跑通一条完整链路，再逐步增加 MCP、子 Agent 等能力。
- 记录每个设计决定的理由和踩过的坑。

**不做的事（至少在早期）：**

- 不做 Web UI、插件市场、多租户。
- 不引入 LangChain 之类的 agent 框架（读源码可以，但不作为依赖）。
- 不做多模型适配层，先把一个 OpenAI 兼容接口用透。
- 不追求高并发吞吐——agent 的瓶颈在模型延迟。

## 为什么用 Python

- 迭代最快，LLM/MCP/评测的示例和 SDK 以 Python、TypeScript 为主。
- agent 循环是 I/O 密集型，GIL 不构成问题；`asyncio` 足以处理流式输出和并发工具调用。
- CLI 交互用 `click`/`typer` + `rich` + `prompt_toolkit` 很快能搭起来。
- 与已有的 C++ 能力互补：重计算、解析、音视频处理留在 C++，通过子进程、CLI 或 `pybind11` 调用。

已知代价与应对：

| 代价 | 应对 |
|---|---|
| 冷启动几百毫秒 | 少用重依赖，惰性导入 |
| 分发依赖 Python 运行时 | 开发者用 `uv tool install` / `pipx`；确实要单文件再考虑 Rust 重写或打包工具 |
| 动态类型 | 全量 type hints + `pyright`，工具参数用 Pydantic schema |

## 技术栈

| 用途 | 选择 |
|---|---|
| Python | 3.12+，`uv` 管理环境与依赖 |
| CLI | `click`（简单场景 `argparse` 也够） |
| 终端渲染 | `rich`、`prompt_toolkit` |
| LLM 调用 | OpenAI Python SDK（流式由 SDK 处理，`base_url` 可指向任意 OpenAI 兼容网关） |
| 参数校验 | Pydantic |
| 测试 | `pytest` |
| MCP（后续） | 官方 `mcp` SDK |
| 格式化/检查 | `ruff`、`pyright` |

## 里程碑

### M0 脚手架与单轮对话

- [x] `uv init`，`pyproject.toml`，src 布局，ruff/pyright/pytest 配置
- [x] CLI 入口：`xsgent run "问题"`，流式打印回答
- [x] 配置：API key、base URL、模型名，支持环境变量和配置文件
- [x] Ctrl-C 能干净退出

**验收：** `xsgent run "用一句话介绍 TCP 三次握手"` 能流式输出并正常退出。

### M1 工具调用循环（核心）

- [x] 定义工具注册表与 JSON schema
- [x] 至少三个工具：`read_file`、`write_file`、`run_command`
- [x] 处理多轮 tool call，直到模型给出最终回答或到达轮数上限
- [x] 写/执行类工具在沙箱约束下执行，越权升权前征求用户确认（y/n）
- [x] 工具异常、超时、失败结果回传给模型，不让循环崩掉

**验收：** 让 agent 在临时目录里创建并修改一个文件；拒绝审批时它不会执行。

### M2 日常可用的 CLI

- [x] 交互模式：`xsgent chat`，多轮对话
- [x] 斜杠命令：`/tools`、`/clear`、`/session`、`/exit`（另外提供 `/help`、`/permission`、`/name`）
- [x] 会话持久化到本地（JSONL），支持恢复
- [x] 打印每轮/累计 Token 用量
- [x] 工具输出截断策略；上下文过长时的处理方案
- [x] 工作目录限制：工具只能访问指定目录
- [x] 子命令入口：`chat` / `run` / `resume` / `sessions`，`-c` 继续最近会话
- [x] 终端排版：用户/模型/工具/用量各有独立标签、颜色与缩进（见 0006）

**验收：** 退出后重新打开，`xsgent resume <id>` 或 `xsgent chat -c` 能续上之前的对话。

### M2.5 沙箱与一次性升权（已完成）

- [x] Linux 沙箱后端：bwrap 优先，探测失败自动降级 Landlock，结果进程内缓存
- [x] Landlock helper：只限制写类文件权限，不缩窄读取范围
- [x] `workspace-write` 工作区与 `/tmp` 内写入不再逐次询问；越界写入由内核拒绝
- [x] `read-only` 下命令仍可执行，但写入被内核拒绝
- [x] `sandbox_permissions` + `justification` 成对申请一次性升权，只对当前调用生效
- [x] 没有可用后端时 fail-closed；runner 失败与沙箱拒绝可区分
- [x] 宿主可用的真实 Landlock 集成测试
- [x] Windows 平台适配：`cmd.exe` 命令执行、`taskkill /T` 超时杀进程树、OEM 编码回退、非 Linux 平台明确的 fail-closed 提示
- [x] Windows 沙箱后端：受限令牌（`WRITE_RESTRICTED`）+ Low 完整性 + NTFS ACL + Job Object，工作区/临时目录可写、越界写入与删除被拒绝

**验收：** 工作区内写文件与 `bash -c 'echo x > inside'` 不询问即成功；写 `$HOME`
被拒绝并返回统一标记；带理由升权获批后只成功一次；没有后端时受约束命令明确失败。

### M2.6 上下文压缩（已完成）

- [x] 手动 `/compact [关注点]`：把较早对话交给模型总结成结构化交接摘要
- [x] 接近预算（80%）时自动压缩，失败回退到请求裁剪并提示一次
- [x] 保留最近原文（默认 15K 估算 Token，且不超过预算 1/4），不拆散工具调用与结果
- [x] 检查点写入会话 JSONL，原始消息仍保留；恢复会话可重放
- [x] 配置项 `compact_keep_tokens`；`/session` 展示压缩次数与替换范围

**验收：** `/compact` 后继续聊天正常恢复上下文；自动压缩后长会话不再直接丢早期轮次。
设计见 [docs/decisions/0012-context-compaction.md](docs/decisions/0012-context-compaction.md)。

### M2.7 长任务目标 /goal（初步实现）

- [x] 会话级单个目标，JSONL 持久化（`goal` / `goal/cleared` 事件），恢复会话后沿用
- [x] `/goal <条件>`、`/goal`、`/goal pause|resume|clear`、`/goal budget <N>`；`/goal <条件>` 与 `/goal resume` 立即开跑
- [x] 每轮结束由独立评估调用（不带工具、只读对话记录）裁决 `met` / `not_met` / `impossible`
- [x] 未达成且有工具调用时注入续跑消息（目标 + 预算 + 完成审计纪律）自动进入下一轮
- [x] 护栏：轮数上限 `goal_max_rounds`、token 预算 `budget_limited`、无工具回合抑制、评估失败停止、暂停不评估
- [x] 每轮系统提示词重新注入 active 目标，压缩后不丢目标
- [x] 模型不能创建/修改/暂停/清除目标，也不能自己宣布完成（只由用户命令、评估器与运行时改状态）
- [ ] 后续：确定性检查命令、无头入口、`blocked` 与模型侧 goal 工具、墙钟超时/check-in（TUI 常驻 `/goal` 目标条已实现）

**验收：** 在 `chat` 里 `/goal <可判定条件>` 后自动推进多轮直到评估器判 met 或触发护栏；重启后目标、轮数、用量基线仍在。
设计见 [docs/designs/0003-goal.md](docs/designs/0003-goal.md)，调研见 [docs/research/goal-mechanisms.md](docs/research/goal-mechanisms.md)。

### M2.8 任务规划与子代理

直接输入目标，主模型根据任务依赖和协作成本选择直接执行、一次性委派或蜂群。普通回合只加载 `swarm_start` 入口，调用后在同一会话切换到任务板。自动启动默认最多 3 名成员，并受 `max_active_subagents` 限制。回合结束或取消时关闭成员，保留最近的任务板供 `/swarm board` 查看。

- `/plan <目标>` 只读探索并输出方案，等待确认。本回合禁止委派。
- `/swarm [-n 人数] <目标>` 直接进入蜂群。适合多轮依赖、持续领取任务或反复验收。
- `subagent` 与 `task_create` 共用 `role`、`write_scopes` 和 `acceptance`。一次性任务由主模型按依赖顺序派发，蜂群通过 `blocked_by` 管理依赖。

- [x] `subagent` 工具（`description` / `prompt`）：全新上下文的子会话执行，只把最终文本回传父会话
- [x] 子会话独立 JSONL（`meta` 带 `parent_id` / `root_id` / `depth` / `label`），不继承父对话历史与 `/goal`
- [x] 权限沿用父级快照（只相同、不更宽）；子代理升权仍走审批并带 `[subagent-N]` 来源标签冒泡父级
- [x] 树上共享容量池：深度上限（默认 1）、活跃上限（默认 4，满了拒绝不排队）、单次超时（默认 600 秒）
- [x] 同一回复里的多个 `subagent` 调用并发执行，结果按原顺序回传；取消/超时传播并释放名额
- [x] 父会话记录 `subagent/started` / `subagent/completed` 审计；子用量累计到 `subagent_usage`，`/session` 展示
- [x] `subagent` 可选 `model` 参数：显式指定子代理模型（参数 > 父会话覆盖 > 父级当前模型），按需创建并复用客户端
- [x] `/model [模型名|default]` 会话级模型切换（`session/model` 事件）；子代理会话 `resume` 后也可在聊天里 `/model` 指定自己的模型
- [x] 蜂群任务板、回合内常驻 worker、可选 worktree 隔离与合并

**验收：** 父会话委派独立子任务，子会话写入自己的 JSONL 且看不到父历史；超过深度/活跃上限被拒绝；子代理越权申请被拒后工具不执行；`/session` 显示子代理累计用量。
设计决定见 [docs/decisions/0014-subagent-s0.md](docs/decisions/0014-subagent-s0.md)，
模型选择见 [docs/decisions/0015-subagent-model-selection.md](docs/decisions/0015-subagent-model-selection.md)，
调研见 [docs/research/subagents-and-task-board.md](docs/research/subagents-and-task-board.md)。

### M2.9 对照成熟 harness 补齐（已完成）

计划与验收见 [docs/designs/0006-harness-gaps.md](docs/designs/0006-harness-gaps.md)。

- [x] 工具：`read_file` 行号 + 分页、`edit_file` 精确替换、`grep` / `glob`、`todo_write` 任务清单；
  已有文件必须先读后改，读后被外部修改则拒绝
- [x] 提示词：项目指令 `AGENTS.md` / `XSGENT.md`（全局 + 仓库根到工作区逐级）、环境信息、行为规范；
  按“稳定 → 易变”排序利于提示词缓存
- [x] 循环：`max_turns` 可配置（默认 200）；相同调用连续第 3 次警告、第 5 次停止
- [x] 模型层：`llm_max_retries` / `llm_timeout_seconds` 可配置；首字前断流自动重试；解析 `reasoning_content`
- [x] 无头：`run --output-format json`、stdin 输入、规范退出码
- [x] 符号导航 `outline` / `read_symbol` / `find_symbol`：Python 内置（ast）；C/C++、HTML/CSS 按需安装
  可选依赖（`uv sync --extra cpp --extra web` 或 `pip install 'xsgent[cpp,web]'`），`xsgent langs` 查看状态；
  TypeScript/TSX/JavaScript/Rust/Go/Java 用 `xsgent[langs]`（也可改用 tree-sitter-language-pack）
- [x] C/C++ 语义导航 `lsp_definition` / `lsp_references`：PATH 里有 clangd 时自动启用（按需启动，
  需要 `compile_commands.json`：`cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -B build`）
- [x] 评测 `evals/`：12 条固定任务，`uv run python evals/run.py [--dry-run | --compare a.json b.json]`
- [x] 确定性能力：`calculate` 计算器（精确整数/分数/日期时间、统计与分位数、序列下标切片）、
  只读 `data_analyze`（JSONL/CSV/文本提取、筛选、去重、分组聚合）；环境信息含日期、星期、本地时间；
  系统提示词在 TUI 新会话开头折叠显示，`/prompt` 随时查看
- [x] 确定性能力（续）：编辑后语法检查、命令输出精简 + 留底回读（`result_read` / `result_search`）、
  `/goal <条件> --check "<命令>"`（退出码 0 才算达成）、`/goal <条件> --verify-mode check-then-llm --check "<命令>"`（先检查，再语义复核）、项目指纹、只读工具并发、重复读去重、
  `/stats` 效率报告（缓存命中率、前缀哈希）
- [x] 审批“始终允许”（`/permission forget` 撤销）、基于 git 的检查点 `/checkpoints` `/rewind` `/history`、
  worktree 隔离的并行子代理、回合中插话（运行中直接输入）
- [x] 后台命令：`run_command(background=true)` + `command_output` / `command_kill`，`/jobs` 查看
- [x] C/C++：`lsp_hover`（宏展开）、`lsp_rename`（预览 / 应用）
- [x] 音视频：内置插件 `media`（`media_probe` / `media_frames`），`calculate` 的时间戳/timebase 换算，ffmpeg skill
- [x] 专家子代理（`av-expert` / `cpp-expert` / `cpp-debugger` / `explorer` / `reviewer` / `verifier`，
  可自定义）、skills（`/<skill 名>` 直接调用）、hooks；TUI 设置页「专家」「Skills」「Hooks」分页。
  专家的默认 skill 在设置页里点选，候选包含本机其他 agent 的 skill（`~/.agents/skills`、
  `~/.claude/skills`、`~/.codex/skills` 及 `~/.xsgent/skills.json` 的 `extra_dirs`），
  见 [决策 0028](docs/decisions/0028-global-name-and-expert-skill-picker.md)
- [x] `/swarm [-n 4] <目标>` 蜂群：共享任务板 + 常驻 worker 领取任务（空闲零 token、@ 唤醒、
  失败自动释放重领）+ verifier 验收 + worktree 隔离与合并；`verify=true` 必须附具体 `acceptance`，
  verifier 只核验收意图与熵增、不重跑已报告的全量检查，见[决策 0037](docs/decisions/0037-verification-phase01-implementation.md)
- [x] 项目还没有 `AGENTS.md` 时，系统提示词要求顶层代理在动手做第一个改代码的任务前先探索仓库、
  写一份 `AGENTS.md`（项目概况、目录、构建/测试命令、约定）；纯问答不触发，子代理不触发

### M2.10 远程工作区（已完成）

设计与验收见 [docs/designs/0007-remote-workspace.md](docs/designs/0007-remote-workspace.md)。

模型、会话、审批、TUI 留在本机，**工作区在另一台机器上**：文件读写编辑、grep/glob、符号导航、
clangd、命令与后台命令、git 状态/检查点、AGENTS.md 与环境信息都在远端原生执行，模型看到的工具与
本地完全一致。

```bash
xsgent remote check user@10.0.0.5:~/proj      # 部署 + 只读自检
xsgent run  --remote user@10.0.0.5:~/proj "修复 make test 的失败"
xsgent chat --remote ssh://user@host:2222/srv/repo
xsgent tui  --remote user@10.0.0.5:~/proj     # 文件浏览/预览/Git 面板也走远端，编辑器用 ssh -t
```

会话中途也可以连接（TUI 与 `chat`）：`/remote` 填主机 / IP 与账号即可，密码、端口、工作区都可留空——
没有密码时用 SSH 密钥，没填工作区则连上后再选目录。连接后在远端开一个新会话，原本机会话不受影响。

```text
/remote                      # TUI 弹出连接表单；chat 模式逐项询问
/remote user@10.0.0.5:~/proj # 直接带入主机、账号与目录
/remote cd [目录]            # 同一台机器上换工作区（TUI 不带参数时弹出目录选择）
/remote status               # 当前连接
/remote off                  # 断开，回到本机会话
```

- 会话列表里远端会话标注 `[remote]` 与主机；会话文件记录所属机器：没连着那台机器时，
  在列表里选中远端会话会自动连接（密钥被拒才需要填密码）并打开它，不会在错误的机器上执行；
  命令行 `xsgent resume <会话>` 与 `chat` / `run` / `tui` 的 `--resume` / `--session` 同样自动连接
- 认证沿用系统 ssh（`~/.ssh/config`、密钥、ssh-agent，首次连接 accept-new）；需要密码时交互输入
  或设置 `XSGENT_SSH_PASSWORD`（经 `SSH_ASKPASS` 交给 ssh，不落盘）；ControlMaster 复用连接
- 远端不需要预装任何东西：远端没有 Python ≥3.12 时自动上传独立 CPython（约 28 MB，仅首次），
  xsgent 源码 + pydantic（及本机已装的 tree-sitter 可选依赖）按内容哈希缓存在
  `~/.cache/xsgent-host/`，未变化时秒连
- 沙箱在远端执行（远端的 bwrap / Landlock），审批仍在本地；也可设 `XSGENT_REMOTE` 代替 `--remote`
- 暂不支持：Windows/macOS 远端、子代理 worktree 隔离（远程模式自动降级为共享工作区）、
  `/rewind` 等本地 git 命令

### M3 扩展

- [x] MCP 客户端：连接配置的 MCP server（stdio / Streamable HTTP），工具以 `mcp__<server>__<tool>` 加入注册表
  - 后台线程常驻连接，行模式与 TUI 跨回合复用；启动时后台预连接，失败只提示一次且不影响其它服务器
  - 非 danger 模式下每次调用都需审批（服务器/工具可在配置里标为可信）；`/mcp` 查看状态，`/mcp restart [名字]` 重连
- [x] 扩展分层（E1）：传输层（MCP）/ 扩展层（插件）/ 配置层分离；插件通过 `PluginContribution` 贡献 MCP 服务器、
  工具策略与系统提示词；内置 + entry point（`xsgent.plugins`）发现；`/plugins`；内置 OpenViking 插件
  （设计见 [docs/designs/0005-extensions-and-plugins.md](docs/designs/0005-extensions-and-plugins.md)）
- [ ] 扩展 E2–E4：声明式 `plugin.toml`、`xsgent plugins` 子命令、钩子（自动召回/写入记忆）、插件斜杠命令与 skill
- [x] 10～20 条固定任务的评测脚本，改动前后可对比（`evals/`）
- [x] 自定义 skill 机制（按需加载的说明文件，见 M2.9）

**验收：** 评测脚本输出通过率与平均 Token，不必每次手工判断有没有变差。

### M4 可选：性能与分发

- [ ] 评估启动时间和体积是否需要改善
- [ ] 需要单文件二进制时，考虑用 Rust 重写核心或整个 CLI
- [ ] 需要高性能工具时，用 C++ 编写并通过子进程 / pybind11 接入

## 核心循环（实现前的草图）

```python
messages = [system_prompt(), user_prompt]
for _ in range(MAX_TURNS):
    resp = llm.chat(messages, tools=tool_schemas, stream=True)
    messages.append(assistant_message(resp))
    if not resp.tool_calls:
        break
    for call in resp.tool_calls:
        result = dispatch(call)          # 审批在这里发生
        messages.append(tool_result(call.id, truncate(result)))
```

实现时需要重点想清楚：流式响应里 tool call 的拼装、并行工具调用、工具结果截断、达到轮数上限后的收尾、模型重复调同一个工具时的止损。

## 架构草图

```text
CLI (click / rich / prompt_toolkit)
        │
        ▼
Agent loop ──────────────► LLM client (streaming, retries)
        │                       │
        ▼                       │
Tool registry ──► Approval ─────┘
  read_file / write_file / run_command / (MCP tools)
        │
        ▼
Session store (JSONL)
```

模块划分：

| 模块 | 职责 |
|---|---|
| `cli.py` | 参数解析、交互循环、终端渲染 |
| `agent/loop.py` | 主循环、消息拼装、轮数控制 |
| `agent/tools.py` | 工具注册、schema、执行 |
| `agent/permissions.py` | 沙箱/审批两条轴与预设 |
| `agent/goal.py` | 长任务目标状态、独立评估器与续跑提示词 |
| `agent/subagent.py` | 一次性子代理参数、容量池与提示词说明 |
| `agent/approval.py` | 审批服务、应答者链与终端交互 |
| `agent/sandbox_linux.py` | 逐调用策略、bwrap/Landlock provider 与失败分类 |
| `agent/sandbox_landlock_exec.py` | Landlock helper（安装规则后 exec 原命令） |
| `agent/session.py` | 会话读写与恢复 |
| `llm.py` | 模型接口、流式解析、重试 |
| `config.py` | 配置与凭据 |

## 计划中的仓库结构

```text
xStreamGent/
├── pyproject.toml
├── README.md
├── src/xsgent/
│   ├── __init__.py
│   ├── cli.py
│   ├── config.py
│   ├── llm.py
│   ├── agent/
│   │   ├── loop.py
│   │   ├── tools.py
│   │   ├── approval.py
│   │   ├── goal.py
│   │   ├── subagent.py
│   │   ├── sandbox_linux.py
│   │   ├── sandbox_landlock_exec.py
│   │   └── session.py
│   └── prompt.py
├── tests/
├── evals/            # M3
└── docs/
    ├── decisions/    # 每个关键取舍写一页
    └── designs/      # 设计稿（规划与已实施设计）
```

## CLI 模式

```text
xsgent chat                        # 交互模式（新会话）
xsgent chat --session <id>         # 恢复指定会话并进入交互
xsgent chat -c                     # 继续当前工作目录最近一次会话
xsgent resume <id>                 # 恢复指定会话并进入交互（chat --session 的快捷写法）
xsgent run "修复这个空指针"         # 单次任务，输出后退出
xsgent run --resume <id> "问题"     # 在指定会话里续问一次
xsgent run -c "问题"               # 在当前工作目录最近会话里续问一次
xsgent run --output-format json "问题"   # stdout 只输出一个 JSON（result/usage/is_error…）
git diff | xsgent run "审查这段改动" -     # 参数是指令，stdin 是材料
xsgent sessions                    # 按最近使用倒序列出会话
xsgent tui                         # Textual 全屏界面（新会话）
xsgent tui -c                      # 用全屏界面继续最近会话
xsgent web                         # 浏览器界面（http://127.0.0.1:5080）
```

公共选项：`--cwd <path>` 指定工作目录；`--permission <name>` 指定权限预设
（`read-only` / `workspace-write` / `danger-full-access`）。未指定时新会话用
`workspace-write`，恢复会话沿用会话里保存的权限状态；显式指定会切换并写入会话日志。
`--agent-name <name>` / `--user-name <name>` 设置聊天双方的显示名称。

`xsgent tui` 是 Textual 写的全屏界面（参照 Claude Code 与 Hermes TUI 设计）：提供定制暖黑/暖白主题、
圆角启动欢迎卡片、底部状态栏（版本、标题、模型标签、带色权限徽标、累计用量、工作目录与沙箱后端）、
无框 `❯` 输入栏、输入 `/` 时自动弹出的命令与参数说明浮层、`/goal` 常驻目标条，以及实时阶段动画活动行
（思考中 / 生成中 / 调用工具 / 等待审批 / 压缩上下文 / 评估目标 + 耗时）；`Tab` 接受幽灵建议并对斜杠命令
与参数（`/permission`、`/model`、`/name`、`/goal` 及选择器模型 id）补全/循环候选，`Shift+Tab` 在
`read-only` 与 `workspace-write` 两档安全权限间快速切换，`Ctrl+O` 展开/收起对话里的折叠工具输出与长提示，
`Alt+Z` 最大化当前面板，`Alt+T` 选择配色（移动即预览；含 btop、dracula、gruvbox、nord 等，深色均为黑底），`Alt+H` 打开快捷键与命令速查面板，`Enter` 提交执行；
同样支持 `--session` / `--resume` / `--continue` / `--new` / `--permission` / `--cwd` / `--agent-name` / `--user-name`。

**跳转不用 F 键**（都可以在设置里改）：

| 按键 | 位置 | 按键 | 位置 |
|---|---|---|---|
| `Alt+S` | 会话 | `Alt+A` | 子代理 |
| `Alt+I` | 对话输入框 | `Alt+J` | 终端 |
| `Alt+E` | 目录 | `Alt+P` | 设置 |
| `Alt+G` | Git | `Alt+Z` / `Alt+H` | 最大化 / 帮助 |

也可以像 Vimium 那样：按 `Esc` 离开输入框，再按 `f`，看得见的按钮和列表项会贴上字母，按字母就跳过去；
面板的字母与上表相同。`i` 回到输入框，标签显示时按 `Esc` 取消。Web 界面用同一套按键，另有 `?` 打开帮助。
焦点在哪个面板都可以（终端面板除外，先用 `Alt+I` 等离开）；TUI 里直接按 `Alt+F` 也行。
`Alt` 组合没反应时，把终端设置里的 Option/Alt 改成 Meta（iTerm2：Esc+），或只用 `Esc` `f`。

每个面板独立开关，可以同时显示；对话面板包含消息和输入栏，也可以独立开关。
按定位键或点击顶部按钮时，第一次定位并聚焦面板（隐藏时先打开），第二次才关闭或重新打开当前面板。
直接点击面板边框、标题或内容区也会定位并聚焦该面板。

- `会话`（`Alt+S`）在左侧列出会话，空闲时点选或按 `Enter` 恢复，草稿随会话保留。底部按钮提供 `[+新建]`、`[归档]`/`[活动]` 视图切换、
  `[时间]`/`[工作区]` 排序、`[r改名]` 和 `[a归档]`/`[a恢复]`；聚焦列表时也可用 `n/t/o/r/a`。
  归档视图可查看并恢复归档会话；按工作区排序会分组显示所有工作区，选择其他工作区的会话会同步切换文件、Git 和工具执行目录。
  聊天中也可以用 `/session rename <标题>`、`/session archive` 和 `/session unarchive`。
- `对话`（`Alt+I`）在中间显示消息和输入栏。
- `目录`（`Alt+E`）在右侧浏览文件。点击或按 `Enter` 进入目录或打开 UTF-8 文本、Markdown 和代码。
  文件预览和编辑都在当前文件面板内完成，不会自动全屏或遮盖其他面板。预览按 `v` 进入内置编辑，`Ctrl+S` 保存、`Esc` 返回预览。
  超过 128 KiB 或非 UTF-8 文件仅支持预览。
  选中普通文件后，文件面板右下角显示 `[↑ 上传] [↓ 下载]`：上传调用 `rz` 把文件接收到当前目录，下载调用 `sz` 发送选中的文件。
  两者使用 ZMODEM（需安装 lrzsz 且终端支持 ZMODEM），传输期间暂停 TUI，结束后恢复并刷新列表。
  目录中支持 Vim/yazi 风格按键。`h` 返回上级，`l` 进入目录或打开文件，`j/k` 上下移动，`g/G` 跳到首尾，
  `/` 只过滤当前目录的文件名，输入关键词后按 `Enter` 直接打开匹配文件，`Esc` 取消，`q` 关闭目录面板。
  `Ctrl+U/D` 半页上下翻，`Ctrl+B/F` 上下翻一页。
  `Ctrl+Shift+F` 才执行工作区全文搜索，结果显示文件和命中行号。
- `Git`（`Alt+G`）在右侧按目录列出变更。`s` 切换未暂存和已暂存，选中文件查看 diff，未跟踪文件打开内容。
- `子代理`（`Alt+A`）显示子任务描述、模型、实时阶段、结束状态和用量。
- `设置`（`Alt+P`）打开常用设置，包括默认模型、API Base URL、HTTP(S) 代理和目标评估模型。
  设置保存到 TUI 私有配置，API Key 不会写入该文件。命令行显式参数和会话模型覆盖仍优先。
- `终端`（`Alt+J`）在对话框下方打开终端，默认是当前工作区的 shell（远程工作区时是远端 shell）。
  `/ssh 账号@主机` 连到任意 SSH 主机（可补全 `~/.ssh/config` 里的主机），`/ssh local` 回到工作区终端。
  密码、主机指纹在终端里直接应答。焦点在终端时，除定位面板的键和最大化外，其余按键（含 `Ctrl+C`、`Esc`）都交给终端里的程序；
  隐藏面板不会结束 shell，退出后按 `Enter` 重新打开。终端里的命令是你自己敲的，不经过沙箱和审批。

面板之间的竖线可以拖动，聊天区自动填充剩余宽度，右侧面板始终贴住最右边缘；调整宽度会在退出 TUI 时保存。
每个工作区分别保存会话、面板开关、目录位置、暂存区视图、草稿和面板尺寸。
再次运行 `xsgent tui` 会恢复上次状态。使用 `xsgent tui --new` 可以跳过恢复并新建会话。

文件和 Git 面板中 `r` 刷新，`Esc` 返回列表或上级目录，在根目录返回输入框。预览最多显示前 128 KiB。

`Ctrl+C` 中断当前回合；空闲时有草稿先清空，空输入在 2 秒内连按两次 `Ctrl+C` 退出（首次提示确认），也可用
`Ctrl+Q` 或 `/exit` 退出。每次工具调用与结果合并为一行，命令输出和系统提示也默认单行；折叠时显示
`… +N 行 (Ctrl+O 展开)`，按 `Ctrl+O` 可一次展开/收起当前对话里的全部工具输出与长提示（Web 共用同一快捷键），
也可点击单条展开或收起详情，支持 `git diff` 红绿高亮和 `read_file` 语法着色；长改文件默认显示前 120 行，
`Ctrl+O` 展开完整内容。审批弹窗以单层圆角卡片展示 JSON 参数着色与 `write_file` 的 +N/-M 行 diff 预览。
行模式（`chat` / `run` / `resume`）保持不变。实现取舍见
[设计稿 0002](docs/designs/0002-tui.md)、[决策 0017](docs/decisions/0017-tui-ui-redesign.md) 与
[决策 0024](docs/decisions/0024-ctrl-o-expand.md)。

### Web 界面

```bash
xsgent web                              # 本机使用，自动打开浏览器
xsgent web --no-open --port 3090        # 换端口；--port 0 自动选空闲端口
xsgent web --no-open --host 127.0.0.1 --host 192.168.1.10   # 同时监听本机与内网地址（--host 可重复）
```

把 TUI 搬到浏览器：同样的会话、流式对话、斜杠命令、审批、目录、Git、子代理、设置、远程工作区与终端，
和 TUI 共用会话文件、设置与键位。回合在服务端运行，关掉网页不会中断；重新打开会恢复完整画面和待处理的审批。
手机宽度下一次显示一个面板。网页还可以直接编辑、上传、下载文件（远程工作区只能查看和下载，下载上限 32 MB）。

- **下载**：目录面板每一行悬停出现下载按钮（目录打成 zip，不含 `.git` 与软链接，上限 20 000 个文件 / 2 GiB）；
  对话里提到的工作区文件（行内代码、相对链接）和读写文件的工具行后面也有；代码块可以存成文件，
  整条回答可以存成 Markdown。`/download [序号|路径]` 三端通用：网页走浏览器，TUI 与行模式走 ZMODEM 的
  `sz`（终端不支持时 20 秒内自动取消，不会卡住）。
- **终端面板**：一个面板只连一处——顶栏切换“本机 / SSH”，SSH 先选主机再连接；要同时用两边就开两个面板。
  支持查找（Ctrl+Shift+F）、网址可点、重新打开。
- **布局**：“分屏与布局”菜单里的“设为默认布局”把当前面板的排布、方向和大小记为默认，“恢复默认布局”回到它。

在交互终端启动时打印带短期票据的配对链接，5 分钟内可用一次，登录后换成 Cookie。作为服务运行时不打印票据。链接失效后，可在登录页输入 `~/.xsgent/web-token` 中的长期令牌；不再接受 URL 中的长期令牌。删除令牌文件并重启即可让所有设备重新登录。
**能登录网页就等于能在这台机器上执行命令**，默认只监听本机。监听其他地址时请用可信网络，或加
`--tls-cert` / `--tls-key` 启用 HTTPS。不要让 TUI 和网页同时在同一个会话里跑回合。

需要常驻时建 systemd 用户服务 `~/.config/systemd/user/xsgent-web.service`，再执行
`systemctl --user enable --now xsgent-web`（`loginctl enable-linger` 后无需登录也会随开机启动）：

```ini
[Unit]
Description=xSgent Web
StartLimitIntervalSec=0

[Service]
ExecStart=%h/.local/bin/xsgent web --no-open --cwd %h/develop --host 127.0.0.1 --host <内网地址>
Environment=LANG=zh_CN.UTF-8
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Restart=always
RestartSec=5
TimeoutStopSec=30
KillMode=mixed

[Install]
WantedBy=default.target
```

API key 写在 `~/.xsgent/config.toml` 里，服务可以直接读到。更新代码后要执行 `systemctl --user restart xsgent-web`，
正在运行的回合会被中断。其他设备连不上时先检查防火墙，例如
`sudo ufw allow from 192.168.1.0/24 to any port 5080 proto tcp`。

设计取舍见[决策 0019](docs/decisions/0019-web-ui-and-terminal.md)。

### 可选 HTTP 服务（L0/L1 示例）

`xsgent-service` 是一个独立的 FastAPI + SSE 参考服务（不替换 `xsgent web` 的会话中枢），安装可选依赖后启动：

```bash
uv sync --extra service
xsgent-service                                   # 默认 127.0.0.1:8000，可用 XSGENT_SERVICE_HOST/PORT 修改
docker compose -f deploy/docker-compose.yml up --build   # app + Redis + MySQL
```

- `POST /v1/tools/batch`：并发执行一批异步工具（默认最多 20 并发，单调用超时），单个失败或超时不影响
  其他调用，结果带统一三分类 `retryable / non_retryable / needs_human`（`src/xsgent/errors.py`、
  `src/xsgent/agent/parallel.py`）。
- `POST /v1/chat/stream`：SSE 流式对话（`delta / reasoning / usage / cost / done / error`）；带
  `idempotency_key` 时命中 Redis（`XSGENT_REDIS_URL`）或内存缓存后重放，不重复调用模型。
- `POST /v1/chat/structured`：按 JSON Schema 校验结构化输出，校验失败把错误反馈给模型重试，最多
  `structured_max_attempts` 次（默认 3）。
- `GET /v1/usage`：最近用量台账；配置 `XSGENT_MYSQL_HOST/PORT/USER/PASSWORD/DATABASE` 时写入 MySQL，
  未配置时退回进程内记录。`GET /healthz` / `GET /readyz` 用于健康检查。

费用按每个模型的每百万 Token 价格折算（未配置时不猜价格）：

```toml
# ~/.xsgent/config.toml
max_parallel_tools = 20        # 并发工具上限（env: XSGENT_MAX_PARALLEL_TOOLS）
structured_max_attempts = 3    # 结构化输出最多尝试次数（env: XSGENT_STRUCTURED_MAX_ATTEMPTS）

[pricing.gpt-4o-mini]
input_per_million = 0.15
output_per_million = 0.60
cached_input_per_million = 0.075
currency = "USD"
```

`/stats` 与 `run --output-format json` 会显示估算费用；`xsgent run --output-schema schema.json "..."`
要求最终回答是符合给定 JSON Schema 的 JSON，不合法时反馈模型修正并受重试上限约束。
模型请求本身仍受 `max_turns`、`llm_max_retries`、`llm_timeout_seconds` 约束。
实现与边界见[决策 0023](docs/decisions/0023-l0-l1-gaps.md)，学习路线存档见
[docs/learning/agent-knowledge-stack.md](docs/learning/agent-knowledge-stack.md)。

### 联网搜索 web_search 与网页抓取 web_fetch

默认不强制要求单独配置 `[web_search]`：若模型来源中存在主机名严格为 `api.deepseek.com` 且已填密钥的来源，会自动按 `provider = "deepseek"` 启用 `web_search` 与 `web_fetch`（可用 `enabled = false` 或 `XSGENT_WEB_SEARCH_ENABLED=0` 强制关闭）。也可通过 `~/.xsgent/config.toml` 的 `[web_search]`、Web 设置界面（保存至 `~/.xsgent/web-search.json`，`config.toml` 只读优先）或环境变量配置。两个工具均为只读免审批，可与其他只读工具并发执行，远端工作区下也由本地发起请求。

- **`deepseek`（默认直连）**：`POST {base_url}/v1/tools/search` 与 `/fetch`（默认 `https://api.deepseek.com`），Bearer 鉴权，不消耗模型轮次；严格校验响应、单实例 5 QPS 限速（仅 Search API）。
- **`deepseek-official`（原生模型通道）**：Anthropic 兼容 `POST {base_url}/anthropic/v1/messages` + `web_search_20250305` 服务端工具，支持独立 `model`（默认 `deepseek-v4-flash`，每次搜索额外消耗一次模型轮次）；只解析结构化 `web_search_tool_result` 块。
- **其他搜索提供方**：兼容 `tavily` / `brave` / `serper` / `searxng`（仅注册 `web_search`，不注册 `web_fetch`）。
- **多查询并发**：`web_search` 支持 `queries`（1–`search_max_queries`，默认 10 条）并发扇出与部分成功返回（显式列出失败查询及原因，仅全部失败才报错），保留单 `query` 兼容。
- **隔离裁剪（`web_digest`）**：超阈值（默认 3000 字符）的搜索候选与长 `web_fetch` 正文先 `redact()` 脱敏并留底到 `out-N`，再经无工具单轮 Micro-Fork 按问题抽取（模型走 `[aux_models].web_digest` / `XSGENT_WEB_DIGEST_MODEL`，未配置跟随主模型）；URL/标题/日期一律由代码按 ID 回填，失败或未缩短自动回退确定性裁剪。
- **可选异步回注（`wait=false`）**：`web_search` 与 `web_fetch` 默认 `wait=true` 同步返回；显式传 `wait=false` 时立即返回 `job_id`（`web-N`）与 `status: "running"`，完成后经 `InboxEnvelope(kind="web_result")` 热注入回发起方信箱（Trunk 回 Trunk、子分支仅回自身信箱；回合收尾时自动等待在飞任务；失败必回注并按 `request_id` 隔离过期回合结果；受 `max_inflight_async` 限制）。

```toml
# ~/.xsgent/config.toml
[web_search]
provider = "deepseek"              # deepseek | deepseek-official | tavily | brave | serper | searxng
# source = "default"               # 可选：复用指定模型来源的密钥/端点 origin
# api_key = "sk-..."               # 也可用 DEEPSEEK_API_KEY / TAVILY_API_KEY / BRAVE_SEARCH_API_KEY / SERPER_API_KEY
# base_url = "https://api.deepseek.com"  # deepseek-official 默认 https://api.deepseek.com/anthropic/v1；searxng 必填
# fetch_base_url = ""              # 可选：覆盖 Fetch API 地址
# model = "deepseek-v4-flash"      # 仅 deepseek-official 生效，与聊天模型独立
# max_tokens = 4096                # 仅 deepseek-official（1–32768）
# max_uses = 5                     # 仅 deepseek-official（1–20）
max_results = 5                    # 1–50（单次工具调用上限仍为 10）
search_max_queries = 10            # 1–10
timeout_seconds = 20               # 0 < t <= 120
requests_per_second = 5            # 仅 deepseek Search API（1–50）
send_original_question = false     # 默认关闭；开启后仅 depth==0 真实用户回合先脱敏再截前 128 字发送
fetch = true                       # 是否注册 web_fetch（仅 deepseek / deepseek-official）
fetch_max_chars = 200000           # 1000–1000000
digest = true                      # 是否启用 web_digest Micro-Fork 隔离裁剪
digest_threshold_chars = 3000      # 500–50000
max_inflight_async = 3             # wait=false 单会话在飞上限（1–10）
# enabled = true                   # 设 false 可强制关闭自动启用

[aux_models]
# web_digest = "deepseek-chat"     # 可选：隔离裁剪模型（未配跟随主模型）
# auto_review = "deepseek-chat"    # 可选：auto 预设的 LLM 评审器模型（未配跟随主模型）

[auto_review]
# enabled = false                  # 实验性 auto 预设的 LLM 评审器；默认关闭
# timeout_seconds = 15             # 评审超时（1–60 秒），失败按 fail-closed 拒绝
```

环境变量遵循 `XSGENT_WEB_SEARCH_<UPPER>`（如 `PROVIDER`、`API_KEY`、`SOURCE`、`BASE_URL`、`FETCH_BASE_URL`、`MODEL`、`MAX_TOKENS`、`MAX_USES`、`MAX_RESULTS`、`MAX_QUERIES`、`REQUESTS_PER_SECOND`、`SEND_ORIGINAL_QUESTION`、`FETCH`、`FETCH_MAX_CHARS`、`DIGEST`、`DIGEST_THRESHOLD_CHARS`、`MAX_INFLIGHT_ASYNC`、`ENABLED`、`TIMEOUT_SECONDS`），另兼容 `DEEPSEEK_SEARCH_BASE_URL`（仅 `deepseek-official`）与 `XSGENT_WEB_DIGEST_MODEL`。所有 provider 均禁止自动跟随 3xx 重定向，错误消息不泄露原始响应体，外部内容固定附加不可信提示。实现见[决策 0025](docs/decisions/0025-web-search.md) 与 [决策 0034](docs/decisions/0034-deepseek-official-web.md)。

## 权限预设

参考 DSH 的思路，权限拆成 `sandbox`（文件写范围）和 `approval`（`ask` / `never`）
两条轴，再打包成三档预设：

| 预设 | sandbox | approval | 阶段 2 下的实际行为 |
|---|---|---|---|
| `read-only` | `read-only` | `ask` | `write_file` 直接拒绝；命令可执行但写入被内核拒绝 |
| `workspace-write`（默认） | `workspace-write` | `ask` | 工作区内与 `/tmp` 可写（普通写不询问）；命令在沙箱中执行；越权需升权审批 |
| `danger-full-access` | `danger-full-access` | `never` | 跳过沙箱与审批并放开路径限制 |
| `auto`（实验性，默认关闭） | `danger-full-access` | `ask` | 每个非只读工具调用由 LLM 评审：low 放行 / medium 审批 / high 拒绝，失败按拒绝 |

权限状态保存在会话日志中（`sandbox/mode`、`approval/policy`，另记
`permission/preset` 审计），恢复会话时可重放；`custom` 表示两条轴的组合不匹配任何
内置预设。`xsgent chat` 里用 `/permission` 查看，`/permission <preset>` 切换。

审批结果封闭为 `allowed-once` / `rejected` / `cancelled` / `unavailable`，只有
`allowed-once` 继续执行；`approval=never` 不询问任何应答者，直接返回 `rejected`；
没有可用审批通道时 fail-closed 为 `unavailable`。每次审批按 `request_id` 写入成对的
`approval/asked` / `approval/decided` 审计事件（不进入模型上下文）。只有真正的终端
才启用 y/n 应答者；非交互 stdin 没有审批通道。

**沙箱行为：** 启动时按平台探测并在进程内缓存结果（Linux 为 `bwrap` → `Landlock`，
Windows 为受限令牌 ACL 后端），启动信息和 `/permission` 会显示当前后端与
enforcement（完整/部分强制执行）。`workspace-write` 下工作区内的 `write_file` 和
`run_command` 写入不再逐次询问；`read-only` 下命令仍可执行（读取宿主文件不受沙箱
限制），但所有文件写入被沙箱拒绝，且**不授予 `/tmp` 写权限**。没有可用后端时，
受约束模式的命令 fail-closed，不会静默无隔离执行。

Linux 上 `/tmp` 的语义随后端不同：`bwrap` 为 `/tmp` 挂载私有 tmpfs，命令退出即消失；
`Landlock` 放行宿主 `/tmp`。沙箱只管文件写：`read_file` 限制在活跃工作区内，
`run_command` 可读宿主文件，网络不在沙箱范围内。`/permission` 会按当前后端说明这些
差异。

模型可同时提供 `sandbox_permissions` 与 `justification` 申请更宽的模式，只有获得
`allowed-once` 才对这个当前调用生效；参数必须成对、理由非空，申请当前或更窄模式是
no-op。`approval=never` 会自动拒绝所有升权申请。`danger-full-access` 仅用于信任环境。
沙箱不隔离网络，也不隐藏进程可见性；额外可写根首期没有 CLI 入口。

**实验性 Auto review（阶段 3，默认关闭）：** 配置 `[auto_review] enabled = true`
（或环境变量 `XSGENT_AUTO_REVIEW_ENABLED=true`）后，`/permission auto` 与
`--permission auto` 才可用；评审模型走 `[aux_models].auto_review`
（`XSGENT_AUTO_REVIEW_MODEL`，未配置跟随主模型）。`auto` 预设固定
`sandbox=danger-full-access` + `approval=ask`，但通过 `tools/pre-execute` waterfall
门控把每个非只读工具调用交给 LLM 评审：`low` 放行、`medium` 走审批（不记忆、不能
被审批规则 allow 或审批记忆绕过）、`high` 拒绝；评审器未启用、超时、输出不合法或
审计写入失败都按 fail-closed 拒绝。只读工具（`read_file`/grep 等）不经过评审直接放行，
因此 `auto` 下读取不受工作区限制；网络仍不在沙箱范围内。评审结果记入
`auto_review/decided` 审计事件与 `tool/executed` 遥测，不进模型上下文。规则表 `deny`
仍优先于评审。若会话已保存为 `auto` 但当前未启用评审器，启动会警告，所有工具都被
fail-closed 拒绝。设计与决策见 [决策 0036](docs/decisions/0036-tool-pipeline-and-auto-review.md)。

设计与实现记录见
[docs/designs/0001-sandbox-and-approval.md](docs/designs/0001-sandbox-and-approval.md)、
[docs/decisions/0010-sandbox-stage-2.md](docs/decisions/0010-sandbox-stage-2.md)
和 [docs/decisions/0036-tool-pipeline-and-auto-review.md](docs/decisions/0036-tool-pipeline-and-auto-review.md)
（阶段 1、阶段 2 均已实现；阶段 3 为实验性、默认关闭）。

## 终端输出与名称

- 助手文本按 Markdown 块渲染（标题、列表、代码围栏、行内强调等）。收齐的块/闭合的
  代码围栏在流式输出中立即可见；还没收尾的最后一块在工具调用、用量输出或回合结束时
  补渲染。代码围栏要等闭合后整体渲染，因此长代码块不会逐 token 出现。
- 工具结果默认只显示前 3 行（最多 300 字符），超出时提示还有多少行/后续省略；
  完整结果仍会回传给模型。
- Token 用量使用 K/M/B 等递进单位（例如 `17165` 显示为 `17.2K`）；每次输出按
  “模型/权限”一行、“本次用量”和“累计用量”两行对齐排版，`/session` 也会显示模型和名称。
- 聊天双方名称默认助手 `xSgent`、用户 `user`。可通过配置文件 `agent_name` / `user_name`、
  环境变量 `XSGENT_AGENT_NAME` / `XSGENT_USER_NAME` 或 CLI 选项
  `--agent-name` / `--user-name` 设置；`xsgent chat` 里用 `/name` 查看，
  `/name user <名字>`、`/name agent <名字>` 修改（作用于当前会话并保存为全局默认；
  其他已有会话不变，`--user-name` / `--agent-name` 只管当次会话）。
- 全局身份设定：TUI 设置页（`Alt+P`）的「身份」分页可修改用户名/助手名，保存到
  `~/.xsgent/identity.json`（优先级：环境变量 > identity.json > config.toml），新会话默认采用，
  并同步到当前会话；设了名字后欢迎卡片会显示「你好，<名字>」。同页还能编辑
  `~/.xsgent/SOUL.md`（助手人设与语气）和 `~/.xsgent/USER.md`（关于你的信息），两者每轮
  重新读取并注入系统提示词（各最多 8000 字符），清空即删除。Web 对话界面点头像打开的
  「身份与角色设定」弹窗里，两份人设正文下方提供通用设定示例（基础资料、回复偏好、回答风格、
  做事原则等），点击即可插入对应段落，保留已有内容，再按自己的情况修改。
- 名称写入会话日志（`identity/user` / `identity/agent` 事件），恢复会话沿用，
  `/clear` 继承当前名称。设计记录见
  [docs/decisions/0007-ux-rendering-and-names.md](docs/decisions/0007-ux-rendering-and-names.md)。

## 安装与运行数据

命令名、Python 包名和环境变量前缀统一为 `xsgent` / `XSGENT_`；聊天里默认显示名仍是
助手 `xSgent`、用户 `user`。

### 当前用户开发安装

在仓库根目录执行以下命令。需要 uv 和 Python 3.12 或更高版本，uv 可按需下载解释器。

```bash
uv tool install --editable .
uv tool list
(cd /tmp && xsgent --help)
```

uv 为当前用户创建独立工具环境，和仓库的 `.venv` 分开。用 `uv tool dir` 查看环境根目录，
用 `uv tool dir --bin` 查看命令目录（Linux 默认 `~/.local/bin`）。若命令目录未加入
`PATH`，执行 `uv tool update-shell` 后重新打开终端。

在其他项目目录运行 `xsgent` 时，工作目录保持不变，Python 从本仓库的 `src` 加载代码。
修改 Python 源码后重启命令即可生效。修改依赖、命令入口或移动仓库后，在仓库根目录执行
`uv tool install --reinstall --editable .`。删除仓库前用 `uv tool uninstall xsgent` 卸载。

旧版手工安装使用 `~/.xsgent/venv`。若 `~/.local/bin/xsgent` 已被占用，先用
`ls -l ~/.local/bin/xsgent` 确认它指向 `~/.xsgent/bin/xsgent`，再执行
`uv tool install --force --editable .` 替换入口。保留旧环境时，可在卸载 uv 工具后用
`ln -s ~/.xsgent/bin/xsgent ~/.local/bin/xsgent` 恢复旧入口。

### 打包安装

```bash
scripts/package.sh              # 生成 dist/xsgent-<版本>.tar.gz
scripts/package.sh --install    # 打包并装到本机
```

把压缩包拷到其他机器，解压后运行 `./install.sh`（需要 uv，并能访问 PyPI 下载依赖；依赖版本与 `uv.lock` 一致）。
可选组件写在后面，例如 `./install.sh cpp,langs`。重复运行即升级，`~/.xsgent` 里的配置和会话不受影响。

打包安装的是代码快照，会替换上面的 `--editable` 安装：之后改源码要重新打包才生效，想换回来再执行一次
`uv tool install --force --editable .`。

### Windows 桌面端（exe 安装包）

在 Windows 上构建（建议使用 PowerShell 7；只有系统自带的 5.1 也能构建，脚本开头会提示升级）：

```powershell
pwsh -NoProfile -File scripts\build-windows.ps1
pwsh -NoProfile -File scripts\build-windows.ps1 -SkipInstaller   # 只生成免安装目录版
```

产物在 `dist\windows\`：`xSgent\xSgent.exe`（免安装目录版）与 `xSgent-Setup-<版本>.exe`。
安装包按当前用户装到 `%LOCALAPPDATA%\Programs\xSgent`，无需管理员，可选创建桌面快捷方式和
开机自启（`--minimized`，新装默认不勾选，升级时保留已有设置）。安装或卸载前会检测
xSgent 是否正在运行（桌面壳、后台服务或 `xsgent-cli.exe`）：
交互模式会弹窗确认，点“确定”结束这些进程并等待退出后继续，点“取消”中止操作（不会强装）；
静默安装/卸载（`/S`）自动确认结束。安装前若检测到系统只有 Windows PowerShell 5.1，会提示建议先升级
PowerShell 7（`winget install --id Microsoft.PowerShell`），可选择继续安装。

首次运行在后台挂起本地 Web 服务（独立子进程，关掉浏览器或窗口不影响正在跑的回合），并用
系统浏览器打开 `http://127.0.0.1:<端口>/?ticket=...`；首次还没配置 API key 时也会先打开
界面，可在网页“设置”里添加模型来源。再次运行不会重复起服务，而是直接唤出
界面。托盘菜单可打开界面、复制访问地址、重启后台服务、打开数据目录或退出（退出会停止后台
服务）。`--window` 改用 WebView2 原生窗口（缺少运行时自动退回浏览器），`--minimized` 只挂
服务与托盘。运行数据在 `~/.xsgent/desktop/`，卸载保留 `~/.xsgent` 里的配置和会话。设计记录见
[docs/decisions/0029-windows-desktop-packaging.md](docs/decisions/0029-windows-desktop-packaging.md)。

### Shell 补全

xsgent 使用 Click 自带的补全协议，安装后把补全脚本接入 shell（每个 shell 配置只需一次）：

```bash
# bash（~/.bashrc）
eval "$(_XSGENT_COMPLETE=bash_source xsgent)"

# zsh（~/.zshrc）
eval "$(_XSGENT_COMPLETE=zsh_source xsgent)"

# fish（~/.config/fish/config.fish）
_XSGENT_COMPLETE=fish_source xsgent | source
```

支持补全子命令、选项、`--permission` 预设、`--cwd` 路径，以及 `resume <id>`、
`--session`、`--resume` 的会话 id（只读会话目录，不解析会话内容）。
交互模式里 `/permission`、`/name` 等斜杠命令也支持 Tab 补全。

bash 也可以借助 bash-completion 按需加载，而不是每次启动 shell 都执行一次 xsgent：

```bash
_XSGENT_COMPLETE=bash_source xsgent > ~/.local/share/bash-completion/completions/xsgent
```

注意：按 Tab 时 shell 会重新启动一次 xsgent 来取候选，因此补全延迟约等于一次
`xsgent` 的 Python 启动时间（当前约 0.8 秒，因为入口导入了全部依赖）。

### 平台支持（Windows）

- `run_command` 在 POSIX 上走 `bash -c`，在 Windows 上走 `%COMSPEC% /d /s /c`
  （默认 `cmd.exe`）；模型会从系统提示词和工具描述里得知当前 shell 方言。
- **Windows 沙箱后端（`windows-acl`，partial）**：每次命令由 helper 派生
  `WRITE_RESTRICTED` 受限令牌、降为 Low 完整性，并用 NTFS ACL 只给工作区、额外可写根
  和每次运行创建的私有临时目录授予 capability SID 写权限；所有写入和删除都要求同时
  通过普通检查与 capability SID 检查，目录完整性标签在命令结束后恢复为 Medium。
  命令进程放进 `KILL_ON_JOB_CLOSE` 的 Job Object，helper 退出或超时被杀时残留子进程
  一并终止。
  - `workspace-write`：工作区与 `%TEMP%\xsgent-sbx-*` 私有临时目录可写，越界写入和
    删除返回 `command-write-denied` 标记；`read-only` 下命令可执行但所有写入被拒绝。
  - 与 Linux 后端一样**只限制写**，不限制读取和网络；enforcement 为 `partial`：硬链接
    别名、所有用户可写的 Low 标签目录等边界可能绕过。工作区会留下一个指向不存在
    会话 SID 的持久 ACE（下次复用，避免反复遍历目录树）。
  - 超时强杀或异常退出时可能残留 `%TEMP%\xsgent-sbx-*` 目录；正常结束会清理。
- macOS 等其它平台暂无 OS 沙箱后端，受约束模式下 `run_command` fail-closed，需要
  单次升权到 `danger-full-access`，或改用 WSL / Linux。
- 超时命令在 Windows 上用 `taskkill /T /F` 终止整棵进程树；Windows 自带 Python 没有
  `readline` 模块，输入历史与斜杠命令补全会自动降级为不可用。
- 设计记录见 [docs/decisions/0011-windows-adaptation.md](docs/decisions/0011-windows-adaptation.md)
  与 [docs/decisions/0013-windows-acl-sandbox.md](docs/decisions/0013-windows-acl-sandbox.md)。

### 运行数据

配置和会话默认保存在 `~/.xsgent/` 下，独立于 uv 工具环境。

```text
~/.xsgent/
├── config.toml       # 配置文件
├── sessions/         # 会话 JSONL
└── history           # 聊天输入历史
```

运行数据根目录可以用环境变量 `XSGENT_HOME` 覆盖（测试和临时
环境使用）。旧版 `~/.config/gent`、`~/.local/share/gent`、`~/.local/state/gent`
里的配置、会话和历史已迁移到 `~/.xsgent/`，旧的 XDG 路径不再读取。

## 配置

优先级：环境变量 > 配置文件 > 默认值。空环境变量不覆盖下一级。

| 配置项 | 环境变量 | 配置文件键 | 默认值 |
|---|---|---|---|
| API key | `XSGENT_API_KEY`（回退 `OPENAI_API_KEY`） | `api_key` | 必填 |
| Base URL | `XSGENT_BASE_URL`（回退 `OPENAI_BASE_URL`） | `base_url` | `https://api.openai.com/v1` |
| 模型 | `XSGENT_MODEL` | `model` | `gpt-4o-mini` |
| 上下文预算（估算 Token） | `XSGENT_MAX_CONTEXT_TOKENS` | `max_context_tokens` | `128000` |
| 压缩后保留的最近原文量 | `XSGENT_COMPACT_KEEP_TOKENS` | `compact_keep_tokens` | `15000` |
| 单个目标最多自动推进轮数 | `XSGENT_GOAL_MAX_ROUNDS` | `goal_max_rounds` | `10` |
| `/goal` 评估器模型 | `XSGENT_JUDGE_MODEL` | `judge_model` | 空（用主模型） |
| 项目指令清洗阈值（估算 Token） | `XSGENT_INSTRUCTIONS_CLEAN_THRESHOLD` | `instructions_clean_threshold` | `4000`（`0` 关闭） |
| 项目指令清洗模型 | `XSGENT_INSTRUCTIONS_CLEAN_MODEL` | `instructions_clean_model` | 空（用主模型） |
| 子代理最大嵌套深度 | `XSGENT_MAX_SUBAGENT_DEPTH` | `max_subagent_depth` | `1` |
| 同时活跃的子代理上限 | `XSGENT_MAX_ACTIVE_SUBAGENTS` | `max_active_subagents` | `4` |
| 单次子代理超时（秒） | `XSGENT_SUBAGENT_TIMEOUT_SECONDS` | `subagent_timeout_seconds` | `600` |
| 助手名称 | `XSGENT_AGENT_NAME` | `agent_name` | `xSgent` |
| 用户名称 | `XSGENT_USER_NAME` | `user_name` | `user` |
| 模型选择器 | —（仅配置文件的 `[[model_picker]]` 数组） | `model_picker` | 空 |
| MCP 服务器 | —（仅配置文件的 `[mcp_servers.<名字>]` 表） | `mcp_servers` | 空 |
| 插件 | —（仅配置文件的 `[plugins.<名字>]` 表） | `plugins` | 空 |

所有运行数据默认放在 `~/.xsgent/`（可用环境变量 `XSGENT_HOME` 覆盖根目录）：
配置文件为 `~/.xsgent/config.toml`，TOML 顶层键：

```toml
api_key = "..."
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini"
max_context_tokens = 128000
compact_keep_tokens = 15000
goal_max_rounds = 10
judge_model = ""   # 留空或删除表示用主模型；例如 "gpt-4o-mini"
# 可选：AGENTS.md 等超过阈值时先经模型清洗再注入（规则保留、其余章节留带行号的索引）
instructions_clean_threshold = 4000   # 0 表示关闭
instructions_clean_model = ""   # 留空表示跟随当前模型
max_subagent_depth = 1
max_active_subagents = 4
subagent_timeout_seconds = 600
agent_name = "xSgent"
user_name = "user"

# 可选：/model 选择器选项（按顺序展示；label 省略时用 model，description 可选）
[[model_picker]]
model = "group/swam[1m]"
label = "swarm · routing group"
description = "via magpie"
```

MCP 服务器同样只从配置文件读取（设计见
[docs/decisions/0018-mcp-client.md](docs/decisions/0018-mcp-client.md)）：

```toml
# stdio 服务器：command + args；stderr 写入 ~/.xsgent/logs/mcp/<名字>.log
[mcp_servers.fs]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "."]
env = { LOG_LEVEL = "info" }        # 可选：额外明文环境变量
env_vars = ["GITHUB_TOKEN"]         # 可选：从当前环境转发的变量名（服务器默认只继承安全白名单）
cwd = "."                           # 可选：相对 --cwd；默认就是 --cwd
trusted_tools = ["read_text_file"]  # 可选：这些工具不逐次审批
# trust = true                      # 可选：整个服务器的工具都不逐次审批
# enabled_tools = ["..."]           # 可选：只暴露这些工具
# disabled_tools = ["..."]          # 可选：不暴露这些工具
# enabled = false                   # 可选：暂时禁用
startup_timeout_seconds = 30        # 可选：启动 + 握手 + 列工具超时
tool_timeout_seconds = 120          # 可选：单次工具调用超时

# Streamable HTTP 服务器：url；token 放环境变量，不写进配置
[mcp_servers.remote]
url = "https://example.com/mcp"
bearer_token_env_var = "REMOTE_MCP_TOKEN"
headers = { "X-Client" = "xsgent" }
```

插件把“某个产品怎么接”的知识（凭据发现、工具分档、使用规范）封装起来，用户只写开关和选项。
内置插件 `openviking`：

```toml
[plugins.openviking]                 # 写了表就是启用；地址/key 按 选项 > OPENVIKING_URL/OPENVIKING_API_KEY > ~/.openviking/ovcli.conf
# url = "http://127.0.0.1:1933"
# account = "default"
# user = "default"
# server_name = "openviking"         # 工具名 mcp__openviking__*
# auto_approve_reads = true          # search/find/read/grep 等只读工具免逐次审批
# privacy_tools = false              # privacy_* 默认隐藏（privacy_resolve 会把明文 token 交给模型）
# admin_tools = false                # ACL/用户管理默认隐藏
# extra_instructions = "..."         # 追加给模型的使用说明
```

第三方插件可以作为 Python 包发布，在 `pyproject.toml` 声明
`[project.entry-points."xsgent.plugins"] <名字> = "pkg.module:PluginClass"`，安装后在配置里
`[plugins.<名字>]` 启用；插件契约见 `src/xsgent/extensions/api.py`。`/plugins` 查看插件状态。

模型来源可以有多个：顶层的 `base_url` + `api_key` 是默认来源，其余写成 `[providers.<id>]`
（或在 TUI / Web 设置的“模型来源”里添加，保存在 `~/.xsgent/providers.json`，仅本人可读）。
其他来源的模型全名是 `<来源 id>/<模型 id>`，`/model` 把所有来源的模型一起列出。

```toml
api = "openai-chat"            # 默认来源的接口形式：openai-chat / openai-responses / anthropic / gemini
reasoning_effort = "high"      # 思考强度：off / minimal / low / medium / high / xhigh / max；不写即 auto

[providers.claude]
api = "anthropic"              # 地址省略时用该形式的官方地址
api_key_env = "ANTHROPIC_API_KEY"
models = ["claude-sonnet-4-5"] # 省略则用接口返回的全部模型

[providers.relay]
name = "公司网关"
base_url = "https://gateway.example/v1"
api_key = "sk-..."
```

`/providers` 查看来源，`/providers test [id]` 测试连通（列模型，再用它的接口形式真正说一句话）；
`/effort [档位|auto|default]` 查看或设置当前会话的思考强度。设计见
[docs/designs/0009-interaction-and-model-sources.md](docs/designs/0009-interaction-and-model-sources.md)。

`[[model_picker]]` 只从配置文件读取；`/model` 会列出带序号、标签和说明的选项，
可用 `/model <序号>`、`/model <标签>` 或 `/model <模型名>` 切换（`/model default` 清除）。
启动横幅与 TUI 状态栏会用「标签（模型 id）」展示当前模型。

API key 只从环境变量或本地配置文件读取，不写进仓库。本地联调时可将 `XSGENT_BASE_URL` 指向 Magpie 网关、`XSGENT_MODEL=group/swam`（见 `docs/decisions/0001-m0-choices.md`）。

## 需求与设计记录

- 需求台账：[docs/requirements.md](docs/requirements.md)（对话中提出的每条需求都记录在这里）
- 设计决策：[docs/decisions/](docs/decisions/)
- 待实现设计：[docs/designs/](docs/designs/)
- 跨平台实施与审核手册：[设计 0033](docs/designs/0033-cross-platform-implementation-review.md)
- 交付、验收与运行时独立审核及修改意见：[设计 0034（F1–F10）](docs/designs/0034-delivery-verification-runtime-audit.md)

## 会话与交互模式（M2）

- `xsgent chat`：交互模式，提示符 `user ›`（名称可配置），输入 `/help` 查看命令；默认新建会话。
  启动时打印紧凑横幅（版本、当前模型及选择器标签、权限、沙箱后端、目录与会话/标题）；
  启用状态行的 TTY 下，每次输入前常驻一行暗色提示（模型、权限、累计用量及
  `/model`、`/permission`、`/help` 快捷键），`run` 与 `--no-status` / 非 TTY 不打印提示行。
  TUI 顶部状态栏常驻版本、标题、模型、权限、沙箱与用量，空闲时 `#hint` 显示快捷键。
- 多行输入：TUI 里 Ctrl+J 换行，或行尾写一个 `\` 再按 Enter（这两种所有终端都能用）；终端能区分时
  Shift+Enter、Alt+Enter 也可以（kitty 键盘协议、xterm 的 modifyOtherKeys；Xshell、SecureCRT、PuTTY
  里这两个键和回车没有区别）。行模式同样支持行尾 `\` 续行。网页里 Shift+Enter、Alt+Enter、Ctrl+J 换行，
  手机上回车就是换行、用发送按钮提交。
- `xsgent run "问题"`：单次任务，同样会创建会话，结束时打印会话 id。
- 输出排版：用户问题以 `user ›` 回显，模型正文前有 `● xSgent`（名称可配置），工具调用/结果缩进显示
  为 `▸ 工具调用` / `↳ 工具结果`，用量是暗色脚注；非终端环境自动退化为纯文本标签。
  设计见 [docs/decisions/0006-terminal-rendering.md](docs/decisions/0006-terminal-rendering.md)。
- 会话选择：`chat` / `run` 支持 `--session <id>`、`--resume <id>`（别名）和
  `-c / --continue`（当前工作目录最近使用的会话），三者互斥；`xsgent resume <id>` 是
  `xsgent chat --session <id>` 的快捷写法。
- `xsgent sessions`：按最近使用时间倒序列出会话，显示自动生成的标题、会话 id、创建时间、
  最新更新时间、消息数、Token 用量（输入/输出/合计）和工作目录。
- 会话标题：底层 id 不变；首次完成一个回合后，用模型对首次对话做一个不超过 30 字符的
  简单总结（失败时退回首个用户问题的截断），写入 `session/title` 事件。`/session`
  也会显示标题、创建时间和最新更新时间。设计见
  [docs/decisions/0008-session-titles-and-metadata.md](docs/decisions/0008-session-titles-and-metadata.md)。
- 斜杠命令：`/tools` 列出工具及当前权限下的处理方式，`/session` 查看会话信息，
  `/permission [预设]` 查看或切换权限，`/model [模型名|序号|标签|default]` 查看或切换当前会话模型
  （配置 `[[model_picker]]` 时展示带说明的可选列表，支持序号/标签/模型名与补全），
  `/compact [关注点]` 把较早上下文压缩为交接摘要，
  `/goal [条件|pause|resume|clear|budget <N>]` 设置或管理长任务目标，
  `/mcp [restart [名字]]` 查看 MCP 服务器状态与工具或重新连接，`/plugins` 查看插件，
  `/clear` 新建会话（继承当前权限、名称与模型指定），`/name` 查看或修改双方名称，`/exit` 退出，
  `/help` 列出命令。
- 长任务目标：`/goal <条件>` 设置一个可判定的完成条件并立即开始推进；每轮结束由独立
  评估调用（不带工具、只读对话记录）裁决 `met` / `not_met` / `impossible`。未达成且
  本轮调用过工具、轮数未到 `goal_max_rounds`、token 预算未用尽时，自动注入续跑消息
  进入下一轮；达到护栏时停止自动续跑（预算用尽标记 `budget_limited`，其余保持
  `active`）。暂停、恢复、清除、改预算分别用 `/goal pause|resume|clear|budget <N>`；
  `resume` 会立即续跑。状态、轮数、本目标用量与最近评估见无参 `/goal` 和 `/session`。
- 子代理（S0 一次性）：模型可调用 `subagent`（`description` + `prompt` + 可选 `model`）
  把独立子任务交给全新上下文的子会话。子代理模型按 `model` 参数 > 父会话 `/model` 覆盖 >
  父级当前模型解析；显式指定的模型与父会话覆盖会写入子会话的 `session/model` 事件，其它模型
  通过按模型名复用/关闭的客户端池创建。子会话有自己的 JSONL（`meta` 记录 `parent_id` /
  `root_id` / `depth` / `label`），不继承父历史与 `/goal`，权限沿用父级快照（只相同、
  不更宽），升权审批带 `[subagent-N]` 来源冒泡到父级应答者。树内共享容量池：默认深度 1、
  同时活跃 4（满了返回 `AGENT_LIMIT_REACHED` 不排队）、单次超时 600 秒。同一回复里的多个
  `subagent` 调用并发执行，只把最终回答作为工具结果回传（≤20000 字符）；父会话记录
  `subagent/started` / `subagent/completed` 事件（含状态、模型、子用量、摘要、错误），
  子用量累计到 `subagent_usage`（`/session` 单独一行展示）。子会话不出现在 `xsgent sessions`
  列表里，但可显式 `xsgent resume <子会话 id>` 查看并继续聊天；在该对话里用
  `/model <模型名>` 可只给这个子会话指定模型（父会话不受影响），`/model default` 清除。
- 会话级模型：任何会话都可以 `/model <模型名>` 覆盖全局默认模型（`XSGENT_MODEL` /
  配置 `model`），写入 `session/model` 事件并随会话重放；`/model` 查看当前模型与来源，
  `/model default` 清除覆盖。`/session`、状态栏、`/compact`、`/goal` 评估器比较及下一次
  请求都按会话有效模型处理；切换只换模型名，仍使用当前 `base_url` 与 API key。
- 上下文压缩：`/compact` 手动触发；历史估算达到预算的 80% 时，Agent 在发请求前
  自动压缩。较早消息由模型写成结构化交接摘要（目标、约束、决策、工作状态、相关文件、
  错误与修复、下一步），最近原文默认保留 15000 Token（且不超过预算的 1/4）。
  检查点以 `compaction` 事件追加到会话文件，原始消息事件不删除；恢复会话时按
  最新检查点的 `boundary` 重放。自动压缩失败只提示一次并回退到请求裁剪。
  设计见 [docs/decisions/0012-context-compaction.md](docs/decisions/0012-context-compaction.md)。
- 会话文件：`~/.xsgent/sessions/<id>.jsonl`，
  一行一个事件（`meta` / `message` / `usage` / `compaction` / `goal` / `goal/cleared` /
  `sandbox/mode` / `approval/policy` / `permission/preset` / `approval/asked` /
  `approval/decided` / `identity/user` / `identity/agent` / `session/title` /
  `session/model` / `subagent/started` / `subagent/completed`），只追加，
  加载时按顺序重放（最后一个 `goal` 快照生效）。
- Token 用量：每次模型调用后打印本次与累计用量，恢复会话后累计值继续累加。
- 上下文：默认预算 128000（启发式估算 Token）。超出时优先丢弃较早轮次，
  再截断/省略工具输出；完整历史仍保留在会话文件里。

当前限制：输入历史通过 readline 保存在 `~/.xsgent/history`，仅终端下启用；
斜杠命令支持 Tab 补全，普通文本没有补全；Token 数是估算值；摘要是有损的，
手动 `/compact` 在历史很短时也会把整段对话压成摘要；会话文件损坏会直接报错；
沙箱不隔离网络，shell 读取范围也不收紧（`read_file` 仍限制在活跃工作区内）。
`/goal` 目前只能在交互模式（`chat` / `tui`）里用斜杠命令设置（`run` 不解析斜杠命令，但恢复的会话里
已有 active 目标时会继续评估/续跑）；评估器只看对话记录、不执行检查命令，条件必须
能用对话里的证据证明；token 预算在回合边界检查，当前轮跑完才停；没有模型侧 goal
工具、墙钟超时与后台 check-in。

## 开发

```bash
uv sync                                  # 创建 .venv 并安装依赖（Python 3.12）
uv run xsgent run "用一句话介绍 TCP 三次握手"  # 运行
uv run pytest -n auto --dist worksteal -q  # 多核并行全量单测
python scripts/verify --level L3 --changed # Git 变更 AST 增量选测 + 并发检查
uv run ruff check .                      # 格式/静态检查
uv run pyright                           # 类型检查
```

### 本地增量测试

`uv sync --locked` 会安装开发依赖 pytest-testmon。在仓库根目录执行，默认 pytest 和 CI 仍跑全量。

```bash
uv run pytest --testmon        # 首次全量建立依赖记录，之后按上次执行过的 Python 代码筛选
uv run pytest --lf             # 重跑上次失败项，无失败记录时默认全跑
uv run pytest --no-testmon     # 临时全量，保留 testmon 缓存，不更新依赖记录
uv run pytest -q               # 提交或提 PR 前全量兜底，与 CI 一致

# 切分支、改 tests/conftest.py、pytest 配置或依赖后，等测试进程退出再重建
uv sync --locked
rm -f .testmondata .testmondata-{wal,shm,journal}  # Bash
uv run pytest --testmon
```

日常改 Python 后跑第一条即可。testmon 按运行时依赖筛选，不能保证覆盖所有受影响测试。
全局 fixture、收集阶段的动态导入、环境变量（如 `XSGENT_HOME`）、外部数据和子进程都可能漏选。
改 `src/xsgent/web/static/` 下的 JS、配置或其他文件输入时直接全跑。分层守卫通过 AST 读取源码，
涉及分层的改动仍须单跑 `uv run pytest -q tests/test_layering.py`。
覆盖率统计请单独全量运行，避免 `--cov` 或 `coverage run` 干扰 testmon 的依赖采集。

## 安全约定

- 默认预设 `workspace-write`：文件工具限定在 `--cwd`（及额外可写根）下；工作区内写入
  由沙箱放行，shell 命令经 bwrap/Landlock 执行，越界写入被内核拒绝并可通过一次性升权申请。
  bwrap 的 `/tmp` 是命令退出即消失的私有 tmpfs，Landlock 放行宿主 `/tmp`；`read_file`
  限制在工作区内，shell 可读宿主文件；网络不在沙箱范围内。
- `read-only` 拒绝 `write_file`，命令仍可执行但写入被沙箱拒绝；`danger-full-access`
  跳过沙箱与审批并放开路径限制，仅用于信任环境。
- 没有可用沙箱后端时，受约束模式的 `run_command` fail-closed；不会静默无隔离执行。
  目前 Linux 提供 bwrap/Landlock，Windows 提供受限令牌 ACL 后端（partial）；macOS 等
  其它平台默认预设的 `run_command` 会明确报错并提示升权或改用 WSL。
- 命令带超时，输出有长度上限。
- MCP 服务器是用户配置的外部进程/远程服务，**不经过 xsgent 沙箱**：非 danger 模式下每次
  调用 MCP 工具都要审批（除非配置 `trust` / `trusted_tools`）；stdio 服务器只继承 SDK 的
  安全环境变量白名单加上配置里显式列出的变量，拿不到 xsgent 的 API key。
- API key 只从环境变量或配置文件读取，不进仓库、不打印。
- 会话文件可能包含敏感内容（包括 `approval/*` 里的命令片段），默认放在 `~/.xsgent/sessions/`，`sessions/` 已在 `.gitignore` 中。

## 学习路线

1. 先实现 M0/M1，对照自己的代码理解 agent 循环到底在做什么。
2. 读 DSH 的 `dsh-agent-loop` 源码，对比它多做了哪些事（上下文管理、工具结果处理、错误恢复）。
3. 把不懂的设计取舍写进 `docs/decisions/`，这是仓库最有长期价值的部分。
4. 需要时再引入 MCP、子 Agent、评测，不要一开始就堆特性。

## 参考

- Model Context Protocol：工具与上下文的开放协议
- DeepSeek Harness（DSH）：TypeScript 实现的 agent harness，可作为参考架构
- OpenAI Codex CLI、Goose：Rust 实现的 CLI agent

## License

待定（建议 MIT）。
