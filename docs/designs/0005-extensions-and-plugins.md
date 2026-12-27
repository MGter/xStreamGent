# 0005 扩展体系：MCP 与插件分层

日期：2026-12-21
状态：E1–E4 已实现（2026-12-27 核对同步：E1 内置/entry point 插件与提示词注入，E2 声明式 `plugin.toml` 与 `xsgent plugins list/enable`，E3 生命周期 `hooks`，E4 插件 `commands`/`skills`/`state_dir` 均已落地于 `src/xsgent/extensions/{api,declarative,loader}.py` 与 `src/xsgent/cli.py`；对应需求 `R-0033`）。
前置：[决策 0018 MCP 客户端](../decisions/0018-mcp-client.md)

## 1. 问题

0018 只解决了“能连上一个 MCP 服务器”。接入本地 OpenViking 时暴露出：

1. **凭据发现是产品知识**：OpenViking 的约定是 `OPENVIKING_URL` / `OPENVIKING_API_KEY`
   环境变量，否则读 `~/.openviking/ovcli.conf`（url、api_key、account、user）。通用
   MCP 配置只能写 `bearer_token_env_var`，用户得自己 export。
2. **工具策略是产品知识**：28 个工具里哪些只读可免审批、哪些写入要审批、哪些
   （`privacy_resolve` 会把明文 token 交给模型、`set_acl` 改权限）默认就不该暴露，
   只有了解这个产品的人知道。
3. **使用规范是产品知识**：`search(mode="context", max_tokens=1200)` 优先、禁止
   `find(level=[1])`（实测 160 KB）等，原来写在 Antigravity 的规则文件里，xsgent
   没有地方注入模型上下文。
4. 以后还会有：每轮前自动召回、结束后自动写入记忆（钩子）、产品专用斜杠命令、skill。

把这些知识塞进 `config.toml` 让用户手写不可持续；塞进 `McpManager` 又会把传输层和
具体产品耦合。所以要分层。

## 2. 分层

```text
┌──────────────────────────────────────────────────────────────┐
│ 配置层  ~/.xsgent/config.toml                                 │
│   [plugins.<名字>]   启用插件 + 插件选项（不写密钥）           │
│   [mcp_servers.<名字>] 手写的原始 MCP 服务器（逃生口）         │
├──────────────────────────────────────────────────────────────┤
│ 扩展层  src/xsgent/extensions/                                │
│   api.py      Plugin 协议、PluginContext、PluginContribution   │
│   loader.py   发现（内置 / entry points）→ 激活 → 合并         │
│   runtime.py  ExtensionRuntime：每回合注册工具、产出提示词      │
│   builtin/    内置插件（openviking …）                         │
├──────────────────────────────────────────────────────────────┤
│ 传输层  src/xsgent/extensions/mcp_client.py                   │
│   McpManager：连接、列工具、调用；只认 McpServerConfig          │
├──────────────────────────────────────────────────────────────┤
│ 核心    src/xsgent/agent/  Agent 循环、ToolRegistry、审批、沙箱 │
│   只认 Tool（requires_approval）和额外的系统提示词片段          │
└──────────────────────────────────────────────────────────────┘
```

依赖方向只能向下：核心不 import 扩展层；传输层不认识任何具体产品；插件只通过
`PluginContribution` 影响系统，不直接改注册表、会话或 CLI。

## 3. 插件契约（E1）

```python
class Plugin(Protocol):
    name: str            # 唯一名，等于 [plugins.<名字>]
    description: str
    def activate(self, ctx: PluginContext) -> PluginContribution: ...
```

- `PluginContext`：`root`（工作区）、`home`（`~/.xsgent`）、`env`（环境变量只读视图）、
  `options`（用户在 `[plugins.<名字>]` 下写的其余键）。插件不得读 xsgent 的 API key。
- `PluginContribution`（全部可选，以后只加字段不改语义）：
  - `mcp_servers`：`McpServerConfig` 元组。插件可以填 `bearer_token`（`SecretStr`，只能由
    代码设置，配置文件不接受），这样凭据可以从产品自己的配置文件里读。
  - `prompt_notes`：与具体服务器无关的系统提示词片段。
  - （E3）`hooks`、（E4）`commands` / `skills`。
- `activate` 在启动时调用一次，失败抛 `PluginError`：该插件标记失败并提示，其它插件和
  内置工具照常工作（与 MCP 服务器连接失败同一策略）。
- 插件激活只做“读配置、拼配置”，不做网络 I/O；连接由传输层在后台进行。

### 3.1 工具策略

