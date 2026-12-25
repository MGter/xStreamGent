# 0032：会话级系统提示词冻结快照与增量提醒机制

- **日期**：2026-12-25
- **状态**：已实施
- **背景**：对照 Claude Code、DeepSeek Harness（DSH）与 OpenAI Codex CLI 的前缀缓存工程实践，消除会话中途系统提示词非必要变动导致整段对话历史 KV Prefix Cache 失效的问题。

## 1. 问题基线

目前 `xsgent` 仅对 `# Environment` 做了会话内冻结（`session.environment_snapshot` / `session/environment`），其余段落仍存在跨轮破坏前缀缓存的缺口：

1. **`# Project instructions`（`AGENTS.md` / `XSGENT.md`）与 `# Persona`（`SOUL.md` / `USER.md`）**：
   `compose_system_prompt()` 每回合重读磁盘（[loop.py](../../src/xsgent/agent/loop.py)），且它们位于 `system_prompt` 最前段。一旦用户在会话中途总结/改写 `AGENTS.md`（或触发清洗缓存变化），整段 `system_prompt` 后半部与全部历史对话缓存都会失效；同时每回合都会执行 `_prepare_instructions()` 扫描磁盘。
2. **`# Goal`（`goal_prompt_note`）**：
   [goal.py](../../src/xsgent/agent/goal.py) 在系统提示词里内嵌了每轮递增的 `evaluated rounds so far: {goal.rounds}` 与 `tokens used on this goal: {used}`，导致开启 `/goal` 后**每一轮**都炸掉全部历史消息的 KV 缓存（而 `continuation_message()` 已经在末尾用户消息中完整携带了实时轮次与预算进度）。
3. **`# Permissions`（权限切换）与主会话 `_turn_tools`**：
   空闲时切换 `read-only ↔ workspace-write`（如 `Shift+Tab`、`/permission`）会原地改写 `system_prompt` 的 `# Permissions`，同时 `_turn_tools()` 在主会话（`depth == 0`）也随 `READ_ONLY` 切换增删 `worktree_apply`/`worktree_rm`/`agent_send`/`agent_stop` Schema，导致双端前缀缓存失效。

## 2. 架构决策

沿用并补全现有 `session.environment_snapshot` 模式（保持 `system_prompt` 段落结构、`context_snapshots` 审计、`session.messages` 索引与 TUI/Web 渲染零破坏），确立三条铁律：

1. **会话首轮冻结（Never Mutate Prefix）**：
   正式回合（`Agent._run_single_turn`）首次启动时，将 `environment`、`instructions`（`AGENTS.md` 等）、`persona`（`SOUL.md` / `USER.md`）与初始 `permission_prompt` 统一冻结并持久化到会话 JSONL 事件日志；同会话后续回合及 `store.load()` 跨进程恢复一律复用冻结快照，不再因磁盘文件变更或权限切换原地重写 `system_prompt`。
   - 只读预览（`compose_system_prompt(..., persist=False)`）在首轮冻结前仍实时读取磁盘/远端；冻结后展示与模型实际收到完全一致的冻结内容（跨目录预览则只读回退，不污染会话快照）。
   - 用 `""` 显式区分“已冻结为空（无文件）”与 `None`（“尚未冻结”），防止中途新建 `AGENTS.md`/`SOUL.md` 意外打破缓存。
   - 已冻结同工作区 `instructions_snapshot` 时，跳过 `_prepare_instructions(session)`，避免中途修改触发同步清洗 LLM 调用与缓存失效。

2. **运行态动态变化走末尾追加（Append-Only Delta）**：
   - **`goal_prompt_note` 静态化**：保留 `goal_prompt_note(goal, total_tokens=None)` 签名兼容，仅输出稳定的 `\n\n# Goal\n` 段落（含目标文本、状态、静态预算上限与非特权数据声明），彻底移除每轮递增的 `rounds` 与 `tokens_used`；实时进度统一由 `continuation_message` 在 `messages` 末尾提供。
   - **权限切换末尾增量通知**：`# Permissions` 保持首轮冻结基线；回合开始前若检测到当前 `(sandbox, approval)` 与 `session.notified_permission` 不一致，则在 `session.messages` 末尾追加一条标准格式消息 `[系统通知] [系统权限变更] ...`（复用 [display.py](../../src/xsgent/app/view/display.py) 与 [audit/events.py](../../src/xsgent/app/audit/events.py) 现有系统通知识别约定，并附带完整权威权限说明 `permission_prompt_text(...)`），同时落盘 `session/permission_notified` 保证幂等不重复发送。回合中途通过 Web 插话注入权限通知时，同步更新 `notified_permission` 避免下轮重复。实际安全拦截始终实时读取 `session.permission`。
   - **主会话工具 Schema 稳定**：`_turn_tools()` 仅对只读**子代理**（`session.depth > 0 and is_read_only_agent`）裁剪 mutating 控制工具 Schema；主会话（`depth == 0`）保持工具 Schema 稳定，并在 `_run_agent_control_tool` 为 `agent_send` / `agent_stop` 补齐与 `worktree_apply` / `worktree_rm` 一致的运行时 `READ_ONLY` 强拦截，使 `Shift+Tab` 切换 `read-only ↔ workspace-write` 时 `tools` 与 `system_prompt` 双双字节不变。

