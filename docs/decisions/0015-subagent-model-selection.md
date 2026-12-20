# 0015 子代理模型选择与会话级 `/model`

日期：2026-12-21
状态：已实现
前置：[0014 一次性子代理（S0）](0014-subagent-s0.md)、调研
[subagents-and-task-board.md](../research/subagents-and-task-board.md)

## 1. 要解决的两件事

1. **父模型在参数里指定子代理模型**：`subagent` 工具新增可选参数 `model`，显式要求这个
   一次性子代理用某个模型（与当前配置使用同一个 `base_url` / API key 的 OpenAI 兼容
   接口）。
2. **在子代理自己的聊天对话里指定模型**：任何会话（包括已落盘、可用
   `xsgent resume <子会话 id>` 继续聊的子代理会话）都能用 `/model <模型名>` 指定自己
   的模型，写入会话日志并重放；`/model default` 清除指定回到全局默认。

## 2. 决策

### 2.1 模型解析优先级

子代理实际使用的模型按以下顺序解析（`Agent._run_subagent`）：

```text
subagent 参数 model  >  父会话 session.model（显式覆盖）  >  父执行者实际模型（Agent.model）
```

- 根 `Agent` 的 `model` 由 `cli._run_agent_turn` 传入：`session.model or settings.model`，
  即父会话当前有效模型。子代理省略 `model` 参数时继承它，所以父会话先 `/model X`
  再派子代理，子代理会用 `X`。
- **显式才持久化**：只有「工具参数给了 `model`」或「父会话设了 `session.model`」时，
  才把模型写入子会话的 `session/model` 事件。仅从全局默认继承时不写覆盖，子会话
  `model=None`，以后恢复它继续聊天仍跟随当时的全局默认模型。
- 父会话先 `/model P`、子代理参数再传 `model=C`：子会话记录 `C`（参数优先），父会话
  自己的 `P` 不变。

### 2.2 会话级模型覆盖：`session/model` 事件

- `Session` 新增字段 `model: str | None = None`（None = 用全局默认 `settings.model`）。
- `Session.set_model(model)`：`None` 清除覆盖，字符串先去空白并校验后写入
  `{"type": "session/model", "model": "<名或 null>"}` 审计事件；无变化返回 False。
- 加载会话时重放 `session/model`，非法模型名或类型抛 `SessionError`。
  其它地方（`/session`、`_run_agent_turn`、`_compact_session_turn`、TUI 状态栏）
  统一用 `session.model or settings.model` 作为当前有效模型。
- `/clear` 新建会话时继承当前会话的模型覆盖（和权限、名称一样）。

### 2.3 `/model` 斜杠命令

```text
/model                      查看当前模型、来源（会话指定 / 全局默认）与用法
/model <模型名>             为当前会话指定模型（写入 session/model，下次请求生效）
/model default              清除指定，回到全局默认（别名 reset / clear / inherit）
```

- 加入 `SLASH_COMMANDS`，因此行模式补全、TUI 斜杠建议都自动带上；TUI 经同一个
  `_handle_slash_command` 处理 `/model`，并调用 `renderer.set_context(model=...)`
  刷新状态栏（TUI 状态栏改为读取 `session.model or settings.model`）。
- 输入用 `normalize_model_name` 校验：非空、≤200 字符、不含控制字符。
- `_run_agent_turn` 用有效模型构造 `turn_settings = settings.model_copy(update={"model": model})`
  → `LLM(turn_settings)`；`judge_model` 与有效模型不同时才构造独立评估器客户端；
  `/compact` 与标题生成也使用同一有效模型。
- 切换模型只换模型名，仍走当前配置的 `base_url` 与 API key；不校验模型是否存在于
  远端，模型不可用时由请求报错并按原有错误路径返回。

### 2.4 按模型创建客户端：`ModelPool`

