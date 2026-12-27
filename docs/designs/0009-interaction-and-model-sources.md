# 0009 交互体验与模型来源：详细设计

日期：2026-12-22
状态：全部改动项（A–J）已实现；第 12 节记录验证情况。
前置：[设计 0008 分层架构重整指导](0008-layered-architecture-guide.md)（包名 `app`、文档目录
`docs/architecture/` 两处调整已于 2026-12-22 确认）。

## 1. 改动项总表

| # | 改动项 | 涉及前端 | 状态 | 主要落点 |
|---|---|---|---|---|
| A | 下载工作区里的文件与目录 | Web / TUI / 行模式 | 已实现 | `app/downloads.py`、`app/zmodem.py`、`web/static/js/download.js` |
| B | 终端面板重排（本机 / SSH 二选一） | Web | 已实现 | `web/static/js/terminal.js`、`static/vendor/addon-*.mjs` |
| C | “设为默认布局” | Web | 已实现 | `web/static/js/app.js` |
| D | 多个模型来源 + 汇总模型列表 | 三端 | 已实现 | `config.py`、`model_catalog.py`、`app/providers.py` |
| E | 来源连通性测试 + 多种 API 形式适配 | 三端 | 已实现 | `protocols/`、`llm.py`、`app/providers.py` |
| F | 思考强度 | 三端 | 已实现 | `config.py`、`llm.py`、`protocols/` |
| G | 斜杠命令对照 Claude Code 补齐 | 三端 | 已实现 | `app/commands.py` |
| H | 斜杠命令 Tab 补全补完 | 行模式 / TUI / Web | 已实现 | `app/commands.py` |
| I | 输入框跨行输入 | TUI / 行模式 / Web | 已实现 | `tui/widgets.py`、`cli.py`、`chat.js` |
| J | 活动状态动画 + 每步耗时与上下行 token | 三端 | 已实现 | `status.py`、`render.py`、`tui/`、`web/` |

新代码遵守 0008 的依赖规则：三端共用的逻辑进 `src/xsgent/app/`（L3），不 import 任何前端；
前端之间不互相 import。`app/` 目前的成员：`downloads`、`zmodem`，本稿新增 `providers`、`commands`。

## 2. 下载（已实现）

**规则（`app/downloads.py`，三端共用）**

- 只给工作区里的普通文件和目录；软链接解析后落到工作区外的不给。绝对路径只要在工作区内也认。
- `locate(root, 写法列表)`：对话里的写法 → 真实存在的文件/目录。认 `path:行号`、`path#L3-L9`、
  引号、句末标点、`file://`、`~`（本机）；网址、以 `-` 开头的、工作区根本身不认。
- `plan(root, 路径)`：下载前确认。目录先数一遍：超过 20 000 个文件或 2 GiB 拒绝；跳过软链接、
  `.git`、设备与管道；空目录保留为条目。远程工作区只支持单个文件（≤ 32 MB）。
- `zip_chunks`：流式 zip，一律 deflate（“只存不压 + 数据描述符”的条目 macOS 自带工具读不了），
  已压缩格式用最低级别；≥ 2 GiB 的条目才声明 zip64。
- `mentioned(root, messages)`：历史里助手回答的行内代码与链接、读写文件的工具调用，最近的在前。
- `materialize`：落成本机上的一个文件（目录 → 临时 zip，远端文件 → 临时副本），给 `sz` 用。

**Web**

| 位置 | 做法 |
|---|---|
| 目录面板每一行 | 悬停出现下载按钮（触屏常显）；目录打成 zip；标题栏另有“打包下载此目录” |
| 对话正文 | 行内代码、相对链接经 `files.locate` 成批确认后，后面加一个下载小按钮；相对链接本身也改成下载 |
| 工具行 | `read_file` / `write_file` / `edit_file` 成功后右端有下载按钮（条目带 `file` 字段） |
| 代码块 | 标题栏“下载”：存成 `代码片段.<扩展名>`（纯前端） |
| 整条回答 | 操作栏“存成 Markdown”（纯前端） |

流程：点击 → `files.inspect`（不能下的原因在这里以提示给出）→ 浏览器请求 `/api/download`
（文件 `FileResponse`，目录 `StreamingResponse`）。回合结束、工具写出新文件后重新确认“不存在”的写法。

**TUI / 行模式：ZMODEM（`app/zmodem.py`）**

