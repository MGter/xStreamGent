# 0008 分层架构重整指导

> 历史重整设计。独立 HTTP 练习服务已按 [0044](../decisions/0044-retire-reference-http-service.md) 退役；现状以 [架构总览](../architecture/00-总览.md) 为准。

日期：2026-12-22（2026-12-24 更新进度）
状态：已完成分层守卫闭环（2026-12-27 更新：S0/S1/S3/S4/S6 已落地，S5 协议已收口，且 `tests/test_layering.py` 中 `KNOWN_R1_DEBT`、`KNOWN_R3_DEBT`、`KNOWN_R4_DEBT` 三张存量债务白名单已全部清零，见提交 `510b027` / 需求 `R-0065`；`cli.py` 进一步瘦身作为常规维护项）。各阶段落地后在第 8 节打勾，并补对应的决策记录。
输入：仓库根目录的 `design.txt`（五层划分、设计目录、三条越界点）。
前置：[设计 0005 扩展体系](0005-extensions-and-plugins.md)、
[决策 0022 第 3 节“内核 + 外壳”](../decisions/0022-pane-layout-and-core-shell.md)。

## 1. 这份文档做什么

`design.txt` 给了分层草图和三条待还的债。本文把它逐条对照代码核实，修正与代码不符的地方，
补上它没列出的越界点，然后给出：模块归属表、依赖规则、五个契约、应用服务层的具体设计、
分阶段迁移步骤和自动化守护。之后做重构、加功能、评审改动，都以这里的规则为准。

一句话目标：**依赖只能向下；每一对相邻层之间只有一个写明的契约；三个前端平等。**

## 2. 对 design.txt 的核对

| design.txt 的说法 | 核对结果 | 依据 |
|---|---|---|
| 内核不 import `tui/`、`web/` | 成立 | `agent/` 下没有任何向上的 import（只有 `agent/experts.py` 的 docstring 提到扩展层） |
| TUI 和 Web 直接 import `cli.py` 的私有函数 | 成立 | `tui/app.py:53`、`web/hub.py:35` 各 import 六个下划线函数；`tui/widgets.py:27` import `_slash_candidates` |
| 设置保存逻辑写了两份 | 成立，实际是三处 | `tui/screens.py:624-627`、`tui/feature_settings.py:265,348,397`、`web/hub.py:1248-1262`；另有 `cli.py:1308` 的 `/name` |
| `config.py` 与 `persona.py` 循环依赖 | 成立 | `config.py:923` 延迟 import `persona`；`persona.py:17` import `config` |
| 内核 ↔ 前端只走 `render.py` 的 `ChatRenderer` | **需修正** | `agent/` 根本不认识 `ChatRenderer`。内核的出口是 `Agent` 构造参数里的 `on_text / on_tool_call / …` 回调和 `agent/approval.py` 的 `ApprovalResponder`；把回调接到 `ChatRenderer` 的是 `cli._run_agent_turn_unlocked`。所以这里其实是两段契约，见第 5 节 C1、C4 |
| 内核 ↔ 扩展只走 `agent/experts.py` | **需补充** | 扩展层还依赖 `agent/tools.py` 的 `Tool`、`ToolRegistry`（`extensions/api.py`、`runtime.py`、`mcp_client.py` 等 6 处）。方向没错，但契约要把这两个类型算进去 |
| `remote/`、`terminal.py` 属于 L0 | **需修正** | `remote/client.py:30-31`、`remote/host.py:22-23` import `agent.sandbox_linux`、`agent.tools`；`terminal.py:27` 又 import `remote`。它们在内核之上 |
| L3 应用服务“目前散在 cli.py、hub.py、screens.py” | 成立，另有命名问题 | 仓库里已有 `src/xsgent/service/`，但它是独立的 FastAPI/SSE 练习服务，不是应用服务层。新层不能再叫 `service` |

design.txt 没提到、这次查出来的越界：

