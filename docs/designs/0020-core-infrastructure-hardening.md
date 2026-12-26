# 0020 内核基建加固：Delta 指令、安全票据与权限护栏、持久化收件箱、C5 单源契约与插件快照

- **日期**：2026-12-26
- **状态**：已实施（Phase 1–5 已完成集成与验收，实际范围与修订见决策 [0033](../decisions/0033-core-infrastructure-hardening-implementation.md)）
- **实施修订**：以现有 JSONL 的 `type` 为准。回合占位按外层回合 ID 严格配对，恢复项必须显式确认，后续成功回合不能触发重发。配对防重放缓存满时拒收新票，不淘汰仍有效的记录；单次消费范围为当前服务实例。权限规则先于工具分派，显式拒绝不可被已有记忆覆盖。协议覆盖按 §4.2 的 66 项清单核验，显式处理别名及数组、null 响应。插件重载须考虑部分加载失败和旧回合连接隔离。
- **定位**：在不推翻现有 L0–L4 分层架构、不破坏 KV Prefix Cache、不引入前端构建链的前提下，补齐 `xsgent` 在**上下文增量同步、Web 认证与 MCP 权限安全、跨前端持久化收件箱与崩溃感知、Web RPC 单一契约源、以及扩展体系热重载隔离**五方面的内核基建缺口。
- **前置与关联文档**：
  - [0005 扩展体系：MCP 与插件分层](./0005-extensions-and-plugins.md)（E2–E4 待实现基线）
  - [0008 分层架构重整指导](./0008-layered-architecture-guide.md)（R1–R7 依赖规则、C1–C5 核心契约）
  - [决策 0018 MCP 客户端](../decisions/0018-mcp-client.md)
  - [决策 0030 Windows 会话 IPC 与 CLI](../decisions/0030-windows-session-ipc-and-cli.md)
  - [决策 0031 Harness 运行可靠性与上下文可观测性升级](../decisions/0031-harness-reliability-and-observability.md)（本设计严格沿用其 4 条架构红线）
  - [决策 0032 会话级系统提示词冻结快照与增量提醒机制](../decisions/0032-session-prompt-snapshot.md)
- **关联源码**：
  - L0：`src/xsgent/config.py`、`src/xsgent/paths.py`
  - L1：`src/xsgent/project_context.py`、`src/xsgent/agent/session.py`、`src/xsgent/agent/recovery.py`、`src/xsgent/agent/loop.py`、`src/xsgent/agent/tools.py`、`src/xsgent/agent/permissions.py`、`src/xsgent/agent/approval.py`
  - L2：`src/xsgent/extensions/api.py`、`src/xsgent/extensions/loader.py`、`src/xsgent/extensions/runtime.py`、`src/xsgent/extensions/features.py`、`src/xsgent/extensions/mcp_client.py`、`src/xsgent/extensions/builtin/openviking.py`
  - L3：`src/xsgent/app/commands.py`、`src/xsgent/app/turns.py`、`src/xsgent/app/inbox.py`（新增）、`src/xsgent/app/pairing.py`（新增）
  - L4：`src/xsgent/web/server.py`、`src/xsgent/web/hub.py`、`src/xsgent/web/staged_store.py`、`src/xsgent/web/idempotency.py`、`src/xsgent/web/protocol.py`（新增）、`src/xsgent/web/ops/`（新增）、`src/xsgent/tui/app.py`、`src/xsgent/desktop/service.py`、`src/xsgent/desktop/app.py`、`src/xsgent/cli.py`

---

## 0. 范围、现状基线与架构红线

### 0.1 源码核查基线（避免重复造轮子）

动手前先确认仓库里**已经存在**的机制，实施时必须复用而非重写：

| 领域 | 仓库现状（已存在） | 本设计要补齐的真缺口 |
|---|---|---|
| 提示词冻结与增量通知 | `0032` 已实现 `# Environment` / `# Project instructions` / `# Persona` / `# Permissions` 首轮冻结，并对权限变更实现了末尾追加 `[系统通知] [系统权限变更]` + `notified_permission` 幂等落盘 | `AGENTS.md` / `XSGENT.md` / `SOUL.md` / `USER.md` 中途修改后仍需手动 `/prompt reload`（会打碎 KV 缓存），缺同构的 Append-Only Delta 注入 |
| Web 认证 | `web/server.py` 已有 `desktop_health` / `desktop_shutdown` 的 HMAC challenge；登录态使用 `HttpOnly` Cookie | CLI `xsgent web` 与桌面端 `Endpoint.login_url()` 仍直接拼永久 `?token=<web-token>`，易泄露到浏览器历史、终端回滚与代理日志 |
| MCP 权限与工具元信息 | `Tool` 已有 `read_only: bool` 字段；`settlement.py` 和只读子代理已消费它；非 danger 模式下未信任 MCP 工具走 `ApprovalService` | `McpServerConfig` 缺显式只读白名单 `read_only_tools`；`SandboxMode.READ_ONLY` 下 `loop.py` 未拦截 `trust=True` 或历史 `allowed-session` 记住的非只读 MCP 工具；缺统一的 `allow/ask/deny` 规则表 |
| 暂存、幂等与崩溃恢复 | L4 `web/staged_store.py`（SQLite WAL）、`web/idempotency.py`（LRU+SQLite+并发合并）与 L1 `agent/recovery.py`（末尾悬空 `tool_calls` 补尾 + 租约保护）已落地 | 暂存与幂等锁在 L4 `web/`，TUI `queue/staged/interjections` 全在内存；`recovery.py` 无法感知“追加 `user` 之后、首条 `assistant` 产出之前”的崩溃 |
| Web 传输与背压 | `hub.py` 已有每连接有界队列 `_MAX_CLIENT_QUEUE = 5000`（慢连接独立断开）与单调 `stream_rev` 缺帧 `resyncStream()` | `hub.py` 膨胀至 3960 行、66 个无类型 `args: dict[str, Any]` 的 `op_*` 方法；前后端契约纯手写易漂移 |
| 扩展与插件 | `PluginContribution` 已支持 `mcp_servers`、`tools`、`prompt_notes`、`summary`；`loader.py` 已隔离单个插件 `PluginError` | 缺 `0005` 的 E2–E4（`plugin.toml`、`hooks`/`commands`/`skills`）、重载失败回退旧快照、以及首轮 `prepare_turn()` 避免无限阻塞等待慢 MCP 握手 |

### 0.2 明确不做什么（红线与暂缓项）

1. **不做 Event Sourcing v2 全量存储重写**：沿用 JSONL 追加日志 + `_ReplayState` 增量补事件（承袭 `0031`）。
2. **不做 Step 级动态改写工具 Schema 或原地改写 `system_prompt`**：维护 KV Prefix Cache 命中率（承袭 `0031`/`0032`）。
3. **不做重启静默自动续跑排队任务**：编码 Agent 具有写文件 / Shell / MCP 副作用，重启发现中断或未消费队列时**一律降级为待用户确认的暂存恢复项**，绝不静默自动执行（承袭 `0031`）。
4. **不把 TUI 改造成 HTTP 客户端**：保持 L3 `xsgent.app` 进程内复用，不引入不必要的本地守护进程与序列化开销。
5. **不给 `web/static/` 引入 npm / bundler 构建步骤**：继续保持原生 ES Module 零构建前端，用脚本生成 `.d.ts` + `pytest` 契约测试兜底。
6. **本期暂缓**：Compaction 后台预计算摘要（避免未触及 80% 提前结束会话造成额外 Token 浪费）、Provider allow/deny policy（个人本地优先级低）、PTC/codemode。

### 0.3 分层合规与阶段依赖关系

所有新增模块严格服从 `tests/test_layering.py` 的 AST 静态守卫（**R1/R3/R4 存量白名单零新增**）：

