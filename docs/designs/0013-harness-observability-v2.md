# 0013 Harness 可观测性增强（v2）：版本归因、结果返工、上下文 ROI 与底层链路补全

- **日期**：2026-12-24
- **状态**：已完成并通过验收（Phase 1–3；验收期间顺手补齐 4 处边界打磨并全部复测通过）
- **需求登记**：[docs/requirements.md](../requirements.md)（`R-0045`）
- **前置参考**：[0008-layered-architecture-guide.md](0008-layered-architecture-guide.md)、[0010-session-audit-and-rsi-telemetry.md](0010-session-audit-and-rsi-telemetry.md)、[0012-worktree-and-subagent-control-plane.md](0012-worktree-and-subagent-control-plane.md)

## 1. 背景与目标

0010 已经建成了完整的「过程效率」观测底座（MECE 时间分布、并发加速比、前缀缓存诊断、Skill/MCP 上下文税、6 维行为雷达、R01–R12 坏味道规则与 RSI Failure Registry）。但为了真正用线上数据驱动 **Harness 迭代**，仍有六大关键盲区需要补齐：

1. **Harness 版本与配置指纹（Cohort 归因）**：解决“改完提示词/过滤规则/工具暴露策略后，线上真实会话到底变好还是变差”的归因问题（同时修复当前 `aggregator.py` 把历史会话统一标成导出时 `__version__` 的失真）。
2. **结果质量、验证闭环与返工率**：从只看“跑得快不快”补齐到“一次做对没有”（Edit→Verify 闭环、首次验证通过率、Edit Churn/自改自撤、用户回合中插话、模型升级救场率、取消时机分布）。
3. **上下文真实 ROI 与“失忆率”**：量化压缩摘要保真度（压缩后重读率）、上下文驻留成本（Token-Steps）、未消费读取率、静默裁剪（`context_trimmed` 已采未聚）、以及跨轮冷启动按 `gap_ms` 区分 TTL 自然过期与真缓存失效。
4. **Harness 新机制的转化漏斗**：量化延迟工具发现（`mcp_search_tools` / `DEFERRED_BUILTIN_TOOLS`）转化与退化走 Shell 成本、`output_filter` 净省量/回退率/漏报嫌疑、以及符号导航替代率。
5. **多代理与 Worktree 协作损耗**：量化主/子代理重复探索、并行子代理读文件重叠、Worktree 最终结局（merged / empty_discarded / conflict / abandoned / out_of_scope）以及 Swarm 队列等待与打回再通过率。
6. **底层采集空洞与 Eval 稳定性**：接通已预留但硬编码为 `0` 的 LLM `retry_count` / `retry_backoff_ms`、补全跨 4 协议的 `finish_reason`、汇总 `estimated_prompt_tokens` 估算偏差校准、自动任务类型分桶（Task Archetype），并为 `evals/run.py` 补齐 `pass^k` / `pass@k` 与费用对比。

### 核心约束（严格遵循 0008 与 0010）

- **分层只向下**：`L4 (cli/tui/web/evals)` → `L3 (app/audit/)` → `L2 (extensions/remote)` → `L1 (agent/)` → `L0 (llm/protocols/config/status)`。L0/L1 不 import `app/`。
- **单事实源 & 向下兼容**：所有新遥测字段以可选/增量方式写入现有 `<session_id>.jsonl`；历史旧日志无新字段时绝不伪造数值，显式返回 `None` 或仅从已有消息/时间戳安全推导。
- **既有契约零破坏**：`audit.json` 保持向后兼容（`schema_version` 升级到 `"1.2"`，保留全部既有顶层键与既有嵌套字段含义）；`evaluate_findings(doc)` 对最小合成字典不抛异常、不误报。
- **零重型依赖 & Fail-closed 脱敏**：HTML/Web 仍零外链、严格遵守 `_CSP`；新增 `/api/audit/compare` 与 CLI 输出均经过 `redact_audit_payload`。

---

