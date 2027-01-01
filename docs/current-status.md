# 当前版本与实施状态

> 复核日期：2027-01-01（UTC+8）。已发布稳定基准 [v0.30.0](https://github.com/MGter/xStreamGent/releases/tag/v0.30.0)（12667ff，[CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52717962359)）。当前代码版本 v0.43.4（未发布）：移动端消息与输入区分离、统计状态折叠及实时浮层；真实评测同模型锁定、运行时隔离、预算失败与策略合规门禁；移动端紧凑输入区、权限状态与触控契约；日志与系统排障专项十题、独立 Web 题库；C++ E1 评测 bootstrap 隔离、严格独立测试回执、证据归因；继承 C++ 工程专项十题与独立 Web 题库选择；继承 E1 题目契约、独立验收观测与预算等待剖析；继承 评测定价、脱敏导出与安全删除；继承评测界面与中断状态完善；继承受管 wheel 评测 Session 适配；传输观测、Trace 流式聚合与 PR-3c 首批收敛；Web 等宽侧栏；Web A08 操作语义恢复；性能维护与取消结算；Slice 1 首批安全集成，缓存写入计价、前缀候选归因、脱敏 Trace 与只读诊断；继承 v0.36.1 可信预算预留原语及失败保护；继承 v0.36.0 的Node 预览退役、M0 物理地址修复与 Core PR-0～3b 的首批收敛；继承 0047-RC 本机 OS 用户级统一短码、增量脱敏、48 项严格分享 canary、Web UI 首轮契约整改、CLI/Web 共用三渠道更新中心、分阶段导出、后台重连与持久档案，非正式 Release；实际发布与稳定升级兼容性另行核验。本页为当前行为与边界索引，历史设计保留独立证据。

## 最新验证基准

### v0.43.4（移动端布局与会话统计收口，未发行）

- ≤768px 或粗指针设备统一使用紧凑输入区：消息独立滚动，输入区保留安全区，回到底部按钮靠右；Markdown 表格横向滚动。桌面与等宽侧栏语义保持不变。
- 紧凑输入区将原状态条折叠为单个胶囊；锚定非模态浮层投影当前会话的上下文、累积用量、输出速率、缓存命中与主动运行时间，随实际状态刷新，未知仍显示未知，不新增模型请求。
- 复用上下文设置与统计面板；触控目标 ≥44px、Escape 焦点返回、点击外部/旋屏/会话切换关闭，适应窄屏及 reduced-motion，保持权限文字和运行控制。
- 验证：本地真实 Chromium 7 项（含十种视口、七套皮肤×桌面/窄屏、实时状态更新与上下文设置旋屏关闭）；118 项 JS 单测、16 项源码/分层/架构守卫及 Ruff、类型、Web 协议、锁检查通过；原生 CI 另行核验；不涉及付费评测或正式 Release。

### v0.43.3（真实试点基础设施整改，未发行）

- v0.43.2 三套真实试点 36 次：单 Agent 代码题 12/12；13 次实际派发子代理全部预算准入失败，6 次单 Agent 排障题因目录结构变化失败。5 次排障通过未实际派发子代理，不能作为多代理收益证据。
- 回环假模型复现未定价子模型的首轮拒绝，以及只读会话的 IPC 空目录和分支 handoff 残留。评测进程锁定实际模型，运行时 IPC、handoff、任务租约移至隔离 HOME；不放宽目录/文件判题，不改变生产默认模型或落盘位置。
- 预算遥测区分发送前定价拒绝和可能已发送的未知结算；前者保留已知收费事实，后者费用/用量覆盖不冒充完整。真实非合规配对不得判定胜出。
- 本地严格预检 46/46，评测/预算/分层等专项 61/61，通过真实 CLI 回环两种策略（合成回答、零外部模型调用）。
- wheel 的校验产物 SHA-256 与源码 Git SHA 是不同身份，保留真实身份，不伪造 Git SHA。旧试点不续跑，须先免费验证，再重新授权真实试点。见 [联合审计及整改](research/audit-cases/1231-v0432-pilot-infrastructure-PLAN.md)。

### v0.43.2（移动端输入区紧凑化，未发行）

- 窄屏与粗指针采用统一媒体条件：常用操作尽量单行，空间不足自然换行；运行中暂存、插入、冰冻和停止不隐藏。
- 模型/思考强度/权限的设置组可展开，折叠时始终展示实际读写权限和网络状态文字。展开进入设置组，Escape 回到入口；切换会话与成功提交收起，失败保留原稿。
- 统计入口以及操作按钮保持 44px 触控热区；输入框随文字自适应，长稿限制高度后可滚动，触控 Enter 仍为换行。
- 保持桌面配置、两侧栏宽度与复位规则；使用现有皮肤 token，不新增运行模式或模型请求。
- 本地 Chromium 回归 23 项及 2 项 UI 契约（十种视口、七套皮肤×桌面/窄屏截图、320px 运行中长稿及真实点击命中）分轮通过；最终输入区修订后十视口再次通过。JS 118 项、Pyright、Ruff、Web 类型、协议及锁检查通过，未调用付费模型。

### v0.43.1（CTest 4.5 回执兼容，未发行，[CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52926417494)）

- Ubuntu 26.04 runner 使用 CMake/CTest 4.5.1；已用同版本在本地复现 v0.43.0 的回执缺失。成功汇总为 `100% tests passed out of N`，不同于 3.x 的 `100% tests passed, 0 tests failed out of N`。
- 兼容两代格式，仍要求非零测试数与真实逐项执行记录，拒绝空集、仅列举、全禁用及伪造展示结果。测试证据仍须绑定同一工作树版本。
- 本地验证使用 3.31.10 与 4.5.1 两套真实 C++ 工具链；原生 CI 5/5 通过。未发起付费评测。

### v0.43.0（日志与系统排障专项，未发行）

- 增加独立的 10 个合成只读诊断题，全部内置任务增至 46；旧 E1 和 C++ 任务不变。
- Web 评测可独立选择「日志与系统排障」；用单 Agent / 只读子代理做配对，而非要求代码题独立测试回执的策略。
- 仅使用合成素材，拒绝错误根因、跨样本/虚构证据、重复 JSON 键与工作区改动；没有复制私人日志。
- 修正 v0.42.1 Linux CI 暴露的 CTest 回执缺失：从真实进程输出而非折叠展示结果采集测试执行事实；保持版本一致性门禁，补折叠回归。
- 本地严格预检 46/46、新专项模拟 60/60、评测/架构专项 105 项及回执/分层专项 27 项、JS 118 项通过；[v0.43.0 原生 CI](https://github.com/MGter/xStreamGent/actions/runs/52921832446) 4/5；仅 Linux CTest 4.5.1 汇总兼容失败，v0.43.1 已本地复现并修复。未运行真实付费模型。

### v0.42.1（C++ 真实试点整改，未发行）

- 真实 v0.42.0 C++ 试点 12 次中 8 次被 AGENTS.md 文件白名单冲突阻断，6 次多分支独立验收无有效回执；结果保留，不继承旧指纹续跑。见 [联合审计与整改](research/audit-cases/1231-cpp-e1-pilot-remediation-PLAN.md)。
- 受控评测仅禁用自动初始化，已有项目指令和严格任务判题保持。仅 swarm_verified 强制实际独立测试回执，并在验收结算时复核版本。CTest 空测试集、查询、缺实际测试汇总均不可冒充通过；普通生产 verifier 保持原默认策略。
- 明确区分任务判题、进程结算、策略合规与证据覆盖；缺回执不等同未执行测试。保留串行预算准入；角色档位、返工限制对照及真实 12 次复测尚未执行，需用户确认费用。
- 免费验证：36/36 严格预检、288/288 四策略模拟结算、实际 C++ 编译及 CTest 回执专项 19/19、Ruff 与改动范围 Pyright 通过；相关回归 197 通过，3 项在云执行器的合成 .git 根标记下失败（未将环境失败算通过），[v0.42.1 原生 CI](https://github.com/MGter/xStreamGent/actions/runs/52915404431) 4/5：Linux CTest 回执专项 1 项失败，v0.43.0 修正后待 CI 复验。

### v0.42.0（C++ 工程评测题库，未发行）

- 新增 10 个原创 C++17 工程合成题：编译链接、资源所有权、环形缓冲、二进制帧、编码换行、并发关闭、媒体时间戳、路径、多文件审计聚合与版本缓存。全部内置题增至 36 个，新增题均通过严格预检；不引入第三方代码及付费调用。
- Web 支持单独选择 C++ 专项或原 E1，两组均固定十题，12 次试点、60 次完整配对；题库身份随账本、历史和导出持久化，原 E1 题组不变。详细任务契约和公开外部基准链接见 [评测手册](../evals/README.md)。
- 真实 C++ / E1 模型评测均需独立确认；公开仓库基准适配与 Windows 原生工具链验证仍待做。
- 本地 82 项评测专项、116 项 JS、全量 Pyright、Ruff、Web 类型/协议及锁文件检查通过。36/36 严格预检、C++ 四策略模拟 80/80、全题库模拟 288/288 结算；新受管安装版 36/36、E1 模拟 60/60、C++ 模拟 60/60、C++ 回环模型 12/12（身份、计量、暂停恢复、脱敏导出通过），外部模型消耗为零。[v0.42.0 CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52907300145)。

### v0.41.1（分支状态所有权回归修复，未发行，[CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52906031869)）

- 将分支模型解析后的 snapshot 写入收回 BranchEngine，以当前有效 run 为准，拒绝过期及已结算回调；保留显式模型与既有 trace 语义。所有权守卫及 E1/verifier 专项 20/20 通过。
- v0.41.0 GitHub CI 4/5：Linux 全量 3627 通过、25 跳过，仅模型字段直接写入守卫失败（其余四项通过）。本次修复后本地全量 3617 通过、26 跳过、10 项环境相关失败（IPC 权限、临时目录及仓库发现）；不将环境失败算成通过，原生 GitHub CI 最终 5/5 通过。
- 免费严格预检 26/26，四种策略各两次共 208/208 模拟结算，Web 类型及全量 Pyright 检查通过；模拟计价不代表真实费用，未发起付费模型请求。 v0.41.1 新受管安装包再次完成 26/26 免费预检、60/60 模拟、12/12 回环模型结算与暂停恢复。

### v0.41.0（E1 试点整改，未发行）

- 归档脱敏联合审计；明确 quota 非正成本异常语义、独立边界判题与失败聚合；任务集及策略/观测版本指纹变化，旧报告不可拼接续跑。
- 分支目标策略使用实际支持的 `branch_spawn(verify=true)` 自动 verifier。共享工作区中，独立测试回执由运行时识别的实际测试执行、同 verifier run、前后工作树版本及最终版本绑定，并要求所有 worker 的有效验收及主线检索；不把普通分支、自然语言或仅声明当作合规。独立 worktree 的同 checkout 真验收证据仍待接线，保守不认证。
- 保持生产 serial_admission；受管评测通过已有会话遥测实际落盘预算准入等待、逻辑 stream 和已观察用量，按执行单元汇总。逻辑边界不是物理 HTTP TTFT；已观察区间并集与累计跨度不是因果关键路径，后者保持未知。工具/join/全部物理跨度归因仍待验收。
- Web JSON 导出新增窄化证据包（匿名拓扑、覆盖率、合规子集、真实/未知量纲），走原严格脱敏。合成样本不计真实费用。真实 E1-R 未运行，不解除预算串行护栏、不自动开启真实模型并发。
- 本地 180 项 Python 专项、116 项 JS、全量 Pyright、Ruff、协议与锁文件检查通过；新受管安装产物完成 26/26 免费预检、60/60 模拟配对及导出删除、12/12 回环合成模型真实模式尝试（费用与用量覆盖、暂停恢复及实际脱敏拓扑均通过）。没有调用外部付费模型。

### v0.40.0（评测定价、结果导出与删除，未发行，[CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52894039760)）

- 模型定价复用本机 Magpie USD 快照，显式配置优先；评测准入检查确认费率，冻结到独立评测 HOME，核算与预算使用同一费率；变化停止新派发。
- 可导出已停止评测的脱敏 JSON，含版本、日期、配对结果、已知费用/用量覆盖和必要实验身份，不包含原始模型响应、工具输出、凭据或 provider 配置。合成费用不冒充实测。
- 删除需明确确认；运行中及未经核对的真实中断不能删除。原子移出历史命名空间，保留空操作 ID 墓碑，重启/读取后清理残留文件，避免迟到重复请求恢复已删除记录。
- 本地 68 项 Python 专项、116 项 JS、Web 类型与 Ruff、协议/锁检查通过；实际 Chromium 验证下载与删除确认/取消，1440/390/320px 布局。实际受管安装包使用本机合成 Magpie 快照完成 26/26 免费预检、60/60 模拟配对及导出删除，回环假模型 12/12 真实模式试点含预算结算与暂停/续跑，无外部模型费用。真实付费 E1 仍须用户独立授权。

### v0.39.2（评测界面与中断状态完善，未发行，[CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52891320725)）

- 区分免费与真实评测、试点/完整预算，展示预算校验原因、当前尝试、阶段进度与终态。保留安装产物身份、不可用原因及右栏普通会话作用域。
- 未结算尝试的异常明确标为中断待核对；未知与部分计量不冒充完整账单，待核对真实评测禁止新建真实任务。
- 本地 25 项 Python 专项、115 项 JS 单测、Web 类型检查、全量 Pyright（0 错误）、Ruff、协议生成与锁文件检查通过；真实 Chromium 验证预算错误、确认取消、免费 60 次、刷新恢复和 1440/390/320px 布局。
- 未新增远程调度或真实模型调用；仍需用户独立授权付费试点。

### v0.39.1（受管 wheel 评测适配，未发行，[CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52888308977)）

- wheel/源代码发行工件仅收入 Git 已跟踪的 26 道合成题及评测执行器、冻结 SHA-256 清单；
  不打包未跟踪草稿、运行结果或真实审计。受管安装的现有 Web 入口直接运行，无需 Git checkout。
- 校验实际安装文件与 RECORD 摘要、版本和冻结题库清单；真实评测冻结独立安装产物 SHA-256，
  真实子进程会话元数据必须与之匹配，不能把内容摘要伪装为 Git SHA。
  源码与 wheel 不混作相同实验；RECORD 校验不替代既有签名发布或完整主机隔离。
- 修复 CLI 回合 hook 漏传 max_budget_usd / max_turns_override，实际受管真实模式仍保留费用门禁。
- 安装依赖 Git/CMake/C++ 等实际任务所需程序，缺失显式停。冻结桌面 EXE 暂不声明支持。
- 本地真实受管安装器新装 0.39.1：26/26 严格预检、60/60 合成配对、真实模式
  回环合成 API 完成 12/12 试点（含结算暂停/恢复、实际子进程身份与费用用量核对），
  均未产生外部模型费用；wheel 与 sdist 构建验证未跟踪夹具未被收入。
  208 项专项通过、1 跳过；JS 113/113、Ruff、全量 Pyright、协议及锁检查通过。
  原生 CI 5/5 已通过，含安装包回环评测；正式签名发布和真实付费模型效果仍待独立验收。

### v0.39.0（Web 评测 Session，未发行，[CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52886251210)）

- Project/会话树下方新增「评测」，中央工作标签与普通会话分离；不改变侧栏宽度/重开语义。
- 复用已有 E1 评测器：全部内置题目严格预检、合成 60 次配对、真实 12 次试点后重新授权续跑。
  真实费用/Token 门禁、Coding Plan 消耗警示、未知费用不可显示为 0；真实模型尚未运行。
- 执行进程归属 Web 生命周期，单评测写者、父进程生命管道、持久账本、尝试结算边界暂停、
  断线重读、未知结果禁止自动重跑，源码同步互斥。无独立常驻后台调度。
- 首版只支持可验证源码 checkout；已安装 wheel/桌面打包不含评测器，显示不可用原因。
  v0.39.1 已补 wheel 适配，历史边界不再代表当前状态。判题子进程清理凭据和 HOME，不声称完整沙箱。
- v0.38.0 免费预检：补齐 CMake 后 26/26 题目、E1 10/10，模拟 12+48 与不中断逐条一致，
  104 项专项通过；不代表真实模型优劣。
- v0.39.0 本地验证：Python 3590 passed / 15 skipped（9 项既知云环境限制显式 deselect），
  JS 113/113、Web 类型检查及协议生成通过；真实 Chromium 验证 Project 下方同级入口、
  费用确认取消、免费 60 次、刷新恢复与 390×844 窄屏及原有布局。原生 CI 5/5 已通过。


### v0.38.0（下一阶段五补丁审定，原生 CI 5/5，未发行）

基于已验收 master ed2e64c 移植原始 da7e197 的五项补丁；不覆盖后续 UI 和性能修复。重点是安全优先的观测、不是新增调度器。

| 项 | 当前真实状态 | 仍待闭环 |
|---|---|---|
| 1B 物理请求观察 | SDK 请求/响应钩子和协议 adapter transport 开始/响应钩子；独立 `llm/physical_attempt`（不把守卫层 `llm/attempt` 当收费单元）；末次真实响应 usage，缺失、未确认传输、重试未知、冲突回放、缺价格等不计 0；calls 离线视图单列逻辑计价/物理估价及覆盖率。预算路径对未确认额外重试停止后续调用 | 发送前/完成后持久 WAL、断电未知、所有旁路模型与部分 usage、账本全生命周期、真实平台发票核对；未启用并发或新预算授权 |
| 1C 本地前缀观察 | 在 SDK HTTP 请求钩子和协议 transport 发包对象上解析最终已序列化 JSON，响应确认后保留进程随机密钥 HMAC；兼容域含实际 URL、请求认证/版本头摘要、provider/model 与隐私代；不保存原文、密钥或无密钥摘要；超过 4 MiB 的出站 JSON 仅跳过诊断，不限制发包，未知/截断/换域分开 | 实际请求 JSON 结构不是发送字节前缀或供应商 tokenizer 证明；供应商 cache TTL、跨进程复用及命中仍待实测；不将其当 provider cache hit |
| 1A Trace | 按单会话投影到私有可关闭临时流，增量分块写入已脱敏暂存 ZIP；完整所有权覆盖取消及失败；结构验证只支持本自产出的 M/X/i | 单会话投影及 dry-run 仍占内存；不宣称 O(1) 端到端；真实 Perfetto 导入、超大单会话硬分片/事务另验 |
| C1/C2 | 已有分页留底补充明确写入失败提示与本地 handle；复用原编号读取预算；no_rolling_fold 和 min_chars_gated 仅保留独立实验接口，不在生产配置接线 | 真正 Epoch 版本 CAS/唯一提交及 rollback；按需分页、阈值收益真实 E1-B 后再决策；原伪原子提交辅助未合并 |
| PR-3c 首批 | 将分支预算/限额、部分结果、会话恢复探针、子会话解析及说明组装迁出 loop；保持原调用边界与 direct 不激活引擎 | 不宣称状态所有权迁移全部结束，需完整断点/并发/真实任务验证 |

本地验证：广泛回归 3578 passed / 18 skipped（另排除 9 个历史云环境限制用例，4 个既有 collection warnings）；最终请求/计价/隐私/协议专项 281 passed，SDK 与 Anthropic 本地 MockTransport（含实际重试）账本专项 6/6；Trace 与取消/诊断专项、真实 Chromium 导出 1/1、JS 111/111、改动范围 Pyright 0 errors、Ruff、协议、Web 类型、uv lock 检查通过。无真实模型费用或新 Release；[原生 CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52876213599) 已核验。

### v0.37.3（Web 等宽侧栏，原生 CI 5/5，未发行）

依据用户反馈将两侧默认及主动关开复位值提升至 340px。修正此前只保证相同偏好值、空间不足时按最后打开侧优先分配导致实际不等宽的问题：相同首选宽度均分可用像素（奇数留给主区），无法同时保证 280px 双侧最低宽度与中央 480px 时自动隐藏一侧。显式拖拽产生的不同首选宽度保留；移动抽屉不重置桌面偏好。CSS 初始尺寸与 JS 一致。本地 Chromium 十视口实际测量（1440/1280/1168：340/340；1100：306/306；1048：280/280；1024/901：仅一侧；900/390/320：抽屉）通过；JS 111/111、Python 专项 18/18，Ruff、Web 类型、协议与 lock 检查通过。[原生 CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52873828821)。

### v0.37.2（Web A08 修订，未发行）

桌面主动关闭再打开侧栏恢复对应默认宽度 300px，清除该侧拖拽缓存；响应式自动压缩/隐藏和移动抽屉不重置桌面偏好。保留最新 master 欢迎页改进及 A01 中央最小 480px 约束。同步更新 UI 契约、A08 审计和浏览器回归。本地 Chromium 六视口专项 1/1、JS 109/109、Python Web/架构守卫 18/18、Ruff、Web 类型、协议与 lock 检查通过；原生 CI 待核验。

### v0.37.1（性能维护，原生 CI 5/5，未发行）

- 基于已通过原生 CI 的 v0.37.0 移植外部六项补丁；保留缓存写入计价、Trace 脱敏和可恢复导出的既有契约。
- JSONL 逐行解析、运行日志按文件关联，审计事件逐条序列化到私有暂存目录并增量计算 SHA-256；文件写入 CRLF 探测分块读取。没有新增 ZIP 整体上限，显式选择的额度仍生效；聚合统计、单会话投影与 Markdown/Trace 仍可能占用内存，不宣称整条链路常量空间。
- `/memory` 读取移出事件循环，`/export` 写入及审计导出沿用已有线程结算原语，取消不得让写者在后台继续越过所有权边界。缓存按最近访问淘汰，热点数据类使用 slots；CLI update 子命令、Markdown 渲染按需导入。隐藏标签页只跳过计时显示刷新，后台业务状态继续接收事件。
- 审核拒绝三项未经证明的改法：原始 DOM 缓存漏掉用户筛选、皮肤与会话失效；额外全局正则缓存会长期保留敏感自定义关键词/路径；SQLite 扩大内存与锁等待没有真实负载证据。合成脚本初版生成的行不符合解析器协议，已修复并强制断言真实命中数量。
- 本地合成 20,000 行结果：逐行计数 20,000、运行日志关联 1,250；对照一次性读取计数的 Python 堆峰值 9.10 MiB，逐行计数 0.02 MiB（单次本地 tracemalloc，非端到端审计 RSS 或真实 LLM 评测）。同解释器交替四次启动顶层 CLI help 中位数 530.2 → 456.1 ms（约 14% 降低，单机合成观测）。真实 E1 不受此离线基准替代。
- 验证：本地广泛回归 3551 passed / 18 skipped（另排除 9 个已证实云环境限制用例）；新增基准命中守卫纳入终版专项 45/45，真实 Chromium 5/5、JS 109/109，Ruff、Pyright 0 errors、协议生成、Web 类型检查和锁文件检查通过。[原生 CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52868957787)；未发布新 Release。

### v0.37.0（Slice 1 首批集成，原生 CI 5/5，未发行）

以 20d6986 为基线集成 0001–0004，修订如下：
- 1B：TokenUsage、Anthropic 写入总量/5m/1h、价格、usage/history、审计、实时统计与用量概览接线；旧 uncached 仍表示未命中输入（包括写入），ordinary_input 用于互斥计价。缺写价、观测不完整或矛盾时不宣称完整费用；预算受控路径 fail-closed。真实物理 attempt 账本尚不完整，未启用并行发送。
- 1C：只观察本地组装与滚动折叠新增/存量；候选前缀变化独立于现有 prefix_changed/RSI 证据，未知不得当成 wire cache miss。实际经过 privacy/protocol 后的有效前缀、兼容域及 provider 真实 cache write 成本仍待证明。
- 1A：CLI `audit bundle --execution-trace` 或 Web 导出勾选，默认关闭；只输出有限 enum、匿名工具/文件/模型 ID、相对时间和数值，独立会话墙钟域，不声称跨域同步。缺失时间不造跨度，active_ms 不当墙钟。逐会话投影，不集中持有原始日志；最终合成 JSON 仍占内存，超大 Trace 流式写、真实 Perfetto 导入及跨进程同步留待验证。
- D1：`xsgent audit inspect context|calls --session ID --format json` 本机离线只读，逻辑请求成本与 attempt 回执分开，不宣称物理 attempt 全部可计价。当前窗口可观测值、累计输入、缓存覆盖率分别显示，未知明确保留。

最终本地验证：3543 passed / 18 skipped（另明确排除 9 个已在历史基线复现的云环境 AF_UNIX/Git 限制用例），4 个既有 collection warnings；本批专项 101 passed、终版兼容/隐私/计价/协议 90 passed，真实 Chromium 导出端到端 1 passed（默认关闭、显式勾选后实际 ZIP 含 Trace），JS 109/109，Ruff、Pyright 0 errors、协议生成、Web 类型检查、uv lock 检查通过。官方 v0.37.0 [原生 CI 5/5](https://github.com/MGter/xStreamGent/actions/runs/52865105072) 已通过；无付费模型调用或新 Release。

### v0.36.1（09 修订，原生 CI 5/5 通过，未发行）

原始 09 的字符数/固定输出预留反例（假模型 $0.001 阈值 → 4 并发消费 $0.0044）已记录。受限修订实现 `SpendBudget.verified_reservation`（必须由可信内部调用方提供已验证全 attempt 上界、唯一 ID、发送前复检、同步幂等结算、未知用量拒绝、未发送取消只释放）和 `BranchEngine.verified_token_reservation`（外部请求独立计量、发送前持久化未知标记、故障重启阻止有预算的自动续跑）。缺上界时保持现有生产串行事后熔断；**未启用真实 LLM 或 router/worker 并发预留**，不宣称美元绝对硬限额。C0 实际计量、可靠上界与同客户端隔离仍是准入门禁。合成预算/分支/恢复/提问专项 131 通过，最终预留与原串行反例 14/14，修改范围 Pyright 零错误；无真实模型费用。[官方 CI 52800832139](https://github.com/MGter/xStreamGent/actions/runs/52800832139) 已核验 ed10d19 五项通过：Linux pytest（含原生 strict 沙箱检查）、Windows pytest、真实 Chromium、eval-smoke、lint-and-type。M0 原生验证完成；签名发行及 E1 真实模型仍待独立确认。

### v0.36.0（本地集成基准 5b78e95，未发行）

基于 master `70c38ea`，依次应用 8 个补丁，补充实际运行时 lazy import、分支恢复快照验证、空 IPC 查询不激活、提问计数的并发/取消所有权、通用物理地址正反例及遗留测试导入修复。正式版本升级为 0.36.0；根目录 Node 独立开发预览及双锁退役，仍保留正式 Web 的 TypeScript 开发检查、JS 单测和浏览器 E2E。loop.py 由基准 6239 行收敛为 5515 行（不是验收 KPI）。

| 项目 | 当前状态（严格区分源码、验证、计划） |
|---|---|
| Node 双主干 | 已退役；Python Web 为唯一服务；原生 CI 仍待证明 |
| M0 物理地址 | 通用英文/中文、带引号 JSON 标签等与技术地址区分已本地修复；v0.35.0 旧 CI 红灯是历史记录，v0.36.0 正式 CI 尚未执行 |
| PR-0 | 首批黄金轨迹/导入隔离完成；全面的性能基准和全范围黄金轨迹尚待补证 |
| PR-1a / PR-1b | grant_requests、callbacks、model_pool、prompt_assembly 已接入 |
| PR-2 | ask_user/worktree 桥接已接入；IPC 分发仍在 loop，保留回执协议 |
| PR-3a | 轻量默认值/懒导出与常规入口 import 隔离已接入 |
| PR-3b | 实际 direct 无分支 engine/router；有恢复资料保守恢复，损坏/未知顶层快照拒绝覆盖；空查询/未知 IPC 不激活；explicit swarm 始终可创建，原生 IPC、跨平台与并发恢复组合仍待验收 |
| PR-3c / PR-4 | 未实施；状态所有权迁移和后续候选分别按 E1 证据裁决 |
| 09 并发预算预留 | 原始补丁未合入；见上方 v0.36.1 修订，仅可信原语完成/真实并发接线冻结；待 C0 可验证上限、attempt 账本与并发隔离 |
| 1A/1B/1C | 未实施；现有 Trace、计价、前缀计划收录极简 context/calls 与 metric_envelope 口径，不另立诊断系统；先核验 M0 |
| E1 真实模型 | 未执行；12 试点+48 续跑需冻结基准、模型/费用授权，fake 不等于真实 |
| 0049–0051 候选 | Auto-Memory、域名代理、MCP/ACP、容器沙箱、完整 Pause/Wake/Micro-Fork 等无新实现，按各自准入条件开放 |
| Web 与分发 | 视觉矩阵、部分竞态/性能基线、原生新版本安装升级/回滚待补；真实语音厂商/远端仍未证明 |
| LICENSE | 作者决定前不擅自新增；目前仍缺 |
| 长期诊断 | 只在 [审定实施计划 §9](designs/event-driven-trace-cache-implementation-PLAN.md#9-长期候选登记表保留思想不列入当前实施任务) 留档，不列本期开发任务 |

本地验证：整仓主体 3511 passed / 18 skipped（另外显式排除 9 项已在旧基线复现的云环境失败；本轮执行期间补强 ask/恢复，最终代码分别重跑覆盖专项，不冒充最终 SHA 原生 CI）；最终核心/分层/隐私/提问 151 passed，补充恢复与提问专项 76 passed，预算拒绝回放 2 passed；JS 108/108、Ruff、协议生成、uv lock --check、npm ci 与 check:web 均通过。Pyright 0 errors / 0 warnings，真实 Chromium 26/26（305.99s）通过；历史 CI 数字不修改。

v0.35.0：在线隐私代理默认关闭、同 OS 用户跨会话/模型稳定短码、独立接收域授权、密钥保护及增量缓存，严格分享 48 个 canary + 1 契约测试通过。新增 IPv4/IPv6 私网设置；存量显式策略兼容。[18ab231 原生 CI 4/5](https://github.com/MGter/xStreamGent/actions/runs/52785346520)：Windows 密钥 ACL/并发初始化、Chromium、静态检查、eval-smoke 通过；Linux 3494 passed / 25 skipped / 1 failed（通用物理地址标签漏识别，v0.36.0 已本地修正但原生 CI 未核验）；真实模型效能仍待验收。见 [0047-RC 实施记录](designs/privacy-rc-v2.2-implementation.md)。

v0.34.0：UI Contract 第一轮实现，按窗口空间分配停靠栏、保留栏宽偏好、移动抽屉焦点隔离与主要按钮44px、通用弹窗命名、设置6类导航、使用概览默认折叠、右栏工具分组、导出档案确认与删除一致化。见 [UI 审计与实施记录](research/audit-cases/1230-web-ui-contract-audit.md)。完整矩阵、报告/任务中心独立迁移与原生平台仍待验收。

v0.33.0：0046-U5 实际补丁集成及安全/竞态修订（CLI 与 Web 统一 RPC、认证和事务；真实启动器锁边界、CLI/Web 联调、断连结算和交互菜单），隔离分支更新专项 98 passed；合并后更新/架构/合成样本共 134 passed、18 strict xfailed（脱敏待修），JS 108/108。原生 CI 与签名发行包的真实跨版本更新仍须验收。当时 0047-RC 仍为设计；v0.35.0 已修复上述 18 项合成脱敏 xfail。

v0.32.1：按 LRO-01–18 补充审查落实 A–D；解封存权威切换及封存分段、工具/更新取消、调度真实结算、IPC 请求回执、评测入场检查点、缓存代际与统计覆盖率、跨线程取消均有合成/目标环境验证记录。未执行 E1 实际付费评测，原生 Windows、macOS、真实远端与新 bootstrap 签名 Release 仍待独立验收。整仓本地 Python 首轮 3402 passed、18 skipped、14 failed；9 项在基线原样复现为环境问题，5 项经定向修订/复验通过；Chromium 24/24、JS 108/108、Pyright 0 errors，未宣称全仓 CI 已绿。详见 [专项实施记录](research/audit-cases/1230-long-running-operation-reliability.md#六v0321-实施记录本地)。

v0.32.0：默认取消全局导出额度，逐会话过滤/脱敏暂存、汇总、流式压缩、档案原子保存；浏览器重连、取消清理、重复下载及手动确认删除通过本地合成与 Chromium 验证。已完成档案可跨服务重启恢复；未提交任务需要重新导出，Linux 可识别并回收死租约，Windows/macOS 原生崩溃恢复尚未验证。参见 [长任务可靠性审查](research/audit-cases/1230-long-running-operation-reliability.md)，首轮两处实测缺陷在 v0.32.1 已修复并转为严格回归。

v0.31.1：联合审计案例 AC-027–045 的已登记待修断言转为普通回归，补充实时 TERM 路径、严格导出、下载并发及统计计量护栏。配置模型与实测主/辅助线路分离；成本身份缺失与会话级观察标签明确区分，未知原因仍保留。仅为本地代码修订，真实模型 E1、各平台原生及正式 Release 仍需独立验收。

v0.28.2：Linux 3196 passed / 25 skipped、Windows 485 passed / 21 skipped、Chromium 22 passed、JS 96 passed，五项 CI 全绿；签名发行序号 2，实际公开 Web 升级 v0.27.1 → v0.28.2 → v0.27.1，合成会话、配置及登录保留。云环境直连 PyPI DNS 失败时安全中止，预热带哈希依赖缓存后成功。

v0.32.1 / [9e8c3fe CI 52758826938](https://github.com/MGter/xStreamGent/actions/runs/52758826938) 已通过 GitHub Actions 五项（Linux pytest、Windows pytest、web-e2e、eval-smoke、lint-and-type）；未发布正式 Release。

[0049（0046-U5）CLI / Web 统一更新 PLAN](designs/0049-cli-web-unified-update-PLAN.md)（源码已接入）：共享 Web RPC、控制面与监督器；严格限定 update 客户端的免写者租约入口，本机 HMAC 鉴权、跨重启观察与终态判定。旧受管 bootstrap 须使用正式签名包刷新并安装带 rpc-v1 能力收据的版本；正式发行和真实跨版本安装/回滚仍待独立验收。

[0048—0051 PLAN](designs/0048-evidence-first-roadmap-PLAN.md) 为下一阶段执行索引，真实模型 E1 优先、记忆/网络/生态适配有准入条件；计划不是已交付功能。

LLM 原生内核演进材料及源码状态：[基础设计与十一条 LLM 特性](designs/event-driven-execution-kernel-PLAN.md) → [loop.py 收敛执行手册](designs/loop-core-consolidation-PLAN.md) → [Trace、缓存预算与事件内核实施手册（审定）](designs/event-driven-trace-cache-implementation-PLAN.md)。M0 已经 ed10d19 原生 CI 验收，PR-0～3b 首批代码已接入；P-TRACE-0/C0（含极简离线 context/calls 与 coverage/quality 契约）首批已接入；物理 attempt 账本、有效 wire 前缀证明及 Trace 大体积分段验证待续，缓存/预算与实际 E1 数据裁决后续切片，未发布新 Release。内核设计 v1.2 新增 P1 独立前后台执行、P2 持久通知与受控唤醒、P3 可信并发准入与交互保留槽（仅设计，E5 待实施；09 受限原语已接入但真实并发未启用），同一 Session 不是永久运行的模型线程。详见基础设计 §8 和实施手册 §6.4，不新增单独框架。

[9e495fd / GitHub Actions 52541278236](https://github.com/MGter/xStreamGent/actions/runs/52541278236) 五项全绿：Linux 3000 passed / 25 skipped（4 collection warnings），Windows 440 passed / 17 skipped，Linux 原生严格 bwrap 1 passed，真实 Chromium 18 passed；Ruff、Pyright（0 errors）、JS 单测、局部 checkJs、协议生成及 eval fake/dry-run 均通过。实际 wheel 安装态验证见 41-E/F 记录。**不代表真实模型评测或 Windows Desktop 实机安装已完成。**

当前增量以 [0042–0044 集成审查](research/0042-0044-integration-review.md) 为入口。已接入跨客户端设置 CAS、分支写者租约/交付版本校验及可证明的启动前恢复、256K 用户窗口上限与可配比例、工具递延与阶段进度、统计白名单和 Web 作用域导出预审下载。仅在证明启动前本地写者已不存在且快照一致时允许恢复；未知/运行中的写者继续阻断交付。设置多文件发生部分写入时保留私有备份并拒绝覆盖，不承诺自动回滚。审计全文不是绝对匿名化；0044 补充已接入 RSI、选择、运行轨迹专用白名单与显式费用估算开关，未归属、缺失或分页边界明确标记。

v0.25.1 仅修复迟到响应浏览器回归用例的 CSP 兼容等待方式，不放宽生产 CSP。v0.25.0 纳入非流式 DeepSeek ASR 和 Web UI 更新；回归修复包括头像草稿保存/取消、权限与语音设置标签、快捷上下文画像 CAS 的局部更新及会话绑定、ASR 明确样本确认和超时不上传。Node 预览默认回环，非回环要求认证，仍非正式 Harness。真实语音厂商尚未验收。

v0.24.2 修复实时统计口径：主链上下文和缓存证据与辅助请求分离，缺失/部分观测不误报缓存稳定；保留总请求与辅助请求统计。同步 npm 依赖锁文件，使现有 Web CI 可安装。

0043–0044 后续收尾见 [补丁集成审查与修复记录](research/0043-0044-closure-review.md)：Web 上下文画像经 CAS 实际保存，同一路由独立配置；建议过期结果失效，自动 effort 仅在已验证 Chat wire 和明确能力下生效；定价快照贯通审计/RSI/导出；私有下载租约只在 Linux 可证明死亡时回收，未知/其他平台残留保留。编排配置仅为候选，实际始终 direct，未连接第二套状态机。真实模型评测仍待授权。

0045 增量：[语音与搜索多来源设计](designs/0045-speech-and-search-sources-PLAN.md) 与 [集成审查](research/0045-integration-review.md)。Web 来源管理和设置 CAS、显式草稿连接测试、搜索真实协议构造/解析复用、固定官方 WSS/拒绝重定向、实时听写草稿保护及资源门禁已接线。本地使用模拟厂商和 Chromium 合成音频验证；识别档位已按官方 delay 字段接线，自动标点未接线；实体设备、真实厂商及真实平台兼容性仍未验收。

下一阶段仍按 [0042 PLAN](designs/0042-stabilization-and-evidence-closure-PLAN.md)、[0043 PLAN](designs/0043-runtime-economics-and-audit-correctness-PLAN.md) 与 [0044 PLAN](designs/0044-scoped-audit-export-and-redaction-PLAN.md) 逐项验收：真实模型 E1（12 次试点 + 48 次续跑，待模型及预算授权）、剩余浏览器竞态、真实跨平台/远端恢复、外观截图和性能基线、角色编排和真实 ROI、审计更完整的证据覆盖与跨客户端验收。历史数据和合成回归不能替代实际模型实测。 [真实审计案例库](research/audit-cases/README.md) 已建立首批合成回归与只读评测候选；E1 固定任务集不变。


## 历史基准（0038 首批，03c4a79）

[GitHub Actions 52449201846](https://github.com/MGter/xStreamGent/actions/runs/52449201846) 五项通过：

| 检查 | 结果 |
|---|---|
| Linux 全量 | 2767 passed / 25 skipped（4 collection warnings） |
| Linux 原生严格 bwrap 独立验收 | **1 passed**（1.74s，非 skip） |
| Windows 原生定向 | 281 passed / 16 skipped |
| 静态检查 | Ruff、Pyright（0 errors）、Web protocol 声明、JS syntax、JS 单测通过 |
| Web 浏览器 E2E | **1 passed**（4.71s，真实 Chromium，非 skip） |
| 评测 | eval dry-run、paired benchmark fake smoke 通过（非真实模型能力评测） |

上述结果对应代码基准，不表示所有 Linux 发行版、Windows 文件系统、macOS、真实 SSH 组合及冻结发行包均已验收。原生 strict 验收覆盖合成工作区/外部文件、只读拒绝、环境金丝雀、宿主本地监听隔离、namespace 与后台子进程结算检查。skip 不是验证成功。

## 0037 PR0B / PR1G 已实施

上述稳定基准已补齐 requested_network / effective_network 展示（命令、系统提示词、Web meta/徽标），并将 Git 内部查询与变更的主要路径收口到净化环境及安全配置构造；签名、异步 diff、文件预览、远端辅助命令的 filter 防护和配置查询失败拒绝有合成回归。详见 [0037 实施补记](designs/0037-next-stage-hardening-and-core-consolidation-PLAN.md#实施补记2026-12-29pr0b--pr1g-首批)。本页表格中的 CI 数值对应 03c4a79，包含后续 PR2 / PR3 和 0038 首批重构。

## 0037 PR2 / PR3 已实施首批

抽出流式事件 reducer、分支提示与限额计算，强类型工厂补齐必需依赖及限额校验；审计上下文/发现/压缩统计改由 accumulator 聚合，8 个审计 HTTP 路由共用原应用鉴权和同源约束，合并队列拆出锁内交付计划与报告组装。保留旧构造器与既有交付事务；本阶段不宣称内核收敛、审计全量拆分或 macOS 原生验收已经完成。具体见 0037 文末实施补记；本批已通过上述官方 CI。

## 0038 下一阶段：证据驱动的双主线

本轮源码复核确认核心旧构造协议与巨型事务仍是维护热点，基准时 Web 有两份 JS 单测及可选 Playwright 冒烟但无强制浏览器门禁，尚无可核验的真实模型对照报告。先冻结 edcd9db 基线、真实 browser 门禁与状态黄金轨迹，再收敛 typed 构造入口和 Web 纯状态流；模型评测在作者明确模型与预算后执行，关键 IPC 异常和安全回归定向修复。不新增编排/DI/前端框架，不以代码行数判定减法。macOS PR1M 与其他平台全维度 strict 暂缓独立专项，已有策略与 fail-closed 保留。LICENSE 待作者选择。详见 [0038 PLAN](designs/0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md)。

## 0038 首批实施增量

已接入 38-0、A1、W1、X1：核心生产工厂直接走 typed 私有初始化，旧签名是单向兼容适配；ChatPane 接入纯状态 reducer，IPC 最小诊断与结构化响应回退，新增强制浏览器 CI job 和 Windows IPC 定向门禁。首批不是 A2/A3 状态事务迁移，也不是 W2 全交互覆盖；真实模型基线仍未执行。见 0038 文末实施记录。上述 CI 03c4a79 已通过，包含稳定 runner 上真实 Chromium E2E。

## 0038 第二批实施增量

A2 提取 RoundTransaction 单次结算及回合内计数，外层在准备、执行和取消时统一记录并关闭审批/请求上下文；A3 的 BranchEngine 工厂直达 typed 初始化，旧构造器仍单向兼容；E1-preflight 增加真实运行预算前置检查、实际被测干净 Git 指纹探测、尝试前/后原子检查点、同账本互斥及断点续跑校验。真实模型尚未执行，付费预算待作者批准。A2 完整状态所有权迁移、A3 生命周期/路由/评审与 W2 仍待实施。官方 CI 表只对应 03c4a79，不冒充本批新增变更的验收。

## 0038 第三批实施增量（A4a/A4b）

生产 Agent 和 BranchEngine 已只保留 4 / 3 个 keyword-only typed 参数（不计 self）；调用方统一使用 from_runtime，删除旧的 kwargs 展开转换器。既有测试通过 tests/_runtime_factories.py 逐步迁移，扁平兼容层仅供测试，不在生产包中。新测试直接使用 typed objects。此项是内部 Python 构造 API 变更，直接导入并调用旧关键字构造方式的外部脚本应迁移，CLI、配置与 Web 协议不因此改变。构造收口并不等同于状态所有权彻底迁移；仍需 A2/A3 余项、W2 与真实模型 E1。

旧 Python 内部调用点的最小迁移示例（已有 `llm`、`registry`、`approval_service`）：

```python
from xsgent.agent.loop import Agent
from xsgent.agent.runtime_config import AgentDependencies, AgentOptions, TurnLimits

agent = Agent.from_runtime(
    deps=AgentDependencies(llm=llm, registry=registry, approval_service=approval_service),
    options=AgentOptions(limits=TurnLimits(max_turns=8)),
)
```

分支装配同理：`BranchEngine.from_runtime(limits=BranchEngineLimits(max_active_branches=4))`，策略与回调分别进入 `BranchReviewPolicy`、`BranchRuntimeBindings`。以上类型来自 `xsgent.agent.runtime_config`。

## 0038 第四批实施增量（R1–R4）

审计聚合按领域 accumulator 收口，Web 认证/文件/WS 路由按共享鉴权边界分组，回合与分支单轮拆为请求装配、用量与预算、执行及结算阶段；取消回收修复了父取消未设置 cancelled 以及待结算写者未退出就 finish 的旧问题，按子会话 ID 区分后台任务，不能把兄弟任务算入结算。旧的压缩和上传限额测试注入改为实际职责模块。此批属于职责拆分：生产源码增加约 884 行，不宣称减重；两份执行阶段模块仍访问 Agent 的私有状态，后续应先收敛实际状态所有权及生命周期，不再以大文件行数驱动机械切分。详见 0038 §14。

## 0038 状态所有权专项 S1

回合重复守卫收口到 RoundTransaction，模型调用使用单次显式完成结果而非 Agent 的共享字段；已删除闲置回合计数及两项请求元数据旁路，SessionStats 单次计算前缀变化。分支活跃阶段、累计用量及 worktree 投影由 BranchEngine 按 run 身份校验，旧回调和终态回调不回写活跃阶段；取消结算仍保留真实用量。现阶段只完成首条状态迁移链，未把所有 WorkspaceState、BranchHandle、Provider/请求与 UI 依赖收口。详见 0038 §15 状态清单、后续切片及验收。

## 0038 状态所有权专项 S2

工作区仍共享唯一文件记录表；读证据按会话分域，并以实际发给模型的请求而不是完整历史判断可见性。WorkspaceState 统一接收上下文失效与提示投影；真实写入事实覆盖失败/取消及后置钩子异常，未知副作用不自动重试。MCP discovery 与分支 batch_id 迁出 Agent 全局映射；批次终态不被晚回调覆盖，异常时等待并发兄弟任务结算再落盘。生产净增 141 行，round_phases 私有引用种类 31 → 28。S3 继续分支生命周期/恢复，不宣称全部未知外部写者或跨进程取消已经闭环。详见 0038 §16。

## 0038 状态所有权专项 S3

分支运行回调与预算提示经 Engine 按活跃 run 身份准入，停止事务及待结算/交接身份持久化；暂停期间不能提前唤醒，恢复中的未完成验收旧通过结论作废。已知后台写者或不明 Git finish 结算使候选显式 pending_settlement；工作树与已关联候选的合并队列拒绝继续修改、删除、通过及交付，保留人工核查入口。新增仓库级排他锁守卫工作树生命周期操作。尚不承诺跨进程运行租约、未知远端写者或任意外部 Git 操作全部封闭。详见 0038 §17；S1–S3 已经在 05750ee 正式 CI 五项全绿，下一步真实模型评测须另行授权，不再机械拆分。

## 0038 Web 可靠性专项 W2（W2-A / W2-B1–B4 / W2-C）

基于 `05750ee` 代码基线（`08b98f0` 仅新增 0039 候选文档）增量落地，详见 [0040 W2 实施手册](designs/0040-web-reliability-implementation-PLAN.md)。保持原生 ES Modules、Python 静态托管及既有 Web 协议，不引入前端框架或全局总线：

- **W2-A**：新增隔离真实服务的 `LiveWebE2EServer` 与确定性 `ScriptedE2ELLM`（经 `llm_cls` 注入真实 `run_agent_turn` 路径，零真实付费模型调用），扩展 `tests/test_web_e2e_playwright.py`（E01 登录/hello、E02 流式/工具卡/持久化配对与刷新恢复、E03/E04 审批真实允许/拒绝与文件副作用、E06 流式取消与后端任务结算、E10 设置取消/保存/落盘/重开、E13 桌面/移动视口无溢出）并新增 `tests/test_web_e2e_support_unit.py`。
- **W2-B1**：抽出 `api_state.js`（连接代次、安全帧解析、退避、未知传输结果分类）与 `prompt_state.js`（`(session, kind, id)` 跨会话复合键、审批/提问单飞提交、断线转 `unknown` 禁止自动重放、旧协议无 session `done` 歧义重同步），接入 `api.js`、`dialogs.js` 与 `app.js`。
- **W2-B2**：抽出 `settings_state.js`（对话框 `(dialogId, sessionId, epoch)` 绑定、剔除 UI/只读字段的规范化脏态比对、不可变提交快照、全局保存单飞锁、断线未知结果只读重拉核对），接入 `dialogs.js:settingsDialog`；跨标签页/跨进程设置 CAS 暂未改动服务端写锁，保留为明确边界。
- **W2-B3**：抽出 `audit_state.js`（安全单飞 fetch 注册表消除失败清理 unhandled rejection、不可变查询身份阻断过期返回/错误与严格脱敏串缓存、0 与非有限值严格区分的纯展示模型），接入 `audit.js:createAuditPanel`。
- **W2-B4**：抽出 `subagents_state.js`（后端状态/工作树/`pending_settlement`/`stale` 忠实映射与 `unknown` 兜底、防环/孤儿安全拓扑投影、选择与待定位协调、终态冻结计时、session+epoch 轮询守卫），接入 `subagents.js`、`panels.js` 与 `app.js`。
- **W2-C**：全部 7 个纯状态模块启用 `// @ts-check` 与 JSDoc，新增 `tsconfig.web.json` 与正/反类型样本 `tests/js/protocol_types.check.js`，TypeScript 5.9.3 仅开发依赖锁定，CI 强制 `npm run check:web`；Api DOM 编排模块本身尚未纳入严格 checkJs。

本地已验证：Node 35/35，局部 checkJs、协议生成校验、Ruff、Pyright 0 errors、定向 Web/架构 44 passed；真实 Chromium 8 个浏览器用例与 2 个夹具单测通过（E01/E02/E03/E04/E06/E10/E13，E13 两个视口）。尚未完整覆盖 E05、E07–E09、E11–E12 浏览器级竞态；跨客户端设置 CAS 未实现，失联写入可读字段一致也不等于本次保存已确定，密钥变更不可用 GET 证明。W2-D 性能/CSS 暂缓；全量本地 2823 passed / 16 skipped / 10 failed（9 项既有容器环境失败；frozen regex helper 并发超时，独立重跑 1 passed）；最后审批与设置定向 Chromium 3 passed。本地结果不替代 GitHub 正式 CI。


### Web 对话折叠与权限弹层（W2 交互补充）

基于 a858131（仅 0041 设计）审查聊天折叠/权限弹层补丁；**非 0041 资源预设包实施**。用户长消息按估计行数默认折叠、助手长消息默认展开并可手动收起，输入框长草稿可手动折叠且不截断内容；内嵌审批/提问及建议卡移动到 transcript-wrap，重建/缓存切会话保持布局，窄屏样式与滚动按钮不遮挡待处理卡片。

权限弹层从后端 meta 投影预设、请求严格隔离、请求网络与实际隔离情况；未知或 custom 不假装 workspace-write。strict 与完全访问互斥，关闭 strict、允许联网与完全访问均明确确认。新增受协议校验的 Web 内部 permission.update 操作，要求连接正在查看同一会话及绑定预期 preset/label/strict/network；复用现有 Hub.switch_permission/Session 规则撤销路径，直接修改真实权限或返回冲突，**不通过输入队列延迟执行升权**，不乐观伪造状态。运行中仅后续工具调用按已有权限机制执行，不声称可追溯限制已在运行的工具；跨进程外部状态同步仍遵循已有边界。清除审批规则明确清除本会话全部已记住规则，不等于取消已授予的单次权限。新 op/d.ts 由同一声明生成，既有 /permission 和 permission.cycle 不变。

新增真实 Chromium 测试：权限正交切换、真正撤销规则、跨会话迟到确认不生效；长草稿不截断、用户/助手折叠默认差异、移动视口和卡片顺序。基线已完成的 8 个浏览器场景继续通过。局部类型检查、Node 36 项、真实 Chromium 10 项 + 2 夹具单测通过。截至该批，其余 W2-D 性能基线与 0041 尚待实施。全量本地 2826 passed / 16 skipped / 10 failed（同样 9 项环境失败，另后台任务超时测试独立重跑通过）；权限/协议安全专项 31 passed、运行中即时权限测试 1 passed，定向 Pyright 无错误。

## 0041 外观资源目录 41-B

7 套内置皮肤与 5 组共 32 个内置头像已从 manifest 构建菜单；新增鉴权只读 catalog
和受控头像 HTTP 路由。用户头像组按 XSGENT_HOME/presets/avatars 下目录发现，
可在原头像弹窗选择并独立保存当前头像。该批用户皮肤目录可读、可校验，但尚不提供自定义皮肤应用（后续 C/D 已接通）。坏包独立跳过；版本化用户图片按其内容
digest 读取，旧版本拒绝；不会把用户预设根挂为静态目录。41-A 截图/样式基线、41-C
token 与 comic 迁移、41-D/E/F 导入导出删除、分发与安全事务仍未完成。
见 [0041 实施记录](designs/0041-web-appearance-preset-packs-implementation-PLAN.md#41-b-实施记录2026-12-29基准-35618ea)。

## 0041 外观资源 41-C / 41-D

基于 6266798 合入实际皮肤 token 应用、可信 comic 变体与预设包 API；
用户皮肤可在菜单中选择，目录刷新后同模式回退，切换清除旧覆盖。内置语义提示颜色
不开放用户配置，用户配置仅限校验后的颜色、结构化半透明和数值圆角。
已支持鉴权 JSON/ZIP 导入、规范导出、用户包删除，同 ID 不覆盖；内置 SVG 头像使用
预生成 PNG 等价资产导出。不变更当前使用的头像或身份文件。41-E 管理弹窗及 41-F
发行/完整资源版本验证尚未完成；全套视觉截图基线待补。详见 0041 C/D 实施记录。

## 0041 外观资源 41-E / 41-F

基于 6470eb9 合入管理 UI、创建头像组、导入导出删除全流程及嵌套静态资产内容指纹。
写后强制目录刷新，网络结果未知禁止盲重试。实际 wheel 默认硬链接安装发现并
修复内置预设误拒绝，用户目录仍严格拒绝硬链接。安装态真实 Web 启动、登录、
7 套皮肤、5 组 / 32 张头像鉴权访问以及包导出已验证。Windows 原生桌面安装包
和完整视觉截图矩阵仍待验证，未新增生产构建链或 Core 依赖。
详见 [0041 实施记录](designs/0041-web-appearance-preset-packs-implementation-PLAN.md)。

## 当前能力与边界

| 领域 | 已落地 | 仍有边界 / 后续 |
|---|---|---|
| Harness 内核 | 工具循环、结构化执行事实、上下文状态、配额、会话与恢复；强类型 Agent/BranchEngine 工厂接入生产，部分回合/评审纯逻辑已提取 | Agent / BranchEngine 均为单一 typed 构造；回合/分支事务已分阶段；状态所有权仍待收敛，以 0038 渐进抽取，不引入框架 |
| 分支协作 | 统一 Branch Engine、共享权限、任务契约、独立验收、合并队列精确交付集合及持久恢复 | 未经重验的子集直接交付被拒绝；复杂 Git 恢复不覆盖不明来源的外部编辑 |
| 验证与评测 | 同一版本/检查域/范围的证据归约、结构化逐项评审、unknown 遥测与配对基准、目标确定性/混合验收 | 自由文本证据并非自动机器证明；真实评测与 fake 分开 |
| 权限 | 写范围/审批两轴及独立 strict/network 策略；会话重放、CLI、Agent、工具注册表、/goal、远端双端接入 | 旧会话默认兼容写隔离，不宣称默认禁网；状态已统一请求与派生有效能力，仍不代表单个命令成功运行 |
| 子进程 | 目标/启动器环境白名单、关键入口净化、Linux 真实 profile 探测、严格能力门禁 | Git 内部主要执行入口已收口，剩余配置/路径身份/非 Git 辅助调用及授权 IPC 需继续审核；净化环境变量不等于不可能读取宿主数据 |
| 平台 | Linux bwrap/Landlock；Windows 受限令牌/ACL/Job；macOS Seatbelt 实验性 opt-in | Landlock/Windows/macOS 当前不满足全维度 strict 请求；macOS 尚未有实机可用性验证；Windows ACL/复杂命令/进程生命周期边缘仍有限制 |
| 前端 | CLI/TUI/Web/Windows Desktop 共享核心；Web 已落地 chat/api/prompt/settings/audit/subagents 纯状态模块、Node 单测、局部 checkJs 配置及隔离 E2E 脚手架 | 基线 d91f366 官方 CI 五项全绿，真实 Chromium 8 项、局部类型检查通过；剩余浏览器竞态、跨端设置 CAS 与 W2-D 性能/CSS 基准待后续评估 |
| 仓库 | 独立 HTTP/Redis/MySQL 练习服务已退役；对外仅正式 Harness 入口 | 根目录未提供 LICENSE，不能视为已采用某种开源许可证；许可决策需仓库作者明确授权 |

## 安全模式速查

- 默认 `workspace-write` / `read-only` 是**兼容写隔离**，取决于实际后端：Linux bwrap 非 strict 兼容分支有宿主根只读挂载；Landlock 与 Windows 不证明完整读取、IPC 或网络隔离。默认字段 `network_mode=deny` 是 strict 启用时的初始策略，不代表在兼容模式已经断网。
- `/permission strict-on` 开启严格请求（默认网络 deny），`/permission strict-off` 显式关闭，`/permission network-allow` / `network-deny` 在 strict 下调整网络意图。可用 `xsgent run --permission strict-on "任务"` 创建严格会话。普通预设切换不清除 strict；strict 不允许切至 danger 或整档升权跳过沙箱。
- 严格请求需要各必需能力通过真实探测；无充分证据则拒绝执行。Linux bwrap 在上述 CI 原生 profile 验证通过；严格只开放已接入门禁的工具，未接入的扩展、宿主 worktree 与 hooks 等已知路径被拒绝或暂停。当前网络 allow 是整条网络轴放行，不是域名级代理；旧后台任务及用户显式 PTY 不会自动被追溯隔离。
- RemoteWorkspace 与 Host 校验 policy version、能力和远端工作区域；不支持 strict 的旧宿主拒绝请求。SSH transport、用户终端、用户配置的外部 MCP 与容器服务具有独立信任边界；不能用本地 shell sandbox 为它们背书。
- API 密钥与控制面凭据不能作为模型执行面默认环境。明确的启动器与目标环境分级仍需覆盖全部可达路径；严格模式不承诺挂载中的宿主 Unix socket、硬链接/TOCTOU 与任意控制面操作完全隔离。请按平台能力和场景判断，不因阻断而自动退回高权限。

## 文档阅读地图

- 当前用户操作：[README](../README.md)、[使用手册](usage.md)、本页。
- 架构与长期约束：[架构总览](architecture/00-总览.md)、[内核契约](architecture/kernel-contract.md)。
- 近期实现/审核：0033 [平台适配](designs/0033-cross-platform-implementation-review.md)、0034 [交付与运行时](designs/0034-delivery-verification-runtime-audit.md)（看 §15 整改记录，不把早期探针当现状）；0035 [核心职责重构](designs/0035-core-responsibility-refactor-plan.md)、0036 [安全边界](designs/0036-process-environment-and-sandbox-hardening.md)（看当前实施补记）。
- 阶段记录：[0037 PLAN](designs/0037-next-stage-hardening-and-core-consolidation-PLAN.md)，首批网络/Git、PR2/PR3 已实施，其余边界保留。
- 当前收尾执行计划：[0042 PLAN](designs/0042-stabilization-and-evidence-closure-PLAN.md)，集中列出当前尚未闭环项目、PR 顺序及验收。
- 运行效率补充计划：[0043 PLAN](designs/0043-runtime-economics-and-audit-correctness-PLAN.md)，计量校准、工具暴露、辅助开销、模型画像/可选编排、256K 默认与按比例压缩已接入配置/请求链，真实 ROI 与编排预设仍待验收，不含真实日志。
- 审计数据分享安全：[0044 PLAN](designs/0044-scoped-audit-export-and-redaction-PLAN.md)，规范选中会话/时间窗、统计及全文边界、统一脱敏与规则 CAS 已接入；余项见集成审查。
- 分发专项计划：[0046 PLAN](designs/0046-release-distribution-and-self-update-PLAN.md)，Linux 已连接签名候选下载、稳定启动器监督 Web 子进程、维护准入及双版本切换/回滚；无受信生产公钥/未受管运行时仍只读。首个正式签名 Release v0.27.1 已完成公开发布和隔离环境实际 Web 升级/回滚验证；客户机器与后续版本发布独立验收。
- 历史实施计划：[0038 PLAN](designs/0038-evidence-led-core-consolidation-and-web-reliability-PLAN.md)，核心构造与事务收敛、Web 状态和真实 E2E、真实模型证据，关键安全边界持续保持。其他平台 strict 暂缓专项。
- 历史脉络：[需求台账](requirements.md)、`decisions/`、`research/`、较早设计稿。历史完成状态指该时点的实现，不自动证明当前全部系统组合均通过，也不应照搬已退役的命令。

维护约定：功能与权限改变须同时更新使用手册和本页；新报告使用可复核 SHA、测试范围和能力证据，尚未实现的工作放 PLAN，不混入当前能力说明。不得为了清理历史而改写原审核事实、删除决策背景或擅自指定许可证。

### 0047 隐私代理（v0.28.2 / v0.35.0）

- 总开关默认关闭，Web/TUI 设置可启用，Project 标题类别独立设置。在线同 OS 用户同标题共享短码，接收域授权独立；新 Project 开关默认关闭，不改变实际工作区身份。
- 模型出站使用规则快照和接收域隔离；执行前仅恢复真实响应已签发的别名。L1 凭据不可逆。结构化参数、协议控制字段及真实 wire 请求均须验证。
- 普通 Markdown 代码块及后续正文与最终历史使用同一展示还原规则；显式结构化输出、以 JSON 对象/数组或 JSON/JSONC fence 开头的保守兼容路径仍保持原文语法。不可逆占位符与预览白名单有跨语言契约守卫。
- 普通 run_command 支持 command 与 argv 严格二选一。启用代理后，含别名的静态命令可编译为 argv；未验证断网时只自动恢复经可信本地程序和路径验证的受支持命令，其他调用拒绝。文件工具路径与规范 argv 路径段支持已签发单段 `TERM` 别名的工作区边界校验还原；以实际执行根而不是脱敏词表为准，附件只读根仅用于读取，缺根或目录联接不可验证时拒绝。原生 argv 保留合法文件名标点和平台路径分隔符，复合 shell 仍拒绝；已知路径位置（如 `git -C`）的独立 TERM 同样校验。`todo_write` 即使在远端工作区也只在本地透传脱敏文本，不还原、不外发。未验证 Windows 复杂 shell、远端和插件目的地不得自动恢复。隐私代理不是通用外发防火墙。
- 无原文映射公开，工具面板提供近期安全统计；自动 hooks 在启用模式下不运行。非文本未覆盖输入拒绝，真实付费模型评测、原生平台复杂脚本及长期统计仍需独立验收。详见 [0047 设计](designs/0047-unified-redaction-engine-and-llm-privacy-proxy-PLAN.md)。

### v0.28.3 受管安装代理修订

- 启动监督器的依赖准备进程仅继承已验证的无凭据数值回环 HTTP(S) 代理 URL，保持环境白名单和哈希锁定；其他代理、索引、认证字段、TLS 证书路径覆盖仍不继承。有效本机代理使用系统信任库而非关闭 TLS 验证；修订监督器在空缓存实际从代理下载 53 个锁定依赖，公开包 Web 升级/回滚通过。非受管/模型工具的网络策略不改变。已有 managed 安装的固定 bootstrap 不随 wheel 自动升级；参见 [0046 维护说明](designs/0046-release-distribution-and-self-update-PLAN.md#15-v0283-受管安装代理修订)。

### v0.29.0 Web 会话确认删除

- 普通/已归档/置顶独立会话的更多操作可二次确认删除聊天日志及封存段；不删除工作区、附件副本、工具留底及已导出审计。运行、待审批/提问、已知后台任务、暂存/排队、活动租约、定时任务及关联分支场景拒绝。
- SessionStore 复用跨进程租约和日志写锁，空 tombstone 防复活；部分物理清理失败明确报错，允许同 ID 重试；跨客户端刷新和关闭缓存。此为会话历史删除而不是全量数据擦除、不隐式级联；其他独立进程中的后台命令须遵循租约与已有进程保护，不能声称全局发现所有外部写者。
- 新增 Windows 原生删除回归暴露出已有压缩封存字节写入的 CRT 文本模式问题：会话 JSONL 和持久原子 bytes 写入显式采用二进制打开，避免换行转换破坏压缩段与指纹；Windows CRT 追加可能先 seek 再写，因此 Windows 追加使用同一日志独占锁防并发覆盖，POSIX 原共享追加保留。加入字节级、并发和完整封存回归；已损坏的历史压缩文件仍明确报错，不自动猜测修复或静默删除。

### v0.30.0 审计导出中心

- 审计页独立「导出」标签页集中管理时间、工作区、模型、会话及模型/内核/用户/RSI 四个统计模块；候选筛选独立于内容选择，模块更改只作废已冻结预审，不丢候选。未选模型模块不生成会话 metrics/report、模型汇总及 Token Markdown，未选用户/内核/RSI 的相应专用投影省略且 coverage 标记 omitted；费用与逐会话正文为单独显式选择。
- 默认 strict/仅统计/无费用；正文需要逐会话勾选并预审后独立确认。单会话快捷报告是既有独立功能，不受 ZIP 内容筛选约束，页面明确提示。敏感词库与合成试测归入同页独立子标签，保持 CAS、冻结 ZIP、单次下载、原文/附件边界；迟到审计查询、切换模块及异步刷新不得覆盖当前导出选择。
