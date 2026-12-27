# 设计稿 0027：Web 子代理面板「分支树」视图（worktree 泳道图）

- **日期**：2026-12-26（同日评审修订）
- **状态**：已实施（2026-12-26，提交 `5969b67` / v0.19.0，已合并 `master`；对应需求 `R-0051`）
- **关联**：
  - [设计稿 0008：分层架构指南](0008-layered-architecture-guide.md)（L1→L3→L4 依赖与 R4 守卫）
  - [设计稿 0012：worktree 与子代理控制面](0012-worktree-and-subagent-control-plane.md)
  - [设计稿 0014：Web 界面重构与子代理实况](0014-web-ui-polish.md)（`recentTools` 工具轨迹、右侧面板与 CSS 变量体系）
  - [设计稿 0017：统一分支协作引擎](0017-unified-branch-engine.md)（`BranchSnapshot.parent_branch_id` / `depends_on` / `worktree_id`）
  - [设计稿 0024：Agent 工程范式](0024-agent-engineering-paradigms.md)（阶段 2 并行集成与本地合并队列）
  - 现状代码：`src/xsgent/agent/worktrees.py`、`src/xsgent/agent/git_state.py`、`src/xsgent/app/git_graph.py`、`src/xsgent/web/protocol.py`、`src/xsgent/web/hub.py`、`src/xsgent/web/ops/turns.py`、`src/xsgent/web/static/js/subagents.js`、`scripts/gen_web_protocol_dts.py`、`tests/test_web_contract.py`

---

## 1. 背景与现状

右侧子代理面板现有 3 个模式（`subagents.js:9-13`：融合 / 卡片 / 指挥台），没有一个反映 worktree 的分支关系：

- **「融合」拓扑是星形图**：`drawTopoLines`（`subagents.js:907-941`）给每个 pill 都从「主代理」节点画一条线，不读 `row.parentId` / `row.depth`（后端已在产出：`hub.py:1848-1853`），也不读 `worktree_id`。
- **worktree 信息只落成一个徽标**：卡片/指挥台里的 `wt:xxx`（`subagents.js:678`、`800`），没有分支、分叉点、提交、合并去向。
- **数据已存在但未到前端**：
  - `WorktreeRecord`（`worktrees.py:120-137`）：`branch`、`base_commit`、`head_commit`、`base_source`、`state`、`owner{child_id,task_id,session_id,label}`、`write_scopes`、`applied_checkpoint`、`changed_files`、`lines_added/deleted`、`created_at`。
  - `WorktreeStore.list()` 行（`worktrees.py:679-716`）**缺** `base_commit` / `head_commit` / `base_source` / `created_at` / `write_scopes`，且在循环内对每条记录重复调用 `_dirty_files()`（O(N) 次 `git status`）。
  - Web 侧 `worktree` RPC 已注册（`ops/turns.py:379-423`），`WorktreesEvent` 只有声明（`protocol.py:684-686`，无生产者），前端无任何 worktree 列表消费。
  - L3 已有 `src/xsgent/app/git_graph.py` 供 Git 面板绘制主线 SVG 提交图（`git.log` RPC，按时间**上新下旧**展示）。

画树前必须尊重的四个事实（已在本机仓库与代码核实）：

1. **`base_commit` 默认不是主线提交，且合成提交不会进入主线 `HEAD`**。默认 `base_source="snapshot"`（`worktrees.py:422-442`），`snapshot()` 用临时 index 把工作区（含未跟踪）打成合成提交 `xsgent worktree base for <label>`，其父提交是当时 `HEAD`（`git_state.py:266-281`），**绝不推进主分支 `HEAD`**；`create_checkpoint()` 也只更新 `refs/xsgent/checkpoints/...`（`git_state.py:291-299`）。本仓现存 27 条记录中，26 条 `base_commit` 为合成快照，1 条（`wt-agent-eng-paradigms`）经变基后 `base_commit` 已直接指向主线合并提交 `2270522`（尽管 JSON 中 `base_source` 仍标 `"snapshot"`），另 1 条（`wt-extensions`）的 `head_commit` 为 `null`。
2. **`apply()` 不是 git merge，且应用瞬间尚未在主线产生新提交**。`apply()` 用 `git apply` 把 `base..branch` 的 diff 打到主工作区，非空 diff 前拍一个 `pre-apply` checkpoint（`worktrees.py:842-888`），空 diff 分支则直接置 `merged`（`worktrees.py:818-829`）。`applied_checkpoint.commit` 也是合成快照（不在主线上），其父提交 `applied_checkpoint.commit^` 才是应用发生时的主线 `HEAD`；且用户往往稍后才在主线提交，因此 `applied_main_head == fork_point` 是高频常态（本仓 `wt-phase1-delta` 与 `wt-phase2a-pairing` 均如此）。
3. **只有写分支才产生 worktree，且 `owner.child_id` 在统一分支引擎下通常为 `null`**。只有 `isolation="worktree"`（或显式 `worktree_id`）的分支才建独立工作树（`branch/engine.py:1059-1060`）；且 `loop.py:4777` 创建 worktree 时仅传 `session_id`，未调用 `bind_owner(child_id=...)`（本仓 2026-12-26 新建的 16 条记录 `owner.child_id` 全为 `null`），同时同一 worktree 可经 `reopen()` 被多个子代理复用。因此关联子代理必须以 `row.worktree_id === branch.worktreeId` 为主键。
4. **历史记录的 git 分支与对象可能已清理，且活跃树 `head_commit` 未落盘**。本仓 27 条记录中 26 条的 `refs/heads/xsgent/*` 已不存在（无 ref 保护，随时可能被 `git gc` 回收）；而 `active` worktree 在 `finish()` 前 `record.head_commit` 为 `null`（或上次 `reopen` 前的旧值），实时提交头只能从 worktree 分支 ref / 工作树 `HEAD` 读取。