## 2. 分层设计与精确数据结构

### 2.1 L0：模型客户端与 4 协议适配器（重试、退避与 `finish_reason`）

#### (1) 规范化 `finish_reason`
在 `src/xsgent/llm.py` 中：
- `TurnComplete` 新增三个带默认值的可选字段（向后兼容全部既有调用方与单测）：
  ```python
  @dataclass(frozen=True)
  class TurnComplete:
      turn: AssistantTurn
      usage: TokenUsage | None = None
      finish_reason: str | None = None
      retry_count: int = 0
      retry_backoff_ms: int = 0
  ```
- 提供纯函数 `normalize_finish_reason(raw: str | None) -> str | None`，将各协议结束原因统一到封闭规范值：
  - `"stop"` / `"end_turn"` / `"stop_sequence"` / `"completed"` → `"stop"`
  - `"tool_calls"` / `"tool_use"` / `"function_call"` → `"tool_calls"`
  - `"length"` / `"max_tokens"` / `"max_output_tokens"` → `"length"`
  - `"content_filter"` / `"safety"` / `"recitation"` / `"blocklist"` / `"prohibited_content"` → `"content_filter"`
  - `"refusal"` → `"refusal"`
  - 其余非空字符串小写保留；空串或 `None` 返回 `None`。
- 各协议透传：
  - `src/xsgent/llm.py`（`openai-chat`）：从最后一个带 `choice.finish_reason` 的 chunk 读取 `finish_reason`。
  - `src/xsgent/protocols/_convert.py`：`TurnAccumulator.complete(calls, *, finish_reason: str | None = None)` 将其传给 `TurnComplete`。
  - `src/xsgent/protocols/anthropic.py`：传入 `self._stop_reason`。
  - `src/xsgent/protocols/gemini.py`：传入 `self._finish_reason`。
  - `src/xsgent/protocols/openai_responses.py`：记录 `incomplete_details.reason` 或最终 `status`（`completed` / `incomplete`；若有函数调用且 `completed` 则为 `"tool_calls"`，否则 `"stop"`；`max_output_tokens` 为 `"length"`）。

#### (2) 真实 `retry_count` 与 `retry_backoff_ms`
- `src/xsgent/protocols/_http.py`：
  - `send()` 新增可选关键字参数 `retry_stats: dict[str, int] | None = None`（默认 `None`，保持签名兼容）。
  - 每次触发退避重试（429 / 5xx / 传输错误）时累加 `retry_stats["retry_count"] += 1`、`retry_stats["retry_backoff_ms"] += round(delay * 1000)`。
- `src/xsgent/protocols/__init__.py`：
  - `stream_turn()` 新增可选 `retry_stats: dict[str, int] | None = None` 并透传给 `send()`。
- `src/xsgent/llm.py`：
  - `LLM` 维护 `self._last_retry_stats: tuple[int, int] = (0, 0)` 及只读属性 `last_retry_stats -> tuple[int, int]`、`api_kind -> str`、`provider_id -> str`。
  - 每次 `stream_turn()` 开始重置计数，汇总三类重试：
    1. 协议适配器 `send()` 传入的 `retry_stats`（HTTP 429/5xx/连接退避）；
    2. `stream_turn()` 内首字前 `_StreamInterrupted` 的断流重试次数与 `delay * 1000`；
    3. `openai-chat` 路径（自建 `DefaultAsyncHttpxClient` 时）：通过轻量 `contextvars.ContextVar` + `httpx` `event_hooks`（`request` / `response`）统计单次逻辑调用中 OpenAI SDK 实际发出的额外 HTTP 请求次数（`attempts - 1`）以及前一次响应结束到下一次请求发出之间的退避毫秒数；另外 `_stream_once` 的 HTTP 400 参数回退重试也计入 `retry_count`。
  - 正常结束时写入 `TurnComplete(..., retry_count=..., retry_backoff_ms=...)`；抛 `LLMError` 前同样更新 `self._last_retry_stats`，使 `loop.py` 在成功和失败两条路径都能读到真实值。

