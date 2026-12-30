# 0044：审计分层导出、数据最小化与统一脱敏实施规范

- 状态：**待实施**。本文件是作者提供的同主题设计稿的规范化版本；原稿使用 0043 编号，与已经合入的 [0043 运行经济性及审计可信度](0043-runtime-economics-and-audit-correctness-PLAN.md) 重号，故改为 0044。
- 源码复核基准：`ba8a276`（生产代码基线 `e6b2545`）。
- 关联：[0042 稳定化与证据闭环](0042-stabilization-and-evidence-closure-PLAN.md)、0043、[使用手册](../usage.md)。沿用既有审计聚合器、SessionStore、原生 Web ESM 与认证，不建设独立审计服务、不引入模型判断或第三方脱敏服务。
- 目标：给用户一个能按时间与会话精确挑选、默认只输出统计、经预审再生成可离线分析包的入口。所有真实词库、会话、账户、机器、项目与客户信息仅在本地按授权处理。本文示例全为合成数据或明确保留的文档地址。

## 0. 审计结论及必须修正的边界

原稿的“筛选→勾选→选择粒度→预审→下载”、每次导出一致别名、可配置业务词库方向正确。问题不是再增加一个导出页面，而是当前不同入口没有共同的强制数据出境边界。若先加批量 UI，可能放大现有泄露风险。

| ID | 当前源码事实/风险 | 规范化取舍 |
|---|---|---|
| X01 | `app/audit/redact.py:redact_obj` 只递归 value，dict 动态键原样保留；report 的 path 拼接原始 key | 先区分结构字段/数据键，后者经同一脱敏；位置用匿名结构坐标；不得在错误/计数中回显原文 |
| X02 | 自定义仅 strict 生效；`load_custom_redact_patterns` 对 TOML 无效或 regex 编译失败直接跳过 | standard/strict 均应用用户规则；缺失可用默认，已存在但无效阻断导出；规则快照一次加载 |
| X03 | strict 主机名使用无盐短 SHA，路径/网络/PII 规则覆盖有限，且多个对象各自处理 | 单包 typed alias 在内存映射，秘密统一遮蔽；不同包不能默认关联，识别器不承诺覆盖所有现实敏感值 |
| X04 | `export_session_audit` bundle 强制 messages，还另外读取 child、branches/swarm/tool-outputs 与全局运行日志片段 | 新接口默认统计、全文显式、child/附加文件明确；旧入口也统一安全通道，不默认读未选记录或日志 |
| X05 | `export_session_audit` 将整段原 JSONL 当文本替换、包名及 manifest 含原 ID/文件名，report 未覆盖后追加原文/资产 | 逐行解析→字段政策→共享脱敏→重新序列化；文件名/manifest/HTML/MD/响应头/报告均通过同一出口核验 |
| X06 | `build_multi_session_audit` 按全部 root 扫描，RSI 按全部 ID 含 child；choices/traces 各自全局读取 | 两个维度明确（会话集合、事件时间窗）；每个统计段均由选中快照聚合，不能在全局报告生成后只删会话列表 |
| X07 | Web `audit_export_route` 用临时目录但 `read_bytes()` 返回整包；现有缓存 key 只有 profile 等参数，无规则版本 | 包大小、并发、磁盘、超时、资源清理和规则 revision 均需明确；缓存不得回传旧策略/其他用户内容 |
| X08 | 原设计拟允许 Python regex，仅拒绝嵌套量词；保留 event/session ID 原值 | 通用 regex 存在多种 ReDoS，禁止仅靠模式黑名单；所有关联 ID 亦属数据，必须一致映射并保留引用关系 |
| X09 | 原稿 TOML 将旧 terms/patterns 放在 presets table 后，实际不再是顶层键；固定 replacement 可注入秘密 | 明确 v1→v2 迁移规则；固定分类枚举，不允许自定义原样 replacement，不把策略快照/裸哈希写入包 |

已用合成对象验证 X01/X02：standard 下指定 custom 规则的 key 与 value 都保留；strict 下 value 变为占位符，但动态 key 与报告 sample_location 仍保留原 key。是现在的真实缺陷，不是推测。以下实施不宣称已经修复。

### 0.1 范围与非目标

- 新增的是导出选择、隐私投影、脱敏词库和封装契约。统计定义仍以 0043 的真实证据 reducer 为准。不能用匿名化隐藏失败、变更预算分子/分母、让旧审计误当新定义。
- 导出用于用户在本机保存、离线审计、明确授权后自行共享。**不自动上传 GitHub、外部模型、云端或任何第三方**。没有完全不可逆匿名化保证；可推断的上下文、唯一统计、技术细节与时间仍可能敏感。严格脱敏不是“保证公开安全”；全文仍需本机预审并自行决定接收方。
- 不改变会话持久原文和 SessionStore 存储格式，不删除源文件；不通过修改历史实现脱敏；不新增自动识别/LLM 调用。
- 兼容历史 CLI/包格式和本地审计视图，但 Web 所有下载只能走安全导出通道。不增加一个不脱敏的 Web API，不把宽松档位当绕过入口。

## 1. 正交设计：范围、内容、脱敏三个独立轴

