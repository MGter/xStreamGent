# 设计稿 0015：UI 流畅度与会话加载全链路性能优化

- **日期**：2026-12-25
- **关联需求**：`docs/requirements.md` R-0047
- **状态**：已实现并验证

---

## 1. 背景与根因诊断

以本机真实会话目录 `~/.xsgent/sessions/`（129 个 `.jsonl` 文件、总计 `35.45 MB`，其中 88 个根非临时会话共 `20.85 MB`、单文件最大 `2.85 MB`，36 个子代理会话共 `16.17 MB`）建立 Chrome CDP 端到端基线后，定位到导致「UI 卡顿」与「切换会话慢」的五大根因：

1. **会话列表全量重扫 + 并发 RPC 风暴（GIL 饥饿）**：
   - `SessionStore.list_sessions()` 每次对目录内全部 129 个文件做全行 `json.loads()`（含 36 个共 `16.17 MB` 最终会被丢弃的子代理文件），单次耗时 `382.4 ms`。
   - 切换会话时前端会同时触发多次 `sessions.list`（加上后端 `_show` / `op_session__close` 广播 `sessions` 再回环触发前端拉取），导致每次切换在线程池里并发跑 3–6 个 `list_sessions()`，在 Python GIL 竞争下拖慢到 `1,162–2,386 ms`，连带把 `session.open` 拖慢到 `410–790 ms`。
2. **事件循环同步阻塞**：
   - `Hub._subagent_rows()` 在 `_snapshot()` 内同步调用 `store.load(child_id)` 读盘加载已完成子会话，含 14 个子代理的会话仅此一步就阻塞事件循环 `63.6 ms`。
   - `replay_items()` 与大 JSON 快照序列化在主循环重复执行且无版本/缓存复用，冷启动每次重放并全量下发 `50–120 KB`。
3. **浏览器强制同步布局风暴（Forced Reflow / Long Task）**：
   - `ChatPane.showTranscript()` 循环挂载 100–200 条历史消息时，每条调用一次 `keepBottom()` 读写 `scrollTop`/`scrollHeight`，引发单次切换 **`126–145` 次强制重排**（布局耗时 `44–63 ms`，必发 `55–118 ms` 主线程 Long Task 掉帧）。
   - 前端切换会话用 `DocumentFragment` 把整棵对话 DOM 摘除再重新插回主文档，强制浏览器销毁并重建全部布局与绘制树；同时 `inspector.switchSession()` 每次切会话都销毁重建右侧 `Layout` 并重发 2 次 `git.status`。
4. **昂贵的全局 CSS 排版与合成层开销**：
   - 全局 `p { text-wrap: pretty; }` 对数百段历史 Markdown 文本触发 `O(N²)` Knuth-Plass 断行。
   - 每条消息气泡尖角 `.bubble-tail` 带 `filter: drop-shadow(...)`，在单会话产生 ~100 个独立离屏合成滤镜层。
5. **TUI 冷加载与逐条挂载抖动**：
   - TUI `select_session()` 在 UI 协程中同步 `store.load()`，`_replay()` 在循环中逐条 `await scroll.mount()` 触发多次布局刷新。

---

## 2. 五层加速架构

### 2.1 L1 存储与解析层：`src/xsgent/agent/session.py`
- **增量持久化摘要索引**：按 `os.scandir()` 获取 `(mtime_ns, size, ino)`，首行判定跳过子代理文件（直接跳过 `16.17 MB` 无关 I/O），将摘要索引原子落盘至 `~/.xsgent/cache/sessions-index-<hash>.json`。
- **写时原地推进**：`append_event()` 写盘后若字节连续（`st.st_size == old.size + len(data)`）直接原地推进内存索引，避免下次列举重扫；`discard_if_blank()` 同步移除索引项。
- **Session LRU 缓存 + 增量尾部续播**：进程内 LRU 缓存（容量 64）返回深隔离的 `Session` 克隆；当文件尾部追加且 64 字节 `tail_sig` 校验一致时，仅解析新增字节增量续播；若文件被改写/截断则自动回退全量严格校验。