---

### 2.2 L1：内核遥测采集补全

#### (1) Harness 版本与配置指纹（`telemetry.py` + `session.py` + `loop.py`）
- `src/xsgent/agent/telemetry.py` 新增进程级缓存函数 `harness_fingerprint() -> dict[str, Any]`：
  - 返回 `{"xsgent_version": __version__, "harness_git_sha": str | None}`；
  - `harness_git_sha` 通过轻量读取源码所在仓库 `.git/HEAD`（若指向 ref 再读对应文件，或短超时 `git rev-parse --short HEAD` 回退）并截断为前 7–12 位，单进程只算一次，失败静默返回 `None`（绝不影响启动与离线打包运行）。
- `src/xsgent/agent/session.py`：
  - `SessionStore.create()` 在 `meta` 事件中追加 `"xsgent_version"` 与 `"harness_git_sha"`。
- `src/xsgent/agent/loop.py`：
  - `turn/started` 与 `turn/completed` 增加 `"harness"` 字段：
    ```json
    {
      "xsgent_version": "0.1.0",
      "harness_git_sha": "645aac5",
      "protocol": "openai-chat",
      "provider": "deepseek",
      "defer_builtin_tools": true,
      "sandbox_mode": "workspace-write",
      "approval_policy": "ask",
      "prompt_hash": "a1b2c3d4e5f6",
      "tools_hash": "9876543210ab"
    }
    ```
  - `turn/completed` 中补填本回合最新的 `prompt_hash` / `tools_hash`（来自 `_emit_context_snapshot`）。

#### (2) LLM 调用与间隔遥测（`loop.py`）
- `Agent` 维护每个 session 的上次 LLM 完成单调时间戳 `self._last_llm_done_mono: float | None`（首调为 `None`）。
- `llm/call` 事件（成功与失败均适用）补充/修复字段：
  - `retry_count` / `retry_backoff_ms`：接入真实值，同时传给 `acc.add_llm(..., retry_backoff_ms=retry_backoff_ms)`，使 `timing_ms.llm_retry` 生效；
  - `finish_reason`：来自 `TurnComplete.finish_reason`（规范化值）；
  - `protocol` / `provider`：来自 `getattr(self._llm, "api_kind", None)` / `getattr(self._llm, "provider_id", None)`；
  - `gap_ms`：距上一次主模型调用结束的毫秒间隔（首次为 `None`）。

#### (3) 工具、编辑、过滤与延迟发现结构化元信息（`telemetry.py` + `tools.py` + `mcp_discovery.py` + `loop.py`）
- `CommandMeta`（`telemetry.py`）新增：
  - `output_compacted_chars: int = 0`（精简后正文字符数，不含留底提示前或实际交付长度）；
  - `filter_fallback_reason: str | None = None`（透传 `FilterResult.fallback_reason`）。
  - 在 `tools.py` 调用 `compact_output()` 后填充这两个字段。
- `ToolExecMeta`（`telemetry.py`）新增：
  - `target_paths: list[str] = field(default_factory=list)`：
    - `read_file` / `write_file` / `edit_file` / `multi_edit` / `outline` / `read_symbol` / `find_symbol` / `lsp_*` / `grep`（当指定具体文件时）写入相对工作区显示路径（规范化 POSIX 风格，最多保留 20 个）；
    - `_emit_tool_telemetry()` 仅在非空时输出 `"target_paths"` 到 `tool/executed`，控制 JSONL 体积。
  - `edit_lines_added: int = 0`、`edit_lines_removed: int = 0`：
    - `write_file` / `edit_file` / `multi_edit` 成功时根据变更 diff 统计增删行数，在 `tool/executed` 中输出 `"edit": {"added_lines": ..., "removed_lines": ...}`（仅编辑工具且有变更时输出）。
  - `discovery: dict[str, Any] | None = None`：
    - `mcp_discovery.py` 的 `mcp_search_tools` 写入 `{"action": "search", "query": args.query, "total_matches": len(matches), "returned": len(page), "deferred_builtin_hits": ...}`；
    - `mcp_call_tool` 写入 `{"action": "call", "target_tool": args.name, "target_source": target_tool.source, "is_deferred_builtin": args.name in DEFERRED_BUILTIN_TOOLS}`；
    - `_emit_tool_telemetry()` 输出 `"discovery"` 字段。