1. **Web 依赖 TUI**（前端依赖前端）：`web/hub.py:66-83`、`web/transcript.py:16,24`、`web/server.py:56`
   import 了 `tui.formatting`、`tui.widgets`、`tui.keymap`、`tui.preferences`、`tui.explorer`、
   `tui.theme`、`tui.remote_screens`。其中 `tui.widgets`、`tui.explorer` 是 Textual 组件模块，
   于是 `xsgent web` 启动时要加载 Textual。
2. **`render.py` 一个文件两种身份**：`ChatRenderer` 协议（契约）和 `TerminalRenderer`（Rich 实现，
   属于行模式前端）在一起，而且 `render.py:24` import 了 `agent.approval`。
3. **`prompt.py`、`project_context.py` 放在包根却属于内核**：`prompt.py:8-9` import
   `agent.permissions`、`agent.sandbox_linux`；`project_context.py:210` 延迟 import
   `agent.fingerprint`；而 `agent/loop.py` 又 import 这两个模块。
4. **`agent/tools.py` 认识远程工作区的具体类**：`agent/tools.py:52`（`TYPE_CHECKING` 下）引用
   `remote.client.RemoteWorkspace`，注册表上有 `self.remote` 字段。运行时不成环，但内核的类型
   依赖了上层的实现。
5. **回合编排在 `cli.py` 里**：`_run_agent_turn`（会话租约、外部改动同步、装配扩展、接回调）
   是三个前端共用的核心流程，却是行模式前端文件里的私有函数。

## 3. 目标分层与模块归属

层号沿用 design.txt，只调整归属。“现在”一列是今天的位置，“目标”是迁移完成后的位置。

| 层 | 职责 | 模块（现在 → 目标） |
|---|---|---|
| **L4 前端** | 把事件画出来、把输入送进去。不含业务规则 | `cli.py`（只留 click 命令、行模式循环、readline）；`render.py` 的 `TerminalRenderer` → `frontends/line/` 或留在 `cli` 侧；`tui/`；`web/` |
| **L3 应用服务** | 斜杠命令、回合编排、会话操作、设置读写、三个前端共用的展示逻辑 | 新包 `src/xsgent/app/`，内容来自 `cli.py`、`web/hub.py`、`tui/screens.py`、`tui/preferences.py`、`tui/formatting.py`、`tui/keymap.py`、`tui/explorer.py` 的非界面部分 |
| **L2 扩展与适配** | 插件、skill、hooks、专家、MCP；远程工作区；PTY 终端 | `extensions/`；`remote/`；`terminal.py` |
| **L1 内核** | agent 循环、工具、会话、权限/沙箱、审批、子代理、蜂群、目标、压缩、提示词 | `agent/`；`prompt.py`、`project_context.py`（先按 L1 对待，S5 再搬进 `agent/`） |
| **L0 基础** | 配置、身份、模型客户端、日志、错误分类、状态词表 | `config.py`、`persona.py`、`llm.py`、`model_catalog.py`、`logs.py`、`errors.py`、`status.py` |
| 层外 | 独立的 HTTP 练习服务，只允许依赖 L0 / L1 | `service/`（不改，文档里注明它不是 L3） |

说明：

- `remote/` 归 L2 而不是 L0，是因为它本质上是“工作区后端的一种实现”，和 MCP 一样是给内核
  接外部能力的适配器；内核通过 C3 契约使用它，不认识它的类。
- `status.py` 没有任何内部依赖，内核和前端都用它，留在 L0。
- 应用服务层的包名用 `app`，避开已有的 `service/`。

## 4. 依赖规则

- **R1 只向下**：模块只能 import 本层和更低层。L4 → L3 → L2 → L1 → L0。
- **R2 不跳过契约**：L4 不直接 import `agent/` 的实现细节来驱动回合；要跑回合、处理命令、
  存设置，一律调 L3。只读取数据类型（`Session`、`ToolCall`、`SandboxMode` 这类）可以直接 import。
