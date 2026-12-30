# 0047 统一结构化脱敏与 LLM 双向隐私代理实施计划

- 状态：核心链路已实现并进入验收（v0.28.0）；本文件保留阶段规划和未实现目标，实际能力边界见附录。
- 审核基线：xStreamGent master `d2e0f06` / v0.27.1。
- 关联：0036 进程环境及沙箱、0038 状态所有权、0042 真实评测、0043 运行经济性、0044 审计导出、0046 版本发布。
- 取代初稿的关键决定：**运行时隐私代理默认关闭；开启后默认识别 Project 标题；同名 Project 共用短码；run_command 必须支持执行前还原；L1 凭据不还原；在工具面板增加脱敏统计。**
- 本文件所有地址、路径、账号、项目名称和短码均为虚构示例；不含真实审计样本。

## 0. 最终产品行为

用户可在 Web 设置 → 隐私与脱敏开启/关闭「模型请求脱敏（默认关闭）」；独立控制「项目名称（开启代理后默认启用）」及其他非凭据类别。CLI/TUI 与同一设置源一致。打开后，模型请求中出现的项目名称、工作区、用户名、地址、邮箱、用户自定义词等替换为局部稳定短码。模型看到可操作的替身，Harness 负责在本地工具调用前恢复真实参数。模型的文字回复在授权的本地界面可显示真实非密钥值；下一轮仍只发送脱敏副本。

示例（仅演示语义；示例短码不是实际 HMAC 结果）：

| 用户本地看到 | 模型看到 | 本地执行 |
|---|---|---|
| 项目 OrchidDemo | Project_bcd234efg567 | 项目列表仍显示 OrchidDemo |
| /home/demo/OrchidDemo | {{WS_abcd234efghi}} | read_file 解析回真实工作区 |
| 工程主机 devbox.internal | {{HOST_bcde345fghij}} | 经审批的目标字段恢复 |
| grep -n 'ready' /home/demo/OrchidDemo/app.log | grep -n 'ready' {{WS_abcd234efghi}}/app.log | 真实路径作为单一参数执行 |
| OPENAI_API_KEY=（密钥） | OPENAI_API_KEY=<REDACTED:secret> | 不提供可逆映射 |

在对话工具面板提供本轮、会话累计和类别统计，以及可展开的「模型实际看到的内容」脱敏预览。代理关闭时显示关闭状态，不产生假脱敏统计；已有审计导出脱敏独立、继续按 0044 运行。

**产品原则：让模型不用知道具体身份字符串，也能完成本地工作；不把隐私变成能力丧失，更不能将还原变相做成权限升级。**

## 1. 当前代码证据与切入点

| 现有位置 | 基线事实 | 改造意图 |
|---|---|---|
| `app/audit/redact.py` | RedactionSession 维护单包计数和映射；redact_text 顺序替换，L4 自定义规则在后；有规则 CAS、安全文件读写 | 保留入口及包级隔离，迁入统一识别引擎 |
| `agent/output_filter.py` | 有命令输出快速凭据清洗，被审计路径复用 | 共享纯凭据识别；不引入 L0→L1 逆依赖 |
| `app/audit/scoped_export.py` / `exporter.py` | 已有范围预审、冻结候选、受控 ZIP 生成 | 沿用批准字节，不另造导出协议 |
| `web/routes/audit.py` | POST /api/audit/redact-rules/test 已有 auth + same-origin、8192 字符上限 | 扩展结构化安全预览，不降低鉴权 |
| `llm.py` | stream_turn、legacy / _stream_once、_stream_protocol 多条请求路径；图像预处理、reasoning 拼接 | 统一最终出站内容转换契约，逐协议验证 |
| `protocols/` | OpenAI Responses、Anthropic、Gemini 等转换及 HTTP 实现 | 保留角色、ID、结构和签名；实际支持范围逐项确认 |
| `agent/structured.py`及 compaction、suggest、web_digest、auto_review、branch | 辅助 LLM 调用不都等同主回合 | 一起覆盖出站入口，不能只保护 chat |
| `agent/loop.py:_execute_tool_inner` | 先安全规则、parse_escalation / parse_write_grant、可选自动评审、审批，后进入运行时 | 在现有门控前生成不可变真实参数，同时保留模型视图 |
| `agent/tools.py:ToolRegistry.execute` | Pydantic 参数解析及严格隔离检查；_run_command、shell_argv、_spawn_command 负责命令及进程 | 执行前检查已准备的真实参数；继续用既有沙箱、环境和进程生命周期 |
| `app/preferences.py:load_known_workspaces` | 已知工作区记录 workspace/place/remote | Project 标题自动取现有记录与会话元数据 |
| `web/static/js/panels.js`、`app.js:projectNameOf` | 项目标题来自 place/root 的 basename，部分远程列表含 remote 前缀 | 服务端共享同语义的标题提取，独立 PROJECT 识别 |
| `config.py:Settings/load_settings` | 实际配置为 config.toml；已有 Web 设置与 CAS 机制 | 新增小型 typed settings；不新建 settings.toml |
| `tests/test_layering.py` | L0 不依赖 L1/L3；含延迟 import 检查 | 新模块登记在 L0，严禁反向访问存储/Agent |

以上基于审核时源码，具体行号随重构变更。实施时以函数名及调用图定位；先确认远端最新 HEAD 和已有未合并工作。

## 2. 参考 Magpie，采用与不采用

这里指 yetone/magpie（usemagpie.ai），不是 Apache 同名项目。参考其公开官方文档及源码：

