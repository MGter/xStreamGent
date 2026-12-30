# 0047-0 基线盘点与威胁模型（d2e0f06 / v0.27.1）

本文为 0047 实施批次 `47-0` 的代码基线证据，不包含运行时功能变更。

## 1. 主辅 LLM 出站调用清单

所有模型请求最终汇聚于 Layer 0 `xsgent.llm.LLM.stream_turn`：

| 调用方 | 文件与符号 | 用途 | 备注 |
|---|---|---|---|
| 主回合循环 | `src/xsgent/agent/loop.py` (`_llm.stream_turn`) | chat / branch worker | 含工具 schema 与历史消息 |
| 结构化输出公共层 | `src/xsgent/agent/structured.py` (`generate_structured`) | `auto_review`、`branch/router`、`web_digest` | 复用 `llm.stream_turn` |
| 上下文压缩 | `src/xsgent/agent/compaction.py` (`llm.stream_turn`) | compaction | 发送压缩前历史消息 |
| 目标评估 | `src/xsgent/agent/goal.py` (`llm.stream_turn`) | judge | 发送 `<goal_facts>` 与对话 |
| 指令清洗 | `src/xsgent/agent/instruction_cleaning.py` (`llm.stream_turn`) | instructions_clean | 发送项目指令文本 |
| 后续建议 | `src/xsgent/agent/suggest.py` (`generate_structured_suggestions`) | suggest | 独立构造 `LLM(aux_settings)` |
| 会话自动命名 | `src/xsgent/agent/title.py` (`generate_session_title`) | title | 发送首条用户消息前 800 字符 |
| 审计复盘 | `src/xsgent/app/audit/review.py` (`llm.stream_turn`) | audit_review | 独立构造 `LLM(settings)` |
| 连通性测试 | `src/xsgent/app/providers.py` (`llm.stream_turn`) | ping | 仅发送固定 ping 文本 |

### 协议传输出口（Layer 0）

| 协议 | 实现位置 | 需保留的不透明/结构字段 |
|---|---|---|
| OpenAI Chat Completions | `src/xsgent/llm.py` (`_stream_once` → `client.chat.completions.create`) | `role`, `tool_call_id`, `id`, `function.name`, `reasoning_content` |
| OpenAI Responses | `src/xsgent/protocols/openai_responses.py` | item `id`, `call_id`, encrypted reasoning items |
| Anthropic Messages | `src/xsgent/protocols/anthropic.py` | `tool_use.id`, `tool_result.tool_use_id`, `thinking.signature` |
| Gemini | `src/xsgent/protocols/gemini.py` | `functionCall.name`, `thoughtSignature` |

## 2. 工具执行入口清单

- **公共工具门控入口**：`src/xsgent/agent/loop.py:_execute_tool_inner`
  - 既有顺序：安全规则 / `command_prefix` 判定 → `parse_escalation` / `parse_write_grant` → 可选 `auto_review` → 用户审批 → `ToolRegistry.execute` / `remote/registry.py`。
  - 47-D 切入约束：`PrivacyExecution.prepare()` 必须在上述门控与审批之前生成不可变 `PreparedToolCall`，审批与执行绑定同一份快照。
- **本地命令执行链路**：`src/xsgent/agent/tools.py`
  - `RunCommandArgs`（47-D 扩展向后兼容可选 `argv: list[str] | None`）
  - `shell_argv` / `_spawn_command` / `_run_command`（继续复用 `provider.confine`、环境清洗、超时与后台作业管理）

## 3. Project 数据来源与标题语义基线

- 持久化工作区来源：`src/xsgent/app/preferences.py:load_known_workspaces()`（读取 `~/.xsgent/tui/known-workspaces.json`，字段 `workspace`、`place`、`remote`）。
- 前端标题提取语义：
  - `src/xsgent/web/static/js/util.js:pathBaseName(path)`：去除末尾 `[\\/]+` 后按 `[\\/]` 切分取最后一段；根路径返回空串。
  - `src/xsgent/web/static/js/app.js:projectNameOf(meta)`：`pathBaseName(meta.place || meta.root || "") || "xSgent"`。
  - `src/xsgent/web/static/js/panels.js` / `welcome.js`：远端列表展示 `(remote ? "${remote}:" : "") + (pathBaseName(place) || place)`。
- 47-A 服务端实现 `project_title_from_workspace(place, remote, explicit_title=None)` 时，必须严格对齐该 POSIX/Windows/UNC/远端路径语义，且不对远端路径调用本机 `Path.resolve()`。

## 4. 平台 Native 能力矩阵

| 平台 | 沙箱网络隔离 | `run_command` 还原支持范围 | 验证要求 |
|---|---|---|---|
| Linux | strict `bwrap` 可验证断网 | `argv` 模式 + 受支持静态 POSIX `command` 编译器 | Linux CI 原生验证 |
| Windows | 未验证网络隔离（不推断已断网） | 首版仅推荐原生 `argv`；复杂 CMD 语法默认 fail-closed | Windows Native CI 验证 |
| macOS | 实验性 / 未验证网络隔离 | 未验证能力明确标为 Experimental，不放宽自动外发恢复 | 不以 Linux 结论推断 |

## 5. 威胁模型与残余风险边界

- **保护目标**：在显式开启代理后，阻断已声明支持类别（L1 凭据、L2 网络/账号、L3 工作区/路径/用户/项目标题、L4 自定义词）向外部模型供应商的明文泄露；L1 凭据严格单向不可逆；失败路径一律 fail-closed（0 次未脱敏外发、0 次非法进程派生）。
- **明确边界（非匿名化保证）**：罕见业务实体、编码/压缩/加密二进制、图像/PDF/截图（首版启用模式下拦截未支持非文本附件）、未知密钥格式以及对话上下文语义推断仍存在残余暴露风险。