| 新增/调整模块 | 所在层级 | 允许依赖 | 关键守卫要求 |
|---|---|---|---|
| `src/xsgent/agent/session.py` / `recovery.py` / `loop.py` / `permissions.py` / `approval.py` | L1 | L0、L1 | 严禁导入 `extensions`/`app`/`web`/`tui`（含 `TYPE_CHECKING`） |
| `src/xsgent/extensions/*` | L2 | L0、L1、L2 | 不导入 `app`/`cli`/`tui`/`web` |
| `src/xsgent/app/pairing.py` | L3 | 仅标准库（零第三方/零重型依赖） | 被 `web` 和 `desktop` 共同导入，避免 L4 横向依赖，且不拖慢桌面端启动 |
| `src/xsgent/app/inbox.py` | L3 | L0（`paths`/`attachments`/`logs`）+ 标准库 | 被 `web`、`tui`、`cli` 共同导入；不得导入 `textual` 或 `web` |
| `src/xsgent/web/protocol.py`、`src/xsgent/web/ops/*` | L4 | L0–L3、`web` 公开符号 | 严禁 `from xsgent.web.hub import _private`（遵守 R4） |

各阶段相互解耦，建议按性价比与风险从小到大依次合并（每个 Phase 可独立开 PR、独立跑全量测试、独立回滚）：

```mermaid
flowchart LR
    P1["Phase 1\n指令与人设 Delta 注入\n(L1, 小改动)"]
    P2A["Phase 2A\nWeb 短期配对票据\n(L3+L4, 小改动)"]
    P2B["Phase 2B\nMCP 只读护栏与权限规则\n(L0+L1+L2, 中改动)"]
    P3["Phase 3\n持久化 Inbox + turn/claim\n(L1+L3+L4, 中大改动)"]
    P4["Phase 4\nC5 单 Schema 源 + hub 拆分\n(L4, 中大重构)"]
    P5["Phase 5\n插件不可变快照 + E2–E4\n(L2+L3, 中大改动)"]

    P1 --> P3
    P2A --> P4
    P2B --> P5
    P3 --> P4
```

---

## 1. Phase 1：项目指令与人设变更走 Append-Only Delta 注入（L1）

> **目标**：当会话进行中途用户（或 Agent 自己）修改、新增或删除 `AGENTS.md` / `XSGENT.md` / `SOUL.md` / `USER.md` 时，下一回合**自动向模型通报增量变更**，同时**保持 `system_prompt` 首轮冻结文本字节不变**（KV Prefix Cache 零失效）。

### 1.1 设计原则

完全复用 `0032` 的 `# Permissions` 增量模式：

1. **前缀永不原地修改**：`session.instructions_snapshot` 与 `session.persona_snapshot` 在首轮冻结后只读，直到 `/compact` 或 `/prompt reload`。
2. **文件指纹快路径**：每回合开始先对候选文件路径做一次 `os.stat()`（比对 `(resolved_path, mtime_ns, size)`），无变化时 O(1) 返回，不做磁盘全文读取、不跑清洗模型。
3. **内容哈希幂等**：指纹变化时再读取内容并计算 `sha256`；仅当哈希与 `notified_instructions_hash`（或 `notified_persona_hash`）不同，才追加一条末尾系统通知并写审计事件，跨进程 `store.load()` 幂等不重复追加。
4. **小变更发 Diff，大变更发正文**：
   - 若旧基线非空、新内容非空，且 `difflib.unified_diff` 结果 `<= 1500` 字符（且不超过新正文长度的 80%），注入 unified diff；
   - 否则注入最新渲染后的正文（若项目指令超过清洗阈值，先走 `InstructionCleaning` 清洗，复用已有缓存机制）；
   - 若所有文件被删空，明确告知“项目指令文件已移除，原 `# Project instructions` 段落不再适用”。
5. **远端工作区与子代理边界**：
   - `session.depth > 0`（子代理）不做跨轮文件增量监控（子代理生命周期短且不直接承接用户编辑指令）；
   - 远端工作区（`session.remote is not None`）本期不做每轮 SSH `stat` 轮询（避免增加每轮网络 RTT），保留现有 `/prompt reload` 手动刷新。

### 1.2 数据结构与 JSONL 事件格式

#### 1.2.1 `src/xsgent/project_context.py` 新增辅助函数

新增公开类型与函数（供 L1 `agent/loop.py` 调用）：

```python
@dataclass(frozen=True)
class InstructionFingerprint:
    """指令文件集合的轻量 stat 指纹（不含正文内容）。"""

    entries: tuple[tuple[str, int, int], ...]  # (resolved_path, mtime_ns, size)


def instruction_candidate_paths(cwd: Path, home: Path | None = None) -> list[Path]:
    """返回全局 → 仓库根 → 工作区链上所有可能的 AGENTS.md / XSGENT.md 路径（有序去重）。"""


def stat_instruction_files(cwd: Path, home: Path | None = None) -> InstructionFingerprint:
    """仅对存在的候选文件执行 stat，返回确定性指纹；文件不存在或 OSError 跳过。"""
```

同理，在 `src/xsgent/persona.py`（L0）新增轻量 `stat_persona_files(home: Path | None = None) -> tuple[tuple[str, int, int], ...]`，覆盖 `SOUL.md` 与 `USER.md`。

#### 1.2.2 `src/xsgent/agent/session.py` 字段与事件扩展

在 `Session` 与 `_ReplayState` 中，与 `instructions_snapshot`、`persona_snapshot`、`notified_permission` 并列新增：

```python
# Session & _ReplayState 新增字段
notified_instructions_hash: str | None = field(default=None, repr=False)
notified_instructions_text: str | None = field(
    default=None, repr=False
)  # 最近一次已通报的全文，用于生成下次 diff
notified_persona_hash: str | None = field(default=None, repr=False)
notified_persona_text: str | None = field(default=None, repr=False)
```

新增两个会话事件（沿用 `record_telemetry` → `session/*` 命名约定）：

1. **`session/instructions` 兼容扩展**：首次冻结写入时附带 `"sha256": _sha256(frozen)`（旧日志无该字段时，重放按 `sha256(note)` 现场计算，完全兼容历史 JSONL！）。
2. **`session/instructions_notified`**：
   ```json
   {
     "kind": "session/instructions_notified",
     "workspace": "/abs/repo",
     "sha256": "<64-hex>",
     "note": "<最新完整渲染正文，空串表示已删空>"
   }
   ```
3. **`session/persona` 兼容扩展** + **`session/persona_notified`**：
   ```json
   {
     "kind": "session/persona_notified",
     "sha256": "<64-hex>",
     "note": "<最新完整人设正文，空串表示已删空>"
   }
   ```

在 `Session._reset_prompt_snapshots()` 与 `_ReplayState.apply_bytes()` 的 `compaction` / `session/prompt_snapshots_cleared` 分支中，将上述 4 个字段同步重置为 `None`。

在 `Session` 上新增公开方法（对称于 `record_permission_notified`）：

- `record_instructions_notified(self, workspace: str, digest: str, note: str) -> None`
- `record_persona_notified(self, digest: str, note: str) -> None`

### 1.3 `src/xsgent/agent/loop.py` 编排细节

在 `Agent` 实例上缓存内存态指纹（不落盘）：

- `self._last_instructions_fp: dict[str, InstructionFingerprint] = {}`（按 `session.id` 索引）
- `self._last_persona_fp: dict[str, tuple[tuple[str, int, int], ...]] = {}`

调用时机：在 `Agent._run_round()` 中，紧随 `self._sync_permission_notice(session)` 之后、追加本轮 `user` 消息之前，调用：

```python
await self._sync_instructions_notice(session)
self._sync_persona_notice(session)
```

`_sync_instructions_notice(session)` 精确流程：

1. 若 `session.depth > 0` 或 `session.remote is not None` 或 `session.instructions_snapshot is None`：直接返回。
2. 校验 `session.instructions_snapshot[0] == _workspace_key(self._registry)`；工作区已切换则跳过（跨目录不污染原工作区快照）。
3. 调用 `fp = stat_instruction_files(self._registry.root)`；若 `self._last_instructions_fp.get(session.id) == fp`：直接返回。
4. 更新 `self._last_instructions_fp[session.id] = fp`。
5. 如启用 `self._instruction_cleaning`，先异步执行 `await self._prepare_instructions(session)`（刷新清洗缓存）。
6. 采集最新渲染正文 `latest = _project_note(self._registry.root, session.depth, self._registry, self._instruction_cleaning) or ""`，计算 `digest = hashlib.sha256(latest.encode("utf-8")).hexdigest()`。
7. 取基线哈希 `prev_hash = session.notified_instructions_hash`（若为 `None`，取 `sha256(session.instructions_snapshot[1])`）；若 `digest == prev_hash`，返回（说明只是 `touch` 或注释空白未改实际渲染正文）。
8. 取 `prev_text = session.notified_instructions_text if session.notified_instructions_text is not None else session.instructions_snapshot[1]`，按 §1.1 规则生成 `delta_body`：
   - 若 `latest == ""`：`"项目指令文件（AGENTS.md / XSGENT.md）已移除或清空，系统提示词中原 # Project instructions 段落不再适用。"`
   - 否则尝试 `unified_diff(prev_text.splitlines(), latest.splitlines(), fromfile="previous", tofile="current", lineterm="")`；当 `prev_text` 非空且 diff 长度 `<= 1500` 且 `len(diff) <= int(len(latest) * 0.8)` 时输出 diff 代码块，否则输出完整 `latest`。
