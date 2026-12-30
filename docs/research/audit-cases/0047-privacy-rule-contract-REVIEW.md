# 0047-RC v2 本机操作系统用户级统一脱敏与在线增量隐私代理 — 完整实施设计稿

**状态：待审 / 可直接实施 PLAN。** 基线 v0.33.0 本地代码，脱敏核心来自 v0.32.1；不代表新的生产规则已交付。取代旧 0047-RC-v1 和后续零散修订。

关联：[0047 原设计](../../designs/0047-unified-redaction-engine-and-llm-privacy-proxy-PLAN.md)、[RP-01～08 审计回归](1230-strict-sharing-canaries-PLAN.md)、[48 个合成 canary](../../../tests/fixtures/privacy/strict-sharing-canaries.json)。现有 30 个普通样本已通过、18 个 strict xfail 未修复；额外样本契约通过。

**最终决定**：在线隐私代理默认关闭；开启诊断时默认保留内网 IPv4 和私用 IPv6、独立分类和设置；MAC 保留可选公开厂商信息但不披露设备尾部；同机同一 OS 用户的所有 Session / Fork / 模型 / provider 使用统一稳定短码；root 与普通用户严格隔离，正常重启不改变；LLM 仅增量脱敏已验证上下文，审计分享独立完整扫描。凭据始终不可逆，获准使用的在线别名只在当前本地可信上下文和实际接受请求里还原。历史明文不能因为曾经发送过而跳过保护。

不新增隐私服务/数据库，不上传实际审计或设备身份，不引入在线厂商查询，不在用户审批前启用生产功能。

### 总体数据路径

```text
本地可信消息、工具结果、Schema
   -> 冻结 policy + 字段/上下文识别 + L1 强制仲裁
   -> 统一 RedactionEngine + 本机用户密钥与 OS principal 域隔离派生代号
      |-- 在线：已有安全段复用 / 增量处理 -> RequestView -> protocol guard -> LLM
      |                               -> 实际接受后授予本次 alias 使用权
      |-- 审计：独立导出 scope -> 全量检查/统计 -> 暂存 -> 校验/压缩 -> ZIP
   -> 本地展示精确还原 / 工具参数受控还原，不绕过批准、路径或沙箱
```

## 1. 当前代码真实行为与已验证缺陷

| 项目 | 已实现行为 / 现状 | 本轮发现 |
|---|---|---|
| LLM 隐私代理 | 全局默认关闭；开启后按配置的 provider 作用域执行；默认 profile=strict，mask_secrets 强制 true | 不能把 ZIP 的 strict 设置误认为模型在线已启用；关闭时不能保证模型请求经过该代理 |
| 共同引擎 | redact_engine.py，识别 span、优先级仲裁、局部稳定短码；L1 不可逆，其他类别按策略别名 | 只修改共同识别核心，不另造脱敏服务 |
| standard | L1 + Project/自定义词；不进入普通 URL 和基础设施扫描 | **新确认 P0**：`GET https://fixture.invalid/query?key=SYNTHETIC_QUERY_CANARY&mode=1` 在当前 standard 出站转换器命中 0，strict 才完整遮盖。L1 URL 凭据应与 profile 解耦 |
| strict | URL、SSH、IP、路径、邮箱、主机名、项目、自定义词及凭据规则共同仲裁 | 不代表 100% 匿名；已有 8 组已复现边界缺陷 |
| IP | 独立 IPv4/CIDR 标记 private_ip/public_ip、IPv6 标记 ipv6；输出同为 IP 别名。在线默认 mask_ips=true，严格导出默认同样遮盖 | 无独立保留 RFC1918/ULA 开关；IPv4.port、部分多段 SSH 目标漏掉；现有版本/回环/文档例外需保留 |
| MAC/SSH 指纹 | strict 导出按 ips/identifiers 开关启用冒号 MAC 和 SSH 身份规则；LLM PrivacyPolicySnapshot.to_redaction_policy 未启用 mask_macs / mask_ssh_identities | 在线存在独立覆盖差距；连字符 MAC 两条线路均需修复 |
| 个人资料 | 邮箱识别已存在，电话/籍贯等上下文规则未完善；profile 与路径边界影响覆盖 | 不能把所有 11 位数或所有地名一刀切 |
| URL | strict 下整个非公开文档 URL 可替换别名；含 userinfo password、敏感 query 的完整 URL 整体不可逆。公开文档域名有白名单 | 相对 URI、转义换行、紧贴方法关键字、standard 的 L1 query 必须补齐 |
| 路径与项目 | 工作区根、HOME、用户段、项目标题、关键词分别别名，L1 冲突优先；在线按配置启用 | Unicode、截断、路径内邮箱、短主机名需修复；不能回写真实路径到模型请求 |
| 本地还原 | 模型出站前生成 RequestView，实际发送并接受的别名才授予当前接收方；文本流展示可精确还原；工具参数按允许字段和权限/沙箱校验 | 未知/过期/跨接收方别名不得还原，L1 永不还原；保持工具网络边界，不把别名还原等同工具授权 |
| 审计导出 | stats_only 是白名单投影；strict/full_text 保留脱敏后的原文与统计；按导出作用域生成别名 | strict 并非内容保密保证，不能直接把私有全文视为公开素材 |

