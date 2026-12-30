# 0047-RC v2.2 FINAL 本机 OS 用户级统一脱敏、LLM 友好型短码契约与在线增量隐私代理 — 完整实施设计稿

**状态：最终实施 PLAN / 功能尚未实施。** 设计基线为本地 v0.33.0（0046-U5 已合并；脱敏核心仍为 v0.32.1），9e8c3fe 是此前已核验的远端基准。48 个合成 canary 中 30 项通过、18 项 strict xfail 待修，另有语料契约测试。本文取代旧 RC-v1 / v2 / v2.1；不是生产交付、CI 全绿或新 Release 的声明。

关联：[0047 原设计](../../designs/0047-unified-redaction-engine-and-llm-privacy-proxy-PLAN.md)、[RP-01～08 审计回归](1230-strict-sharing-canaries-PLAN.md)、[48 个合成 canary](../../../tests/fixtures/privacy/strict-sharing-canaries.json)、[既有回归](../../../tests/test_strict_sharing_canaries.py)。

**核心设计总原则（同步写入 `AGENTS.md` 架构红线与核心设计规范）**：
> **模型可见接口以 LLM 的理解与执行为出发点**：脱敏短码、工具 schema/返回、错误提示、上下文快照、协议反馈使用可验证的清晰语义、保留安全的语法骨架，优化 token 与工具参数复述准确率，而非人类缩写习惯。**隐私、安全权限、协议合法性及 Core 确定性是不允许为模型便利而破坏的前置约束。** 将本条同步到仓库 AGENTS.md 的架构红线；不为不可观测的内部实现机械改名。

**最终核心决策**：
1. **本机 OS 用户级持久 HMAC 密钥与域隔离盐**：在线隐私代理默认关闭；启用后，同机同一 OS 用户的所有 Session / Fork / 模型 / provider 及正常重启统一使用本机 `0600` 独立随机密钥文件 + 真实 OS Principal（UID/SID）域隔离派生稳定短码。不碰 `~/.ssh`，不做跨机加密封装，root 与普通用户严格隔离。
2. **LLM 视角优先的 Key 与语法骨架契约**：短码前缀采用完整、无歧义的英文语义词（淘汰 `WS`/`TERM`/`KEY` 等易误读缩写），保留外部协议/端口/掩码/算法骨架，短码后缀保持 **60-bit / 12 字符 Base32**（控制表示长度，兼顾工具参数复述；实际 token 与准确率另行实测），L1 凭据与 PII 使用形态正交、语义细分的不可逆 `<REDACTED:...>` 标签。
3. **身份与授权解耦 + 在线增量缓存**：本机密钥只管“同实体同短码”，`ReceiverGrant` 独立管控单次请求/接收方使用授权；在线通道通过有界内存增量缓存加速，审计分享继续使用单包独立作用域完整扫描。

不新增隐私服务或全机明文数据库，不上传真实日志或设备身份，不建立碰撞登记数据库，不引入在线 MAC 厂商查询，不在用户确认前改动生产默认规则。

### 总体数据路径

```text
本地可信消息、工具结果、Tool Schema
   -> 冻结 policy + 结构/字段识别 + L1 强制仲裁
   -> 统一 RedactionEngine + 本机 OS 用户持久密钥与 Principal 域隔离
      |-- 在线：已有安全段增量复用 / 新增段扫描 -> RequestView -> protocol guard -> LLM
      |                                        -> 实际接受后由 ReceiverGrant 授予本次 alias 权限
      |-- 审计：单包独立临时 scope -> 全量检查/统计 -> 先脱敏后截断 -> 暂存/校验/压缩 -> ZIP
   -> 本地展示精确流式还原 / 工具参数受控还原（不绕过审批、路径根或无网络沙箱）
```

## 1. 现状盘点与本轮必须关闭的缺口

| 模块 / 文件 | 现行行为 | 本轮设计修复点 |
|---|---|---|
| `src/xsgent/redact_engine.py` | 统一 span 扫描、优先级仲裁、局部稳定短码 | 1) `standard`/`strict` 解耦 L1 URL/相对 URI 凭据；2) 新增标签化 PII、Path 型 Webhook URL、生态固定前缀 Token；3) 语义化 L1 与 LLM 友好前缀；4) IPv4/IPv6 独立开关、点分端口、映射地址、MAC 分类与 SSH/URL 结构拆解 |
| `src/xsgent/privacy_identity.py`（新增） | 无（现行按 session/receiver 随机密钥） | 本机 OS 用户独立 `0600` 密钥文件 + POSIX UID / Windows SID 域隔离派生；fail-closed 权限/损坏校验；显式轮换接口 |
| `src/xsgent/privacy_proxy.py` | `PrivacyScope.partition` 同时管密钥派生与接收方授权；全量重扫历史 | 1) 拆离 `MachineAliasIdentity`、`LocalSessionMapping`、`ReceiverGrant`；2) 在线 `strict` 默认覆盖 MAC 与 SSH 身份；3) 有界内存增量安全段缓存与 known-secret 失效 |
| `src/xsgent/agent/privacy_execution.py` | `_TYPES` 硬编码旧集合（缺 `IPV4`/`IPV6`/`MAC`/新前缀） | 与引擎/代理/前端四端同步新前缀与旧前缀只读兼容；保持路径根白名单与无网络沙箱不变 |
| `src/xsgent/app/audit/redact.py` & `config.py` | 审计导出与在线配置缺少细粒度子网开关；部分路径/截断边界待收口 | 同步细粒度策略字段（存量 `mask_ips=True` 不静默放宽）；严格执行先脱敏、后截断、再序列化 |
| `src/xsgent/web/static/js/redact_preview_state.js` & `redaction_categories.js` | 前端高亮与类别表未覆盖新前缀和细分不可逆标签 | 同步 `ALIAS_PATTERN`、`IRREVERSIBLE_PATTERN` 与类别映射，保持 `tests/test_redaction_categories.py` 跨语言契约 100% 通过 |