`sz` / `rz` 不直接接终端，由 `transfer()` 夹在中间转发字节并盯着：

| 情况 | 判定 | 处理 |
|---|---|---|
| 终端不支持 ZMODEM | 握手超时内没收到任何 `ZPAD ZDLE` 帧头（下载 20 s，上传 120 s） | 结束进程，发取消序列，提示“终端可能不支持 rz/sz” |
| 传到一半卡住 | 握手后 60 s 两个方向都没有字节 | 结束进程，提示“没有进展，已取消” |
| 用户不想等 | 握手前按 Ctrl+C | 立即取消 |

结束进程：`terminate`，1 秒后 `kill`。目录面板的上传/下载按钮与 `/download` 共用它；目录先打成 zip。

**`/download [序号|路径]`（三端）**：不带参数列出对话里提到的文件；行模式与 TUI 走 `sz`（TUI 先
`suspend` 让出终端，有任务在跑时拒绝），Web 返回 `{ui: "download"}` 由浏览器下载。

## 3. 终端面板（已实现，Web）

- 一个面板只连一处。顶栏左侧分段开关：**本机**（当前会话的工作区；远程工作区时显示“工作区”）/ **SSH**。
- SSH 没选主机时只显示连接卡片（地址输入 + 最近用过的 + `~/.ssh/config` 里的主机），不显示终端；
  连上后顶栏写明主机，“换一台”回到卡片。要同时用本机和远端：开两个终端面板。
- 状态灯：连接中（黄，脉动）/ 已连接（绿）/ 已结束（红）。面板标题只写去处。
- 查找（Ctrl+Shift+F）、重新打开（文本帧 `{close: true}` 结束 shell，确认后重开）。
- 插件：`web-links`（网址可点）、`unicode11`（中文与表情宽度）、`search`、`webgl`（画线字符不留缝，
  不支持时退回默认渲染），首次打开终端时才加载。16 色 ANSI 配色与界面同色系，对比度下限 4.5。
- TUI 的终端面板本来就是二选一（`/ssh`），不改。

## 4. 默认布局（已实现，Web）

“分屏与布局”菜单：**设为默认布局**（存当前布局树：面板、方向、比例；对话面板不绑定具体会话）→
`localStorage["xsgent:layout-default"]`；**恢复默认布局**回到它；存过之后多一项**清除自定义默认布局**。

## 5. 模型来源（D）

### 5.1 数据

```python
# config.py
API_KINDS = ("openai-chat", "openai-responses", "anthropic", "gemini")
DEFAULT_PROVIDER_ID = "default"

class ProviderConfig(BaseModel):          # frozen
    id: str                    # ^[a-z0-9][a-z0-9_-]{0,31}$，不能是 default
    name: str = ""             # 显示名，空则用 id
    api: str = "openai-chat"
    base_url: str
    api_key: SecretStr | None = None
    api_key_env: str | None = None        # 有值时优先从这个环境变量取密钥
    models: tuple[str, ...] = ()          # 手动指定；空 = 用接口返回的全部
    max_output_tokens: int | None = None  # Anthropic 必填项的取值，默认 8192
    enabled: bool = True
    source: str = "ui"         # "config"：写在 config.toml 里，界面只读；"ui"：界面管理

class Settings:  # 新增
    api: str = "openai-chat"              # 默认来源（顶层 base_url / api_key）的 API 形式
    providers: tuple[ProviderConfig, ...] = ()
    reasoning_effort: str | None = None   # 见第 7 节
```

- 顶层的 `base_url` + `api_key` 是隐含的来源 `default`，行为与现在完全一样。
- 存放：`config.toml` 的 `[providers.<id>]` 表（手写）；界面管理的存
  `~/.xsgent/providers.json`（权限 0600，含密钥）。同 id 时界面的覆盖配置文件的。
- 没有顶层密钥但配了来源也能启动（现在会报“未配置 API key”）；此时默认来源视为未配置，不出现在列表里。
- 密钥只写不读：界面只拿到 `hasKey` 与打码预览（前 5 后 4）；保存时密钥留空 = 沿用原来的。

### 5.2 模型的名字与路由

模型名仍是一个字符串：默认来源写裸名（`gpt-4o`），其余来源写 `<来源 id>/<模型 id>`。

```python
def resolve_model(settings, name) -> ModelRoute   # (provider, model, name)
```