| 轴 | 默认 | 允许选项/解释 |
|---|---|---|
| 会话 | 未选中即不导出 | 明确列表（root 与明确获选 child）；全选只对当前匹配集合，不等于全部历史 |
| 时间窗 | 今日活动 | 半开区间 [from,to)，按实际事件时间而非文件 mtime；可选“全会话”必须单独确认 |
| 内容级别 | stats_only | stats_only / selected_text；全文集合必须是 selected IDs 的子集，全选全文只是该集合等于 selected |
| 统计区段 | 基本 summary | 可选 RSI、生命周期、用户选择统计；默认用户选择只输出计数，不提供用户画像/正文 |
| 脱敏 | standard | standard/strict；strict 不可弱于 standard。none 仅现有本机显式 unsafe CLI 分离能力 |
| 附件 | 无 | 当前阶段不打包工具留底、全局日志、原始 archive/source；后续如有需求独立设计授权、格式识别和字节预算 |

原稿的 full_text 作为 UI 快捷组合使用，不单独引入第三套 exporter：它就是所有已选会话均在 selected_text 集合。全局 stats_only + 个别选全文天然使用同一个契约。列表选择与内容选择互不修改；用户从全文切回统计时清空全文集合及预审确认。没有选中的记录既不进入聚合，也不进入 manifest。

### 1.1 Stats_only 必须是 allowlist projection，不只是 redact(raw)

允许：确定性计数、负载/命中/失败原因等经过枚举的指标、证据覆盖/unknown、版本（可公开的 Harness commit）、匿名 session/workspace/route/model/tool ID（仅内置公共枚举可保留名称）、粗粒度时间、必要的定义版本、匿名关联 ID。默认不导出真实标题、cwd、remote hosts、provider endpoint、私人模型名或定价配置；真实费用仅在明确选择“已知成本指标”时输出匿名汇总数额及币种/覆盖率，strict 默认不选该项。避免小样本时维度过细导致反推身份。

明确禁止：message/content/arguments/path/command_preview/命令全文、tool result、prompt、用户偏好画像、候选建议正文、review note 及 tags 自由文本、错误原文及堆栈、样例片段、dynamic PII key、配置/密钥/存储路径。禁止将全局 JSON serialize 后仅递归 redact 作为 stats_only 实现。消费当前 audit 字典时按明确字段 schema 构造新对象，不传原对象引用；未知扩展字段默认 drop、计数 omitted_unknown_fields，不承诺无损导出。模型/工具/分类名若非固定公开枚举按别名映射。HTML/MD 只从已验证的匿名 typed projection 渲染，禁止二次读取源会话。

### 1.2 Selected_text 内容与窗口

每个明确选中全文的会话才产生经过同一规则快照的 logical events JSONL 与 transcript。JSONL 是“可读可分析的脱敏投影”，非原始归档、非可继续运行的 session backup；可能去除未知事件和附件、缺少不可安全导出的字段，并在 manifest 记录 coverage、omitted、partial、analysis_only。不能宣称导回后可完全复现执行状态/原始 Git SHA。

默认只导出窗口内与所选范围关联的完整事件行，meta 仅保留必要的匿名身份；如边界割裂 assistant/tool 配对或 turn 起止，在**不包含额外窗口外正文**前提下输出明确 partial_boundary/missing_dependency 标记，reader 能解析但不伪造配对/不存在的事件。为了可读性而带整轮/整个会话仅可由单独明确的 scope='whole_session' 选项触发，UI 显示“包含窗口外正文”并要求重新预审，不自动扩展。UTF-8/CRLF、合法事件结构与工具关联匿名化必须保持可解析；用户已删除、损坏、无法核验的历史明确不可导出，不构造完整故事。原始 role/事件枚举经 schema 验证，只保留安全 structural values。

## 2. 范围选择与快照一致性

### 2.1 时间边界

- Web 显示浏览器的 IANA timezone，今日/近日由该时区日历边界计算并传带 offset 的 ISO-8601；server 解析归一 UTC，禁止 naive 时间。今日、近 24 小时不同：前者当地午夜到当前，后者绝对 24 小时。DST 重叠/跳时必须选明确 offset 或报错；自定义结束时间显示 exclusive（若用户选“含当日”则转下一当地午夜）。CLI 使用带 offset 的时间或明确 timezone 参数。
- 活动会话候选：窗口内有真实活动事件，不能只根据 created_at 或 modified_at；include_empty 默认 false，显式显示 zero_turn_fork/no_activity（不纳入运行分母）。超过窗口、时间未知、部分 legacy 的计数区别 unknown，不能用 mtime 当作真实活动证明。利用现有 SessionStore.list_sessions 和索引做候选，必要时扫描有界窗口验证；超限返回需缩小范围，不漏掉读取中发现的会话后假称全量。
- root 列表沿用现有 list_sessions（通常隐藏子会话），children 通过已验证关系展开；默认不全选 child。父包含的聚合使用范围完整性说明：未选择子会话的计费/执行不可自动加入，若父已包含子计数但无法拆开，标 partial/unknown，不重复算。明确选择 child 后只计一次，并可显示所属父匿名 ID；不能把 parent 的其他 child 或另一个会话附件拉入。
- 所有区段以同一选择快照、同一窗口生成。复用 `window_events` 现有 [start,end) 逻辑、`aggregate_multi_audits`、`compute_rsi_from_audits`、`extract_logical_requests`、choices/trace reducer；先按授权的 selected IDs 和事件窗口过滤，**再**取数/聚合、再隐私投影。全局 choices/traces 仅当 session_id 属于集合且时间明确落窗才纳入；无法归属从本包省略并标 count/coverage。不得用全局 profile/偏好或全局 RSI root cause 板压到子集上。已有函数若只能接收全量或隐式 now 参数，提取接受显式 events/docs 的最小纯 reducer，不做第二套指标计算。
- 拒绝 unknown event/ID、重复 ID、超限集合、无权访问 ID、全文不属于已选集合。ID 经 SessionStore 校验，不由用户输入拼接文件路径。用户过滤的 workspace/model/title 可帮助本机筛选，但不能作为包名、报表 key 或 telemetry 原文。remote workspace 组必须考虑 remote 身份与路径，不用本机 Path.resolve 假设同一项目。