每个 MCP 服务器配置上的策略，按顺序决定一个工具：

1. `enabled_tools`（白名单，可选）/ `disabled_tools`：不在范围内的工具**不注册**，
   模型看不到。
2. `trust = true` 或在 `trusted_tools` 里：注册，非 danger 模式下也**不逐次审批**。
3. 其余：注册，非 danger 模式下**每次审批**。

服务器自报的 `readOnlyHint` 不参与放行（规范明确不可信）；产品插件用自己维护的
工具分类表代替它，未知的新工具落到第 3 档（默认审批），所以服务器升级加工具不会
悄悄绕过审批。

### 3.2 提示词

系统提示词按回合重建（与权限说明、`/goal` 同一机制），在末尾追加“扩展说明”：

- 插件的 `prompt_notes`；
- 每个**已就绪** MCP 服务器的 `instructions`（配置/插件给的）与服务器握手时返回的
  `instructions`（各截断到 2000 字符；服务器没连上就不注入，避免模型去调不存在的工具）。

## 4. 配置

```toml
[plugins.openviking]
# enabled = true                     # 默认 true；写了表就是启用
# url = "http://127.0.0.1:1933"      # 省略时：OPENVIKING_URL > ovcli.conf
# config_path = "~/.openviking/ovcli.conf"
# account = "default"                # 省略时取 ovcli.conf
# user = "default"
# server_name = "openviking"         # 工具名前缀 mcp__<server_name>__*
# privacy_tools = false              # privacy_tree / privacy_upsert / privacy_resolve
# admin_tools = false                # get_acl / set_acl / list_users / list_groups
# auto_approve_reads = true          # 只读检索工具免逐次审批
```

- 未知插件名、插件选项错误：启动时提示，不中断。
- `[mcp_servers.X]` 与插件贡献的服务器重名：用户手写的优先，并提示被覆盖。
- 每个插件只读取自己的选项表；选项校验由插件负责（报 `PluginError`）。

## 5. 发现

| 来源 | 阶段 | 说明 |
|---|---|---|
| 内置 `xsgent.extensions.builtin` | E1 | 随 xsgent 发布，例如 `openviking` |
| Python entry points，组名 `xsgent.plugins` | E1 | 第三方包 `pip/uv install` 后即可在配置里启用；入口指向 Plugin 实例或无参类 |
| 声明式清单 `~/.xsgent/plugins/<名字>/plugin.toml` | E2 | 不写代码：`[[mcp_servers]]` + `instructions` + 工具策略，适合纯 MCP 封装 |

同名时内置优先于 entry point（避免第三方包顶替内置插件），冲突会提示。
**发现不等于启用**：只有 `[plugins.<名字>]` 出现在配置里才会激活。

## 6. 命令与可见性

- `/plugins`：列出可用插件（来源、说明）、启用状态、激活错误、它贡献的 MCP 服务器。
- `/mcp`：传输层视角（连接状态、工具、审批档位），插件贡献的服务器标注来源插件。
- `/tools`：最终注册表视角。

## 7. 路线

| 阶段 | 内容 |
|---|---|
| **E1** | 分层与目录（`xsgent/extensions/`）、插件契约、内置 + entry point 发现、`[plugins.*]` 配置、`bearer_token`、服务器 `instructions` 注入、`/plugins`、OpenViking 内置插件 |
| E2 | 声明式 `plugin.toml`；`xsgent plugins list/enable` 子命令（写配置前做连通检查） |
| E3 | 钩子贡献点：`turn/start`（如 OpenViking 自动召回注入上下文）、`turn/end`（自动写入记忆）、`tool/pre`（审批前的策略判定，对接设计稿 0001 阶段 3）。钩子带超时、失败不影响回合 |
| E4 | 斜杠命令与 skill 贡献点；插件私有状态目录 `~/.xsgent/plugins/<名字>/state/` |

## 8. E1 实现记录（2026-12-21）

- `src/xsgent/agent/mcp_client.py` 移到 `src/xsgent/extensions/mcp_client.py`；
  `McpServerConfig` 新增 `instructions`、`bearer_token`（仅代码可设）、`source`（来源插件）。
- `src/xsgent/extensions/{api,loader,runtime}.py` 与 `builtin/openviking.py`。
- `config.py` 解析 `[plugins.<名字>]`（`enabled` + 任意选项）；`mcp_servers` 支持
  `instructions`。
- `Agent(extra_prompt_notes=...)` / `build_system_prompt(extension_notes=...)`。
- CLI / TUI 用 `ExtensionRuntime` 替代直接持有 `McpManager`；新增 `/plugins`。