#### (4) 回合中插话与净改动统计（`loop.py` + `telemetry.py`）
- `TurnAccumulator` 新增 `interjections: int = 0` 并纳入 `counts_dict()`。
- `_inject_interjections()` 每注入一条插话时：
  - `acc.interjections += 1`；
  - 写入 `session.record_telemetry("turn/interjection", {"step": self._current_step, "chars": len(text)})`。
- 回合结束净改动（可选、低开销）：
  - 若本回合存在成功的写/改工具且本回合建有 git checkpoint（且非远程工作区），在 `turn/completed` 结束前异步执行轻量 `git diff --numstat <checkpoint_commit>`（2 秒超时，失败静默跳过），在 `turn/completed` 写入 `"git_net_diff": {"files": N, "added": A, "removed": R}`。

#### (5) Worktree 与 Swarm 协作遥测（`loop.py` + `board.py` + `swarm.py`）
- `loop.py`：
  - `_close_worktree()` 返回结构化摘要并写入 `subagent/completed` 的 `worktree` 字段：`{"id": rec.id, "branch": rec.branch, "state": rec.state, "changed_files": len(rec.changed_files), "out_of_scope_files": list(rec.out_of_scope_files), "merged": rec.state == "merged", "conflict": rec.state == "conflict", "empty_discarded": rec.state == "discarded"}`；
  - `worktree_apply` 执行后追加 `session.record_telemetry("worktree/applied", {"worktree_id": ..., "check_only": ..., "ok": ..., "conflict": ..., "conflict_files": ...})`。
- `board.py` & `swarm.py`：
  - `Task` 增加运行时观测字段 `created_mono: float`、`first_claimed_mono: float | None`、`rejected_count: int`；
  - `SwarmRuntime.summary_metrics()` 新增：
    - `queue_wait_ms_total`、`queue_wait_ms_avg`（从任务创建到首次领取的等待时长）；
    - `tasks_rejected_once`（至少被打回一次的任务数）、`tasks_reapproved`（被打回过但最终 `completed` 的任务数）、`reapproval_rate`；
    - `worker_idle_ratio`（`asleep / (active + asleep)`）；
    - `avg_attempts_per_task`。

---

### 2.3 L3：审计归约、新坏味道规则、Cohort 对比与 RSI 联动

#### (1) 单会话归约扩展（`src/xsgent/app/audit/aggregator.py`）
`build_session_audit()` 升级 `schema_version` 为 `"1.2"`，保留全部现有键，新增/增强以下结构：

- **`session`**：
  - `xsgent_version`：优先取 `meta.xsgent_version` → `turn/started.harness.xsgent_version` → `"unknown"`（不再用当前运行 `__version__` 覆盖旧会话）。
  - `harness_git_sha`：优先取 `meta.harness_git_sha` → `turn/started.harness.harness_git_sha` → `None`。
  - `harness`：汇聚本会话最新的 harness 配置指纹（`protocol`、`provider`、`defer_builtin_tools`、`prompt_hash`、`tools_hash` 等）。
  - `task_archetype`：纯函数 `classify_task_archetype(audit_signals) -> str`，零成本规则判定：
    - `swarm_orchestration`（使用过 swarm 或 subagent ≥ 3）
    - `media_analysis`（使用过 `media_*` 工具或 `media-log` 过滤包或 `ffmpeg`/`ffprobe` 命令）
    - `remote_ops`（使用过 `ssh_exec` 或 `session.remote` 非空或 `ssh` 命令占比高）
    - `build_debug`（使用过 `cmake`/`make`/`ninja`/`ctest`/`pytest`/`cargo`/`go`/`gcc`/`clang` 且有编译/测试验证失败修复）
    - `multi_file_refactor`（编辑不同文件数 ≥ 3）
    - `single_file_edit`（编辑不同文件数 1–2）
    - `qa_research`（无编辑文件、以阅读/搜索/问答为主）
    - `general`（兜底）