- **R3 前端互不依赖**：`tui/`、`web/`、行模式之间不 import。两处都要的东西下沉到 L3。
  唯一例外是 `cli.py` 里启动 TUI / Web 的那两个惰性 import。
- **R4 不跨模块用私有名**：下划线开头的函数不出现在别的模块的 import 里。别人要用，就改成
  公开名并放到它该在的层。
- **R5 内核只认契约类型**：`agent/` 里不出现 `extensions.*`、`remote.*` 的具体类，包括
  `TYPE_CHECKING` 下的。
- **R6 一份状态一个写入点**：`~/.xsgent/` 下每个文件只有一个模块负责写，其余走它的函数。
- **R7 同层通过契约交互**：L2 里 `extensions/`、`remote/`、`terminal.py` 之间的依赖保持现状
  （`terminal → remote`），不再新增。

## 5. 五个契约

| 编号 | 边界 | 契约位置 | 内容 |
|---|---|---|---|
| C1 | L1 → 上层（事件出口） | `agent/loop.py`、`agent/approval.py` | `Agent` 的 `on_text / on_reasoning / on_tool_call / on_tool_result / on_usage / on_notice / on_status` 回调；`ApprovalResponder`；`take_interjections` |
| C2 | L1 ↔ L2 扩展 | `agent/experts.py`、`agent/tools.py` | `ExpertSpec`、`HookRunner`、`HookDecision`、`AgentFeatures`（含 `skill_loader`）；`Tool`、`ToolRegistry`；`Agent(extra_prompt_notes=...)` |
| C3 | L1 ↔ L2 工作区后端 | 新增 `agent/workspace.py` | `WorkspaceBackend` 协议：读写文件、列目录、跑命令、沙箱后端信息。`RemoteWorkspace` 实现它；本机是 `None` 或默认实现 |
| C4 | L3 ↔ L4 | `app/` 的公开函数 + `ChatRenderer` | 见第 6 节。`ChatRenderer` 协议从 `render.py` 拆到 `app/renderer.py` |
| C5 | Web 传输 | `web/hub.py` 的 `{id, op, args}` + 事件 | 已存在；补一份操作与事件清单文档即可 |

扩展的四种外挂方式维持 design.txt 的定义，各自只有一个接入点：

| 方式 | 接入点 | 用户要写的东西 |
|---|---|---|
| skill | `extensions/features.py` 的发现目录 | 一个目录 + `SKILL.md`，零代码 |
| hook | `HookRunner`（实现是 `ShellHookRunner`） | 一条 shell 命令，stdin 收 JSON，退出码表态 |
| MCP | `[mcp_servers.*]` 配置 | 一段配置，工具以 `mcp__<服务器>__<工具>` 注册 |
| plugin | `extensions/api.py` 的 `Plugin` / `PluginContribution` | Python 代码，贡献工具、MCP 服务器、提示词片段 |

新增扩展能力时只给这四个接入点加字段，不开第五条路。

## 6. 应用服务层（`src/xsgent/app/`）的设计

```text
src/xsgent/app/
  renderer.py     ChatRenderer 协议（从 render.py 拆出）
  turns.py        run_turn：租约、外部改动同步、装配扩展与 features、接回调、跑 Agent
  commands.py     斜杠命令注册表与分发
  sessions.py     选会话、续接、新建后继会话、改名、归档、fork
  settings.py     设置服务：读快照、校验、保存、通知
  view/           三个前端共用、与界面库无关的展示逻辑
    formatting.py   来自 tui/formatting.py（diff 识别、change_view、参数美化）
    slash_menu.py   来自 tui/widgets.py 的 SLASH_COMMAND_DESCRIPTIONS、build_slash_menu_items
    keymap.py       来自 tui/keymap.py
    files.py        来自 tui/explorer.py 的模块级函数（列目录、搜索、git 状态/日志/diff）
  preferences.py  来自 tui/preferences.py（工作区状态、折叠、主题、last_session）
```