- 新增 `ModelPool`（`agent/loop.py`）：默认模型（根 `Agent` 的有效模型）直接复用根
  `LLM` 客户端；子代理要求其它模型时通过 `llm_factory(model)` 创建并缓存，同一委派树
  内同模型共用；`aclose()` 只关闭由工厂创建的额外客户端，不关根客户端。
- 根 `Agent` 新增参数：`model`（自己使用的模型名）、`llm_factory`（按模型名创建
  `LLM`）、`model_pool`（树内共享池，子代理继承）。子代理构造时传
  `llm=child_llm, model=child_model, model_pool=self._model_pool`。
- CLI 的 `_run_agent_turn` 传入 `llm_factory=lambda m: LLM(turn_settings.model_copy(update={"model": m}))`，
  并在 `finally` 中 `await agent.aclose()`（先于关闭主 `llm` 和 `judge_llm`）。
- 没有工厂时（直接用 `Agent(...)` 构造且未传 `llm_factory` / `model_pool`）：
  子代理省略模型可继承父模型（复用同一 `LLM`）；要求切换到不同模型会在**创建子会话
  之前**返回 `SUBAGENT_MODEL_UNAVAILABLE`，不占名额、不写子会话。

### 2.5 参数校验与审计

- `subagent` 工具参数为 `description`、`prompt`、`model`（可选）；`model` 用
  `normalize_model_name` 校验（去空白、非空、≤200、无控制字符）。
- 父会话 `subagent/started` 与 `subagent/completed` 事件在模型已知时都带
  `model` 字段；子会话文件重放后有 `child.model`。
- 开始提示带模型：`子代理 subagent-1 开始：<description>（模型：<model>）`（模型未知时
  省略后缀）。

### 2.6 子代理会话继续聊天的用法

```bash
xsgent resume <子会话 id>        # 或 xsgent chat --session <子会话 id>
user › /model <新模型>
user › 继续这个任务
```

子会话 id 在父会话 `subagent/started` / `subagent/completed` 事件的 `child_id` 字段与
`~/.xsgent/sessions/` 文件名里；`/session` 会显示是否为会话指定的模型。这样在与子代理
的后续对话中直接切换模型，改动只属于该子会话，不影响父会话或全局默认。

## 3. 涉及文件

- `src/xsgent/config.py`：`normalize_model_name`、`MAX_MODEL_NAME_LENGTH`
- `src/xsgent/agent/subagent.py`：`SubagentArgs.model` 与校验
- `src/xsgent/agent/session.py`：`Session.model` / `set_model` / `session/model` 事件重放
- `src/xsgent/agent/loop.py`：`ModelPool`、`Agent(model/llm_factory/model_pool/aclose)`、
  `_run_subagent` 模型解析与子会话持久化
- `src/xsgent/cli.py`：有效模型解析、`/model` 命令、帮助与补全、`/session` 展示、
  `/clear` 继承、`agent.aclose()`
- `src/xsgent/tui/app.py`：状态栏读取 `session.model or settings.model`
- `tests/test_subagent.py`：新增 8 项测试（见下）

## 4. 验证

- `tests/test_subagent.py` 共 23 项：新增显式模型走工厂并持久化/参数优先、继承父会话
  模型不创建客户端、无工厂时 `SUBAGENT_MODEL_UNAVAILABLE`、`ModelPool` 缓存与关闭范围、
  模型名校验、`session/model` 持久化/清除/非法重放、CLI `/model` 切换并用于下一次请求、
  在子代理会话聊天里 `/model` 指定模型并持久化。
- `uv run pytest`：284 passed / 8 skipped；`ruff check`、`pyright`：0 错误。

## 5. 已知边界

- 只切换模型名，不切换 provider/base_url/API key；不同厂商需要走各自兼容网关或后续
  增加多 provider 配置。
- 模型可用性在真实请求时才暴露（子代理路径表现为 `SUBAGENT_FAILED`）。
- 仍没有根会话启动参数 `--model`；当前入口是配置文件/环境变量 + 聊天内 `/model`
  或子代理参数 `model`。
