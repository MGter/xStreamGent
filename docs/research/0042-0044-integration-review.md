# 0042–0044 补丁集成审查与交付门禁

状态：首批补丁审查记录（§1–3 为 58c859e 历史基线）；生产接线及验收更新见 §4。不是三个 PLAN 的全部完成声明。

## 1. 合入范围与证据

三份分项补丁（0044、0043、0042）按序应用后的 Git tree 与整合补丁完全一致，
只合入整合补丁一次。基线为 `ebb51cb`。原始补丁覆盖 31 个文件。
未运行付费模型评测，也未采用实际用户会话作为测试 fixture。

本轮修正：

- 所有新增协调器的阻塞锁返回 false 时拒绝继续，不在未持锁状态写盘。
- scoped export 对会话快照变化、不可读会话和资源上限停止打包，而非静默生成不完整包。
- 统计导出以数值白名单为唯一数据源、使用包内别名；汇总不再从含自由文本的完整审计树生成。
  暂不输出未完成白名单投影的 RSI、choices、traces，并显式标示缺失，避免将缺失当零。
- scoped export 不隐式读取子会话；跨会话统计仅聚合独立选中的记录。
- TOML 根级 legacy_regex_patterns 必须在 [builtins] 之前写入；
  拒绝未知版本和错误内置配置，验证落盘后重新加载仍保留规则。
- 适配原有路由契约与提示词回归测试，未放松权限检查。

## 2. 已有基础与未闭环边界

| 设计 | 已有实现基础 | 尚未达到生产验收 |
|---|---|---|
| 42-E | balanced AB/BA、pilot、stop-after-settled、路线与费用预算指纹 | 实际 10 × 2 × 3 付费模型评测；需授权模型、费用上限、冻结代码与任务 |
| 42-R | WriterLeaseManager、generation、settlement ledger、delivery consistency 数据结构 | 真实 WorktreeStore、BranchEngine、MergeQueue 的 acquire → launch → reconcile 全链路未接入；独立 helper 测试不能证明实际进程崩溃安全 |
| 42-W3 | settings.get 返回 revision，保存入口协调器和 RPC 可选 CAS 字段 | 浏览器提交尚未携带 revision/op ID；GET 仍读取长寿命 Hub 内存，revision 并非与数据快照同锁；web_network 锁外写入；TUI/CLI 其他写者、原子多文件恢复仍不完备 |
| 43-1 | R13/裁剪和验收口径局部修正 | 真实历史日志复算与新遥测口径的覆盖率验证 |
| 43-2 | 比例预算计算、schema 校准、compact deferred 目录基础 | context_policy 未在正常请求预算路径调用，config 兜底仍是 128000；新增模型 256000 默认与比例配置/迁移未落地；deferred profile 未接到用户配置及实际请求 |
| 43-4 | LongTaskProgressTracker | 没有生产调用点；取消、流式通知与无额外请求的运行时验证未做 |
| 43-5/6 | 现有机制及设计 | 角色编排预设、建议触发、定价覆盖和真实 ROI 实验仍待实施 |
| 44-A/B | scoped 导出、规则加载、key 脱敏、统计白名单和部分资源限制 | 预审与正式导出仍未绑定服务器签发的快照/规则 revision；旧导出路径仍需统一安全语义；full_text 不是匿名化保证；全局日志读取与 ZIP 体积/解压资源护栏需完整验收 |
| 44-C/D | Web 路由和纯 reducer | 真实审计页控件未接入；规则 revision 仍为内容裸哈希，自定义 regex 的黑名单不足以证明无 ReDoS；幂等 operation ID 绑定请求体、跨进程规则 revision 缓存失效需补齐 |

## 3. 下一步交付顺序

1. 先守住 44-A：统计模式的全部 ZIP 成员和 legacy 导出入口使用类型化投影；
   阻止未授权全文范围、任意 replacement 与不受控 regex；确定性测试合成泄漏标记。
2. 44-B/C：显式 session 选择、规则/文件快照 revision 的 dry-run + bundle 一致性、
   请求大小及并发限制、流式下载、缓存隔离。再完成 44-D 真浏览器链路。
3. 42-W3：实际跨客户端共同锁、最新 settings 快照配 expectedRevision，所有重叠写者收口，
   多文件 journal 及掉电/崩溃恢复。42-R 在既有 writer/settlement/delivery 真实路径接线，
   不增加第二套状态所有者。
4. 43-2/4：复用现有模型配置路径和请求快照，落实新增模型默认 256000 且受模型已知上限约束、
   明确继承已配置值、比例阈值、稳定 schema、进度刹车；用真实 entry point 测试。
5. 用户确认模型与预算后执行 42-E/43-E；Web 竞态、视觉截图矩阵和性能基线按 0042 原计划继续。

三个 PLAN 保持待完成状态。不得将 helper 单测通过等同于生产接线、全平台 CI 或真实模型评测完成。

## 4. 生产接线增量（2026-12-29）