不修改原始会话、工作区或本地日志。第三方 LLM 实际接收的是转换后的消息；本地 UI 还原后的文字不等于对外发送了原文。应用自身调用模型所需 Authorization header 不属于向模型展示的 prompt，不应删除真实传输认证；严禁把它复制到消息/日志/遥测。

## 2. 通用原则：识别与动作分开

同一实体分类跨 LLM/审计使用一个识别器。每种实体由冻结 policy 决定：PRESERVE（保留）、ALIAS（作用域内稳定代号）、IRREVERSIBLE（不可逆遮盖）、BLOCK（无法安全处理时阻止）。禁止先用正则分批修改原串后再重复扫描而导致半遮盖、重复计数或偏移错误。

| 等级 | 数据 | 动作 |
|---|---|---|
| L1 真实凭据 | 密码、私钥、API Key、PAT、JWT、Cookie、用户传入的授权头、带认证 URI/敏感 query、已知凭据值 | 在**任何已启用脱敏的模式**强制不可逆；不进入别名表，不恢复；显式保留配置也不能覆盖。未知或无法可靠拆解的认证串保守整体遮盖 |
| L2 身份/基础设施 | 用户、邮箱、主机/URL、网络地址、MAC、SSH 公钥/指纹 | 默认按作用域采取别名或不可逆；在线排障保留指定网络数据，strict 审计默认更收敛 |
| L3 项目/路径 | 项目名、工作区、本地主目录、用户段、远端路径与文件名中的敏感词 | 最小必要区段别名，保留后续目录结构和扩展名；整合路径解析与用户自定义规则 |
| L4 用户声明 | 自定义敏感词/安全自定义 pattern | 精确/边界匹配优先，不重构真实值；允许针对原本可保留的 IP、端口或公开域名显式指定保护；不能降低 L1 |
| 技术证据 | PTS/DTS/时间戳、版本号、端口、错误码、协议名、数值指标、公开文档地址 | 默认保留；根据明确上下文分类，不能单纯按长度或字符格式覆盖 |

**仲裁原则**：已知 L1 值及完整认证容器 > 用户明确配置的保护/身份完整区段 > URL/SSH/EMAIL 结构 > 路径/主机/地址/项目/普通自定义词（实际优先级需保护最长包含及重叠边界）> 普通技术文本。重叠跨界不确定时保守遮盖。明确保护的内网 IP 不能因诊断保留策略而绕过用户自定义敏感词；普通标准保留值同样不能绕过 credential 容器。

## 3. 建议默认规则表（用户审定后实施）