---

## 2. 目标与非目标

**目标**

- 在右侧子代理面板新增第 4 个模式「分支树」（上方 worktree 泳道树 + 下方复用子代理卡片流）：以主工作区当前分支的提交线为干，每个 worktree 在**真实分叉点**拉出泳道，展示分支内提交、未提交改动状态、归属子代理（支持 1 对多）与 `apply` 汇入去向。
- 复用现有子代理卡片流与交互链路：点击分支索引、泳道或子代理 pill 即调用 `toggleExpand` 定位并展开对应卡片，无缝沿用内联工具轨迹轮询与放大弹窗。
- 遵循 L1→L3→L4 分层与 Web 单一协议契约（`protocol.py` + `protocol.d.ts` + `test_web_contract.py`）。
- 纯只读、后台线程计算、批量化 git 调用避免子进程风暴；非 git 目录、空仓、远程工作区、缺失对象时自动降级。

**非目标（本稿不做）**

- 不做交互式 git 写操作（merge / rebase / checkout / apply / rm 按钮）；仍走现有 `worktree` RPC 与模型工具。
- 不改 worktree 生命周期语义（`create` / `apply` / `rm` / `prune`），不改分支引擎状态机，不在 `WorktreeStore.list()` 热路径里跑 `git merge-base` / `git log`。
- 不替换「融合 / 卡片 / 指挥台」；不覆盖已 `rm` 的 dirty 记录；不做 TUI 视图。
- 不画分支间依赖边（`depends_on`）与信号路由，留作后续（见 §6 决策点）。

---

## 3. 视图形态与前端架构

### 3.1 统一时间轴与整体结构

全图**统一采用「上新下旧」**（最新提交与运行中子代理位于顶部，与仓库已有 `Git → 历史` 面板 `app/git_graph.py` 及 `git log --graph` 方向一致），避免主干与分支方向相反或打开面板需滚动到底的问题。

模式结构与「融合」对称：**上方分支树画布（`ctrl.treeEl`）+ 下方子代理卡片流（`ctrl.bodyEl` 复用 `.sa-cards`）**，确保 `toggleExpand`（`subagents.js:522`）始终有可展开的卡片与 `TraceRunner` 宿主。

```
┌ 分支树 ──────────────────── [显示已汇入/丢弃] [刷新] ─┐
│ 分支索引：[● wt-agent-eng-paradigms 待应用 +15060/-4] │
│           [● wt-live 运行中 · 3 未提交] [⚠ 重叠]      │
├───────────────────────────────────────────────────────┤
│ 泳道 (SVG, 独立横向滚动)    │ 主干 master (HEAD)       │
│  ●      ○ 未提交(3文件)      │ 2270522 merge: 合并日志… │
│  │      │   [● live-agent]  │                         │
│  │  ●   │  bfbe2e6 差分测试  │                         │
│  │  ●   │  7a16638 阶段 4   │                         │
│  │  ⋮ +5│  (共 8 条提交)    │                         │
│  │  ●   │  85aaa17 阶段 1   │                         │
│  ├──╯───╯  分叉点 (2270522) │                         │
│  ●                          │ 45a2590 feat: DeepSeek… │
│  ⋮                          │ …                       │
│  ● ◄┈┈┈ (汇入，同节点回环)    │ d95b149 feat: 最近任务… │
│  ├──╯   ○ 快照基线 (已汇入)  │                         │
├───────────────────────────────────────────────────────┤
│ 提示：另有 2 个共享工作区子代理（见下方卡片）            │
├───────────────────────────────────────────────────────┤
│ [下方沿用现有 .sa-cards 子代理卡片流，支持展开内部轨迹]  │
└───────────────────────────────────────────────────────┘
```