9. 追加消息并落盘：
   ```python
   text = (
       "[项目指令已更新] 磁盘上的项目指令文件（AGENTS.md / XSGENT.md）已变更，"
       "即日起以以下更新为准（系统提示词前缀保持冻结以维持缓存）：\n"
       f"{delta_body}"
   )
   session.append_message({"role": "user", "content": f"[系统通知] {text}"})
   session.record_instructions_notified(workspace, digest, latest)
   session.record_telemetry(
       "turn/instructions_notice",
       {
           "mode": "diff" | "full" | "cleared",
           "sha256": digest,
           "chars": len(text),
       },
   )
   self._on_notice("检测到项目指令变更，已向模型增量通报（前缀缓存未失效）。")
   ```

`_sync_persona_notice(session)` 同构实现，文案前缀为 `[人设已更新]`。

### 1.4 实施步骤与验收测试（Phase 1）

**实施步骤**：
1. 在 `src/xsgent/project_context.py` 与 `src/xsgent/persona.py` 添加 `stat_*` 轻量指纹函数。
2. 在 `src/xsgent/agent/session.py` 扩展 `Session`、`_ReplayState`、`_reset_prompt_snapshots()` 与事件重放（确保旧 JSONL 向后兼容）。
3. 在 `src/xsgent/agent/loop.py` 实现 `_sync_instructions_notice` / `_sync_persona_notice` 并接入 `_run_round()`（同时在首次冻结写入 `session/instructions` / `session/persona` 时写入 `sha256`）。
4. 新增 `tests/test_prompt_delta.py` 并跑全量回归。

**必须覆盖的测试用例**：
1. 首轮冻结后修改 `AGENTS.md` 少量内容 → 第 2 轮 `messages[0]`（`system_prompt`）与第 1 轮 **100% 字节一致**，且 `messages` 末尾收到 1 条 `[系统通知] [项目指令已更新]`（包含 unified diff）。
2. 第 3 轮未再修改 → 不再重复追加通知。
3. 无 `AGENTS.md` 启动并在第 1 轮冻结为空串 `""`，随后新建 `AGENTS.md` → 第 2 轮 `system_prompt` 仍字节不变，末尾收到完整正文更新通知。
4. 删除已有 `AGENTS.md` → 第 2 轮收到“已移除”通知。
5. 跨进程 `store.load()` 后继续对话且文件未变 → 不重复发通知；文件再次修改 → 基于上次通报文本计算新 diff。
6. 仅 `os.utime()` 改 `mtime` 但内容不变 → 不发通知。
7. 触发 `/compact` 或 `/prompt reload` 后 → 快照与 `notified_instructions_hash` 清零，下轮最新正文重新冻结进 `system_prompt`，不再额外发旧 delta。
8. 修改 `SOUL.md` → 同样触发 `[系统通知] [人设已更新]` 且 `system_prompt` 字节不变。

---

## 2. Phase 2：Web 短期配对票据 + MCP 统一权限护栏

> 本阶段拆分为两个互不依赖的子包 **2A** 与 **2B**，可分别合入。

---

### 2A. Web 短期配对票据（HMAC Ticket，L3 + L4）

> **目标**：消除 CLI 启动输出、浏览器打开 URL 及桌面端复制链接中的永久 `?token=<web-token>`，改为 **5 分钟有效、单次消费、基于主令牌 HMAC 派生** 的短期配对票据 `?ticket=...`。

#### 2A.1 分层与模块设计

新增纯标准库 L3 模块 `src/xsgent/app/pairing.py`（仅导入 `hashlib`、`hmac`、`secrets`、`time`、`threading`、`collections`，零外部依赖，同时供 `xsgent.web` 与 `xsgent.desktop` 调用）：

```python
PAIRING_TICKET_TTL_SECONDS = 300  # 默认 5 分钟有效
PAIRING_CLOCK_SKEW_SECONDS = 30  # 允许 ±30 秒时钟微偏
PAIRING_TICKET_PREFIX = "v1"
MAX_CONSUMED_NONCES = 4096  # 服务端已消费 nonce 集合上限


def create_pairing_ticket(
    master_token: str,
    *,
    ttl_seconds: int = PAIRING_TICKET_TTL_SECONDS,
    now: float | None = None,
    nonce: str | None = None,
) -> str:
    """基于 master_token 生成短期配对票据：v1.<exp>.<nonce>.<sig>。"""
    # exp = int((now or time.time()) + ttl_seconds)
    # nonce = nonce or secrets.token_hex(12)  # 96-bit 随机值
    # msg = f"xsgent-pair:{PAIRING_TICKET_PREFIX}:{exp}:{nonce}".encode("utf-8")
    # sig = hmac.new(master_token.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]
    # return f"{PAIRING_TICKET_PREFIX}.{exp}.{nonce}.{sig}"


class PairingTicketVerifier:
    """线程安全的票据校验器：验签 + 验有效期 + 单次消费防重放。"""

    def __init__(self, master_token: str, *, max_consumed: int = MAX_CONSUMED_NONCES) -> None: ...
    def verify_and_consume(self, ticket: str, *, now: float | None = None) -> bool:
        """校验格式、HMAC（compare_digest）、未过期且未消费；通过后登记 nonce 并返回 True。"""
```

关键安全细节：
- **防重放**：`PairingTicketVerifier` 维护 `OrderedDict[str, int]`（`nonce -> exp`），每次校验先清理已过期条目，再检查 `nonce in self._consumed`；命中则拒绝，通过则记录并按 `max_consumed` 淘汰最旧条目。
- **独立会话 Cookie 派生**：`server.py` 现有 `cookie_value = sha256(b"xsgent-web:" + token)` 维持兼容（重启服务不掉登录），但 URL 永远不再暴露 `master_token`。
- **可复用同一主密钥跨进程签发**：因为桌面壳（`desktop/app.py`）和 Web 服务（`web/server.py`）共用 `~/.xsgent/web-token`，桌面壳无需额外 HTTP 请求，直接调用 `create_pairing_ticket(read_token())` 即可本地签发短期票据！

#### 2A.2 各端接入清单

1. **`src/xsgent/web/server.py`**：
   - `create_app(hub, token)` 初始化 `tickets = PairingTicketVerifier(token)`。
   - `GET /`（`index` handler）：
     - 若存在 query 参数 `ticket`：调用 `tickets.verify_and_consume(ticket)`，成功则 `signed_in(request)`（写 `HttpOnly` Cookie + 303 重定向至 `/` 剥离地址栏参数）；失败返回 401 登录页并提示“配对链接已过期或已使用，请重新打开或输入访问令牌”。
     - 若存在旧 query 参数 `token`：**不再直接放行**（彻底堵住 URL 泄露主令牌的口子），返回 401 登录页并提示“已停用地址栏永久令牌，请在此粘贴 `~/.xsgent/web-token` 登录或使用最新配对链接”。（如存在自动化脚本依赖，可加环境变量 `XSGENT_WEB_ALLOW_QUERY_TOKEN=1` 作为显式逃生口，默认关闭。）
   - `POST /login`：继续接受永久 `~/.xsgent/web-token`（表单体不进 URL / Referer / 浏览器历史），作为无链接时的兜底登录方式。
   - `serve()`（第 1352 / 1367 行）：
     - 终端 TTY 打印的每个 URL 改为 `f"{url}?ticket={create_pairing_ticket(token)}"`（注意：若打印多个监听地址，每个 URL 或自动打开浏览器需**各自生成独立 ticket**，因为 ticket 是单次消费的！自动打开浏览器用一张专属 ticket，终端打印给用户手点的再发独立 ticket，或支持“单次消费”并给 CLI 打印额外提示“链接 5 分钟内单次有效，也可复制 `~/.xsgent/web-token` 登录”）。
