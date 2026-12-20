# 0012 上下文压缩（/compact 与自动压缩）

日期：2026-12-21

## 背景

M2 只做了请求级裁剪（`context.py`）：超过预算时丢掉较早轮次、截断工具输出，
完整历史留在会话里但**不再发给模型**，模型因此丢失早期约定和决策。用户要求
参考其他 agent CLI 的压缩做法，先做一个可用版本。本次在独立 worktree
（从 Windows 适配后的 `e16a543` 拉出）实现，不影响主工作区并行改动。

## 各家做法调研

| 产品 | 触发 | 保留与摘要 | 特点 |
|---|---|---|---|
| Claude Code | 上下文约 95% 时自动；手动 `/compact [提示]` | 摘要替换较早轮次，保留最近工作 | 项目文件（CLAUDE.md）从磁盘重读，不靠摘要记忆 |
| Codex CLI | 达到 `model_auto_compact_token_limit`；`/compact` | 追加“CONTEXT CHECKPOINT COMPACTION”交接提示；本地路径保留最近用户原话（约 20K），远程路径保留约 64K；摘要前加“另一个模型做到这里，你接着干” | 把压缩定义成一次交接；有 PreCompact/PostCompact 钩子；新版部分场景改为开新窗口 + 笔记工具 |
| OpenCode | 达到窗口的约 80%（buffer 默认 15%，至少 16K）；手动 `/compact`；溢出时也会压缩 | 结构化摘要（Objective / Requirements / Decisions / Work State / Next Move / Relevant Files / Important Context）+ 保留最近约 15K token 原文 | 保留预算与触发阈值可配置；后续压缩从已有检查点继续；有后台预写摘要实验 |
| Gemini CLI | 上下文达到阈值自动压缩；手动 `/compress [指令]` | 用摘要替换整段聊天上下文，可带自定义指令 | 语义简单直接：整段压成摘要 |

参考来源：
- Claude 平台压缩文档：https://platform.claude.com/docs/build-with-claude/compaction
- Claude Code 压缩说明：https://support.claude.com/zh-TW/articles/14552983
- Codex compaction 解析：https://github.com/Quriosity-agent/articles/blob/main/2026-03-04/codex-context-compaction-deep-dive.md
- OpenCode 压缩文档：https://opencode.ai/zh/docs/compaction
- Gemini CLI 命令参考：https://gemini.openml.io/reference/commands

## 决定

1. **数据表示：只追加日志里的 `compaction` 检查点事件。**
   - 事件字段：`summary`、`boundary`（被摘要替换掉的原始消息条数）、
     `replaced_messages`（被替换的逻辑消息数，含上一条检查点）、`trigger`
     （`manual` / `auto`）、可选 `instruction`、`at`。
   - 原始 `message` 事件全部保留；重放时取最新检查点：逻辑历史 =
     `[检查点消息] + 原始消息[boundary:]`。原始记录仍可用，恢复后继续追加
     新消息不受影响。
   - 检查点消息是一条合成的 `user` 消息，带固定 `<conversation_checkpoint>`
     包裹，兼容任意 OpenAI 兼容网关；`title.py` 生成/兜底标题时跳过它。
   - 加载时校验摘要非空、边界为整数且单调不减、不超过当时已出现的消息数、
     触发方式合法；损坏即抛 `SessionError`（沿用权限事件的严格校验风格）。

2. **手动 `/compact [关注点]`：** 始终执行全量摘要（`force=True`：若整段历史
   都塞得进保留预算，就全部压成摘要、不保留原文），可附带关注点追加到摘要
   系统提示里。空历史或只剩上一条检查点时直接提示“没有可压缩的对话历史”，
   不调用模型。摘要失败只打印错误，历史不变。

3. **自动压缩：** 每次构造模型请求前检查 `system + 全部逻辑消息` 的估算
   Token，达到 `max_context_tokens` 的 80%（对齐 OpenCode 的 buffer 思路）
   即触发，发生在请求裁剪之前，避免先发生有损丢轮次。失败时提示一次并
   回退到原请求裁剪，本回合不重试，循环不崩。

4. **保留最近原文：** 默认保留最近 `compact_keep_tokens=15000` 估算 Token，
   并限制在预算的 1/4 内（`min(配置, max_context_tokens // 4)`），保证压缩后
   仍有继续工作的空间。按消息完整性分组：`assistant(tool_calls)` 与其后的
   `tool` 结果必须同进同出，保留尾部不会以 `tool` 消息开头；最新一组始终保留
   （自动压缩不会把用户刚问的问题压掉），手动全量压缩按第 2 条处理。

5. **摘要提示与调用：** 使用当前会话同一个模型，不传工具；系统提示要求输出
   结构化交接摘要（Objective / Requirements and constraints / Decisions made /
   Work state / Relevant files / Errors and fixes / Next steps / Important
   context），保留精确路径、命令、标识符、报错、用户偏好与数字，语言与对话
   一致，并说明若已有 Previous summary 要合并更新。摘要输入把消息渲染成文本，
   单条正文截断 4000 字符、工具输出 1200 字符、工具参数 400 字符；仍超出请求
   预算时从最早的消息开始丢弃/硬截断，摘要请求本身不因上下文过大而失败。
   摘要调用产生的用量计入会话累计（与标题生成一致）；自动压缩只静默记账，
   手动压缩打印本次用量。

6. **展示：** `/help` 与斜杠补全加入 `/compact`；手动压缩后打印替换消息数、
   保留消息数、摘要字符数和关注点；`/session` 在压缩过时显示压缩次数与已
   替换的原始消息数，并说明原始记录仍在会话文件里。自动压缩通过 `on_notice`
   打印一条黄色提示。

7. **配置：** 新增 `compact_keep_tokens`（环境变量
   `XSGENT_COMPACT_KEEP_TOKENS`，配置键同名，默认 15000，正整数）。触发阈值
   暂不单独配置，固定为预算的 80%。

8. **首期不做：** 后台预写摘要、溢出后按 85%/70% 逐次重试、特殊“保留思考”
   语义、按项目文件（CLAUDE.md 类）自动重读、provider 原生压缩、独立摘要
   模型配置、压缩钩子。现有请求裁剪仍保留为最后兜底。

## 影响

- 长会话不再只能眼看着较早轮次被请求裁剪丢掉：达到 80% 预算时会先写交接
  摘要再继续；需要立即腾空间或换阶段时用 `/compact`。
- 会话日志新增 `compaction` 事件；旧会话文件没有该事件，行为不变。
- 旧 `test_agent` 的请求裁剪用例显式关闭 `auto_compact=False`，继续验证
  裁剪兜底；新增测试覆盖压缩规划、摘要调用、检查点重放、损坏校验、自动
  触发/失败回退与 CLI `/compact`。
- 已知限制：摘要是有损的；Token 仍是启发式估算；手动压缩在历史很短时也会
  全量摘要（用户显式要求）；自动压缩仍可能保留较大最新一组导致紧接着需要
  请求裁剪。

## 验证

- `uv run pytest -q`：见提交时的全量结果；新增 `tests/test_compaction.py`
  覆盖上述行为。
- `uv run ruff check src tests`、`uv run pyright`：通过。
- 本机实测：`/compact` 压缩后 `/session` 显示次数；重启/`resume` 后逻辑历史
  与摘要恢复，原始消息事件仍在 JSONL 中。
