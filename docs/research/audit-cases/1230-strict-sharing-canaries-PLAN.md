# 0047-RP：严格分享脱敏边界收口与合成样本库

状态：**样本与测试已沉淀，8 组边界待修复**。基线 v0.32.1 / 9e8c3fe。该文档不包含实际审计日志、私有账户、路径、会话标识、网络地址、手机号、地区或价格。全部 canary 是独立构造的合成值，不是实际值变换、哈希或摘录。

## 1. 交付物和测试口径

- [strict-sharing-canaries.json](../../../tests/fixtures/privacy/strict-sharing-canaries.json)：可直接作手工样本、数据驱动测试的 48 项合成输入，附 hide/preserve/irreversible、项目词与自定义词配置。所有模拟密码和 token 仅用于形式匹配，均非生产凭据；手机号形态为人工构造数字，**不作为真实联系方式、不声称号码已分配或未分配，不联系、不登录、不探测**。
- [test_strict_sharing_canaries.py](../../../tests/test_strict_sharing_canaries.py)：使用真实 strict RedactionSession + redact_text；30 个已通过的功能 canary、1 个样本契约测试，18 个原始严格 xfail（v0.35.0 已逐项修复并删除 known_gap，48 个 canary + 1 语料契约通过）。不得将 xfail 称为已通过或把合成测试替代真实出口复验。
- 复用已有 [上一批回归](../../../tests/test_audit_1230_privacy_regressions.py)，不新增脱敏引擎、在线 LLM 子系统或向量库。既有脱敏效果不退化。

证据类型：实际私有审计上观察到的形态，已在当前源码用独立合成数据复现；计量信息和实际值仅留在私有审查。任何实际全文都可能含未知业务秘密，即使 canary 全绿也不能承诺绝对匿名。

## 2. 去重后的修复清单

| ID | 优先级 | 已证实机制/现有位置 | 实施方案 | 强制回归 |
|---|---|---|---|---|
| RP-01 | P0 | 相对 URI query 不进入 _collect_url_spans；键值可能被自定义词拆分 | 支持明确 request-target/path?query 场景；用现有 _SENSITIVE_QUERY_KEYS 和解码后的键识别；完整 value（重复键、编码、@ 尾部、转义）L1 不可逆遮盖。不能泛化任意代码 key= 变量 | relative-uri-query、relative-uri-encoded-repeat 与 absolute-url-query/repeated-query |
| RP-02 | P1 高 | _RE_IPV4_CIDR 首尾边界拒绝合法 IPv4 后的 .port；SSH 五段目标不命中独立 IP | 增加上下文限定的 tcpdump endpoint parser（四段有效 IP + 0–65535 端口）；优先覆盖 endpoint 的 IP 区段，保留端口用于诊断。五段 SSH 目标整体 alias。禁止靠删除正则边界把版本号截成 IP | tcpdump-ip-dot-port、ssh-five-dot-target、numeric-technical |
| RP-03 | P1 高 | _RE_MAC_ADDRESS 只匹配冒号 | 支持完整相同分隔符的六组十六进制字节（冒号、连字符；不吃 UUID 或日期）；全零/广播的保留规则统一按标准化值判断，别名作用域一致 | mac-hyphen、mac-json、mac-colon、mac-broadcast |
| RP-04 | P0（对外分享） | 个人资料中带标签的手机号/籍贯没有统一出口规则 | strict sharing 添加上下文限定 personal_phone/birthplace 等 PII 类别：仅电话/手机/Tel/Phone/Mobile 等标签和合法号码形态；籍贯/户籍等标签按字段/行边界保护完整地理信息。默认 strict 共享开启，不改变在线模型恢复/执行能力，不对所有 11 位数字套规则。必要时用户自定义词保护姓名、组织和地址 | labeled-phone、labeled-mobile-en、labeled-native-place、numeric-technical |
| RP-05 | P1 | _RE_SSH_TARGET/_RE_HOSTNAME_CONFIG 不覆盖 short host | 只在显式 SSH 命令参数、ssh config 或真实 hostname 输出中支持裸主机名；现有 localhost/公开 git shorthand 保留；不能把任意 hostname 自然语言词当主机 | short-hostname、ssh-bare-host、ssh-fqdn、public-git-shorthand |
| RP-06 | P1 | _RE_EMAIL 的路径前缀 / 排除造成内嵌邮箱漏识别 | 在文件名/路径上下文允许完整邮箱 token，仍区分 git@host:repo、@click.option、代码语法；同一身份在普通文本与路径中映射一致 | embedded-email-path、email、public-git-shorthand |
| RP-07 | P1 | _RE_UNIX_USER_PATH/_RE_WIN_USER_PATH 有 ASCII 与终止符边界；截断发生在脱敏前的预览可能保留前缀 | 对结构化路径/预览**优先脱敏再截断**，加保护已有截断形态、Unicode 姓名、中文标点、Windows 正反斜杠、JSON 转义、空格用户目录；保留后续目录/扩展名与正文 | chinese-punct-home、unicode-posix-home、unicode-windows-home、truncated-home、paths-ascii |
| RP-08 | P1；含凭据时 P0 | _RE_URL 依赖 \b，紧贴方法/字面量转义换行会漏掉 URL | 先解析结构化字符串并在明确 HTTP method/转义行分隔边界提取 URI；有 secret query/userinfo 必须复用 RP-01 L1。禁止盲目删除所有单词边界或把全体文本 unescape 后改变原证据 | adjacent-url、escaped-newline-url、url-userinfo、absolute-url-query |