### 2.2 预览与预审必须绑定不可变事实

建议 service 内部类型：
- ExportSelection：selected IDs、text IDs、window、section enums、group_by、scope（window / whole_session 的显式组合）。
- ExportSnapshot：授权主体/应用实例、selection、每 source 的逻辑完整行边界与可信指纹、规则快照 revision、价格/指标 definition_version、estimate/limits、到期时间。私有内部对象，不外发真实路径或原文哈希。
- RedactionSession：单包 ephemeral typed alias map + 冻结规则、命中统计和 coverage（详见 §3）。
- ExportResult：已生成且审核通过的私有输出路径、bytes、输出文件哈希、sanitized manifest/status；无 raw 内容。

用户先查询 preview，页面用 opaque selection token 或后端可验证短期句柄引用候选；范围/选择变动重新预审。干跑返回 **审计过的精确计划**：按相同过滤、脱敏、渲染、计数和尺寸逻辑构造候选，绝对不落未脱敏临时文件。bundle 使用同一计划、规则快照和已冻结输入，或在读前/读后严格复核。一种可选实现是 dry-run 生成经过核验的**已脱敏**临时 ZIP，仅返回 counts 与一次性 download handle（不用第二次处理）；生成页确认后才送出。若 dry-run 不物化，应固定 logical offset/完整行证据并在重新生成时复核；日志新增、封存/替换、删除、规则/选择变更导致无法证明同一原文视图时返回 409 EXPORT_STALE，要求重做预审，不能悄悄扩大。合法追加若读取固定已校验边界且确证前缀、manifest/header 不变，可继续同一快照；不能只信 mtime 或长度。

复用 SessionStore.read_events/iter_lines、storage/log 的逻辑范围读取和归档校验；处理半写尾行、重复 event_id、非法 JSON、checksum mismatch、段封存竞态：不因旧 helper 的容错跳过就把包标 complete。如无法安全界定完整性默认拒绝；显式 allow_partial 的统计包可记录 omissions，全文不在无法安全解析时原样透传。读取锁只保持必要的快照阶段，不长时间阻塞 Agent；不强制 sealing、不改变会话活动状态。对多个来源逐一验证，choices/traces/review/索引/价格及 rules 也冻结或验证版本。不暴露原始指纹（裸 SHA 可能泄漏低熵值）；外部 manifest 只给脱敏文件哈希及随机包内 snapshot ID。

## 3. 统一脱敏契约

### 3.1 L1–L4 是安全政策，不是可关闭的四个开关

| 层 | 规则 | standard | strict |
|---|---|---|---|
| L1 | 高敏字段/凭证/私钥/认证头及 URL credential | 强制删除或通用 <SECRET>，不保留相等性 | 同左不可关闭 |
| L2 | 网络、主机、用户名/身份、邮箱/电话、路径、会话/机器关联 ID、敏感结构字段 | 导出默认高置信遮蔽、匿名关联 ID | 更保守：额外泛化绝对路径、时间、名称、组织/上下文，检测不充分字段宁可省略 |
| L3 | 受控预设包 | 默认 credentials/network/PII 开；业务规则可选 | 至少同左并启用高置信 org/business，风险规则可审查；不能弱于 standard |
| L4 | 本地持久字面词与本次临时词 | 两档均默认应用 | 两档相同或更严格 |

standard 与 strict 均将常见敏感实体按必要类型映射；明确保留公开内置工具/有限协议枚举/技术数值。保留测试文档 IPv4/IPv6 与 loopback 仅在无账号凭证等其他识别风险时，不因地址是例子就跳过 L1。IP 必须真实解析，处理 IPv6 zone/端口、SSH URL/用户名、公网、内网、MAC、URI 结构、UNC/盘符、POSIX、大小写、编码/转义；不能把版本号误认 IP。PII 模式只能高置信识别，潜在业务名称候选由用户本机审查。未知/不可安全解码的附件、base64/multimodal 图片、嵌套未知结构在新导出中 omission，禁止宣称“全文完整且无泄漏”。对破碎/未闭合私钥等高风险块采取 fail-closed 屏蔽余段/拒绝生成，不能原样交付。

不要引入名为 Magpie 的外部依赖或声称复刻其规则；本设计借鉴分级、一致性与字典管理的一般思想，采用本仓库确定性规则。

### 3.2 一致性映射、结构保护与重叠规则