### 3.2 窄面板几何排版与交互

右侧面板常见宽度 `320px ~ 440px`（`app.css:3529`），且 `.sa-scroll` 为 `overflow-x: hidden`。为避免长分支名或大量历史 worktree 撑破布局，分支树画布拆为两层：

1. **顶部紧凑分支索引条（`flex-wrap` 胶囊）**：
   - 每个可见 worktree 渲染一个可键盘聚焦（`button`，支持 Tab/Enter）的胶囊：泳道色点 + 短 ID + 状态徽标 + 改动统计（`+A/-D` 或 `未提交`）+ 重叠告警标（`dirtyOverlaps` / `siblingOverlaps`）。
   - Hover 胶囊高亮对应 SVG 泳道；点击聚焦并展开关联子代理卡片（无关联子代理时高亮并滚到对应泳道顶部节点）。
   - 存在非当前会话的仓库级 worktree 时，默认优先展示当前会话匹配项，其余可归入可折叠的「其他会话/CLI worktree (N)」分组（见 §6 决策点 2）。
2. **主体泳道图（左 SVG 泳道区 + 右主干提交列）**：
   - **主干列（col 0）**：每条主干提交占固定行高（`28px`，对齐 `panels.js` `GIT_ROW_H`），右侧同行展示短 SHA + 截断提交标题；合并提交（`isMerge=true`）用空心环，普通提交用实心点，当前 `HEAD` 带外环（直接沿用 `panels.js` `commitGraphSvg` 的视觉语言）。主干只渲染真实 git 提交，不臆造主线合成节点。
   - **worktree 泳道（col 1..k）**：每列宽 `20px`；SVG 容器支持**独立横向滚动**（仅在分支数多于面板容宽时出现），主干提交标题区始终保持可读。对已关闭（`merged`/`discarded`）且生命周期区间不重叠的历史分支，可在展示「全部」时复用同一泳道列，控制 27 条记录下的最大列宽。
   - **分支内节点（上新下旧）**：
     - 顶部挂该分支关联的子代理 pill（支持 1 对多，复用 `statusGlyph` / `.sa-topo-node` 风格，点击走 `toggleExpand(ctrl, row.id, true, { scroll: true })`）。
     - `active` 且 `dirty=true`（存在未提交工作区改动，含未跟踪文件）时，在最顶端画一个虚线圆点「未提交（N 文件）」；`active` 无提交且无改动时标「暂无改动」。
     - 其下依次绘制 `commits`（新→旧，上限默认 50 条）；若 `omittedCommits > 0`，在最旧一侧折叠为 `+N` 节点（点击可展开 tooltip 提示总数，不一次画数百个点）。
     - 仅当 `baseCommit != forkPoint` 且 `baseIsSynthetic == true`（真实快照基线）时，在拐入主干前绘制 `○ 快照基线`；已变基到主线或 `baseSource == "HEAD"` 时直接从最旧分支提交拐入主干 `forkPoint`。
   - **分叉点对齐**：
     - 若 `forkPoint` 命中主干窗口内的某条提交，则在该行用水平贝塞尔曲线从泳道拐入主干列；
     - 若 `forkPoint` 早于主干窗口（或 `commitsUnavailable=true`），泳道延伸至底边并标注「基于 `<短sha>`（更早）」或「提交对象已回收」，不强行挂到错误的提交行。
   - **汇入线（`state == "merged"`）**：
     - 当 `appliedMainHead` 命中主干窗口内节点时，从分支最新头节点向主干 `appliedMainHead` 节点绘制虚线汇入曲线；
     - **同节点回环处理**：若 `appliedMainHead == forkPoint`（`apply()` 打补丁后主线尚未提交的高频情况），以紧邻泳道的圆角回环虚线指回该主干节点，并与分叉实线在垂直偏移上错开 `4px` 防重叠；
     - tooltip 明确表述为「已应用到主工作区（当时主干位于 `<短sha>`）」，避免误导为 git merge commit；若找不到汇入点（不在窗口内或缺失），只显示「已汇入」标签，不画悬挂线。

### 3.3 状态配色（严格对齐 `app.css` 现有变量）

| 状态 | 配色变量 | 样式 |
|---|---|---|
| `active` / 运行中子代理 | `var(--primary)` | 实心节点 + 脉冲环（对齐 `.sa-pulse.running`） |
| `committed`（待应用） | `var(--yellow)` | 实心节点 + 待应用徽标 |
| `merging` | `var(--accent)` | 实心节点 |
| `merged`（已汇入） | `var(--green)`（低饱和/半透明） | 实线徽标 + 虚线汇入边，与丢弃明显区分 |
| `conflict` / `broken` | `var(--red)` | 实心/告警点 + 重叠/错误 tooltip |
| `discarded`（已丢弃） | `var(--dim)` | 虚线泳道 + 低不透明度 |