规则：第一个 `/` 之前是已知来源 id（含 `default`）→ 用它，剩下的是模型 id；否则整串交给默认来源
（所以 `deepseek/deepseek-chat` 这种本身带斜杠的模型名照常可用；真撞名时写 `default/…`）。
会话里记的模型名、`judge_model`、子代理的 `model` 参数、专家的 `model` 都走这一条，不用改。
价格与标签先按全名找，找不到按裸模型 id 找。

### 5.3 列模型

| API 形式 | 请求 | 取值 |
|---|---|---|
| openai-chat / openai-responses | `GET {base}/models`，`Authorization: Bearer` | `data[].id` |
| anthropic | `GET {base}/v1/models?limit=1000`，`x-api-key` + `anthropic-version` | `data[].id`，翻页 |
| gemini | `GET {base}/models?pageSize=1000`，`x-goog-api-key` | `models[].name` 去掉 `models/`，只留支持 `generateContent` 的 |

- 每个来源的可用模型 = 手动列表（非空时）否则缓存的接口列表。缓存仍在 `cache/models.json`，
  键为地址（两种 OpenAI 形式）或 `形式|地址`。
- `model_choices(settings)`：`[[model_picker]]` 在前，然后默认来源，再按来源顺序列出其余来源的全名。
  启动后台刷新改为并发刷新所有启用的来源，互不影响。
- `/model`：按来源分组列出；参数可以是序号、全名、标签，或只在一个来源里出现的裸名。

### 5.4 应用服务（`app/providers.py`，三端共用）

```python
def provider_rows(settings) -> list[dict]      # 界面用的只读视图（不含密钥）
def parse_provider(data, existing) -> ProviderConfig   # 校验一条表单；密钥留空沿用 existing 里同 id 的
def save_providers(providers) -> None          # 写 providers.json（唯一写入点）
async def fetch_models(settings, provider) -> list[str]
async def test_provider(settings, provider, model=None) -> ProviderTest
```

校验：id 合法且不重复、`api` 在 `API_KINDS` 里、地址是 http(s)、`api_key_env` 是合法变量名；
全部通过才写文件。

## 6. 连通性测试与 API 形式适配（E）

### 6.1 测试（“测试”按钮、`/providers test [id]`、`/doctor`）

`test_provider` 用表单里**当前的值**（可以还没保存），两步，每步一行结果：

1. 列模型（超时 15 s）：成功 → “模型列表：N 个”；404 → “接口不提供模型列表（不影响使用）”；
   401/403 → 直接判失败并给出服务端原话。
2. 对话（超时 30 s，不重试）：模型取 传入的 > 手动列表第一个 > 接口列表第一个；发一句
   “Reply with the single word: pong”，走真正的适配器，量首个文字到达的时间。没有可用模型名时
   提示填写。

结果 `ProviderTest(ok, summary, steps, models, latency_ms, model)`；`ok` = 对话成功，或没有模型可测但
列表成功。

### 6.2 适配器（`src/xsgent/protocols/`，L0）

内核与会话始终用 OpenAI Chat Completions 的消息与工具格式；适配器只在线上做转换，产出
`TextDelta / ReasoningDelta / TurnComplete`。`openai-chat` 继续走 openai SDK（`llm.py` 现有路径）。

| 形式 | 端点 | 要点 |
|---|---|---|
| openai-responses | `POST {base}/responses` | 开头的 system → `instructions`；工具调用 → `function_call`（不带 `id`）；结果 → `function_call_output`；`store: false` |
| anthropic | `POST {base}/v1/messages`（地址已以 `/v1` 结尾则不重复） | system 单列并打缓存标记；连续的 tool 消息并成一条 user 的 `tool_result`；缺的结果补上；`max_tokens` 默认 8192 |
| gemini | `POST {base}/models/{model}:streamGenerateContent?alt=sse` | `systemInstruction`；工具用 `parametersJsonSchema`；`functionResponse` 数量与顺序对齐；thought signature 在本回合内原样带回 |

共用：请求阶段遇到连接错误、超时、429、5xx 按 `llm_max_retries` 指数退避重试（认 `retry-after`）；
开始读流之后出错抛 `ProtocolStreamError`，由 `LLM.stream_turn` 现有逻辑决定是否重试（还没产出内容才重试）。
`LLM` 持有一个 `state` 字典传给适配器，存只在本回合内有效的东西（Gemini 的 thought signature、
Anthropic 开启思考时的 thinking 块）。用量统一成 OpenAI 语义：`prompt_tokens` 含缓存命中部分。