1. 共享一次 export job 的 RedactionSession，按 **typed canonical entity key** 分配不含原文的本包别名（例如 HOST_001、WS_001、SESSION_001、TURN_001、TOOLCALL_001、KW_001）。IP 文本与结构字段表示同一地址时映射一致，IP 与客户编号不因数字相同混为一类。短 ID 命名不取源时间、主机哈希、PID 或真实后缀。凭据一律通用 <SECRET> 或删除，不保留可跨处推断相同凭证的编号。不把裸 hash 当匿名化，不同包默认随机域或重排顺序不可直接关联；统计及关系模式仍有再识别风险。
2. 不逐字符串把已替换标记重新投入后续 regex。对原文一次生成可信 span：结构敏感字段→强凭证→高置信实体→最长业务字面词→可选安全 regex；重叠优先更敏感/完整覆盖。若业务长词覆盖已标定片段，采用安全区间并集或整段遮蔽，不留项目后缀/前缀；属性保留须显式。生成片段仅由内部 token/span 表示，原输入中伪造的形如 `<HOST_001>` 不能自动跳过扫描。按稳定选中遍历顺序分配别名；映射内存有上限，超限阻断，不写临时/调试文件、指标、报表或跨包缓存。
3. **结构白名单不是 ID 白名单**：仅真实已知协议结构键（type/schema_v/role 等）和类型受验证的数值/布尔/公开枚举保持；event_id/turn_id/session_id/request_id/tool_call_id/batch_id/parent_id 等一律经一致映射，保留定义-引用匹配。原始时间可相对化或粗粒度显示（strict 默认相对时间；序号足以重建顺序，窗口统计在之前按真实时刻完成）。不能因字符串看起来像 session_id/文件名就假设公开。
4. 动态 map key 也是数据：先 schema 区分结构字段/用户控制键，动态键脱敏，若别名冲突保留 entries 列表或分配可追踪独立 key；禁止最后写入覆盖丢数；未知结构默认省略并统计。JSON 行先 parse 后 transform 再 encode，不能直接替换整段 JSONL 文本造成破坏/绕过转义。tool args 若含序列化 JSON 先有界解析；不可解析的敏感字段遮蔽。所有自由文本先行规范化/有界解码策略；数值秘密（password/ID 等键）也优先屏蔽，不因类型为 number 跳过。
5. 脱敏报告只输出公开 kind/opaque rule ID/count、匿名文件入口与 field category/ordinal（不可含原动态 key 或原始路径）。干跑默认不返回任何源 snippet；如未来需要展示**已处理**样例，另设明确本机可见、长度限制、二次扫描、纯文本 UI，不携带包外原文。试测仅用户自己输入合成文本，响应不回显原文，禁止记录请求正文。统一计数定义（唯一 span replacements、category breakdown、omitted_fields、scan_coverage）；跨 JSON/MD/HTML 重复渲染不累计“新命中”。
6. 末端检查全部输出 entry 与 metadata：文件名、层级名、manifest、README、脱敏报告、Markdown 链接/代码围栏、HTML 标签与外链/脚本、Content-Disposition、HTTP 错误、调试日志。只从安全对象生成，HTML escape、无远程 fetch、无未受信任可执行 HTML/链接；Markdown 外链/图片去活化/纯文本，避免打开时外发。最后的 secret/用户词/PII 检查发现漏网或无法检查时阻断**整个**包，不再用整串替换“修补” JSON 结构。检测通过仅表示已覆盖规则未发现残留，不保证未知信息完全清除。
7. 现有 redact_text/redact_obj/dry_run_scan public helper 保持兼容入口，但新 export service 显式传已冻结规则/RedactionSession；不将 per-call 加载默认路径与包级映射混用。修正现有动态键/position 和 custom fail-closed 问题。对旧 API consumers 先核对是否依赖原 ID（UI 查会话使用本机选择 token/原本已授权 ID，与可分享包中的 alias 分开）。

### 3.3 配置规范与 ReDoS

依旧使用 `XSGENT_HOME/audit_redact.toml`，文件包含私密词库，非项目配置；禁止将其内容、原词/正则、带值的配置示例放入导出或 GitHub。已有在本机可配置的旧 terms/patterns 作为 root key 读取（不能错误放在 [presets] 后）。不存在时合法默认，有文件但读取/解析/校验失败应显示泛化错误并阻断导出，不 silent skip。保持最后一个可用快照仅供用户明确恢复/阅读配置；不能在已损坏的新规则后悄悄沿用旧规则导出。

示例（虚构，root key 在任何 table 之前）：

```toml
version = 2
terms = ["SYNTHETIC_PROJECT_ALPHA"]
patterns = []

[presets]
network_infra = true
personal_pii = true
org_and_business = false
auto_workspace_names = true

[[rules]]
id = "rule-01"
term = "SYNTHETIC_CUSTOMER_BETA"
match_mode = "literal"
case_sensitive = false
category = "project"
enabled = true
```

