# 0006 对照成熟 harness 的差距补齐计划

日期：2026-12-21
状态：H1–H5 已实现；H10 部分完成；H6–H9、H10 其余待排期。
参照：Claude Code、Codex CLI 的公开行为（工具集、项目指令、循环护栏、无头模式）。

## 1. 背景

沙箱、审批、会话、压缩、子代理、MCP 已经比较完整；差距集中在**模型每轮直接用到的东西**
（工具粒度、系统提示词、项目上下文）和**长任务/自动化的可用性**（轮数上限、重试、无头输出）。
本计划按“对效果提升 / 改动成本”排序，每一条都有可验证的验收标准。

## 2. 条目

### H1 工具层（P0）

- [x] **H1.1 `read_file` 分页与行号**：新增 `offset`（1 起，默认 1）、`limit`（默认 2000 行）；
  输出 `cat -n` 风格行号（`{行号:>6}\t{内容}`），单行超过 2000 字符截断；
  文件还有剩余时在末尾提示下一页的 `offset`。
  验收：读 5000 行文件只返回前 2000 行并提示 `offset=2001`；`offset` 越界报错。
- [x] **H1.2 读写状态跟踪（防覆盖外部修改）**：注册表维护 `path → (mtime_ns, size)`；
  `read_file` / `write_file` / `edit_file` 成功后更新。对**已存在**文件：
  没读过就 `write_file` / `edit_file` → 拒绝并要求先读；读过但磁盘已变 → 拒绝并要求重读。
  新建文件不受限。验收：未读覆盖被拒；外部修改后编辑被拒；读后写成功。
- [x] **H1.3 `edit_file` 精确替换**：参数 `path`、`old_string`、`new_string`、`replace_all=false`
  （以及与 `write_file` 相同的升权字段）。`old_string` 必须出现且（非 `replace_all` 时）唯一，
  `old_string == new_string` 报错。返回替换次数与变更片段的 unified diff。沙箱语义与 `write_file` 一致。
  TUI 审批弹窗展示 diff。验收：唯一替换成功；0 次 / 多次匹配给出可操作的错误。
- [x] **H1.4 `grep` 与 `glob`**：只读工具，限制在工作区内（danger 除外）。
  `grep(pattern, path=".", glob=None, ignore_case=false, output_mode="files"|"content"|"count", context=0, head_limit=200)`：
  有 `rg` 用 `rg`，否则 Python 回退（跳过 `.git`、`node_modules`、`.venv` 等与二进制文件）。
  `glob(pattern, path=".")`：按修改时间倒序，最多 500 条。不走 shell、不过沙箱。
  验收：有/无 rg 两条路径都能搜到；越界路径被拒。
- [x] **H1.5 `todo_write` 任务清单**：整表覆盖式写入（`content`、`status`∈pending/in_progress/completed，
  最多一个 in_progress）；写入会话 JSONL（`todos` 事件），恢复会话后沿用；返回渲染后的清单。
  验收：状态校验；恢复会话后清单仍在。