| 验收面 | 现在的实现 | 仍须保留的限制 |
|---|---|---|
| 42-E | 冻结隔离评测配置、核查实际来源与价格快照，变更即停，临时目录保证清理；显式禁止额外工作目录和外部执行扩展 | 真实模型调用仍未授权；费率必须明确，不能将 fake 结果当通过率 |
| 42-R | 实际分支启动前的持久 writer ownership，代际 fencing，公共 Git 目录协调、候选 HEAD/索引/工作区与交付 intent/精确验收版本绑定；实际进程崩溃与取消测试 | 仅可证明同一 Linux boot/PID namespace 的 prepared-before-launch 写者不存在且版本一致时允许显式 recovery；远端、已启动、脱离或旧记录均 fail-closed；不保证外部不合作的 Git 写者受到协调锁保护 |
| 42-W3 | Web/身份保存携带 revision/op ID，真实持久域一致快照、跨客户端冲突、payload 绑定和未知结果查询；设置写入、网络设置及常用 TUI/CLI 单字段路径共享协调；未结算事务留私有备份 | 部分写盘后保留恢复门禁，须人工核实并恢复准确原始快照；不保证跨文件全局自动原子回滚；手工外部改动只能检测不能锁住 |
| 43-2/4 | 新默认 256000，已知模型窗口取最小，逐模型 TOML profile/百分比、保留已有显式值、压缩前缀/输出预留、compact 目录与实际调用路径、无额外 LLM 请求的进度通知；R13 硬裁剪/滚动/历史未知及唯一计数分离 | 比例表显式启用，原默认提前压缩阈值保留兼容；模型编辑 GUI 尚未写入 profile；角色编排、价格覆盖、辅助链路实际 ROI 与真实任务统计仍待验证 |
| 44-A/B/C/D | 白名单统计/旧入口收口、明确选择逻辑消息全文，本机规则受限 grammar/HMAC CAS；真实 Web 作用域对话框、预览绑定源快照，预审生成完整脱敏 ZIP，短时一次性句柄下载该快照，规则变更拒绝，finally 清理 | 无绝对匿名化保证，全文省略工具参数/附件/未知记录；RSI/choices/traces/费用专用白名单暂缺并标记覆盖，进程崩溃时临时目录清理及全部窄屏/多客户端矩阵仍待验证 |

Web 和 CLI 用户入口见 [使用手册](../usage.md)。本次不运行付费评测，不授权自动高价模型调用。原 0042–0044 计划仍作为后续真实证据验收的索引。

### 集成验证

- 本地两轮全量回归；最终一轮 2924 passed、16 skipped、12 failed。九项是既有环境限制
  （AF_UNIX IPC 四项、临时目录祖先 Git 元数据五项）；另外两项并行时序失败和新增空指标契约
  均已在定向复跑中通过（3 passed；契约断言已同步更新）。不将环境失败记成通过。
- 真实 Chromium 与支持层 18 passed（含双标签 CAS、作用域审计导出真实下载）；Node 59 passed；
  Ruff、Web 类型检查、协议声明核对通过，Python 全量类型检查发现的三个夹具类型问题已修复，
  定向 Pyright 0 errors。原生 Windows/Linux CI 仍需在推送后单独核对。

### 原生 Windows 回执与修正

`2b52afb` 的 [CI](https://github.com/MGter/xStreamGent/actions/runs/52527974972)：
Linux 2927 passed / 25 skipped，严格 bwrap 1 passed，真实 Chromium 16 passed，
lint/type 与 eval-smoke 通过。Windows 362 passed / 17 skipped / 7 failed，
归因于两个实际跨平台缺陷：Windows 无系统 IANA 时区数据、文本写入把 LF 扩为 CRLF
导致规则 HMAC 对已落盘字节与返回 revision 不一致。修复以 UTC 标准库常量作为无库退路，
原生 Windows 安装/冻结包纳入 tzdata，脱敏规则采用确定性的 UTF-8 字节写入；
新增 UTC 缺库、DST 日期边界、CRLF 外部变更、冻结包时区数据回归。
本地相关 Python 19 passed，Ruff、定向 Pyright、依赖锁一致性通过；原生 CI 需重新验收。


## 5. 0044 专用统计白名单补记（2026-12-29）

- 承接 §4 的遗漏项，实际 scoped ZIP 增加 `summary/rsi.json`、`summary/choices.json`、`summary/traces.json`；复用现行 RSI 构造器及逻辑请求归约、选择与运行轨迹 reducer，以实际 `failure_registry/rule_id/review_status`、分页成本榜 `items/primary_cause/affected_tasks` 为准，非任意动态文本映射。
- 辅助全局 JSONL 先检查文件类型、快照身份、行/事件/累计字节、完整尾行和截止时间，再仅按明确选中会话及有效时间窗归约。缺失文件标记 unknown；未选子会话和无归属/时间事件不纳入。干跑期间文件发生变化或超限/畸形即拒绝；最终下载仍为已冻结的预审 ZIP。统计不输出候选文本、错误原文、动态标签或源路径。
- 费用金额依旧默认不导出（含 legacy 统计导出）。Web 显式勾选或 CLI `--include-cost` 才能导出已知 USD 本地价格估算。整个构建使用同一份价格快照，主/辅助模型行分别合计，不暴露定价表或真实模型名称；非 USD、无测量、未定价和缺失无完整覆盖时不伪造总额。成本榜默认仅 Token、耗时及次数，不是账单。
- 0045 首次 GitHub CI 的 Linux 全量为 2995 passed/25 skipped/1 failed；失败系既有 SIGTERM 测试使用固定 3001 PID，与 pytest worker 自身 PID 可能冲突。改用与当前测试进程明确不同的合成 PID，保持生产 PID 排除和 SIGTERM/SIGKILL 行为原样，并进行回归。

本地验证：相关审计/CLI/分层/进程清理 197 passed、1 skipped；新增/原作用域和真实 Chromium 审计导出 12 passed（默认无金额及显式勾选两次 ZIP 下载）。Node 73 passed；Ruff、修改模块 Pyright、Web 类型与协议检查通过。新补丁已纳入 GitHub CI 的 Windows 定向统计测试；官方最终结果以新 CI 记录为准。