- v1 无 version 的顶层 terms/patterns 转为内部 typed rule，位置和作用保留；v2 root legacy + [[rules]] 去重（按 canonical rule identity），未知字段/冲突/不支持的 version 明确拒绝；已有文件不自动永久迁移，保存前展示非敏感摘要，经显式 PUT/CAS 升级。L1 无禁用键；strict 不受较弱 presets 开关削弱。auto_workspace_names 是建议提取/高置信路径名扩展，只从所选 scope；本地候选可能敏感，UI 默认遮蔽，用户可在管理页面显式查看；不反馈外部，不自动持久加入。
- 字面词：有界 Unicode、大小写选项（归一化与变换准确映射原 span；测试合成字符），长词优先/安全重叠，默认精确匹配而不是任意短数字模糊全局替换。词条最短/最长、条数和总 UTF-8 字节上限（建议单条 ≤256 字符、持久 ≤500、临时 ≤100、词库 ≤256 KiB），拒绝空、控制符、不接受自由 replacement/note 进入报表，category 用固定公开枚举，不允许用户注入别名模板或选择 none/disable L1。
- 通用 Python re 没有可靠的执行超时，拒绝嵌套量词不足以防止指数级回溯。第一期 Web/临时规则仅支持 literal；旧本机 patterns 保留配置但只允许实现可审计且能证明有界的安全子集，或者由严格时间/内存约束的隔离子进程执行后关闭，超时/不支持应阻断导出并提示规则匿名 ID，不能跳过。禁止在 Hub 事件循环或仅以 asyncio.to_thread + wait_for 包装任意 regex 谎称已停止；线程超时后仍可运行。未来如必须开放通用 regex，单独评审线性时间引擎/跨平台隔离及新增依赖，不降低 L1。
- Presets 分成不可关闭 credential floor 与可增强规则包；组织名称模式谨慎 opt-in/strict，避免含全部行业名的误杀。工作区名候选从所选目录层级（不要从实际 HOME/目录遍历或全日志自动扫描），以只读本机建议方式呈现。
- 配置保存复用既有 cross-process `agent/storage/locks.py:hold_io_lock` 和 42-W3 CAS 原则。私有规则文件 mode 0600/Windows ACL 私有，reject symlink/reparse/不可信 hardlink；限定父目录，锁内读取当前 version，再校验 expectedRevision 和合并修改，原子同目录 temp→replace/fsync（按平台能力），失败保留旧版并明确 unknown 或回滚，不自动重放覆盖。revision 使用 opaque 随机关联或本地私有 HMAC（非裸 secret hash），读取与保存同步，保护跨 CLI/Web 多进程。规则字面值可以在明确授权的本机管理页读取用于编辑（不是对外导出），不得通过 GET preview/通用 audit cache、日志、error 回显；管理响应 Cache-Control: no-store。

## 4. 后端接口与 ZIP 契约

现有 `web/routes/audit.py:AuditRouteBindings` 与 `is_allowed/same_origin/read_json_body`，`app/audit/exporter.py`、`cli.py:audit_export`。增加薄接口，核心 service 只接收已验证 scope 与冻结 policy；不可让前端自己拼 zip 或按原文脱敏；旧单会话 JSON/MD/HTML/bundle 和 multi export 也转向同一安全出口，兼容格式但**不兼容隐式全文/隐式附件泄漏**。旧调用者如请求 bundle 则明确迁移为 safe stats，全文通过新显式确认通道；CLI 显式 --include-messages 历史功能按 selected_text 走安全管线。旧 UI 用例需更新并给迁移说明，而非继续公开危险路径。不得盲信调用者在 export_multi_bundle 前“已经脱敏”，只允许内部经过投影/验证的 payload 进入 renderer/zip writer。

| 路由（建议保留原稿命名） | 方法 | 合约 |
|---|---|---|
| /api/audit/export/preview | POST | 带 offset 窗口、过滤、group_by、include_empty/child、page；返回本机已授权的有界选择列表、opaque IDs/selection revision、匿名统计、estimated upper bound、coverage |
| /api/audit/export/dry-run | POST | preview revision、selected IDs、text IDs、window/scope、section 枚举、policy revision/profile、临时 literal；返回 counts、实际/上界 bytes、omission、expiry、opaque planId |
| /api/audit/export/bundle | POST | 只接收已预审 planId/operationId 与显式全文确认；不得带不同选择/配置；成功 application/zip，Content-Disposition 安全名，no-store；失效返回 409 |
| /api/audit/export/cancel | POST（确有需要时） | 取消自己有权访问的 plan 或后台作业；已发送字节不能撤回，未完成输出清理 |
| /api/audit/redact-rules | GET | 授权的本机管理页，rules、presets、revision；no-store，不供一般审计调用 |
| /api/audit/redact-rules | PUT | expectedRevision+operationId+validated rules；同源、版本冲突 409，无部分写入 |
| /api/audit/redact-rules/test | POST | 合成 sample、profile、allowed draft rules；有界、无落盘/no-store，返回仅脱敏文本及公开命中统计 |

所有敏感请求认证、同源/CSRF 保护（包括预览、试测和下载操作，即使不改数据也可能高资源/披露）；GET 规则管理需现有认证及 Origin/Fetch Metadata 等请求限制（按环境的正常同源安全契约），不允许跨源 CORS。planId 高熵短期且绑定当前授权主体/实例/规则 revision，登录/授权失效即禁止读取。本机用户访问自己的 Web 入口并不意味着自动授权所有数据外发。新 API 无 none 且无未知字段宽松 fallback。限制 group_by/profile/sections 类型；错误码 400 validation / 401 / 403 / 404 / 409 EXPORT_STALE or SETTINGS_CONFLICT / 413 EXPORT_LIMIT / 429 BUSY / 503 RULES_UNAVAILABLE；不回显用户输入、实际路径或原始错误。新协议声明/类型 guard 按项目现有 Web 约定（HTTP 不硬装 WS 事件）。旧 Web `GET /api/audit/export?...` 仍用于兼容安全单份结果，不能作为隐藏的不经预审全文途径；unknown redact 禁止转 none。

### 4.1 文件布局（ZIP，固定路径不含原 ID）

```text
xsgent-audit-stats-03sessions.zip
  manifest.json
  redaction-report.json
  README.txt
  summary/
    audit-multi.json
    audit-multi.md
    audit-multi.html
    rsi.json
    lifecycle-traces.json
    choices.json
  hierarchy/
    DAY_001/
      WS_001/
        SESSION_001/
          metrics.json
          report.md
        SESSION_002/
          metrics.json
          report.md
          transcript.md
          events.jsonl
```