- [x] **H1.6 符号级导航（C/C++、Python、HTML、CSS）**：按“函数 / 类 / 方法”取代码，省掉
  “grep 定位 → 猜范围 → read_file → 没读全再读”的来回。主要方向是 C/C++，所以 C/C++ 与 Python 一起做。
  - 解析后端（按文件后缀选择，统一成同一个“符号表”结构）：
    - C/C++（`.c .h .cc .cpp .cxx .hpp .hh .hxx .ipp .inl`）：`tree-sitter`（0.27，Python 绑定）+
      `tree-sitter-c`（0.24）+ `tree-sitter-cpp`（0.23）。纯语法解析，不需要编译环境或
      `compile_commands.json`，有预编译 wheel，体积小；惰性导入，不拖慢启动。
      识别：函数定义、类 / 结构体 / 联合 / 枚举、命名空间、类内方法与类外定义（`Foo::bar`）、
      模板（`template<...>` 一并算进范围）、头文件里的声明（标注为 decl）。
    - Python（`.py`）：标准库 `ast`，零依赖；装饰器算进范围。
  - `outline(path)`：列出符号、种类和行号范围（按缩进体现嵌套），几十个 token 看清结构。
  - `read_symbol(path, name)`：返回符号的完整源码（带行号）。支持限定名
    （`ns::Foo::bar`、`Foo::bar`、`Agent._run_round`）；重载 / 同名多个时列出候选（带签名和行号）
    让模型选，可用 `line` 参数消歧。读取同样计入 H1.2 的读写状态跟踪。
  - `find_symbol(name)`：在工作区里找定义位置（C/C++ 区分定义与声明），不会匹配注释和字符串；
    先用 rg 按名字粗筛文件，再解析候选文件。
  - 工具描述与系统提示词写明“定位函数/类时优先 outline / read_symbol”。
  - 已知局限（语法级）：宏展开生成的函数、`#ifdef` 两个分支都会出现、复杂模板偏特化可能识别不全；
    这些情况回退到 grep + read_file。
  验收：C++ 的命名空间 / 类内方法 / 类外 `Foo::bar` 定义 / 模板函数 / 重载候选，Python 的嵌套类方法，
  行号范围都正确；解析失败（语法错误、未安装 grammar）给出可操作的错误。
  - 实现：`src/xsgent/agent/symbols/`。HTML / CSS 也已支持（可选依赖组 `web`：tree-sitter-html 0.23、
    tree-sitter-css 0.25）：HTML 列出结构元素、带 id 元素、标题、自定义元素、script/style
    （<style> 里的 CSS 规则作为子符号）；CSS 列出规则集与 @media/@supports/@keyframes 等。
  - 按需加载：Python 内置；`cpp` / `web` 为可选依赖组，用 `find_spec` 检测、首次解析时才导入并缓存
    Parser；没装时工具返回安装提示，工具描述里也写明哪些语言未安装；装上后无需改配置即生效。
    `xsgent langs` 查看各语言状态与安装命令。
  预期：大文件 / 大仓库收益明显，小文件与 grep + read_file 差别不大；用 H8 评测确认轮数和 token 确实下降。

### H2 提示词与项目上下文（P0）

- [x] **H2.1 项目指令文件**：读取 `~/.xsgent/AGENTS.md`（全局）与从 git 根（无 git 时为工作区）
  到工作区路径上每一级的 `AGENTS.md`（同目录下也接受 `XSGENT.md`，二者都有则都读）；
  按“全局 → 根 → 子目录”顺序拼接，单文件上限 16K 字符、总上限 32K。每轮重读。
  验收：多级文件按顺序注入；超长截断并注明。
- [x] **H2.2 环境信息块**：日期、平台、工作区路径、是否 git 仓库、当前分支、`git status --short`
  摘要（最多 20 行）。会话开始时采集一次并缓存在 Agent 上，避免每轮跑 git 且保持前缀稳定。
- [x] **H2.3 行为规范**：补充工具选择（优先 `edit_file`、用 `grep`/`glob` 而不是 shell 搜索、
  先读后改）、验证（改完跑测试/检查）、不擅自 commit / push、用 `todo_write` 管理多步任务、
  回答简洁等规则。
- [x] **H2.4 前缀缓存友好**：系统提示词按“稳定 → 易变”排序：基础规范 → 项目指令 → 人设 → 扩展 →
  环境 → 权限 → 目标。
  验收：`build_system_prompt` 单测覆盖顺序与各片段出现。

### H3 循环护栏（P0）

- [x] **H3.1 轮数上限可配置**：`max_turns` 进入 `Settings`（配置键 `max_turns`，环境变量
  `XSGENT_MAX_TURNS`），默认由 20 提高到 200。
- [x] **H3.2 重复调用检测**：同一 `(工具名, 参数)` 在本回合内连续出现第 3 次时，在工具结果后追加
  警告让模型换思路；连续第 5 次直接停止回合（`AgentError`，说明原因）。
  验收：单测构造重复调用，第 3 次带警告、第 5 次停止。

### H4 模型调用层（P1）

- [x] **H4.1 重试与超时可配置**：`llm_max_retries`（默认 4，SDK 对 429/5xx/连接错误做指数退避并读
  `retry-after`）、`llm_timeout_seconds`（默认 600）。
- [x] **H4.2 首字前断流重试**：流在产出任何文本/工具调用之前出错时，自动重新请求（最多 2 次、
  指数退避）；已开始输出则照常报错，避免重复展示。
