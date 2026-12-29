# 0045 补丁接收与生产接线审计

基线：`f577633`；补丁接收提交：`62c911a`。本报告是本轮源码审计，不代表 0045 已交付。所有探针使用合成凭据与模拟服务，未调用真实语音/搜索厂商。

## 1. 本轮实测与已存在的能力

- 15 个文件，新增 2,672 行、删除 3 行；完整补丁可直接应用到基线。
- 专项回归 80 passed；Node 原生单测 62 passed；Ruff、Pyright（0 errors）、Web checkJs 与协议生成一致性检查通过。
- 本地全量：2,936 passed、16 skipped、9 failed（与基线云环境已知的 4 个 IPC 权限失败、5 个临时目录 Git 祖先污染失败一致）。未执行新提交的 GitHub CI，不将本地结果表述为跨平台全绿。
- 已新增 L3 来源预设、CRUD 校验、脱敏回显、搜索旧格式内存映射、CAS 文件清单、服务端测试 RPC，以及独立语音桥接、听写纯状态机和 PCM Worklet。
- 上述模块尚未构成端到端用户功能。现有 `dialogs.js` 仍显示单项搜索表单，`chat.js` 未接入麦克风、AudioContext 与 /ws/speech 生命周期；新 JS 模块仅被测试引用。
- 原计划的独立厂商实测数字为补丁作者记录，本轮未复跑，不作为本轮已验证结论。

## 2. 阻塞项与回归方案

| ID | 级别 | 源码证据与影响 | 建议修复和验收 |
|---|---|---|---|
| S01 | P0 | `app/sources.py:test_search_source` 对 providerRef 取模型密钥但允许草稿自定义 endpoint；模拟请求中已复现凭据发送至不同域名。 | 引用只从已启用 provider 解析，禁止不同 scheme/host/port 的 endpoint；协议白名单、环境密钥解析、预先校验与运行时同一规则。模拟跨源、HTTP 降级、端口变更全部零出站。 |
| S02 | P0 | `config.py:_project_v2_web_search_to_flat` 遗漏 provider_ref；运行时可能借用其他默认密钥，测试和实际配置行为不一致。 | 明确投影 source、协议正确基地址、禁用不存在或停用的引用；同一来源的测试和运行共享端点/认证解析。无有效默认不得回退其他来源。 |
| S03 | P0 | `config.py:save_web_search_store` 仍覆写整个 web-search.json，现有 UI 可抹除 v2 列表。模拟保存已复现；迁移亦未保留历史 search/fetch 预算、source 等字段。 | 统一写入模型；旧客户端无改动保持 v2，修改则明确拒绝或精准更新指定来源，决不覆盖整个列表。迁移保留全部既有参数、未知版本拒写；验证新旧客户端交错及 CAS 冲突。 |
| S04 | P0 | `app/sources.py:resolve_active_speech_source` 直接返回磁盘条目，绕过官方端点校验；合成恶意 endpoint 已复现被选择。WSS 自动重定向库不一定剥离自定义 X-Api-Key。 | 运行时重新校验固定完整 WSS URL；连接时拒绝任何重定向；端点不合法零网络请求；上游 error 不回显原始 message。 |
| S05 | P1 | `_SEARCH_PROTOCOL_DEFAULT_ENDPOINTS` 包含 Tavily/Brave/Serper 完整请求路径，但 `agent/web_search.py` 再追加 /search 或 /res/v1/web/search；DeepSeek 测试 GET /models 而运行时 POST 搜索，可能假绿。 | 统一存储 base URL，测试复用实际协议请求与响应解析。每个厂商测试断言精确 URL、请求体、鉴权、错误响应和空结果；禁止 2xx 任意 JSON 假绿。 |
| S06 | P1 | `app/settings.py:_prepare_settings_save` 在 commit 内才重新解析候选搜索配置，可能在其他文件已写入后发现错误。默认来源无密钥不一定在第一阶段失败。 | 用候选内存投影先完成解析，合法才生成写入闭包；测试验证失败时所有文件字节及 revision 均不变。 |
| S07 | P1 | `web/speech_bridge.py` 连接中被取消可漏 registry；上游发送/接收失败被吞后仍可能发 completed；没有主动并发等待客户端与上游故障；首帧接收无超时，stop/cancel 未核对 recordingId。 | 一次录音一次终态，全部资源用 finally 释放；对连接、主动停止、取消、异常上游、双路竞态、等待尾句、错误帧及空闲做确定性测试；仅正常收到 session.closed 才 completed。 |
| S08 | P1 | `SpeechSessionRegistry` 只限制单会话，草稿测试 RPC 没有全局并发保护；桥接在收到空的 bytes 时可继续排队。草稿 test 也未按真实 tier/auto_punctuate 发参数。 | 全局及会话双限额，首帧/控制帧/音频总量、帧 PCM 对齐与字符上限，超时必须释放；测试连接与识别模式语义区分，识别档位按厂商真实契约接线。 |
| S09 | P1 | 前端 reducer / worklet 未接入实际聊天与来源设置。 | 先完成设置卡片 CAS、未保存草稿测试及明确计费提示；再完成麦克风控制器（权限、Worklet、尾帧、停止后胶水逻辑、取消、切会话和释放 MediaStream），Chromium fake 上游 E2E；支持不安全上下文降级。 |
| S11 | P1 | `speech_worklet.js` 只发完整 1280 点块，没有 flush 指令或尾帧回执；停录最后不足 80 ms 的音频会丢弃。跨块插值没有上一块末采样保护。 | 实现一次性 flush 与停止握手；用 16/44.1/48 kHz 合成输入断言总采样数、尾帧、PCM 小端及跨块连续性。 |
| S10 | P2 | 搜索外部覆盖标注调用未传 env；语言/路径细节及 Windows 权限、真实设备未闭环。 | 统一使用实际配置读取环境和路径；录音正文/音频/凭据不入日志，实机设备与 Windows 测试在合适环境验证；不得仅凭 Linux 模拟称跨平台完成。 |

## 3. 下一步顺序

1. 安全与数据完整性 S01–S04；复验引用、配置保存兼容与泄露门禁。
2. 统一搜索运行/探测请求 S05–S06，补真实解析、迁移、引用解绑和失败无写入案例。
3. 语音桥接 S07–S08，补取消、异常、超时、并发和安全边界，不向真实服务发送测试音频。
4. Web 设置管理及麦克风接线 S09/S11，新增真实浏览器模拟测试；S10 随同完成文档和跨平台验证。
5. 真实厂商和麦克风验收单独显式开启，仅在用户确认目标和费用后执行。

**交付门禁：** 原补丁保留为本地审查候选；上述 P0 尚未收口前不建议合入 master。本轮测试通过仅说明覆盖路径通过，不等于新增功能安全完整。