- [隐私脱敏中文手册](https://usemagpie.ai/docs/zh/masking)
- [隐私与数据边界](https://usemagpie.ai/docs/privacy)
- [Gateway 的脱敏接线](https://github.com/yetone/magpie/blob/main/internal/gateway/redact.go)
- [已知值及历史前缀处理](https://github.com/yetone/magpie/blob/main/internal/redact/known.go)
- [规则包、预览及失败处理](https://github.com/yetone/magpie/blob/main/docs/subsystems/plugin-runtime.md)
- [协议结构误脱敏案例](https://github.com/yetone/magpie/issues/3144)

| Magpie 公开设计 | xStreamGent 取舍 |
|---|---|
| 请求本地替换、响应含流式文本/工具调用恢复 | 采用基本闭环；xStreamGent 能在自身执行边界恢复，不用把所有返回字段一律恢复 |
| 相同值使用相同替身，尽量稳定已发送内容 | 采用会话/接收域内稳定别名；不默认跨导出/跨接收方相关联 |
| 规则识别、用户词、可选本地模型、按类别设置 | 先做确定性规则和 Project 组；本地 PII 模型先不做，不增加模型下载/常驻服务 |
| Mask / Warn / Block 与 Never mask | 第一版仅 Mask/Block 和明确的非密钥类别白名单；Warn 后置，避免误认为已保护；凭据无 Never mask |
| 启用时失败不继续裸发；预览共用实际规则 | 采用，且最终模型 wire payload 上必须可验证 |
| UI 展示本次/历史变更、类别摘要 | 采用统计和本地安全预览；不持久保存原值、敏感值首字符或长度 |
| 还原包括 API 凭据 | 不采用。xStreamGent 保持 L1 单向遮盖；真实认证凭据由既有独立凭据通道提供，不经模型回填 |

参考不是移植整套 Gateway，不新增独立代理服务、插件运行时、HTTP 中间件框架或第二个 Agent 主循环。Magpie 的稳定前缀思路有价值，但缓存复用由提供方决定；本项目不得以保缓存为由保留新发现的明文隐私值。

## 3. 分层与数据所有权

```text
L0  xsgent/redact_engine.py        纯扫描、区间仲裁、HMAC、生成安全文本
L0  xsgent/privacy_proxy.py       小型不可变策略/请求快照、会话映射协议、wire 内容转换
L0  xsgent/protocols/* / llm.py   每协议最终发送前处理；返回模型侧原样响应
L1  agent/output_filter.py        复用纯 L0 凭据检测
L1  agent/privacy_execution.py    本地工具恢复、明确字段策略、命令准备（新增候选）
L1  agent/loop.py / tool runtime / tools.py  原有门控、审批、执行，不复制状态机
L3  app/audit/redact.py           导出范围、规则快照、别名策略、CAS/密钥文件
L3  app/preferences.py / app/turns.py  收集项目标题、注入会话策略
L4  Web/CLI/TUI                   设置、预览、统计投影
```

纯引擎没有文件访问、网络调用、会话管理及 UI 状态。密钥生成/持久化由可信上层负责，L0 只接受 key bytes 或已构造的 scope 对象。不可共享 CAS revision key 与业务 HMAC key。若需要 app 或 L1 调用的独立安全文件原语，应单独评估依赖，不能从 L0 导入 L1 的 hold_io_lock。保留现有调用 API，第一阶段只替换内部实现。

| 数据 | 唯一所有者 | 生命周期 |
|---|---|---|
| 原始用户输入/工具结果/会话 | 既有 Session/SessionStore | 不因代理而覆盖或复制出第二份持久会话 |
| 规则/配置 | 既有 Settings 与审计规则文件 | 使用现有 CAS；启用状态按回合快照 |
| 出站真实到替身映射 | 会话 + provider/account/endpoint 安全域对应的 PrivacyScope | 内存、有界、结束/撤销时清理；不对模型开放 |
| 已发送 alias set | 实际请求/回复的 RequestView | 请求发送前生成，确认发送后的合法别名集合；失败/取消不扩展能力 |
| 执行调用 | PreparedToolCall（不可变） | 一次调用一份；审批内容与实际执行一致 |
| 导出映射 | 单包 ExportScope 或明确接收域稳定 scope | 与模型映射隔离，预审和下载共用同一冻结候选 |
| 统计 | Session 既有遥测事件 + UI 投影 | 仅安全计数，不存 raw/mapping |

## 4. 敏感类别、别名和默认分组

此处 L1~L4 表示敏感信息分类，和软件 L0~L4 分层不是一回事。

| 分类 | 类型 | 默认（代理开启后） | 可恢复范围 |
|---|---|---|---|
| L1 | 密钥、私钥、口令、Authorization、Cookie、JWT、带凭据 URL | 永远 Mask 或 Block | 永不恢复，无可关联短码 |
| L2 | IP（IPv4/IPv6）、HOST、EMAIL、SSH、URL | mask；按类别可关，危险凭据不可关 | 明确字段、无 L1 成分 |
| L3 | WS、PATH、USER、PROJECT | mask；Project 独立开关 | 路径/身份仅有已授权场景，Project 仅标题 |
| L4 | TERM（自定义词） | mask；规则启用时 | 精确 data value；遗留正则默认不可逆 |
| 审计结构 | SESSION、KEY、MODEL、PROVIDER、TOOL 等 | 保持 0044 白名单投影 | 仅导出用，不作为执行参数 |

标准可恢复表示为 `{{TYPE_abcdefghijkl}}`，payload 严格 12 位小写 RFC4648 Base32（a-z2-7）；例子 `{{IP_abcd234efghi}}`。PROJECT 的显示形式特例为 `Project_abcd234efghi`：结构化项目标题、导出表格和 UI 直接呈现这个易读标签；对自由文本需要精确边界时使用 `{{Project_abcd234efghi}}`。模型提示词约定复制完整括号别名；PROJECT 不作为工作区 ID 或路径引用。不可逆占位固定 `<REDACTED:kind>`，不带值、长度、首字母或哈希。安全规则不可被用户自定义词覆盖。

### 4.1 别名密码学

- HMAC-SHA256，以 32 字节 CSPRNG secret key 为密钥；编码输入包含 version、purpose、scope、type、value，使用无歧义长度前缀。不要把 HMAC key 当作可以公开的 salt。
- 使用 digest 的前 60 bits（完整 Base32 编码后取前 12 字符）；固定宽度，避免根据扫描顺序扩展。100,000 个实体时生日近似碰撞概率 4.34e-9。发现不同原值同别名时中止该候选/请求，记录无原值错误，显式重新建立 scope，绝不能静默合并。
- audit 默认随机每包 key；可选明确选择某个接收方/用途/项目域的跨包稳定 key（非全局稳定），设置页说明同一 token 可被关联。代理用独立 purpose 与 endpoint/account/provider/session scope。缓存与重试在同 scope 稳定。跨 provider 切换不能把旧别名自动授权给新 provider。
- 同类自由文本精确值使用原文派生；仅 DNS hostname 可规范大小写，邮箱 local-part、Linux path/username、Windows 路径原写法不要统一 casefold。若用户规则不区分大小写，匹配可 casefold，**还原映射必须精确保持每个原始拼写**。审计选择等价归并时不进入可执行映射。
- 派生函数不进行反向字典搜索。原始映射只登记已向当前安全域发送的合法值。任何输入伪造形似 alias 的字符串先按普通不可信文本处理。
- 常驻稳定审计密钥（仅显式启用时）位于 xsgent_home() 下专用私有目录，原子写、独占创建、跨进程协调、POSIX owner/0600/单链接/no-follow、Windows ACL/reparse 检查。缺失正常首次创建；权限/文件异常、并发超时、损坏时中止该模式，不读取其他 key，不静默重置。轮换仅影响未来 scope，不声称抹除已导出数据或已发送请求。
- 参考 [RFC4648](https://www.rfc-editor.org/rfc/rfc4648.html)、[RFC5321](https://www.rfc-editor.org/rfc/rfc5321.html)、[NIST SP 800-188](https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-188.pdf)。别名化不是匿名化或端到端加密；仍可能暴露数据的关系、内容和频率。

### 4.2 自动 Project 脱敏组（本轮新增硬需求）

1. 不创建 Project 数据库、不新增 UUID、不管理标题唯一性。直接从当前会话 workspace/place/root、已知 workspaces 和导出选择中的工作区提取现有显示名；必要时包含显式标题字段（如果未来已有该字段，优先使用）。
2. 服务端新增纯函数 `project_title_from_workspace(place, remote, explicit_title=None)`，精确对齐 Web basename 的 POSIX/Windows/UNC/远端路径语义。不要对远端 Linux 路径调用本机 resolve。远端前缀若含主机信息，分别进入 HOST/USER 检测；不要因为只取 basename 而遗漏整个原始显示名。
3. 以标题文本为 HMAC 值：相同标题在同 scope 得同一 Project 短码。重名照常共享；不同根目录仍依靠既有真实 workspace 区分，`Project_*` 永远不是工具授权标识。标题变更产生新短码，历史文本无需修改；规则快照记录旧标题（仅本地内存），当前新会话正常识别新名称。
4. 将标题加入默认规则组，作为 PROJECT 专门候选，比普通 TERM 优先，但低于凭据、复合结构和完整工作区路径。标题出现在整条路径时以 WS/PATH 为优先，不破坏路径可恢复性；独立出现时显示 Project_xxx。
5. 标题精确边界匹配，不把 common/短词无限子串替换（例如项目叫 app，不应改变 application）。单字或通用短名只结构化标题字段及明确分词上下文匹配；不确定时提示用户加入额外自定义词/规则。标题包含凭据时一律 L1 优先，整体不复原。
6. 代理启用后 `mask_project_titles=true` 默认；设置独立可关闭。审计导出有对应默认开启的规则类别，受独立导出配置控制，与模型开关解耦；stats_only 本来就匿名化 workspace 字段，不能因关 PROJECT 而输出真实 workspace。正常本地 Project 导航始终可见原始标题。
7. 新增、隐藏、删除、改名项目时随既有工作区数据自然更新；隐藏项目排除 UI 不等于脱敏豁免。后台导出必须纳入被选择历史会话的真实工作区标题；不同项目同名不造成路径或权限变化。

## 5. 统一 Span 引擎详细实现

### 5.1 建议最小接口

```python
@dataclass(frozen=True)
class Span:
    start: int      # Python Unicode code point offset
    end: int
    kind: str
    priority: int
    reversible: bool
    source: str     # builtin/project/custom/explicit-field; not raw value

@dataclass(frozen=True)
class RedactionResult:
    text: str
    segments: tuple[SafeSegment, ...]  # literal/alias/irreversible, trusted internal provenance
    counts: Mapping[str, int]
    status: str

def redact(text, *, policy_snapshot, scope) -> RedactionResult: ...
def resolve_exact(alias, *, issued_aliases, allowed_kinds) -> str: ...
```

类型名为建议，优先复用现有 dataclass/Pydantic；不在日志、repr、异常、跨线程事件里自动打印含原值的对象。

### 5.2 处理顺序

1. 受控预处理原始文本；检测并逃逸外来占位符形状、处理控制字符；不盲跳过所有形似已脱敏 token。
2. 收集 L1 凭据全部候选。包含 PEM、凭据字段、认证头、带账号密码 URL、常见 token、Cookie、嵌套 JSON 配置字段及既有数字凭据策略。测试先锁住原输出清洗覆盖率。
3. 解析复合结构：结构化 JSON value/URL/SSH/邮箱（保留 scheme、port 等允许结构，但内嵌任一 L1 字段必须单向遮盖；无法安全拆分则整段不可逆）。URL 处理重复 query 参数、大小写参数名、百分号编码、userinfo、fragment、IPv6 方括号、私有路径及自定义词。公开域名允许列表只放行 host 本身，不放行同 URL 的 path/query/fragment。
4. 识别路径、注册工作区、OS 用户目录、IP/网段、内部 hostname、标题，以及显式上下文数据字段。保留文档示例 IP、loopback 等现有合理例外，控制版本号误判；用户定义的敏感词和 L1 识别优先于一般例外。Unix 大小写、Windows 驱动器/UNC、中文/空格、混合换行均覆盖。
5. PROJECT 精确匹配、用户关键词最长命中、受限遗留正则。正则不得无限回溯；有长度/复杂度/执行时间硬上限。无法可靠限制的规则只允许 literal 或隔离执行，超限 Block。不要将任意规则放在 async loop 中无界运行。
6. 区间仲裁：同类最长、明确确定性 tie-break。若 L1 与复合实体仅部分交叉，必须遮盖完整风险区域或拆分所有敏感子区间，不能因为已有 L1 选中就丢弃整个复合实体，造成用户名/IP/路径泄露。任意重叠后仍可见的敏感碎片必须进入 union 保守遮盖。所有非重叠段一次拼接。仅内部生成的 SafeSegment 允许幂等再投影，外来 placeholder 不获得信任。
7. 更新 scope map（仅可恢复且未含 L1）；生成计数。初始建议约束：请求最大可处理文本体积 8 MiB、单会话映射 100,000 项且总内存上限 16 MiB，单字段候选数/规则长度可配置并有硬上限；先通过压力测试再确定正式值。超限报告 safe reason，不静默淘汰仍会被引用的映射。
8. 只输出脱敏字符串与安全元数据；预览需要位置时使用原始 code point 范围和脱敏范围，Web 明确转换 UTF-16 或直接由分段文本渲染。禁止原文、map、key、秘密原始长度进入导出与统计。

## 6. Phase A/B：审计与 Web 预审

### 6.1 后端迁移（47-A，先落地）

- 先为 `redact.py`、`output_filter.py` 建立旧行为黄金样本：敏感字段不得新增明文；不是为了保留旧 token 格式而牺牲安全。
- 新引擎通过共享纯 L0 凭据识别替代 L1 的重复规则；`output_filter` 仍在原有本地路径提供快速清洗。
- RedactionSession 对外 API 不变，内部委托新引擎。保留 strict/standard 与 stats_only 白名单。审计规则文件旧版本兼容读取，不自动覆盖用户规则；新增 alias_scope（per_export 默认 / recipient_scope 显式）和 mask_project_titles。旧包保持原状，无批量重写历史。
- Project 标题由实际 export scope 及会话 metadata 收集，而非 UI 全局 state 中猜测；所有结构化字段及文本分别经过正确投影。
- 0044 候选冻结、规则 revision、授权、TTL/单次下载、不含 raw、审计 ZIP 路径边界必须原样保留。预览、最终打包同一 scope；不能确认后重新计算另一个结果。
- 审计失败时不产生可下载的半脱敏文件；旧候选也不得因新规则被错误消费。完成后旧逐条 regex 如不再使用，删除而非双引擎长期运行。

### 6.2 Web 预览（47-B）

沿用 `/api/audit/redact-rules/test`：auth AND same-origin，原 8192 字符限制、off-thread、no-store 保留。测试文本本由调用者输入，客户端可自行显示其左栏；服务端默认只返回脱敏文本、范围、类型、短码、计数和是否可恢复。对生产历史内容，左栏默认不返回原文，除非现有授权主体依法有权查看该会话，且显式请求一次受限本地展示。远端 Web 不以 localhost 或反代地址自动判定可信。

建议新增纯 ESM `redact_preview_state.js` 与轻量 `redact_preview.js`，不引入框架：
- 左原文/右脱敏并排、移动端切换、未变化折叠、双向点击定位。
- Project 独立标签，设置页列出已找到标题数量；用户自定义项预览只显示其规则定义。
- L1 不作 reveal 卡，不展示首字符/长度/可逆 token。凭据只显示种类和计数。
- 原文展示仅当前授权浏览器、短时内存、不缓存/复制到导出；严格 textContent，HTML/Markdown 注入测试。
- 预览显示使用的规则 revision、scope 类型及覆盖状态；规则并发修改提示重新生成，禁止点击已过期候选。
- 浏览器无需接收完整映射表，避免全局 window、localStorage、跨 tab 同步及 telemetry 泄露。

## 7. Phase C：模型出站代理（默认关闭）

### 7.1 设置及开关

建议将以下字段纳入现有 `config.toml` 中 typed Settings（具体命名沿项目风格，以下为契约）：

```toml
[privacy_proxy]
enabled = false
profile = "strict"
mask_project_titles = true
mask_paths = true
mask_hosts = true
mask_ips = true
mask_users = true
mask_emails = true
mask_custom_terms = true
# 开启后默认适用于所有外部模型路由；空 providers 不表示“保护零个”
providers = []
# 预览不持久化，统计可安全持久化
keep_safe_stats = true
```

- 现有配置缺字段维持 enabled=false；升级安装不得自动开启。设置导航独立区，主开关及 Project 分开；显示生效范围、限制和启用后需要重新建立会话映射的行为。
- 禁止用户用类别设置取消 L1 单向处理。Provider 特例只允许在明确选择的可信路由使用；不能依据 SDK 名、模型名称或 localhost 标签自动判为安全。Provider/account/endpoint 绑定在请求快照里；路由切换/回退仍遵守原启用状态，未支持的路由不能裸发。
- 设置变更通过既有 CAS/跨标签页一致性路径；对正在进行的请求不半途改写。收紧为下一次请求强制生效，若用户立即停止保护外发则取消待发送请求；关闭保护需显式确认风险、下一新回合生效。已生成的别名在当前调用结算前仍须受原策略约束。显示 pending / active / off 状态。
- CLI/TUI 使用同一 Settings，不为三个端复制实现。可支持会话覆盖 inherit/on/off（off 显式确认，不因异常回退）。代理关闭并不关闭 0044 审计规则及既有命令输出密钥过滤。

### 7.2 模型输入究竟在哪层处理

构造正常会话 → 请求快照 → 协议转换与附加内容 → 最终内容字段转换 → wire 验证 → 发送。实现放在现有 LLM/protocol transport 边界，不只在主 Agent 的 message list 做替换。所有 SDK/原生 HTTP 发送入口须登记测试：OpenAI Chat、Responses、Anthropic Messages、Gemini；当前不支持的路径标记 unavailable 而非假称已覆盖。

- 文本：system、user、assistant、tool result、工具 schema 描述/example 中发现的 sensitive data 及附加 instruction。工具名称、参数 key、JSON schema 类型/enum、required、角色、request/tool_call ID、控制字段不通用递归替换；若固定 enum 或结构字段本身含需保护的值，Block 或由显式 schema 适配器安全转换，不能悄悄破坏协议。
- 历史 tool call 的参数重新投影（结构化 JSON parse 后处理允许内容），并保证消息和 tool result 正确配对。保留结构化输出验证；不能把 placeholder 直接写成 JSON key 或协议 ID。
- API 请求的真实认证头、必要 transport endpoint/credential 本来就必须给经配置的供应商；不能误当 prompt 清洗，也不能复制到内容。错误日志和 HTTP hooks 只记录安全元数据。
- OpenAI reasoning_content、Anthropic thinking signature、Gemini thoughtSignature、Responses encrypted reasoning 等 vendor-bound opaque 字段不得拆改；仅原服务域合法原样复用。换路由、无法验证 provenance 或无法保证受保护字段的语义时按协议丢弃允许丢弃的历史项，不能伪造签名；不允许就 Block。
- 主回合、structured、compaction、suggest、web_digest、auto_review、branch worker、标题/意图等任何辅助 LLM 调用，必须统一传 PrivacyPolicySnapshot；不存在“辅助模型不算外发”的例外。若不能获取策略，启用模式 fail-closed。
- 非文本：本地图像 OCR、PDF/文件、截图、音频、base64、data URL、image_url remote fetch 可能含隐私，首版不承诺已脱敏。启用模式下没有受支持处理流程即 Block，提供显式的一次性授权/切本地处理，不能隐藏失败自动发原件。
- 请求体序列化后在假 transport 捕获真实 wire 检验，所有出口入口覆盖。失败返回 PRIVACY_OUTBOUND_BLOCKED/UNSUPPORTED，0 次真实网络发送；无 retry bypass。禁止把红线失败记录成成功或复用未经检查的 SDK 请求对象。

### 7.3 映射、前缀和恢复

- 只保留必要性：当前会话、接收域、已签发值；不能全局 lookup/共享 audit map；并发任务使用锁或原子快照。
- 同 scope 同原值同别名，尽量保持历史发送字节稳定。借鉴 Magpie 已发内容前缀跟踪，记录安全内容指纹和规则 generation；绝不因为缓存目标允许新发现的敏感值继续裸发。规则收紧/新标题识别导致历史需要重新脱敏时，明确失效对应前缀；记录重建原因，不宣传“保证 KV Cache”。
- 进程重启/会话恢复：通过原 canonical session 和规则重建新 scope；既有响应中的旧占位符若未在本次新 scope 真实重新签发，则视为失效。不要用 HMAC 穷举反推，要求重新读取/重发必要数据。首版不持久化 reverse map，不引入加密映射数据库。
- branch/fork 只继承必要规则和合法已发送别名的最小范围；不自动继承跨供应商反向表，子分支的外部/文件权限仍各自校验。

## 8. Phase D：本地双向还原与 run_command（核心实施）

### 8.1 入站处理不能在 llm.py 泛化替换

模型响应保存模型视图；界面可用显示层 StreamRehydrator 局部展示（只对可恢复非密钥文字、不执行）。工具调用等完整 JSON 组装成功后再进入 **执行准备器**。LLM 层不负责 shell 引号、审批、路径解析，也不允许把模型侧 arguments 直接改成真实参数后散播给所有扩展。

原本调用入口保持现有结构：

```text
模型 ToolCall(kind/name/id + 完整 JSON)
  → 原始结构/Pydantic 及完整性校验
  → PrivacyExecution.prepare（字段策略 + 别名范围 + 命令编译）
  → PreparedToolCall(真实参数的不可变快照)
  → 现有 permission rule / escalation / write_grant / auto-review / approval
  → 现有 sandbox / environment / registry execution
  → 本地真实结果，既有 output_filter
  → 模型下次出站脱敏（含错误/后台结果/验证）
```

重要：当前 `_execute_tool_inner` 一开始对 command_prefix 做规则判定，随后 parse_escalation、parse_write_grant 等，因此准备动作必须发生在这些操作之前，不能在 `ToolRegistry.execute` 内临时还原。优先把 prepare 置于所有 model-origin tool calls 的公共进入点，并沿既有结算传递同一份 call；同时覆盖直连 CLI/remote/验证入口的适用性。现有模型 tool_call ID、顺序、结算和取消不变。原始结构校验和真实参数校验均通过；不可变快照包含 policy revision、workspace identity、call digest、shell dialect、精确参数。审批后若目标、参数、规则、scope/权限变更，重新准备审批或拒绝，禁止改写已审批命令。

### 8.2 明确字段还原矩阵

| 入口 | 可以恢复 | 默认不恢复/特别规则 |
|---|---|---|
| read_file/list_dir/glob/grep | 其 schema 真实 path/root，grep 已知 data pattern（按匹配模式转义） | 路径拼接后走原 confined root/read-only root/符号链接检查 |
| write_file/edit_file/multi_edit | 文件路径，显式确认的结构化文本替换、old_text/new_text 中完整数据字面量 | L1、可执行代码中的任意占位符不得隐式展开；覆写内容完整审查和原有写权限 |
| run_command | 静态数据参数里的 WS/PATH/USER/HOST/IP/TERM 等允许别名（见下节） | 不恢复命令名、选项名、shell 语法、环境变量名、授权字段、任意脚本源码 |
| ssh | 受信任配置中主机、账号、端口等明确字段（原权限/准入另校验） | 真实凭据独立认证；不能将敏感值以恢复方式外发到任意主机 |
| result_read / result_search | 已授权留底引用及明确 data pattern | 不凭假 id 读取其他会话 |
| web_search/web_fetch、外部 HTTP、MCP、插件 | 默认无自动原值恢复 | 若确需真实数据发向服务，独立目的地及授权；不因“只读”就放行 |
| tool_name、JSON key、approval mode、writable_roots 之外的授权控制、ID | 不可用 alias 改写控制语义 | writable_roots 如果支持真实路径候选必须由既有 parse_write_grant 后显式审批；首版拒绝 alias 升权 |

未知工具默认没有还原策略；含占位符的 actionable 字段拒绝执行并返回安全错误。纯文本展示可保留未识别 token。对敏感内容写入代码/配置应遵循现有审批和实际文件语义校验，不自动把占位符全部替换进脚本。

### 8.3 run_command 的正式设计（不是禁用命令）

目标：常见文件查找、日志分析、编译、测试、SSH 等命令继续使用真实信息；**已还原字符串永远作为数据参数而不是新的 shell 源代码。** 建议分 2 条路径实现，沿用当前 `run_command`，不增加新的常驻工具：

**D1：结构化 argv 模式（优先实现，Linux/Windows 一致）**

在 `RunCommandArgs` 向后兼容增加可选 `argv` 字段，command 与 argv 恰有其一；原有 command 路径无 alias 时不改变行为。argv 是字符串数组，不接受 shell 解释器表达式。解析每个参数中有边界的合法 alias，复原后仍是同一个参数，不二次分词、不 shell expansion。命令本体及选项结构静态明确，不允许把 alias 用作 executable/option/control name，也不随意把数据变成选项：已知 CLI 支持时用 -- 终止选项；恢复的值以 -/-- 或 Windows 特殊前缀开头时由命令合同确认安全，否则拒绝。不通过 shell 执行 argv；仍将准确 argv 传 `provider.confine` 和现有进程组、Job、环境清洗、超时/后台作业逻辑，避免调用另一套裸 subprocess。Windows 原生 .cmd/.bat、脚本解释器及特殊命令行解析需显式处理或 Block，不能声称 create_subprocess_exec 万能。

模型侧：
```json
{"argv":["grep","-n","ready","{{WS_abcd234efghi}}/app.log"]}
```
本地执行器：在已验证 root 内将真实绝对路径作为一个数据参数传入 grep；路径含空格或 shell 元字符仍不产生新参数/命令。

**D2：传统 command 字符串还原（必须支持，逐平台语义）**

- 无占位符时完全走既有处理；启用代理下，有 alias 的 command 由小型确定性命令编译器处理。第一批支持静态普通命令、单个/连续 literal 参数、合法路径后缀、常见静态管道/重定向（仅在有已测试语法解析、安全目标明确及严格隔离时陆续放开）。不要用 shlex.split 后无差别拼回完整 shell（会改变管道、引号与动态行为）。
- POSIX：只允许在已确认的普通 word/literal 数据位置插入；优先转换单命令为 argv。需要 shell 的受支持静态模板使用独立数据绑定或逐 word 安全引用编译，保证真实值的引号、空格、换行、美元符号等不会变成命令结构。不可在动态 substitution、变量赋值控制位置、here-doc、eval、解释器脚本体、shell 选项/程序名等位置自动恢复；复杂脚本提供明确参数传递方式。不要对原整条命令做 .replace()，也不要 shlex.quote 后塞入原来的双引号上下文。
- Windows：原 `shell_argv` 是 cmd.exe /d /s /c，原 `_spawn_command` 部分走 create_subprocess_shell；CMD 的 %、!、^、&、|、CRLF 与 POSIX 不同。首版 alias 恢复推荐 native argv；CMD 内建/复杂引用必须有专用编译与原生 Windows CI，否则拒绝并建议 argv 或结构化文件工具。PowerShell 若有明确后端再单独实现；绝不套 POSIX quote。
- 演示：`ls {{WS_abcd234efghi}}`、`grep -n 'ready' {{WS_abcd234efghi}}/app.log` 应可恢复执行；真实路径可能含空格或单引号，确认 argv 实际内容和 shell 命令数量。复杂 `python -c ...` 不在代码字符串中悄悄恢复，改为 python 脚本 + argv 数据参数；若任务确需脚本内真实值，需显式文件内容恢复且经过独立写权限。
- 缺少完整括号、unknown/expired/cross-session alias、意外占位符拼接、解析不确定或超限 → 不执行，明确错误 PRIVACY_ALIAS_INVALID / PRIVACY_COMMAND_UNSAFE，返回修复建议（保留占位符、重读数据或使用 argv）。不可 fuzzy/fallback 为原样执行，也不要自动关代理。
- 规则覆盖不是靠黑名单宣称绝对安全。对能执行任意代码的命令，即使别名恢复正确也仍可外发数据。**本地自动恢复只在真实目标、隔离能力和允许的数据流可证明时启用**。Linux strict bwrap 验证断网后可自动继续本地读写（仍受既有权限）；Windows/Landlock/macOS 等未验证网络隔离时，不能把 read_only/deny 配置当成已经断网。没有保证的场景需用户明确批准真实命令和目的地或拒绝本次恢复；不允许通过变更 SandboxMode 绕过保护。

### 8.4 外部目的地、审批与 UI

还原能力与访问许可是两回事。网络查询、远端 SSH/MCP、外部写入及可外发 shell 的安全判定基于真实执行目的地；未知目的地不自动还原。已登记主机为用户请求的合法目标时，可在原有 SSH 认证和批准下只恢复连接参数；其他敏感文本不得自动转移。外部 auto_review 模型的评审输入也必须出站脱敏；本地确定性政策及用户审批看到真实动作和风险，不能让远端评审器绕过代理看到 raw。若远端评审无法理解脱敏后的危险语义，强制走本地/人工批准。

审批持证调用的摘要不能包含 L1 凭据，普通身份/路径仅在授权用户界面展示。绑定 policy/call digest 及 actual command/argv，取消时无 process spawn，无残留 map 权限；执行前最终核对。拒绝命令可建议结构化工具，但禁止另走 CLI、远端或脚本间接绕过。stderr、异常、后台 job 日志、验证工具及 result_read 留底重读全部走 LLM 出站检查；不依赖终端是否显示明文。

### 8.5 流式展示状态机

长度边界依据合法别名 grammar 计算（含 Project 特例），不写死 24 字符。分片只对纯展示文本逐码点缓存可能的 alias 前缀，完整匹配并已签发时恢复；普通 JSON/Markdown 花括号正常透传；流尾 flush 未闭合符号并标记 unresolved。最大缓存严格有界。工具 arguments 等完成 JSON 后处理，绝不边收 token 边执行。对签名/加密推理、ID、链接安全标签、tool metadata 等不通用应用 display rehydrate。用户所见文本与模型所见文本分别投影，同一 response 不被原始值反向污染并存为下一轮 raw vendor history。

## 9. 设置 UI + 工具面板统计（47-E，本轮新增）

### 9.1 设置页

建议新增「隐私与脱敏」分组，而非独立复杂控制台：
- 总开关 **模型请求脱敏**：默认关闭，显示“关闭 / 已开启 / 正等待当前回合结算 / 已拦截”；保存沿用配置 CAS。
- 默认组：密钥（锁定不可关闭）、网络/IP、账号/邮箱、工作区/路径、**Project 名称**、自定义关键词。Project 单独开关，默认 true（总开关 off 时无效）。
- Provider/会话范围，预览测试，简单增删词。标题自动识别计数，用户不需要手工把每个项目名称录入。规则更改只影响后续快照；在途不发生漂移。
- 说明哪些数据仍可能泄露、何处可恢复、哪些未支持内容会被拦截；不宣称 anonymized。
- 设置不要将配置里的原始词、密钥或 map 打进普通事件/导出；规则设置 API 的授权、同源、no-store 沿用既有安全要求。

### 9.2 工具面板：「脱敏统计」

放在现有会话的工具/命令面板（实际落点先定位 panels.js/inspector.js 的现有工具视图），不是往聊天流刷大量事件。用户可切换「本轮」「本会话」「总览（可选，安全聚合）」。默认显示折叠摘要，展开表格；本地详情与导出审计独立。

| 类别 | 出站命中次数 | 不同实体数（仅可恢复类别的局部 scope） | 还原成功 | 未知/拒绝 | 说明 |
|---|---:|---:|---:|---:|---|
| 密钥 | 3 | — | — | 1 | 单向遮盖或拦截 |
| Project | 12 | 2 | 0 | 0 | Project_xxx 标签（统计仅数量） |
| 工作区/路径 | 18 | 5 | 6 | 1 | read/file 与命令参数 |
| 主机/IP | 7 | 3 | 2 | 0 | 恢复不等于外发授权 |
| 用户/邮箱 | 5 | 2 | 1 | 0 | |
| 自定义词 | 2 | 1 | 1 | 0 | |
| 合计 | 47 | — | 10 | 2 | 数字是演示数据 |

顶部指标：启用状态、已检查请求 X / 实际已发送 Y、拦截 Z、脱敏处理时间 p50/p95、命令还原成功/拒绝/不支持数、脱敏后出站 token 估算变化（明确估算，不能写成已实际省钱）、最后一次处理结果。展示点击进入脱敏后安全 request preview（有权限、短时、有限量），不是原始请求存档。

统计事件建议复用 Session telemetry：
```text
privacy/request_checked   request_id, turn_id, attempt_id, provider类别,
                          settings_revision, outcome, category_counts, processing_ms
privacy/request_sent      request_id, attempt_id, outcome=masked, counts
privacy/tool_restored     call_id, turn_id, tool_name(安全枚举),
                          execution_mode, outcome, restored_counts, reason_code
privacy/scope_reset       reason_code
```
字段只允许结构化白名单，真实值、低熵 hash、首字符、原始长度、可逆表、真实命令/路径/主机严禁写入统计。request_checked 和 request_sent 分开；attempt 重试单独计数，按 request_id / attempt_id 去重，不能每次事件重放重复累加历史。一个 tool_call 成功还原并不等于执行成功，显示独立执行结果；取消/拒绝不计还原成功。秘密类别不做 distinct 统计，防止相关联。并发回合、重连切会话、迟到事件同现有 reducer/session id 约束；新增 tests/js/privacy_state.test.mjs，无 DOM 状态逻辑 + 真 Chromium 场景。

保持默认低开销：代理关闭不运行扫描器/不每步写隐私事件，启用时每请求聚合而非逐 span 事件。安全统计可以持久化并按现有审计可选投影；不同 scope 的 distinct 不相加冒充唯一数量。仅安全计数历史，原文预览只短期内存。

## 10. 失败契约与风险分级

| 情况 | Reason code（建议） | 行为 |
|---|---|---|
| 检测错误/timeout/规则不合法/内存超限 | PRIVACY_SCAN_FAILED / PRIVACY_LIMIT | 拦截，0 outbound send |
| 未覆盖协议/附件 | PRIVACY_UNSUPPORTED | 拦截并告知支持范围 |
| 外部原始目标未授权 | PRIVACY_EGRESS_DENIED | 禁止工具恢复发送，不重试降级 |
| 未签发/已过期/格式错误 alias | PRIVACY_ALIAS_INVALID | 0 tool spawn；提示重新取证 |
| 复杂 shell 未知语义 | PRIVACY_COMMAND_UNSAFE | 0 spawn；建议 argv 或原工具 |
| 真实参数权限不符 | 既有权限/沙箱 error | 正常审批/拒绝；不能由代理放行 |
| 别名冲突/密钥不可用 | PRIVACY_SCOPE_INVALID | 停止该请求/导出，明确重建 |
| 审批后策略或真实参数变化 | PRIVACY_APPROVAL_STALE | 重新审批/拒绝 |
| 关闭代理 | 无 scan | 现有正常执行；0044 和凭据过滤不变 |

禁止 fail-open、silent fallback、返回含 raw 的异常。失败路径的重试预算沿用 0043/RepeatGuard，不新增无限自修循环。无全局“匿名化保证”：罕见敏感词、编码/压缩数据、截图、业务语义、未知密钥格式仍可能暴露，用户须获知边界。

## 11. 可独立合并的实施批次

所有批次按 0038 状态所有权原则小步重构，不做巨型框架；每个 PR 有独立可测结果，生产默认代理 off。先测离线 mock，不使用真实私密内容或真实收费模型。

| PR | 修改清单 | 可交付状态 | 合并门禁 |
|---|---|---|---|
| 47-0 基线 | 锁定 0044 黄金样本、主辅 LLM 出口/工具入口清单、Project 数据来源/标题语义、威胁模型及无明文样本 | 审计证据和测试基线 | 现有相关测试全绿；明确 native 能力矩阵；不新增运行功能 |
| 47-A 引擎 | redact_engine.py、测试 layer 登记、凭据识别提取、Span/冲突/HMAC、Project 标题、audit adapter 与默认隔离 | 统一审计脱敏 | R01–R15、原 0044 契约、无新增泄露、legacy compat |
| 47-B 审计预审 | routes/audit、redact_preview_state.js、redact_preview.js、样式、审计规则 CAS/冻结包 | 左右预审及 Project 标签 | R16–R20、JS 单测、Playwright |
| 47-C 出站 | typed config、privacy_proxy.py、llm.py 与协议 adapters、辅助调用、请求快照、safe stats skeleton、设置开关 | 可选 outbound-only 测试模式；尚未完备不向普通用户标成双向可用 | R21–R29；mock wire 无明文；未支持路由失败关闭；总开关仍 off |
| 47-D 执行恢复 | privacy_execution、loop 公共进入、prepared call、ToolRegistry/RunCommandArgs、argv、POSIX 静态 command、Windows native argv、恢复 policy、stream display | 真正闭环，允许用户显式开启；明确平台范围 | R30–R43；实际本地执行、原生 Windows/Linux、权限/取消/egress 注入测试 |
| 47-E 可观测及收尾 | Web 隐私设置完整、工具面板统计/纯 reducer、协议 d.ts、CSS、审计安全计数、文档、历史恢复、跨端 | 完整可用版本 | R44–R50、全量 CI、实际 Web 路径、开关关闭行为一致 |
| 47-F 灰度/评测 | 真实 E1 小规模对照（有批准的模型预算才能跑）、长期错误监测、扩展命令方言或本地识别候选 | 数据决定后续投入 | 指标达标；未达标先撤回对应范围，拒绝为覆盖率破坏安全 |

依赖：47-0 → A → B 与 C；C 通过再 D，E 合并前 D 必须完整；F 独立后续。47-B 不必等模型代理。Phase C/D 未完成前，不能把“开启”按钮误导成全协议可使用。可先开发 feature flag / 隐藏实验入口，完整闭环才正式开放。

## 12. 验收矩阵（均为实施验收目标，本文未运行功能测试）

以下新测试文件名为建议；复用现有 test_audit_redaction_contract.py、test_audit_redact_rules_cas.py、test_audit_export_snapshot.py、test_output_filter.py、test_llm.py、test_protocols.py、test_tools.py、test_list_dir_and_ssh.py、test_p0_strict_sandbox_and_env.py、test_crossplatform_tools_and_timeouts.py、test_web_audit_export_e2e.py 等。

| ID | 测试输入/动作 | 必须观察结果 |
|---|---|---|
| R01 | 同 scope 同值不同扫描顺序 | 别名完全一致 |
| R02 | 同值不同导出包、接收域、provider/account/session | 不同短码，不互逆 |
| R03 | 强制 hash 碰撞 fixture | 确定性拦截，无静默关联 |
| R04 | 脏权限、链接、reparse、并发首次 key 创建 | 合法原子创建；异常 fail-closed |
| R05 | Linux CaseA/casea，邮箱 local-part，大小写用户名 | 还原保持原始精确值 |
| R06 | 复合 URL 含口令/重复 query/百分号/fragment | 所有 L1 单向，其他敏感片段不漏 |
| R07 | SSH、IPv4/IPv6、CIDR、内部域、文档地址、版本号 | 正确分类，无常见误杀 |
| R08 | Windows UNC/drive、远程路径、中文空格、CRLF | 稳定分段，无本机误 resolve |
| R09 | 自定义词局部跨 URL/路径/L1 区间 | 交叉风险区域完整遮盖 |
| R10 | 用户输入伪造 token、重复调用扫描 | 仅可信内部段幂等；无 alias spoof |
| R11 | API key/PEM/JWT/Cookie 多格式及长输入 | 无可逆 map/长度/首字母；超限 block |
| R12 | 项目从已知 workspace 自然加入 | Project_ 代替真实标题；工作目录不变 |
| R13 | 不同真实工作区同名 | 同 Project 短码；实际各自路径 |
| R14 | 新增/隐藏/重命名项目、历史导出 | 规则快照稳定；历史被选中标题仍遮盖 |
| R15 | 项目名短词、完整路径、含敏感词 | 普通代码不乱改，路径和凭据优先 |
| R16 | settings rules CAS 并发修改 | 版本冲突不丢更新 |
| R17 | 审计预览 + 批准 + 下载 | 完全同冻结候选，零 raw map 泄露 |
| R18 | 未授权/跨站/反代请求 reveal | 拒绝，无 raw 回包 |
| R19 | emoji、中文、HTML 注入、移动端双栏 | 高亮准确，文本渲染，无 XSS |
| R20 | stats_only 严格白名单、旧规则迁移 | 原有契约全过，未知字段不泄露 |
| R21 | 关闭代理对照 | 正常请求和行为不变化，无新增 scan |
| R22 | Chat Completions mock 实际 wire | text/schema 描述已遮盖，roles/IDs/enum 完整 |
| R23 | Responses mock tool/reasoning/加密字段 | 结构和签名未被篡改 |
| R24 | Anthropic/Gemini mock 及协议签名 | 实际发送合规；不支持 block |
| R25 | 辅助 structured/compaction/suggest/web_digest/auto_review/branch | 所有出站带有效快照 |
| R26 | 供应商 fallback、400 retry、route change | 不降级裸发；域隔离 |
| R27 | 图片、base64、附件和远端 URL | 未支持内容拦截，不向 vendor 明文 |
| R28 | 新规则发现旧历史明文 | 重新脱敏，前缀失效记录；无缓存优先泄露 |
| R29 | scanner timeout、取消、transport mock 故障 | 0 unsafe send；一次性结算 |
| R30 | 文本流每字符/随机分片、花括号和流尾 | 逐字符正确，无无界缓存 |
| R31 | tool args 多 chunk、缺损和重复 ID | 完整 JSON 后才准备，错误 0 spawn |
| R32 | read_file/grep 用合法路径别名 | 真实文件读取、原路径边界生效 |
| R33 | UNKNOWN、伪造、跨会话、过期 alias | 0 spawn；安全错误 |
| R34 | POSIX argv：空格/引号/命令元字符 | 确定实际 argv，未变为新语法 |
| R35 | POSIX command：普通 ls/grep 和已支持静态语法 | 真正还原执行；复杂语法受控拒绝 |
| R36 | Windows native argv：引号、Unicode、反斜线、特殊字符 | 原生 CI 验证参数无损；不支持 CMD 安全拒绝 |
| R37 | 还原值变程序名/选项/脚本代码 | 拒绝；命令与控制字段不越界 |
| R38 | alias 真实 target 越 workspace/read-only/symlink | 原安全门禁拒绝，不能通过 alias 提权 |
| R39 | 审批后配置/真实参数/工作区变化 | 拒绝或重新审批，无 TOCTOU 偷换 |
| R40 | 真实 tool 连接远端 host、HTTP/MCP | 需明确 egress 准入；未授权 0 外发 |
| R41 | L1 token 试图写文件/命令/外部工具 | 不恢复、不写入秘密 |
| R42 | 后台作业、stderr、验证、result_read、自动评审 | 下一轮 wire 继续遮盖 |
| R43 | 并发、取消、重启、分支、切模型 | scope 隔离、unknown fail-closed，无状态重复结算 |
| R44 | 设置首次升级和总开关/Project 独立开关 | 默认 off；保存刷新/CAS 后一致 |
| R45 | 工具面板计数、不同类别、0 vs unknown | 汇总正确、无 raw/hash/秘密 distinct |
| R46 | retry、事件重放、重连快速切会话 | attempt/id 去重，迟到事件不串会话 |
| R47 | 脱敏统计/错误文案/导出 zip 与浏览器存储扫描 | 无真实值、首字母、映射及密钥 |
| R48 | 81k~256k token 等长文本、多个并发请求 | 内存上限、非阻塞、可取消 |
| R49 | 真 Chromium：打开设置→开启→fake LLM→真实本地工具→统计→关闭 | 完整用户闭环，状态可核实 |
| R50 | 全量 regression、原生 Linux/Windows、安装升级兼容 | 既有功能无回归，平台能力诚实展示 |

### 12.1 测试命令及证据

```bash
# 从最新 master 建独立分支。先依赖锁、基线：
uv sync --locked --dev --extra cpp --extra web --extra langs
uv run pytest -q tests/test_layering.py tests/test_architecture_contracts.py \
  tests/test_audit_redaction_contract.py tests/test_audit_redact_rules_cas.py \
  tests/test_audit_export_snapshot.py tests/test_output_filter.py
uv run pytest -q tests/test_llm.py tests/test_protocols.py tests/test_tools.py \
  tests/test_list_dir_and_ssh.py tests/test_p0_strict_sandbox_and_env.py \
  tests/test_crossplatform_tools_and_timeouts.py
# 每批增加对应新文件后执行（按实际文件名调整）
uv run ruff check .
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
uv run pytest -q
# Web E2E 使用项目 CI 规定版本的 Playwright / Chromium，必须可用而非静默 skip。
```

每批交付记录 git SHA、测试命令、passed/failed/skipped 及跳过原因、覆盖协议/平台、复现日志（只用合成数据）、威胁模型残余项。Windows 的实际 argv 和 cmd 语义必须 native CI，macOS 未验证明确实验、不推断安全能力。不可拿 mock 的 0 泄露当作检测全世界秘密的证明。

## 13. 性能与真实评测

先离线固定语料：虚构路径/地址/项目，含重叠、长上下文、Unicode、嵌套结构、正常混合脚本；fake LLM 回传同一请求及正常/异常工具调用。对比 off vs on，严格保存原模型输出和预期工具行为，捕获 transport 与 subprocess 的实际参数。测调用完成率、精确还原率、错误拦截率、误遮盖率、已知秘密 wire 泄露数、扫描 p50/p95、峰值内存、实际前缀重用、总 token 和用户纠偏。

初始验收目标（尚未测得，工程开工可微调并记录理由）：
- 所有已声明支持的确定性合成敏感类型：0 明文泄露；L1 0 进入映射；危险失败 0 spawn/0 未授权 send。
- 已定义正常结构化调用和静态命令语料：100% 保持 argv/文件操作语义。
- off 路径无额外扫描；on 的规则-only、100KiB 文本本机 p95 建议 ≤50 ms，1MiB ≤250 ms（固定测试环境报告）；大文本有界且 UI/事件 loop 不阻塞；阈值以实际基线复核。
- 真实 E1 只有用户授权模型和预算后才跑：同模型、同任务及相同路由，两策略 on/off、至少 3 次重复，评价任务是否成功、是否错误恢复、额外步骤、延迟、Token、真实缓存命中率；真实秘密用虚构替代。先 5 典型任务 smoke，稳定后沿 0042 的 10 × 2 × 3；失败不得以泄露换通过率。无数据不声称缓存、费用收益。

## 14. 回滚、版本与最终审查

- 仅文档合入不提升功能版本；实际代码功能发布按现有版本策略统一更新 single-source version、lock、README/current-status，未验证的标 Experimental。每批保留正常行为基线，禁止强推或改历史。
- 初次升级 config 缺字段即 off；审计规则 v1/v2 向后兼容；不同客户端编辑按 CAS，不自动启用。会话 JSONL 结构不做破坏性迁移，新增遥测字段可被旧版本忽略。现有导出包不得重写或自动上传。
- 回滚可通过用户总开关停止新模型请求脱敏，但仍保持审计/已有 L1 清洗；关闭操作不释放在途已批准信息。实现出错的 enabled 模式必须 **拦截**，不能自动关闭开关降级裸发。恢复正常前告知需由用户明确调整。
- 在最终合入前核对：L0 无反向依赖；Project 同名共享标签；真实 workspace 权限独立；开关默认关闭；所有支持的出站路径逐个验证；run_command 实际还原且同一审批快照执行；L1 不能还原；外部恢复遵守 egress；统计不含原文；0044 冻结预审和包隔离未退化；正常 CLI/TUI/Web 向后兼容。
- 不安排独立网络代理、LLM NER、全盘扫描、永久全局字典、复杂命令解释器、自动编辑旧会话。以后是否增加由 47-F 数据决定。

**实施完成的定义：用户在设置明确开启 → 模型请求看到替身 → 模型生成含替身的工具调用 → 受控本地真实执行 → 输出再次脱敏 → 工具面板看到准确统计 → 可手动关闭恢复原正常工作流。**

保留工具能力，但不牺牲现有权限边界。这是 0047 的唯一主线。

## 附录：v0.28.0 落地边界

本次补丁包含 A–E 的主要实现，优先收口实际模型 wire、作用域、工具权限及用户设置。命令字符串与 argv 恰好二选一；权限和实际 argv 同源；在未验证网络隔离时仅允许受支持且可证明为本地的参数恢复；Windows 复杂 CMD、未知脚本、SSH/MCP/远端含别名的自动还原不承诺支持。开启代理时 hooks 暂停，避免未经检查的原文转交外部钩子。工具面板为最近 1000 个内存事件的安全统计，审计 JSONL 另保留安全计数；不承诺完整跨重启 UI 聚合。非文本或未知协议结构 fail-closed，真实模型费用、前缀缓存收益、超长压力与额外原生平台能力仍须评测。此功能默认关闭；不改变 0044 审计导出的独立语义。

持久跨包接收域密钥目前限经检查的 POSIX 私有目录；Windows 未验证 ACL 时仅允许单包随机短码。写入内容及 new_string 不做自动逆映射，避免把敏感值无意写入可执行脚本；精确 old_string 和路径可在允许的本地字段恢复。

## 附录：v0.28.1 复审修订

- 本地自然语言流与最终文本、持久化历史保持一致；保留模型原始结构化语法用于解析，控制字段、工具参数与提供商签名/推理缓存不做通用还原。只有当前实际签发的别名可以还原；显式结构化输出及无法安全判断的 JSON/代码结构保持原样。
- 耗时统计接受有限非负小数毫秒；分类使用一份后端规范词表与受测试约束的前端对应项，旧分类兼容归并，秘密小计、预览卡片和工具统计统一口径。
- 请求拦截事件始终具有可去重的逻辑请求 ID，工具拦截保留实际原因码（而非统一错误码）。
- 主回合、手动压缩与 Web/TUI 建议共用异步策略装配入口；配置的额外目录及其项目名称在全部这些请求中均纳入相应的脱敏范围，默认关闭时不读取规则文件。

## 附录：v0.28.2 展示与占位符契约收尾

- 普通 Markdown（包括 Bash、Python、YAML、无语言 fence）不再触发整回合结构化展示保护，代码与后续正文均按当前真实签发别名还原，流式与 final-only 路径一致。显式 `preserve_model_text` / `response_format` 仍优先；隐式 JSON 对象/数组和以 JSON/JSONC fence 开头、或初始 fence 标签超出有界判定窗口而不明确的回复保守保持原样。模型原始 `parser_content`、工具参数、签名/缓存和真实 wire 安全边界不变；展示不等于代码执行或语言级转义。
- `test_redaction_categories.py` 校验引擎不可逆占位符常量与浏览器预览封闭语法完全一致，同时用真实扫描样例覆盖所有占位符（含畸形 URL、不可逆自定义规则和重叠区间）。旧分类归并和不接受任意原始秘密字段的边界不变。
- 真实模型评测、原生平台复杂命令及历史统计等既有待验证范围保持不变。本次为确定性缺陷收尾，并非新增运行时子系统。

## 附录：v0.31.0 路径 TERM 安全还原与本地环内工具修订

- 自定义敏感词在路径中签发为 `{{TERM_...}}` 时，文件工具路径字段与 `run_command(argv=...)` 路径片段支持在本地安全还原：强制校验本次请求已签发、单路径段无分隔符/盘符/`..`/控制字符，并校验还原后的规范路径及已有符号链接均落在已授权工作区边界（`workspace_root` 与冻结 `policy.workspaces`）之内，越界抛出 `PRIVACY_PATH_OUT_OF_BOUNDS`。
- `todo_write` 等 `Agent` 环内本地工具不再因未注册在 `ToolRegistry` 而误判为远端外发（`PRIVACY_EGRESS_BLOCKED`）；其中 `todo_write` 作为纯本地展示状态透传保留脱敏别名（不还原原文），其他未声明策略的本地工具明确返回 `PRIVACY_TOOL_UNSUPPORTED`。
- 优化零原文错误恢复提示，明确引导模型在含别名场景优先使用 `read_file`/`list_dir`/`glob`/`grep` 或规范 `argv`，不放松 `PROJECT` 短码、L1 不可逆占位符、脚本解释器或非断网外发限制。


## 0047-RC 通用规则审查与实施

[通用脱敏规则契约](../research/audit-cases/0047-privacy-rule-contract-REVIEW.md) 区分在线排障和审计分享、IPv4/IPv6 私有地址保留与可选 MAC 厂商信息；标准/严格模式凭据统一强制保护。原稿保留为设计证据；当前代码及验收边界见 [0047-RC v2.2 实施记录](privacy-rc-v2.2-implementation.md)。