- [x] **H4.3 推理内容**：解析 `delta.reasoning_content`（DeepSeek/Qwen 等），产出 `ReasoningDelta`
  并记入 `AssistantTurn.reasoning` 与 debug 日志，**不**回传给模型（这类接口要求不回传）；
  Agent 提供 `on_reasoning` 回调。
  - [x] 后续：行模式 / TUI 展示思考过程（可折叠）。

### H5 无头与自动化（P1）

- [x] **H5.1 `run --output-format text|json`**：json 模式只在 stdout 输出一个 JSON 对象
  （`session_id`、`result`、`usage`、`is_error`、`error`），渲染输出走 stderr 或静默。
- [x] **H5.2 stdin 输入**：参数里写 `-`，或没有参数且 stdin 不是终端时，从 stdin 读入问题；
  参数与 `-` 同时给时拼接为“参数 + 空行 + 管道内容”（只给参数时不读 stdin，避免 CI 里挂住）。
- [x] **H5.3 退出码**：成功 0；模型/Agent 错误 1；用法错误 2；Ctrl-C 130。

### H6 安全与可恢复（P1，已完成）

- [x] 审批“本会话始终允许”（按工具名 / 命令前缀），写入会话事件，`/permission` 可查看与撤销。
- [x] 文件检查点与 `/rewind`：改为基于 git 实现，见 H9。
- [x] 回合中插话：生成/执行时输入的消息排队，在下一次模型请求前注入。

### H9 以 git 为中心的版本管理与并行（P1，已完成）

原则：git 是默认的版本管理、历史查看与恢复手段；能用 git 表达的状态不另造一套。

- [x] 系统提示词：查历史用 git log / show / blame / diff；较大改动前看 git status；
  未经要求不 commit / push / 改写历史。
- [x] 检查点基于 git（取代 H6 里“自存原内容快照”的方案）：每个回合开始前若工作区是 git 仓库，
  用 `git stash create` 生成快照提交，挂到 `refs/xsgent/checkpoints/<会话>/<回合>`
  （不动用户的分支、暂存区和 stash 列表）；`/rewind` 用它恢复，`/checkpoints` 列出；
  非 git 目录退回文件快照。
- [x] `/history`：在 TUI / 行模式里按 git log 展示本会话期间的提交与改动（`git log --stat`）。
- [x] 并行子代理用 git worktree 隔离（即子代理路线图 S3）：可写的并行子代理各自在
  `git worktree add <仓库>/.xsgent/worktrees/<label> -b xsgent/<label>` 里工作，
  注册表的工作区根指向自己的 worktree；完成后由父代理审阅 diff，再用 git merge / cherry-pick
  合回，冲突交给用户；结束后清理 worktree 与分支。只读子代理不建 worktree。

### H10 确定性能力：能让计算机做的不交给模型（P0–P1，部分来自 agent-efficiency）

原则：凡是“算出来 / 查出来 / 跑出来”就有准确答案的事，由 harness 用代码完成，模型只做判断与决策。
agent-efficiency（DSH 插件，`~/dsh-plugin/agent-efficiency`）里已在真实会话验证过收益的部分，
按 xsgent 的结构用 Python 原生实现（不依赖 DSH / Cordis）。

已完成：
- [x] `calculate`：ast 白名单求值，整数任意精度 + hex/bin、按位运算、`exact` 分数模式、math 函数、
  日期时间加减；系统提示词要求非平凡计算必须用它或 Python 脚本。
- [x] 环境信息加入星期、会话开始时的本地时间与时区；精确当前时间用 `calculate now()`。
- [x] 系统提示词可见：TUI 新会话开头折叠显示（点击展开全文），`/prompt` 随时查看当前版本。

待做（按收益排序）：
- [x] **H10.1 编辑后即时语法检查**：`edit_file` / `write_file` 成功后对 .py（ast）、C/C++/HTML/CSS
  （tree-sitter `has_error`）、.json / .toml / .yaml 做解析，把“第 N 行语法错误”直接附在工具结果里，
  不用等模型自己跑编译才发现。毫秒级，零模型成本。
