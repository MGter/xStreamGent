# 0034 xStreamGent 交付真实性、验收可信度与运行时稳定性独立审核及修改意见书

> **历史审计及后续整改记录（2026-12-29）**：原 F1–F10 缺陷及探针基于下方旧 SHA，不得直接作为当前 HEAD 的缺陷清单。ecb7514 已实施 F1–F9 多项修复（Windows F3 等仅部分完成），本稿 §15 记录复审，F10 进入 0035 渐进重构。当前事实见 [当前状态](../current-status.md)；新增执行环境加固见 [0036](0036-process-environment-and-sandbox-hardening.md)，下一批见 [0037](0037-next-stage-hardening-and-core-consolidation-PLAN.md)。

> AUD-2026-12-29-01（保留 F1–F10 原编号）
> 日期：2026-12-29，UTC+8
> 基准：[master / 12dd3c06b1fd730eb532a7cff17492d138b4a784](https://github.com/MGter/xStreamGent/tree/12dd3c06b1fd730eb532a7cff17492d138b4a784)，本地与远端 SHA 一致、工作树干净。
> 关联：[0033 跨平台实施审核手册](https://github.com/MGter/xStreamGent/blob/12dd3c06b1fd730eb532a7cff17492d138b4a784/docs/designs/0033-cross-platform-implementation-review.md)、[官方基准 CI](https://github.com/MGter/xStreamGent/actions/runs/52330767522)。
> 性质：独立代码审计、可复现评测及修改意见；不是已修复或发布批准报告。本次未修改、提交或推送生产代码。所有新增动态测试均在一次性临时 Git 仓库、合成遥测、假 SDK 或故障注入夹具中完成，未调用付费模型；Windows 安全专项尚无新实机验证。

## 1. 总体判断

现有 Harness 的统一工具状态、沙箱策略、快照、证据留底、分支评审和平台适配骨架应保留。当前不是缺一套更大的架构，而是既有机制之间的契约不完全一致。最重要的三条不变量是：交付集合必须等于验收集合；成功宣称必须与当前版本和验证范围匹配；工作区/进程副作用必须由唯一责任方结算。

建议首先对 F1、F2 做小步止血，把 F5 提升至 P0；F4 修复前不要进行真实 paired benchmark 排名。F3 分为安全边界和兼容性两部分，避免“修 Windows”时降低安全或强行换 shell。F9 已有轮次与预算限制，优化空转而非新增复杂调度器。F10 只在责任边界已经稳定且有明确收益时拆分，不凭行数进行架构运动。

证据：A=当前基准实际动态复现；B=确定源码及调用链，尚缺相应原生或故障注入测试；C=工程判断/设计建议。P0=正确性、恢复或安全边界优先；P1=可信度、稳定性与实际兼容；P2=效率与维护性。

|编号|原级别|复核级别|判定|证据|
|---|---|---|---|---|
| F1 | P0 | P0 | 成立；另有缺失 round 仍报告 passed | A |
| F2 | P0 | P0 | checkpoint、验证失败清理实锤；并发及部分写入需专项 | A/B |
| F3 | P0 | P0 安全 / P1 编码与 shell | 全量解码乱码实锤；句柄、ACL、进程所有权风险成立但非实机逃逸证明 | A/B |
| F4 | P1 | P1（评测阻断） | 成立，但“新 branch 全部统计为 0”不准确 | A |
| F5 | P1 | **P0** | audit 与实时 gate 均可被尾报告洗白 | A/B |
| F6 | P1 | P1 | 默认空 items 通过，且开启亦允许空 evidence | A |
| F7 | P1 | P1 | 400、名称重复、None index、usage 丢失均复现 | A |
| F8 | P1 | P1 | queue 与分析工具阻塞；worktree 入口已有 offload，部分原结论过时 | A/B |
| F9 | P2 | P2 | 重复空转直至轮次上限，早期事实截断；check-only 本为既有契约 | A |
| F10 | P2 | P2（条件性） | 文件/函数规模属实，不独立构成故障 | B/C |

## 2. 测试基线 G0

### 2.1 官方及本地执行情况

对应上述 SHA 的官方 Actions 完成四项均成功：

- Linux 全量：2660 passed，25 skipped，4 warnings。
- Windows 跨平台套件：228 passed，16 skipped（不是全量 Windows 验收）。
- lint-and-type（Ruff、Pyright、Web 协议、JS 单测）及 eval-smoke（dry-run、fake paired）通过；后者不代表真实模型效能。
- 本次本地 Ruff 通过，Pyright 0 errors / 0 warnings。

本次两轮本地全量测试使用 Python 3.12.16、pytest -q -n 4：

|环境|passed|failed|skipped|耗时|
|---|---:|---:|---:|---:|
|第一次，临时目录位于工作区之外的审计目录（非 /tmp）|2657|13|15|116.82s|
|第二次，短路径 /tmp basetemp|2661|9|15|129.06s|

两轮均保留原断言。第一次移动临时目录改变了测试关于 /tmp 会话过滤、Unix socket 路径长度的前提。第二轮剩余 9 项与以往容器限制相符：

- IPC：test_session_ipc_roundtrip、test_session_ipc_long_workspace_uses_short_fallback、test_session_ipc_wraps_handler_errors、test_agent_real_nine_tools_ipc_and_cli。独立尝试 socket.socket(AF_UNIX, SOCK_STREAM) 在创建阶段即 EPERM，前三项直接失败；第四项是集成进程/IPC，需在原生环境复核完整链路，不能仅凭失败名称跳过。
- 非 Git fixture：test_instruction_files_without_git_only_use_workspace、test_environment_note_without_git、test_bootstrap_note_skipped_outside_git_repo、test_create_and_remove_instructions_and_persona[False]、test_empty_snapshots_distinguish_frozen_empty_from_unset。环境 /tmp 祖先存在 Git 根及项目指导文件，实际输出证实错误发现祖先 Git/指导语境；不改变宿主目录，不修改产品逻辑迎合容器。

### 2.2 G0 实施及门禁

1. 固定 SHA、依赖 lock、真实 OS 与测试命令。IPC fixture 必须涵盖 socket 创建、bind、listen，只有明确 capability 不支持（例如 EPERM）才 skip，不能捕获任意异常或把长路径 EINVAL 一并跳过。正常平台真实 IPC 仍必跑。
2. 非 Git fixture 用短路径 + 明确 Git 搜索边界（仅测试夹具设置 GIT_CEILING_DIRECTORIES 等），保留测试中非 Git 的实际语义；不删除 /tmp/.git，不篡改生产 Git discovery。临时路径相关测试不得把自定义 TMPDIR 造成的差异当产品缺陷。
3. 按失败归因重跑，无法解释的失败保持 open。官方 CI 必须 0 个非环境失败；新增 skip 有能力证据、范围及真实平台替代验收。不得扩大 skip 或弱化断言制造绿色。
4. 最小失败用例先在隔离夹具复现，纳入各自修复的回归。每 PR 运行相关定向、Linux 全量、Windows 定向、lint/type、eval-smoke，报告 passed/failed/skipped/unknown，不以 fake smoke 宣告实模型收益。

## 3. F1：合并队列选择性交付（P0）

源码：agent/toolchain/merge_queue.py:1530–1553、1555–1631、1668–1729、1736–1760、1795–1807；queue_tools.py:368–394。

### 3.1 复现和根因

临时 Git 仓库中 alpha、beta 分别新增 alpha.py、beta.py，二者独立入队；既有 fake acceptance runner 返回同轮通过。实际：

- deliver(task_ids=["alpha"]) → ready=True，patch 含 beta.py，报告 tasks=["alpha"]。
- deliver(task_ids=["alpha"], merge_permission=True) → mode=merge，目标 beta.py 已存在；重载队列仍 alpha=delivered、beta=passed。
- 在已通过候选上故障注入清空 rounds → ready=True、test_report.passed=True、round=null、checks=[]。这是新增的证据缺失分支。

只检查已选候选具有相同基线/组合；通过 round 用超集匹配且允许找不到；对 cands 做范围检查，却生成全 combo_commit 补丁/快进；只结算 selected。重新加载后 beta 可能被标 stale 而不是正确识别已合入。此问题同时影响 patch_only，并非只有 merge 权限开启才危险。

### 3.2 必须修改（一期最小止血）

- 以通过的 QueueRound 为权威组合凭据：verified_target、combo SHA、passed、有对应的实际 applied/candidate commit 映射；选中集合（含必要依赖闭包）必须与该 round 的实际任务集合精确相等。缺记录、候选被替换、证据无法解析、重复或冲突，一律阻断，禁止退化为 test_report.passed=True。
- 请求集合、依赖闭包、实际验收集合分别记录，明确列出未选择的额外项和必需依赖。不得自行扩张权限。真实组合改动路径与所有任务 write_scope 核对；在生成 diff 前阻断。patch 和 merge 共用校验；返回 ready=False、consistent=False、mode=blocked，目标 HEAD 和 delivered 状态不变。
- 不仅比 task_id，还要冻结当轮候选 SHA、base、实际 applied commit（cherry-pick 后 SHA 可能不同）、组合 SHA 与验证证据引用，防候选同 ID 更新导致复用旧证据。
- 自选子集真正需要时，再为 process 增 only_task_ids；按依赖拓扑构造新组合 worktree，只应用所选闭包，重新跑 AcceptanceRunner、写新的 round 后交付；缺依赖、循环、已合入身份未知时 waiting/blocked。不可直接裁剪整包 diff 复用通过结论。

### 3.3 状态结算与回归

Git FF 与队列 JSON 原子替换不是跨系统原子事务。共享队列锁/版本检查在 enqueue、process、deliver 入口有效；写入持久 intent（operation_id、expected_old_head、combo/head、round、实际任务映射与权限）后真正合入，再核对 HEAD 结算。重启：HEAD==new_head 且凭据完整可幂等补记 delivered；HEAD==old_head 可重试；其他 HEAD→unknown/conflict，不 reset 用户工作区。回放利用 applied_commit/组合凭据而非原 cherry-pick SHA 祖先猜测。保留现有 schema 兼容，老证据缺失需重验。

验收 AT-F1：A/B 同轮选 A（patch/merge）阻断且不含 B；完整集合正常；依赖闭包、未登记依赖、越界未选任务、缺 round、候选替换、目标前进；并发提交/验收/交付、Git 成功 JSON 落盘失败后重启；断言实际 tree、HEAD、reported_tasks、状态完全一致。F1 一期落地前禁止选择性整包交付，不等待二期。

## 4. F2：WorktreeStore.apply 恢复与状态（P0）

源码：agent/worktrees.py:360–375、930–1073、1328–1380；agent/git_state.py:268–306、319–344。

动态 A：fixture 文件 value=1，worktree 改为 2；apply(cleanup=True)，组合验证退出 3，返回 ok=False/status=failed/cleaned=True，持久记录 state=merged，分支不存在，文件 value=2。注入 create_checkpoint 抛 GitStateError，仍 applied=True、checkpoint=null、主文件 value=2。现有 tests/test_composition_verify.py:81–104 只覆盖默认 cleanup=False。

B：check/checkpoint/apply/verify/state save 缺共同锁；异步入口已通过 to_thread，取消协程不保证 worker 停止 Git 写盘；同 session 固定 index=0 的 checkpoint ref 会被下次操作移动。基线 restore() 会使用临时 index 把快照内容写入工作区，但并非完整恢复原 index/staged 与 ignored/特殊属性。

**原方案需纠正：** [git apply 官方说明](https://git-scm.com/docs/git-apply) 明确普通 apply 默认在 hunk 不匹配时整体失败；不能把每次冲突都说成部分写入。真正的风险是 I/O 失败、异常终止、外部写者等。盲目全仓 restore/reset --hard 可能破坏用户工作。

实施：
1. 同一目标工作区由一把跨进程排他锁管理，锁住重读记录→原 HEAD/候选范围和内容指纹→precheck→唯一 checkpoint→apply→verify→结算。实际 Git dir/common dir 由 Git 解析，linked worktree 的 .git 是文件不是目录；明确目标工作区粒度及锁顺序，复用 storage/locks。asyncio.Lock 不能代替跨进程锁。等待有界，取消时不提前释放正在发生写入的所有权。
2. checkpoint 失败默认 fail-closed 不写盘。operation_id 唯一 ref，存 commit 与 ref。绕过保护只能是明确用户批准的特殊策略而非模型任意设置 allow_no_checkpoint=true。持久记录写前事实、计划路径和阶段。
3. apply 失败先比对写前后，未变化只报 conflict；有残留且能确认属于本次写入、没有外部新编辑才恢复对应范围。检查恢复后的字节/版本/原 index/staged/untracked，失败保留恢复前备份，返回 rollback_ok、residual paths、checkpoint、具体诊断，并标 recovery_required/unknown。禁止无条件反向 diff 或整个仓库覆盖。
4. applied 与 verification 状态分离。引入 verify_failed 或 applied_unverified 时同步 WorktreeState、序列化、prune、freeze、UI、审计、恢复入口；失败/unknown/running 保留分支和 checkpoint。空 diff 的同一分支代码也需修正。_composition_ok 当前将 not attempted 和 skipped 算 True，不能直接作为“已验证”或清理依据。无命令仍允许明确“已应用但未验证”的轻量工作流，清理需独立、明确契约；验证失败默认保留供修改，有明确请求且安全才 rollback_on_verify_fail。
5. to_thread 取消时，mutation 尚未开始可拒绝；一旦写入启动，worker 必须完成有界结算或保存 pending/unknown，不能提前删 worktree。验证取消回收进程；避免 event loop 等线程、线程同步等主 loop 死锁。

AT-F2：失败 + cleanup=True、空 diff + failure、不配置/skip/unknown、checkpoint 异常（字节不变）、双线程/双进程 apply、Git 部分写入注入/ENOSPC/中断、rollback 成功与失败、外部并发文件变化、原 index/staged/unstaged/untracked、重启幂等、取消期间不误删。既有正常 apply/check_only 的行为不回退。

## 5. F3：Windows 句柄、标签、进程和编码（P0/P1）

源码：sandbox_windows_exec.py:457–530、1033–1060、1148–1203；process_runtime.py:17–67；tools.py 的 _spawn_command/_run_command，toolchain/runner.py、background.py。沿用 0033 的 W01/W02/W03，不重复建立平台框架。

动态 A：输入两行 raw bytes，首行为 UTF-8 “你好”，次行为 CP936 “拒绝访问”。整段 decode_process_output(is_windows=True, oem=cp936) 把首行错解为“浣犲ソ”，次行正常。基线后台增量 decoder 已有晚期切换 uncertain 提示，但不等价统一策略。

B：CreateProcessAsUserW 以 bInheritHandles=True、普通 STARTUPINFO，标准句柄被设可继承、没有 HANDLE_LIST，存在其他可继承句柄意外传递风险；不声称全部句柄实际被泄漏或已验证越权。沙箱已有 KILL_ON_JOB_CLOSE、挂起加入 Job 后 resume，应保留；普通 Windows/非沙箱启动缺同等所有权，taskkill 是 fallback。路径级 ACL/标签操作仍有重解析/名字竞态与 ACE 继承风险；W01 现记有效 IL 而非完整原 ACE。

F3-A（安全优先）：
- 用 STARTUPINFOEXW + PROC_THREAD_ATTRIBUTE_HANDLE_LIST、EXTENDED_STARTUPINFO_PRESENT 仅传合法 stdin/stdout/stderr，校验 API 返回值。控制句柄可继承属性、属性缓冲、句柄所有权及所有异常清理。保留子进程挂起→加入 owned Job→resume；失败拒绝启动而非退回不受限路径。参考 [Microsoft 句柄继承](https://learn.microsoft.com/en-us/windows/desktop/procthread/creating-processes)、[CreateProcessAsUserW](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-createprocessasuserw)、[UpdateProcThreadAttribute](https://learn.microsoft.com/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute)。
- 目录操作在授权边界检查原路径、祖先 reparse/junction、卷/目录 identity；研究 handle-based GetSecurityInfo/SetSecurityInfo。仅打开最终组件不跟随 symlink 不能自动保护祖先，SetSecurityInfo 继承传播亦需原生验证（[官方说明](https://learn.microsoft.com/en-us/windows/win32/api/Aclapi/nf-aclapi-setsecurityinfo)）。保留完整原标签掩码、继承标志、显式/隐式状态及恢复日志；不可安全恢复即拒绝。不要宣传“彻底消除 TOCTOU”或使用空 DACL/放宽访问退化。
- 对普通 Windows 进程若承诺 Job 管控，要在运行前完成加入 Job（启动后 attach 有竞态），支持实际环境的嵌套 Job 约束、失败明确降级/拒绝。超时、取消、洪泛、父进程异常、正常退出统一清理；Windows taskkill 仅作为有限备用，已退出/不明身份 PID 不盲杀。保持明确用户授权的后台长服务，不杀无关进程；不能确认退出/副作用结算要标 unknown。

F3-B（兼容性独立提交）：
- cmd 多行和引号的脆弱性有源码依据，未在原生环境直接复现。不要机械把所有命令改为 .cmd，批处理 %、FOR %%、errorlevel 等与命令行语义有差异；先建真实 cmd fixture。仅对可证明语义等价或明确选择脚本的命令用私有 temp_root、确定编码/换行、权限与清理。无法保真明确拒绝，绝不绕过 sandbox。
- 使用已有 TextCodec 薄层：整段命令输出按 byte line boundaries 解码可修上例；优先已知编码来源，UTF8→OEM 是启发式，逐行也不能保证同一行混合、UTF16 或字节交集正确。后台有界增量 decoder 保留跨 chunk、多字节与无换行限制；记录 source/encoding/uncertain/lossy，输出不完整/不可靠不算验证成功。用户工作区文件严格无损策略与显示容错分开，不自动转码。

AT-F3：原生 Windows 只继承标准句柄、无关夹具句柄不传递；独立 stdout/stderr；源目录更换、祖先 junction、原 ACE 精确恢复、crash 注入、父子重叠、NTFS 权限、非管理员及不同卷；Job 启动/取消/超时/洪泛/父退出/孙进程，终止结果可核验；cmd 含空格/中文/嵌套引号/多行；UTF8/CP936 混合分行、跨 chunk emoji、无效尾字节、超限。新安全专项不能用旧 Windows CI 盖章；先 W01 原生 fixture，再修改权限相关实现。

## 6. F4：评测事件协议与观测覆盖率（P1，真实评测阻断）

源码：evals/paired_benchmark.py:65–117、597–709、778–803、907、382–443；branch/engine.py:1434–1465、2204–2218；app/audit/events.py:637–690、aggregator.py:737–745。

直接解析器及策略提示仍使用 swarm_start/task_review 等旧名。但审计 fallback 已经处理 branch/*，因此不能说所有 branch 指标全为 0。实际通过 SessionStore 写入生产事件同字段形态（合成 JSONL，而非真实模型跑出来的日志）：

|输入|实际|正确结果|
|---|---|---|
|缺会话|subagents_spawned=0，worktree/swarm/verifier=False，single adherence=True|unknown/no_telemetry|
|branch/spawned 带 worktree_id + branch/reviewed|subagents=1，worktree=False，verifier=False，readonly adherence=True|计数可知；隔离与评审按事实分别识别，不能误判 readonly|

实施：
1. 以已有 branch 事件解释器/审计层为单一规则源；不要另起大统计框架。统一 schema version 与事件映射，明确 branch_id/child_id 去重、parent、role、worktree_id、reviewer_of、reviewed.invalid/approve/reran_checks、worktree/applied。发起工具不等于成功 spawn，worktree 分配不等于实际使用，verifier 命名不等于独立验收完成。
2. 策略模板迁移到真实 branch_spawn / branch_review 和现有 worktree 工具；旧 strategy ID 若对应的语义已改变，要区分 strategy schema 和 observer version，保留 legacy 显式映射，不把旧 swarm 与新 branch 当同一实验处理组。双写事件去重。
3. 会话缺失、空/损坏/半截 JSONL、缺 turn 闭合、来源不可信或者旧 schema 关键字段不足，输出 unknown，而非 0/False。adherence 采用 compliant/non_compliant/unknown 或 bool|None；汇总单列 known/attempts 覆盖率、unknown 数；合规率分母只含可判定记录；总任务成功率含全部尝试。不能用 observed=默认空对象补造策略符合。
4. fingerprint 固定代码 SHA、策略语义、任务集、模型/provider、参数/权限、环境及可比性字段，保留真实失败尝试成本、cache_reported 和覆盖率。fake smoke 明确 synthetic。真实 paired benchmark 在 F4/F5/F6 落稳、模型与预算经用户确认后再运行。

AT-F4：当前事件 schema 的只读、隔离 worktree、独立评审、失败 spawn 与 invalid review；重放/实时一致、去重、旧事件兼容、缺/坏/空/截断日志、unknown 不计合规、各组可比性检查；实际 SessionStore 写读链路和真实新日志 fixture。修复前暂停依据现有 paired benchmark 做策略优劣排名。

## 7. F5：尾报告洗白及交付门禁（提升 P0）

源码：agent/verification/claims.py:55–68、75–126；gate.py:29–115；agent/loop.py:1639–1712、3238–3254、5601；verification/models.py:206–238；session.py:528、849–851；app/audit/verification.py:350+。

实测 A：同版本 v1、changed_files=["a.py"]，pytest.failed → ruff.passed；最终回复 All tests passed。evaluate_claim_check 得 confirmed/verified_passed；evaluate_delivery_gate 得 publish/passed。不是只影响统计，实时门禁纯函数也有相同问题。另外 _should_block_unverified_claim 在 last_verify_at>=last_edit_at 时直接放行，这是明确调用链风险 B，需核实该变量代表尝试还是已通过；不能把“做过检查”当通过。

实施意见：
- 建立**一个验证 evidence reducer**，claims 与 gate 调用同一聚合规则；现成 VerificationReport、ToolExecMeta、snapshot 和报告引用为输入，不新建第二套独立状态所有者。宣称识别区分 test/lint/type/build/general，支持多域、全部与部分范围、否定/引用；自然语言只是检测待验证宣称，不是事实来源。
- 同一检查域与执行范围（工具、实际命令/测试集、配置/环境、scope）、报告版本和 evidence refs 为聚合键；以验证开始/结束源快照和最近真实编辑对应，验证过程中源码发生变更即 stale/unknown。当前 workspace_version 不应只用 HEAD、时间戳或会话文字证明工作区一致。旧报告缺范围、版本或执行完整性 => unknown，不推定覆盖。
- 当前版未解决失败同域优先于其他域成功。完全同域同范围的完整复跑才能覆盖失败；全量失败后某个单测通过不等于全量通过；旧版本失败在新版本没有完整重验时不说“当前必然仍失败”，但报告 insufficient 并保留未结算事实。required_checks 来自真实任务/项目配置，而非永远空元组；用户明确不跑、纯问答/文档可以不适用，但明确宣称测试通过仍需证据。
- 删除/调整 loop 的 timestamp 免检短路，复用 reducer；enforce 只在确实有成功宣称且证据不足时提示有界补验，仍未通过允许如实交付失败、未知及原因，不令模型无限重试。报告引用既保留失败也保留覆盖证据，别仅引用最后 5 件。保持历史 schema 兼容，旧 audit 判定附版本、不可追溯的旧数据不伪造确认。

|验收用例|预期|
|---|---|
|pytest failed → Ruff passed → All tests passed|false_positive / block_success|
|只有 Ruff passed → All tests passed|insufficient / scope_mismatch|
|全量 pytest failed → 单项 pytest pass → 全量宣称|未解决，拒绝确认|
|同版同范围完整复跑通过且无其他必跑失败|confirmed / publish|
|编辑后旧报告、验证中变化、输出截断、pending/cancelled|stale/insufficient，不确认|
|“Ruff 通过，pytest 失败”|窄域真实结论允许，不能宣传全部通过|
|纯问答却声称测试通过|无证据，不认定通过|
|明确跳过测试并如实说明|not_applicable/未验证，非 confirmed|

AT-F5：reducer 单测、Agent 完整入口、audit replay 同 evidence snapshot 得到一致结果，必跑域、过期版、Scope、取消/截断、失败复跑与诚实失败发布。不要用新增正则独立编造事实；先修 reducer，再优化宣称解析。

## 8. F6：结构化验收默认和实际证据（P1）

源码：config.py:79、518、2685–2689；loop.py:1196、1352、2009；branch/engine.py:563、2129–2178；branch/schemas.py:112–125。

实际 A：有 acceptance_items=[a1]，默认 require_review_items=False，submit_review(approve=True) 返回 approve=True/items=[]。将 require_review_items=True 后提交 a1 verdict=pass、evidence="" 仍 approve=True。这是补充发现。单纯默认改 True 不等于举证可信。

实施：统一配置、默认构造值及传递所有入口。只有确有结构化条目时对 approve=True 强制逐项覆盖、禁止重复/未知 ID、所有必需项 pass（含 non_goal），且证据非空、有具体检查定位/引用、版本匹配。模型生成“OK”字符串不能作为自动证明。approve=False 需可执行反馈，但不能因证据尚不齐全而禁止拒绝；此时明确未核验与缺项。自然语言验收不强行生成空列表。保留明确 XSGENT_BRANCH_REQUIRE_REVIEW_ITEMS=false 兼容策略，记录 waived / 实际未举证，不记作全量结构化通过。

AT-F6：默认空 items 拒 approve，空白 evidence、无效引用/旧版本拒，通过/失败/unverifiable/non_goal、缺项/重复/未知、无结构条目轻量验收、明确兼容关闭、重启和审计。F5 与 F6 共用现有验证证据/引用，不另造评审器。

## 9. F7：OpenAI 兼容流式协议（P1）

源码：llm.py:129–186、248–264、1442–1548、1550–1610。以下全部为假 SDK/合成 chunk，无 HTTP 网络调用、无模型费用。

|输入|实际结果|
|---|---|
|网关明确拒绝 stream_options（400）|一次请求后 LLMError，无退化|
|同 index/id 重复完整 function.name=read_file|read_fileread_file|
|index=None 与合法 index=0 同轮|TypeError，sorted(None,int)|
|前一 usage prompt=100,cached=20；后块 prompt=None,completion=8,total=108|最终 prompt=0、cached=0、cache_reported=False，completion=8、total=108|

同 index 新 id 覆盖、arguments 继续拼接的风险可由源码直接确认，尚未单独运行实例。流失败、中断、参数降级、实际用量本是不同机制，不混合改。

F7-A：在 _stream_once 请求建立失败阶段，对明确 400 且报错定位为 stream_options/include_usage 的可选参数做一次退化；同理既有 parallel_tool_calls/reasoning_content 仅在明确可降级时退化，避免泛 400 剥离不相干字段。重试预算按实际待剥离参数数量（首发+最多三次不同字段）且计入 attempt/param_fallback telemetry；缓存按实际 provider/API route/model/能力语义，不用跨 provider 全局开关让支持 usage 的系统也永久丢数据。401、429、invalid tools 等不能误退化；不删除用户指定 response_format/严格 JSON、权限或工具语义。若已产出可见副作用或工具调用，禁止盲目重发同轮。

F7-B：将纯组装函数收口到独立小对象或函数（不新建协议层）。优先 stable index + call_id，index 缺失只在一个明确可匹配 slot 或同 id 有唯一映射时接受，否则协议错误 fail-closed；同 index 出现新 id 必须判歧义/不一致，不默默覆盖和拼接。完整 name 重复按已知同 slot 去重；支持合法 name 分片与真实存在工具名验证，不能简单用任意前缀判为重复。arguments 按 delta 契约拼接，大小/数量有界；若网关发送累积全量而非 delta，只对明确 adapter/协议支持，不能猜测截断。TurnComplete 前验证 name、唯一 call ID、JSON 结构与 complete state；异常不执行半截调用，保持工具历史配对和 stream.close 可靠。

F7-C：先对原始 usage 字段区分 absent/None 和真实 0，再按 provider 的累计/终值语义合并；不将累积 chunk 相加、不覆盖已知数据为空，不拿无上报缓存当真实零，保留 cache coverage；冲突和不可判定标不完整。现有 TokenUsage.__add__ 用于不同模型调用累计，不可拿来拼同一次 usage。真实流中不可推断的 provider 要靠 adapter 与测试明示契约。

AT-F7：单字段/三字段连续 400 退化、无关 400/401/429、不同 model route 不串缓存、strict schema 保持、重复完整名称/合法拆词/交错多个 call/id/index 缺失或冲突、截断 JSON 与 stream cancel、usage 分块 None/0/累计 final、缺 cache 字段、一次调用只产生一份用量、关闭流及费用统计；现有 test_llm.py 的正常 split tool call 和 parallel fallback 全保留。

## 10. F8：异步 I/O 与事件循环（P1）

源代码 AST 静态扫描结果表明原报告“仅 11 处”的数量不可视为完备：同步 Git 经 Repo.run、同步函数内部的递归 copy、CPU 解析也会阻塞。另一方面 worktrees.py:1387–1437 的 list/status/diff/rm 已 await asyncio.to_thread，apply_worktree_with_policy:1371–1374 也 offload；因此不能重复修改这些已经迁移的入口。需注意其取消语义见 F2。

|确切位置（基准行号）|实际同步调用|
|---|---|
|toolchain/mutation.py:498,522,523–527,541,568–569|原文件读、mkdir、open_repo/协作 Git、整树副本、写 mutant、rmtree、复读|
|diffprobe.py:369–371,417,538,550|目录/输入文件/清理|
|bisect.py:258,302,317,333,337,454–459|同步 Git、目录清理|
|ddmin.py:343–345,367|输入文件创建/删除|
|lsp/client.py:105–106,263,265|日志目录、日志打开、resolve/read_text|
|symbols/tools.py:143,223|read_text、路径检查|
|merge_queue.py:1209–1284,1386–1387,1423|repo/target、_build_combo 同步 Git、cleanup、update-ref|
|queue_tools.py:274–290,310–321,342–359,368–375|队列 load/enqueue/status/deliver 含同步 Git|

实际 A：在临时队列 fixture 通过真实 _merge_queue_status_handler，给 Repo.run 注入每次 60ms 的阻塞，另起 10ms 心跳；观察最大间隔 82ms。证明同步调用确实运行在事件循环线程而不是仅“源码看着慢”；这是故障注入延迟，不是生产平均时延。

实施顺序：
1. 优先整个工作区复制/清理、subprocess.run/Repo.run、较大文件读取；同一同步操作单元封装成 await asyncio.to_thread 同时保留现有沙箱/权限/路径校验、结果结构。避免把每个简单属性/字符串 .replace/异步 runner.run 都迁入线程；对于异步手段已有的子进程直接 await。
2. merge_queue 的 mutation 必须先完成 F1/F2 的互斥、状态事务、取消结算。可以把同步阶段（freeze snapshot、_build_combo、_cleanup、save）分别 offload；runner.run 保持事件循环，不能整个 async method 扔给线程并在新 loop 中随意重新运行。
3. 限制线程池并发、I/O 上限、长任务 deadline，取消不能直接遗忘仍在运行的 worker。保留 ContextVar、telemetry、工作区权限；线程只做已经授权的操作。文件读也遵循已有 size/special-file/encoding 契约，不为 offload 放开资源限制。
4. AST 防回归使用可审阅的精确 pattern（subprocess.run、time.sleep、shutil.rmtree/copytree、明确 Path.read_bytes/write_text 等），不能只以方法名一刀切（str.replace、async runner.run 正常）。扫描时不把 async 函数内部定义但在线程执行的同步 helper 错算，已知小 stat/resolve 允许带书面理由的 allowlist，数量逐步收敛。对间接调用靠 heartbeat/真实延迟测试补盲区。

AT-F8：slow Git/copy/read 注入下 10ms 心跳不随注入同步阻塞（做相对比较，避免 CI 绝对毫秒脆弱阈值）；取消/timeout/ENOSPC/清理异常后报告和文件状态一致；线程池上限、权限不泄漏、多个工作区并发、真实 TUI/web 仍可取消与交互；AST 对新直接阻塞报错、不误伤现有 to_thread。先减重复实现，不引入 Redux 式新事件系统或大型调度器。

## 11. F9：/goal 跨轮进度、证据和混合验收（P2）

源码：goal.py:32、89–122、326–357；loop.py:3216–3358、3694；compaction.py:179–204。RepeatGuard 在每个 _run_round 新建；外层已有无工具时停止、goal_max_rounds、Token budget 规则。check_command 分支与 judge 分支互斥是刻意的 check-only 契约，现有 test_goal.py:957+ 明确定义，不能静默变更。

动态 A：
- 假主模型在 3 个目标轮次完全重复 read_file(a.txt)，文件内容始终 same；假 judge 每次 not_met/unchanged。实际执行 3 次目标评估、6 次主模型调用、3 次 judge，到达轮次上限才停，状态 active。证明可有界空转；不等于无限循环。
- render_transcript 6000 token，前序独有证据后接 100 条长消息，实际 early_evidence 丢失、最新 late99 保留；评估输入没有确定性事实头，早期证据可能被裁剪。未证明真实 judge 一定误判。

实施：
1. 优先扩展既有 RepeatGuard 或目标控制中的小型进度状态，以 goal_id 隔离，跨自动续跑轮次跟踪最近 action/output 指纹、工作区实际变更、验证结果/范围、分支/任务状态有效推进、用户新输入。连续 N=2 无变更且无可靠进展仅为初始建议；只读调研、等待远端、合法长后台任务可以有进展，不按“0 写文件”一刀切。明确输出 pause_reason=no_progress、使用量、可继续方式；不能标 complete/impossible。旧会话重启保持状态版本兼容；用户主动继续可重置止损窗口但不重置累计预算。
2. judge prompt 在 transcript 之前注入有界 facts：本目标实际变更路径/摘要、有效版本、最近结构化验证 report 与 exit/status、待完成或失败/unknown 项、工具副作用完整性。事实取自已有文件状态、验证报告、分支状态/事件，不能从模型文字抽取“已完成”作为事实；只读工程可使用证据引用。避免全仓 git diff 每轮成本、文件内容和凭据泄露，按需要取样，版本变化后 invalidate。保留目标文本与证据来源区分，截断可见且不凭摘要补造结论。
3. 在 GoalState 新增可选 verify_mode（legacy 缺字段按当前语义，还原旧 --check 即 check-only；无 check 即 llm-only）；显式 check-then-llm 才先执行同一受控 runner，失败/unknown 不问 judge 判成功，退出 0 后再评语义覆盖。check-only 仍零评估模型费用；模式和预算通过 CLI/TUI/web/session replay 一致传递。不要引入 LLM 自动决定权限或临时上调 budget。
4. 预算是软停止点，调用本身可超额；有硬预算要求需在请求前估算并依 provider 限制。统计包含 judge/cancelled/失败尝试与 compression；保留已达到轮次、用户明确停止、工具审批的边界。

AT-F9：相同读输出无进展 N 轮即暂停；读新事实/子任务推进/合法等待继续；相同命令但真实验证版本变化不误阻；重启/替换目标/主动继续、Token 预算及取消。长 transcript 早期测试事实仍在 facts（带证据版本/unknown）；check-only 不调用 judge，check-then-llm 失败短路、成功复核、未知禁止 complete；无 check 的旧行为兼容。

## 12. F10：核心复杂度评估与减法（P2，条件性）

AST 与实际源文件测量：

|模块/函数|行数|参数|
|---|---:|---:|
|agent/loop.py|6669|—|
|Agent.__init__（1159–1489）|331|88 含 self，即 87 不含 self|
|_run_round（3637–4278）|642|7 含 self|
|_run_branch_turn（2141–2702）|562|6 含 self|
|agent/branch/engine.py|3512|BranchEngine.__init__ 24 含 self|
|web/server.py:create_app（211–1132）|922|3|

体量属实，但不能以“大文件”独立评价缺陷，宏内核式内部受控耦合可能恰当。真正指标：状态责任重复、难以独立测试、关键路径传播、修改波及消费者、发生过的故障、调用成本。引入更多 Coordinator、DI、抽象基类可能增加 Harness 心智负担，尤其在 F1–F9 尚未稳定时。

建议 F10 不列为阻塞发布的大批重构：
- 先删除无人使用的适配器/重复协议/旧策略提示和重复判断（有调用图、测试证据）。F4、F5、F7、F8 已提供最自然的小边界，优先把新规则实现为纯函数或已有模块内部小对象。
- 构造器先统计 87 参数由谁传入，区分静态 Settings、不可选依赖、回调、测试注入。仅对确有重复参数组迁移不可变值对象；保留既有 keyword-only 构造入口兼容层，逐步迁移调用点，非必要不造三层 Config→Dependencies→Callbacks 包装。配置单一来源，禁止在对象与 Settings 中各存一份可变状态。
- 仅把可独立表述契约的子域（验证 reducer，随后 GoalController，Branch review adjudication/mailbox）提取，优先同模块小纯函数。_run_round、_run_branch_turn 共享生命周期状态，先测试事件/顺序，再小步移动；不追求所有业务“正交”或拆成微服务。
- Web create_app 可按已存在 URL 边界逐步拆路由注册（auth/session/文件/审计），不改变 auth、生命周期、websocket 顺序、端点、响应 schema。禁止为了“缩行数”把一堆共享捕获参数转成隐藏 global。
- 每次重构都要求兼容性测试、差异可读、净复杂度下降或明确责任边界与覆盖改善；没有收益停止。禁止新增通用 PlatformAdapter、VFS、RPC、调度服务、DI 框架。

AT-F10：公开 CLI/tool schema/持久化事件/API 路由不变，prompt snapshot 字节稳定（非有意改动），并发/取消/branch 生命周期、Web auth 和 WebSocket 协议、真实资源与性能基线。不在同一提交混入行为修复和重命名/搬迁，便于回归定位。

## 13. 四 PR 实施书（修改后的可交付拆分）

以下为用户原四批方案的实际落地分支计划；PR1 与 PR2 优先，对 F3 的高风险原生部分进行专项子提交，从而避免耦合发布风险。PR 指逻辑批次，具体提交可独立 review。F10 不是一口气重写的承诺，而是验收后按实际需求选择。

|批次|具体提交顺序|依赖|退出标准|禁止事项|
|---|---|---|---|---|
| G0 | 归因环境、建立原生 CI；冻结基准 SHA 与失败清单 | 无 | 原生全绿，隔离环境能力明确 | 泛 skip，弱化测试 |
| PR1-A | F1 组合集合严格拦截+缺证据 fail-closed；F2 checkpoint、清理、状态 | G0 | AT-F1/F2 关键回归；默认走安全路径 | 同时实现复杂子集调度、自动 reset |
| PR1-B | F1 intent/recovery，F2 跨进程锁/取消/恢复；F3-A 原生安全专项 | PR1-A；F3 需实际 Windows | 状态与实际副作用一致、原生测试覆盖 | 用本地 mock 冒充 ACL/Job 实证 |
| PR2 | F5 聚合和门禁（优先），F6 默认举证，F4 观测与 schema | G0；可和 PR1-B 独立 | AT-F4/F5/F6；同一报告实时与回放一致 | 旧日志默认合规、扩大宣称 |
| PR3 | F7-A/B/C，F8 重 I/O、队列异步阶段，F3-B 编码/shell | F1/F2 的结算契约 | AT-F7/F8/F3-B | 非白名单句柄、盲重试、线程后台写无结算 |
| PR4 | F9 目标进度和 facts、混合验收；F10 按收益逐步抽离 | PR1–3 | AT-F9；若拆分逐步过全量 | 核心大重写、不必要新抽象 |

**F1 子集二期条件：** 先完成选择性交付止血、组合凭据与幂等恢复；只有产品明确需求才进入独立子集重建 PR，不阻碍一期安全发布。
**F3 特殊条件：** 保留 0033 §1.3 的“未完成”声明，原生权限/身份/Job/崩溃专项未通过不得宣称沙箱已完整安全。
**真实模型评测条件：** F4/F5 的真实遥测和可信成功证据已具备以后，再用冻结前/后 SHA，同模型/参数/任务/权限/环境，交替配对，每任务多次，统计所有尝试成功率、真实费用、耗时、失败分类、观察覆盖率。预算未获批准前只跑假模型和 dry-run。
**停止条件：** P0 不变量均达到回归和原生门禁；P1 缺陷有明确结论及覆盖（不支持能力诚实降级），P2 只有可复现空转或维护痛点才继续。不要为多平台接口采取层层转译、复制状态或凭空新增能力。

### 13.1 优先级与提交验收责任

|验收编号|验证场景|关键断言|门禁|
|---|---|---|---|
| AT-F1-01 | Alpha/Beta 组合通过仅选 Alpha | 两种交付模式均 blocked 或重验的新子集树，未选文件不出现 | P0 |
| AT-F1-02 | 缺失/篡改 round 与目标 HEAD 变化 | 无通过报告、不得合并 | P0 |
| AT-F1-03 | Git 成功、队列保存失败/重启 | 幂等确认真实 HEAD，不重复交付、不丢状态 | P0 |
| AT-F2-01 | checkpoint 失败 | 未写文件、原因可定位 | P0 |
| AT-F2-02 | verify failed/unknown + cleanup | 分支、checkpoint 保留，不能称 merged verified | P0 |
| AT-F2-03 | 外部修改、部分写、回滚失败、并发、取消 | 只操作自有变更，明确残留，不覆盖用户工作 | P0 |
| AT-F3-01 | 原生句柄白名单/Job | 仅必要句柄，生命周期结果可确认 | P0 Windows |
| AT-F3-02 | ACL/IL 原始状态与崩溃 | 真实目录身份、可恢复或诚实拒绝 | P0 Windows |
| AT-F3-03 | cmd/混合编码/跨 chunk | 正常保真，降级有标识，不破坏沙箱 | P1 Windows |
| AT-F4-01 | 当前 branch/worktree/review 事件 | 实际执行分类正确 | P1 |
| AT-F4-02 | 空、损坏、不完整、旧 JSONL | unknown，有覆盖统计，不假合规 | P1 |
| AT-F5-01 | pytest failed + Ruff pass | 不确认测试通过，实时门禁与审计一致 | P0 |
| AT-F5-02 | 当前版复跑、失效版、范围变化、诚实失败 | 证据及成功宣称一致 | P0 |
| AT-F6-01 | 结构化空 items/evidence/旧版本 | 默认拒 approve；自然语言轻量继续 | P1 |
| AT-F7-01 | 400 参数退化和各 route | 有界，不错误屏蔽其它错误，不丢语义 | P1 |
| AT-F7-02 | delta 交错/缺 index/重复 name/usage | 严格组装，不执行歧义工具，Token 保真 | P1 |
| AT-F8-01 | 心跳、slow git、copy、cancel | 不同步阻塞；变更最终可结算 | P1 |
| AT-F9-01 | 只读重复、真实进展、重启、预算 | 停止空转，不误停止有效推进 | P2 |
| AT-F9-02 | 早期证据、check-only vs check-then-llm | 明确选择、事实不因截断消失 | P2 |
| AT-F10-01 | 提取模块时旧 API/schema/prompt | 行为相同、有覆盖收益、净复杂度可判断 | 条件 |

### 13.2 逐 PR 审核记录模板

每个提交/PR 的审核结论必须附：

- 编号 / 基准 SHA / 候选 SHA / 修改文件 / 是否涉及安全或持久化 schema；
- 可复现输入、当前行为、期望行为、所修不变量；
- 旧行为兼容/迁移方法、明确不做什么；
- 定向测试、全量 CI 与实际原生平台结果及跳过原因；不确定项；
- 副作用/状态变更、恢复策略、用户及模型审批边界；
- 验收条目 ID 与证据（测试名、CI URL、快照或可复现命令），状态 passed/failed/unknown/not_run；
- 净增减行数仅作辅助信息；确认是否重复造规则、状态机或适配器。
- 审核通过后才推送，若跨平台 CI 失败继续归因修复，不以删除断言处理。不能证明符合条件的子系统保留明确限制，而不是标“完成”。

## 14. 本次复现清单与可重复执行说明

随报告另附[审计探针文件（ZIP，含脚本和实测输出）](assets/0034-f1-f10-audit-probes.zip)（不作为生产 patch），从基准仓库根目录执行，要求已安装 dev 依赖。探针只调用现有测试 fixture 和生产函数，创建一次性临时仓库与合成数据。以下是本次已观察的精简输出：

|ID|观察到的输出|
|---|---|
|F1|round_passed=true; patch_ready=true; patch_beta=true; reported_tasks=[alpha]; merge_mode=merge; beta_exists=true; reloaded={alpha:delivered,beta:passed}|
|F1_missing_round|ready=true; passed=true; round=null; checks=[]|
|F2_cleanup|result_ok=false; status=failed; cleaned=true; record_state=merged; branch_present=false|
|F2_checkpoint|applied=true; checkpoint=null|
|F3_decode|UTF8 你好被解为浣犲ソ，OEM 拒绝访问正确|
|F4_missing|全默认零/False; single adherence=true|
|F4_branch|subagents=1; worktree=false; verifier=false; readonly adherence=true|
|F5|claim confirmed/verified_passed; gate publish/passed|
|F6|default=false; approve=true; items=[]|
|F6_blank_evidence|强制 items 时 approve=true; evidence=""|
|F7_duplicate|read_fileread_file|
|F7_none_index|TypeError: '<' not supported between instances of 'int' and 'NoneType'|
|F7_400|LLMError; requests=1|
|F7_usage|prompt=0; completion=8; total=108; cached=0; cache_reported=false|
|F8_queue_heartbeat|注入每次 Git latency=60ms; max_gap=82ms|
|F9_repeat|rounds=3; main_calls=6; judge_calls=3; status=active; limit_notice=true|
|F9_transcript|early_evidence_present=false; late_present=true|
|F10|源文件/方法参数及行数如第12节，AST 统计|

**这些输出是缺陷存在的证据，不代表已修复。** 修复后同样输入须产生前文验收规定的新结果。部分动态 fixture（例如原生句柄、路径竞态和真实 Windows ACL）尚未执行，已明确区分。本报告在同一 master 基准上编制，供下一轮 patch 与 0033 手册合并时引用；建议以 F1-A、F2-A 的最小修复作为首轮实施，不要先拆 loop.py。

## 15. 整改补丁复审与收口记录（2026-12-29）

本轮收到基于 0034 的综合整改候选，在原始候选上追加复审修复：

- F1：拒绝未经同轮验收的子集、缺失轮次及不一致候选；入队、验收、交付使用同一队列事务锁，忙时明确拒绝，不能以旧状态覆盖并发更新。交付意图在 Git 操作前持久化，恢复时核对同一轮次及候选/应用提交集合；HEAD 来源不确定时保留现场，不自动 reset。新增并发入队与快进后恢复回归。
- F2：checkpoint 默认 fail-closed，操作凭据在写入前落盘；验证失败保留分支。Git apply 失败后仅对账改动路径和暂存区；不能证明为本操作造成的变化不得恢复或删除，标记 recovery_required。取消等待后台 Git 状态结算。保留用户暂存和外部并发编辑的回归。
- F3：标准输入输出使用明确的 Win32 句柄继承白名单，缺失流使用 NUL，API 失败拒绝启动；混合编码按行回退。新增真实 Windows helper 额外句柄不得传入受限子进程的测试。精确 ACL/SACL 恢复、祖先目录句柄级竞态、复杂 cmd 语义和非沙箱子进程所有权仍须专项验收；不得将 Windows CI 的常规通过视为上述全部完成。
- F4：空日志/只有会话头标记 unknown；独立 reviewer 必须匹配派发目标且真实提交有效复验结果，不能根据自评、角色名字或调用工具推断。保留旧日志格式识别，但旧日志缺证据不得认定独立验收符合策略。
- F5：共享证据归约器按检查域、覆盖范围和版本处理；未指定范围的历史报告不默认全量，局部 pytest 不能清除全量失败，通用命令不能证明测试通过。明确全部测试宣称需有全量证据；Shell 的真实验证成功/失败均进入证据记录，不能只看最后成功时间戳。实时门禁和审计回放传递同一宣称范围。
- F6：结构化条目默认逐项审查，空白与空泛证据拒绝，遗留自然语言任务及显式豁免保留；任意自由文本并非独立机器举证，后续可按真实使用情况补充证据绑定。
- F7：流式参数降级按路由处理，工具调用分片组装、usage 增量合并；截断或非法 JSON 不产出工具调用，维持既有有界重试且已有可见内容不重试。
- F8：已明确的阻塞操作迁移到线程，合并队列状态锁保证事务期间不发生静默覆盖；阻塞检测以精准调用及心跳回归为主。
- F9：增加跨轮进展判断与有限事实头；`/goal <条件> --verify-mode check-then-llm --check "<命令>"` 可选确定性检查后语义复核，既有 `--check` 行为不变。
- F10：暂不大规模抽离内部控制器，优先保证本次行为契约稳定；后续以维护收益和实际测量为依据。

对应回归：`tests/test_0034_remediation.py`（含独立复审所发现的并发丢任务、错误回滚、范围洗白、遥测、工具 JSON、目标命令等反例），以及现有控制器、请求预算、验收与真实 Windows 沙箱测试。当地受限容器的 IPC 和临时 Git 根差异不得通过删测试、篡改产品语义来绕开；最终以对应提交 CI 和相应平台原生测试记录为准。