2. **`src/xsgent/desktop/service.py`**：
   - `Endpoint.login_url(self, token: str)`：校验 `probe_xsgent_server` 后返回 `f"{self.url}?{urlencode({'ticket': create_pairing_ticket(token)})}"`。
3. **`src/xsgent/cli.py`**：
   - 更新 `xsgent web` 帮助文案（第 1382 行），说明启动地址带 5 分钟一次性配对票据，长期令牌保存在 `~/.xsgent/web-token`。

#### 2A.3 验收测试（Phase 2A）

新增 `tests/test_web_pairing.py`：
1. 有效 ticket 首次访问 `GET /?ticket=...` → 303 到 `/` 且下发 `HttpOnly` Cookie。
2. 同一 ticket 第二次访问 → 401（防重放）。
3. 超过 TTL（`now + 331`）的 ticket → 401。
4. 篡改 `exp`、`nonce` 或签名任一字节 → 401。
5. `GET /?token=<master>` 默认被拒（401），`POST /login` 表单提交 `<master>` 仍可正常登录（303 + Cookie）。
6. `Endpoint.login_url()` 生成的 URL 包含 `ticket=` 而非 `token=`，且能成功登录 `create_app()`。

---

### 2B. MCP 统一权限护栏与有序规则引擎（L0 + L1 + L2）

> **目标**：修补 `SandboxMode.READ_ONLY` 下非只读 MCP/插件工具可能绕过只读保护的漏洞，并建立覆盖**内置工具 + MCP 工具 + 插件工具**的统一有序权限裁决规则（`allow / ask / deny`，最后匹配胜）。

#### 2B.1 第一层修补：`READ_ONLY` 模式对外部非只读工具的强拦截

1. **配置层（`src/xsgent/config.py`）**：
   - `McpServerConfig` 新增只读分类白名单字段：
     ```python
     read_only_tools: tuple[
         str, ...
     ] = ()  # 明确无副作用的只读工具（原始工具名），仅由配置或可信产品插件设置
     ```
   - 保持 `0005` §3.1 原则：**绝不读取远端 MCP 服务器自报的 `readOnlyHint`**。
   - `_parse_mcp_servers()` 支持从 `[mcp_servers.<name>]` 读取可选 `read_only_tools = [...]`。
2. **传输与内置插件层（`src/xsgent/extensions/mcp_client.py`、`builtin/openviking.py`）**：
   - `McpToolInfo` 新增 `read_only: bool = False`；`_list_tools()` 设置 `read_only = (tool.name in config.read_only_tools)`。
   - `_wrap()` 构造 `Tool(...)` 时透传 `read_only=info.read_only`（这样同时自动让 `settlement.py` 准确区分 `cancelled` vs `unknown`、让只读子代理安全暴露只读 MCP 工具，并允许只读 MCP 工具并发执行）。
   - `src/xsgent/extensions/builtin/openviking.py`：把已确认纯只读的检索/阅读工具集合（如 `search`、`find`、`read`、`list`、`tree`、`glob`、`grep`、`health`、`rule_search`、`session_history`）同时写入 `read_only_tools`（保持原有 `auto_approve_reads` 对 `trusted_tools` 的控制不变）。
3. **内核执行层（`src/xsgent/agent/loop.py` 第 3962 行附近）**：
   - 外部工具判定条件：`is_external = tool.source.startswith(("mcp:", "plugin:"))`。
   - 严格按以下裁决矩阵执行（在现有 `requires_approval` 检查之前插入 `READ_ONLY` 保护）：

| 当前 `SandboxMode` | `tool.read_only` | `tool.requires_approval` | 行为 |
|---|---|---|---|
| `READ_ONLY` | `True` | `False` | 直接放行 |
| `READ_ONLY` | `True` | `True` | 普通审批（`requested_mode=None`） |
| `READ_ONLY` | `False` | 任意（含 `trust=True`！） | **强制升权审批**：`requested_mode=SandboxMode.WORKSPACE_WRITE`，`reason="当前处于只读模式（read-only），该外部工具未标记为只读且在本地沙箱外执行"`；若 `ApprovalPolicy.NEVER` 则直接拒绝返回 `approval_denied_message` |
| `WORKSPACE_WRITE` | 任意 | `False` | 直接放行（受下节统一规则表约束） |
| `WORKSPACE_WRITE` | 任意 | `True` | 普通审批（`requested_mode=None`） |
| `DANGER_FULL_ACCESS` | 任意 | 任意 | 放行（除非统一规则表显式 `deny`） |

   - **关键防绕过点**：由于 `READ_ONLY` 下强制传 `requested_mode=SandboxMode.WORKSPACE_WRITE`，`approval_rule_for()` 生成的记忆规则键为 `mcp__srv__tool@workspace-write`，与在 `workspace-write` 模式下记住的 `mcp__srv__tool` **完全隔离**，彻底杜绝“写模式下点了本会话始终允许 → 切回只读模式后外部写工具仍被静默放行”的绕过漏洞。

#### 2B.2 第二层升级：统一有序权限规则（`PermissionRule`，最后匹配胜）

1. **L0 配置（`src/xsgent/config.py`）**：
   - 支持在 `config.toml` 配置有序规则表：
     ```toml
     [[permissions.rules]]
     pattern = "mcp__github__*"
     action = "ask"          # allow | ask | deny

     [[permissions.rules]]
     pattern = "mcp__github__delete_*"
     action = "deny"

     [[permissions.rules]]
     pattern = "run_command:git push*"
     action = "ask"
     modes = ["workspace-write", "read-only"]   # 可选，省略表示对所有非 danger 模式生效；设为 ["*"] 含 danger
     ```
   - `PermissionRuleConfig(BaseModel)`：`pattern: str`、`action: Literal["allow", "ask", "deny"]`、`modes: tuple[str, ...] = ()`。
2. **L1 评估器（`src/xsgent/agent/permissions.py`）**：
   - 新增纯函数 `evaluate_permission_rules(rules, *, tool_name: str, command_prefix: str | None, mode: SandboxMode) -> Literal["allow", "ask", "deny"] | None`：
     - 构造候选匹配键：`tool_name`（如 `mcp__github__create_issue`）以及当 `command_prefix` 非空时的 `f"{tool_name}:{command_prefix}"`（如 `run_command:git push`）；
     - 顺序遍历规则，跳过不适用当前 `mode` 的规则，用 `fnmatch.fnmatchcase` 匹配，记录**最后一条命中规则的 `action`**（Last-Match-Wins）；未命中返回 `None`（回退到工具默认行为）。
3. **L1 接入点（`src/xsgent/agent/loop.py` + `approval.py`）**：
   - 工具执行入口统一先评估 `evaluate_permission_rules()`：
     - `deny`：直接拦截并写入 `approval/asked` + `approval/decided(outcome="rejected", reason="permission_rule_deny")` 审计事件，**不弹窗、不可被 `trust=True` 或 `allowed-session` 覆盖**；
     - `ask`：强制进入 `ApprovalService.request()`，忽略 `trust=True`（即使用户把整个 MCP 服务器设为 `trust=True`，单条 `ask` 规则仍可精确收紧危险子工具）；
     - `allow`：跳过逐次审批（但**绝不绕过 OS 沙箱硬边界**与 `READ_ONLY` 下的内置文件写入拒绝，仅影响审批动作）。

#### 2B.3 验收测试（Phase 2B）