- [x] **H10.2 命令输出精简 + 留底回读**（agent-efficiency B1）：`run_command` 现在超过 20K 字符只保留开头，
  而编译/测试的关键错误常在结尾。改为：完整输出留底到会话目录，交给模型的是结构化摘要 +
  `ref`；新增 `result_read(ref, offset, limit)` / `result_search(ref, pattern)` 回读。
  规则包优先做 `compile-log`（GCC/Clang/CMake/Ninja/Make：保留首个 error 完整诊断块、
  note/模板实例化链、退出码，合并重复 warning，折叠进度行）、`test-output`（pytest / ctest /
  GoogleTest 失败用例与摘要行）、`generic-log-fold`（时间戳/序号/地址归一化后折叠重复行，
  罕见行与 ERROR/FATAL 原样保留）、`media-log`（FFmpeg / 2050 sys/opt/sts / xStreamTool /
  xStreamDog，移植 agent-efficiency 的 `media-service-log`：保留流拓扑 `Input #0`/`Stream`、
  每类 ERROR/WARN 首次出现、罕见异常与受影响任务 UUID，合并 `non-existing PPS`、
  `decode_slice_header`、`no frame!` 等高频刷屏，大 JSON 压成关键字段）；
  单趟线性扫描、耗时预算熔断，失败一律回退原文。
  敏感信息（password/token/Authorization/cookie）自动脱敏。
- [x] **H10.3 确定性的目标验收**：`/goal <条件> --check "<命令>"`，每轮结束先跑检查命令，
  退出码 0 才算达成（例如 `ctest` / `pytest -q` / `cmake --build`）；LLM 评估器只在没有检查命令时使用。
- [x] **H10.4 项目指纹**：识别构建系统与常用命令（CMakeLists.txt / Makefile / meson.build /
  compile_commands.json / pyproject.toml / package.json），把“构建、测试、格式化命令”写进环境信息，
  模型不用自己摸索。
- [x] **H10.5 只读工具并发执行**：同一回复里的 read_file / grep / glob / outline / read_symbol /
  find_symbol / calculate 并发执行（现在只有 subagent 并发），结果按原顺序回传；
  提示词鼓励一次发出多个独立的只读调用（agent-efficiency 的 A/B 实验里收益最高的一项）。
- [x] **H10.6 重复读取去重**（agent-efficiency B3）：同一会话内对未改动文件、相同范围的重复 read，
  且上次结果仍在当前上下文里（没被压缩/裁剪）时，返回“与第 N 轮读取的内容相同”而不是全文。
- [x] **H10.7 精确计量与效率报告**：解析 `prompt_tokens_details.cached_tokens`（缓存命中）；
  `/stats` 按工具统计调用次数、输出字节、估算 token、最大的几次输出、重复读取；
  每轮记录系统提示词各段的哈希，前缀缓存失效时说明是哪一段变了（agent-efficiency 的 prefix 诊断）。
  可选依赖 `tiktoken` 时用真实分词器代替字符估算。
- [x] **H10.8 格式化交给工具**：项目有 clang-format / ruff format / prettier 配置时，
  提示词要求用它们格式化，而不是让模型手工调整空白。

暂不移植：agent-efficiency 的 Skill 精简引擎（B2）等 xsgent 有 skill 机制（H7）后再做；
PTC 批处理工具的收益大部分由 H10.5 的并发只读调用覆盖。

### H11 音视频领域能力（P1，已完成）

用户主业是音视频开发（FFmpeg 等）。按“能让计算机做的不交给模型”分三层放，不全塞进核心：

| 这类东西 | 放在哪 | 内容 |
|---|---|---|
| 每次都会用到、结果确定、和模型无关 | **核心**（H10.2） | ffmpeg / 媒体服务日志的输出精简规则包 `media-log`，命令跑完自动生效，不依赖模型是否加载 skill |
| 结果确定，但依赖外部程序、领域专用 | **可选插件工具**（与 `cpp` / `web` 同样按需加载） | 见 H11.1–H11.3 |
| 经验、流程、参数取舍 | **skill**（依赖 H7 的 skill 机制） | 见 H11.4 |

