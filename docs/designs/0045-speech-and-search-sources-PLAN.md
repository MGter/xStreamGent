# 0045 语音与搜索来源管理、豆包实时听写

- 状态：**核心路径与模拟端到端已实施；真实厂商及实体设备待验收**
- 日期：2026-12-29（UTC+8）
- 基线：`ebb51cb`（承接 `0042` 稳定化与设置 CAS、`0043` 运行经济性、`0044` 审计导出与脱敏）
- 前置验证：已完成豆包实时语音识别独立脚本探测；原始探测阶段产品接线尚未实施；本轮集成状态见 [0045 集成审查](../research/0045-integration-review.md)。

## 1. 范围与用户操作

在 Web 设置中沿用「模型来源」的卡片与交互模式，新增「语音来源」「搜索来源」。每类支持保存多个账号，分别选择一个默认来源；切换聊天模型保持听写与搜索选择不变。

**首期边界**：语音仅做「说话转文字 → 用户确认后发送」。双向语音对话、朗读回复（TTS）与录音文件批量转写另行规划，不纳入本期。

| 用户操作 | 可见行为 |
| --- | --- |
| 添加来源 | 选择服务类型、公司预设或自定义公司，填写来源昵称、接口协议、地址与凭据。预设自动填充可用协议、默认地址与默认模型。新增来源默认不启用为默认项。 |
| 添加语音 | 选择 火山引擎 → 豆包语音 → 实时识别；填写 API Key 名称（可选备注）与 Key 值，选择识别档位。默认 `seed-asr-realtime-2.0`、`medium`、自动断句。 |
| 添加搜索 | 选择 DeepSeek（直连或引用已有模型来源）、Tavily、Brave、Serper、SearXNG；表单仅展示该协议所需参数。SearXNG 支持无密钥。 |
| 测试连接 / 试识别 | 直接用未保存草稿测试，不改变默认项、不写入会话。明确标出目标域名、是否发送音频或查询、可能产生计费。测试结果绑定当前草稿，修改任意关键字段后自动清除。 |
| 管理来源 | 支持编辑、设为默认、停用、删除。同公司多账号以昵称区分。删除当前默认项前必须先选择替代项或明确关闭该能力；停用或失败后绝不静默切换到其他厂商。 |

公司仅作显示与分组，**协议**决定鉴权、请求构造与响应解析。自定义公司可复用已支持的兼容协议；新增不兼容协议必须提供独立适配器、模拟响应与单元测试。既有「模型来源」数据结构与调用方式保持不变。

## 2. 配置存储、引用约束与调用边界

### 2.1 存储与优先级
- **统一元数据模型**：每条来源保存稳定 `id`、昵称、`company`、`protocol`、`endpoint`、凭据备注名（`api_key_name`）、凭据引用或独立密钥，以及协议参数。按能力分别保存 `enabled` 与 `default_source_id`。修改昵称不改变 `id` 引用。
- **密钥隔离**：`api_key_name` 仅作界面备注，鉴权只使用密钥值。**禁止**将火山方舟（Ark）模型密钥自动复用到豆包语音。密钥文件权限固定 `0o600`（仅当前用户可读写），日志、事件流、审计与错误信息中严禁输出凭据。
- **搜索来源存储与迁移**：`src/xsgent/config.py:1836`（`resolve_web_search_config`）继续保持 `环境变量 > config.toml [web_search] > web-search.json > 默认值` 的优先级。读取旧版单项 `web-search.json` 时在内存中兼容映射为单条来源；仅在用户首次显式保存时升级写入带 `schema_version` 的多来源列表。未配置时保留 DeepSeek 自动发现，显式关闭时保持关闭。界面必须标注外部覆盖来源（如环境变量或 `config.toml`），防止表单展示与实际运行生效项不一致。
- **语音来源存储**：使用独立用户级文件 `speech-sources.json`（带 `schema_version`），未配置时默认关闭。

### 2.2 设置校验、引用联动与 CAS 事务
- **复用两阶段校验与 0042 W3 CAS**：`src/xsgent/app/settings.py`（脱敏回显、先内存校验后原子落盘）与 `src/xsgent/app/settings_cas.py`（共享锁 + HMAC 指纹 + `expectedRevision` / `operationId`）统一覆盖 `speech-sources.json` 与 `web-search.json`，确保多标签页、多客户端、跨进程保存语音或搜索来源时均受同一 CAS 冲突检测保护。
- **向后兼容与安全守卫**：
  - 旧客户端省略新字段时保留现有语音/搜索来源列表，不清空。
  - 密钥字段留空表示保留原密钥，清除必须显式触发。
  - 主机（`host`）或协议（`protocol`）变更后，**禁止**沿用原密钥直接测试或保存，必须重新输入密钥。