### 2.2 L4 Web Hub 与跨重启快照层：`src/xsgent/web/{snapshot_cache,hub,transcript,server}.py`
- **SQLite WAL 冷启动快照缓存（`snapshot_cache.py`）**：纯标准库 `sqlite3` WAL 模式，按 `(session_id, mtime_ns, size, ino, schema_v, settings_sig)` 缓存已构造的渲染快照（LRU 上限 256，存放于 `~/.xsgent/cache/web-snapshots-<hash>.db`）。服务重启后首次点击可直接毫秒级返回快照，同时后台异步装配 `View`；新增公开 `Hub.get_view()` / `_ensure_view()` 确保紧随其后的文件/输入等操作无缝等待装配完成。
- **协议快路径与去风暴**：
  - `View.version` + `items_payload_cache` / `metrics_cache` / `ctx_estimate_cache`，配合 `session.open(knownVersion)` 在版本一致时返回极小 `~1 KB` 的 `{"unchanged": True}` 响应（省略 `items` 与 `metrics` 时序）。
  - 新增 `session.prefetch`（不订阅、不清除未读、不触发广播）供前端悬停预取。
  - `_show()` / `op_session__close()` 切换空闲会话时不再广播 `sessions`；`op_sessions__list`、`op_git__status` 与 `_open` 支持并发合并（in-flight coalescing），`_open` 与 `_watch_external` 在文件字节数未增长时零线程跳过。
  - 闲置视图缓存上限 `_MAX_IDLE_VIEWS` 从 `12` 提升至 `48`；`Hub.start()` 礼让式后台预热近期会话（交互切换期间自动暂停）。
  - 消除 `_subagent_rows()` 同步读盘，改为 `_watch_subagents()` 后台填充子代理状态缓存；`WebRenderer.build_replay_items()` 移入 `asyncio.to_thread` 脱离事件循环；初始构造与权限提示期间启用 `suppress_publish` 避免版本号漂移。

### 2.3 Web 前端渲染与交互层：`src/xsgent/web/static/js/{chat,panels,inspector,app,util,avatars}.js`
- **在 DOM 保活面板缓存（零摘除切换）**：`ChatPane` 用 `.transcript` / `.transcript-cached`（`content-visibility: hidden`）保留最多 20 个已打开会话的真实 DOM 节点与滚动位置，切回已开会话只需切 CSS 类，无需拆装 DOM 或重新解析 Markdown。
- **悬停 45ms 预取**：`panels.js` 监听会话行悬停与键盘聚焦，45ms 防抖后触发 `session.prefetch`，人类移动鼠标到点击的自然间隔（~100–150ms）即可完成网络往返。
- **单次 Fragment 批挂 + 尾部窗口渐进渲染**：冷打开大历史会话时先用单个 `DocumentFragment` 同步渲染最近 30 条（仅 1 次末尾滚底），更早消息分块（25 条/批）在 `requestIdleCallback` 或用户上滚时无感补全，彻底消除 126+ 次强制重排与 Long Task。
- **消除冗余 RPC 与抖动**：
  - 共享按工作区路径缓存的 `workspaceRefsCache`（同仓库切换免重复 `files.locate`）。
  - 切换会话时左侧列表用 O(1) `markActiveSessions()` 更新高亮，不再连发 3 次 `sessions.list`；`refreshSessions()` 加并发合并与 JSON diff 跳过无变化重绘。
  - `inspector.switchSession()` 在右侧面板布局未变时复用现有 `Layout` 实例，不再销毁重建；`gitCache` 改为按仓库路径隔离的 15s TTL 缓存。
  - 空闲时停掉 100ms 轮询计时器；草稿写入 `localStorage` 250ms 防抖；`markdown()` / `highlight()` 增加有界 LRU 缓存；`avatars.js` 增加 `syncAvatarsIn()` 保证切回保活面板时头像即时同步。