- [x] **H11.1 `media_probe(path)`**：调用 ffprobe（`-show_streams -show_format -of json`），返回简短摘要：
  容器、时长、总码率；每路流的编码/profile/level、分辨率、帧率（区分 r_frame_rate / avg_frame_rate）、
  像素格式、色彩空间、采样率/声道布局、timebase、起始 PTS。比让模型读原始 JSON 省 token、不出错。
  没有 ffprobe 时返回安装提示；也接受 URL（受网络权限约束）。
- [x] **H11.2 `media_frames(path, stream, …)`**：基于 `ffprobe -show_frames/-show_packets` 的确定性分析：
  关键帧间隔（GOP 分布）、PTS/DTS 跳变与回退、帧间隔抖动、音视频起始时间差、丢帧/重复时间戳区间，
  输出统计 + 异常区间列表，原始数据留底可回读（复用 H10.2 的 ref 机制）。
  已实现统计与异常区间（`mode=frames/packets`、`read_intervals`），原始数据留底待 H10.2；
  音视频起始时间差放在 `media_probe` 里。
- [x] **H11.3 时间戳换算进 `calculate`**：`pts_to_seconds(pts, "1/90000")`、`seconds_to_pts`、
  `timecode("01:02:03:04", 25)` / `to_timecode(seconds, fps)`、`rescale(value, from_tb, to_tb)`
  （等价 av_rescale_q，整数精确）、码率/文件大小/时长互算。
- [x] **H11.4 音视频 skill**（H7 之后）：滤镜图写法与常见配方、编码参数取舍（CRF/码控/预设/
  profile）、硬件加速（NVENC / VAAPI / QSV）、HLS/DASH 切片、音画不同步与花屏的排查流程、
  xStream 系列服务的日志与配置约定。
  `src/xsgent/extensions/builtin/skills/ffmpeg/SKILL.md`（另有 `cpp-build`），已由 skill 加载器接入，
  默认挂给 `av-expert` 专家；xStream 服务约定可写进 `~/.xsgent/skills/` 下的自定义 skill。
- 打包：H11.1–H11.2 作为内置插件 `media`（`[plugins.media]` 启用后才注册工具，不占默认工具 schema；
  为此 `PluginContribution` 新增 `tools` 贡献点），
  外部依赖只有 ffmpeg/ffprobe 可执行文件；`xsgent langs` 一类的状态命令里显示是否可用。

### H7 扩展（P2，已完成）

- [x] Hooks：PreToolUse / PostToolUse / UserPromptSubmit / Stop。
- [x] Skills 与自定义斜杠命令。
- [x] 后台命令（`run_command` 的 `background=true` + 输出读取工具）与实时输出流。
- [x] 符号导航更多语言：TypeScript/TSX、JavaScript、Rust、Go、Java（`symbols/generic_lang.py`，
  按“节点类型 → 规则”表驱动的通用遍历；限定名、impl/trait、Go 接收者方法、装饰器/属性算进范围）。
  - 实测：`tree-sitter-language-pack` 1.x 起 wheel 不再内置语法，首次使用某语言时从 GitHub
    下载并缓存（离线/受限网络下不可用）。所以可选依赖组 `langs` 用各语言独立的语法 wheel
    （tree-sitter-typescript/-javascript/-rust/-go/-java，离线可用）；只装了 language pack 时
    自动改用它，下载失败给出可操作的错误。
- [x] C/C++ 语义导航（clangd）：`agent/lsp/` 最小异步 LSP 客户端（Content-Length 分帧、
  initialize、didOpen/didChange、definition、references、workspace/symbol、shutdown/exit），
  后台线程事件循环里每个 (命令, 工作区) 一个进程，首次调用才启动，挂了自动重启，退出时关闭。
  工具 `lsp_definition` / `lsp_references`（只读）只在找到 clangd 时注册（`XSGENT_CLANGD` 可指定
  路径或设为 off）；位置可用 line/column 或 symbol（借 tree-sitter 符号表定位）；
  没有 `compile_commands.json` 时结果里提示生成方法。
