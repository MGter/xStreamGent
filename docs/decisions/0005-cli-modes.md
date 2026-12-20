# 0005 CLI 模式：chat / run / resume / sessions 子命令

日期：2026-12-20

## 背景

M2 的入口靠位置参数特判：`prompt` 只有一个词且等于 `chat` 时进入交互，
其他都按单次提问处理。恢复会话用顶层 `--session`，也没有列出会话的命令。
这带来两个问题：

- `gent "chat"` 这样的单次提问会被误判成交互模式；
- 单次、交互、恢复的入口混在一起，用户不容易看清有哪几种用法。

参考 Claude Code 等 CLI 的做法，把“模式”显式化为子命令。

## 决定

### 1. 四个子命令

| 命令 | 行为 |
|---|---|
| `gent chat` | 进入交互；默认新建会话 |
| `gent run "问题"` | 单次提问，流式输出后退出 |
| `gent resume <id>` | 恢复指定会话并进入交互 |
| `gent sessions` | 按最近使用时间倒序列出会话 |

不带参数运行 `gent` 显示帮助。原来的 `gent "问题"` 改为 `gent run "问题"`；
`gent chat` 恰好同名，保持可用。

### 2. 会话选择：--session / --resume / -c

`chat` 和 `run` 都支持三种互斥的会话选择：

- `--session <id>`：恢复指定会话；
- `--resume <id>`：`--session` 的别名，对齐 Claude 的参数名；
- `-c / --continue`：继续**当前工作目录**最近修改的会话。

`-c` 按会话 `meta.cwd` 过滤，避免在项目 A 里误恢复项目 B 的会话。
三者同时给多个会在解析阶段报用法错误。

`gent resume <id>` 就是 `gent chat --session <id>` 的快捷写法，不引入额外行为；
`/session` 显示的恢复命令改成 `gent resume <id>`。

### 3. sessions 列表

`SessionStore` 新增 `SessionSummary`、`list_sessions()` 和 `latest(cwd)`。
列表按会话文件的修改时间倒序（最近使用优先），单个文件损坏就跳过，
不影响其他会话；不引入索引文件，JSONL 仍是唯一数据源。

### 4. readline 输入历史

chat 的输入接上 readline 的输入历史：启动时读、退出时写
`$XDG_STATE_HOME/gent/history`（默认 `~/.local/state/gent/history`），
只在 stdin 是终端时启用；非终端不读写历史文件。这解决了 0004 里
“没有输入历史”的限制；补全和 `prompt_toolkit` 仍然不引入。

## 兼容性

这是破坏性改动：原写法 `gent "问题"`、`gent --session <id> chat`、
`gent --session <id> "问题"` 需要改成：

```text
gent run "问题"
gent resume <id>
gent run --session <id> "问题"
```

## 验收记录

- `uv run ruff check .`：通过
- `uv run pyright`：0 errors
- `uv run pytest`：103 passed（新增子命令、sessions、`-c`、互斥参数、输入历史路径测试）