3. **仅在压缩或显式命令时刷新快照**：
   - **上下文压缩自动刷新**：`Session.set_compaction()` 及 `_ReplayState` 重放 `compaction` 事件时，统一将 5 个快照字段重置为 `None`（`environment_snapshot`、`instructions_snapshot`、`persona_snapshot`、`permission_prompt_snapshot`、`notified_permission`）。手动 `/compact` 后下轮自动采集最新快照；回合内自动压缩完成后，立即在当前回合重采集快照、重拼 `system_prompt`（保留 `_output_schema` 与 `_swarm_note`）、刷新 `tools` 并补发 `_emit_context_snapshot`。因为压缩本来就会重写历史前缀，刷新零额外缓存成本（对齐 Claude Code `/compact` 行为）。
   - **显式手动刷新 `/prompt reload`**：支持 `/prompt reload` 调用 `session.clear_prompt_snapshots(reason="manual")`（落盘 `session/prompt_snapshots_cleared`），清空冻结快照并提示用户下一回合将重读最新内容并重建前缀缓存。

## 3. 详细改动清单

### 3.1 会话模型与持久化（`src/xsgent/agent/session.py`）
- `Session` 与 `_ReplayState` 新增字段（与 `environment_snapshot` 并列）：
  - `instructions_snapshot: tuple[str, str] | None = None`（`(workspace_key, note_or_empty)`）
  - `persona_snapshot: str | None = None`（`note_or_empty`）
  - `permission_prompt_snapshot: str | None = None`（`# Permissions` 正文）
  - `notified_permission: tuple[str, str] | None = None`（`(sandbox.value, approval.value)`）
- `Session` 新增公开方法：
  - `record_permission_notified(self, state: PermissionState) -> None`：若当前状态与 `notified_permission` 不同，更新字段并写 `session/permission_notified` 事件。
  - `clear_prompt_snapshots(self, *, reason: str = "manual") -> None`：重置 5 个快照字段为 `None`，并写 `session/prompt_snapshots_cleared` 事件。
- `Session.set_compaction()`：在更新压缩状态的同时重置 5 个快照字段为 `None`。
- `_ReplayState.clone()`、`_ReplayState.apply_bytes()` 与 `SessionStore._build_session_from_state()`：
  - 完整支持以下事件重放：`session/instructions`、`session/persona`、`session/permission_snapshot`（原子携带 `sandbox`、`approval`、`note` 并同步恢复 `notified_permission`）、`session/permission_notified`、`session/prompt_snapshots_cleared`；
  - `kind == "compaction"` 重放时同步重置 5 个快照字段为 `None`。

### 3.2 提示词构建与权限文本单源（`src/xsgent/prompt.py`）
- 提取公开函数 `permission_prompt_text(state: PermissionState, sandbox_backend: SandboxBackend | None, *, shell: bool = True) -> str`，统一生成 `# Permissions` 正文（含 shell 可用与不可用两分支）。
- `build_system_prompt()` 新增可选参数 `permission_note: str | None = None`；为 `None` 时行为与现有一致，非 `None` 时直接使用冻结正文。

### 3.3 目标提示静态化（`src/xsgent/agent/goal.py`）
- `goal_prompt_note(goal: GoalState, total_tokens: int | None = None) -> str`：
  - 以 `\n\n# Goal\n` 开头，便于 `split_prompt_sections()` 独立切分审计；
  - 仅包含静态字段（`<goal_objective>`、`Goal status`、静态 `Token budget` 与非特权数据声明），去掉 `evaluated rounds so far` 和 `tokens used`。