### 6.1 回合编排 `turns.py`

把 `cli._run_agent_turn` / `_run_agent_turn_unlocked` 原样搬过来并改公开名：

```python
async def run_turn(
    settings: Settings, question: str, registry: ToolRegistry, session: Session,
    renderer: ChatRenderer, *, responders=None, extensions=None,
    take_interjections=None, swarm_workers=None, output_schema=None,
) -> str | None: ...
```

一并搬走它依赖的 `_swarm_kwargs`、`_ReasoningFolder`、`_instruction_cleaning`、
`system_prompt_preview`、`_print_permission_warning`、`_sandbox_backend_text`。
这是第一步，因为它不改行为，却能去掉 TUI / Web 对 `cli` 私有名的大半依赖。

### 6.2 斜杠命令 `commands.py`

现状：`cli._handle_slash_command` 是一个 330 行的 `if name == ...` 链；命令名在
`SLASH_COMMANDS`，说明文字在 `tui/widgets.py` 的 `SLASH_COMMAND_DESCRIPTIONS`，补全候选在
`cli._slash_candidates`，`/help` 的文案又手写了一遍。加一个命令要改四个地方。

目标：一张表描述一切。

```python
@dataclass(frozen=True)
class CommandContext:
    settings: Settings
    session: Session
    store: SessionStore
    root: Path
    renderer: ChatRenderer
    provider: SandboxProvider | None
    extensions: ExtensionRuntime | None

@dataclass(frozen=True)
class CommandResult:
    session: Session          # 可能被换成新会话（/clear）
    keep_going: bool = True   # /exit 为 False

@dataclass(frozen=True)
class CommandSpec:
    name: str                                 # "/goal"
    summary: str                              # 菜单与 /help 用的一句话
    usage: str = ""                           # "[条件|pause|resume|clear|budget <N>]"
    handler: Callable[[CommandContext, str], Awaitable[CommandResult]]
    complete: Callable[[CommandContext, str], list[str]] | None = None
    frontends: frozenset[str] = ALL           # 例如 /ssh 只在 tui、web
```

- `COMMANDS: dict[str, CommandSpec]` 是唯一来源；`/help`、补全、TUI 与 Web 的斜杠菜单都从它生成。
- `dispatch(line, ctx) -> CommandResult` 取代 `_handle_slash_command`。
- skill 的 `/<名字>` 调用（`skill_command`）作为表里找不到时的回退，逻辑留在这里。
- 迁移时先建表、让旧函数内部改为查表分发，命令一个个挪成独立 handler，每挪一个跑一遍
  `tests/test_cli.py`。

### 6.3 设置服务 `settings.py`

现状：名字、人设、专家、hooks、停用的 skill 在 TUI 和 Web 各存一遍，校验顺序和“保存后刷新
内存里的 Settings”的处理也各写各的。

```python
@dataclass(frozen=True)
class SettingsSnapshot:
    settings: Settings
    user_name: str; agent_name: str
    env_overrides: dict[str, str]        # 哪些名字被环境变量压住
    soul: str; user_profile: str
    experts: list[ExpertConfig]; hooks: list[HookConfig]
    skills: list[Skill]; disabled_skills: set[str]
    keymap: dict[str, str]

@dataclass(frozen=True)
class SettingsPatch:                     # 字段全部可选，None 表示不改
    ...

def load_snapshot(base: Settings, root: Path) -> SettingsSnapshot: ...
def save(base: Settings, patch: SettingsPatch) -> SaveOutcome: ...
```

- `save` 先全部校验（`check_experts`、`check_hooks`、`validate_keymap`、名字规则），都过了再写，
  避免写了一半报错。
- `SaveOutcome` 带回新的 `Settings` 和要提示用户的话（例如“名字被环境变量覆盖”），前端只负责显示。
- `/name` 命令也调这里的函数，不再直接碰 `persona.update_identity`。
- 前端只做两件事：把快照填进表单，把表单收成 `SettingsPatch`。