### 口径不是漏洞的两项

1. strict manifest 的时间窗、时区隐藏不使所有原文日期、时序、时区和端口消失。提供**独立可选分享范围**（如 redact_timestamps、redact_local_ports），用户显式开启；保留统计时长、排序和 PTS/DTS，不默认损毁诊断证据。
2. 费用由 include_cost 显式控制；字段存在不等于值已计价，更不能把 null 当 0。模型字段 null 与空文本、多路线或无可观测模型调用分开解释。无需新增脱敏引擎来修统计口径。

## 3. 实施批次（先机制，后出口）

- **RP-A（P0）**：RP-01 + RP-08 的凭据检测合并，L1 必须不可逆、不进入 alias scope、对嵌套 JSON/百分号编码完整遮盖；RP-04 针对严格分享的个人资料字段。首先把对应 xfail 转为普通断言；不可逆类别及展示标签新增时同步脱敏类别集合、协议/静态 JS（参照 tests/test_redaction_categories.py），保持现有在线隐私契约、用户开关和可逆恢复不变。
- **RP-B（P1）**：RP-02/03/05 网络端点识别与保留策略；优先语义解析，统一规范化 MAC 和 IP 比较，标准保留值必须继续保留。只在 strict 出口启用容易误伤在线工具路径的扩展规则。
- **RP-C（P1）**：RP-06/07/08 剩余路径/文本边界，落实导出预览与留底先脱敏后截断；不仅修正 regex，还要核对 assembler 顺序。用跨平台素材验证 Unicode、UTF-8、Windows 路径、JSON、CRLF。
- **RP-D（验收）**：对统一事件、工具输出、会话标题/项目、正文、report、metrics、summary、manifest 等所有 ZIP 成员做独立 canary 扫描（不要复用同一识别器证明自己正确）。重导出合成会话后比较 ZIP SHA、CRC、JSONL 可解析性及统计不漂移；L1 失败不可发布档案，其他未知候选明确告警。真实包由用户重新导出后私下复核，不能上传原始材料或仅凭 unredacted:false 断言匿名。

每组修复后显式删除其 fixture known_gap，pytest strict XPASS 防止漏更新。保留负向 canary（C++ namespace、版本号、PTS/DTS、保留/广播地址、公开 Git 简写）。不为消灭漏报而全局吞技术数字。

## 4. 验收命令

```bash
uv run pytest -q tests/test_strict_sharing_canaries.py \
  tests/test_audit_1230_privacy_regressions.py tests/test_0047_redact_engine.py \
  tests/test_audit_redaction_contract.py tests/test_audit_export_scope.py \
  tests/test_redaction_categories.py
uv run ruff check .
uv run pyright
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
```

发布前实际跑 Web 导出 E2E、Windows/Linux CI、私有重导出回归；所有 RP 组 xfail 清零，L1 与既有识别规则不退化，人工核对误报和未知值。只有针对实际测试过的输入范围宣称通过，不能宣称全量数据 100% 匿名。