| 对象 | LLM 在线（开启代理，诊断模式） | 审计 strict/full_text（分享） | 原因 |
|---|---|---|---|
| 密码、API Key、认证值、私钥 | 不可逆 `<REDACTED:secret>` 等 | 不可逆 | 防止有效凭据外发 |
| Project、客户/项目自定义词 | `{{Project_...}}` / `{{TERM_...}}`，可按现有开关关闭 | 默认稳定别名 | 保持实体一致性 |
| 工作区、OS 账号、邮箱 | `{{WS_...}}`、`{{USER_...}}`、`{{EMAIL_...}}` | 同类独立 scope | 不破坏相对路径与文件扩展名 |
| 普通主机名、远端域名 | `{{HOST_...}}`（短名/IPv6 bracket/SSH 目标语境正确识别） | 默认遮盖 | 真实主机名拓扑可能敏感 |
| 带标签手机号、籍贯、住址等 PII | 默认不可逆，按确定的字段上下文保护 | 默认不可逆 | 此类数据通常不需要工具还原；禁止误判 PTS/DTS |
| 公网 IPv4 | `{{IPV4_...}}` | `{{IPV4_...}}` | 避免公开目标身份，同时表明协议族 |
| RFC1918 IPv4 | **默认保留**；独立开关可遮盖 | 默认按 IPv4 别名遮盖 | 保留真实子网、路由、拓扑 |
| 公网 IPv6 / 非 ULA 全局地址 | `{{IPV6_...}}` | `{{IPV6_...}}` | IPv6 与 IPv4 区别明确 |
| IPv6 ULA (fc00::/7) | **默认保留**；独立开关可遮盖 | 默认按 IPv6 别名遮盖 | 同类诊断，但独立控制 |
| IPv4 169.254/16、IPv6 fe80::/10 链路本地 | 单独保留选项；建议默认遮盖，尤其 IPv6 地址可能编码 EUI-64/设备身份 | 默认遮盖 | 不把所有 ipaddress.is_private 的特殊网段误当 RFC1918/ULA |
| IPv4 100.64.0.0/10 CGNAT | 不因“内网保留”自动放行，可由高级策略显式保留 | 默认遮盖 | 运营商共享空间并非 RFC1918 |
| 回环、unspecified、RFC5737/3849 文档地址 | 默认保留（原契约）；命中 L1/用户显式敏感词仍保护 | 默认保留 | 协议与教学样本语义 |
| CIDR 前缀、端口 | 在不是 L1 容器时保留真实数字，遮盖的地址旁可展示协议/掩码 | 默认保留，另有可选端口隐私范围 | 不损毁 TCP/UDP 路由分析；不捏造可计算公网位段 |
| MAC 有厂商注册信息 | `{{MAC_...}}` 与可选明确的 public vendor 元数据；设备识别号不可直接给模型 | 默认整个 MAC 稳定别名，默认不披露厂商 | 公司识别价值不等于设备唯一身份 |
| 随机/本地管理 MAC | `{{MAC_...}}`、标识 locally-administered，厂商 unknown | 默认别名 | 不把前三字节猜成真实硬件制造商 |
| SSH public key / fingerprint | 默认遮盖，保留算法名称（RSA/ED25519 等） | 默认遮盖 | 公钥不是私钥，但可关联真实主机/用户 |
| 日期、时间、时区、版本、媒体时间戳、错误码 | 保留 | 日期/时区可选保护，默认保留诊断时序 | 不能同手机号或 IP 混淆 |
| 价格、原始全文 | 依用户任务，禁止未经授权新增出站内容 | stats_only 优先；费用显式 include_cost；全文仍需审查 | 文本语义不可能仅靠确定性规则完全匿名 |

内网地址保留的安全边界：这会向所选 LLM 服务暴露内部网络拓扑，因此 UI 应当明确提示；不是“内网地址不敏感”。仅在用户启用在线代理的诊断模式后独立生效，**不自动放宽审计分享**。对于已经保存过旧 mask_ips=true 的配置，可保留原严格语义并让用户明确选择新诊断 preset（避免升级偷偷放宽）；新启用默认诊断 preset 的规则按上表。用户可明确选用全地址遮盖。单独的开关可以为 IPv4/IPv6 设置不同值；原 mask_ips 保持向后兼容总控。

## 4. IPv4/IPv6 识别与语义保持

1. 使用解析器识别合法地址和前缀位数，而不是删除尾部正则边界；RFC1918 只包括 10/8、172.16/12、192.168/16，IPv6 ULA 是 fc00::/7。IPv4-mapped IPv6 要按其表示族标注，同时避免其中嵌入的 IPv4 被二次无序拆分；是否按映射地址范围保留需明确测试。IPv6 zone ID（%eth0）也是单独语义，接口名按自定义词/主机策略处理。
2. 输出区分 `IPV4_` / `IPV6_`，旧 `IP_` 仍可识别并按现有作用域精确校验；不能因此接受其他接收方的历史别名。更新 engine、proxy、execution 唯一的别名/分类契约及 JS/统计消费者。
3. tcpdump `10.20.30.40.12345 > ...` 先解析地址和十进制端口；非法五段 SSH 目标整体保护，而 v1.2.3.4、数字版本、媒体输出保留。不能一刀切将最后一段当端口。
4. URL 和 SSH 复合对象：用户名/秘密字段仍保护。对于无凭据的内部 URI，目标是能显示内部主机地址但其私有 path/query 可被遮盖；先按结构拆解，保留 scheme/host/port 及必要分隔符。URI 含敏感参数时完整 L1 优先，绝不因内网白名单保留 token。旧整段 URL 规则若尚未安全分解，应宁可整体遮盖。
5. 示例（**拟定输出，不是当前已部署效果**）：`10.20.30.40:443` 原样，`fd12:3456::7` 原样；公网为 `{{IPV4_abcdefabcdef}}:443` 与 `[{{IPV6_abcdefabcdef}}]:443`，CIDR 如 `{{IPV4_abcdefabcdef}}/24`。代号不是可路由地址，不得在模型侧当作真实地址执行 CIDR 位运算。需要公网拓扑时用安全的相等/组关系，不能伪造数值。