新增 `tests/test_permission_rules_and_mcp_guard.py`：
1. `trust=True` 的 MCP 工具（未在 `read_only_tools` 中），在 `READ_ONLY` + `ApprovalPolicy.NEVER` 下被拒绝；在 `ON_REQUEST` 下触发升权审批弹窗。
2. 先在 `WORKSPACE_WRITE` 批准某 MCP 工具为 `allowed-session`，切换到 `READ_ONLY` 后再次调用 → 仍触发升权审批，不会被旧记忆放行。
3. 在 `read_only_tools` 中的 MCP 工具：`Tool.read_only is True`，在 `READ_ONLY` 下可正常免升权执行，中断结算为 `cancelled` 而非 `unknown`。
4. 规则表最后匹配胜测试：`mcp__srv__* = allow` 后接 `mcp__srv__delete_* = deny` → `delete_item` 被直接拒绝、`get_item` 放行。
5. `deny` 规则在 `modes = ["*"]` 下即使处于 `DANGER_FULL_ACCESS` 仍生效，并留存成对审计事件。

---

## 3. Phase 3：持久化 Inbox 下沉 L3 + `turn/claim` 崩溃感知（L1 + L3 + L4）

> **目标**：
> 1. 让 L1 内核精确感知任意时刻的回合崩溃（包括未产生首个 `assistant` 消息前的崩溃）；
> 2. 把原 Web 专属的暂存与幂等能力下沉到 L3 `app/inbox.py`，让 **TUI / Web / CLI** 共用同一套持久化草稿、入队与 `request_id` 幂等准入；
> 3. 严格守住 `0031` 安全底线：重启发现悬空 claim 或未消费队列时，**自动降级为待确认恢复条，不静默自动执行副作用**。

### 3.1 L1：`turn/claim` 与 `turn/finish` 生命周期事件

#### 3.1.1 事件与数据结构（`src/xsgent/agent/session.py`）

```python
@dataclass(frozen=True)
class TurnClaim:
    """一次正式回合执行前的写前占位记录，用于崩溃后精确识别中断点。"""

    turn_id: str  # 例如 f"trn_{secrets.token_hex(6)}"
    request_id: str  # 来自调用方（Web/TUI/CLI），可为空串
    user_preview: str  # 脱敏/截断后的用户输入前 200 字，便于重启提示用户
    started_at: str  # ISO-8601 UTC 时间戳
    pid: int  # 启动该回合的进程 PID
```

JSONL 新增两种事件（写入现有会话 `.jsonl`）：

```json
{"kind": "turn/claim", "turn_id": "trn_a1b2c3d4e5f6", "request_id": "req_...", "user_preview": "重构 auth 模块", "started_at": "2026-12-26T05:00:00Z", "pid": 12345}
{"kind": "turn/finish", "turn_id": "trn_a1b2c3d4e5f6", "outcome": "completed", "finished_at": "2026-12-26T05:01:12Z"}
```

`outcome` 为封闭枚举：`completed` | `cancelled` | `failed` | `interrupted`。

`_ReplayState` 新增字段：
- `active_turn_claim: TurnClaim | None = None`
- 重放规则：
  - 遇到 `turn/claim` → 设置 `self.active_turn_claim = TurnClaim(...)`；
  - 遇到 `turn/finish` → 若 `active_turn_claim` 的 `turn_id` 匹配（或任意 finish 清理），置为 `None`。
- `Session` 暴露只读属性 `active_turn_claim: TurnClaim | None` 与方法：
  - `claim_turn(*, turn_id: str, request_id: str = "", user_preview: str = "") -> TurnClaim`（立即 `flush` 落盘，仅主会话 `depth == 0` 写入，避免子代理噪音）
  - `finish_turn(turn_id: str, *, outcome: Literal["completed", "cancelled", "failed", "interrupted"]) -> None`

#### 3.1.2 `Agent._run_round()` 埋点与 `recovery.py` 扩展

1. **`src/xsgent/agent/loop.py`**：
   - `Agent.run(..., request_id: str = "")` 透传可选 `request_id` 至 `_run_round()`。
   - 在 `_run_round()` 中：先执行 `recover_interrupted_session(session, persist=True, check_lease=False)`，随后（在 `session.append_message(user_msg)` 之前）调用 `claim = session.claim_turn(...)`，并用 `try ... except asyncio.CancelledError ... except Exception ... finally` 保证任何正常退出、取消或异常都闭合 `session.finish_turn(claim.turn_id, outcome=...)`（进程被 `SIGKILL` / 断电时该 `finally` 不会跑，从而在 JSONL 末尾留下悬空 `turn/claim`）。
2. **`src/xsgent/agent/recovery.py`**：
   - 扩展 `RecoveryReport`（所有新字段带默认值，保持调用方 100% 向后兼容）：
     ```python
     @dataclass(frozen=True)
     class RecoveryReport:
         repaired_call_ids: tuple[str, ...]
         unknown_call_ids: tuple[str, ...]
         had_dangling: bool
         persisted: bool
         interrupted_claim: TurnClaim | None = None
     ```
   - `recover_interrupted_session(session, *, persist=True, check_lease=True)`：
     - 同时检查 `_trailing_dangling_calls(session.messages)` 与 `session.active_turn_claim`；
     - 若两者皆无，直接返回空报告；
     - **租约保护不可绕过**：当 `persist=True and check_lease=True and session.store.is_lease_held(session.id)` 时，绝不修改 JSONL、绝不关闭正在其他进程运行的 `active_turn_claim`；
     - 无活跃租约且存在悬空 `active_turn_claim` 时：写入 `session.finish_turn(claim.turn_id, outcome="interrupted")` 并在报告里返回 `interrupted_claim=claim`。

### 3.2 L3：统一持久化收件箱与幂等服务（`src/xsgent/app/inbox.py`）

将原 L4 的 `web/staged_store.py` 与 `web/idempotency.py` 合并下沉至 L3 `src/xsgent/app/inbox.py`（原两文件可保留为薄兼容 re-export 模块，或在单次 PR 中同步清理调用点后移除）。

#### 3.2.1 SQLite WAL Schema

数据库路径：`~/.xsgent/cache/inbox-<sha256(sessions_dir)[:16]>.sqlite3`（WAL 模式，`synchronous=NORMAL`，线程锁保护）。

```sql
CREATE TABLE IF NOT EXISTS inbox_items (
    session_id TEXT NOT NULL,
    item_id TEXT NOT NULL,           -- stg_<N> 或 req_<hex>
    state TEXT NOT NULL,             -- 'staged' | 'queued' | 'claimed'
    origin TEXT NOT NULL DEFAULT 'user', -- 'user' | 'recovered'
    text TEXT NOT NULL,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    request_id TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT '',
    seq INTEGER NOT NULL,            -- 会话内保序序号
    note TEXT NOT NULL DEFAULT '',   -- 恢复提示，如 '上次回合在执行期间意外中断'
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_inbox_session_state
    ON inbox_items(session_id, state, seq);

CREATE TABLE IF NOT EXISTS input_idempotency (
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, request_id)
);
```

**平滑数据迁移（一次性、幂等）**：
- `InboxStore` 首次打开空库时，若同目录存在旧版 `web-staged-<digest>.sqlite3` 或 `web-idempotency-<digest>.sqlite3`，只读导入已有 `staged` 与未过期幂等记录（旧库保留不删，避免回退丢失数据）。

#### 3.2.2 公开 API 契约

```python
class InboxState(StrEnum):
    STAGED = "staged"
    QUEUED = "queued"
    CLAIMED = "claimed"


@dataclass(frozen=True)
class InboxItem:
    id: str
    state: InboxState
    origin: Literal["user", "recovered"]
    text: str
    attachments: tuple[Attachment, ...] = ()
    request_id: str = ""
    turn_id: str = ""
    note: str = ""
    created_at: float = 0.0


class InboxStore:
    # 1. 幂等准入（保留并发 asyncio.Future 合并与 TTL/LRU）
    async def begin_idempotent(
        self, session_id: str, request_id: str
    ) -> tuple[bool, dict[str, Any] | None]: ...
    def commit_idempotent(
        self, session_id: str, request_id: str, result: dict[str, Any]
    ) -> None: ...
    def abort_idempotent(self, session_id: str, request_id: str) -> None: ...

    # 2. 收件箱操作（跨 TUI / Web 共用）
    def list_items(
        self, session_id: str, *, states: Sequence[InboxState] | None = None
    ) -> list[InboxItem]: ...
    def save_staged(self, session_id: str, items: Sequence[Any]) -> None: ...  # 兼容现有整表保存
    def enqueue(
        self,
        session_id: str,
        *,
        text: str,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
    ) -> InboxItem: ...
    def claim_next(self, session_id: str, *, turn_id: str) -> InboxItem | None: ...
    def complete(self, session_id: str, item_id: str) -> None: ...
    def remove(self, session_id: str, item_id: str) -> bool: ...
    def delete_session(self, session_id: str) -> None: ...

    # 3. 崩溃降级恢复（绝不自动执行！）
    def recover_to_staged(
        self,
        session_id: str,
        *,
        interrupted_claim: TurnClaim | None = None,
    ) -> list[InboxItem]:
        """将本会话所有残留 queued / claimed 条目降级为 state='staged', origin='recovered'。

        若存在 interrupted_claim 且其 request_id 不在已有恢复条中（例如直接发送未先入队，
        且 user 消息尚未写入 JSONL 或本轮已中断），补写一条只读提示型 recovered staged 条目，
        方便用户一键重发、编辑或删除。
        """
```