### 3.4 Agent 回合编排与快照管理（`src/xsgent/agent/loop.py`）
- 新增对称快照辅助函数：`_workspace_key`、`_session_instructions`、`_session_persona`、`_session_permission_prompt`。
- `compose_system_prompt()`：支持可选覆写参数（使用模块哨兵 `_UNSET` 区分未传参和 `None`），默认以 `persist=False` 复用会话已冻结快照，未冻结或跨工作区时只读采集。
- `Agent._run_single_turn()`：
  - 仅在 `session.instructions_snapshot` 未命中当前工作区时调用 `await self._prepare_instructions(session)`；
  - 依次以 `persist=True` 采集/复用 4 份快照并拼装 `system_prompt`；
  - 在 `recover_interrupted_session` 之后、追加本轮用户消息之前，调用 `_sync_permission_notice()`：若 `session.notified_permission` 与当前权限不一致，向 `session.messages` 追加 `[系统通知] [系统权限变更] ...`（附带完整 `permission_prompt_text`）并调用 `session.record_permission_notified(session.permission)`；
  - 回合内自动压缩成功后（快照已被 `set_compaction` 清空），立即刷新 4 份快照（含必要时的 `_prepare_instructions`）、重拼 `system_prompt`（保留 `_output_schema` 与 `_swarm_note`）、刷新 `tools` 并调用 `_emit_context_snapshot()`。
- `_inject_interjections()`：当收到 `is_sys_perm` 系统权限插话且 `session.permission_prompt_snapshot is not None` 时，同步调用 `session.record_permission_notified(session.permission)`，防止下一回合重复追加。
- `_turn_tools()` 与 `_run_agent_control_tool()`：
  - `include_mutating = not (session.depth > 0 and is_read_only_agent)`；
  - `_run_agent_control_tool()` 对 `AGENT_SEND_TOOL` 与 `AGENT_STOP_TOOL` 增加 `session.permission.sandbox is SandboxMode.READ_ONLY` 运行时拒绝检查。

### 3.5 `/prompt reload` 命令（`src/xsgent/app/`）
- [turns.py](../../src/xsgent/app/turns.py)：`/prompt reload` 调用 `session.clear_prompt_snapshots(reason="manual")` 并反馈提示；无参数维持预览，未知子参数提示用法。
- [commands.py](../../src/xsgent/app/commands.py) 与 [slash_menu.py](../../src/xsgent/app/view/slash_menu.py)：补充 `[reload]` 参数说明与自动补全。

## 4. 验收标准

1. **首轮冻结 + 跨轮/跨重启稳定**：修改磁盘上的 `AGENTS.md` / `SOUL.md` / `USER.md` 后，同一会话后续回合（含 `store.load()` 重新加载）发出的 `messages[0]`（`system_prompt`）字节完全一致，且不再重复触发 `_prepare_instructions` 清洗或重复写快照事件；无文件启动后中途新建 `AGENTS.md` 同样不打破缓存。
2. **只读预览不污染**：首轮之前调用 `compose_system_prompt()` 或 `/prompt` 实时反映磁盘/远端变化且不写入快照事件（`test_remote.py::test_prompt_uses_remote_context` 保持通过）。
3. **目标跨轮缓存零破坏**：多轮 `/goal` 自动续跑期间，随着 `goal.rounds` 与 `total_tokens` 增长，`messages[0]`（`system_prompt`）保持 100% 字节一致，动态轮次与预算信息仍由 `continuation_message` 准确提供。
4. **权限切换零前缀破坏 + 强执行**：主会话 `read-only ↔ workspace-write` 切换后，下轮 `messages[0]` 与 `tools` Schema 均 100% 字节一致，且在 `messages` 末尾幂等追加一次 `[系统通知] [系统权限变更]` 完整说明；后续不切换时不再重复追加；`READ_ONLY` 下运行时仍严格拒绝 `write_file`/`worktree_apply`/`worktree_rm`/`agent_send`/`agent_stop`。
5. **压缩与 `/prompt reload` 刷新**：手动 `/compact`、回合内自动压缩与 `/prompt reload` 均能正确清空并刷新快照，使更新后的 `AGENTS.md` / `SOUL.md` / 权限在新基线生效，且跨重启重放一致。
6. **全量质量门禁**：`uv run pytest`、`uv run ruff check .`、`uv run pyright` 全部通过（含 `tests/test_layering.py` 分层守卫零新增白名单）。
