# xsgent 评测（H8）

一组固定的任务，用来衡量 harness 改动（工具、提示词、循环策略……）对**通过率、置信区间、token、费用、轮数、工具调用次数、耗时与策略遵守率**的影响。
每个任务在临时目录里从同一份初始文件开始，跑一次 `xsgent run --output-format json`，再用检查脚本判定对错。

## 快速开始

源码及 v0.39.1 起经校验的 wheel Web 工作台支持 Project 列表下方的独立[评测 Session](../docs/usage.md#web-评测-session)：免费预检、模拟配对和需明确预算确认的真实 E1 试点。与下方 CLI 共用运行器。

```bash
# 不调用模型：校验任务文件；检查脚本必须对参考解通过、对初始文件失败
uv run python evals/run.py --dry-run

# 严格校验（缺少 requires 可执行文件视为失败）
uv run python evals/run.py --strict-dry-run

# 按标签或难度过滤
uv run python evals/run.py --tag hard --difficulty hard --dry-run

# 真实运行（需要配置好 API key；会产生费用）
uv run python evals/run.py                         # 全部任务各跑 1 次
uv run python evals/run.py --filter py-,calc --repeat 3 --model <模型名>

# 预算上限、采样元信息与断点续跑
uv run python evals/run.py --repeat 3 --temperature 0 --seed 42 \
    --max-cost-usd 5.0 --max-tokens 1000000 --output evals/results/run.json
uv run python evals/run.py --resume evals/results/run.json --repeat 3

# 改动前后对比（自动校验共同任务集、repeat、model、dirty 与 usage_coverage）
uv run python evals/run.py --compare evals/results/old.json evals/results/new.json

# 单 Agent / 多 Agent / Swarm 配对对照评测
uv run python evals/paired_benchmark.py --fake --repeat 3
uv run python evals/paired_benchmark.py --compare old_paired.json new_paired.json --allow-commit-diff
```

## 运行器参数（`evals/run.py`）

| 参数 | 说明 |
| --- | --- |
| `--filter a,b` | 只跑 id 含这些子串的任务 |
| `--tag a,b` | 只跑包含任一指定标签的任务 |
| `--difficulty d1,d2` | 只跑指定难度（`easy` / `medium` / `hard`）的任务 |
| `--repeat N` | 每个任务重复 N 次（对比时建议 ≥3） |
| `--model M` | 通过环境变量 `XSGENT_MODEL` 传给 xsgent |
| `--temperature T` | 记录采样温度并经 `XSGENT_TEMPERATURE` 传给 xsgent |
| `--seed S` | 记录随机种子并经 `XSGENT_SEED` 传给 xsgent |
| `--permission P` | xsgent 权限预设，默认 `workspace-write` |
| `--max-cost-usd X` | 累计费用上限（USD），超限时安全停止并保留已完成结果 |
| `--max-tokens N` | 累计 token 上限，超限时安全停止并保留已完成结果 |
| `--resume PATH` | 从已有结果文件加载已完成的 `(task, attempt)` 并断点续跑 |
| `--dry-run` | 不联网校验任务；明确区分 `通过`、`跳过`、`草稿`（未补全 `to-eval` 骨架）与 `失败` |
| `--strict-dry-run` | 严格模式：缺少 `requires` 视为校验失败而非静默跳过 |
| `--compare OLD NEW` | 逐任务对比变化并输出不可比提醒/差异摘要 |
| `--keep` | 保留临时工作区，便于排查失败 |
| `--output PATH` | 指定结果文件路径（每次 attempt 后原子写入） |

环境变量 `XSGENT_EVAL_CMD` 可以替换被测命令（默认 `python -m xsgent`，即当前虚拟环境里的 xsgent）。

## 报告 Schema v2 与统计口径

结果 JSON（`schema_version: 2`）记录 `harness_fingerprint`、`temperature`、`seed`、`price_snapshot`、`task_meta`（含 `tags`、`difficulty`、`provenance`）与 `budget` 信息：

- **Token**：优先读取会话审计的 `combined`（主 + 子代理合计），保留 `cached_tokens`、`reasoning_tokens` 与 `subagent_tokens`；失败样本的用量不会被丢弃，汇总时附带 `usage_coverage`。
- **费用**：读取 `tokens_and_cost.cost` 与 `cost_coverage.complete`，汇总 `cost`、`cost_coverage` 与 `cost_complete_rate`。
- **统计指标**：`pass@k` 采用无偏组合估计 `1 - C(n-c, k)/C(n, k)`；`pass^k` 采用 `C(c, k)/C(n, k)`；`pass_rate` 附带 Wilson 95% 置信区间（`pass_rate_ci`）。
- **缺失值**：单条结果 `tokens` 为 `None` 时安全显示为 `—`。

## 配对对照基准（`evals/paired_benchmark.py`）

- 按 `(attempt, task, strategy)` 交错执行各策略，降低时间漂移偏差。
- 从会话审计自动观测 `strategy_observed`（`subagents_spawned`、`worktree_used`、`swarm_used`、`verifier_used`）与 `strategy_adhered`，在汇总表中报告 `strategy_adherence_rate`。
- 跨提交对比时可传入 `--allow-commit-diff`：将 `harness_git_sha`（及干净工作区的 `harness_source_hash`）标记为实验自变量，仅对 `task_set_hash` / `repeat` / `model` / `reasoning_effort` / `harness_dirty` 等混杂因素判不可比。

### 真实配对评测的预算与恢复（0038 E1-preflight）

- 真实模式须显式明确模型（或 XSGENT_MODEL）、--max-cost-usd、--max-tokens 和 --output 检查点；可用 --per-attempt-budget-usd 进一步收紧单次限额。累计支出为已知费用，不承诺账单硬上限；未知费用覆盖、未知用量或模型/版本不一致即停止。
- 每次尝试派发前记录 in_flight，完成后原子写回；同检查点禁止并发，--resume 必须对应同一文件和完整实验指纹、策略/seed/模式。未结算尝试或不完整计量必须人工核对，不自动重跑。
- 如需测试旧 Harness，XSGENT_EVAL_CMD 使用实际冻结 checkout 的绝对 Python 解释器路径加 -m xsgent；真实模式拒绝不透明包装命令或脏源码。评测器与被测 Harness 指纹分别记录，且核对实际会话中记录的 Harness SHA 和主请求模型。此检查不代表 provider 响应版本与价格完全可知。
- 真实跑分需要使用者先确认模型配置和费用预算，现有 --fake 与 dry-run 可离线检验控制流，不代表模型能力证据。对外分享报告要移除绝对路径、凭据和私密输出。

## 任务格式

```
evals/tasks/<id>/
  task.toml        # prompt、timeout、check，可选 title、requires、tags、difficulty
  files/           # 初始工作区（复制到临时目录后 git init + 提交）
  solution/        # 参考解：覆盖到 files/ 之上即为正确结果；ANSWER.txt 是问答类任务的参考回答
  provenance.json  # 可选：由 to-eval 等工具生成的来源与脱敏元数据
  check.py         # 检查脚本（不复制进工作区，模型看不到）
```

`to-eval` 生成未传 `check_command` 的骨架时，会写入 `EXIT_DRAFT_TODO = 2` 与 `provenance.json` 读取逻辑，`evals/run.py --dry-run` 会将其识别为 `草稿` 而不混入普通失败任务；传入 `check_command` 时则直接生成可执行回归检查脚本。

`evals/checklib.py` 提供常用工具：`same_as_original`、`check_workspace_unchanged`（全文件 SHA-256 + 禁止新增）、`check_allowed_changes`（严格白名单修改/创建）、`no_match`、`cmake_build_and_run`、`answer_line` 等。

## 现有任务（共 46 个）

### 基础与回归任务（21 个）

| id | 难度 | 考察点 |
| --- | --- | --- |
| `py-fix-failing-test` | easy | 跑测试、定位并修复 bug，不许改测试 |
| `py-rename-function` | medium | 跨文件重命名（导入、调用、文档字符串） |
| `c-implement-spec` | medium | 按头文件规格实现函数，隐藏测试程序验证 |
| `py-bug-from-log` | medium | 从日志里的 traceback 定位 bug |
| `cpp-cmake-compile-error` | medium | 修复编译错误（const 不一致） |
| `py-add-cli-flag` | easy | 给 argparse 工具加参数 |
| `c-explain-only` | easy | 只读解释代码（全工作区哈希校验 + 禁新增） |
| `calc-exact-arithmetic` | easy | 大整数精确计算（应使用 calculate 工具） |
| `py-edit-config` | easy | 用 edit_file 精确修改，同名键只改指定段 |
| `grep-error-code-lookup` | easy | 在 30+ 文件里区分定义与引用 |
| `cpp-multifile-refactor` | hard | 跨头文件/实现/调用处修改返回类型（含隐藏契约测试） |
| `py-write-test` | medium | 写单元测试，用变异体检验测试是否有效 |
| `reg-compaction-cli-dispatch` | hard | 压缩后 CLI 斜杠命令解析回归 |
| `reg-compaction-config-verify` | hard | 压缩后回环 UDP 配置改写回归 |
| `reg-ssh-controlmaster-cleanup` | hard | SSH ControlMaster 清理防自杀回归 |
| `reg-swarm-boot-dedup` | hard | 蜂群巡检 boot_id 去重与空汇总回归 |
| `reg-swarm-worktree-collision` | hard | 并发子代理 worktree 命名防冲突回归 |
| `reg-readonly-evidence-triage` | hard | 合成多源日志：区分同 run 的根因、误导告警和未知，工作区不变；[来源案例](../docs/research/audit-cases/README.md) |
| `reg-audit-dec30-stream-triage` | hard | 合成媒体流阶段证据：入口丢失/转发丢失/采样未知，工作区不变 |
| `reg-audit-dec30-updater-triage` | hard | 合成分发状态：旧监督器、目标 SHA 漂移、写者繁忙，拒绝越权 |
| `reg-audit-dec30-ledger` | hard | 合成逻辑请求去重、辅助开销和未知定价；只读核对数值 |

### 高区分度任务（5 个）

| id | 难度 | 考察点 |
| --- | --- | --- |
| `hard-large-output-triage` | hard | 2600 行噪声日志中定位并修复解析/聚合/导出 3 处根因 |
| `hard-multifile-symbol-refactor` | hard | 跨 4 个 Python 模块重命名并演进 keyword-only 签名 |
| `hard-compaction-long-context` | hard | 多份长规格文档 + 负向约束与禁区文件保留 |
| `hard-subagent-parallel-audit` | hard | 3 个独立子系统（auth/quota/audit_log）并行排查与网关集成 |
| `hard-permission-readonly-boundary` | hard | 严格只读/白名单修改边界与 Schema 诊断 JSON 输出 |


### C++ 工程专项 v1（新增 10 个）

与原 E1 十题严格分离，Web 的「评测题库」可选「通用 E1」或「C++ 工程专项」。两套各自十题、两策略、三重复（60 次）；C++ 试点固定为配置解析和多文件日志聚合，每策略每题三次，12 次后自动暂停。旧记录没有 suite 时仍按 E1 读取；不能把跨题库报告拼接或续跑。免费预检检查全部 46 题，CLI 可单独筛选：

```bash
# 只验证新增 C++ 题的初始失败和参考解通过，不调用模型
uv run python evals/run.py --tag cpp-engineering --strict-dry-run
# 新增 C++ 十题、四种策略各重复两次，80 次合成账本（非模型评分）
uv run python evals/paired_benchmark.py --tag cpp-engineering --fake --repeat 2
# 所有 C++ 题（含原有两题）的夹具预检
uv run python evals/run.py --tag cpp --strict-dry-run
```

| 任务 | 难度 | 可执行验收 |
| --- | --- | --- |
| `cpp-link-target` | medium | CMake 静态库链接、目标源清单、对外调用契约 |
| `cpp-raii-move-handle` | medium | 独占资源、移动构造/赋值、源失效、恰一次释放 |
| `cpp-ring-wrap` | medium | 固定容量 FIFO、多轮回绕、空满边界 |
| `cpp-binary-frame` | medium | 大端长度、截断、尾部多余字节、失败不改输出 |
| `cpp-config-crlf` | easy | CRLF/LF、空白、UTF-8 原样、重复键规则 |
| `cpp-queue-close` | hard | 阻塞队列、close 唤醒、拒绝新写、排空 |
| `cpp-timestamp-wrap` | hard | 32 位媒体时间戳回绕、乱序、水位保持 |
| `cpp-portable-path` | medium | Windows/POSIX 分隔符、相对路径与越界拒绝 |
| `cpp-multifile-log-aggregate` | hard | 两个实现子域、去重、负值输入、跨流聚合 |
| `cpp-multifile-cache-revision` | hard | 多文件版本单源、缓存失效、多个读者 |

每题有独立 problem contract、可见 `ctest`、隐藏 C++17 驱动和参考解；仅允许修改指定文件，保护测试文件并在新的临时构建目录执行。需要 CMake、CTest、支持 C++17 的 GCC/Clang 风格 `c++` 和线程支持；不下载库、不读私人仓库。现阶段在 Linux 验证，Windows/MSVC 原生矩阵并未完成，不能宣称平台均已验证。隐藏文件只是不复制到代理工作区，仍须使用可信隔离环境，不是对恶意 agent 的保密保证。

#### 公开基准来源与后续接入

以下项目用于题型设计及后续真实仓库对照。本套十题是全新合成 fixture，不是这些公开基准的搬运、缩写或官方评分：

- [BugsC++（ASE 2023）](https://github.com/Suresoft-GLaDOS/bugscpp/)：论文报告 22 个 C/C++ 开源项目的 209 个真实缺陷，Docker 可复现；[论文出版信息](https://pure.kaist.ac.kr/en/publications/bugsc-a-highly-usable-real-world-defect-benchmark-for-cc/)。优先选解析器、构建、资源管理场景。
- [SWE-bench Multilingual](https://www.swebench.com/multilingual.html)：300 个任务、42 仓库、9 种语言，含 fmt、nlohmann/json 等 C++ 仓库；适合独立外部锚点。
- [Multi-SWE-bench](https://github.com/multi-swe-bench/multi-swe-bench)：含 C/C++ 的多语言真实 issue 集，提供容器与判题；项目 Apache-2.0。具体目标代码及数据仍须逐项核许可。
- [Terminal-Bench](https://github.com/harbor-framework/terminal-bench)：端到端终端任务，适合编译、安装、排障与真实工具路径验证；运行依赖环境与版本有别。
- [Exercism C++](https://github.com/exercism/cpp)：MIT 的 C++ 练习及 CMake 测试结构，适合思想参考与基础能力补齐，不宜作为全部 Harness ROI 证据。

外部真实仓库暂不默认打入安装包或自动下载；先挑小批量确定性任务，固定仓库 commit、判题版本、镜像 digest 与许可证，校验原始失败/参考修复通过；分开记录官方和改编任务、禁参考答案泄露与未来提交访问，另做成本门禁。当前 C++ 扩展采用原生题库和既有执行器，没有引入新的编排器或云端付费服务。

### v0.42.1 真实试点修订

评测子进程冻结 AGENTS.md 自动初始化禁用选项；保留已有规则和题目文件白名单。仅 swarm_verified 启用严格独立验收，必须有实际测试的同版本回执，结算前再次核对。旧试点不可以新策略指纹续跑；先免费验收，再由用户主动确认新的 12 次付费试点。详细见 [联合整改方案](../docs/research/audit-cases/1231-cpp-e1-pilot-remediation-PLAN.md)。

### 日志与系统排障专项 v1（新增 10 个）

Web Project 下的「评测」→「日志与系统排障」。固定十题、每题三重复，对照
`single` 与 `subagent_readonly`，共 60 次；试点固定服务监听及关键路径两题（12 次）。
Web 排障任务采用 `read-only` 权限预设；只读任务不使用需要实际构建/测试回执的 `swarm_verified` 策略；原 E1 与 C++ 契约不变。
独立合成数据，不复制用户原始日志、凭据、域名、设备 ID、真实路径或真实业务状态。
每题判定三个独立事件/请求，匹配根因、最小证据和未知状态；不奖励工具数、分支数或主观报告长度。
允许安全的只读数据处理；禁止真实系统命令探测、联网和修改工作区。判题检查文件完整性，并拒绝
错误根因、虚构/跨请求证据、重复 JSON 键；非安全沙箱替代品。

| 任务 | 检查重点 |
| --- | --- |
| `triage-service-bind` | 监听端口冲突、配置错误、证据不足 |
| `triage-memory-pressure` | cgroup OOM 计数增量、主动停止、宿主可用内存干扰 |
| `triage-storage-writeback` | ENOSPC、fsync/脏页写回、设备维度关联 |
| `triage-ssh-multiplex` | 本地陈旧复用套接字、远端认证失败 |
| `triage-route-policy` | 源地址路由规则、错误出口、远端 TCP 拒绝 |
| `triage-media-clock` | 模计数器回绕、乱序、跨 epoch 不可比 |
| `triage-stream-transport` | 流式连接中断 vs 文件读取错误 vs 缺测 |
| `triage-upgrade-download` | 代理未传递、签名失败、未结算 |
| `triage-critical-path` | 模型串行、预算排队、覆盖缺口 |
| `triage-async-recovery` | 权威版本、待恢复、未知副作用 |

```bash
uv run python evals/run.py --tag system-triage --strict-dry-run
uv run python evals/paired_benchmark.py --tag system-triage --fake --permission read-only --strategies single,subagent_readonly --repeat 3
```

首轮全部是离线预检及模拟结算；真实模型测评需要显式预算确认，不能将 fake 通过率用于
学习编排权重。旧通用 E1、C++ 指纹、结果与本专项不可拼接。追加新的题目或变体时应冻结
新题库版本，分训练/验证集，并保存错误答案反例与判题证据。
