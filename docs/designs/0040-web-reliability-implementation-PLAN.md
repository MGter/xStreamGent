# 0040：0038-W2 Web 前端可靠性与状态所有权实施手册

> 长期 UI 规范与新增功能验收以 [Web UI 设计与交互契约](../architecture/web-ui-contract.md) 为准；本篇保留为阶段实施计划。

- 日期：2026-12-29
- 基线：master `05750ee6c879d70817ce6d4afa4e3f99f2615245`
- 状态：W2-A/B1–B4/C 已有本地候选；按附录实施证据核对，未完成场景不得标记通过。W2-D 暂缓。
- 上位计划：[0038 证据驱动的内核职责收敛与 Web 稳定性计划](0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md) §6.2、§15–17。本手册细化 W2，不改变 Core S1–S3 和 E1/E2 的既有边界。
- 基线证据：[GitHub CI 52470059289](https://github.com/MGter/xStreamGent/actions/runs/52470059289)：5/5 成功；Linux 2822 passed / 25 skipped；Windows 定向 281 passed / 16 skipped；原生严格沙箱和 Chromium E2E 各 1 passed；Ruff、Pyright、JS、fake eval 绿灯。

## 0. 执行摘要

当前不缺前端功能，缺的是能持续演进的正确性边界。先补真实浏览器证据，再迁移能够明确归属的状态，最后做局部类型守卫和有测量依据的减法。**保留原生 ES Module、Python 静态资源分发、现有界面和 Web 协议。**

| 切片 | 优先级 | 交付 | 合入条件 |
|---|---|---|---|
| W2-A0 | P0 | 独立 E2E fixture、确定性假模型、现有登录 smoke | 真 Chromium 非 skip，零外部模型调用 |
| W2-A1 | P0 | 流式、工具、审批/提问、取消、重连/切换 | 真实服务器动作及会话持久化可核验 |
| W2-A2 | P1 | 审计、设置、桌面/窄屏场景；记录已有缺陷 | 正常路径绿；竞态缺陷有可运行复现 |
| W2-B1 | P0 | 审批/提问投影及连接生命周期 | 同一请求一次生效；断线状态可恢复 |
| W2-B2 | P0 | 设置草稿和提交事务 | 不串目标、不重复提交、不误报成功 |
| W2-B3 | P1 | 审计请求所有权和显示模型 | 不串会话、脱敏档位及筛选；0/null 区分 |
| W2-B4 | P1 | 分支行/拓扑/选中纯逻辑与轮询归属 | 无跨会话旧响应、无滞留计时器 |
| W2-C | P1 | 局部 checkJs + 协议解码边界 | 真实入口受静态约束，不全仓强转 TS |
| W2-D | P2 | 性能基准及有证据的小步布局/CSS 整理 | 交互和打包无回归，性能数据支持改动 |

顺序 A0 → A1 → A2 → B1 → B2 → B3 → B4 → C → D。每个切片可以进一步分小 commit。A 中发现的确定性红测应与其最小修复在同一可独立合并 PR 落地；不要把新增失败测试永久设为 xfail 或 skip。B 只迁移仍未收口的逻辑，不二次重写 A 已修的边界。P0 真实权限错误立即修复并前移对应 B 切片。C 的标注可随 B 引入，C 完成强制门禁。D 性能测量可早做，优化必须有证据。真实模型 E1 可独立开展，但需作者批准模型与费用，本专项全部离线。

## 1. 源码实勘与风险台账

以下定位来自基线代码，行号随重构漂移，以函数名为准。前端目录下 20 个第一方 JS 共 19,770 行；`app.css` 5,357 行。已有三个 Node 单测文件和真实 Playwright smoke。文件体量不是缺陷本身。

| 入口/源码（相对仓库根目录） | 已观察到的事实 | 待验证和处理 |
|---|---|---|
| `src/xsgent/web/static/js/api.js`：Api.connect/call、state/callHere | 收包直接 JSON.parse；旧 socket 回调没有显式 epoch 过滤；等待表全量清除；callHere 读取当前 state.meta；已有 OpRequestMap JSDoc 但未 checkJs | 旧连接关闭/响应不影响新连接；坏包、send 异常、超时；不可安全自动重放写请求 |
| `app.js:chatHooks/global/事件 open`（以下无前缀 JS 指同目录） | 负责跨面板投影，subagents/metrics 按会话缓存；approval.done/ask.done 当前分派只取 id；reconnect 再取 hello 和打开面板 | 与真实 session、连接代次及已有 ChatPane 打开代次对齐；核对关闭和重连清理 |
| `chat.js` + `chat_state.js` | W1 已有 reducer、打开代次、快照/流修订、A→B→A 护栏；冷打开尾部 30 条、历史按 25 分片；缓存上限 20/24 | 保留已有机制，补 E2E；不再发明第二套 Chat reducer；缓存是 DOM 视图不是历史真源 |
| `dialogs.js:renderInlineApproval/openApproval/renderInlineAsk/openAsk/setApprovals/setAsks/pumpDialogs` | 两类队列 + 内嵌/模态两种渲染；多处先过滤请求、关闭卡片，再异步 RPC；现有去重以 id 为主，快照同 id 不更新旧对象 | RPC 明确失败与提交结果未知分离；请求作用域、重复快照/事件、自动关闭与用户拒绝分离。先审计服务端 ID 唯一性和事件 session/rev |
| `dialogs.js:settingsDialog` | GET 后直接修改 data；before 用 JSON.stringify；保存按钮、Ctrl+S、保存后重启共用 save 但无统一提交锁；save 借 callHere 当下会话；服务端全局设置及部分会话副作用 | 打开时捕获目标；单飞保存/重启；基线只在确认后推进；脏态基于实际 payload；跨客户端并发不可只靠 UI 声称解决 |
| `audit.js:_dedupJsonFetch/createAuditPanel.refresh` | URL 单飞；`promise.finally` 派生 promise 未消费；refresh 在 await 后直接赋值/重画/错误显示，无当前请求代次校验 | 后请求先返回时旧响应覆盖或显示旧错；严格脱敏切换不泄漏旧档位；失败清理无未处理 rejection；已有后端聚合不复制 |
| `subagents.js:normalizeRow/findFocusRow/syncSession/pollTrace/showSubagents` | 防御性旧字段兼容、WeakMap controller、多个计时/轮询，当前会话来自 state.meta | 行规范化/选中是纯投影；定时器和 DOM 留在 controller；旧轮询、A→B→A、关闭清理 |
| `web/protocol.py → scripts/gen_web_protocol_dts.py → protocol.d.ts` | 已有请求、事件及部分响应声明；hello/settings.get 等返回 unknown，事件内嵌对象部分 Record<string, unknown> | 局部类型守卫不能靠大范围 any 弱化契约；必要时在 Python 真源补 schema |
| `static/app.css`、`static/index.html`、`web/server.py`、`web/ops/sessions.py:handle_hello` | 登录也加载 app.css；assetVersion 当前只扫描根层 CSS 和 js/*.js；若拆嵌套 CSS 会漏版本变化 | 保持 cascade、登录及资源缓存；检查 wheel、desktop 静态包，不仅开发目录 |

上表中可见的结构和流程是静态事实，特定竞态是否在实际前端出现仍以 A 阶段复现为准。禁止以本表直接认定已经发生数据泄漏。后端 `web/hub.py:_respond/_respond_ask` 与 `web/ops/turns.py:handle_approve/handle_ask_respond` 持有真实 pending/future；已处理 ID 会被拒绝；未知审批 outcome 默认拒绝。因此前端提交状态不能代替权限结果。设置后端 `web/ops/settings.py:handle_settings_get/save` 由 Hub 的 Settings 和持久化服务决定；session 影响部分工作区/会话投影，不等同整份设置按 session 独立存储。

## 2. 状态所有权契约

| 状态 | 唯一事实源/所有者 | 前端允许持有 |
|---|---|---|
| 会话历史、工具/回合结算 | SessionStore/Hub/Core，WebRenderer 投影 | ChatPane 已有快照和事件 reducer；不自行宣布工具执行成功 |
| 分支运行阶段、预算、交付、pending settlement | BranchEngine/后端快照 | subagents 每会话最新投影；缺失字段显示 unknown，不能推导出可交付 |
| 审批和交互提问 | Hub pending/future | 待处理投影、当前提交状态、弹窗/内嵌位置；不能自行授权 |
| 设置 | 服务端确认的设置及配置文件 | 一个编辑事务的基线、草稿、提交快照；密钥只写不读 |
| 审计 | 服务端 audit/report 及脱敏口径 | 当前查询参数、加载状态、纯展示格式化、暂存结果 |
| 连接及 RPC | 单一 Api 实例 | 已连接代次、pending、重连定时器；不作业务事实库 |
| 局部交互 | 对应组件 | DOM、焦点、滚动、动画、选中、筛选、折叠等 |

约束：纯模块无 document/window/localStorage/DOM、网络、计时器，不 import api.js 或渲染器；使用传入的时间与数据；函数输入不被修改。渲染模块只编排副作用和更新视图，保持既有 `chat_state.js` 与 `permission_view.js`。现有全局 state 仅作兼容协调器，逐步限制新的写点，不作一刀切删除。允许视图缓存，但须声明 scope、有效期和失效条件。不要造通用事件总线、万能 store、DI、React/Vite、Redux。

## 3. W2-A：真实浏览器证据先行

### A0：扩建测试入口（只做一次）

修改 `tests/test_web_e2e_playwright.py`，必要时抽测试专用 `tests/_web_e2e_support.py`，保留现行 `XSGENT_E2E_REQUIRE`。现有 smoke 用真实 Hub + create_app + uvicorn 绑定回环地址，GET / 返回 401 登录表单、POST /login、等待 WebSocket hello。延续此路线。

- Fixture 为每例创建临时 XSGENT_HOME（核对 conftest 已有 home 覆盖机制）、SessionStore、workspace、独立 browser context；关闭真实模型目录刷新、后台建议/标题/清理等外部请求或使用确定性假客户端。真实设置文件不得触及用户 HOME。
- 用测试端可控的 Uvicorn socket/启动同步信号消除先探端口再 bind 的竞争；测试结束显式关 browser/context，再 server.should_exit + join；挂起 task、监听 socket 泄漏为失败。避免将固定 sleep 当同步。
- Fake 只替换模型边界。参考 `tests/test_agent.py:ScriptedLLM` 的 TextDelta/ToolCall/TurnComplete，复用 `app/turns.py` 的 llm_cls 工厂（通过测试 wrapper 向实际 `hub._run_agent_turn` 调用传入），不要替换 Hub 权限 future、路由、SessionStore、WebRenderer 或前端 JS。fake 工厂支持 turn 所需接口和异步取消；若选择本地 OpenAI 兼容假服务，也必须留真实执行链路，不新增生产测试开关。
- 由测试线程用 Event/Barrier 或通过服务端 loop 安全同步控制 chunk、工具、断线和恢复；不跨线程直接操作 asyncio 对象。禁止真实外部模型及命令风险；提供临时工作区内的无害 marker 文件用于效果断言。使用本地回环或测试客户端 allowlist，禁止联网；CI 不依赖真实 API key。
- 使用可访问性 role / name、稳定 data-testid（只对确实无法定位的交互加）；不要依赖中文文本之外的偶然 DOM 层级、截图整页哈希或静态源码 grep 代替行为。捕获 pageerror、console error、WebSocket 收发、请求错误；仅排除已证实预期登录 401 和故意断网窗口的特定错误，不吞所有 error。
- CI 每例失败留脱敏的 trace/截图/日志（只含合成数据）；不记录 token、cookie、模型密钥、用户路径。任何测试跳过在强制 E2E 下视为门禁失败；浏览器安装/启动失败为环境阻塞而非成功。

### A1/A2：场景矩阵（必须实际执行）

| ID | 操作 | 双重验收（浏览器 + 后端） |
|---|---|---|
| E01 | GET 登录、提交真实表单、hello | 未授权不能进入；正确 token 才建立 WS；真实 hello 非自造帧；现有登录 smoke 保留 |
| E02 | 发送唯一文本；模型逐段输出，发一次只读工具 | 中间 delta 与最终内容一致、卡片显示结果/正确状态；SessionStore 最终条目、tool_call_id 一次且成对；刷新恢复无重复 |
| E03 | 安排真实要求审批的无害工具，点击允许一次 | 工具在允许前无副作用；按钮只发一次 approve；服务器 future 为 once，marker 文件仅在放行后存在；审批卡撤销 |
| E04 | 同样工具点击拒绝、Escape（既有显式拒绝语义） | 无 marker 副作用；后端 rejected；卡片移除且返回结果匹配，不是仅改 UI |
| E05 | ask 推荐项、自定义、非法或禁止 skip；重复点击 | 允许的答案被 normalize_response 接受并持久化；非法不发送或服务器拒绝，不误标 done；真实 ack；同请求无重复副作用 |
| E06 | 模型停在 stream barrier、点击取消；另测审批中断 | 后端任务最终退出，工具/回合结算一致；审批撤销非自动拒绝请求；刷新不能复活旧回合 |
| E07 | 人为切断 WebSocket、等真实恢复、继续同会话 | 旧 pending 调用结算，新连接 hello + snapshot；不自动重放 input/approve；消息不丢不重；可重新交互 |
| E08 | 两会话 A/B 切换，延迟旧 A 响应，再 A→B→A；分屏 | 听从最新 openSeq/streamRev；标题、工具、卡片、统计不串会话；真实服务端各自历史独立 |
| E09 | audit session/14d、模型/内核/用户页；standard→strict，故意让旧响应后到 | 真实 GET 请求参数、结果与服务端同口径；旧查询/旧 error 不能覆盖；0 与未知不会混淆，严格档位不闪现旧标准脱敏 |
| E10 | 设置打开、改安全无害字段、取消/保存、重新打开 | 取消零写入；保存后 GET 和磁盘等价，刷新仍是新值；失败保留草稿；敏感字段空白，不回填秘密 |
| E11 | 保存按钮与 Ctrl+S 同时；保存中切会话；模拟拒绝或响应丢失；保存并重启用测试端限制动作 | 一次写入；正确目标；过期返回不关闭新对话；未知状态需复核，不自动重放；未确定成功不得触发重启 |
| E12 | 新分支及终态、拓扑选中/轮询、切会话 | 真实或从合法服务端快照生成的合成枝条（注入样本标注为投影测试）；不显示旧 UI 状态、无假造通过结论 |
| E13 | 1440×900、390×844、900 断点两侧；登录、对话、审批、设置、审计 | 控件可见可操作；侧栏可开闭、焦点可恢复、无非预期横向溢出；不屏蔽危险操作确认 |

E03/E04 优先用真实默认工具与明确 PermissionState/ApprovalPolicy 触发，先在 Python 定向测试证明确有审批，再把同一输入走浏览器。若平台不支持该沙箱，选本地可控、受真实审批服务管辖的测试工具，不降低产品权限。E08/E09 的延迟可以只拦截/释放目标 HTTP 响应或由 Hub fixture 调度；不可把整套 WS 伪造当真实主链路。最终各 ID 可参数化合并执行，不以 case 数凑指标。真实浏览器证据分级：全链路/服务端快照投影/纯逻辑；下游不得混淆。

### A 的命令

```bash
uv sync --locked --dev --extra web
uv run --with playwright==1.52.0 playwright install chromium
# Linux CI 使用 --with-deps，固定已验证 ubuntu-24.04
XSGENT_E2E_REQUIRE=1 uv run --with playwright==1.52.0 pytest -q tests/test_web_e2e_playwright.py
uv run pytest -q tests/test_web_contract.py tests/test_web_reliability.py tests/test_web_chat_controls.py tests/test_web_inline_cards.py
node --test tests/js/*.test.mjs
```

PowerShell 本地先设 `$env:XSGENT_E2E_REQUIRE = "1"`，再跑 uv 命令。新拆分的测试文件显式加入 CI；若使用命名匹配需验证收集列表，勿漏测原 smoke。CI 失败附场景 ID、fixture SHA、真实后端证据、错误和重现步骤。

## 4. W2-B1：审批/提问及连接状态

### 4.1 具体修改

优先小修 `api.js:Api.connect/call`，配合 `app.js` 的 open/event 分派。每次实际 open 尝试有递增 epoch，旧 socket 的 open/message/close/error 均无权修改当前 socket、waiting、计时器或 UI；每个 waiter 与连接及请求 ID 绑定。发送失败应立即清除 waiter；畸形包或未知 re 诊断、有界处理，不让 JSON.parse 异常逃出。只针对明确需要的 RPC 加可配置有限超时，区分服务器明示错误和传输结果未知；不可给所有耗时操作随意强设短 deadline。单个重连计时器，退避原 500ms→10s 逻辑保留；4401 只由当前连接触发登录回退。不自动重发 input、approve、ask.respond、settings.save 等写请求。

新增建议文件 `prompt_state.js`（实际命名可微调）、`tests/js/prompt_state.test.mjs`，以及最小连接状态测试。将 set/add/drop/remove 和提交重复防护提取成纯队列操作；present/close/render 仍在 dialogs.js。app.js 分派绑定 session + kind + request ID；先核对服务端全局唯一 ID 是否保证、legacy event 是否含 session。当前 protocol 的 done session 为 optional，不能用当前活跃会话猜；仅在旧 ID 能唯一解析时兼容，否则触发 resync。快照必须是该 session 及当前请求代次；同 ID 更新数据时不得重置正在编写的自定义回答。用户确实选择时才提交，重绘/服务端撤销/切会话/脱网不得触发 onclose 的拒绝或 skip 副作用。

推荐数据形状（不是新增 wire 契约）：

```js
// key: (sessionId, kind, requestId)，不要只用当前 session。
// serverState: pending -> done（来自当前快照或服务端事件）
// clientSubmit: idle -> submitting -> acknowledged / rejected / unknown
// acknowledged 只代表 RPC 确认，不代表工具成功；done 由服务端事实决定。
```

- beginSubmit 捕获 target、当前连接代次、提交序号；重复按钮或键盘同条请求只能占有一次。
- 已明确拒绝 RPC（如参数非法）且当前权威列表仍 pending：保留/恢复正确卡片、解释错误；"已经处理过了" → 拉取真实列表，不自行认定允许或拒绝。
- 连接断开、超时、send 之后异常：unknown；等待重连同步。若权威快照确认仍 pending，可恢复供用户明确再选择，不自动重放。晚到 ack 不能覆盖更早的 done 或新请求。
- 真实快照移除条目/回合取消：移除视图并停止该请求的局部 submission；会话离开只移除投影，不撤销服务端等待。跨窗口同时操作仍以服务器的 pending/future 为准。
- 保留原快捷键防误触延迟、审批优先于 ask、旧版 fallback modal、请求 payload 校验（`defaultAskOptionId/buildAskPayload` 可原样迁纯函数）；未授权 outcome 绝不默认 allow。

### 4.2 必须单测

重复事件、空快照、同 ID 更新、不同会话键冲突、无 session 的 legacy done 歧义、两个面板、队列优先顺序、双击一次、确认前未知、错误恢复、done 先于 ack、关闭重绘无 RPC、旧 socket 关闭不清新 waiting、解析坏帧、send 异常清理、旧连接事件无副作用。与 E01–E08 联动；生产入口实际 import 并运行新函数。不得用新的错误捕获把协议问题静默吞掉。

## 5. W2-B2：设置草稿与提交事务

目标：`dialogs.js:settingsDialog`，`providerEditor` 暂保留 DOM；拆出 `settings_state.js` 和 `tests/js/settings_state.test.mjs`。先列完整 save payload 字段及服务端 `web/ops/settings.py`/ `app/settings.py` 消费规则（特别是省略 vs null/空字符串的差异）；基线兼容，不在前端擅自简化完整写入协议。

### 5.1 生命周期

1. 打开时绑定 dialogId、sessionId、连接代次，GET 返回仍匹配才建窗。当前设置总体是 Hub 的真实配置，目标 session 用于特定会话/工作区副作用；不要把全局设置错分成每会话独立持久库。
2. 从服务端快照生成独立 draft；baseline 为实际可提交领域字段的规范形态。不要直接对服务端 response 整体做 stringify 充当脏态；去掉 UI 辅助字段、只读字段和无关顺序差。数组保留语义顺序（provider 等），不盲目排序 JSON。输入编辑只改变 draft。
3. 沿用 `providerForms/wsFormPayload` 语义：非 default 且非 config 管理源才发送；config 锁定项不可写；webSearch 未变/锁定按现有省略规则；bindHosts 等多行字段转换一致；secret 空白表示保持现有值（以当前后端契约核实），任何清除需明确动作，不读回真实密钥。
4. 使用单个 save barrier（同一 Hub/浏览器内全局保存单飞，单实例对话框或协调器，非每个按钮一把锁）；生成不可变提交快照，以显式 `api.call("settings.save", { ...payload, session: capturedSession })` 替代提交时 callHere。按钮、Ctrl+S、保存重启共享；提交中禁重复、禁关闭/新建冲突对话框，或保留草稿并明确展示等待，不假装取消已经发出的写入。
5. ack 确认后只更新该次 baseline，关闭仍属同一 dialog 代次的界面；若支持提交中继续编辑，提交期间的新变化仍保持 dirty，不能被确认旧快照洗掉。必要时再 GET 权威值（后端返回主要为 keys，而非完整 settings），核对 normalized 值。失败保留 draft；结果未知先重读，区分一致/冲突/无法确认，禁止自动重发。重启仅在保存确认成功后执行；若用户发起重启，需要明确确认及运行会话提示。
6. 多标签页/TUI/其他客户端同时保存：前端单飞不等于跨客户端 CAS。A/B 实测若发现旧完整设置覆盖新值，先记录限制；如做 CAS，必须单独小 PR 在服务端同一写锁下比较 settings revision，再保存并返回冲突，旧客户端兼容策略明确，不允许只用 GET 后比较冒充原子检查。验证同一 Hub 内和跨进程边界，未知边界不声称全覆盖。

### 5.2 单测和验收

初始不脏/编辑恢复不脏、保存前 payload 与现有字段一致、空与 null/false/0 区分、只读 config 源不提交、密钥不落日志/localStorage、无意义 UI 字段不脏、取消无写、双保存/重启抢占一次、目标会话绑定、提交快照不被后续编辑修改、失败保留草稿、unknown 先读、晚返回不关闭新窗、后端校验拒绝真实零写入。E10/E11 和既有 settings/network/provider 测试全绿。不要先拆掉 providerEditor 全部 500 行；纯化可验证的 serializer 即停止。

## 6. W2-B3：审计查询及纯显示模型

目标 `audit.js:createAuditPanel`、`_dedupJsonFetch`、`extractRadarRaw/packFixedRadarAxes/buildRadarCohort/behMetrics/fmtMs/fmtPct/fmtCohortVal`，使用 `audit_state.js` + `tests/js/audit_state.test.mjs`。首先固定真实审计输出 fixture（空、单会话、跨会话、缺字段、零费用/次数、部分覆盖、严格脱敏、非有限到达样本），以 `app/audit` 与 audit 路由生成，不编造同一指标的新口径。

查询身份：`(panelInstance, requestSeq, pillar, scope, resolvedSessionId, redact, archetype, compareParams)`。每次刷新前捕获不可变描述，不在 await 后重读中途改变的 st；在写入 st.singleData/multiData 等、knownArchetypes、错误/loading、draw 前一并检查身份。仅当前视图可以消费结果；panel 切换/卸载、严格脱敏、drilldown/exit 均使旧请求失效。不跨 session、档位或筛选复用结果。旧数据若无同完整查询身份，则清空/显示加载（严格档位不展示标准缓存）。

`_dedupJsonFetch` 维持同 URL 单飞，显式消费 cleanup promise，失败也删除同一在途项，不产生未处理 rejection；如取消共享请求会影响别订阅者，先采用纯代次过滤，不为了优化上复杂 AbortController 引用计数。请求结果与 compare/审核提交控制分别有明确所有者。

提取 formatter/view model：展示有效 0 为 "0"/"0%"，null/undefined/缺失/NaN/Infinity 不伪装为 0，格式依据字段契约（不能机械把 null 一律 0）；覆盖率缺失时用 unknown/缺测，不把它写成通过。只读保留后端单位、顺序、分母、舍入规则；雷达等本地展示归一化允许但保留原始量与标签，不重算业务聚合。避免复制后端 audit 数据层。纯函数不得修改输入。

验收：同一查询单飞、不同档位不共享、A/B 逆序与 A→B→A、旧错不覆盖新成功、空 session、失效 compare、失败后可重试、0/false/null/缺省的矩阵、稳定排序、历史旧模式兼容；E09。针对同一 fixture 比较重构前后的展示输出，已证实错误修复允许差异并记录（不以截图像素完全一致作为唯一准则）。

## 7. W2-B4：分支拓扑、选择投影与轮询归属

目标 `subagents.js:normalizeRow/normalizeRecentTools/findFocusRow/consumePendingFocus/syncSession/pollTrace/renderTopo/showSubagents`、`app.js:global.subagents`。新增 `subagents_state.js`，纯函数优先提取 row normalizer、ID/label 定位规则、拓扑 parent/reviewer/dependency 关系计算、选择保持策略。DOM 绘线、滚动、ResizeObserver、timer、store 模式选择留原 controller。保留 tree/dsh/worktrees 多视图及现有交互。

- controller session + epoch；app 分派传显式 session，而不是 showSubagents 在异步路径再猜 state.meta。旧 session/旧 generation 的轮询不得更新新行、selected、elapsed、details；同 id 在不同会话不串。
- 保留后端 status/phase/工作树状态，映射 unknown；不能仅因 "running" 消失推断 delivered；pending_settlement、stale、review/reviewer 明确显示后端事实。空、孤儿、循环或缺 parent 的图不会递归爆栈/无限绘制；标记未知关系，不擅自修改分支依赖。
- clock 函数接收 now；elapsed 使用服务器值及本地单调时钟，完成/停止后冻结，不假装仍在跑。选中保持 ID；同 label 多行沿用优先 running 再首个，若目标不存在允许待定位，切换 session 清除不匹配目标。
- syncSession / mode change / controller dispose 清 trace runner、modal polling、elapsed timer、topo observer，迟到结果只丢弃。检查 `session_tree.js` 现有树行为，不另造一棵业务树。将 worktree/pending 映射作为显示层，不触碰交付 gate。

验收：缺字段/旧字段、0/null、未知 status、重复 label、孤儿/环、两会话合成同 ID、选中丢失、A→B→A 迟到 trace、关闭/模式切换零悬挂 timer/observer、既有性能不退化。E12/E13，已有分支及 worktree 后端安全测试保持通过。

## 8. W2-C：协议类型与运行时边界

现有 `tests/test_web_contract.py` 检查 literal op 与后端注册、生成 d.ts 同步；`api.js` 已注释通用请求/返回类型。先保留所有检查。禁止手改生成文件。逐个新增纯模块使用 `// @ts-check` 与 JSDoc，类型从 `import('./protocol.d.ts')` 引用；真正缺失的字段先在 `web/protocol.py` 定义，再 `uv run python scripts/gen_web_protocol_dts.py` 生成。响应仍为 unknown 时在入口做最小 runtime guard（对象、type、id、字段允许缺省），后置纯函数接收经窄化数据；未知合法扩展事件不应被全局拒绝。静态校验不替代 server 鉴权。

开发期工具可以增加精确锁定版本的 TypeScript 编译器 dev-only `package.json/package-lock.json`（只含类型检查；不引入 bundler、运行时依赖或 npm 生产安装）。CI `npm ci --ignore-scripts` + `npm run check:web`，版本在实施时核对 Node 22 的可用版本后锁定；不使用联网的未锁 `npx tsc`。新增 `tsconfig.web.json` 配置 allowJs/checkJs/noEmit/strict/ES2022 + DOM/DOM.Iterable，include 显式列出纯模块、api.js 和 protocol.d.ts，逐批扩展。若 api.js 的既有 util.js 导入带来大量非本专项传递诊断，先把连接纯边界拆小并移除无关 DOM 依赖，通过窄 scope 检查后再接 Api；禁止全仓关闭 strict、`@ts-nocheck`、批量 any/ignore 掩盖问题。

建议命令（完成 C 才要求存在）：

```bash
npm ci --ignore-scripts
npm run check:web  # 对应 tsc -p tsconfig.web.json --noEmit
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
```

增加正/反类型样本：合法 approve/ask payload 可过；非法显式字段、缺关键标识、unknown 未窄化失败；`@ts-expect-error` 仅用于专门负向测试并验证它未失效。对运行时 malformed、未知扩展、null/zero、缺失、过期帧另做 node 单测。设置响应和审计 HTTP JSON 若尚不能完整生成声明，可先明确消费字段的局部 typedef + 真实 schema fixture 对照；不抄造一个与生成器竞争的全量协议。保持 OAuth/cookie/CSP、same-origin 等原安全契约，类型检查不更改 wire。

## 9. W2-D：性能、CSS、体验（证据后置）

### D0 固定基准

用相同 SHA/浏览器/viewport/fake LLM/历史快照比较，冷开和热开分开。固定 Chromium 版本；合成 100/1,000/5,000 可视历史项（文本、工具卡、折叠）；流式固定 100/1,000 chunks；A→B→A 循环 20 次。记录环境、样本规模、首次可交互/末尾可见时间、delta→渲染延迟 p50/p95、>50ms long tasks 数量/总时长、DOM 节点及占用趋势、输入/滚动/焦点保持、缓存命中、监听和 timer 数。用真实 Playwright trace/PerformanceObserver；先预热，至少 5 次独立重复，保存原始数值与散布，不择优。便携性不把绝对毫秒当跨机器硬门槛。

目标建议（实施先定）：同环境主要 p95 不恶化 >10%（重复验证超阈值才阻断），无明显持续 DOM/定时器增长；可针对已实锤热点争取 >=20% 延迟/长任务改善，否则不提交额外重构。CI 强制的是行为与有界资源性质，时间仅同机可比报告，不设脆弱的全局秒数阈值。

`chat.js` 已有末尾同步/历史分片/会话缓存上限；先测其真实效果。若证据支持，优先复用已有缓存和 requestAnimationFrame 合批、避免重复 render/markdown 解析；确保终态 flush 先于最终卡，取消/切换清掉排队旧渲染，anchor/自动滚动不抢用户阅读。暂不引入虚拟列表库、WebWorker，除非实际瓶颈和收益明确。

### D1 CSS 小步移动

先用测试锁住登录、暗亮主题及主要皮肤（默认、P5R 等现有 skin）、桌面/移动视图、内嵌审批和工具卡。不按 "token/layout/components/skins" 字面大搬迁导致 cascade 改序。首批可取连续、内聚的区块证明计算样式不变；保持原 source order、specificity、层叠层、media query、url 相对路径。可用根层连续 CSS 文件由 HTML 按原顺序 link，或保留 `app.css` 作为稳定入口及正确的 import 顺序；登录 HTML 位于 server.py，仍需覆盖。选择方式前先测额外请求及加载闪烁，不能为模块数增加运行时开销。

若采用新 `static/css/` 子目录，`web/ops/sessions.py:handle_hello` 必须把真实 CSS 文件纳入 assetVersion（限定第一方资源，不递归 vendor 大文件）；验证新增/修改独立 CSS 令 hello 资产版本变化。若使用根层文件也需验证版本更新。更新硬编码读取 app.css 的测试（test_web_ui_upgrades、test_web_inline_cards、test_web_0018、test_audit_orthogonal_ia），由顺序实际加载的样式集做断言，勿删掉原覆盖。确认 StaticFiles、资源 CSP、wheel/桌面打包包含新资产。

验收：计算样式关键字段、布局边界、焦点/Tab/Enter/Escape、对话可滚动与输入可达、窄屏 390px 和边界 900px、减少动态效果模式、所有主要板块可达。截取固定 fixture 截图人工审查，不把正常字体抗锯齿差异当 bug。若无实际维护收益或会造成可见回归，保留原 CSS，比虚假的“模块化”更好。

## 10. 每个 PR 的门禁、证据和交付

在干净独立分支工作（先 fetch 后确认基线，保留用户改动；不得 reset --hard、强推或跨任务覆盖）。命令可直接复制；按仓内实际命令及 CI 支持环境运行：

```bash
git status -sb
git rev-parse HEAD
uv sync --locked --dev --extra cpp --extra web --extra langs
uv run ruff check .
uv run pyright
uv run python scripts/gen_web_protocol_dts.py --check
for f in src/xsgent/web/static/js/*.js; do node --check "$f" || exit 1; done
node --test tests/js/*.test.mjs
uv run pytest -q tests/test_web_contract.py tests/test_web_inline_cards.py tests/test_web_chat_controls.py tests/test_web_reliability.py tests/test_web_ui_upgrades.py
XSGENT_E2E_REQUIRE=1 uv run --with playwright==1.52.0 pytest -q tests/test_web_e2e_playwright.py
uv run pytest -n auto --dist worksteal -q
git diff --check
```

C 以后追加本手册 §8 类型门禁。D 涉及静态资源时追加 `uv build --wheel`，检查 wheel 内含所有引用的 CSS/JS，在临时独立 venv 安装 wheel，启动实际 `xsgent web` 并做登录、资源请求及 hello；不让源码 checkout 遮蔽已装 wheel。保留官方 CI 五任务（lint-and-type/eval-smoke/pytest/pytest-windows/web-e2e）；原生严格 bwrap 与 Windows 定向不降级。环境不支持 socket 或浏览器的本地失败记录并交给支持环境验证，不能借机改产品代码/屏蔽老测试；CI 必要场景必须执行且全绿。CI 新增 trace/截图仅在失败归档合成数据。

每项提交格式建议 `test(web): ...`、`fix(web): ...`、`refactor(web): ...`；测试与对应修复一起合入，避免相互依赖却无法独立回退的提交。提交说明必须附：

- 基线与新完整 SHA；切片 ID 和受影响入口；复现步骤、原始失败、修复后证据；
- 状态所有权变化（原 → 新），删除的旧写点/兼容边界，未迁移及原因；
- 纯函数/真实生产路径、Node/Python/Playwright 场景列表及结果、CI URL；
- 如涉及 wire、持久化、权限、密钥、用户可见行为，逐条列兼容风险与回退；
- 性能变化附同机原始数据及统计；没有测量就不要承诺加速；
- `docs/current-status.md` 及 0038 主 PLAN 更新已完成/待做；本专项手册同步勾销具体项，不能在实施前写已完成。

回退：普通 `git revert` 对应独立提交及其后续依赖（先后顺序核对），保留既有协议和存储兼容；禁止为恢复 UI 回退 Core 的权限/交付门禁。若 P0 验收失败、出现错会话动作、审批经过不明、密钥回填、脱敏档位串数据、状态双写或必跑浏览器 skip，暂停下一切片并修复；不以“重构整体漂亮”作为豁免。

## 11. 结束条件与刻意不做

- [ ] A：E01–E13 的关键断言在真实 Chromium 支持环境执行，生产路径真实可证；没有新错误/跳过掩盖。
- [ ] B1：连接代次与 pending UI 可解释，重复/未知响应不自动重放、不错误授权。
- [ ] B2：设置保存单飞、取消/失败/晚到均有明确语义，目标绑定及秘密字段安全；跨客户端 CAS 如未做明确保留残余风险。
- [ ] B3：审计请求/脱敏归属唯一、显示口径一致、过期异常不覆盖当前结果。
- [ ] B4：分支事实来自后端，投影/选中/轮询生命周期可测试，不新增引擎。
- [ ] C：真实新模块及 Api 选定边界通过严格局部 checkJs；生成声明、Node、Python、浏览器全绿。
- [ ] D：完成可重现性能基准；仅落地经证据支持的优化与 CSS 整理；静态资源打包可用。没有收益的改动可以正式取消并说明。
- [ ] 官方 5/5 CI、提交 SHA、变更/残余风险在状态文档落地。

本阶段不重写前端、不做全站主题换代、不追求把 app.js 或其它所有文件压到某个行数、不重复 Core 状态机、不从 Web 重算后端 audit、不开辟新协议或产品特性、不以 fake E2E 作为真实模型收益证据。真实模型 E1/E2 另行批准预算和模型，按 0038 的配对协议执行；macOS/Windows 全维度 strict 独立专项不混入。**当确定性状态和行为有了足够的测试保障，停止继续拆文件。**


## 附录 A. 本地候选落地证据（2026-12-29）

六份补丁已按 A → B1 → B2 → B3 → B4 → C 集成并补修。设计文件编号改为 0040，以通过仓内设计编号唯一性门禁；仍是 0038 W2 的实施细化，而非新的独立产品阶段。

| 场景 | 本地状态 |
|---|---|
| E01 | 真实登录/hello 通过 |
| E02 | 真实流式、只读工具、持久化配对、刷新通过 |
| E03/E04 | 真实 ApprovalService，允许一次才写临时 marker、拒绝零写入，通过 |
| E06 | 流式 barrier 取消、服务器无活跃任务、刷新不复活，通过；审批中取消另待补 |
| E10 | 取消不改 identity、保存实际落盘并绑定 Session、重开验证，通过；复杂并发、未知回执详见单测与剩余 E11 |
| E13 | 1440×900、390×844 两例真实浏览器 smoke 通过；更多主题/窄屏交互待 D |
| E05/E07/E08/E09/E11/E12 | 有纯状态或既有后端/协议测试，尚未完成手册要求的全部真实浏览器流程，不以 fake 或静态源码代替 |

35 项 Node 单测，TypeScript 5.9.3 严格局部检查、协议生成校验；真实 Chromium 8 个用例 + 2 个夹具用例。锁定 npm 开发依赖，运行时和 wheel 不依赖 Node。W2-D 尚无性能基线，不进行 CSS 模块化或移动大型组件。下一轮优先补 E05/E07–E09/E11/E12 的真实浏览器证据，特别是同一 ID 的重复/迟到事件、断线与设置保存未知的正确恢复，而非扩增更多纯模块。

全量本地复测：2823 passed / 16 skipped / 10 failed。9 项为既有 IPC socket、临时目录 Git 祖先污染环境失败；第 10 项 frozen regex helper 并发超时，独立重跑 1 passed。Ruff、Pyright 0 errors、局部 checkJs、Node 35 passed、定向 Web/架构 44 passed；最后真实审批/设置专项 3 passed。正式 CI 尚待推送。


## 附录 B. 对话交互专项（2026-12-29）

独立上传补丁 web-ui-chat-fold-and-permission-popover：对话长内容折叠、输入折叠、审批/建议卡对齐、权限弹层与 slash 补全描述。不是 0041 预设包落地，不意味着 W2-D 系统性能达标。审查发现原弹层在确认后读取可变 session、部分权限命令可能排队延迟生效、forget 无 all 参数、未知权限被默认映射成工作区写入、移动 dock 后新 transcript 插入位置错误。改用受协议声明的 permission.update：只对当前客户端已查看的指定会话操作，预期 preset/label/strict/network 审核不符则失败；复用真实权限机制/规则撤销，不走输入队列，不改变已有 slash/快捷键，互斥约束仍由后端执行。UI 关闭严格隔离、网络放行和完全访问显式确认；结果基于服务端事实而非前端猜测，未知/未验证能力不称为禁网。

折叠阈值为估算视觉行数，标签明确为约数，不是精确跨字体布局测量；输入原文与消息原文不截断，焦点进入折叠内容时自动展开。真实 Chromium 10 个用例（含原 8 个）与 2 个 fixture 测试通过；新增场景检查权限状态正交切换、真实规则撤销、迟到确认不会改变另一会话，以及长草稿/消息展开收起。服务端定向验证请求冲突、跨会话误操作、运行中即时生效而非排队。无全新前端依赖，不触碰 0039 Deferred 与 0041 待实施状态。

本地全量 2826 passed / 16 skipped / 10 failed：9 项已知 IPC/Git 祖先环境失败，另后台超时测试独立重测 1 passed；运行中权限写专项 1 passed，权限/协议/网络语义 31 passed。