### 6.4 身份与 `config ↔ persona` 的环

身份的归属定为：**路径与环境变量名属于配置，读写与提示词拼装属于 persona。**

- 新建 `paths.py`（L0，无内部依赖），放 `xsgent_home()`。`config.py`、`persona.py`、
  `model_catalog.py`、`project_context.py` 都从它取。
- `persona.py` 拆成两半：`identity.py`（只依赖 `paths`：`load_identity / save_identity /
  update_identity`、环境变量名常量）和 `persona.py`（SOUL.md、USER.md、`persona_prompt_note`）。
- `config.py` 顶部正常 import `identity.load_identity`，去掉 923 行的延迟 import。
- 优先级写进文档并用测试钉住：命令行参数 > 环境变量 > `identity.json` > `config.toml` > 默认值。

### 6.5 和“内核 + 外壳”的关系

决策 0022 第 3 节指出 `web/hub.py` 的 `Hub` 已经是事实上的内核进程，而 TUI 是进程内直驱。
本层做完后，`Hub` 里与传输无关的部分（会话打开/关闭、输入排队、审批挂起、子代理查看）就是
`app/sessions.py` + `app/turns.py` 的调用者，TUI 可以改为调同一套 L3 接口。是否再往前走一步、
让 TUI 也经 `/ws` 协议连 Hub，是另一个决策，不在本轮范围；本轮只保证那一步到时候不用再拆代码。

## 7. 越界清单（待还的债）

| # | 越界 | 位置 | 解法 | 阶段 |
|---|---|---|---|---|
| D1 | TUI / Web import `cli` 私有函数 | `tui/app.py:53`、`web/hub.py:35`、`tui/widgets.py:27` | 搬到 `app/turns.py`、`app/commands.py` 并公开 | S1、S2 |
| D2 | 设置保存三处实现 | `tui/screens.py:624`、`tui/feature_settings.py:265,348,397`、`web/hub.py:1248` | `app/settings.py` | S3 |
| D3 | `config ↔ persona` 环 | `config.py:923`、`persona.py:17` | `paths.py` + `identity.py` | S3 |
| D4 | Web 依赖 TUI | `web/hub.py:66-83`、`web/transcript.py:16,24`、`web/server.py:56` | 下沉到 `app/view/`、`app/preferences.py` | S4 |
| D5 | `render.py` 混了协议与实现 | `render.py:24,42,283` | 协议进 `app/renderer.py`，实现归行模式前端 | S1 |
| D6 | `prompt.py`、`project_context.py` 在包根 | `prompt.py:8-9`、`project_context.py:210` | 搬进 `agent/`，旧路径留一版转发 | S5 |
| D7 | 内核类型认识 `RemoteWorkspace` | `agent/tools.py:52,734` | C3 `WorkspaceBackend` 协议 | S5 |
| D8 | `remote/` 用 `agent.tools.ToolError` 等实现细节 | `remote/client.py:30-31` | 只 import C3 与公开错误类型；`remote/host.py` 在远端装配注册表属于正当使用，保留 | S5 |
| D9 | 斜杠命令信息分散在四处 | `cli.py:804,830,1160`、`tui/widgets.py` | `CommandSpec` 表 | S2 |

## 8. 迁移步骤

每个阶段单独一个提交序列，结束时 `uv run pytest`、`uv run ruff check .`、`uv run pyright`
全过，行为不变（除非该阶段写明）。阶段之间可以停，任何时候主干都可用。