仅示意，按选择的 sections 省略未授权段，SESSION_002 是明确选全文的例子；mode 可为 stats/mixed/text。一级固定 index 映射别名与公开日桶，group_by 只改变展示/安全目录组顺序，不改变范围或 ID。严档默认 DAY_001 相对日桶，标准允许明确选择本地日期粒度；不使用标题/路径/源 ID/原始文件名。固定压缩成员时序元数据（不从原始 stat 拷贝用户/创建时间、zip extra fields），拒绝绝对路径、..、NUL、重复/case-fold 冲突、链接、设备条目。manifest 使用已脱敏包内 ID/window 粒度、schema/export/metric definition versions、匿名 policy version/profile、sections、可读性/coverage/omissions 与所有其他文件 SHA-256（不包含自身的 SHA，不能证明来源认证；说明校验步骤）；不包含原始文件哈希、真实配置 hash/词值、映射表或文件原路径。manifest/report/README 本身亦安全内生成并扫描。纯 JSON 和 Markdown/HTML 必须相互由同一模型渲染，HTML 无网络/脚本，转义不可信文本和控制字符，避免打开报告触发外部请求。

### 4.2 性能、存储、异常

**修订：默认不设导出会话数、累计读取字节、ZIP 大小、生成时长或 entry 数的人为上限。** 旧 200 会话 / 200 MiB / 64 MiB / 60s 阈值不再适用于默认 Web/CLI 导出；显式调用者仍可传入自己的预算。实际容量受磁盘与内存约束，不承诺无限硬件资源。保持单实例一个导出 worker、逐会话读取与校验、逐成员写入私有脱敏暂存目录，全部完成后按成员流式压缩 ZIP 并核验 SHA256（不累积整包正文；压缩一项就回收对应暂存文件），跨会话生命周期统计仅保留所需事件族，不聚合全部原始对话。解析结构深度、重复 ID、尾行、来源 fingerprint、词库扫描安全和不可信内容投影不放宽；无效或正在变化的日志不得悄悄当成成功导出。全选可用绑定冻结预览的紧凑选择标志，不把新出现会话隐式加入。

界面使用「开始脱敏」→「脱敏中…」→「脱敏完成」→「下载 ZIP」。扫描、按会话脱敏、汇总与压缩分别显示真实阶段、已完成会话数或 ZIP 成员数；汇总无确定分母时使用不定进度，不虚构百分比。错误、风险提醒与结果摘要均紧邻下载按钮。进度查询使用认证同源请求和每次操作随机标识，只返回阶段与计数，不回传路径、标题、正文或原始 ID。

仅在私有临时目录写**已脱敏**数据。Web 导出使用与浏览器请求解耦的后台任务，随机任务标识保存在同源浏览器本地，刷新、关闭面板、暂时断网后可重新查询同一任务，不重新计算、不重复生成。各阶段及逐会话/逐成员计数从 worker 实际产生；取消在读取、会话处理和压缩块边界协作生效，任务停稳前不释放独占租约。原子保存阶段不接受取消，避免报告已取消却留下成功档案。磁盘耗尽或异常不发布半包；只有已完成档案可下载。

**导出记录为持久本地档案**：完成后在进程私有临时租约内写 ZIP、固定安全元数据和整包 SHA256；原子目录重命名到私有档案目录。编号只使用随机本地标识，不含原始路径或会话 ID。可在导出记录中查看时间、体积、内容档位，校验后重复下载；只有明确确认的手动删除才移除已完成档案，不自动过期，不删除原始会话。旧规则档案按生成时规则保留，重新分享须明确确认；全文仍需风险确认。下载使用跨进程共享租约，删除使用独占租约并原子移入清理租约，避免并发下载途中误删。未完成 ZIP 永不对外下载。Content-Disposition 使用安全文件名、Cache-Control no-store、附件与 nosniff。

进程正常停止、取消或失败自动清理过滤/压缩过程文件；Linux 重启只回收经核实死亡的私有租约（含本流程已知子目录），绝不删除完成档案或不明目录。已原子提交的档案在服务重启后可按任务标识恢复；未提交的任务不冒充完成，提示重新导出，不盲目从不可信半成品续算。Windows/macOS 暂未具备同 Linux 等价的死进程识别，正常清理可用，异常残留保守保留。旧同步 API/CLI 的一次性预审句柄维持兼容，Web 新流程使用留档机制。

### 4.3 CLI 同一服务

保留 `xsgent audit export` 的当前 --format/--multi/--since/--out/--include-messages/--dry-run 参数行为的安全部分，新增参数通过现有 Click command 或 `audit bundle`（二者选一，不做两套）调用相同选择、预审、生成 service。提议示例（参数尚未实施）：

```bash
xsgent audit bundle --from 2030-01-02T00:00:00+08:00 --to 2030-01-03T00:00:00+08:00 --mode stats --redact strict --dry-run
xsgent audit bundle --from 2030-01-02T00:00:00+08:00 --to 2030-01-03T00:00:00+08:00 --mode stats --redact strict --out audit.zip
```

实际 selected/text IDs 可通过本机选择清单传入，禁止把敏感词或真实凭证作为命令行参数（shell 历史/进程列表）；使用私有词库或显式交互/stdin。CLI 全文需清晰显示选择和范围、严格预审；非交互可用显式 confirm flag/计划句柄，但不默默全选。既有 --unsafe-no-redact 仅本机 CLI 明确独立 raw 路径，要求显式当前确认/输出、UNREDACTED 文件名和 manifest/文档标识、私有文件权限，不经安全 bundle、不支持 HTTP/remote UI/默认分享，不能与 safe 模式混用；若用户不需要兼容则后续单独废弃。所有 dry-run 默认不回显真实 scope.cwd、规则值等（现 CLI multi raw scope 回显要整改），失败只显示 code 与匿名定位。