## 7. 思考强度（F）

- 取值：`auto`（不发任何参数，默认）/ `off` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`。
- 设置：全局 `reasoning_effort`（`config.toml`、环境变量 `XSGENT_REASONING_EFFORT`、设置页）；
  会话可覆盖（像模型一样记在会话事件里）。命令 `/effort [档位|auto]`，不带参数显示当前值。
- 显示：模型名后面带档位（状态栏、Web 的模型按钮、`/status`）。
- 各形式的写法（只在不是 `auto` 时发送，避免不认识这个参数的网关报错）：

| 形式 | off | 其余档位 |
|---|---|---|
| openai-chat | `reasoning_effort: "none"` | `reasoning_effort: <档位>`（`max` → `xhigh`） |
| openai-responses | `reasoning: {effort: "none"}` | `reasoning: {effort: <档位>}` |
| anthropic | `thinking: {type: "disabled"}` | `thinking: {type: "enabled", budget_tokens}`：minimal 1024 / low 4096 / medium 10000 / high 20000 / xhigh 32000 / max 48000；`max_tokens` 至少为预算 + 8192；thinking 块在本回合的工具循环里原样带回 |
| gemini | `thinkingConfig: {thinkingBudget: 0}` | 模型名含 `gemini-3` 用 `thinkingLevel`（minimal/low → low，其余 → high），否则按上表预算写 `thinkingBudget`；同时 `includeThoughts: true` |

服务端不接受某个档位时原样报错（错误信息里带上“可用 /effort auto 恢复默认”）。

## 8. 斜杠命令（G、H）

### 8.1 对照 Claude Code

| Claude Code | xsgent 现状 | 本轮 |
|---|---|---|
| `/clear`（`/reset`、`/new`） | `/clear` | 加别名 `/new`、`/reset` |
| `/resume`（`/continue`） | 只有命令行 `xsgent resume` | **新增** `/resume [序号\|id]` |
| `/branch` | Web 有“从这里分支” | **新增** `/branch [标题]` |
| `/rewind`（`/undo`） | `/rewind <#n>`、`/checkpoints` | 不变 |
| `/rename` | `/session rename <标题>` | **新增** `/rename <标题>` |
| `/export` | 无 | **新增** `/export [文件名]` |
| `/copy [N]` | Web 有复制按钮 | **新增** `/copy [N]` |
| `/exit`（`/quit`） | `/exit` | 加别名 `/quit` |
| `/compact` | 有 | 不变 |
| `/context` | `/stats` 里有上下文构成 | **新增** `/context` |
| `/memory` | 无 | **新增** `/memory`（列出生效的指令与人设文件） |
| `/init` | 无 | **新增** `/init`（生成或更新 AGENTS.md） |
| `/model` | 有 | 按来源分组（第 5 节） |
| `/effort` | 无 | **新增**（第 7 节） |
| `/config`（`/settings`） | TUI / Web 有设置页，没有命令 | **新增** `/config`，别名 `/settings` |
| `/theme` | TUI 18 套配色、Web 深浅色，没有命令 | **新增** `/theme [名字]` |
| `/goal` | 有 | 不变 |
| `/permissions`、`/sandbox` | `/permission` | 加别名 `/permissions` |
| `/hooks`、`/agents`、`/skills` | 设置页里有，没有命令 | **新增** 三个列表命令 |
| `/mcp` | 有 | 不变 |
| `/plugin` | `/plugins` | 加别名 `/plugin` |
| `/status` | 无 | **新增** |
| `/usage`（`/cost`、`/stats`） | `/stats` | 加别名 `/usage`、`/cost` |
| `/doctor` | 无 | **新增** |
| `/tasks`（`/bashes`） | `/jobs` | 加别名 `/tasks`、`/bashes` |
| `/diff` | Git 面板 | **新增** `/diff`（摘要） |
| `/code-review`（`/review`）、`/security-review` | 无 | **新增** 两个提示词命令 |
| `/help` | 有 | 由命令表生成 |
| — | `/providers` | **新增** `/providers [test [id]]`（第 5、6 节） |