- [x] **S0 立规矩**：`tests/test_layering.py` 已落地并升级为全仓 AST 扫描（含函数体内延迟导入与
  `TYPE_CHECKING`）：守护 `LAYER` 表下的 R1（禁止向上依赖）、R3（前端互不依赖，存量已清零）、
  R4（禁止新增跨模块私有导入），并维护只减不增的 `KNOWN_R1_DEBT`（1 条）与 `KNOWN_R4_DEBT`（13 条）。
  同时保留子进程断言 `import xsgent.web.hub; import xsgent.web.transcript` 不触发 `textual`/`cli`/`tui` 加载。
- [x] **S1 回合编排上移**：已建 `app/renderer.py`（`ChatRenderer` / `StepUsageRenderer` /
  `ActivityStatusRenderer` 协议）和 `app/turns.py`（`run_agent_turn`、`run_agent_turn_unlocked`、
  `ReasoningFolder`、`instruction_cleaning`、`preview_notes`、`system_prompt_preview`、
  `print_permission_warning`、`sandbox_backend_text`、`swarm_kwargs`、`handle_slash_command` 等）。
  `tui/app.py`、`tui/screens.py` 与 `web/hub.py` 已全面改从 `app/` 导入（`tui → cli` 依赖清零）。
  `render.py` 与 `cli.py` 保留向后兼容重导出/薄包装（`cli.py` 通过 `llm_cls` / `is_interactive` /
  `unlocked_runner` 保持测试 monkeypatch 兼容）。
- [ ] **S2 斜杠命令表**：部分完成——`app/commands.py`、`app/view/slash_menu.py` 已就位，旧分支
  `_handle_slash_command` 已整体迁入 `app/turns.py`，`cli.py` 约 2,338 行（尚未降到 1,500 行以下）；
  剩余工作：逐个把 `app/turns.handle_slash_command` 旧分支迁入 `CommandSpec` 并继续瘦身 `cli.py`。
- [x] **S3 设置服务与身份**：已新建 `src/xsgent/paths.py`（L0，含 `xsgent_home`、`AGENT_NAME_ENV`、
  `USER_NAME_ENV`），`config.py` 重导出并顶层导入 `persona.load_identity`，`persona.py` 仅从
  `paths.py` 运行时导入，彻底打破 `config ↔ persona` 循环依赖（D3 已清零）。已新建
  `src/xsgent/app/settings.py`（`SettingsSaveRequest` / `save_all_settings`），采用两阶段提交
  （纯内存全量校验 → 全部通过后原子写盘）；`tui/screens.py:action_save` 与 `web/hub.py:op_settings__save`
  已统一切换调用该服务（D2 已清零）。`tests/test_settings_atomic.py` 覆盖校验失败零写入、
  全量落盘与名称优先级（env > `identity.json` > `config.toml` > default）。
- [x] **S4 Web 脱离 TUI**：`tui/formatting.py`、`tui/keymap.py`、`tui/preferences.py` 实现已迁入
  `app/view/formatting.py`、`app/view/keymap.py`、`app/preferences.py`；`tui/explorer.py` 非 UI 函数
  迁入 `app/view/files.py`；`tui/widgets.py` 斜杠菜单迁入 `app/view/slash_menu.py`；
  `shorten_path`、`subagent_state`、`read_file_lexer`、`usage_line`、`close_in_background`、
  `format_count` 迁入 `app/view/display.py`；`sparkline` / `stacked_bar` / `format_stats` 展示渲染
  已迁入 `app/view/stats_view.py`（`app/turns.py`、`tui/widgets.py` 已切换；`agent/stats.py`
  暂留同名兼容实现以保持既有测试兼容）。原 `tui/*` 保留重导出兼容既有测试与内部引用。
  验收：`web/hub.py`、`web/transcript.py` 对 `cli`/`tui` 依赖清零，`commands.assistant_texts`
  已公开并去除 `web/hub.py` 与 `tui/app.py` 上的 `reportPrivateUsage` 忽略注释。
