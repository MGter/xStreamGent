# 0047-RC v2.2 实施记录： 本机 OS 用户级统一脱敏、LLM 友好型短码契约与在线增量隐私代理

- **状态**：实验性功能（Experimental）— 核心契约已接入（默认关闭）；原生 Windows CI、真实厂商及长期运行待独立验证。
- **风险提示**：在线模型请求隐私代理属于**实验性功能**，开启后可能影响软件性能（本地脱敏与增量校验耗时）及 LLM 对部分上下文的理解；不构成匿名化保证。
- **核心原则（同步写入 `AGENTS.md`）**：模型可见接口（脱敏短码、占位符、工具 schema/返回、错误提示、上下文快照）以 LLM 的理解与执行为出发点，同时以隐私、安全权限、协议合法性与 Core 确定性为不可突破的前置约束。

## 关键实现要点

1. **L0 统一别名注册表（`src/xsgent/privacy_alias.py`）**：
   - 统一定义标准 LLM 友好前缀（`WORKSPACE`、`HOME`、`PATH`、`USER`、`IPV4`、`IPV6`、`MAC`、`HOST`、`SSH_PUBKEY`、`SSH_FINGERPRINT`、`EMAIL`、`URL`、`CUSTOM_TERM`、`Project`）与旧版只读兼容前缀（`WS`、`IP`、`SSH`、`KEY`、`TERM`），采用 60-bit / 12 字符 Base32 后缀与完整前缀解析，避免多段前缀被截断。
2. **本机 OS 用户级持久密钥与三权分立（`src/xsgent/privacy_identity.py`、`privacy_proxy.py`）**：
   - 每位 OS 用户独立维护 `xsgent_home() / "privacy_master.key"`（POSIX `0600` + `O_NOFOLLOW` + 属主校验 + 排他锁原子写，Windows 受限 ACL + LockFileEx；持久初始化标记防止丢失后静默换密钥；损坏或权限不安全时 fail-closed），以真实 OS Principal（POSIX `geteuid` / Windows SID）做域隔离。
   - `LocalUserPrivacyIdentity` 仅负责稳定派生；`RedactionScope` 仅在内存中按规范实体构建局部映射（规范等价格式不误报冲突，真实不同实体冲突 fail-closed）；`PrivacyScope 接收域分区` 仅管控单接收方实际已接受请求的授权，不参与短码计算。
3. **统一脱敏识别与动作矩阵（`redact_engine.py`、`redaction_categories.py`、`config.py`）**：
   - P0：`standard` 与 `strict` 共用 L1 URL/相对 URI 敏感 query（含重复、百分号编码、方法粘连、转义 `\n` 边界）、Path 型 Webhook URL、高频生态固定前缀 Token、语义化 L1 标签（`bearer_token`/`cookie`/`url_password`）与带显式标签的 PII（`phone`/`address`/`id_card`/`passport`）。
   - P1：IPv4/IPv6 独立前缀与细粒度子网开关（`mask_private_ipv4`、`mask_private_ipv6`、`mask_link_local`、`mask_cgnat`，存量 `mask_ips=True` 零静默放宽，`PRESERVE` 不遮蔽 L4 自定义词）；tcpdump 点分端口、CIDR、IPv4-mapped IPv6、zone ID；MAC 冒号/连字符归一化与 I/G+U/L 分类；SSH 公钥/指纹与复合结构语义保留。
4. **在线双层增量缓存（`privacy_proxy.py`）**：
   - Layer A（有界内存 LRU 内容段缓存（最多 1024 段 / 16 MiB 估算预算），不绑 receiver，按内容指纹 + 完整策略指纹 + known-secret 指纹 + key generation + principal 校验）与 Layer B（每请求无条件协议 guard + 实际接受后 `confirm_issued`）解耦。
5. **Web UI 实验性标识**：
   - 在设置弹窗「隐私与脱敏」与侧栏「脱敏统计」加入克制的线性烧瓶图标 + `实验性` 徽章，明确提示性能与 LLM 理解影响。


## 合并审查修订

- 主密钥文件的 `key_b64` 及活跃密钥的 Base64、URL-safe Base64、十六进制变体均进入不可逆凭据保护；实际协议 body 再检查，密钥未发送。不能把代理等同于能阻止任意编码外发的网络沙箱。
- 初始化标记写入后丢失密钥拒绝继续，不自动轮换；有显式恢复函数，无自动轮换 UI。旧会话每回合校验身份；跨模型和 Fork 相同实体稳定，授权独立。
- 新在线配置保留 RFC1918 与 ULA，Project 独立默认关闭；旧明确全 IP 脱敏或已经开启的配置不静默放宽。严格分享仍遮盖全部敏感私网地址。MAC 厂商离线数据库不在本次交付。
- 清除缓存旧策略条目，并限制字节开销。新增 133646 字节独立合成样本：冷扫描 557.3ms，4 次热扫描中位 3.2ms，冷/热出站消息一致；这是内容段微基准，不是实际模型 TTFT。
- 48 个独立分享 canary 全部转为普通通过，包含中文籍贯、短主机名、嵌入邮箱、Unicode/截断 home 路径、转义 URL 等原剩余 9 例；另有语料契约测试。仅提交合成材料。

## 验收记录（v0.35.0 本地）

- 本地全套 pytest 首轮 3489 passed / 18 skipped / 11 failed；其中 9 个失败在未加补丁的 v0.34.0 独立工作树逐一复现（沙箱 IPC 与临时目录 Git 基线），另两项为旧 WS/IP/SSH 别名断言与显式 chain 排除，已按新契约修正并重跑。最终独立 RC/分享样本/架构/两项审计契约专项 71 passed；另外 Web JS/隐私回归 28 passed、TUI 4 passed，JS 111 passed。
- 浏览器首轮 24/26 通过；对 Project 默认值和实验性徽章标题做修订，修复首次会话快照迟到导致草稿丢失的真实竞态。同会话重同步保留文本与附件。E02、隐私设置真实 CAS、七皮肤布局导航最终重跑 3/3 通过；窄屏布局焦点专项亦通过。原生 GitHub CI 才是全组合最终验收。
- 未运行真实模型、未发布签名包；原生 Windows 密钥 ACL 与并发初始化已接入 Windows CI，实际结果须以该提交 CI 为准。
