# 0007 终端 UX：Markdown、工具预览、用量单位与聊天名称

日期：2026-12-20

## 背景

实际使用终端输出后提出五点体验问题：

1. 工具结果（例如整份 `read_file`）默认展开太多行；
2. Token 用量是 `17165` 这类纯数字，不容易快速读出量级；
3. 输出里看不到当前模型和权限模式；
4. 希望聊天双方可以设置显示名称（例如助手叫 `xSgent`）；
5. 模型回答里的 Markdown 在流式输出中没有排版。

## 决定

### 1. 工具结果默认预览 3 行

`TerminalRenderer` 的工具结果预览改为：最多显示前 3 行、总计最多 300 字符；超出时
追加一行说明（还有多少行未显示 / 后续省略）。完整结果仍然作为 tool 消息回传给模型，
只影响终端显示。单行过长时按字符截断。

### 2. 用量使用递进单位

新增 `format_count()`：小于 1000 保留原数，之后按 K / M / B / T / P 每三位递进，
保留一位小数并去掉多余的 `.0`（`17165` → `17.2K`、`125100` → `125.1K`、`1000000` → `1M`）。
用于每次用量脚注和 `/session` 的 Token 累计。

### 3. 用量脚注带模型与权限

`TerminalRenderer.set_context(model=..., permission=...)` 保存当前上下文；CLI 每回合
在跑 Agent 前设置（模型来自 `Settings.model`，权限用 `session.permission.describe()`）。
用量脚注改为分行对齐：

```text
  · 模型 gpt-x · 权限 workspace-write
  · 用量  本次  输入 ... / 输出 ... / 合计 ...
          累计  输入 ... / 输出 ... / 合计 ...
```

`/session` 也显示模型名和当前权限。

### 4. 聊天名称

- 默认助手名 `xSgent`、用户名 `user`；配置项 `agent_name` / `user_name`，环境变量
  `XSGENT_AGENT_NAME` / `XSGENT_USER_NAME`，配置文件同名键；CLI 选项 `--agent-name` /
  `--user-name`。
- `xsgent chat` 支持 `/name` 查看、`/name user <名字>`、`/name agent <名字>` 修改。
  2026-12-22 起修改会同时写入 `~/.xsgent/identity.json` 作为全局默认（只写被改的那一项），
  之前只作用于当前会话，新会话会变回默认名。
- 名称作为会话事件 `identity/user` / `identity/agent` 写入 JSONL，恢复会话沿用，
  `/clear` 新建会话继承；名称经过去首尾空白、非空、最长 40 字符、无控制字符校验。
- system prompt 基础说明使用助手名和用户名；渲染器的用户提示符和 `● 名称` 标签、
  输入提示符都使用当前名称。
- 名称优先级：显式 CLI 选项 > 会话日志 > 新会话的配置默认值。旧会话没有 identity
  事件时使用默认名称。

### 5. Markdown 分块流式渲染

Rich 的 Markdown 渲染需要完整块；逐 token 重排既无法倒退终端输出，也会把半截语法
渲染错。因此采用**块缓冲**：

- 普通块以空行分隔；缓冲区里出现完整块后立即用 `rich.markdown.Markdown` 渲染；
- 代码围栏在闭合行到达后立即成块渲染；
- 还没收尾的残余文本在工具调用、用量输出、提示/错误或回合 `finish()` 时补渲染；
- 每次新的模型文本段落仍打印 `● <助手名>` 标签；用户和工具文本继续禁用 Rich markup
  解析，只有助手正文按 Markdown 解释。

取舍：长段落/长代码块要等到块结束才显示，牺牲一部分逐 token 的实时感，换来稳定且
好看的终端排版。以后如果需要可再引入原地重绘的增量渲染器。

## 兼容性与影响

- 助手正文中的 `**...**`、`#` 等 Markdown 标记现在会被排版消费；此前按字面输出的
  测试改为验证 Markdown 效果。非终端/无颜色环境仍会尽量保留可读文本。
- 工具结果预览变短，但完整结果仍在会话和模型上下文里。
- 旧会话没有 identity 事件，恢复后使用默认名称；新会话和 `/clear` 按上述规则记录。
- 配置新增两个可选键，旧配置不需要修改。

## 验收记录

- `uv run pytest`：157 passed（`tests/test_render.py`、`test_cli.py`、`test_config.py`、
  `test_session.py`、`test_prompt.py` 覆盖新行为）
- `uv run ruff check .`：通过
- `uv run pyright`：0 errors