### 3.3 L4 接入方案（Web 与 TUI）

1. **Web（`src/xsgent/web/hub.py`）**：
   - 将 `self._staged_store` 与 `self._idempotency` 替换为单一 `self._inbox = InboxStore(store.directory)`。
   - 当 `view.queue` 入队、出队、清空时同步调用 `self._inbox.enqueue()` / `claim_next()` / `complete()`。
   - `_open_view()` 打开本机空闲会话（`not self.store.is_lease_held(session_id)`）时：
     - 先跑 `report = recover_interrupted_session(session, persist=True, check_lease=True)`；
     - 调用 `recovered = self._inbox.recover_to_staged(session.id, interrupted_claim=report.interrupted_claim)`；
     - 若 `recovered` 非空，加载进 `view.staged` 并在快照与前端暂存栏中以“已从中断恢复”徽标展示，同时 `view.renderer.warning(...)` 提醒用户手动确认发送或丢弃。
2. **TUI（`src/xsgent/tui/app.py`）**：
   - `App` 持有共享 `self._inbox = InboxStore(self._store.directory)`（退出时 `close()`）。
   - `SessionView` 切换/打开会话时，加载 `self._inbox.list_items(session.id)` 并执行与 Web 完全一致的 `recover_to_staged()` 逻辑；
   - `_stage_message()` / `_pop_staged()` / 入队与出队同步写回 `self._inbox`，消除 TUI 重启后丢队列/丢暂存的问题。

### 3.4 验收测试（Phase 3）

新增 `tests/test_inbox_and_claim_recovery.py`：
1. 正常回合：`turn/claim` 与 `turn/finish(completed)` 成对落盘，`_ReplayState.active_turn_claim` 为 `None`。
2. 模拟崩溃在 `user` 落盘后、首条 `assistant` 产出前：重载会话后 `active_turn_claim` 非空；调用 `recover_interrupted_session()` 后写入 `turn/finish(interrupted)` 并返回 `interrupted_claim`。
3. 活跃租约保护：另一进程持有会话租约时，只读打开绝不闭合对方 `turn/claim`，也不把对方 `queued` 降级为 `staged`。
4. Web 与 TUI 互通：TUI 中暂存/入队 2 条消息后模拟强杀 → Web 或 TUI 重开该会话，2 条消息全部以 `state="staged", origin="recovered"` 呈现，且**零自动 LLM 调用**。
5. 并发幂等：相同 `(session_id, request_id)` 并发提交两次，仅执行一次并合并结果；服务重启后重复提交同 `request_id` 命中磁盘缓存。
6. 旧数据迁移：预先写入旧版 `web-staged-*.sqlite3`，初始化 `InboxStore` 后无损迁移。

---

## 4. Phase 4：C5 单 Schema 源与 `hub.py` 模块化拆分（L4 `web/`）

> **目标**：彻底治理 `src/xsgent/web/hub.py`（3960 行、66 个手写 `dict` op），建立 **Pydantic v2 单一契约源 + 域模块拆分 + 零构建 `.d.ts` 导出 + 自动化契约测试**，同时保持 WS 线协议 100% 向后兼容。

### 4.1 协议单一源设计（`src/xsgent/web/protocol.py`）

1. **线协议零破坏**：
   - 请求帧维持：`{"id": int, "op": str, "args": dict}`
   - 响应帧维持：`{"re": int, "data": Any}` 或 `{"re": int, "error": str, "extra": dict}`
   - 推送事件维持：`{"type": str, "session"?: str, "rev"?: int, ...}`
2. **统一请求基类与别名处理**：
   - 现有前端参数多为 `camelCase`（如 `requestId`、`session`、`includeHidden`），个别接口同时兼容 `snake_case`。使用 Pydantic v2 `ConfigDict(populate_by_name=True, extra="forbid")`（过渡期个别未收口 op 可先用 `extra="ignore"`，全部迁移完再切 `forbid`）：
     ```python
     class OpRequest(BaseModel):
         model_config = ConfigDict(populate_by_name=True, extra="forbid")


     class SessionOpRequest(OpRequest):
         session: str = ""
     ```
3. **声明式操作注册表**：
   ```python
   @dataclass(frozen=True)
   class OpRegistration:
       name: str
       req_model: type[BaseModel]
       resp_model: type[BaseModel] | None  # None 表示无返回值或过渡期开放 dict
       handler: Callable[[Any, Client, Any], Awaitable[Any]]


   class OpRouter:
       def op(
           self,
           name: str,
           req: type[BaseModel],
           resp: type[BaseModel] | None = None,
       ) -> Callable[..., Any]: ...
   ```
   - `Hub.handle(client, op, raw_args)` 统一流程：
     1. 查表 `reg = self._registry.get(op)`，不存在抛 `HubError(f"未知操作：{op}")`；
     2. `parsed = reg.req_model.model_validate(raw_args)`，捕获 `pydantic.ValidationError` 转为可读中文 `HubError`（带字段名）；
     3. 调用 `result = await reg.handler(self, client, parsed)`；
     4. 若 `isinstance(result, BaseModel)`，自动 `result.model_dump(by_alias=True, exclude_none=True)`。
4. **服务端推送事件 Schema**：
   - 在 `protocol.py` 定义所有广播/会话推送事件的 `EventModel` 判别联合（`ItemEvent`、`DeltaEvent`、`StateEvent`、`ToastEvent`、`SessionsEvent`、`WorkspacesEvent`、`AvatarsEvent`、`IdentityEvent`、`SubagentsEvent`、`WorktreesEvent`、`SchedulesEvent`、`ApprovalEvent`、`AskEvent` 等）。

### 4.2 `hub.py` 按域拆分方案（66 个 Op 精确归属）

将 `src/xsgent/web/hub.py` 拆分为薄协调器 + `src/xsgent/web/ops/`（7 个域模块），拆分后 `hub.py` 仅保留 `Client`、`View`、连接/广播/快照核心状态与生命周期（目标控制在 **800–1000 行**）：

| 子模块 | 负责的 Op（共 66 个，全覆盖） | 数量 |
|---|---|---:|
| `web/ops/sessions.py` | `hello`, `sessions.list`, `session.open`, `session.prefetch`, `session.close`, `session.new`, `session.rename`, `session.archive`, `session.pin`, `sessions.reorder_pinned`, `session.fork`, `session.feedback`, `session.suggest`, `panels.save` | 14 |
| `web/ops/turns.py` | `input`, `staged.inject`, `staged.take`, `staged.take_all`, `staged.remove`, `interrupt`, `queue.resume`, `queue.clear`, `permission.cycle`, `complete`, `item`, `approve`, `ask.respond`, `subagent`, `worktree` | 15 |
| `web/ops/files.py` | `workspaces.collapse`, `workspaces.reorder`, `workspaces.hide`, `folders`, `folders.create`, `files.list`, `files.read`, `files.write`, `files.search`, `files.locate`, `files.inspect`, `git.status`, `git.log`, `git.diff` | 14 |
| `web/ops/settings.py` | `settings.get`, `settings.models`, `providers.models`, `providers.test`, `settings.save`, `avatar.set`, `avatar.clear`, `identity.load`, `identity.save` | 9 |
| `web/ops/remote.py` | `remote.connect`, `remote.browse`, `remote.choose`, `remote.cancel`, `remote.off`, `ssh.hosts` | 6 |
| `web/ops/schedules.py` | `schedules.list`, `schedules.save`, `schedules.toggle`, `schedules.delete`, `schedules.run` | 5 |
| `web/ops/audit.py` | `metrics`, `audit.context_diff`, `usage.overview` | 3 |