### 2.4 CSS 渲染与合成优化：`src/xsgent/web/static/app.css`
- 移除全局 `p { text-wrap: pretty; }`（仅保留 `.welcome h2` 的 `text-wrap: balance`）。
- 移除 `.bubble-tail` 上的 `filter: drop-shadow(...)`，消除每会话百级离屏合成滤镜层。
- 为 `.transcript` 添加 `contain: layout style`，直接子项启用 `content-visibility: auto; contain-intrinsic-size: auto 84px`，新增 `.transcript-cached`（`position: absolute; inset: 0; content-visibility: hidden` 等保活隐藏样式）配合 `.transcript-wrap` 实现零拆装切换。
- 收窄全局 `button` 的 `transition` 属性集合，避免触发布局与阴影重绘。

### 2.5 TUI 会话加载优化：`src/xsgent/tui/app.py`
- 闲置视图缓存 `_MAX_IDLE_VIEWS` 从 `6` 提升至 `16`。
- `select_session()` 冷加载 `self._store.load()` 移至 `asyncio.to_thread` 避免阻塞终端事件循环。
- `_replay()` 将回放控件收集为批量列表后单次 `await scroll.mount_all(batch)` 并一次滚底。

---

## 3. 真实数据实测结果（Before vs After）

测试数据：真实 `~/.xsgent/sessions/` 副本（129 个文件 / `35.45 MB`），在真实无头 Chromium（CDP）中依次点击体积最大的 6 个活跃会话（`703 KB` – `2,854 KB`）。

| 指标 | 优化前（基线） | 优化后 | 提升幅度 |
|---|---|---|---|
| `SessionStore.list_sessions()`（内存热态 / 重启磁盘缓存） | `382.4 ms`（并发竞争达 `2,386 ms`） | `3.26 ms` / `4.30 ms` | **89× – 117×** |
| `SessionStore.load(2.85 MB)`（进程内热缓存） | `29.23 ms` | `0.101 ms` | **289×** |
| Web 首次开页总耗时（Initial Load） | `2,062.2 ms`（3 次并发 `sessions.list` 各 `~1.18s`） | `264.2 – 305.0 ms` | **~7× – 8×** |
| 冷重启首次切会话（无悬停，SQLite 快照命中）`session.open` | `45 – 790 ms`（2.85 MB 首开 `410 ms`） | `3.7 – 6.7 ms`（2.85 MB `4.5 ms`） | **~90× – 175×** |
| 冷重启首次切会话（120 ms 自然悬停预取）点击→首帧 | `335.3 ms`（峰值 `899.6 ms`） | `17.2 ms`（DOM `10.57 ms`） | **~20× – 85×** |
| 热切换（在 6 个大历史会话间来回点击）点击→首帧 | `157.0 ms`（峰值 `210.1 ms`） | `13.0 ms`（DOM `6.87 – 7.17 ms`） | **~12× – 22×**（< 1 帧 60Hz） |
| 热切换单次总 RPC 耗时 | `2,224.3 ms` | `~1.8 – 5.3 ms`（`1 KB`） | **~420× – 1,200×** |
| 每次切换浏览器强制重排（Layouts） | `126 – 145` 次（`44 – 63 ms`） | `4 – 5` 次（`3 – 5 ms`） | **~25× – 30×** |
| 每次切换主线程卡顿长任务（Long Tasks > 50 ms） | 每次必发 `1` 次（`55 – 118 ms`） | **`0` 次（`0 ms`）** | **彻底消除** |
| 浏览器 Console 错误 | — | **`0`** | — |

---

## 4. 改动文件与验证

- **存储与内核**：`src/xsgent/agent/session.py`
- **Web 后端**：`src/xsgent/web/snapshot_cache.py`、`src/xsgent/web/hub.py`、`src/xsgent/web/transcript.py`、`src/xsgent/web/server.py`
- **Web 前端**：`src/xsgent/web/static/app.css`、`src/xsgent/web/static/js/{app,avatars,chat,inspector,panels,util}.js`
- **TUI**：`src/xsgent/tui/app.py`
- **回归测试**：`tests/test_session_perf.py`（覆盖索引一致性、重启磁盘缓存、LRU 隔离与增量续播、SQLite 新鲜度校验、`knownVersion`/`prefetch`/无广播风暴、冷重启延迟装配、`_snapshot` 零同步子代理读盘）