- **跨来源引用完整性（搜索引用模型来源）**：
  - 当搜索来源引用某条「模型来源」时，删除该模型来源前须校验引用：若正被启用中或默认的搜索来源引用，阻止删除并提示先切换或解绑；若被引用的模型来源被停用或改地址，保存与运行时均返回明确错误，不静默回退到其他来源。
- **分层与既有链路复用**：
  - L0（`config.py`）负责配置解析与优先级合并；L3（`app/`）负责来源 CRUD、预设与测试逻辑；Web 层仅负责协议编解码与传输。
  - 语音与搜索参考 `src/xsgent/app/providers.py:113`（`provider_presets`）分别提供预设与测试函数；Web 复用 `src/xsgent/web/static/js/dialogs.js:2045` 与 `:2482` 的卡片/测试交互，原搜索设置区 `:1429` 改造为来源管理，只保留一份有效选择。
  - 新增或变更的 Web RPC 字段与测试接口统一声明于 `src/xsgent/web/protocol.py`，并通过 `scripts/gen_web_protocol_dts.py` 同步 `protocol.d.ts`。
  - 后端运行时仅把当前选中的搜索来源解析为既有 `WebSearchConfig`，继续走 `src/xsgent/agent/web_search.py:394`（`_SEARCHERS`），完整保留预算、裁剪与 `web_fetch` 能力限制。

### 2.3 服务端探测与测试防护
- 所有厂商测试均由服务端发起。豆包实时语音固定连接官方 WSS 主机（`wss://openspeech.bytedance.com`），不接受用户覆盖为任意主机。
- 兼容协议自定义地址须按协议校验 scheme 与 host，**禁止**向 HTTP 重定向目标转发任何密钥或鉴权头；自托管搜索地址（如 SearXNG）与公共服务预设分开校验。
- 测试请求限制并发数、单次超时与最大响应体；错误分类明确区分：网络/DNS、密钥缺失/格式错、鉴权失败（401/403）、限流（429）、协议/格式不兼容。

## 3. 实时听写架构与线协议

### 3.1 前端音频采集与交互边界
1. **入口与安全上下文**：输入框旁增加麦克风按钮。仅在 HTTPS 或 `localhost` 安全上下文中请求麦克风权限；对权限拒绝、无可用设备、语音来源未配置/已停用分别给出清晰提示。无论工作区在本地还是远端，均由浏览器采集本机麦克风。
2. **AudioWorklet 采集与重采样**：
   - 使用独立静态 JS 模块注册 `AudioWorklet`（需确认符合当前 Web CSP 的 `script-src` / `worker-src` 策略）。
   - 在点击麦克风的同步用户手势内调用 `AudioContext.resume()`（兼容 Safari 与桌面 WebView）。
   - 不假设硬件固定为 48 kHz（兼容蓝牙耳机常见 44.1 kHz / 16 kHz），在 Worklet 内混为单声道并按实际 `sampleRate` 重采样至 **16 kHz PCM16 小端**，按 **80 ms**（2,560 字节/帧）连续发送，保留静音片段供服务端自动断句。
3. **预览与草稿保护**：
   - 实时转写预览区与输入框草稿分离，不直接覆盖用户输入。
   - 按 `item_id` 维护有序分句：`partial` 更新该句临时文本，`final` 定稿一次；忽略迟到的 `partial` 与重复 `final`。
   - 正常停止并收到尾句定稿后，若录音期间用户未修改草稿，则在原光标位置插入一次（参考 `src/xsgent/web/static/js/chat.js:3104` `insertAtCursor`，避免误触发清空斜杠菜单草稿的逻辑），由用户确认后发送；若录音期间用户编辑过草稿，则保留预览条供手动一键插入。
   - 取消、切换会话或关闭页面时立即释放麦克风并终止上游连接，丢弃一切迟到回调。异常断线后仅允许用户手动取回已定稿文本，绝不自动提交发送。

### 3.2 `/ws/speech` 桥接与最小线协议
复用 `src/xsgent/web/routes/ws.py:45` 的登录态、同源检查与服务端网络访问策略（项目已内置 `websockets>=13` 与 `starlette>=0.40`，无需新增第三方依赖）。未授权或跨源连接必须在发起任何上游厂商请求前直接拒绝。

- **连接与会话绑定**：建立 `/ws/speech` 后校验目标会话归属，绑定 `session_id`、当前语音来源配置快照与本次 `recording_id`。密钥全程留在服务端；音频二进制不落盘、不进聊天广播、不进会话历史与审计正文。
- **客户端 → 服务端帧**：
  - `{"type": "start", "session": "<sid>", "recordingId": "<rid>"}`：服务端连接 `wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime`（握手头 `X-Api-Key`），发送 `session.create`，收到上游 `session.created` 后向前端回发 `ready`。
  - Binary 帧：16 kHz PCM16 小端音频分片（服务端 Base64 编码后转发为 `input_audio_buffer.append`）。
  - `{"type": "stop", "recordingId": "<rid>"}`：前端发完尾帧并释放麦克风后发送；服务端向上游发送 `session.close`，等待尾句与 `session.closed` 后正常关闭。
  - `{"type": "cancel", "recordingId": "<rid>"}`：立即中断上游连接并丢弃后续回调。