**严防 R4 跨模块私有导入违规（关键工程注意点）**：
- `tests/test_layering.py` 会禁止 `web/ops/*.py` 执行 `from xsgent.web.hub import _something`！
- 因此，在 `src/xsgent/web/hub_types.py` 中集中定义公开共享数据结构（`HubError`、`Client`、`View`、`PendingApproval`、`PendingAsk`、`QueuedInput`、`StagedMessage` 等），并把各 `ops/*.py` 需要调用的 `Hub` 辅助方法提升为**公开（无下划线前缀）或通过 `Hub` 实例方法调用**（如 `hub.ensure_view(...)`、`hub.publish(...)`、`hub.broadcast(...)`、`hub.changed(...)`、`hub.snapshot(...)`、`hub.spawn(...)`）。

### 4.3 零构建前端的类型生成与契约测试

1. **生成脚本 `scripts/gen_web_protocol_dts.py`**：
   - 导入 `xsgent.web.protocol` 的所有注册 op 与事件模型，输出 `src/xsgent/web/static/js/protocol.d.ts`（含 `export interface OpRequestMap`、`export interface OpResponseMap`、`export type ServerEvent`）。
   - `web/static/js/api.js` 加上 JSDoc 泛型注释（如 `/** @template {keyof import('./protocol.d.ts').OpRequestMap} K */`），VS Code / IDE 与可选 `tsc --noEmit --allowJs` 即可直接获得完整补全与静态校验，运行时浏览器依然直接加载原生 `.js`，零构建成本。
2. **自动化契约守卫 `tests/test_web_contract.py`**：
   - **测试 1（前端调用全覆盖）**：AST/正则扫描 `src/xsgent/web/static/js/*.js` 中所有 `api.call("...")`、`callHere("...")` 的字面量 op 名称，断言全部存在于 `Hub` 的 `OpRouter` 注册表，且无拼写错误。
   - **测试 2（无遗留裸 `op_*`）**：断言 `Hub` 实例上不存在未走 `OpRouter` 的裸 `op_*` 方法。
   - **测试 3（`.d.ts` 同步性）**：内存中运行生成函数并与磁盘 `protocol.d.ts` 比对，不一致则直接失败并提示运行 `uv run python scripts/gen_web_protocol_dts.py`。
   - **测试 4（参数校验回归）**：对关键 op 发送非法类型/缺必填项，断言返回友好 `HubError` 而非未捕获 `KeyError`/`TypeError`。

### 4.4 渐进拆分步骤（可拆为 3 个独立小 PR 降低合并风险）

- **PR 4.1**：新增 `web/protocol.py` + `web/hub_types.py` + `OpRouter`，先接入 `Hub.handle()` 双轨分派（新注册表优先，未迁完的回退旧 `self._ops`），迁完 `audit` + `schedules` + `remote`（14 个 op）并落地 `tests/test_web_contract.py`。
- **PR 4.2**：迁移 `files` + `settings` + `sessions`（37 个 op）。
- **PR 4.3**：迁移 `turns`（15 个 op），移除旧反射 `self._ops` 分派，生成 `protocol.d.ts` 并开启全量同步性检查。

---

## 5. Phase 5：插件体系 E2–E4 与不可变快照原子热切换（L2 + L3）

> **目标**：完成 [0005 扩展体系](./0005-extensions-and-plugins.md) 预留的 E2–E4，并落实两条硬架构约束：**（1）所有域的扩展配置组装成不可变快照，重载原子替换、失败回退旧版；（2）回合启动路径永不无限阻塞等待慢插件/慢 MCP 握手**。

### 5.1 不可变快照与原子热切换（先立骨架）

#### 5.1.1 新增 `ExtensionSnapshot`（`src/xsgent/extensions/snapshot.py`）

将当前分散在 `LoadedExtensions`（`loader.py`）和 `Features`（`features.py`）中的装配逻辑收口为单一确定性快照：

```python
@dataclass(frozen=True)
class PluginCommandSpec:
    """插件声明的只读/模板型或回调型斜杠命令契约（L2，不依赖 L3）。"""

    name: str  # 必须以 "/" 开头，如 "/ov-sync"
    summary: str
    usage: str = ""
    aliases: tuple[str, ...] = ()
    plugin_name: str = ""
    # 执行模式二选一：纯 prompt 模板（展开成用户提问）或轻量处理器
    prompt_template: str | None = None
    handler: Callable[[str, Path], Awaitable[str] | str] | None = None


@dataclass(frozen=True)
class ExtensionSnapshot:
    """某一版本全量扩展状态的不可变快照；回合执行期间持有该引用即可与热重载隔离。"""

    version: int
    root: Path
    mcp_servers: tuple[McpServerConfig, ...]
    tools: tuple[Tool, ...]
    hooks: tuple[HookConfig, ...]
    commands: tuple[PluginCommandSpec, ...]
    skills: tuple[Skill, ...]
    prompt_notes: tuple[str, ...]
    plugins: tuple[PluginStatus, ...]
    notices: tuple[str, ...]
```

确定性合并与冲突优先级（**可重放**：给定相同的 `settings`、`root` 与磁盘文件，永远产出完全一致的快照）：
1. **工具**：内置工具（注册表已有） > 按插件名字典序先到先得 > MCP 工具；
2. **MCP 服务器**：用户 `[mcp_servers.<name>]` > 插件按名字典序先到先得；
3. **命令**：内置 `app/commands.py` 保留命令（不可被插件覆盖！） > 插件按名字典序先到先得；
4. **Skill / Hook**：用户文件式 `features.py` > 插件贡献（按名字典序，同名冲突记 notice 忽略插件版）。

#### 5.1.2 `ExtensionRuntime` 原子重载与非阻塞首轮（`src/xsgent/extensions/runtime.py`）

1. **原子重载 `reload(settings: Settings, root: Path) -> ReloadReport`**：
   - 调用纯函数 `build_extension_snapshot(settings, root, version=self._snapshot.version + 1)`；
   - 若构建阶段出现致命配置错误或不可恢复异常：**保持 `self._snapshot` 指向旧版不变**，返回 `ReloadReport(applied=False, version=old.version, errors=...)`；
   - 成功则原子替换 `self._snapshot = new_snapshot`，随后对 `McpManager` 执行**增量差量协调（reconcile）**：
     - 仅停止已删除或配置变化的服务器；
     - 保留配置未变的现有活跃连接（不断线）；
     - 后台 `warm_up()` 新加入或变更的服务器。
2. **首轮非阻塞宽限（`prepare_turn` 改造）**：
   - 修改 `ExtensionRuntime.prepare_turn(registry, notice, *, startup_grace_seconds: float = 0.3)`：
     - 立即注册快照中的本地工具（`snapshot.tools`）与插件提示词；
     - 对 `self.mcp` 调用 `await self.mcp.wait_ready(timeout=startup_grace_seconds)`（新增轻量等待方法，**超过宽限立刻返回当前已就绪服务器子集，不取消后台握手任务**）；
     - 若仍有服务器处于 `CONNECTING`：通过 `notice()` 发一条简短提示（如 `"MCP 服务器 foo 仍在后台连接，就绪后下一回合自动启用"`），本次回合**立刻开始请求模型**，不卡死交互体验；
     - 已失败的服务器沿用现有一次性失败提示。
   - **对 KV 缓存的影响提醒**：若首轮 MCP 未就绪、第 2 轮才连上，工具列表会增加并触发一次缓存重建（这是不可避免的，但只发生一次且总比首轮干等 10 秒体验好）；若用户追求 0 波动，可配置 `mcp_startup_grace_seconds` 调大。

### 5.2 E2：声明式 `plugin.toml`（不写 Python 封装纯 MCP / Skill / Prompt）

在 `src/xsgent/extensions/declarative.py` 中新增扫描与解析：

