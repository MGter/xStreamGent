# 0002 M1 的取舍：工具层、审批与多轮循环

日期：2026-12-20

## 背景

M1 让 `xsgent` 从“一问一答”变成真正的 Agent：模型可以请求调用工具，
工具在工作目录里读写文件或执行命令，结果再回传给模型，直到模型给出最终回答。

## 决定

### 1. 工具注册表：描述、校验、执行三件事放在一个地方

每个工具是 `Tool` 数据类：名字、给模型看的说明、Pydantic 参数模型、异步处理函数、
是否需要审批。`ToolRegistry` 负责：

- 用 `args_model.model_json_schema()` 生成 OpenAI 接口要求的 `tools` Schema；
- 执行前用 `model_validate_json()` 校验模型给的参数；
- 调用处理函数并把结果变成文本。

首个版本的三个工具：`read_file`（读 UTF-8 文本）、`write_file`（创建/覆盖文件）、
`run_command`（shell 执行命令）。读操作自动放行，写文件和执行命令需要审批。

### 2. 工作目录限制在 `--cwd` 下

`ToolRegistry` 构造时固定一个工作目录（`--cwd`，默认当前目录）。
所有路径先 `resolve()`（展开 `..`、符号链接），再用 `is_relative_to()` 判断是否在
工作目录内；越界直接返回错误，不执行任何 I/O。`run_command` 的 `cwd` 也是这个目录。

### 3. 审批通过回调注入，拒绝也回传给模型

`Agent` 不直接读终端，而是接收一个 `approve(call) -> bool` 回调：

- CLI 用 `click.confirm` 提问，默认 `N`；标准输入结束时（非交互环境）也视为拒绝；
- 测试注入始终允许/始终拒绝/按顺序允许的假回调。

拒绝时工具不执行，但循环不结束：返回“用户拒绝了这次工具调用”的 tool 消息给模型，
让模型解释或换方案。Ctrl-C 仍由 CLI 捕获，取消整个异步任务并以 130 退出。

### 4. 工具失败、超时、异常都变成文本回传

- 可预期的失败（文件不存在、路径越界、参数不是合法 JSON、未知工具）抛 `ToolError`，
  Agent 转成 `错误：...` 作为工具结果；
- 工具实现里的意外异常也由 Agent 捕获成错误文本，循环不崩溃；
- `run_command` 默认 30 秒超时，用 `start_new_session=True` 让命令拥有独立进程组，
  超时后用 `killpg(SIGKILL)` 连同子进程一起终止；stdin 指向 `DEVNULL` 防止等输入；
- 工具输出超过 20,000 字符会截断并注明原始长度（读文件和命令输出都适用）。

### 5. 流式响应的 tool call 拼装放在 LLM 层

`LLM.stream_turn()` 产出两类事件：`TextDelta`（文本增量）和 `TurnComplete`
（拼装好的 `AssistantTurn`）。工具调用的 `id`、函数名、参数 JSON 都可能分块到达，
按 `delta.tool_calls[].index` 分组暂存，最后把参数字符串片段拼成完整 JSON。
Agent 层不接触 SDK 的 chunk 结构，只处理事件和 `ToolCall` 数据类。

### 6. Agent 循环与上限

每轮把 assistant 回复（含 `tool_calls`）追加进 messages，再逐个执行工具，
结果以 `role=tool` + `tool_call_id` 配对追加。没有工具调用即为最终回答。
默认最多 20 轮，超过后抛 `AgentError`，由 CLI 以退出码 1 报错。

同一次回复里的多个工具调用**按顺序**执行：审批需要和用户交互，顺序执行最直观。
并行执行留到以后（工具都有异步接口，届时只需改成 `asyncio.gather` 一类的调度）。

### 7. CLI 展示

新增 `--cwd` 选项。`_ConsolePrinter` 统一负责换行：模型文本流式打印不换行，
遇到工具调用/结果时先补齐换行，再打印 `[工具调用]` 和 `[工具结果]` 预览
（预览最多 300 字符，完整结果仍会发给模型）。

> 后续调整：展示格式已由 [0006](0006-terminal-rendering.md) 改为按角色标注的
> 终端排版；本段记录的是当时的实现。

## 已知限制

- `read_file` 一次读整个文件，没有 offset/limit；上下文压缩和工具输出截断策略在 M2 完善；
- 达到轮数上限直接报错，没有再做一次“强制最终回答”的收尾调用；
- 没有 `--yolo`、会话持久化（M2）。

## 验收记录

- `uv run ruff check .`：通过
- `uv run pyright`：0 errors
- `uv run pytest`：44 passed
- 通过 Magpie `group/swam` 真实调用：
  - 批准 `write_file` 后创建 `todo.txt`（两行内容），再用 `read_file` 读回确认；
  - 修改已有 `todo.txt` 第一行，模型先读文件、再写入并读回确认，内容正确；
  - 拒绝 `write_file` 审批后，临时目录中没有生成文件，模型收到了拒绝信息并如实汇报。