## 2. LLM 友好型 Key 与占位符设计规范

设计出发点不是“人类打字短”，而是让模型能够明确识别对象类型、稳定引用已经出现的代号并保持必要的诊断语义。BPE 碎片化、复述成功率和缓存命中必须通过实际测量评估，不能用推断代替数据。

### 2.1 四条 LLM-Native 硬约束

1. **完整无歧义英文前缀，淘汰高歧义缩写**：
   - `WS` 在后端语料中默认指 WebSocket → 改为 `WORKSPACE`；
   - `TERM` 默认指终端环境变量（`TERM=xterm-256color`）→ 改为 `CUSTOM_TERM`；
   - `KEY` 混杂字典键/私钥/API Key/SSH 公钥/指纹 → 拆为 `SSH_PUBKEY` 与 `SSH_FINGERPRINT`。
2. **短码后缀保持 12 字符（60-bit Base32 `[a-z2-7]{12}`）**：
   - 用户已定稿 12 字符／60-bit。类别前缀独立，现实单机用户的独立敏感实体有限；不引入加长代号、全机碰撞登记表或附加数据库。
   - 保留既有当前映射的冲突拒绝保护：若同一型别名映射到两个不同规范实体，立即 fail-closed，不能错误还原。有限短码不宣称数学上全局绝对唯一。对 12/20 字符的真实 tokenizer 及工具复述差异可做非阻塞基准，禁止未经测量宣称固定 token 数或确定的准确率增益。
3. **保留外部语法骨架，只替换敏感载体**：
   - 优先保留协议名、端口、CIDR 掩码、算法名、摘要头以及确认无敏感信息的路径；L1 或结构不明时允许整体遮盖。文本占位符不是有效 IP/URI/路径字面值，必须由受控工具解析/恢复，不能声称替换后的任意配置天然可执行。
4. **可逆与不可逆形态正交**：
   - 可逆别名统一 `{{TYPE_<12>}}`（`Project_<12>` 保持标题兼容）；不可逆 L1 与 PII 统一 `<REDACTED:semantic_kind>`（无状态、不带短码、绝不保留明文前后缀或真实长度）。LLM 在注意力层可一眼区分“可传回工具由系统还原”与“已销毁、不可传回工具”。

### 2.2 可逆短码前缀规范表（全链路四端统一）

| 新标准前缀 | 替换示例（含保留的外部语法骨架） | LLM 获得的推理信号 | 兼容旧前缀（只读识别） |
|---|---|---|---|
| `WORKSPACE` | `{{WORKSPACE_ab2cd3ef4gh5}}/src/app.py` | 工作区根路径，不与 WebSocket 混淆 | `WS` |
| `HOME` / `PATH` | `{{HOME_ab2cd3ef4gh5}}/.ssh/config`、`{{PATH_ab2cd3ef4gh5}}` | 本地家目录 / UNC 或系统路径 | `PATH` |
| `USER` | `/Users/{{USER_ab2cd3ef4gh5}}/work` | OS 账号或 SSH 登录用户名 | `USER` |
| `Project` | `Project_ab2cd3ef4gh5` / `{{Project_ab2cd3ef4gh5}}` | 项目展示标题 | `Project` |
| `IPV4` | `{{IPV4_ab2cd3ef4gh5}}/24`、`{{IPV4_ab2cd3ef4gh5}}:443`、`{{IPV4_ab2cd3ef4gh5}}.12345` | IPv4 地址；CIDR、端口、tcpdump 点分端口完整保留 | `IP` |
| `IPV6` | `[{{IPV6_ab2cd3ef4gh5}}]:443`、`{{IPV6_ab2cd3ef4gh5}}%eth0` | IPv6（含 IPv4-mapped IPv6）；括号、端口、zone ID 保留 | `IP` |
| `MAC` | `{{MAC_ab2cd3ef4gh5}}`（可选附 `vendor=...`） | 二层 48-bit MAC（冒号/连字符归一化为同一短码） | `HOST`（旧） |
| `HOST` | `https://{{HOST_ab2cd3ef4gh5}}:8443/api/v2/status`、`HostName {{HOST_ab2cd3ef4gh5}}` | 域名 / 内网主机名 / 短主机名 | `HOST` |
| `SSH_PUBKEY` | `ssh-ed25519 {{SSH_PUBKEY_ab2cd3ef4gh5}}` | SSH 公钥内容，算法保留在括号外 | `KEY` |
| `SSH_FINGERPRINT` | `SHA256:{{SSH_FINGERPRINT_ab2cd3ef4gh5}}`、`MD5:{{SSH_FINGERPRINT_ab2cd3ef4gh5}}` | SSH 主机/密钥指纹，摘要算法保留在外 | `KEY` |
| `EMAIL` | `{{EMAIL_ab2cd3ef4gh5}}` | 邮箱整体（不拆 `USER@HOST`，防审计关联同域） | `EMAIL` |
| `URL` | `{{URL_ab2cd3ef4gh5}}`（仅无法安全拆解的兜底非凭据 URL） | 完整 URL 兜底 | `URL` |
| `CUSTOM_TERM` | `{{CUSTOM_TERM_ab2cd3ef4gh5}}` | 用户自定义敏感词，不与 `TERM` 环境变量混淆 | `TERM` |