## 5. Web UI：两阶段、状态归一、明确选择

延续原生模块和 0040 W2 state/reducer 方式。不要在巨型 audit.js 再堆整套导出状态；新增最小纯 `audit_export_state.js`（建议）与小 UI controller，用既有 modal/focus/permission/error 组件。后端为事实源，UI 仅维护筛选草稿、候选、selected/text set、policy draft、previewGeneration、plan state。应允许同一会话在两种树排序切换保持选择。

1. 筛选面板：今天/近 24h/3d/7d/30d/自定义带时区时间；项目、模型、类型、标题可选，empty 默认排除，归档/child 显式展开。树按 date→workspace→session / workspace→date→session；三级全选/取消/半选（对当前匹配范围并说明分页全选边界），显示本机标题或匿名 ID（日常管理已授权，导出只用 alias）、活动区间、回合/Token/已知费用、估算 stats/text 大小与归档/子会话标记。**默认零选择**，不能把当前页全选误当全库；新增匹配会话不自动进入已冻结选择。
2. 内容面板：stats_only 默认；用户逐条勾全文或一键对当前已选项全勾，提示全文只包含窗口内部分/完整，会话外历史需明确选择。sections、cost、strict、词库/临时词独立控制；显示选中总量、全文条数、未知/缺失 coverage、上限。用户词库管理独立小面板，只在用户明确查看时显示原词，默认遮蔽，不将原值传入 audit DOM/URL/日志；用户调整后触发 CAS 保存或仅本次生效。
3. 预审：非阻塞进度与可取消；成功提示规则类型/命中数/省略类别/包大小/局限，不返回任何真实片段。改变任一筛选、范围、词库、选择、policy 或 session 切换令 plan 无效；新结果必须与 generation 一致，旧响应不能覆盖。规则冲突/断线或 server 已生成未送达显示 unknown，不自动创建新包；先获取当前 plan 状态或重新明确预审。
4. 下载：显示确认 scope、全文选中项及风险；用户确认才调用 bundle，按 operationId 单飞；busy 禁止重复下载/误提交，不在失败时暗中重试为更宽松模式。取消/关闭清理临时计划，不能删除源会话。显示实际文件收到与 server generated 区别，响应流中断不能报告已完成。默认 no external links、no raw report copy。键盘/焦点、ESC、窄屏 390px、reduced motion、ARIA 树/checkbox 复用 0042 视觉与 W2 规范。

## 6. 实施切片（原稿三批拆为安全可验收的 4 批）

| PR | 优先级 | 目标与文件 | 合入标准 |
|---|---|---|---|
| 44-A | P0 | `app/audit/redact.py`、exporter 的共享安全出口、旧 CLI/Web 下载与 dry-run 边界、typed privacy projection、规则 v1/v2 解析 | 合成泄漏复现全部封闭；标准/严格自定义生效、未知/错误 fail-closed；旧导出无隐式原文；没有新 UI |
| 44-B | P0/P1 | 显式 scope/snapshot 与选中 events reducer，aggregator/rsi/choices/trace、分层包与资源限制、API/CLI | 多会话/子会话+全局来源范围隔离；预审与下载同一快照；竞态/超限/取消安全，ZIP 自检 |
| 44-C | P1 | /redact-rules 管理、原子 CAS/缓存版本、认证/同源、literal 试测 | 两进程/两客户端 stale 拒绝，无泄漏/no-store；缺规则文件、无效文件、符号链接/权限、危险 regex/超限全覆盖 |
| 44-D | P1 | Web 双阶段筛选/选择/预审/下载/词库界面，原生 ESM | 真 Chromium E2E + pure reducer；旧响应/冲突/取消/全文确认与实际 ZIP 独立解包一致 |

44-A 先于 B/C，B 与 C 可按合约并行；44-D 必须等后端 no-leak gate 和规则 CAS 稳定。44-A 可以把未完成的 legacy full export 暂时显式阻断，不能留下旧路径作为绕过新安全策略的 fallback。0042 W3 提供设置锁与 CAS 模式和恢复测试（规则单文件使用同原语、独立 domain revision，不把私有词库塞进主设置整表）；0043 提供计量定义与归约，44-B 消费该定义，不重写它。0042 W2 与 44-D 共用迟到响应测试模式；不要等待所有审计成本优化才修复已证实的出口泄漏。未经明确批准禁止真实数据外发，CI 全程 synthetic。

## 7. 验收与测试矩阵

