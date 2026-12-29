# 0042–0044 补丁集成审查与交付门禁

状态：候选分支验证中；不是三个 PLAN 的完成声明。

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