不做及原因：`/add-dir`、`/cd`（工作区根与沙箱按会话固定，需要先改沙箱设计）；`/plan`、`/btw`、
`/recap`、`/fork`、`/background`（需要内核支持新的回合形态）；`/terminal-setup`（改为直接修好换行键，见
第 9 节）；`/output-style`、`/statusline`、`/keybindings`（已有设置页）；账号、IDE、集成类命令不适用。

### 8.2 各命令的行为

除特别说明外三端一致：都通过 `ChatRenderer` 输出文本。

| 命令 | 行为 | 行模式 | TUI | Web |
|---|---|---|---|---|
| `/status` | 版本、会话（id、标题、消息数）、工作区（含远程）、模型（来源 / 形式 / 地址 / 思考强度）、权限与沙箱、MCP 与插件数、配置文件位置 | 同 | 同 | 同 |
| `/doctor` | 逐项 ✓/✗：配置文件、密钥、各来源连通（列模型，8 s）、沙箱后端、git、rg、sz/rz、可选语言包、MCP 服务器 | 同 | 同 | 同 |
| `/context` | 系统提示词 / 工具定义 / 历史各占多少估算 token，离上下文预算还剩多少 | 同 | 同 | 同 |
| `/export [文件名]` | 会话导出为 Markdown（提问、回答、工具调用摘要）写到工作区；默认 `xsgent-<标题>-<时间>.md` | 写文件并提示 | 同左，提示可 `/download` | 写文件后自动触发浏览器下载 |
| `/copy [N]` | 复制最近第 N 条助手回答 | OSC 52 | `copy_to_clipboard` | 浏览器剪贴板 |
| `/resume [序号\|id]` | 不带参数列出本工作区最近 10 个会话；带参数切过去 | 换当前会话 | 换当前会话 | 换当前面板的会话 |
| `/rename <标题>` | 同 `/session rename` | 同 | 同 | 同 |
| `/branch [标题]` | 以当前历史新建会话并切过去，原会话保留 | 同 | 同 | 同 |
| `/memory` | 列出生效的项目指令文件（各层 AGENTS.md）与人设文件（SOUL.md、USER.md）、大小、是否被清洗 | 同 | 同 | 同 |
| `/init` | 作为一条提问交给模型：分析代码库，生成或更新 AGENTS.md | 同 | 同 | 同 |
| `/review [范围]`、`/security-review` | 提示词命令：审查未提交的改动（或指定范围）/ 安全审查 | 同 | 同 | 同 |
| `/diff` | `git status --short` 与 `git diff --stat` 摘要（远程工作区在远端执行） | 同 | 同，并提示 Git 面板 | 同，并提示 Git 面板 |
| `/hooks`、`/agents`、`/skills` | 列出已配置的钩子、专家、skill（来源、是否启用） | 同 | 同 | 同 |
| `/config` | 打开设置 | 打印生效配置与文件位置 | 打开设置页 | 打开设置对话框 |
| `/theme [名字]` | 切换配色 | 提示不适用 | 列出 / 切换 18 套配色 | 切换深 / 浅色 |
| `/effort [档位]` | 查看或设置思考强度 | 同 | 同 | 同 |
| `/providers [test [id]]` | 列出模型来源；`test` 做连通性测试 | 同 | 同 | 同 |

### 8.3 命令表（`app/commands.py`）

0008 第 6.2 节的 `CommandSpec` 从本轮开始落地：**新命令全部进表**，旧命令留在
`cli._handle_slash_command` 的分支里，之后逐个迁入。

```python
@dataclass
class CommandContext:
    settings: Settings; session: Session; store: SessionStore; root: Path
    renderer: ChatRenderer; provider: SandboxProvider | None = None
    extensions: ExtensionRuntime | None = None
    frontend: str = "line"            # line / tui / web

@dataclass(frozen=True)
class CommandResult:
    session: Session                  # 可能换成另一个会话（/resume、/branch）
    keep_going: bool = True

@dataclass(frozen=True)
class CommandSpec:
    name: str; summary: str; usage: str = ""
    handler: Callable[[CommandContext, str], Awaitable[CommandResult]] | None = None
    prompt: Callable[[str, Path], str] | None = None     # 提示词命令：返回要交给模型的提问
    aliases: tuple[str, ...] = ()
    complete: Callable[[CompletionContext, list[str], str], list[str]] | None = None

COMMANDS: dict[str, CommandSpec]
def resolve(name) -> str                        # 别名 → 正式名（含旧命令的别名）
async def dispatch(line, ctx) -> CommandResult | None   # 不在表里返回 None，交给旧分支
def prompt_for(name, argument, root) -> str | None      # 提示词命令
def names() -> tuple[str, ...]; def describe() -> dict[str, tuple[str, str]]
def candidates(line, ctx: CompletionContext | None) -> list[str]
```