- **新增顶层段 `outcome_and_rework`**：
  - `edit_verify_loop`：`turns_with_edits`、`turns_with_edits_verified`、`verify_coverage_rate`、`verify_runs`、`first_pass_verify_ok`、`first_pass_verify_rate`、`final_verify_green_turns`、`final_verify_green_rate`、`fix_cycles`、`fix_cycle_steps`、`syntax_errors_caught`、`syntax_fix_steps_avg`。
  - `edit_churn`：`edited_files_count`、`total_edits`、`repeat_edited_files`（≥3 次编辑的文件清单与次数）、`max_edits_single_file`、`gross_lines_changed`、`net_lines_changed`、`churn_ratio`。
  - `user_friction`：`interjections`（合并 `turn/interjection` 事件与历史 `[用户在你工作时补充]` 消息）、`rewinds`、`rewind_rate`、`model_escalations`（在报错或连续失败步骤后通过 `session/model` 切换模型的次数）、`cancellations_total`、`cancellations_early`（`wall_ms < 5000`）、`cancellations_late`（`wall_ms >= 30000`）、`thumbs_up`、`thumbs_down`。

- **扩展 `context_and_cache`**：
  - `same_model_cold_starts`：每条补充 `gap_ms` 与 `cause`（`gap_ms >= 300_000` 为 `"ttl_expiry"`；`gap_ms < 300_000` 为 `"unexpected_miss"`；缺时间戳为 `"unknown"`）；新增 `unexpected_cold_starts_count`、`ttl_cold_starts_count`。
  - `context_trimmed`：`calls_trimmed`、`dropped_turns_total`、`shortened_tools_total`、`dropped_messages_total`。
  - `post_compaction_reread`：分析每次 `compaction` 之前已读文件路径集合与之后 10 步内重新读取的路径交集，输出 `compactions_analyzed`、`pre_files`、`reread_files`、`reread_rate`、`sample_files`。
  - `residency_cost`：按工具累计 `est_output_tokens * surviving_steps`（`surviving_steps` = 该工具产出到下一次 compaction 或会话结束之间经历的主 LLM 调用步数），输出 `total_token_steps`、`by_tool`（Top 10）。
  - `read_efficiency`：统计 `read_file`/`read_symbol` 读过的文件路径集合 vs 后续被编辑、或被命令/助手文本引用的路径集合，输出 `files_read`、`files_used`、`wasted_read_files`、`wasted_read_rate`。
  - `token_estimator_calibration`：对同时含 `estimated_prompt_tokens > 0` 与 `usage.prompt_tokens > 0` 的 `llm/call` 计算 `ratio = est / actual`，输出 `samples`、`ratio_p50`、`ratio_p95`、`mean_bias_pct`、`by_model`。

- **扩展 `commands.compaction_stats`**：
  - 新增 `raw_chars_total`、`compacted_chars_total`、`saved_chars_total`、`est_saved_tokens`、`compression_ratio`、`fallback_count`、`by_fallback_reason`、`unrecalled_retry_suspects`（输出被精简、未被 `result_read`/`result_search` 回读、且紧接着 2 步内同一 `command_prefix` 再次失败的次数）。

- **扩展 `tools`**：
  - `discovery_funnel`：`search_calls`、`empty_searches`、`empty_search_rate`、`searches_followed_by_call`、`search_to_call_rate`、`mcp_call_invocations`、`deferred_builtin_calls`、`deferred_builtin_bypasses`。
  - `symbol_nav`：`symbol_calls`（`outline`/`read_symbol`/`find_symbol`/`lsp_*`）、`raw_explore_calls`（`read_file`/`grep`/`glob`）、`symbol_adoption_rate`。