动效规则全部纳入 `app.css` 末尾 `@media (prefers-reduced-motion: reduce)` 块，禁用脉冲与流动动画。

### 3.4 子代理关联、空态与降级

- **关联键（1 对多）**：
  1. 主键：`row.worktree_id && row.worktree_id === branch.worktreeId`（覆盖统一分支引擎与 `reopen()` 复用同一 worktree 的所有子代理）；
  2. 辅键兜底：`!row.worktree_id && branch.childId && row.id === branch.childId`。
- **共享工作区子代理（`isolation="none"`）**：不生成泳道列；树区底部显示提示条「另有 N 个共享工作区子代理（未独立建分支）」，同时全部保留在下方 `.sa-cards` 卡片流中。
- **空子代理但存在 worktree**：`ctrl.rows.length === 0` 时，若处于 `tree` 模式且仓库存在可见 worktree（含 CLI 或跨会话残留），**不隐藏 `treeEl`**，正常展示分支树并在下方省略空卡片区；仅当子代理为空且无 worktree（或处于其他模式且无子代理）时显示 `emptyEl`。
- **降级**：以下任一情况，树区渲染一行柔和提示（不弹错、不空白），若当前会话有子代理行，可选回退渲染现有「融合」星形拓扑 + 下方卡片流：
  - `available=false`（`not_git_repo` / `git_unavailable` / `remote_unsupported` / `empty_repo`）；
  - RPC 失败或超时；
  - 仓库暂无任何 worktree 记录（开启「显示已汇入/丢弃」后仍为空）。

### 3.5 刷新触发、防抖与竞态保护

- **触发时机**：
  1. 切换到「分支树」模式（`switchMode`）或会话切换且当前已处于「分支树」模式；
  2. 面板从隐藏恢复可见（`agentsPanel` 被切回前台时检查 `ctrl.container.offsetParent`）；
  3. 收到 `subagents` 推送且处于「分支树」模式；
  4. **回合结束**：在 `app.js` 检测当前会话从 `running` 变为非 `running`（`meta` / `status` 更新）时，导出并调用 `refreshSubagentTree(agentsPanel)`（解决原方案仅靠 `subagents` 推送漏刷 `worktree_apply` / 手工提交的问题）；
  5. 用户点击树区右上角「刷新」按钮（支持捕获终端内手工 `git commit` / `xsgent worktree apply`）。
- **防抖与竞态**：
  - 自动触发走 `300ms` 合并防抖（手动刷新立即执行）；
  - 面板不可见（`!ctrl.container.offsetParent`）或非 `tree` 模式时**绝不发 RPC**；
  - 每次拉取递增 `ctrl.treeSeq` 并绑定 `sessionId`，慢响应返回时若 `seq` 过期或已切会话则直接丢弃；
  - DOM 更新原地增量替换树区，保持 `.sa-scroll` 滚动位置、`expandedIds`、`selectedId` 与正在运行的 `TraceRunner` 轮询不被打断。

---

## 4. 后端分层、协议契约与性能设计

### 4.1 分层落点（遵守设计 0008 与 `tests/test_layering.py`）

| 层级 | 文件 | 职责 |
|---|---|---|
| **L1** | `src/xsgent/agent/worktrees.py` | 仅做元数据持久化与轻量列表，**不**在 `list()` 里跑 `merge-base`/`git log` |
| **L3** | `src/xsgent/app/branch_tree.py`（新） | 纯只读分支树聚合、git 批量查询、分叉点/汇入点解析与进程内缓存（与 `app/git_graph.py` 同层，供 Web 与未来 TUI/CLI 复用） |
| **L4** | `src/xsgent/web/protocol.py`、`src/xsgent/web/ops/turns.py`、`src/xsgent/web/hub.py` | 定义强类型 RPC `worktree.tree`，拦截远程会话，in-flight 请求合并，重新生成 `protocol.d.ts` |

#### L1：`WorktreeRecord` 与 `WorktreeStore`（`worktrees.py`）