表内短码仅展示合法字符与格式，非真实 HMAC 运算结果；不同类别实际派生值独立。

**统一类型注册表与完整前缀解析（P0）**：在 L0 公共模块（复用 `redaction_categories.py` 或独立小型 `privacy_alias.py`，禁止跨层反向 import）定义允许的 typed prefixes、新旧兼容集合、后缀长度、可逆性与字段允许类别；Python 转换器、`privacy_execution`、流式还原、JS 预览/生成脚本以同一契约为真源。当前 `_alias_kind(token).split('_', 1)` 会把 `CUSTOM_TERM`/`SSH_FINGERPRINT` 截为 CUSTOM/SSH，必须改为完整锚定匹配注册表并分离最后 12 字符；拒绝未知/截断/伪造前缀。流式缓冲最大长度从注册类型计算，按所有合法前缀的任意 chunk split 测试。旧 `WS`/`TERM`/`KEY`/`IP`/`SSH` 只读解析不是授权；没有可信源映射及本请求 grant 就拒绝恢复。不得使用同类别的新旧格式混淆授权。

- **复合结构拆解规则**：
  - SSH 目标：`alice@10.20.30.40:2222` → 拆为 `{{USER_...}}@10.20.30.40:2222`（在线诊断保留 RFC1918 时）或 `{{USER_...}}@{{IPV4_...}}:2222`（全脱敏时），不再整段糊成 `{{SSH_...}}`（旧 `SSH` 前缀保留只读兼容）。
  - 非凭据 URL：`https://api.fixture.internal:8443/v2/jobs?page=2` → `https://{{HOST_...}}:8443/v2/jobs?page=2`，前提是路径/query/fragment 经结构解析和 L1、PII、自定义词检查。含密码 DSN 示例 `postgres://canaryuser:CANARY_PASSWORD@10.0.0.5:5432/orders?sslmode=require` → `postgres://{{USER_...}}:<REDACTED:url_password>@10.0.0.5:5432/orders?sslmode=require` 仅在能证明剩余部分不含凭据的情况下允许。审计 strict 分享中含认证值的 URI 一律整体 MASK。若同时含敏感 query、Webhook 路径凭据、未知签名、解析/百分号编码歧义或不可靠片段，整段不可逆 `<REDACTED:url_secret>` 或 `<REDACTED:webhook_url>`。绝不把完整含 secret 的 URL/DSN 放入可逆映射；含 L1 占位的工具参数继续阻断，不能凭密码占位构造可执行命令。
- **反例（明确不拆的前缀）**：不在前缀里区分 `PRIV_IPV4` / `PUB_IPV4` / `CGNAT_IPV4` 或 `INTERNAL_HOST` / `PUBLIC_HOST`，避免在 strict 审计分享时额外泄露网络拓扑属性。

### 2.3 不可逆 L1 凭据与 PII 语义标签表