接线：`cli._handle_slash_command` 开头先 `resolve` 再 `dispatch`；`SLASH_COMMANDS` 保留正式命令名。TUI 与 Web 的
斜杠菜单通过 `command_matches()` 合并正式命令与动态 skill，`/help` 使用 `names()` / `describe()`；提示词命令走现有的 skill 通道（`cli.skill_command`
先问 `prompt_for`）。要界面配合的 `/config`、`/theme`、`/copy` 由 TUI 与 Web 在提交输入时先拦下
（与 `/ssh`、`/download` 同一位置），表里的 handler 是行模式的做法。

### 8.4 Tab 补全（H）

现状（`cli._slash_candidates`，行模式与 TUI 共用，Web 的菜单经 `tui.widgets` 间接用它）的缺口：

1. 只补第一个参数：`/mcp restart <名字>`、`/permission forget <序号|all>`、`/jobs kill <id>` 的第二个
   参数没有候选。
2. 拿不到会话与工作区：`/rewind` 的检查点序号、`/jobs` 的任务号、`/download` 的文件都补不了。
3. 候选不全：`/session` 少 `archive`，`/permission` 少 `forget`，`/swarm` 少 `board` 与 `-n`，
   `/jobs` 少 `kill`。
4. `/<名字>` 可以执行，但行模式补全与 TUI、Web 菜单未完整列出 skill。
5. 新命令与别名都没有候选。

首词由 `command_matches()` 提供有序候选和说明，`candidates()` 提取名称供 readline、Tab 与幽灵提示使用，TUI 与 Web 菜单直接展示同一批条目。正式命令和别名保留其名称，只有无正式命令匹配时才展示别名。`slash_skills()` 为补全和执行选择同一份定义，项目优先于用户、内置和插件。文件式 skill 停用后，同名插件不得接管。`/skills` 可查看停用状态。

候选值保留原始命令名。输入框选中命令首词时追加一个半角空格，光标停在空格后，连续切换不累积空格。参数候选与普通建议原样填入。

参数补全由 `candidates(line, ctx)` 统一负责；`CompletionContext(settings, session, store, root,
extensions)` 各字段可缺，缺什么就少补什么。每个命令一个 `complete(ctx, 已输入的参数, 当前词前缀)`。

| 命令 | 候选 |
|---|---|
| 命令名 | 表内命令 + 旧命令 + skill 名；别名只在没有正式名匹配时出现 |
| `/permission` | 预设、`forget`；`forget` 之后是 `all` 与已记住的审批序号 |
| `/session` | `rename`、`archive` |
| `/mcp` | `restart`；之后是服务器名 |
| `/jobs` | `kill`；之后是后台任务号 |
| `/swarm` | `board`、`-n` |
| `/rewind` | 本会话的检查点 `#n` |
| `/resume` | 本工作区最近会话的序号 |
| `/model` | `default` + 所有来源的模型全名 |
| `/effort` | 各档位 |
| `/download` | 对话里提到的文件，其次是工作区里按前缀匹配的路径 |
| `/theme` | 配色名 |
| `/providers` | `test`；之后是来源 id |
| `/goal`、`/name`、`/remote`、`/ssh` | 同现在 |

接线：行模式的 readline 补全器、TUI 的 `PromptInput`、Web 的 `complete` 操作都把手头的会话与工作区
传进来；`cli._slash_candidates(line, settings, context=None)` 保留为薄封装。

## 9. 输入框跨行输入（I）

### 9.1 现状分析：TUI 确实有问题

`PromptInput` 绑定了 `shift+enter, alt+enter, ctrl+j` 换行。用 Textual 8.2.8 的解析器实测各终端发来的
字节被认成什么：