1. `WorktreeRecord` 新增可选字段 `applied_main_head: str | None = None`（`from_dict` 缺省 `None`，100% 兼容存量 27 条旧 JSON）。
2. `apply()` 在**非空 diff 成功应用后**与**空 diff 直接置 `merged` 时**，均记录当时主工作区 `HEAD`（`repo.run("rev-parse", "--verify", "-q", "HEAD", check=False).strip() or None`）写入 `record.applied_main_head`，随 `_save(record)` 原子落盘，并在 `apply()` 返回字典中顺带回传 `applied_main_head`。
3. `WorktreeStore.list()` 补齐记录中已有的零成本字段：`base_commit`、`head_commit`、`base_source`、`created_at`、`applied_main_head`、`write_scopes`（`xsgent worktree list --json` 自动带出；紧凑文本格式 `_format_worktree_list` 保持简洁不变）。
4. **顺带修复 `list()` 性能热点**：当前 `list()` 循环内每条记录都会调用 `_compute_overlaps()`，而后者每次重新执行 `self._dirty_files(repo)`（27 条记录触发 27 次 `git status --porcelain -uall`）且调用了两次 `_all_records()`。改为在 `list()` 顶部一次性读取 `all_records` 与 `dirty_set`，传给 `_compute_overlaps(..., dirty_files=dirty_set)`。
5. 新增公开只读方法 `WorktreeStore.list_records() -> list[WorktreeRecord]`（以及复用 `open_repo`），供 L3 读取元记录，严格遵守 `test_layering.py` R4（不跨模块导入 `_all_records` 等下划线私有方法）。

#### L3：`src/xsgent/app/branch_tree.py`（只读分支树构建服务）

所有只读 git 子进程均使用 `isolate=True`（或 `GIT_OPTIONAL_LOCKS=0`），避免与主代理/子代理并发 git 写入抢占 `.git/index.lock`：

1. **前置探针**：
   - 无 `git` → `available=False, reason="git_unavailable"`；
   - `open_repo(root, allow_shadow=False)` 为 `None` → `available=False, reason="not_git_repo"`；
   - `rev-parse --verify -q HEAD` 为空 → `available=False, reason="empty_repo"`（空仓库无提交）；
   - 读取主分支名：`symbolic-ref --short -q HEAD`，若失败则 `detached=True`，`ref="HEAD"`。
2. **批量一次读取**：
   - **主干提交**：单次 `git log -n <main_limit> --format=%H%x1f%h%x1f%P%x1f%ct%x1f%s HEAD`（**新→旧**，带 `%P` 算 `isMerge = len(parents) > 1`）；
   - **现存 worktree 分支头**：单次 `git for-each-ref refs/heads/xsgent/ --format=%(refname:short)%09%(objectname)` 建立 `branch_heads: dict[str, str]`；
   - **对象存在性**：收集所有待查 `base_commit` / 有效 `head` / `applied_checkpoint.commit`，通过单次 `git cat-file --batch-check=%(objecttype)` 批量校验是否为有效 `commit`（避免 27 条记录发 50+ 次 `cat-file`，且彻底防止 `git gc` 回收后报错）。
3. **单分支解析规则**：
   - **有效 `head_commit`**：
     - 若 `rec.branch` 在 `branch_heads` 中 → 用实时 `branch_heads[rec.branch]`（优先反映 `active` 树内未 `finish()` 的最新提交）；
     - 否则若 `rec.state == "active"` 且目录存在 → 读工作树 `HEAD`；
     - 否则回退 `rec.head_commit`，再回退 `rec.base_commit`。
   - **`dirty`（未提交改动）**：对 `rec.state == "active"` 且目录存在的记录，在工作树内检查未提交变更（复用 `WorktreeStore` 统计），标记 `dirty: bool` 与实时 `changedFiles / linesAdded / linesDeleted`。
   - **合成基线判定（`baseIsSynthetic`）**：仅当 `base_commit` 为有效 commit 且其 subject 以 `xsgent worktree base` 开头时为 `True`（不盲信 JSON 里的 `base_source`，兼容类似 `wt-agent-eng-paradigms` 变基后 `base_commit` 已指向主线提交的情况）。
   - **分叉点 `forkPoint` 解析**：
     1. 若有效 `head` 存在且对象有效 → `git merge-base <main_head> <effective_head>`；
     2. 否则（或无公共祖先）且 `base_commit` 对象有效：
        - 若 `baseIsSynthetic` 为 `True` → 取 `rev-parse --verify -q <base_commit>^`（若无父提交再回退 `base_commit`）；
        - 若 `baseIsSynthetic` 为 `False`（如 `base_source == "HEAD"` 或已变基）→ 直接取 `base_commit`；
     3. 对象均已缺失 → `forkPoint = None`、`commitsUnavailable = True`。
   - **分支内提交 `commits`（新→旧）**：
     - 仅当 `base_commit` 与有效 `head` 均存在且 `head != base_commit` 时查询：
       - `total = int(git rev-list --count <base>..<head>)`；
       - `git log -n <branch_limit> --format=%H%x1f%h%x1f%P%x1f%ct%x1f%s <base>..<head>`（保持**新→旧**，与主干及 `git.log` 一致，确保截断时始终保留最新提交）；
       - `omittedCommits = max(0, total - len(commits))`。
     - 否则 `commits = []`, `omittedCommits = 0`（对空改动 `discarded` 零子进程）。
   - **汇入点 `appliedMainHead` 兼容解析**：
     - 优先使用 `rec.applied_main_head`（`appliedMainHeadInferred = False`）；
     - 若为 `None` 且 `rec.state == "merged"` 且 `rec.applied_checkpoint.commit` 对象有效 → 解析 `rev-parse --verify -q <cp_commit>^`（取 `pre-apply` 快照的父提交，即应用发生时的主线 `HEAD`；若存在则设为 `appliedMainHead`，`appliedMainHeadInferred = True`）。