## 5. MAC 厂商信息：可保留公司，不保留设备唯一号

IEEE 注册机构分配 MA-L、MA-M、MA-S，分别涉及 24/28/36 bit 的地址块标识；所以前三字节 OUI 通常是 24 bit 注册组织信息，但并非对所有分配的精确厂商定位。公司归属是注册块 assignee（可能为网卡、虚拟化厂商、OEM 或组织），**不能证明设备品牌，更不能证明所在公司、用户、设备所有者身份**。

建议处理：

- 解析 colon、hyphen 和必要的受限结构化格式，同一 48-bit MAC 在同一 scope 输出一致设备代号，保持是否同一设备的信息；展示恢复只在有效本地受控 scope。不要在生产 wire 中发送完整 MAC 尾部。
- 区分 I/G 位（unicast/group）和 U/L 位（universally/locally administered）。全零/广播、协议已知组播值在明确 allowlist 下保留，不把随机/本地管理地址 lookup 成厂商。
- 对 globally administered unicast 可本地查表，按最长注册前缀匹配 MA-S(36)、MA-M(28)、MA-L(24)。数据库应离线随安装或手动更新、写清来源/版本；无数据库/无命中/私有注册不能反查时输出 unknown，不推断。
- 可选择仅保留公开厂商名称（如 `MAC={{MAC_...}} vendor=<registry-assignee>`），或需要协议诊断时保留对应注册前缀、用代号替换设备位；**默认推荐名称 + 全设备别名**。审计分享默认不输出厂商信息，可独立开启。厂商名称本身也可能命中用户自定义词，此时按词规则保护。
- 不调用第三方在线 OUI 查询服务发送完整设备地址，不在 LLM 规则中依靠猜测厂商。现在没有经验证的本地数据库，暂不引入运行时网络依赖，先实现正确分类与别名再评估本地表。