- **新增顶层段 `llm_reliability`**：
  - `finish_reasons`（总体及按模型计数，`length_truncations` 单独给出）；
  - `retries`：`total_retry_count`、`total_retry_backoff_ms`、`retried_calls`、`by_protocol`、`by_model`；
  - `by_protocol`：按协议统计 `calls`、`errors`、`retries`、`retry_backoff_ms`、`avg_ttft_ms`、`avg_duration_ms`、`cache_hit_rate`。

- **扩展 `subagents`**：
  - `duplicate_exploration`：扫描子代理会话与父会话的读取路径（`target_paths` 及旧日志消息兜底），统计 `parent_reread_files`、`parent_reread_rate`、`sibling_overlap_files`、`sibling_overlap_rate`；
  - `worktree_outcomes`：`used`、`merged`、`empty_discarded`、`conflict`、`abandoned`、`out_of_scope_count`。

#### (2) 坏味道规则升级（`src/xsgent/app/audit/sensors.py` + `rsi.py`）
- **升级 R06（`R06_CACHE_THRASHING`）**：过滤 `cause == "ttl_expiry"` 的跨轮冷启动，仅对 `unexpected_miss` / `unknown` 计数告警，消除用户长时间思考导致的误报。
- **新增 R13–R18（全为确定性纯函数，支持缺省空字段安全降级）**：

| 规则 ID | 严重度 | 类别 | `rsi_class` | 触发条件 |
|---|---|---|---|---|
| `R13_SILENT_CONTEXT_TRIM` | `medium` | `context` | `C-tool` | `context_trimmed.calls_trimmed >= 2` 或 `shortened_tools_total >= 3` |
| `R14_COMPACTION_AMNESIA` | `medium` | `context` | `B-prompt` | `post_compaction_reread.reread_files >= 2` 且 `reread_rate >= 0.4` |
| `R15_OUTPUT_TRUNCATION` | `high` | `reliability` | `config` | `llm_reliability.finish_reasons.length >= 1` |
| `R16_UNVERIFIED_OR_CHURNING_EDITS` | `medium` | `quality` | `B-prompt` | (`turns_with_edits >= 2` 且 `verify_coverage_rate < 0.5`) 或 (`churn_ratio >= 3.0` 且 `gross_lines_changed >= 80`) 或 (`fix_cycles >= 3`) |
| `R17_FILTER_UNDERREPORT_SUSPECT` | `medium` | `context` | `C-filter` | `unrecalled_retry_suspects >= 2` 或 `fallback_count >= 2` |
| `R18_USER_STEERING_FRICTION` | `medium` | `ux` | `B-prompt` | `interjections >= 2` 或 `model_escalations >= 1` 或 `cancellations_late >= 2` |

- `rsi.py` 的 `_summarize_rule()` 补齐 `R13`–`R18` 的跨会话动态聚合文案与 breakdown。

#### (3) 跨会话聚合与 Cohort 对比（`aggregator.py` + 新增 `src/xsgent/app/audit/cohort.py`）
- `build_multi_session_audit()` 支持可选 `archetype: str | None = None` 过滤，并新增跨会话汇总：
  - `by_archetype`：按任务类型切片的会话数、均耗时、均 Token、验证覆盖率、首次验证通过率、硬错率、健康分；
  - `by_harness_version`：按 `(xsgent_version, harness_git_sha)` 分组的对比汇总；
  - `by_protocol`：按协议维度的调用、重试、退避、延迟与缓存对比；
  - `outcome_summary`、`context_roi_summary`、`discovery_summary`、`filter_roi_summary`、`estimator_calibration`、`llm_reliability_summary`。
