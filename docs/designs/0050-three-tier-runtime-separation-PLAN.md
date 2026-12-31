# 0050 — 内核 / 编排运行层 / 前端（Web/TUI/CLI）三层彻底分离架构设计

- **状态**：已批准（2026-12-31）；Phase 0 / Phase 1 同步实施，Phase 2 / Phase 3 规划待排期
- **关联**：[kernel-contract.md](../architecture/kernel-contract.md)、[event-driven-execution-kernel-PLAN.md](event-driven-execution-kernel-PLAN.md)（§8.1–8.6 独立执行与持久唤醒）、[0046](0046-release-distribution-and-self-update-PLAN.md)、[0049](0049-cli-web-unified-update-PLAN.md)

## 1. 背景与现状

- 代码依赖层已清零债务：[tests/test_layering.py](../../tests/test_layering.py) 中 `KNOWN_R1_DEBT`、`KNOWN_R3_DEBT`、`KNOWN_R4_DEBT` 均为空，`L0 → L1 → L2 → L3 → L4` 单向依赖稳定。
- 物理运行时仍强耦合，无法「后台跑任务 + 前台 Web 热更新」：
  1. `xsgent-web`（`web/server.py` + `web/hub.py`）进程内直接运行 `app/turns.py`、Agent Loop 与 Branch 引擎；重启 Web 会中断运行中回合。
  2. `app/evaluation.py` 的评测 worker 虽为独立子进程，但 `watch_parent` 绑定 Web 持有的 `stdin` 管道，Web 退出/重启会触发 EOF → `pause` + `SIGINT`。
  3. Web 前端静态资源（`src/xsgent/web/static/`）与后端 Python 打包进同一受管 wheel，改 CSS/JS 也须走完整切换并重启服务。
  4. `tui/app.py` 直连本地 `app/turns.py`，无法与 Web 共享活体运行态或跨端接管后台长任务。

## 2. 目标架构

| 层 | 进程/部署单元 | 唯一权威职责 | 禁止事项 |
| --- | --- | --- | --- |
| **Layer A：执行内核** | `xsgent.agent`（纯库模块） | LLM 调用、工具/沙箱/权限、0047 隐私代理、分支/Worktree 状态机、预算预留-对账、事件落盘与取消结算 | 不 import HTTP/WS/Textual/PTY UI；不感知多前端；不自带全局 daemon 状态 |
| **Layer B：编排运行层** | `xsgentd` 常驻本地守护（单用户唯一写者） | 活跃 Session 回合、审批/`ask_user` 悬挂队列、分支/Swarm/定时任务、评测 worker 宿主、PTY 会话、事件序号 `seq` 与重放、`update` 维护态 | 不渲染 HTML/CSS/TUI；不直接监听公网端口；不让前端直接改写账本或软链 |
| **Layer C：前端展示层** | `xsgent-web`、静态资源包、`tui`、`cli`、`desktop` | 展示、输入、鉴权/TLS 网关、传输转发、订阅事件流与发起幂等 RPC | 不直接持有 Agent Loop/PTY/评测子进程；不各自实现平行业务状态机 |

### 2.1 `runtime-v1` 契约要点（Phase 2/3）
- **传输与鉴权**：Linux 使用 `~/.xsgent/run/xsgentd.sock`（权限 `0600`，校验同 UID）；Windows 使用受 ACL 保护的 Named Pipe。远端浏览器仍只经 `xsgent-web` 的 TLS + Token 转发。
- **断线重放**：每条事件携带 `(session_id, run_id, seq)`；客户端重连携带 `last_seq`，`xsgentd` 先重放缺失区间再切回实时流。
- **幂等与乐观并发**：所有写操作携带 `operation_id` + `expected_revision`；多端并发审批/答复时首个合法写入原子胜出并广播。
- **隐私边界**：API Key 与 0047 短码映射作用域仅留在 `xsgentd` 内存。

### 2.2 热更新能力矩阵
- **Web 静态资源（CSS/JS/HTML）**：原子切换独立静态目录 + 内容哈希版本号，运行中对话、评测与 PTY 均无感继续。
- **Web 网关（`server.py` / 路由 / 鉴权）**：重启 `xsgent-web`（Phase 1 起评测无感继续；Phase 2 起对话/分支/PTY 无感继续）。
- **TUI / CLI / Desktop 壳**：直接升级重启客户端，后台无感继续。
- **内核 / `xsgentd` 自身**：优雅 Drain（等待当前回合/物理调用结算）+ 原子切换重启 + 重放唤醒（不做 Python 进程内模块热重载）。

## 3. 分阶段实施路线

### Phase 0 — Web 静态资源免重启热更新（已授权实施）
- 新增 `src/xsgent/web/static_assets.py`：支持 `XSGENT_WEB_STATIC_DIR` 或 `~/.local/share/xsgent/static/current` 动态解析静态目录（严格校验属主、无组/其他写权限、关键入口文件存在，失败安全回退内置 `static/`）。
- `web/server.py` 将 `/static` 切换为动态 `DynamicStaticFiles`，增加 `X-Xsgent-Assets-Rev` 响应头与 `GET /api/web/assets/version` 接口。
- 新增 `scripts/deploy-web-static.sh`：原子发布 `versions/<rev>` + 切换 `current`/`previous` 软链（支持 `--rollback`），绝不重启 `xsgent-web.service`。

### Phase 1 — 评测 Worker 脱离 Web 生命周期（已授权实施）
- `app/evaluation.py` 支持 `detach_workers`（默认 `True`）：评测 worker 使用 `stdin=DEVNULL`、POSIX `start_new_session=True`，不启用 `watch_parent` EOF 杀手，记录 `pid` 与 `detached: true` 至 `job.json`。
- `EvaluationControl.close()` 默认不向 detached worker 发送暂停或终止信号（保留显式 `pause_active=True` 供测试与紧急停机）；Web 重启后通过 `.worker.lock` 与 `job.json`/`ledger.json` 无缝接续监控。
- `source_sync` 与 `delete` 继续受 `.admission.lock` + `.worker.lock` 互斥保护。

### Phase 2 — 抽出 `xsgentd` 运行层守护（`runtime-v1`，待排期）
- 新建 `src/xsgent/runtime/` 定义 `runtime-v1` 协议与 UDS 服务；逐步将 `hub.py` 活跃回合、`turns.py` 调度、审批/`ask_user` 悬挂队列、`scheduler.py`、`terminal.py` PTY 迁入 `xsgentd`。
- `xsgent-web` 瘦身为纯 HTTP/WS 鉴权网关；`supervisor.py` 升级为双角色托管。

### Phase 3 — TUI / CLI / Desktop 全面 Attach 化（待排期）
- `tui/app.py` 与 CLI 接入同一个 `runtime-v1` 客户端，实现多端观测与跨端接管。

## 4. 跨平台优先级
- 优先以 Linux（`systemd --user` + UDS）验收 Phase 0–2；Windows 桌面端保持兼容直跑，待 Phase 2 稳定后补 Named Pipe。