| Case | 样本/故障注入 | 必须断言 |
|---|---|---|
| S01 | 合成 root A/child A1/未选 B，各有同类计数与词 | A 范围仅 A；选 A1 后只计一次；B 的标记、事件、计数和文件全无 |
| S02 | from 前/等于 from/等于 to、时区切换、DST、mtime 与事件不一致、zero-turn/legacy | 半开区间准确，无未知时间假归属；scope 标注完整度 |
| S03 | choices/traces 未选 B、无 sid、窗口外记录，RSI 多树 | 只按选中事件聚合；全局缓存/旧 summary 不混入；未知覆盖显式 |
| S04 | stats_only 输入 message/command/args/输出/画像/错误/key/未知字段含独立 canary | 解包所有 entry/名字/JSON/MD/HTML/manifest/报告/HTTP 错误/log 中均无 canary；数值统计正确、结构字段允许 |
| S05 | selected_text 仅 A；归档 segment+活跃尾部，压缩/重复 event_id/非法 JSON、图像/编码 | 仅 A 逐行合法 JSON；关系 alias 一致，partial/omission 诚实，未选 child/raw/archive/output/log 不存在 |
| S06 | 同实体跨 title、正文、动态 key、结构字段、JSONL、摘要、ZIP路径；重叠/假 placeholder、中英文、多字节 | 单包关系一致；无裸哈希、映射表、原位置泄漏，结构键不变、引用可核对、碰撞不丢条目；不同包 alias 不默认持久关联 |
| S07 | synthetic 凭证/私钥/认证头/数字密钥、IP、IPv6、URI、邮箱、路径/UNC、Unicode、转义、多行和危险 HTML/Markdown | L1 两档不可关、严格不少于标准；encode/decode 后扫描无泄漏、不执行脚本/不可远程加载 |
| S08 | v1 root terms/patterns、v2 合法/未知版本/畸形、literal 与非法 regex、超限、文件权限 | 有效旧配置可读取；错误/不可证明有界的正则阻断；保存失败原文件不变、未知不自动继续 |
| S09 | preview 后追加/封存/替换/删源、改规则/选择/价格；两个并发导出 | 固定可核验快照或 409；不读取后来新增正文；独立 alias map、额度/缓存隔离 |
| S10 | 未登录/跨源/非法 ID/plan token 复用/过期、未知 profile | 拒绝无副作用；HTTP 不能 none；无原文错误，规则页与包 no-store |
| S11 | 大行、gzip 高压缩比、上限/磁盘满/deadline、断开、取消、下载失败后重试 | 字节/CPU/内存有界，失败无半包、无 raw temp、清理准确；已完成包可核对、未知不盲重生成 |
| S12 | 规则 CAS 两进程/两标签同 revision、写入失败、缓存更新 | 仅一方成功、另一方 409；锁内 reread，规则版本 cache key/invalidation 正确 |
| S13 | Web 真实流程：筛选→树→选择→仅统/部分全文→临时词→预审→确认下载 | 独立 Python/测试端解包核验所有 entry、alias、manifest SHA、absence canaries、sections，非只看 UI toast |
| S14 | 快速切筛选/会话、多标签编辑规则、取消与迟到响应、键盘/窄屏 | 旧 generation 无效，不自动选择新会话和扩大范围；焦点正常 |

测试落点：现行 `tests/test_audit.py`、`test_audit_v2.py`、`test_audit_correctness_p0.py`、`test_session_storage_compression.py`、`test_rsi_window.py`、`test_web.py` 与 `test_web_e2e_playwright.py`。建议新增 `test_audit_export_scope.py`、`test_audit_redaction_contract.py`、`test_audit_export_snapshot.py`、`test_audit_redact_rules_cas.py` 和 `tests/js/audit_export_state.test.mjs`（提议，非现存文件）。

合成安全测试不得复制真人词库/真实日志，而应注入每个字段/输出通道的不同 canary，对整个归档及解压后的各成员编码/转义/结构进行检查。预审与生成的实际唯一 span/omission 统计应一致；不能靠让测试只搜索一种形式而漏掉 JSON escapes、URL encoding 或 key/report path。检查 ZIP 定长读取、不遍历 source 文件名，manifest 校验不包含自身（自哈希无意义）。安全测试和性能上限不是可选项。

每 PR 过 lint、type、架构 check、定向 pytest、node --test / check:web、协议生成检查（如改 schema），再走既有 Linux/Windows/Chromium/native strict CI。真实包只允许本机人工使用验证，公开测试 artifact 必须 synthetic；不发送真实内容到任何外部模型。

## 8. 完成与回滚

- 导出入口清单和最小权限矩阵齐备；stats_only 无原文路径；全文、子会话和窗口外内容显式授权；不默认收集原始留底和全局日志。
- 各视图由同一选择快照、同一 RedactionSession、同一规则版、同一 0043 指标定义生成，而且不会把选择外统计掺入。
- 用户可在本地维护 literal 规则，旧配置安全兼容，坏配置阻断；规则 revision 与预审/下载关联，真实旧包不能因新增规则而自动视为已更新（需重新导出）。
- 关闭或回滚新 UI 不允许恢复旧未脱敏入口；使用 feature flag 暂时只开放经安全门禁的 stats export，文件格式向后读兼容，生产原文和词库不破坏、不自动删除。正常 revert，而非强推/重写历史。出现可信隐私缺陷应暂停下载并核查已生成包，明确告知用户需要重新生成或撤回共享（无法保证已接收者销毁），不以识别器覆盖作为绝对保证。

### 临时文件与价格快照收尾

见 [0043/0044 收尾审查与修复记录](../research/0043-0044-closure-review.md)。
专用私有下载/预审目录从创建起持有操作系统独占租约，线程取消后须先结算再释放；
自动回收仅限 Linux 同 boot/PID namespace 且明确进程已退出、锁可取得和标记/结构通过校验的残留。
共享临时目录、legacy、身份未知、Windows/macOS 自动回收均保留（正常所有者清理仍可工作）。
价格快照在生成中冻结，用户显式定价优先，默认统计不含金额，opt-in 仅匿名已知估算及覆盖；
完整本地审计允许读取审核及任务板 sidecar，限定作用域导出不扩大源。真实平台与模型仍需另行验收。