| 标签 | 覆盖对象 | 说明 |
|---|---|---|
| `<REDACTED:private_key>` | PEM 私钥块、`kubeconfig` 中 `client-key-data` | 真实非对称私钥 |
| `<REDACTED:jwt>` | `eyJ...` 三段式 JWT | 让 LLM 知道应排查 `exp`/`iss`/签名 |
| `<REDACTED:bearer_token>` | `Authorization: Bearer ...` 与独立 `Bearer ...` | 区分于普通 KV secret |
| `<REDACTED:cookie>` | `Cookie:` / `Set-Cookie:` 头值 | 区分会话 Cookie 与 API Token |
| `<REDACTED:url_password>` | `scheme://user:pass@host` 中的密码段 | 保留 URL/DSN 结构上下文 |
| `<REDACTED:url_secret>` | 含敏感 query 参数的绝对 URL 与相对 URI（`standard`/`strict` 共用） | 含重复参数、百分号编码、方法粘连、转义 `\n` 边界 |
| `<REDACTED:webhook_url>` | Path 型密钥 Webhook（企微/钉钉/飞书/Slack/Discord） | 密钥在路径段而非 query，必须按 L1 整段遮盖 |
| `<REDACTED:api_key_sk>` / `<REDACTED:github_token>` / `<REDACTED:slack_token>` / `<REDACTED:google_api_key>` / `<REDACTED:aws_key>` | 既有固定前缀云/平台密钥 | 保持既有标签兼容 |
| `<REDACTED:gitlab_token>` / `<REDACTED:hf_token>` / `<REDACTED:npm_token>` / `<REDACTED:pypi_token>` / `<REDACTED:tailscale_key>` / `<REDACTED:stripe_key>` | 新增生态固定前缀（`glpat-`、`hf_`、`npm_`、`pypi-AgEI`、`tskey-auth-`/`tskey-api-`、`sk_live_`/`rk_live_`） | 根据已验证格式/长度/字段识别；必须配正反样本，不假设零误报。格式识别不代表 token 有效 |
| `<REDACTED:secret>` | 其余 KV 凭据、已知凭据值全局匹配、含 L1 的重叠合并 | 通用兜底 |
| `<REDACTED:phone>` / `<REDACTED:address>` / `<REDACTED:id_card>` / `<REDACTED:passport>` | 带显式字段标签/结构化字段的手机号、籍贯/住址、身份证/护照号 | 不可逆；号码格式识别必须有上下文，不因裸 11/18 位数字或技术 ID 命中，截断/格式不完整的显式证件字段仍保守保护 |

**L1 扫描优先级**：凭据字段、已知秘密集合、认证 header、结构化 URL 请求目标及已知 Webhook 服务的路径型凭据，在 standard/strict 两种模式下统一不可逆检查；有明确登录/secret 语境而难以识别具体类型时用通用 `<REDACTED:secret>`。保留 provider 实际传输认证，但绝不能把它加入 prompt、schema 或日志。不要为了语义细分把原值、数值后缀或真实长度留给模型。新标签写入前后端唯一类别源及测试。

## 3. 识别与动作分离：默认策略矩阵

同一实体识别器跨在线 LLM 与审计导出共享；动作由冻结 `RedactionPolicySnapshot` 决定（`PRESERVE` / `ALIAS` / `IRREVERSIBLE` / `BLOCK`）。**`PRESERVE` 策略不生成占位 span**，保证 L4 用户自定义词仍可显式覆盖默认保留的内网地址。

| 对象 | 在线 LLM（新启用诊断模式） | 审计 `strict` / `full_text` 分享 | 存量 `mask_ips=true` 迁移 |
|---|---|---|---|
| L1 真实凭据、URL 敏感 query、Webhook URL | 强制 `IRREVERSIBLE`（不可关闭） | 强制 `IRREVERSIBLE` | 强制 `IRREVERSIBLE` |
| 带标签 PII（手机/住址/证件） | 默认 `IRREVERSIBLE`（独立开关 `mask_labeled_pii`） | 默认 `IRREVERSIBLE` | 默认 `IRREVERSIBLE` |
| 公网 IPv4 / 非 ULA 全局 IPv6 | `ALIAS`（`IPV4` / `IPV6`） | `ALIAS`（`IPV4` / `IPV6`） | `ALIAS` |
| RFC1918 IPv4（`10/8`, `172.16/12`, `192.168/16`） | **默认 `PRESERVE`**（独立开关 `mask_private_ipv4=False`） | 默认 `ALIAS`（`True`） | **保持 `True`（零静默放宽）** |
| IPv6 ULA（`fc00::/7`） | **默认 `PRESERVE`**（独立开关 `mask_private_ipv6=False`） | 默认 `ALIAS`（`True`） | **保持 `True`（零静默放宽）** |
| 链路本地（`169.254/16`, `fe80::/10`）与 CGNAT（`100.64/10`） | 高级可选，**默认 `ALIAS`**（防 EUI-64 与运营商共享段误放行） | 默认 `ALIAS` | 默认 `ALIAS` |
| 回环、unspecified、RFC5737/3849 文档地址 | 默认 `PRESERVE`（L1/L4 仍优先） | 默认 `PRESERVE` | 默认 `PRESERVE` |
| MAC（全局单播 vs 本地管理/随机） | 默认 `ALIAS`（`MAC`）；可选 `show_mac_vendor`（本地表，无表时 `unknown`；随机/本地管理固定 `unknown`） | 默认 `ALIAS`，`show_mac_vendor=False` | 在线 `strict` 默认开启 `mask_macs=True` |
| 全零 / 广播 / 明确列入固定公开标准地址白名单的组播 MAC（如特定 STP/LLDP） | `PRESERVE` | `PRESERVE` | `PRESERVE`；未知组播默认遮盖，不 blanket 放行全部 IPv4/IPv6 multicast |
| SSH 公钥 / 指纹 | 在线 `strict` 默认 `ALIAS`（`SSH_PUBKEY` / `SSH_FINGERPRINT`） | 默认 `ALIAS` | 在线 `strict` 默认开启 `mask_ssh_identities=True` |
| Project / CUSTOM_TERM / WORKSPACE / HOME / PATH / USER / EMAIL | 按既有独立开关 `ALIAS`，路径后缀/必要诊断语义保留 | 默认独立导出 scope `ALIAS`；邮箱整体、未知路径保守保护 | 保留各项旧开关行为 |
| 主机、绝对/相对 URI 非 L1部分 | typed alias 或确认安全的结构片段保留；公开文档白名单 | 更严格，默认掩码 | 不放宽已有全 URL 隐藏 |
| CIDR 前缀、端口、时间戳、`PTS`/`DTS`、版本号、UUID、错误码 | `PRESERVE`（非 L1 容器内，显式 L4 仍覆盖） | `PRESERVE`，日期/时区和端口可由用户另选隐藏 | `PRESERVE` |
| 费用与内容级私有信息 | 仅任务需要的文本/计量；无授权不新增外发 | stats_only 优先，include_cost 显式控制；full_text 不保证匿名 | null 不等于零，不误报内容保密 |