- [x] C/C++ 语义导航（其余）：宏展开结果、改名。已实现：`lsp_hover`（类型/文档/宏展开，只读）、
  `lsp_rename`（默认预览，`apply=true` 才写入；改到工作区外的文件直接拒绝）。原始方案记录：需要“查找引用 / 跳转到真实定义 / 宏展开后的结果 / 改名”时再做。
  两条路：`clangd`（LSP，需要 `compile_commands.json`，CMake 用 `-DCMAKE_EXPORT_COMPILE_COMMANDS=ON`
  生成）或 `libclang` Python 绑定（PyPI `libclang` 18.x，自带 libclang，同样需要编译参数才准）。
  也可以直接配置 Serena 这类基于 LSP 的现成 MCP 服务器，不自己实现。

### H8 评测（P1，已完成）

- [x] `evals/`：10–20 条固定任务（临时目录 + 检查脚本），基于 H5 的 json 输出统计通过率、平均 token、
  平均轮数，支持改动前后对比。
  - 实现：`evals/run.py` + 12 条任务（Python 与 C/C++ 混合），每条带参考解；`--dry-run` 不联网，
    验证检查脚本对参考解通过、对初始文件失败（`tests/test_evals.py` 在 CI 里跑同样的校验）。
    轮数 / 工具调用数从会话文件统计。见 `evals/README.md`。

### H12 专家、设置分页与 /swarm 蜂群（已完成）

- [x] **专家（expert）**：常驻的子代理类型 = 角色设定（persona）+ 挂载的 skill + 工具范围（全部 / 只读）
  + 可选模型 + 隔离方式（worktree / 无）。内置 `av-expert`（ffmpeg skill）、`cpp-expert`（cpp-build，只读）、
  `explorer`、`reviewer`、`verifier`；`~/.xsgent/experts.json` 增删改（可隐藏内置）。
  `task(role=...)` 把调研放进专家自己的上下文，主上下文只收到结论。
- [x] **分层**：契约（`ExpertSpec` / `HookRunner` / `AgentFeatures`）在核心 `agent/experts.py`，
  存储与发现（skills / hooks / experts）在 `extensions/features.py`；核心不 import 扩展层。
- [x] **Skills**：`SKILL.md`（frontmatter：name / description）按内置 → `~/.xsgent/skills` →
  `<repo>/.xsgent/skills` 覆盖；系统提示里只放目录，正文用 `skill(name)` 按需加载；
  `/<skill 名> [要求]` 直接带着 skill 正文提问。
- [x] **Hooks**：`~/.xsgent/hooks.json`，事件 user_prompt / pre_tool / post_tool / stop，shell 命令从 stdin
  收 JSON，退出码 2 = 阻止（pre_tool / user_prompt）或继续（stop，最多 3 轮），stdout 作为反馈。
- [x] **设置界面**：TUI 设置页新增「专家」「Skills」「Hooks」三个独立分页，Ctrl+S 一起保存。
- [x] **/swarm 蜂群**（参考 dsh 任务板与 Antigravity 的 Agent Manager：领取任务，而不是“主等子跑完”）：
  - 任务板 `agent/board.py`：任务有 revision（CAS）、attempt、`blocked_by` 依赖、写入范围提示、
    状态 pending → in_progress → in_review → completed / cancelled；共享消息板支持 `@worker`。
  - 常驻 worker：宿主循环“领取下一个就绪任务 → 跑 → 提交结果”，空闲时挂在板的变更条件上休眠
    （零 token），有新任务或被 @ 时唤醒；worker 出错由宿主自动释放任务（attempt+1）给别人重领。
  - 协调者 = 主 agent 加上 `task_create / task_update / board_post / swarm_spawn / swarm_wait /
    swarm_merge` 等工具：拆任务、按需增减 worker、看板上的进展与讨论、最后合并。
  - 验收：`verifier` 领取 in_review 的任务，`task_review` 通过或打回。
  - 隔离：可写 worker 各自一个 git worktree，每个任务一次提交，`swarm_merge` 用 `git apply --3way`
    应用回主工作区；任务板落盘到会话目录 `swarm/<时间>.jsonl`，可回放。
  - 用法：`/swarm [-n 4] <目标>`。

## 3. 实施顺序

H1.1–H1.5 → H2 → H3 → H4 → H5 → H1.6，每完成一条跑全量 `pytest` + `ruff` + `pyright`，并在本文勾选。
H6–H9、H11 单独排期；建议顺序 H10.2 → H11.1–H11.3 → H7 → H11.4。