### 4.2 Web 协议契约：新 RPC `worktree.tree`

遵循全仓 66 个 op 的点分域命名规范（`git.log` / `audit.context_diff` / `usage.overview`），在 `src/xsgent/web/protocol.py` 新增强类型请求/响应模型，在 `src/xsgent/web/ops/turns.py` 注册 **`worktree.tree`**（并在实现时同步执行 `uv run python scripts/gen_web_protocol_dts.py` 更新 `protocol.d.ts`、更新 `tests/test_web_contract.py` op 计数 `66 → 67` 及 `ops/__init__.py`、`protocol.py` 注释）。

- **远程会话拦截**：`handle_worktree_tree` 在调 L3 前必须先检查 `view.session.remote is not None` 或 `workspace_for(view.root) is not None`，直接返回 `available=False, reason="remote_unsupported", message="远程工作区暂不支持 worktree 分支树"`，严禁把远端路径喂给本机 `open_repo()`（防止碰撞本机同名目录）。
- **`WorktreesEvent` 处置**：本稿采用按需拉取，暂不引入推送事件，避免无消费方的冗余广播；已声明未使用的 `WorktreesEvent`（`protocol.py:684-686`）留待后续需要推送时再启用或单列清理。
- **`hub._subagent_rows` 不需要改动**：`worktree_id` / `worktree_state` / `parentId` / `depth` 均已下发（`hub.py:1848-1861`）。

**请求（`WorktreeTreeRequest(SessionOpRequest)`）**：

```json
{
  "session": "<session_id>",
  "includeAll": false,
  "mainLimit": 20,
  "branchLimit": 50
}
```
（服务端对 `mainLimit` 钳制在 `1..100`、`branchLimit` 钳制在 `1..200`。）

**响应（`WorktreeTreeResponse(OpResponse)`）**：

```json
{
  "available": true,
  "reason": null,
  "message": null,
  "main": {
    "ref": "master",
    "head": "2270522c83df…",
    "detached": false,
    "commits": [
      {
        "sha": "2270522c83df…",
        "short": "2270522",
        "subject": "merge: 合并会话日志存储适配层与封存压缩",
        "ts": 1766750000,
        "isMerge": true
      }
    ]
  },
  "hiddenCount": 7,
  "branches": [
    {
      "worktreeId": "wt-agent-eng-paradigms",
      "branch": "xsgent/wt-agent-eng-paradigms",
      "state": "committed",
      "baseCommit": "2270522c83df…",
      "headCommit": "bfbe2e66366e…",
      "baseSource": "snapshot",
      "baseIsSynthetic": false,
      "forkPoint": "2270522c83df…",
      "forkInWindow": true,
      "dirty": false,
      "commitsUnavailable": false,
      "omittedCommits": 0,
      "commits": [
        {
          "sha": "bfbe2e66366e…",
          "short": "bfbe2e6",
          "subject": "fix(agent): 差分测试比较同路径状态值内容差异…",
          "ts": 1766759000,
          "isMerge": false
        }
      ],
      "sessionId": "20261226-182934-636ab2",
      "inCurrentSession": true,
      "childId": null,
      "taskId": null,
      "label": "wt-agent-eng-paradigms",
      "writeScopes": [],
      "appliedMainHead": null,
      "appliedMainHeadInferred": false,
      "appliedCheckpoint": null,
      "changedFiles": 46,
      "linesAdded": 15060,
      "linesDeleted": 4,
      "overlaps": false,
      "dirtyOverlaps": [],
      "siblingOverlaps": [],
      "createdAt": "2026-12-26T18:32:27+08:00"
    }
  ]
}
```

> 实施补充：响应 `branches[]` 每项额外带 `dirtyFiles: string[]`（未提交文件相对路径），供前端显示「未提交（N 文件）」。

### 4.3 缓存、并发合并与性能预算