官方资料：[IEEE MAC Address Blocks](https://standards.ieee.org/products-programs/regauth/mac/)、[IEEE RA EUI/OUI/CID Guidelines](https://standards.ieee.org/wp-content/uploads/import/documents/tutorials/eui.pdf)、[Public Listing](https://regauth.standards.ieee.org/standards-ra-web/pub/view.html)。

## 6. 本机 OS 用户级持久短码、Fork、换模与授权

**规则决定：在线发往任何 LLM 的同一类别、同一原值，在**同一台机器、同一实际 OS 用户**下均使用独立持久密钥 + OS 用户 principal 确定性派生同一短码；root 与其他用户不共用。不得绑定 session_id、分支、模型名、provider、endpoint、credential 或协议。** 用户需要不同 Session/Fork/模型对彼此继承的上下文保持语义一致。当前实现会因接收方/会话改变而换别名，属于待修设计问题。审计导出不改变：单包独立作用域（除非用户另行明确选择已有 recipient_scope），不复用在线机器 key。

### 6.1 本机短码与身份

- 本机用户身份指本机实际运行 xsgent 的 OS 安全主体（POSIX 有效 UID、Windows 当前进程 token 的用户 SID），不是 Web 浏览器昵称、模型账号、环境变量 USER 或固定用户名字符串。首次启用时为该主体生成 CSPRNG 256-bit 随机密钥，使用该用户现有私有数据根独立受保护文件或 OS 密钥存储持久化。密钥不能由机器号、MAC、用户名、Session、模型或 API Key 直接派生；真实 UID/SID 额外进入 HMAC 的长度前缀域隔离输入（用户盐，不是密钥）。同一个操作系统用户重命名不改变稳定 principal；sudo 后按实际有效用户区分 root，不能使用 SUDO_USER/USER 等可伪造变量代替。Windows 如无法安全获得 SID 或约束 ACL 则 fail-closed。不同用户、安装/机器各有 key；即使意外复制相同 key 给 root 与普通账号，principal 不同也应产生不同码。默认不复制密钥，不包含于配置同步、审计、普通导出、Release 或公开仓库。
- POSIX 文件 0600、实际属主、regular file、拒绝符号/硬链接与不安全权限、跨进程排他初始化并原子提交/fsync；Windows 使用用户可访问的受限 ACL，能力无法核验时 fail-closed。密钥缺失时区分首次创建/既有状态损坏，不能在解析或读取失败后静默换 key；明确安全重置由用户确认，重置使所有旧短码及缓存失效。
- 公式示例：`base32(truncate(HMAC-SHA256(K_local_user, LP("xsgent-llm-alias-v2") || LP(os_principal) || LP(category) || LP(canonical_value))))`。LP 为长度前缀编码，避免 principal/类别/原值组合歧义；key 和原始 UID/SID 永不出站，类别/值的匹配与大小写、Unicode/IP 格式规范集中定义。相同本机、OS 用户、安全密钥、类别/规范化值必为同一码，类别不同必需分别派生。现有 60bit/12 字符可兼容旧格式，但机器级生命周期更长，**建议新协议 96bit／20 字符**，待用户取舍；识别旧别名不代表允许恢复。有限哈希不能数学上保证绝无碰撞，检测出碰撞必须 fail-closed，不重编号或错误还原；不为极低概率另建全机明文数据库。若要证明跨独立会话全局唯一，另评估最小化无明文 full-digest 冲突登记，不默认维护。
- 对不同文本形态（例如 DNS 大小写、IPv6 展开/压缩）是否归为同一实体必须显式定义；保留型信息不进入短码派生。需要精确执行值时优先保持原本格式和受控字段，不把多个不同原值无条件合并为不可精确复原的值。
- L1 密钥、密码、私钥、Token 不生成可反查机器代号，始终只做不可逆遮盖。

### 6.2 区分全机身份和操作权限

| 所属对象 | 唯一职责 | 状态边界 |
| --- | --- | --- |
| MachineAliasIdentity（复用 RedactionScope HMAC 实现，加载本机 key） | 唯一、稳定地计算 typed alias，不依赖 session/model/receiver | 本机用户持久 key、可信 OS principal 和版本；不能持有可任意反查的全机明文表 |
| Local mappings（内存中的当前上下文） | 从当前本地可信原始消息、工具结果、显式继承的 Fork 历史建立 alias ↔ 原值，检测冲突 | 仅保留完成当前会话和展示/工具恢复所需的明文映射；不用持久化全机明文索引，不授权访问其他会话 |
| ReceiverGrant（复用现有 partition 的权限部分） | 过去实际接受的已签发别名集合、发包回执、协议思考块状态及 CallPrivacyBinding | 按实际 request/session/receiver/generation 检验使用授权；**不能参加短码计算**，不因知道另一个会话里同一码而具备读取其原文的权限 |
| Immutable RequestView | 以当前 policy、可信本地内容生成本请求 wire，确定本请求合法 aliases 集 | 只有真实发送并接受才授予；未发送、被拒绝或不在本次快照中的别名不得恢复 |

同机同 OS 用户跨会话/跨供应商同一别名允许外部接收方关联这些匿名标识，这是用户为 Fork 与长期排障连续性接受的取舍，不向外部宣称跨会话不可关联。不要错误地把本机稳定短码等同于可从 HMAC 逆算的加密密文：恢复依赖当前本地可信映射及授权，不是对短码解密。

### 6.3 切换模型、Fork、重启与增量

1. 同一个 OS 用户的 Session A 与 B、Fork、任意模型均读取同一个本机用户 key、使用相同 principal。新生成的类型别名无需复制旧 session grant；从本会话可信本地内容或用户明确 Fork 的历史重新签发相同别名。
2. 换模型建立新接收方 grant，使用同一机器 alias 编码安全构造实际消息。已存在短码只在有当前可信原值映射及有效来源时允许再次授予；伪造/无权短码不能因为机器 key 相同而获得恢复。
3. 实际发送并成功接受后，仅交集授予本次允许的别名；工具字段恢复遵循现有审批、沙箱与网络边界。若后来识别某值为 L1，把旧别名替换不可逆占位、撤销该值授权，接受前缀缓存失效。
4. 正常重启加载同一安全 key，短码重算相同。映射从本地有权限的原始材料重建；无法找到可信原文的旧别名不自动解密。把本机持久 key 与短暂的可逆表分开；不能为跨重启体验保存全机明文密码映射。
5. 增量脱敏结果按内容指纹、完整规则/已知秘密集合、本机用户 key generation/OS principal、实际 receiver/协议的授权快照复用，不能缓存明文或跨会话未经校验复用 grant。模型端 KV cache 仍由各服务自行管理，换供应商不保证命中同一物理缓存。
6. 当前策略只适用于启用隐私代理的在线请求，未纳入 privacy 的 provider 不得让自动换模悄然外发原文；提醒使用者明确选择。严格审计分享完整扫描，独立命名空间/密钥。

### 6.4 必测案例

- 本机同一 OS 用户、同一原值：A(模型一) → B(其他 provider/账号/协议) → A，Session S1→S2、S1 Fork→S3、服务重启后，均输出完全一致类型短码；机器 key 不变、应用 version 更新不得造成非显式轮换。
- 不同机器、不同 OS 用户（root 与非 root、Windows 不同 SID）、以及独立安装 key，同一原值输出不同；即使测试注入同一 key，只改变可信 UID/SID，也必须输出不同。伪造 USER/USERNAME/SUDO_USER、Web 昵称不得改变身份。复制 key 不应发生在普通安装同步或审计/发布。缺失损坏/不安全权限/并发首次启动失败闭环；显式轮换才新码。
- 未发送、未被接受、伪造、来自其他会话但不存在当前有权限原值、过期或 L1 的别名全部拒绝恢复。Fork 经当前可信历史重新签发后，同一码可在新 receiver 本次请求内恢复。不能仅通过机器级确定性访问其他会话明文。
- 同一类别/同一规范化值多次派生一致，不同类别不混，模拟截断冲突拒绝；保持旧格式只读识别与新格式长度守卫。L1 永不进映射。
- 同一 receiver 增量添加消息，已脱敏前缀与工具 schema 逐字节不变；在重启加载同机 key / Fork 中相同原值短码不变，密钥/权限/规则改变必须重新核验。测本地 processing_ms 和 provider cache usage，不能将二者混同。
- 不允许出站、日志、配置审计、错误、遥测中出现 key 或可逆表；严格 ZIP 不输出 machine alias 映射或机器 key。

本节规定最终在线身份契约：**身份稳定性仅与本机用户密钥、真实 OS principal 和类别/原值有关；授权仍与当前请求及会话/接收方有关。** 现行生产代码尚未实施此修订。

## 7. 在线与审计的开关、生命周期和顺序

建议一套字段定义，多 profile 默认值，而不是两个实现：现有 `enabled`、`profile`、`providers`、`mask_ips`、`mask_project_titles`、`mask_custom_terms` 继续保留。拟新字段 `mask_private_ipv4`、`mask_private_ipv6`（诊断默认 false、strict 共享 true），`mask_link_local`（建议 true），`mask_macs`、`mask_ssh_identities`（启用 strict 在线建议 true），`show_mac_vendor`（诊断可选、strict 分享默认 false），L1 不可关闭。时间和费用继续使用明确的导出选项。仅显示常用独立开关，其余放高级设置；不是新增独立子系统。

- 先识别结构字段/容器，再按原始文本偏移匹配；保留工具签名、协议 ID、enum、required 字段，不能为了替换破坏协议。敏感结构无法处理就 fail-closed。二进制等未支持输入保持现有阻断语义。
- 先脱敏、后截断、再序列化/压缩/下载；文件名、JSON key/value、文本投影、附件预览使用一致策略，Unicode/CRLF 保真。规则加载和覆盖有界；扫描失败不可发送未处理请求或发布未检查档案。
- **目标语义（用户最终修订）：在线 LLM 使用本机 OS 用户身份的统一持久短码命名空间，Session、模型、接收方均不参加短码派生。** 同一类别、同一原值跨 Session、Fork、provider/账号换模及正常重启保持同一短码；不同机器/OS 用户/安装身份默认独立。接收方仅用于使用授权，当前实现须按第 6 节修订。统计只记录类别/数量/耗时，无明文、真实映射或原始 secret。policy 改动必须同步至新请求快照，已有已发送的别名不能因此自动泄露。
- 本地展示精确还原；工具调用仅现有白名单，不能将地址、MAC、SSH 或 URL 别名的恢复当作网络访问授权。L1 或未知、伪造、跨 scope、过期别名永不恢复。
- stats_only 通过白名单不输出正文，full_text 即便全规则通过仍是相对保护而非匿名保证；对外分享单独确认。


## 8. LLM 增量脱敏与模型缓存（性能基准与优化约束）

在 v0.32.1 源码的真实 `transform_outbound_request` 上，以约 4 KiB/条的合成技术消息、一个工具 schema、同一接收方 scope、3 次重复跑 strict；未请求模型、未网络传输。以下为开发环境耗时中位数（非实际模型 SLA、非 token 换算）：

| 原文本体积 | 低命中日志（仅 schema 命中 2） | 混合敏感日志 |
|---|---:|---:|
| 约 35 KiB | 70.7 ms | 81.1 ms |
| 约 130 KiB | 297.0 ms | 248.1 ms |
| 约 513 KiB | 868.4 ms | 1,143.8 ms |
| 约 1 MiB | 2,730.6 ms | 2,401.1 ms |

本机样本说明重复扫描完整消息的成本比短码命中数更值得测量；实际工具数量、语言、敏感词规则、消息分布、CPU 与上下文长度均影响结果。不能把 256K tokens 固定换算成字节或宣称真实用户延迟等于此基准。

建议安全增量优化：保留已脱敏的稳定历史段/工具 schema 结果和精确的依赖标记，新增/变更段按规则扫描。缓存键纳入内容身份、完整 policy/规则 revision、已知凭据值集合的私有指纹、provider+credential+endpoint+protocol+session、scope generation；已知秘密扩展或规则/作用域变化必须使相关缓存失效，并且完成请求级 L1 确认及受控别名授予。优先复用现有上下文快照，缓存有界、不落盘明文、不保存凭据映射、无内容时序漂移，不改变真实发包才计量的口径。增量与全量对同输入做逐字节差异测试，分开记录扫描、HMAC/仲裁、序列化和还原耗时。MAC 厂商查询使用本地索引，不增加网络路径。先用现有 privacy/request_checked.processing_ms 采集 P50/P95，测出缓存收益后才决定是否上线；不可为提速放松 L1 或跳过变化后的重新校验。

模型侧 prompt/KV cache 与本地脱敏计算缓存是两回事。启用/关闭代理、规则改变已发送的历史、切换 provider/credential/endpoint/protocol、scope 重置或 Web 重启，都会因前缀 token 变化可能触发模型冷缓存；已经外发的明文不会被事后开关撤回。当前正常绑定会话的同一 receiver/generation 稳定别名可以保留后续未变前缀；目标改为本机级稳定短码，接收方使用授权独立，缓存仍按 receiver 与 policy 隔离。无显式会话上下文的独立请求不会保证跨请求相同 scope。优先新会话起手固定策略，如需修改安全策略必须接受缓存损失；不能为 cache 保留敏感明文。测试应比较相同策略新增消息前后的精确 wire 前缀、工具 schema 与 provider usage 的可用观测，分别测本地 processing_ms 和服务端缓存命中率，禁止把本地缓存命中当成模型缓存命中。



## 9. 实施批次与验收

1. **P0**：standard/strict 全部 L1 URL 参数保护（包括相对 URI、重复/百分号编码/转义/粘连），结构化凭据回归；带标签的手机号/籍贯。不可将在线恢复链路用作密码恢复。
2. **P1**：复用 RP-02/03/05 实施 IPv4/IPv6 分类、内网独立开关、点分端口和 MAC 两种分隔符；覆盖在线和审计，先设备别名与 I/G/U/L 分类，厂商本地数据库单独可选；不增加远程查询。
3. **P1**：路径/Email/Unicode 与短主机、脱敏后截断；同一复合对象保持诊断结构。全链路跨 Windows/Linux、协议请求/响应、真实浏览器导出。
4. **门禁**：现有 48 个合成样本（18 strict xfail）按修复组转为普通通过；新增分别运行 LLM 出站和 strict ZIP 的配对样本，证明 private IP 在线保留/分享遮盖、IPv4/IPv6 不混、MAC vendor 不能推测、凭据不可恢复、技术数字不误伤。Mock 真实模型协议请求及模拟响应，不需要付费模型或明文用户日志。公开仓库只提交虚构 canary 与机制；已知用户日志继续私有。

审查需要确认的三处产品取舍：
- 现有在线启用者迁移保留旧严格行为，还是统一切换到保留 RFC1918/ULA 的诊断默认？我建议前者，避免升级无声放宽；
- IPv4/IPv6 链路本地、CGNAT 是否需要各自保留选项？我建议高级可选、默认遮盖；
- MAC 厂商是否显示真实公开注册组织名称？我建议在线可选开启、strict 分享关闭，优先全设备别名 + 厂商名称，而非直接暴露 MAC 前缀。

本稿只供审查：尚未改变生产脱敏规则或配置、未发布。



### 9.1 可直接开发的最小批切（不重写现有 Harness）

| 批次 | 主要改动文件 | 验收与停止条件 |
|---|---|---|
| RC-A P0 | L1 识别，RP-01/04/08 的 credential 容器：src/xsgent/redact_engine.py、redaction_categories.py；standard/strict 共用 URL 敏感 query 解析、标签化 PII，协议消费者同步 | 相对/绝对 URL、重复/编码值、认证头、Cookie、密码、手机号/籍贯合成 canary；L1 不入映射，技术数字不误伤 |
| RC-B P0 | 本机持久短码 key loader、RedactionScope、PrivacyScope.partition、CallPrivacyBinding；src/xsgent/privacy_proxy.py、app/privacy.py、llm.py、agent/privacy_execution.py；接收方 partition 只控制使用授权，machine identity 由本机密钥决定 | A→B→跨供应商 C→A、跨 Session、Fork、重启同码；独立 key 不同码；未知/跨会话未授予/旧代际拒绝，安全文件初始化及碰撞处理通过 |
| RC-C P1 | RP-02/03/05/06/07/08：redact_engine.py、app/audit/redact.py、config.py；IPv4/IPv6 alias 类型、私网独立开关、点分端口、MAC 分类/离线厂商、短主机、路径邮箱和 Unicode；先脱敏后截断；Web 设置 CAS | 在线 private 保留、审计遮盖；公开 IP 类型正确、port/CIDR 与 PTS/DTS 保真；MAC 分隔符一致、local vendor unknown；旧规则/前后端协议类别测试通过 |
| RC-D P1 | 复用 RequestView、现有上下文快照；privacy_proxy.py 增量安全段缓存和 L1 known secret 集合失效，llm.py 真实发包绑定和计量；不得创造新持久库 | 全量/增量对同一输入 wire 逐字节相同；追加新内容尾部处理，规则/secret set 变化触发重新核验；有界内存，取消/重启安全；性能配对测试证实收益 |
| RC-E 验收 | tests/test_strict_sharing_canaries.py、test_0047_privacy_outbound.py、test_0047_privacy_execution.py、test_0047_privacy_local_text.py、test_redaction_categories.py、test_audit_export_scope.py 等；新增 key/Fork/cache 专项；Web/browser 与 native CI | 18 个 xfail 修成真正 pass；所有旧正例/反例守卫、真实模拟 wire 与 ZIP E2E；实际用户重导出私有复验，不上传真实日志。未经证明的功能保持禁用 |

### 9.2 增量处理具体算法

1. 冻结 policy / local_user_key_generation / os_principal / protocol / receiver / 可信 session revision。
2. 遍历当前不可变消息与工具定义，检查稳定内容指纹；新/改变项提取结构化已知凭据，其余复用先前安全依赖摘要。在请求范围聚合有效 known-secret 集合，不能忽略新增凭据曾出现在历史中的风险。
3. 如果 known-secret 集合、policy、key generation 或规则类型发生改变，失效相关旧段；无法证明影响范围时全量重扫。其余已成功处理且内容未变的稳定段直接复用脱敏文本、类型与安全计数。不得以“过去明文已经发出”为依据复用明文前缀。
4. 新/变化段走相同确定性引擎；合并成不可变 RequestView，在协议边界做 L1 与结构检查、当前合法别名合集。实际响应已接受才授予当前请求所包含的合法别名。不得用缓存命中替代授权或协议校验。
5. 缓存按内容指纹/完整策略/已知凭据集私有指纹/本机用户 key generation/OS principal/实际接收方协议与授权快照校验，使用现有上下文 owner；限制内存与清理生命周期，不保存明文凭据映射，不新增跨会话全局反查库。
6. Session / Fork / 供应商切换可重算同一码，但切换接收方授权必须按实际 wire 更新；重启 key 同一，缓存可冷启动，未知老别名不擅自恢复。审计导出完整独立 scan。

### 9.3 执行命令与交付条件

```bash
uv run pytest -q tests/test_strict_sharing_canaries.py tests/test_audit_1230_privacy_regressions.py \
  tests/test_0047_redact_engine.py tests/test_0047_privacy_outbound.py \
  tests/test_0047_privacy_execution.py tests/test_0047_privacy_local_text.py \
  tests/test_0047_privacy_ui_stats.py tests/test_audit_redaction_contract.py \
  tests/test_audit_export_scope.py tests/test_redaction_categories.py \
  tests/test_layering.py tests/test_architecture_contracts.py
uv run ruff check .
uv run pyright
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
uv lock --check
```

以上需另加本机 key / 跨会话模型 / 增量缓存 / 实际导出成员专项；实际 Linux/Windows/Chromium CI 必须运行。记录 P50/P95、受控缓存命中/失效原因、输入字节数，远端缓存使用按实际 provider usage 分开报告。任何 P0 没验收都不能宣称隐私模式修好，平台跳过不得算通过。

- [ ] 同机安装 key 下 Session/Fork/任意模型与重启别名不变；不同安装默认独立；L1 凭据不反查，receiver 权限不参加短码派生。
- [ ] IPv4/IPv6 独立；诊断保留 RFC1918/ULA，审计默认保护，MAC 设备尾部保护且 vendor 无查表时 unknown。
- [ ] LLM 只对新增/变更消息增量扫描，同时 known-secret/policy/授权变化正确失效；已脱敏前缀稳定，不声称可保留先前发送的明文。
- [ ] 48 个既有合成样本及新增专项通过，18 个已知 xfail 归零；原有正确保留内容未受破坏，实际 ZIP 及模拟 wire 验收。
- [ ] 代码修订、签名发行、CI 与实际更新验证区分，不提前更新 README 宣称已实现。待用户确认此稿后实施。
