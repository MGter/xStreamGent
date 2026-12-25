# 0031：Harness 运行可靠性与上下文可观测性升级

- **日期**：2026-12-25
- **版本**：v0.11.0
- **状态**：已实施

## 背景与基线核查

对照 DeepSeek Harness 架构拆解与 xSgent 源码逐项核对（含本机最近 11 个真实会话审计数据）：

1. **前缀缓存现状良好**：真实会话累计 >2.3 亿输入 Token，缓存命中率 **81%–97.2%**（中位数 ~93%）；`# Environment` 已通过 `session/environment` 会话内冻结，`context_roi` 与审计图已具备段落级 `prefix_breaks` 和 TTL/意外冷启动归因，无需为追平概念强行重写稳定提示词结构或每步变动工具 Schema（反而会打碎前缀缓存）。
2. **真实可靠性缺口集中在四处**：
   - 工具批次中途取消或进程崩溃时，`assistant(tool_calls)` 已落盘但 `role=tool` 尚未写入，已完成工具结果丢失，且 OpenAI Chat Completions 路径下轮会触发 HTTP 400 卡死会话；
   - Web `op_interrupt` 后、旧 task 尚未退出前若立刻收到新 `inject` 插话，会在 `_turn_finished` 的 `cancelled` 分支被清空；
   - `staged` 暂存消息仅在内存，重启服务会丢失，且 `op_input` 缺少业务级 `request_id` 幂等去重；
   - `context/snapshot` 仅存哈希不存脱敏原文，事后难以精确 diff 两次请求的上下文差异；Web 流式推送缺少逐帧修订号做重复帧丢弃与缺帧自动重同步。

## 关键决策

### 1. 工具批次结算与崩溃自动补尾（L1）
- 新增 [settlement.py](../../src/xsgent/agent/settlement.py)：`ToolBatchSettlement` 覆盖单条助手回复的全部工具调用。取消或异常退出时：
  - 已完成调用（`succeeded`/`failed`/`denied`）完整保留真实结果；
  - 审批等待中或尚未调度的调用结算为 `aborted`；
  - 执行中被中断的纯只读调用结算为 `cancelled`，可能产生副作用的工具（写文件、非只读命令、`ssh_exec`、MCP、子代理、未知工具）保守结算为 `unknown`，明确提示模型先检查目标状态、切勿盲目重复执行；
  - 按原 `tool_call_id` 顺序补发 UI 回调、全量落盘 `role=tool` 消息并记录 `tool/batch_settled` 遥测。
- 新增 [recovery.py](../../src/xsgent/agent/recovery.py)：
  - `recover_interrupted_session()` 在新一轮追加 `user` 消息前幂等检查末尾悬空 `tool_calls` 并补齐，带 `SessionStore.is_lease_held()` 活跃租约保护防止误写其他进程正在运行的会话；
  - `ensure_messages_paired()`（L1 `context.py`）与 `_ensure_tool_calls_paired()`（L0 `llm.py`，遵守分层守卫不反向导入 L1）在发送请求前兜底修复历史中段遗留的未配对序列，彻底消除 OpenAI Chat Completions 400。

### 2. Web 取消竞态、暂存持久化、输入幂等与流式 `streamRev`（L4）
- **取消竞态与恢复语义**：`View` 引入 `cancelling` 与 `pending_after_cancel`，取消期间新到达的插话一律降级入队且不被 `_turn_finished` 误清；无旧暂停队列时取消收尾后自动启动新消息，有旧暂停队列时留在暂停队列不破坏暂停语义。`op_queue__resume` 在队列为空且暂存区非空时统一支持恢复启动暂存消息。
- **暂存持久化**：新增 [staged_store.py](../../src/xsgent/web/staged_store.py)（SQLite WAL，按 `sessions_dir` 哈希隔离在 `~/.xsgent/cache/`），跨重启恢复暂存文案与附件引用，**绝不自动执行**，交由用户手动确认发送/编辑/删除；缺失上传文件时优雅跳过损坏附件并保留文本。
- **业务级幂等**：新增 [idempotency.py](../../src/xsgent/web/idempotency.py)（内存 LRU + SQLite WAL + TTL + 并发 `asyncio.Future` 合并），`op_input` 按 `(session_id, requestId)` 去重；前端 `chat.js` 在单次发送失败/断线重连同会话时保留 `pendingSubmit.requestId`，仅在发送成功、编辑内容或切换会话时重置。
- **流式序号**：`View.stream_rev` 在每条 `item`/`delta` 广播时严格单调自增并附带 `rev`，快照携带 `streamRev`；前端丢弃 `rev <= streamRev` 的重复/过期帧，检测到跳号时自动触发防抖 `resyncStream()` 拉取完整快照重同步。

### 3. 内容寻址上下文原文快照与审计 Diff（L1 + L3 + L4）
- 新增 [context_snapshots.py](../../src/xsgent/agent/context_snapshots.py)：按 `prompt_hash` / `tools_hash` 去重、先脱敏凭据后原子落盘至 `~/.xsgent/cache/context_snapshots/`，带数量（512）与体积（32 MiB）LRU 裁剪，提供段落级 Prompt Diff 与工具名级 Tools Diff；仅对持久化会话（`session.store is not None`）落盘，保持内存单测零磁盘副作用。
- 审计层 [context_roi.py](../../src/xsgent/app/audit/context_roi.py) / [aggregator.py](../../src/xsgent/app/audit/aggregator.py) 新增 `snapshots` 时间线、`cache_miss_breakdown`（TTL 过期 / 前缀变动 / 意外未命中）与二次脱敏的 `diff_context_snapshots()`；`hub.py` 暴露 `audit.context_diff` RPC，`audit.js` 在单会话审计卡片支持一键展开上下文差异。

## 明确不做 / 暂缓项
- **不做 Event Sourcing v2 全量投影重写**：现有 JSONL + `_ReplayState` 已具备事件重放能力，增量补事件性价比远高于重写整套存储信封。
- **不做 Step 级动态改动工具 Schema**：会直接打碎主流模型的 KV Prefix Cache，维持“回合内 Schema 稳定 + 权限变更插话通知 + 执行层强拦截”。
- **不做重启自动续跑排队任务**：编码 Agent 重启后自动执行写操作/命令存在误触发副作用风险，持久化仅限手动确认的 `staged` 暂存区。
- **暂缓 PTC（`run_code` 编程式工具执行器）**：现有 `run_command` + 并行只读工具 + 子代理 + 蜂群已覆盖主要编排场景。