- **服务端 → 客户端帧**：
  - `{"type": "ready", "recordingId": "<rid>"}`
  - `{"type": "partial", "recordingId": "<rid>", "itemId": "<id>", "text": "..."}`
  - `{"type": "final", "recordingId": "<rid>", "itemId": "<id>", "text": "..."}`
  - `{"type": "closed", "recordingId": "<rid>", "reason": "completed|cancelled|timeout|backpressure"}`
  - `{"type": "error", "recordingId": "<rid>", "code": "...", "message": "..."}`

### 3.3 并发、背压与资源上限（默认常量）
| 参数 | 默认上限 | 超限行为 |
| --- | --- | --- |
| 单会话并发录音数 | `1` 路 | 拒绝新 `start` 或先显式终止旧路，防止串音与状态竞争 |
| 单帧二进制大小 | `32 KiB` | 立即拒绝并关闭连接（正常 80 ms 帧为 2.5 KiB） |
| 单次最大录音时长 | `180 s` | 服务端主动触发 `stop` 流程收口并提示已达上限 |
| 上游发送队列上限 | `512 KiB` | 队列持续满立即停止并回发 `backpressure` 提示，禁止无限积压或自动重传 |
| 无音频/无响应空闲超时 | `30 s` | 服务端主动收口并释放上游连接 |

## 4. 验证与分阶段交付顺序

### 4.1 阶段 1：来源管理与连接测试
- 实现 `speech-sources.json` 与 `web-search.json` 多来源管理、默认切换、引用校验、主机/协议变更密钥保护与 0042 W3 CAS 接入。
- 语音测试拆分「测试连接」（建立会话并正常关闭，不发音频）与「试识别」（显式发送短样音并计费提示）；搜索测试使用固定公开查询请求 1 条结果，校验响应结构并展示标题与域名，空结果与鉴权失败明确区分。
- 使用本地模拟服务覆盖全协议、未保存草稿、密钥保留/清除、跨域防转发、旧配置迁移、跨文件写失败回滚及切换生效；普通测试套件零真实外网/厂商调用。
- 回归：`tests/test_providers.py`、`tests/test_settings_atomic.py`、`tests/test_web_search_settings.py`、`tests/test_web_search.py`、`tests/test_web_contract.py`、`tests/js/provider_presets.test.mjs`。

### 4.2 阶段 2：`/ws/speech` 后端桥接
- 模拟上游覆盖：鉴权失败、建连超时、重复 `item_id` 分句、迟到 `partial`/尾句、异常断流、队列背压、单会话并发拦截、取消与跨会话隔离。
- 验证未授权/跨源请求在发起上游连接前被拒绝；断言日志、历史与审计中零音频与零密钥残留。

### 4.3 阶段 3：前端麦克风与端到端收口
- 真实 Chromium 配合虚拟麦克风回放固定样音，验证：临时结果替换、停止后仅插入一次、录音期间编辑草稿保护、`insertAtCursor` 不误清斜杠草稿、拒权/无设备提示、切会话/取消立即熄灭录音指示并释放设备。
- 实机补充验证 HTTPS、非 48 kHz 蓝牙设备及桌面 WebView 麦克风权限。
- 完成后同步 README、使用文档与架构分层守卫测试。

## 附录：已完成的独立协议探测记录

- **豆包实时语音探测**（手动脚本 `probe_doubao_asr.py`，当前未入库、不进默认 CI；通过终端隐藏输入或 `XSGENT_DOUBAO_SPEECH_KEY` 注入凭据，依赖本地 `ffmpeg` 内存转码公开 MP3 推流，最多发送 10 秒）：
  - 单次实测公开样音 6.312 秒，开始推流至首个临时结果 1.025 秒，共 14 次 `partial`、1 句 `completed` 定稿并正常收到 `session.closed`（不含建连，不代表浏览器端最终延迟）。
  - 同一实时端点使用火山方舟 Key 返回 HTTP 401，验证了两类密钥必须严格隔离。
- **录音文件接口备忘（非首期）**：`volc.seedasr.auc` 要求 `submit` 与 `query` 使用同一应用与任务 ID，查询体为 `{}`；历史样本查询返回 HTTP 200 / `X-Api-Status-Code=45000092`（任务不存在）。后续若立项文件转写，须先落盘任务 UUID 再单次提交并有界轮询。

参考文档：[豆包实时语音识别](https://docs.volcengine.com/docs/doubao-voice/real-time-speech-recognition?lang=zh) · [录音文件查询](https://docs.volcengine.com/docs/doubao-voice/result-query-http-1)