- [ ] **S5 内核收口**：部分完成——已新建 `src/xsgent/agent/workspace.py` 定义 `WorkspaceBackend` /
  `WorkspaceTarget` 协议，`ToolRegistry.remote` 类型已改为 `WorkspaceBackend | None`，清除
  `agent → remote` 直接依赖（D7 已清零）；剩余工作：`prompt.py` / `project_context.py` 迁入
  `agent/`（D6）、清理 `KNOWN_R1_DEBT`（1 条）与 `KNOWN_R4_DEBT`（13 条）。
- [x] **S6 文档归位**：已新建 `docs/architecture/00-总览.md`（分层图、L0–L4 模块归属表、
  R1–R7 规则、C1–C5 契约、`docs/decisions/` 按层索引）并更新 `AGENTS.md` 目录说明。

顺序的理由：S1 最机械、收益最大；S2 依赖 S1 里搬出来的辅助函数；S3 与 S2 相互独立，可以并行；
S4 要等 S2（斜杠菜单的数据来源变了）；S5 碰内核，放最后，前面的层稳定了再动。

## 9. 自动化守护

不引入新依赖，用一个 pytest 文件做静态检查：

- 用 `ast` 扫 `src/xsgent/**/*.py` 的所有 `import`（含函数体内的延迟 import 和
  `TYPE_CHECKING` 下的）。
- 一张 `LAYER` 表把模块前缀映射到层号（第 3 节的表）。
- 断言三条：没有向上的 import（R1）；`tui`、`web` 之间没有 import（R3）；没有 import 别的
  模块的下划线名字（R4）。
- `KNOWN_DEBT` 白名单逐条列出第 7 节的现存越界。白名单里的条目如果已经不存在，测试也要失败
  （逼着同步删除），所以它只会变短。

评审改动时对照的检查单：

1. 新 import 是不是向下的？
2. 是不是在用别的模块的下划线名字？
3. 这段逻辑另一个前端要不要？要的话它应该在 L3。
4. 是不是在往 `~/.xsgent/` 写文件？有没有已经负责这个文件的模块？
5. 新的扩展能力是不是走了四个接入点之一？

## 10. 文档目录

design.txt 建议新建 `docs/design/` 并把决策记录挪进 `90-决策记录/`。这里做两处调整：

- 目录名用 `docs/architecture/`。仓库里已经有 `docs/designs/`（带编号的专题设计稿），
  再加一个只差一个字母的 `docs/design/` 容易放错。
- `docs/decisions/` **不搬**。28 篇决策之间、设计稿、`AGENTS.md` 都按现路径互相引用；
  “按层打标签”改为在每篇开头的元信息里加一行 `层：L1 内核`，并在 `architecture/00-总览.md`
  里放一张按层索引的表。

```text
docs/architecture/
  00-总览.md          分层图、依赖规则（本文第 3–5 节的定稿）、术语表、决策按层索引
  01-基础层.md        配置与优先级、身份与人设、模型客户端、日志
  02-内核/            agent 循环、工具注册表、会话与事件日志、权限与沙箱、审批、
                      子代理与蜂群、目标验收、压缩、检查点
  03-扩展层/
    契约.md           C2、C3：内核只认的数据结构与协议
    plugin.md  skill.md  hooks.md  experts.md  mcp.md
    remote.md         远程工作区（WorkspaceBackend 的实现）
  04-应用服务层.md    命令表、回合编排、设置服务、会话服务
  05-前端/            渲染协议、行模式、TUI、Web（传输与认证、op 与事件清单）
```

`docs/designs/` 继续放“某个功能怎么做”的专题稿，`docs/architecture/` 放“系统现在长什么样”的
常青文档；后者每一篇只描述已经落地的结构，随 S1–S5 逐篇补，不提前写。

## 11. 不在本轮范围

- TUI 改为经 `/ws` 协议连接 Hub（0022 第 3 节的下一步）。
- `agent/loop.py`（1546 行）、`agent/session.py`（1413 行）的内部拆分。它们在层内，不违反
  依赖规则，单独立项。
- `service/` 的去留。
- 任何用户可见行为的变化。