| 按键 | 终端发来的 | 认成 | 结果 |
|---|---|---|---|
| Ctrl+J | `\n` | `ctrl+j` | 换行 ✓（所有终端） |
| Shift+Enter，终端支持 kitty 键盘协议（kitty、WezTerm、Ghostty、iTerm2、新版 Windows Terminal） | `CSI 13;2u` | `shift+enter` | 换行 ✓ |
| Shift+Enter，xterm 的 modifyOtherKeys | `CSI 27;2;13~` | `shift+\r` | 没有绑定，**无效** |
| Shift+Enter，其余终端（Xshell、SecureCRT、PuTTY、MobaXterm、tmux 里） | `\r` | `enter` | **直接发送** |
| Alt+Enter（多数终端） | `ESC \r` | `enter` | **直接发送**；Xshell、Windows Terminal 还会把它当成全屏 |
| 行尾 `\` 再 Enter | — | — | 不支持 |

结论：不支持 kitty 协议的终端里，唯一能换行的是 Ctrl+J，而界面上哪里都没写；Alt+Enter 和
Shift+Enter 会把写到一半的内容直接发出去。

行模式用 `input()`：没有换行键；粘贴多行在开了括号粘贴的 readline 下能保留。

Web：`Shift+Enter` 换行正常；**手机上没有 Shift**，回车只能发送，写不了多行。

### 9.2 改法

| 前端 | 改动 |
|---|---|
| TUI | ① 行尾是 `\` 时按 Enter：去掉 `\` 换行而不发送（Claude Code 的通用做法）；② 给解析器补两条序列：`ESC \r` → `alt+enter`，`CSI 27;2;13~` → `shift+enter`；③ 输入框占位文字写明“Ctrl+J 或行尾 \ 换行” |
| 行模式 | 行尾 `\` 续行：继续读下一行（提示符 `… `），拼成多行一起提交 |
| Web | 触屏设备（`pointer: coarse`）上回车换行、用发送按钮提交；桌面增加 Alt+Enter、Ctrl+J 换行，提示文字相应调整 |

粘贴：TUI 依赖括号粘贴（现代终端都有）；没有时多行粘贴会逐行提交，这一点不处理，写进说明。

## 10. 活动状态：动画、每步耗时与上下行 token（J）

### 10.1 阶段与文案

状态内核（`status.py`）不变的部分：阶段、计时、审批期间暂停。新增按工具细分的“活动”文案，由工具名
映射（映射表放 `status.py`，三端共用）：

| 活动 | 触发 | 文案 |
|---|---|---|
| 思考 | 请求已发出，还没有正文 | 思考中（推理模型附思考过程的最新一行） |
| 生成 | 正在输出正文 | 生成中 |
| 阅读 | `read_file`、符号 / LSP 查询 | 阅读中 `<文件>` |
| 搜索 | `grep`、`glob`、`list_dir`、`web_search` | 搜索中 `<关键词>` |
| 修改 | `write_file`、`edit_file` | 修改中 `<文件>` |
| 执行 | `run_command` 及后台任务 | 执行中 `<命令开头>` |
| 验证 | `/goal` 评估、命令是测试 / 构建 / lint（`pytest`、`make`、`ctest`、`cargo test`、`ruff`、`pyright` 等开头） | 验证中 |
| 委派 | `subagent`、`swarm` | 委派中 `<专家或标签>` |
| 压缩 | 压缩上下文 | 压缩上下文 |
| 等待审批 | 阻塞在审批 | 等待审批（动画停，计时暂停） |

### 10.2 动画

每种活动一套帧，10 Hz；不支持 Unicode 的终端统一退回 `|/-\`；`prefers-reduced-motion` 与 TUI 的
无动画设置下只留静态符号。

| 活动 | TUI / 行模式（字符帧） | Web |
|---|---|---|
| 思考 | 盲文点阵呼吸 `⠁⠃⠇⡇⣇⣧⣷⣿` 往复 | 三个点依次起伏，文案带一道从左到右的微光 |
| 生成 | 现有的旋转盲文 `⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏` | 光标块闪烁 |
| 阅读 | 一格在 `▱▱▱▱` 里来回扫 | 横线扫描 |
| 搜索 | `◜◝◞◟` 旋转 | 放大镜图标轻微摆动 |
| 修改 | `▁▂▃▄▅▆▇█` 升降 | 铅笔图标书写位移 |
| 执行 | `▹▹▹` 依次点亮 | 三个箭头依次点亮 |
| 验证 | `◴◷◶◵` 旋转，结束时定格 `✓` / `✗` | 圆环转动后变成勾或叉 |
| 委派 | `⇢` 左右移动 | 两个圆点之间连线流动 |

文案本身在 TUI 里做一道亮度沿文字移动的渐变（用主题色与暗色两档），Web 用
`background-clip: text` 的线性渐变动画。

### 10.3 每一步的耗时与 token

- **活动行**（进行中）：`<动画> 思考中 12s · ↑ 8.2k ↓ 356 · 本轮 1m05s`。
  ↑ 是这次模型请求发出去的 token（请求前用现有的估算器给出，用量返回后换成真实值）；
  ↓ 是已经收到的（按流式文字与思考过程的字符数估算，随到随涨，用量返回后换成真实值）。
  工具阶段不显示 token，只显示这一步的耗时。
- **每一步结束后留下的记录**：
  - 模型调用：思考过程那一行的末尾、或回答下面的小字，写 `耗时 3.4s · ↑ 8.2k ↓ 356（缓存命中 6.1k，思考 120）`；
  - 工具调用：工具行上已有耗时，保持；
  - 回合结束的脚注保持现有格式（耗时、本次 ↑↓、累计、模型、权限），模型后面带思考强度。
- 数据来源：`StatusTracker` 增加本步的 `tokens_up / tokens_down / estimated`；渲染器协议
  `ChatRenderer` 增加一个可选方法 `step_usage(usage, elapsed)`（内核在每次模型调用结束时回调；
  行模式、TUI、Web 各自显示）。Web 的 `status` 事件多带 `kind`（活动种类）、`up`、`down`。

## 11. 实现分工与顺序

| 部分 | 负责 | 产出 |
|---|---|---|
| `protocols/`（三种适配 + 列模型 + 思考强度的各家写法） | 子代理 | 新包与测试 |
| `app/commands.py`（命令表、新命令、补全） | 子代理 | 新模块与测试 |
| 活动状态动画与每步用量（`status.py`、三个渲染器、Web 前端） | 子代理 | 对现有文件的改动 |
| 模型来源后端（`config.py`、`model_catalog.py`、`app/providers.py`、`llm.py`）、思考强度的设置与会话记录 | 主线 | 代码与测试 |
| 来源设置界面（Web 设置页一栏、TUI 设置页一栏） | 后端完成后分出去 | 新文件 + 接线 |
| 输入框换行、命令表与补全的接线、`/providers`、`/effort`、`/config`、`/theme`、`/copy` 的前端部分 | 主线 | 代码与测试 |

子代理在各自的 git worktree 里工作，基线是当前工作区（未提交的改动以补丁带过去），交回新文件，或
“基线 + 最终”两份文件由主线做三方合并。

## 12. 验证

2026-12-22 实现完成后：

- 自动化测试：`tests/test_commands.py`、`test_cli_commands.py`、`test_loop_status.py`、`test_web_activity.py`、`test_tui_commands.py`、`test_status.py`、`test_render.py`、`test_providers.py`、`test_protocols.py`、`test_zmodem.py`、`test_tui.py`、`test_web.py` 通过。`test_tui.py` 87 项中 86 项通过；`test_settings_invalid_provider_id_notifies_and_writes_nothing` 在整套并发运行时曾因 Textual 的 `scroll_visible` 时序出现一次 `OutOfBounds`，单独运行及连续复跑 3 次均通过。
- 静态检查：改动的 Python 文件 `ruff check` 通过；`pyright` 仅剩与本设计无关的平台/可选依赖告警（Windows ctypes、`tree_sitter`、既有测试里的 `Widget` 属性）；改动过的前端 JS 通过 `node --check`。
- 命令逐条走查覆盖在 `test_commands.py`、`test_tui_commands.py`、`test_web.py::test_slash_commands_in_browser`；模型来源、协议适配与思考强度覆盖在 `test_providers.py`、`test_protocols.py`。

未做（需要外部环境）：

- 适配器对真实服务的冒烟（本机没有 Anthropic / Gemini 的密钥，目前只有模拟服务端的测试）。
- TUI 在 Xshell 等不支持 kitty 协议的终端里实测换行键（已补 `ESC \r`、`CSI 27;2;13~` 与行尾 `\`，无头测试覆盖键位解析）。
- 下载（单元测试 + 无头浏览器实点）、ZMODEM 看门狗（伪终端 + 真实 `sz`→`rz`）、终端面板与默认布局（无头浏览器截图与流程）已在此前验证。