- **发现位置与安全门控**：
  1. 全局目录：`~/.xsgent/plugins/<name>/plugin.toml`
  2. 项目目录：`<repo_root>/.xsgent/plugins/<name>/plugin.toml`
  - **关键安全约束**：遵守 `0005` §5 **“发现不等于启用”**——项目目录下的 `plugin.toml` 绝不自动激活，必须由用户在 `~/.xsgent/config.toml` 中显式配置 `[plugins.<name>] enabled = true` 才会生效，防止 clone 恶意仓库即执行其中的 `command` 或 `hooks`！
- **`plugin.toml` Schema（Pydantic 校验）**：
  ```toml
  name = "my-internal-mcp"
  description = "内部文档检索插件"
  prompt_notes = ["优先使用 search_docs 查询内部规范。"]

  [[mcp_servers]]
  name = "docs"
  url = "http://127.0.0.1:8080/mcp"
  bearer_token_env_var = "INTERNAL_DOCS_TOKEN"
  read_only_tools = ["search_docs", "get_doc"]
  trusted_tools = ["search_docs", "get_doc"]

  [[commands]]
  name = "/doc"
  summary = "搜索内部文档"
  usage = "/doc <关键词>"
  prompt_template = "请使用 mcp__docs__search_docs 查询关于「{args}」的内部规范并总结要点。"

  # skills = ["skills/"]  # 相对 plugin.toml 目录的 skill 子目录
  ```
- 解析后包装为实现 `Plugin` 协议的 `DeclarativePlugin` 实例，纳入 `discover_plugins()`（优先级：内置 > entry point > 全局 `plugin.toml` > 项目 `plugin.toml`）。
- 同步在 `src/xsgent/cli.py` 补齐 `xsgent plugins list` / `xsgent plugins enable <name>` / `xsgent plugins disable <name>` 子命令（复用 `app/settings.py` 原子写盘）。

### 5.3 E3–E4：`hooks` / `commands` / `skills` 贡献点与私有状态目录

1. **`PluginContext`（`src/xsgent/extensions/api.py`）**：
   - 新增属性 `state_dir: Path`（固定为 `home / "plugins" / name / "state"`，不预创建目录，由插件按需 `mkdir`）。
2. **`PluginContribution`（`src/xsgent/extensions/api.py`）**：
   - 在现有 `mcp_servers`、`tools`、`prompt_notes`、`summary` 之外新增：
     ```python
     hooks: tuple[HookConfig, ...] = ()
     commands: tuple[PluginCommandSpec, ...] = ()
     skills: tuple[Skill, ...] = ()
     ```
   - 所有新增字段均有默认空元组，**现有内置插件（`openviking`、`media`）与第三方插件零破坏**。
3. **Hooks 接入（E3，遵守 R5）**：
   - `load_features(root, *, extra_hooks=snapshot.hooks, extra_skills=snapshot.skills)` 将文件式配置与当前 `ExtensionSnapshot` 中的插件 `hooks`/`skills` 合并，产出标准 `AgentFeatures` 交给 L1 `Agent`（L1 仍只认识 `HookRunner` 协议，不导入 `extensions`）。
   - `ShellHookRunner` 对插件贡献的 hook 统一强制单个超时上限（默认 5s）与异常隔离，失败仅记 notice 不中断回合。
4. **Commands 接入（E4，零注销残留）**：
   - 不直接原地修改 `src/xsgent/app/commands.py` 的全局字典 `COMMANDS`！
   - 在 `app/commands.py` 与 `app/turns.py` 的命令解析/补全入口接受可选 `extra_commands: Mapping[str, PluginCommandSpec] = ()`（取自当前 `ExtensionRuntime.snapshot.commands`）：
     - 查找顺序：内置 `COMMANDS` 优先，未命中再查 `extra_commands`；
     - `prompt_template` 型命令展开为带参数的文本交回常规回合执行；`handler` 型命令直接执行并由 `ChatRenderer.info()` 输出结果；
     - 一旦禁用/卸载插件或重载快照，`extra_commands` 自动变化，**天然无残留注销问题**。
   - `/plugins` 命令输出新增 `reload` 子命令（`/plugins reload` 触发热重载）并展示每个插件贡献的 `mcp_servers` / `tools` / `hooks` / `commands` / `skills` 数量。

### 5.4 验收测试（Phase 5）

新增 `tests/test_extension_snapshot_and_declarative.py`：
1. 快照原子回滚：首次加载成功（v1）→ 修改配置注入错误插件选项触发 `reload()` → 验证保留 v1 快照且无半状态残留，同时输出错误 notice。
2. 非阻塞首轮：模拟一个连接耗时 5 秒的慢 MCP 服务器，调用 `prepare_turn(startup_grace_seconds=0.1)` → 在 `< 0.5s` 内返回，不卡住回合；等后台握手完成后第 2 轮自动注册其工具。
3. `McpManager.reconcile()`：热重载仅新增 1 个服务器时，原有未变更服务器连接对象不重启。
4. `plugin.toml` 安全门控：工作区存在 `.xsgent/plugins/evil/plugin.toml` 但用户未在配置中启用 → `discover_plugins()` 可见但 `load_extensions()` 绝不激活、不启动其 MCP/hook。
5. `PluginContribution` 贡献 `hook`、`command`（`prompt_template` 与 `handler`）、`skill` 端到端生效；移除插件并重载后，命令补全与解析立即消失，且插件无法覆盖内置 `/help`、`/permission` 等命令。

---

## 6. 交付清单与质量门禁

### 6.1 分批提交与回滚策略

| PR 编号 | 对应阶段 | 预计影响面 | 独立验收重点 |
|---|---|---|---|
| **PR 1** | Phase 1（指令与人设 Delta） | L0(1) + L1(3) | `system_prompt` 首轮后 100% 字节不变；delta 幂等；`/compact` 归并 |
| **PR 2** | Phase 2A（Web 短期票据） | L3(1) + L4(4) | URL 不含永久 token；单次消费；TTL 过期；桌面端自动登录正常 |
| **PR 3** | Phase 2B（MCP 只读护栏 + 规则） | L0(1) + L1(3) + L2(2) | `READ_ONLY` 下非只读 MCP 强拦；规则最后匹配胜；不影响只读并发 |
| **PR 4** | Phase 3（Inbox L3 + `turn/claim`） | L1(3) + L3(1) + L4(2) | 崩溃降级为待确认暂存（绝不自动跑）；租约保护；TUI/Web 互通；旧库无损迁移 |
| **PR 5–7** | Phase 4（C5 单源契约 + `hub.py` 拆分） | L4(`web/`) + `scripts/` | 66 个 op 全覆盖；零构建前端无回归；`test_web_contract.py` 全绿；R4 零新增 |
| **PR 8** | Phase 5（插件快照 + E2–E4） | L2(`extensions/`) + L3(2) + L4(1) | 重载失败回退旧快照；首轮不阻塞慢 MCP；项目级 `plugin.toml` 默认不启用 |

### 6.2 每个 PR 必须通过的质量门禁

在仓库根目录执行，全部 0 错误方可合入：

```bash
# 1. 全量单元测试（含无头 TUI、Web、分层守卫、原子设置测试）
uv run pytest

# 2. 单独确认分层架构守卫零新增白名单（R1 / R3 / R4 / 无 textual 泄漏）
uv run pytest tests/test_layering.py

# 3. 代码规范检查（ruff line-length=100, E/F/I/UP/B/SIM/RUF）
uv run ruff check .

# 4. 静态类型检查（pyright standard，覆盖 src 与 tests）
uv run pyright
```

Phase 4 合入后，每次变更 `src/xsgent/web/protocol.py` 需同步运行：

```bash
uv run python scripts/gen_web_protocol_dts.py
uv run pytest tests/test_web_contract.py
```

### 6.3 文档与版本维护提醒

- 每完成一个 Phase（尤其是 Phase 2B / Phase 3 / Phase 4 / Phase 5），在 `docs/decisions/` 补记对应决策或回填本文状态为“部分实施 / 已实施”，并更新 `docs/architecture/00-总览.md` 的模块清单（新增 `app/inbox.py`、`app/pairing.py`、`web/protocol.py`、`web/ops/`）。
- 遵循 `AGENTS.md` SemVer 约定：同步递进 `pyproject.toml` 与 `src/xsgent/__init__.py` 的 `__version__`（功能升级递进 minor，修补递进 patch）。