- **精细指纹缓存**：
  - 缓存键：`(repo_root, include_all, main_limit, branch_limit)`（`inCurrentSession` 在返回前按 `view.session.id` 轻量标注，使同仓库多会话共享同一份 git 扫描结果）；
  - 失效指纹：`(main_head, tuple(sorted(branch_heads.items())), meta_dir_stat_tuple)`，其中 `meta_dir_stat_tuple` 为 `.xsgent/worktrees/*.json` 的 `(name, mtime_ns, size)` 列表；
  - **活跃树防脏读**：若缓存快照中包含 `state == "active"` 的 worktree（其工作区未提交文件变动不会改 `main_head` / `refs` / JSON mtime），对该快照施加短 TTL（`2.0s`），超时后重算；无活跃树时完全由指纹精确命中，0 次额外 git log。
- **In-flight 并发合并**：在 `Hub` 维护 `branch_tree_inflight`（复用 `hub.git_status_inflight`，`web/ops/files.py:345`），同 key 并发请求共用同一个 `asyncio.Task`，后台在 `asyncio.to_thread` 执行，绝不阻塞事件循环。
- **子进程预算**：
  - 默认 `includeAll=false` 时，跳过滤出的已关闭历史记录，仅对活跃/待应用/冲突分支查日志；
  - 缓存命中且无活跃树时仅做 1 次 `rev-parse HEAD` + 1 次 `for-each-ref` + `stat` 目录即可返回。

### 4.4 测试矩阵

- **`tests/test_worktrees.py`**：
  - `list()` 新增字段与 `xsgent worktree list --json` 回归；
  - `apply()` 非空 diff 与空 diff 两条路径均写入 `applied_main_head`；
  - 旧 JSON（缺 `applied_main_head`）`from_dict` 兼容；
  - `list()` 对多条记录仅调用一次 `_dirty_files()` 的性能回归。
- **`tests/test_branch_tree.py`（新）**：
  - L3 树构建与 `worktree.tree` RPC 完整覆盖：
    - 快照 base / `HEAD` base / 已 rebase 到新主线的分支（含 `base_source="snapshot"` 但 `base_commit` 在主线上的场景）的 `forkPoint` 与 `baseIsSynthetic`；
    - `active` worktree 实时分支提交（未 `finish()`、`record.head_commit=None`）与未提交改动 `dirty=true`；
    - `commits` 新→旧排序与 `branchLimit` 截断及 `omittedCommits` 计数；
    - `apply()` 后 `appliedMainHead` 精确指向及老记录经 `applied_checkpoint.commit^` 回退，含 `appliedMainHead == forkPoint`；
    - 分支 ref 已删、git 对象被 gc 回收（无效 SHA）时的安全降级（`commitsUnavailable=true`，不抛异常）；
    - 非 git 目录、空仓库（unborn HEAD）、detached HEAD、远程工作区（`session.remote` 拦截不读本机目录）；
    - 指纹缓存命中、主线 commit / 分支 commit / JSON 更新 / active TTL 失效，以及并发 singleflight。
- **`tests/test_web_contract.py`**：op 计数更新（`66 → 67`）+ `protocol.d.ts` 与生成器字节一致校验 + 前端静态 op 名扫描校验。
- **`tests/test_web_ui_upgrades.py`**：复用现有 Node ESM 单测通道（`test_web_ui_upgrades.py:1026`），对 `subagents.js` 导出的分支树纯函数做单测（`worktree_id` 主键与 `childId` 辅键 1 对多关联、隐藏/显示与会话分组过滤、主干/分叉/回环汇入几何坐标计算），并执行全量 `node --check`。
- **`tests/test_layering.py`**：验证 L1/L3/L4 无 R1/R3/R4 违规。

---

## 5. 验收点