- **总开关真值表**：`mask_ips=False` 只关闭 IP 识别类别的默认 ALIAS，不关闭凭据、URL/SSH/WORKSPACE、自定义词等保护；相关容器仍可能整体遮盖。`mask_ips=True` 且子开关为 `None` 时旧配置继承 `True`（零静默放宽）；新启用诊断 preset 则明确写入 `mask_private_ipv4=False`/`mask_private_ipv6=False`，不是将缺省 `None` 错当 false。用现有设置 CAS/持久策略版本区分旧配置与新 preset，确保证重启后不变；严格导出自有独立开关，不受在线保留影响。
- `IPv4.port` 只在明确 tcpdump/endpoint 上下文解析有效四段地址+0–65535 端口；五段畸形 SSH 目标保守整体保护，版本号/数字日志不裁断。IPv4-mapped IPv6 按表示族标为 IPV6 并明确映射地址的内部/公网判定；zone ID 可保留安全的协议接口信息，但私人接口名仍受配置规则保护。
- MAC 本地表使用 IEEE MA-S/MA-M/MA-L（36/28/24 bit）最长前缀；I/G 区分单播/组播，U/L 区分本地/全球管理。随机、局部管理或无有效表项为 unknown，不能猜测厂牌。厂商是公开注册组织而非设备所有者、型号或真实制造商；默认不向 strict 分享曝光公司。IP/MAC 的标准化身份不能混淆真实工具执行原文。只在用户启用时使用经过验证的本地厂商表，版本/来源明确，无表不请求外网。参考 [IEEE 注册机构地址块](https://standards.ieee.org/products-programs/regauth/mac/) 与 [公共登记列表](https://regauth.standards.ieee.org/standards-ra-web/pub/view.html)。

## 4. 本机 OS 用户级持久短码与三权分立

### 4.1 密钥文件与 Principal 域隔离（`src/xsgent/privacy_identity.py`）

- **唯一用途**：本机该 OS 用户的持久 HMAC 密钥（秘密随机 key，不是公开 salt）；真实 UID/SID 作为额外域隔离字段。避免外部仅凭公开 hash 字典反推，保证同机同用户跨 Session、Fork、模型、provider、正常重启的短码稳定；相同 key 被复制到不同机器/相同 principal 可能同码，因此禁止自动同步密钥。不声称 HMAC 可以反向解密，恢复依靠上下文映射。
- **真实 OS Principal**：
  - POSIX：`f"posix-euid:{os.geteuid()}"`（严禁读取 `USER`/`USERNAME`/`SUDO_USER`/`LOGNAME`）。
  - Windows：通过 `OpenProcessToken` + `GetTokenInformation(TokenUser)` 获取当前进程 SID 字符串 `f"win-sid:{sid}"`；无法安全获取 SID 或校验 ACL 时 fail-closed。
- **安全落地**：路径 `xsgent_home() / "privacy_master.key"`（32 字节 CSPRNG 原始密钥 + 版本/代际元数据，绝不写入 `config.toml`、审计包、导出或日志）。
  - POSIX 强校验：可信用户私有父目录（权限、属主；不可由其他用户改写、不跟随不受信符号链接），`O_NOFOLLOW` 打开、`fstat` 必须为普通文件、`st_uid == os.geteuid()`、`stat.S_IMODE(st_mode) == 0o600`、`st_nlink == 1`；排他锁自身也需验证，初始化采用 O_EXCL/可信锁+临时文件 `fsync` + 原子提交（同根 fsync），竞争进程重读获胜 key。Windows 采用实际 token SID 及可验证的私有 ACL，不能把 POSIX 0600 作为 Windows 权限证明。
  - 采用一个版本化原子 key record + 已初始化标记或现有可信安装/profile 元数据区分真正首次缺失与已有 key 被删除/损坏/权限异常。半完成初始化有明确定义的恢复，不丢弃已经使用过的 key；旧 key 损坏、不安全权限、原本已初始化却缺失均 fail-closed，不自动生成新 key。正常 CLI / Web / 用户级常驻服务必须使用同一实际 principal 与同一配置根；刻意独立 profile 可以独立 key。临时 UID 服务（例如 DynamicUser）不是稳定用户，未显式设计前不宣称支持。
  - 显式重置接口 `rotate_local_user_key()`：需用户确认，轮换密钥、递增 `key_generation` 并失效全部旧缓存与授权。
- **派生公式**：
  $$\text{code} = \text{base32\_lower}\big(\text{HMAC-SHA256}(K_{\text{local\_user}},\ \text{LP}(\text{"xsgent-llm-alias-v2"}) \parallel \text{LP}(\text{os\_principal}) \parallel \text{LP}(\text{category}) \parallel \text{LP}(\text{canonical\_value}))[:8]\big)[:12]$$
  （截取 HMAC 前 60 bit：标准 Base32 对前 8 字节编码后截取前 12 个字符并小写，不把 64 bit 说成 60 bit。`HOST` 小写、`MAC` 小写冒号、`IPV6` 规范压缩、必要时 `IPV4` 规范十进制后参与派生；规则版本固定，不能随普通软件升级而重置。值和 principal 均不进入日志或 telemetry。

### 4.2 身份、局部映射与接收方授权解耦

| 对象 | 职责 | 状态与安全红线 |
|---|---|---|
| `MachineAliasIdentity` | 加载本机用户 key 与 OS principal，确定性派生 typed alias | 不绑定 session/model/receiver；不持有全机明文反查表 |
| `LocalSessionMapping` | 仅在内存中基于当前会话可信原文、工具结果、显式 Fork 历史构建 `alias ↔ raw` | 检测截断碰撞立即 fail-closed；重启后仅从本地有权限会话历史重建，找不到可信原文的老短码拒绝恢复 |
| `ReceiverGrant` | 改造 `PrivacyScope.partition`，维护单 `(session_id, provider, endpoint, credential, protocol)` 的已接受 `confirmed_aliases`、思考块状态与 `CallPrivacyBinding` | **不参与短码计算**；仅在请求实际发送并被接受后授出本次交集别名；跨会话、未发送、伪造、过期或 L1 别名一律拒绝恢复 |

**规范化与精确恢复必须区分（P0）**：同一规范实体的多种原始表示属于同一 alias（例 `02:1a:2b:3c:4d:5e` 与 `02-1A-2B-3C-4D-5E`），当前 `RedactionScope.alias_for` 的碰撞检验对非 HOST 原始字串不同即报错，合成实测确认。改为比较明确的 `canonical_entity`，不把等价格式误判为冲突：实体表保存可验证规范值，展示需要原始格式时使用当前 occurrence 的可信表示；执行字段若要求精确原字串，使用当前已授权的 occurrence 或该字段允许的规范格式，不确定则拒绝恢复。`IPV6` 规范化不吞 zone ID/端口，不把 public/private 或不同网段/对象错误归并。真正不同 canonical entity 同一码继续 fail-closed；不新增全机碰撞表。

跨模型/Session/Fork：从当前有权的本地原文或明确继承历史重建映射，在实际接受的新请求内重新授予相同短码；若用户把 provider 加入排除名单或自动换模至不受保护接收方，先按现有明确用户授权判定并展示未保护状态，不允许自动路由悄然将受保护历史原文外发；不能把旧 receiver 的 grant 自动复制给新 receiver。非同一 OS 用户不共享代号。重启仍加载同一 key，无可信原文的旧别名拒绝，不能反向解密。用户接受同机同用户的外部相关性。自动模型换到不受隐私策略保护的 provider 时，必须明确告知/按既定用户策略阻断，不能悄悄发送原文。

审计导出继续独立：单包临时随机密钥 `RedactionScope(purpose="export")`，绝不读取 `privacy_master.key`；stats_only 白名单投影，full_text 逐成员完整扫描，先脱敏后截断和压缩。原始会话不被改写，不把成功计数当作全面匿名保证。

## 5. 在线增量脱敏缓存与失效协议

**用户决定：只对新增或变化的 LLM 上下文增量脱敏，复用已经安全处理的历史段。** 不能因旧明文曾经外发而重新原样发送；启用/变更隐私策略时须安全重建受影响前缀。独立的 strict 审计仍完整扫描。

### 5.1 双层缓存：内容转换与出站授权分开

| 层 | 作用、键及边界 |
|---|---|
| A：已脱敏内容段缓存 | 现有 session/context owner 下的有界、纯内存 LRU。键 = `H(item_content_digest, complete_policy_digest, known_secrets_fingerprint, key_generation, os_principal_hash, canonical_schema_revision)`；完整 policy 包含 profile、全部开关、规则、工作区/Project、已知 secret 集合等，不只看自定义规则 revision。指纹用有域隔离的 keyed digest，绝不对外暴露或以未加 key 的秘密哈希作遥测。**不绑定 receiver、模型、endpoint 或协议**，如内容/规则适用同样则换模可复用。保存安全转换、计数、受控本地映射引用及候选 alias，不持久化明文凭据/全机反查表。 |
| B：接收方协议及授权 | 依现有 receiver/session/request/attempt/协议处理 schema 适配、thinking/opaque 字段、序列化、真实出站前 guard、`aliases_in_wire` 与实际接受后的 `confirm_issued`。receiver/protocol 变化要刷新 B 并重新校验一致性，不因 receiver 变化自动丢弃仍安全的 A。切换后的实际有效 policy / secret set 若变化仍失效 A。 |

### 5.2 请求与失效流程

1. 冻结本机 key generation、真实 OS principal、完整 policy、可信本地消息与接收方协议；识别新增/变更 item，不能仅相信客户端 message ID。
2. 结构化已知凭据在请求范围内聚合，以可验证的安全依赖摘要复用未变 item 的提取结果。新增/移除的凭据可能在旧历史以无标签出现，known-secret 集合变化时失效受影响旧段；无法证明范围时全量重扫。L1 不能因 A 命中而绕过。
3. policy/key/规范化版本/可信原文 revision 更新、历史压缩/重排/修改、附件/Schema 实际变化，重新处理相关段。新增内容只走统一引擎；A 命中复用安全文本、类型计数、当前合法映射引用，保持前缀逐字节一致，缓存错误/超限采用完整安全扫描或 BLOCK。
4. 组装不可变 RequestView；B 无条件完成本请求协议和 L1 边界检查（不能直接送缓存好的完整 wire），实际被接受的 wire 交集才授予当前 receiver/request 的 alias。失败、取消、未发包不得确认授权。缓存撤销无需要恢复权限的副作用。
5. 纯内存有界管理、关闭/Fork/重连/轮换按现有 ownership 清理。Fork 可从明确继承的可信历史重算同一代号，不未经校验复用对端 grant。正常重启本机 key 不变，A/B 冷启动允许但短码仍稳定。不新增明文持久缓存。

### 5.3 已测性能与门禁

现有 v0.32.1 合成日志、真实 outbound transform（约 4KiB/条、同一作用域重复三次、1 个工具 schema、无网络）实测中位数：

| 输入原文 | 低命中 | 混合敏感值 |
|---|---:|---:|
| ~35 KiB | 70.7ms | 81.1ms |
| ~130 KiB | 297.0ms | 248.1ms |
| ~513 KiB | 868.4ms | 1143.8ms |
| ~1 MiB | 2730.6ms | 2401.1ms |

样本说明完整扫描而非 HMAC 更可能是瓶颈，不是用户实机 SLA。以同一个实现跑全量与增量逐字节对照，分别记录 32/128/512/1024KiB，0/高敏感值密度，1/20/53 个 schema，追加/编辑/换模/压缩/known-secret 变化。要测**完整出站转换**（含凭据聚合、protocol guard、实际接受记账），不是只测 regexp/HMAC。目标是重复追加时 P50/P95 明显改善且安全结果不退化；没有收益就不扩大缓存机制。

本地 `privacy/request_checked` 记录安全段命中/失效、扫描字节/耗时、L1 重新验证及阶段计数，读取远端实际 provider prompt cache usage 分开呈现。**本地安全段缓存不代表远端 KV cache 命中**；同供应商同策略的旧脱敏 prefix 必须逐字节稳定，跨供应商可能冷启动，策略/key/L1 变化必须接受一次安全前缀重建，不能为了命中率保留明文。
## 6. 最小实施批次（RC-A → RC-E）与验收门禁

| 批次 | 核心改动文件 | 验收与停止条件 |
|---|---|---|
| **RC-A (P0)** | `AGENTS.md`、`redact_engine.py`、`redaction_categories.py`、`web/static/js/redact_preview_state.js`、`web/static/js/redaction_categories.js` | `standard`/`strict` 共用 L1 URL/相对 URI 敏感 query、Webhook URL、固定前缀生态 Token、语义化 L1 标签与标签化 PII（`phone`/`address`/`id_card`）；L1 永不入映射，技术数字零误伤 |
| **RC-B (P0)** | 新增小型 `privacy_identity.py`；公共 alias 类型注册表；修改 `privacy_proxy.py`、`app/privacy.py`、`llm.py`、`agent/privacy_execution.py` | 本机 OS 用户持久密钥 + UID/SID 域隔离；三权分离；多段前缀完整解析与旧 12 字符识别；MAC/IPv6 规范实体与 occurrence 区分；跨 Session/Fork/换模/受管 CLI/Web/重启/更新回滚同码，root 与普通用户隔离，未授予/L1 拒绝恢复 |
| **RC-C (P1)** | `redact_engine.py`、`app/audit/redact.py`、`config.py`、Web 设置项 | IPv4/IPv6 独立前缀与私网/链路本地/CGNAT 开关（存量 `mask_ips=True` 不静默放宽）；点分端口、映射 IPv6、zone ID；MAC 冒号/连字符归一化与 I/G+U/L 分类；SSH 目标与非凭据 URL/DSN 结构拆解；路径内邮箱、短主机、先脱敏后截断 |
| **RC-D (P1)** | `privacy_proxy.py`、`llm.py` | 有界内存 A 内容段 / B 当前请求授权分开；known-secret/完整 policy/key revision 失效；全量 vs 增量逐字节一致及完整 outbound 基准；真实接受记账和协议检查不可绕过 |
| **RC-E (验收)** | `tests/test_0047_rc_rule_contract.py`、既有 `tests/test_0047_*.py`、`tests/test_redaction_categories.py`、`tests/test_audit_*.py`（及 v0.33.0 `test_strict_sharing_canaries.py`） | 全量正则/配对在线与审计测试、跨会话/Fork/换模/重启/缓存专项、18 个 strict xfail 归零 |

### RC-B / RC-D 必过补充用例（验收不留歧义）

| 编号 | 真实入口或合成路径 | 断言 |
|---|---|---|
| B01 | 同一 OS user：Session A → Fork/Session B → 同/跨 provider 换模 → A → 重启 | 每种类型同值短码保持一致；不同实际 euid/SID（包括相同测试 key）必异；伪造 USER/SUDO_USER/Web 昵称不改变主体 |
| B02 | Linux 实际 managed launcher 的 CLI 与受管 Web child、同一用户服务无交互登录、更新/回滚到同 alias protocol 两个合成版本 | 同一 profile/key/principal 的实际 outbound alias 一致，程序版本切换不动 key；实际不同 root/普通用户隔离；临时 UID 或独立其他 profile 明确边界，不声称跨平台真实验收已过 |
| B03 | 真正碰撞注入 vs 规范化变体（冒号/连字符 MAC，多种 IPv6、大小写 DNS）、多段前缀所有 chunk split | 规范实体同码不误拒；真实不同实体同码拒绝；旧 `IP/WS/SSH/KEY/TERM` 可以识别但无受信来源不还原；`a1...` 非法 base32 拒绝；`SSH_FINGERPRINT`/`CUSTOM_TERM` 不截断 |
| B04 | 无授权旧短码、其他会话/接收方、失败发包、过期、用户明确 Fork 的可信历史 | 只授予实际接受请求的合法别名交集；已获准继承可重新签发，与键稳定性无关；L1 永不还原/离线误猜不允许 |
| B05 | 并发首次创建、错误文件权限/owner/symlink/hardlink、损坏/删除、显式轮换 | 原子唯一 key，错误 fail-closed，不泄漏 key，不自动轮换；轮换撤销缓存和旧 grant |
| D01 | 增量 append、消息编辑、schema 变化、规则/新已知凭据、压缩/切模型/重启 | 安全转换等价全量，旧安全前缀逐字节不变；secret set 变化必须重扫相关段；receiver 只刷新 B，未变 A 复用；实际协议有差别仍逐次 guard |
| D02 | 审计导出各成员、在线完整 request/response、结构化字段/流式恢复、PII/数字误报 | 同一识别而独立 scope；原始记录不改写，L1 不可逆；严格 ZIP 全量 canary 扫描与 CRC/SHA/JSONL 正常 |

### 执行验证门禁

```bash
uv run pytest -q tests/test_0047_*.py tests/test_redaction_categories.py \
  tests/test_strict_sharing_canaries.py tests/test_audit_1230_privacy_regressions.py \
  tests/test_audit_redaction_contract.py tests/test_audit_export_scope.py \
  tests/test_managed_install.py tests/test_cli_web_update_e2e.py \
  tests/test_layering.py tests/test_architecture_contracts.py
uv run ruff check .
uv run pyright
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
uv lock --check
```

### 交付检查清单

- [ ] 已在 `AGENTS.md`（`## 架构红线与改动对应表`）写入“内部实现以 LLM 的理解与执行方向出发”核心原则，并在实施完成后按约定同步更新 `README.md` 与 `docs/current-status.md`。
- [ ] 本机同一 OS 用户下跨 Session / Fork / 换模型 / 换 provider / 正常重启短码 100% 一致；root 与普通用户严格隔离；`ReceiverGrant` 不参与短码派生。
- [ ] 全链路四端采用 LLM 友好型无歧义前缀（`WORKSPACE` / `CUSTOM_TERM` / `SSH_PUBKEY` / `SSH_FINGERPRINT` / `IPV4` / `IPV6` / `MAC`）与 12 字符短码，保留外部语法骨架并只读兼容旧前缀。
- [ ] L1 与 PII 标签语义化且不可逆（含 `bearer_token`、`cookie`、`url_password`、`webhook_url`、`phone`、`address`、`id_card`），技术数字/UUID/时间戳零误伤。
- [ ] 在线诊断模式默认保留 RFC1918/ULA、存量配置不静默放宽、strict 审计默认遮盖；`PRESERVE` 不遮蔽 L4 自定义词。
- [ ] 在线增量缓存与全量扫描逐字节一致，known-secret / policy / key 变化正确失效，本地耗时与远端 provider cache 指标分开记录。

### 发布约束

五阶段可独立 PR；RC-A/B 的安全门禁不通过不启用新路径。真实 Linux/Windows CI、Web/CLI 部署场景与导出 E2E 实际运行，环境跳过不得算通过。新增测试只用虚构的 canary 与模拟 provider，真实审计包通过用户授权私下复验，不进入 Git。18 strict xfail 必须修复并转为普通通过；未修复分支不得宣称成功。最终按用户要求递增版本并更新 README/current-status，待另行指示 push/发布。本稿尚未实施生产代码。