- 新增 `src/xsgent/app/audit/cohort.py`：
  - `compare_cohorts(before_audits, after_audits, *, before_label, after_label) -> dict[str, Any]`；
  - `build_cohort_comparison(store, *, split_date=None, from_commit=None, to_commit=None, from_version=None, to_version=None, since_days=None, cwd=None, model=None, archetype=None) -> dict[str, Any]`；
  - `format_cohort_text(report: dict[str, Any]) -> str`：输出清晰的指标 Before → After 与变化幅度表（含样本量提示，样本 < 3 标低样本提醒）；
  - 通过 `src/xsgent/app/audit/__init__.py` 公开导出。

---

### 2.4 L4：CLI、图表、Web 与 Evals 联动

1. **CLI (`src/xsgent/cli.py`)**：
   - 新增 `xsgent audit compare`：支持 `--split-date YYYY-MM-DD`、`--from-commit` / `--to-commit`、`--from-version` / `--to-version`、`--since`、`--model`、`--archetype`、`--cwd`、`--format text|json`、`--redact standard|strict|none`；
   - `xsgent audit stats --multi` / `xsgent audit export --multi` 支持 `--archetype` 过滤。
2. **文本 & 离线 HTML 报告 (`charts_text.py` / `charts_html.py`)**：
   - 单会话报告新增「结果质量与返工」「上下文 ROI 与估算校准」「工具发现与输出过滤漏斗」「LLM 可靠性（重试/截断/协议）」「协作与 Worktree」区块；
   - 多会话报告新增「任务类型分布（Archetype）」「Harness 版本切片」「协议可靠性」「结果与上下文 ROI 总览」。
   - 严格保持零外链自包含 HTML（不引入 CDN / 外部脚本）。
3. **Web 审计面板 (`web/server.py` + `web/static/js/audit.js`)**：
   - 新增 `/api/audit/compare`（强制经过 `redact_audit_payload`，默认 `standard`）；
   - `/api/audit/multi` 支持 `archetype` 查询参数；
   - `audit.js` 增量渲染结果返工、上下文 ROI、工具漏斗、LLM 可靠性、任务类型分桶与 Harness 版本对比卡片（纯 DOM API，遵守 CSP）。
4. **评测运行器 (`evals/run.py`)**：
   - `session_stats()` 新增提取 `verify_coverage_rate`、`first_pass_verify_rate`、`retry_count`、`finish_length_count`、`edit_churn_lines`、`cost_usd`；
   - `summarize()` 新增：
     - `pass_at_k`（任一 attempt 通过即算过，按任务均值）；
     - `pass_pow_k`（全部 attempt 通过才算过，反映 Harness 稳定性）；
     - `cost`（平均单次费用，结合 `magpie_prices()` 自动定价）；
   - `format_table()` 与 `compare()` 在 `repeat > 1` 或存在费用数据时展示 `pass^k`、`pass@k` 与费用变化。

---

## 3. 实施阶段与验收清单

- **Phase 1（L0 + L1 采集）**：`llm.py`、`protocols/{_http,_convert,anthropic,gemini,openai_responses,__init__}.py`、`agent/{telemetry,session,tools,mcp_discovery,loop,board,swarm}.py` + 单测。
- **Phase 2（L3 归约 + 规则 + Cohort + Evals）**：`app/audit/{aggregator,sensors,rsi,cohort,__init__}.py`、`evals/run.py` + 单测。
- **Phase 3（L4 展示 + 全量验证）**：`app/audit/{charts_text,charts_html}.py`、`cli.py`、`web/server.py`、`web/static/js/audit.js` + 单测与文档状态回填。
- **最终验收门禁**：
  1. `uv run pytest` 全量通过（含新增覆盖 0013 全部能力的单元测试）；
  2. `uv run ruff check .` 0 issues；
  3. `uv run pyright` 0 errors；
  4. `node --check src/xsgent/web/static/js/audit.js`（若本机有 node）语法通过；
  5. 人工逐项核对 0013 全部 6 大模块与 0008 分层红线。