1. **`WorktreeStore` 兼容与性能**：`WorktreeStore.list()` 与 `xsgent worktree list --json` 返回新增字段（文本输出保持紧凑）；存量 27 条旧记录全部正常解析并可被 `worktree.tree` 渲染，不抛异常；`list()` 单次调用不重复执行 O(N) 次 `git status`。
2. **分叉点与提交顺序**：主线提交 A→B 后创建 worktree，`forkPoint == B`；worktree 内依次提交 c1、c2 后（无论是否已 `finish()`），`headCommit == c2`、`commits` 按新→旧排列为 `[c2, c1]`（与主干及 `git.log` 一致）；分支变基到新主线后 `forkPoint` 跟随 `merge-base`，且已变基分支不误画伪快照节点；超出 `branchLimit` 时正确返回 `omittedCommits`。
3. **汇入语义**：`apply()` 成功后（非空与空 diff）`state == "merged"` 且 `appliedMainHead` 为应用前主工作区 `HEAD`；存量仅有 `applied_checkpoint` 的旧记录能经 `commit^` 正确回退；`appliedMainHead == forkPoint` 时渲染清晰的同节点回环汇入虚线且不与分叉线重叠；汇入点不在窗口内时只展示「已汇入」标签，无悬挂线。
4. **面板切换与状态保持**：「分支树」模式可平滑切换并持久化，保持当前会话的展开项、内部调用轮询、选中态与滚动位置；默认隐藏 `merged`/`discarded`（并提示 `hiddenCount`），打开开关后可见且支持独立横向滚动不撑破窄面板；提供手动刷新按钮。
5. **实时联动与 1 对多归属**：派发 `isolation="worktree"` 子代理后，分支树出现从当前主线头分叉的新泳道（即使尚未提交也能显示未提交改动状态），通过 `row.worktree_id` 关联并在列顶挂出子代理 pill（多子代理复用同一 worktree 时均可见）；状态随 `subagents` 推送与回合结束自动刷新；点击 pill 展开下方卡片并沿用内部调用轨迹轮询。
6. **空态与共享工作区子代理**：纯只读分支（`isolation="none"`）不生成分支列，在树区给出「另有 N 个共享工作区子代理」提示并在下方卡片流正常展示；当前会话无子代理但仓库存在 worktree 时，分支树模式仍正常展示树视图。
7. **全面降级与远程隔离**：在非 git 目录、`git` 缺失、空仓（unborn HEAD）、远程工作区（`--remote`）、记录损坏、分支已删或 git 对象缺失、RPC 失败时，均优雅降级显示一行明确原因，绝不误读本机同名路径、不弹错、不空白。
8. **性能与并发安全**：`worktree.tree` 在后台线程批量计算、使用 `GIT_OPTIONAL_LOCKS=0` / `isolate=True` 不抢仓库锁、具指纹缓存与 in-flight 合并；面板隐藏或非 `tree` 模式时不发 RPC；切会话防慢响应覆盖。
9. **视觉与可访问性**：状态配色与现有 `app.css` 主题变量（`--primary` / `--yellow` / `--green` / `--red` / `--dim`）一致；深/浅主题均清晰；键盘可聚焦分支索引与子代理 pill；`prefers-reduced-motion` 下无闪烁或持续动画。
10. **质量与契约门**：`uv run pytest` 全过（含 `test_worktrees.py`、`test_branch_tree.py`、`test_web_contract.py`、`test_web_ui_upgrades.py`、`test_layering.py`）、`uv run python scripts/gen_web_protocol_dts.py --check` 通过、`uv run ruff check .` 0 issues、`uv run pyright` 0 errors、前端全量 `node --check` 通过。

---

## 6. 决策点

### 已在本次评审中收敛的技术决定

- **时间轴方向**：统一**上新下旧**，与 `Git → 历史`（`app/git_graph.py`）一致，活跃分支与子代理 pill 置顶可见。
- **架构分层与 RPC 命名**：构建器下沉至 L3 `src/xsgent/app/branch_tree.py`，L4 新增点分命名的强类型只读 RPC `worktree.tree`（同步生成 `protocol.d.ts`），不污染 `WorktreeStore.list()` 热路径。
- **子代理关联键**：以 `row.worktree_id === branch.worktreeId` 为主键（支持 1 对多，兼容 `owner.child_id=null`），`childId` 仅作回退。
- **视图容器组合**：`tree` 模式采用「上方分支树画布 + 下方复用 `.sa-cards` 卡片流」，零重复实现展开与内部调用轮询。

### 产品决策点（实施已按推荐默认收敛）

> 实施时已按各条推荐默认落地：第 1 条新增第 4 个模式「分支树」，第 2 条当前会话置前 + 其余归入可折叠分组，第 3 条留待下一稿，第 4 条采用 20/50 默认窗口。

1. **入口方式**：新增第 4 个模式「分支树」，还是替换当前「融合」模式？（推荐**新增第 4 个模式**；融合 / 卡片 / 指挥台保持不动，零破坏现有心智。）
2. **跨会话 worktree 展示范围**：默认只展示当前会话（`owner.session_id` 或当前 `rows` 命中）的 worktree，还是展示同仓库全部未清理 worktree？（推荐：**当前会话匹配的置前高亮，同仓其余活跃/待应用 worktree 归入可展开的「其他 worktree (N)」分组**，避免本仓多任务残留喧宾夺主，又不丢失全局态势。）
3. **子代理派生树与依赖边（`parent_branch_id` / `depends_on`）**：是否在本稿一并绘制只读子代理之间的派生层级与依赖边？（推荐**留到下一稿**；本稿聚焦 git worktree 泳道与主线，保持复杂度可控。）
4. **窗口默认上限**：主线提交窗口默认 `20` 条、单分支提交上限 `50` 条是否合适？（如需要，可在树区底边预留「加载更多主干提交」扩展点，类似 `Git → 历史` 的分页。）
