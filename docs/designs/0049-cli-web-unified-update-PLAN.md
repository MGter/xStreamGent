# 0049：0046-U5 CLI / Web 统一更新中心实施 PLAN

- 状态：**代码已接入，正式发行与真实跨版本升级仍待验收**。旧受管 bootstrap 不随 Python wheel 自动替换；验签刷新前保持 Web 更新入口。
- 日期：2026-12-30；复核基线：master `9e8c3fe`（v0.32.1）。
- 上位契约：[0046 正式发布、安装器与在线升级](0046-release-distribution-and-self-update-PLAN.md)，尤其第 16 节三渠道与 LRO-07/08 取消、恢复修订。
- 目标：在已受管 Linux 机器直接执行 `xsgent update`，得到与 Web 版本更新中心一致的检查、安装、切换、取消、恢复和回滚体验；保留原脚本接口。
- 原则：**两个界面，一个控制面、一个状态机、一个提交者。** 不扩张 Core，不引入新服务、数据库、下载器或第二份更新事务；默认手动检查、手动安装。

## 1. 源码复核：必须先解决的阻塞

| 源码 | 已有事实 | 实施决定 |
|---|---|---|
| `app/update_lifecycle.py:detect_install_info`、`app/update.py:UpdateService` | 受管能力取决于 Web 子进程的 supervisor 环境标志和收据校验；独立 CLI 通常只能获得只读状态 | 不伪造环境变量或使用测试专用 `verified_lifecycle=True`；远端查询运行中的实际服务 |
| `packaging/bootstrap/supervisor.py:main`、`launcher` | **所有非 web 命令都持有共享 writer.lock，直至子进程结束**；维护中拒绝启动，升级切换需要独占 writer.lock | P0 自锁：如果直接给 update 增加常驻菜单/--wait，CLI 自己会阻止切换。受管启动器必须为严格限定的无数据写者 update 客户端免租约；旧启动器禁止提交此类事务 |
| `web/ops/update.py`、`web/protocol.py` | 已有九个 Update RPC，Pydantic 校验，JS 与 Python 共用协议，UpdateService 只提交请求 | 直接复用 /ws；不新建 HTTP 更新写 API，不从 CLI 直接调用 request_* |
| `web/routes/auth.py`、`web/routes/ws.py` | Web 使用端口绑定的 Cookie 与同源校验；desktop health 有绑定端口的令牌 HMAC 挑战；/api/update/health 回环可读，但不证明身份 | 沿用现有认证；先验证服务器再发送凭据，绝不把 health 当授权 |
| `web/update_control.py`、`web/hub.py:handle` | draining 阶段允许 status/cancel；health 阶段控制通道暂不可用，HTTP 也可能 503 | CLI 在重启期容忍断开；终态由事务和实际运行收据共同确认 |
| `web/routes/ws.py:control`、`web/ops/update.py` | Socket 断开时取消 handler task；asyncio.to_thread 的工作线程未必随取消停止 | 更新写操作在服务端拥有明确的 worker 生命周期，rpc_inflight 真实覆盖线程结算，不因断线提前释放 |
| `app/update.py:status`、`supervisor.py:switch/recover` | 单事务快照，成功 committed；用户回滚和自动回滚均可能 rolled_back；准备失败为 idle + lastError；writer_busy 为 staged + lastError | 不编造 failed/cancelled 状态，不按单一 state 判断结果；绑定 operationId、动作、目标收据、lastError |
| `web/static/js/update_dialog.js` | 已有 Stable/Preview/Source、取消、切换、轮询；用户取消时显示提交请求并等待终态 | 保留现行 Web 体验，不把 CLI 菜单逻辑塞进前端；两端共享状态和风险语义 |
| `docs/usage.md` | systemd 用户服务是可选配置，不是所有安装都存在 | 未运行时显示正确启动方式，不暗起进程或强行服务重启 |

最重要的新增发现是 writer.lock 自锁。必须先通过真实 launcher + supervisor 的无人为锁注入测试，而不是仅 Mock UpdateService。

## 2. 架构和职责

```text
CLI (Click 菜单/命令)                 Web (原生 ESM 更新中心)
        |                                    |
        +---- 已认证、同源、既有 /ws RPC ----+
                            |
                Hub.handle / 协议校验 / 准入门禁
                            |
                        UpdateService
                验签/候选/CAS/请求提交/状态
                            |
           update/transaction.json + 现有锁/取消意图
                            |
              固定 bootstrap supervisor/updater
          下载 → 校验 → 准备 → 排空 → 切换 → 探活
                        → 提交或补偿
```

| 模块 | 职责 / 改动 |
|---|---|
| 新增 `src/xsgent/app/update_client.py`（L3） | 本机服务发现与身份验证、RPC transport、结构化 status、提交一次/重连观察；仅允许更新 op 白名单；不导入 L4 web 或直接写事务 |
| 新增 `src/xsgent/update_cli.py`（L4，需将该前缀显式加入 layer guard） | Click 选项/TTY 菜单、风险确认、格式化、退出码；`cli.py` 仅注册和转发，不机械搬动系统 |
| `src/xsgent/app/update.py` | 复用全部方法；必要时补齐稳定响应字段/错误码；不改变已验证的 release sequence、验签、版本兼容和 CAS |
| `web/ops/update.py`、`web/routes/ws.py` | 保留同一入口；更新 RPC 按 owner/drain 原则管理取消；不新增通用代理执行能力 |
| `web/update_control.py` | 维护 `draining` 阶段放行只读、无数据访问的 `GET /api/desktop/health`（保持回环与 HMAC 校验，`stopping` 仍拒）；不为 CLI 绕过写门禁 |
| `packaging/bootstrap/supervisor.py`、`scripts/install.sh` | update 无写者租约入口、能力标志；所有 `install-receipt.json` 写入入口同步写入 `cli_update_protocol`；维持其他命令的共享锁、Web 独占生命周期约束 |
| `web/protocol.py` / `scripts/gen_web_protocol_dts.py` | 仅在确需补充公共响应契约时调整并重生成；不要在 CLI/JS 分别维护业务状态机 |

在 `tests/test_layering.py:LAYER` 中登记 `("xsgent.update_cli", 4)`，保持各层白名单零增长，L3 不反向 import L4 Pydantic Web 模型，线协议使用最小共享字段常量/纯数据定义（若已有则复用）。仅为更新域使用现有 websockets 和 HTTP 客户端，不引入第三方库。TUI 后续沿用同一 client，本期不增加 /update 弹窗。

## 3. P0：启动器与能力协商（先实施）

### 3.1 无写者的窄入口

现状 `supervisor.main` 在非 web 分支进入共享 writer.lock，且检查 maintenance。改为在获取 writer.lock **之前**分发严格的根命令 update：

- 只匹配固定首个根命令 token `update`（顶层合法选项如存在，先以明确白名单解析；不能凭 argv 中包含 update 判定）。保留所有其它命令原路径：Agent、TUI、远端、工具、session、普通 shell 仍持有共享 writer.lock。
- 这一分支只能启动当前受管安装的交互控制客户端；禁止调用旧 CLI 的直接 request_install/request_rollback、插件或任意命令执行路径。针对旧程序回滚兼容：**先确认该安装版本支持无写者客户端协议**（建议由新安装器和 supervisor 从目标 wheel 中的固定只读能力标记生成收据字段 `cli_update_protocol: "rpc-v1"`；旧收据缺失则走 legacy 共享锁，只读或明确提示转 Web。不得仅凭版本号、用户环境变量、CLI 参数或可外部覆盖的路径判定；标记随现有经校验包的安装产物产生，Source 仍受已同意的未签名边界约束）。不能仅以 supervisor 自身版本推定程序支持。
- 为认可该协议的 update 子进程传递专用能力标志（例如 `XSGENT_UPDATE_CLI_PROTOCOL=rpc-v1`）；此标志只用于 UI 能力协商，不是授权凭据。起动命令和解释器由可信 current 收据确定，复用常规安全环境；不修改安装目录、不生成第二个 supervisor、不持有任何持久数据写者租约。固定子进程的退出不得连带终止 Web。
- 无写者客户端在切换/维护期间允许启动和观察；服务端照常限制可调用操作。CLI 自身旧 Python 进程继续从已存在的版本目录读取代码，不能清理仍被客户端加载的目录；版本目录清理不纳入本期。
- 旧 bootstrap 或旧 app 缺少协议能力：管理客户端显示“请通过签名发布刷新固定启动器，暂用 Web 更新”；允许只读查询并快速退出，禁止进入可提交/长等待的交互模式。不得通过 shell 导出该变量、移除 writer.lock、强杀其它会话或测试注入旗标绕开。

### 3.2 安装与迁移

已安装受管 supervisor 是固定信任根的一部分，wheel 更新不自动覆盖它。新能力需经正式签名资产发布后，通过 0046 已有停机验签刷新流程或新版安装器迁移；不要用 master Source 覆盖 bootstrap。旧 app + 新 bootstrap、新 app + 旧 bootstrap、回滚到旧 app 均应工作在安全降级模式。交付文档显式列出升级先后顺序及恢复途径。无需新增定时发包或自动查询。

验收：真实 supervisor 启动 Web，再经真实 launcher 执行 install --wait，持有 CLI 等待过程中完成独占切换；另起真正 writer（模拟 Agent）仍阻止切换；坏参数/普通命令无法进入免锁分支。开发时用隔离 HOME 的合成签名测试包，不使用生产签名私钥。

## 4. 服务发现、身份与连接（P0）

### 4.1 确定唯一目标

1. 使用 `managed_root_dir()` / `xsgent_home()` 统一路径，遵守 XDG 与 XSGENT_HOME，禁止硬编码个人绝对路径。
2. 用户显式 `--url http://127.0.0.1:PORT` 或 `http://[::1]:PORT` 优先；允许受正常 CA 验证的 HTTPS 显式回环 URL。只接受 http/https、数值回环 IP、明确端口及空路径 /；拒绝凭据、任意 hostname、路径、query、fragment、重定向、非回环及混淆编码。不要把客户端 IP 参数视为用户可填写字段。
3. 否则读取同一个 managed root 下已有 `update/ready-*.json` 的 port/pid/prefix 元数据。读取有界、regular file、正确所有者、禁止 symlink、不信任过期或零端口；与现有收据 current 以及进程身份核对，标记仅是发现候选，并非授权。避免修改现有 ready 文件的监督器契约。
4. 多个候选时逐个完成验证，唯一可信实例才自动连接；不唯一要求明确 --url，不扫描随机局域网端口。没有标记可探测默认回环 5080；探测不成功即离线，不能把其他同端口进程当 xsgent。
5. 确认目标是本机受管 Web，而不是浏览器远端、SSH 工作区或其他安装根。校验 authenticated status 的 install.managedRoot、currentDir、实际运行版本身份；显式 URL 也不能绕开。显示服务地址与版本/提交，不打印原始 token。

### 4.2 沿用现有认证，不增加通用写接口

- 读取当前用户已有 web-token（不调用 load_token 生成/覆写）；0600、正确属主、regular file、拒绝符号链接和超长文件；只在内存存在。如服务用了不同显式 token，必须使用交互安全输入或明确配置的私有凭据文件，不以 argv、URL 或 stdout 携带 token，不放入 Git。
- **先挑战后凭据**：调用现有 `/api/desktop/health?nonce=port-<PORT>-<fresh-random>`，校验 service、nonce、HMAC-SHA256(`xsgent-health:<nonce>`) 的 proof（常数时间比较），端口绑定、必要的进程信息。普通 /api/update/health 的 ok 仅是可达性，不足以证明服务身份。验证失败绝不发送 token/Cookie。
- 验证身份后，使用现有 /login 表单获得端口作用域 Cookie，拒绝跨 origin 重定向；也可从共享认证纯函数生成现有 Cookie 值，不能复制不同散列算法。只把临时 Cookie 发给同一个经验证地址，WebSocket Origin 与 Host 一致；服务端依然使用真实连接 client_ip、IP access control 与 auth.allowed。
- 控制 HTTP/WS 使用独立 direct transport，显式不继承系统 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY（根据锁定 websockets 版本选择参数并测实际行为）。下载代理仍作为 RPC 的 proxyUrl，使用现有 normalize_update_proxy_url，绝不使身份请求绕到代理。TLS 不关闭证书验证。传输设置连接/读超时、最大帧及 JSON shape 检查，无凭据日志。
- 维护 `draining` 期间放行只读、无数据访问的 `GET /api/desktop/health`（仍受回环 + HMAC + IP 门禁约束，`stopping` 仍返回 503）；HMAC 挑战通过后直接以共享纯函数生成端口作用域 Cookie 连接 `/ws`，避免依赖 `POST /login`，确保 `draining` 阶段仍可建连观察与发起 `update.cancel`。
- 未运行：交互显示 `xsgent web --no-open`（原安装参数/端口），检测确有 systemd 用户 unit 时才提示 `systemctl --user start xsgent-web`；不启动、停止或修改服务。明确区分离线/权限/身份不匹配/未受管/维护中/协议不兼容；只读 `xsgent update status` 在 Web 未运行时可安全降级展示本地只读快照并附启动指引，所有写操作仍严格要求已认证运行中服务。

## 5. RPC 契约与三渠道

现有 /ws 控制请求 `{"id":"unique-rpc-id","op":"update.status","args":{}}`，响应 `{"re":"unique-rpc-id","data":{...}}` 或 `{"re":"...","error":"...","extra":{"code":"..."}}`。客户端运行独立后台 reader 协程持续排空并丢弃非 `re` 异步广播事件（防止活跃回合流式推送塞满 `hub.clients` 队列触发 `1013` 踢线），仅按 `re` 派发对应回复，不订阅 agent 会话。RPC id 与 operationId 不相同。拒绝未知 op；服务端保留 Pydantic extra=forbid 与现有注册/校验路径。

| CLI 行为 | 现有 RPC | 参数与判定 |
|---|---|---|
| status | update.status | {}；install、state、stateRevision、operationId、pendingAction、cancelRequested、lastError、currentChannel/currentCommit、installedVersions、supportsChannels/supportsCancelIntent、canMutate、rollbackSafe |
| check stable/preview | update.check | {channel, proxyUrl}；以服务端候选/available/签名及兼容判断为准，不自己比较 SemVer。正式 Release 未找到是独立状态 |
| check source | update.dev_check | {branch:"master", proxyUrl}；仅官方 master 快照；当前 SHA 相同提示 already current |
| install stable/preview | update.install | targetTag、channel、expectedRevision、operationId、proxyUrl；只允许刚检查的对应候选，服务端校验 revision 和目标，不接收任意 artifact URL |
| install source | update.dev_install | targetSha（完整 40 位）、expectedRevision、operationId、allowUnverifiedDev:true、proxyUrl；显式风险确认；服务端重新校验候选、branch 和 commit |
| rollback | update.rollback | expectedRevision、operationId；仅 rollbackSafe 的 previous；成功返回 rolled_back 是主动回滚，不是异常 |
| switch | update.switch | targetDir 从 installedVersions 枚举、expectedRevision、operationId、allowIncompatible（独立风险确认） |
| cancel | update.cancel | expectedRevision、当前**被取消**事务的 operationId（不是新生成的名称）；仅支持取消的阶段 |
| source git 工作树 | 不自动调用 update.git_sync | 只读检查/提示用户停服务后手动同步；不把受管 Source 部署和原地 Git pull 混为一谈 |

执行请求以服务器响应为真源，任何候选/版本/权限变化必须重新展示，不能自动重试写操作。服务端既有原子锁 + expectedRevision 校验保证跨 Web/CLI 的并发冲突；busy/revision_conflict 后刷新，不替用户选择新版本。候选检查会更改 revision，确认页使用 check 返回的 revision，不拿菜单打开时的旧 revision。Stable/Preview 保持 0046 验签、接收序列、数据前后兼容及包哈希，Source 不声称有签名与数据回滚证明。沿用 existing remote policy，不因 CLI 方便而放宽 Web 远端写权限。

## 6. 用户界面、命令与退出码

### 6.1 交互式菜单

```text
xsgent 更新中心
  当前运行：v0.x.y · Stable · <commit>
  安装：受管 Linux；服务：http://127.0.0.1:<port>
  事务：空闲 / <真实阶段>；可回滚：是/否
  本次下载代理：自动（宿主机无凭据代理）
  1. Stable 检查并安装
  2. Preview 检查并安装
  3. Source 检查并部署
  4. 已安装版本 / 回滚
  5. 查看 / 等待 / 取消当前事务
  6. 设置本次代理
  7. 退出
```

- `xsgent update` 仅在 stdin/stdout TTY 启动菜单；非 TTY 等价 status，不阻塞 stdin。仅用户选择时检查，不做后台定时查询。展示实际 capability，不支持的操作禁用并解释。
- 选择某渠道先 check，只有目标候选存在且可安装才显示当前/目标、完整 SHA（界面可缩写但确认快照保存完整值）、签名状态、兼容/回滚边界、大小（有真实值才显示），再确认。无更新直接返回，不提交。
- Source 警告未经正式签名，执行后用户数据可能不兼容；单独确认后方发送 allowUnverifiedDev。切换不兼容版本同样独立确认 allowIncompatible。通用确认或代理设定不能隐式授权。
- 正常交互提交即显示 operationId，再进入可退出等待；退出/返回菜单不会取消已提交任务。将活跃事务显示在菜单首页。每一次远端更新目标为本机 Web 宿主，不涉及用户当前项目代码或 SSH 目标。

### 6.2 CLI 参数

保留原命令名和 JSON 输出形态；新增选项采用 Click，示例：

```text
xsgent update [--url URL]
xsgent update status [--json]
xsgent update check --channel stable|preview|source [--proxy URL] [--json]
xsgent update install --channel stable|preview|source [--tag TAG | --sha SHA]
    [--proxy URL] [--operation-id ID] [--wait] [--yes] [--json]
    [--allow-unverified-dev]
xsgent update rollback [--operation-id ID] [--wait] [--yes] [--json]
xsgent update switch --dir INSTALLED_DIR [--allow-incompatible] [--wait] [--yes] [--json]
xsgent update wait [--operation-id ID] [--timeout SECONDS] [--json]
xsgent update cancel [--operation-id ID] [--yes] [--json]
```

- --url 放 group 或明确一致的子命令选项；--channel 默认 stable；tag 仅 stable/preview，sha 仅 source，互斥参数验证在发请求前完成。未给目标时先检查（先前已验签且未变更的候选也可用），不自动替换用户显式 tag/sha。非 TTY 要求 --yes 才提交写操作；Source 另要求 --allow-unverified-dev，switch 另要求 --allow-incompatible（确实不兼容时）。
- 旧 --no-systemd 参数不静默变义。保留解析并明确诊断：受管 RPC 的事务由 supervisor 接手，不能承诺只写不执行；若用户设置旧参数则拒绝该请求并解释，不提交。旧脚本用法迁移写入 usage/changelog，检查现有调用测试，不破坏 status/check 的 --json 与 10/0 语义。
- --json 的 stdout 恰好一个最终 JSON 对象（status/check 兼容原 key，写操作附 operationId/目标/接受或终态）；进度放 stderr 或不显示，禁止 ANSI/凭据。非 JSON 显示阶段/错误码和建议。--wait 无数据进度不捏造百分比，超时不 cancel。
- 不带 --wait 的写命令退出 0 表示已受理，不表示完成；--wait 仅核验实际终态后返回成功。

| exit code | 契约 |
|---|---|
| 0 | status 成功/check 无更新，或 mutation 已受理（无 wait），或已证明目标切换成功（有 wait） |
| 10 | check 有可用新候选（旧脚本兼容）；不是失败 |
| 20 | busy / revision_conflict / writer_busy |
| 21 | 验签或完整性失败 |
| 22 | 准备/部署失败，未切换 |
| 23 | 非预期自动回滚；主动 rollback 成功仍为 0 |
| 24 | recovery_required |
| 25（新增） | 已确认事务取消且未替换目标 |
| 26（新增） | 等待超时 / 请求响应遗失 / 结果未知；不能判断为未执行 |
| 1/2 | 离线、不支持、认证失败 / Click 用法错误；Ctrl+C 退出本地等待为 130 |

新增退出码须在 app/update_client.py 使用唯一命名常量，服务端 UpdateError 现有 code 映射保留；未知 error code 按明确未知处理，不假成功。

## 7. 生命周期、断线恢复及并发（P0）

### 7.1 一次提交，重复查询

```text
discovered → authenticated → checked(snapshot) → confirmed
     → send_once(operationId) → accepted OR receipt_unknown
     → observe same operationId with reconnect/backoff
     → verified terminal OR unknown / local exit
```

1. 每次用户独立确认生成 UUID4 operationId，提交前打印或记录给调用者（不含秘密）；--operation-id 保留调用者传入值，严格验证长度。保持不可变请求快照（动作/目标/revision/安装根）；成功回复也要检查返回 operationId 一致。
2. 请求未发送可明确失败；一旦尝试发写请求，即使 socket 断开或超时也只能视为不确定是否受理。按原 ID 查询，绝不重建新 ID 自动重放。若服务器明确返回拒绝（CAS/候选/风险），允许用户重新检查并再确认。
3. 轮询 status：正常 1s；断线采用 1→2→4→最大 5s 带轻微抖动，单次有限超时，总等待有用户可设置 deadline（默认 15min）；不不断扩大网络副作用。重启后的 identity handshake/reconnect 复用同根，但重新读当前 ready port 和 receipt；用户显式 URL 不跳往其他地址。
4. Ctrl+C、关闭终端、网络失连只退出等待。调度后事务由监督器继续处理或回滚，UI/CLI 随时重新打开。显式 cancel 需确认且绑定当前事务和最新 revision；cancelRequested 表示已接受取消意图（不是已终止）；switching/starting/health_check/rollback 不可取消。
5. 现有事务只保存最近 operationId。若后续另一个事务覆盖，且没有同 ID 的可信持久终态证据，就返回 unknown；**不推断旧事务成功，不新增本期幂等数据库**。进一步需求可复用已有 update history 作为监督器只读回执，但不得由客户端写历史或凭猜测回放。

### 7.2 终态表（前后端统一，不虚构状态）

成功必须满足同 operationId、pendingAction 为空、maintenance 非 active、实际运行收据目标匹配，并经认证的服务恢复可用；当前通道/版本/完整 commit、版本目录以真实收据和 status/健康凭据核对。维护中的 status 可能只是过渡，重连成功也不代表新版本正确。

| 真实事务状态 | 有关字段 | UI/CLI 结论 |
|---|---|---|
| checking/downloading/verifying/preparing/staged/waiting_idle/draining | pendingAction 非空 | 正在进行；按现有枚举映射；无已知字节数只显示阶段 |
| switching/starting/health_check/rollback | pendingAction 非空或 maintenance active | 关键切换/等待探活；禁止 cancel；暂时断连不是错误 |
| committed | 无 lastError、无 pending、目标收据匹配 | 安装/部署/切换成功 |
| rolled_back | 主动 rollback、无 lastError、目标 previous 收据匹配 | 主动回滚成功 |
| rolled_back | lastError=health_failed / interrupted 等 | 自动恢复旧版，升级失败但回滚完成 |
| idle | lastError.code=cancelled、无 pending、旧收据保留 | 取消完成 |
| idle | lastError=其他失败、无 pending | 准备失败/中断，原版未替换 |
| staged | 无 pending、lastError.code=writer_busy | 未切换，安全暂存；提示关闭其他写者后手动重试 |
| recovery_required | 无论服务是否可达 | 需人工恢复；禁止后续自动 mutation |
| unknown/mismatch | ID 已被覆盖、字段缺失、收据身份不一致、deadline | 无足够证据；禁止报成功 |

如果现有状态响应缺少证明 rollback/switch 目标所需字段，只增补非敏感字段（例如已确认 targetCommit、targetDir 或从 installedVersions 中冻结目标快照）；复用 envelope，兼容旧 Web。服务端不可达时 CLI 可显示从同根受保护事务日志读取的**仅诊断**状态（严格文件权限/尺寸/解析），但不能凭文件直接宣称运行健康；绝无直接文件写入或自发 recover。若实现这项诊断会扩大面，第一版直接给 unknown 并提示当前已支持的人工恢复路径。

### 7.3 服务端取消和排空

当前 ws 控制连接断开时 cancel handler，对 to_thread 线程不保证实际停止。对 update RPC 使用现有 LRO worker drain 思路：有副作用的已接纳 worker 拥有独立 task 引用，网络 waiter 取消不撤销 worker；在正常退出、重复 cancel、shutdown 中先停止接纳、等待 worker 到安全点，再释放 update_control.rpc_inflight 和 Hub closing 资源。不要为所有 Web 操作增加第二套 scheduler；在现有 update handler/hub 生命周期局部复用。明确区分 request outcome unknown 与后台事务取消。并发两个界面同一 revision 时只有一个 mutation 被接受，维护期只允许既有 allow_rpc 白名单。

## 8. 分阶段落地与逐 PR 门禁

| 批次 | 具体工作 | 合入门禁 |
|---|---|---|
| U5-A (P0) | supervisor 精确 update 免租约；版本能力协商/旧 bootstrap 降级；现有 handler 的线程所有权与断线收口 | 真实 launcher 测试证明 --wait 不自锁、Agent writer 仍阻断；混合版本测试、进程清退和取消注入 |
| U5-B (P0) | update_client 发现、HMAC 身份校验、现有 Cookie/Origin /ws、回环直连、协议错误映射 | fake loopback TLS/IPv4/IPv6、错端口/冒充/代理诱导/失效 token、maintenance 断连；确认无 secret 输出 |
| U5-C (P1) | Click 菜单和非交互三渠道、显式风险确认、operationId 与 wait/cancel/reconnect | CLI runner、协议一致性测试；原 status/check/install/rollback JSON 与退出码回归；完整终态表 |
| U5-D (P0 放行) | 同一真实 Web + CLI + supervisor 环境双向验证，签名测试包真实升级/回滚，兼容旧受管安装；文档更新 | 所有强制用例绿；无环境跳过计作成功，审查脱敏；只在签名正式包可用后开放用户迁移结论 |

每个 PR 可单独审阅；若 A/B 先合入，保持 CLI 新 mutation 能力未启用直至 D 验收。版本按实际交付更新，文档-only 不冒充功能或正式 Release。不调整 Core、E1、分支引擎；不加入自动更新后台计划，不新增 Web/TUI 视觉皮肤工作。

## 9. 可直接编写的测试清单

建议新增 `tests/test_update_client.py`（transport/状态）、`tests/test_cli_update_interactive.py`（Click）、`tests/test_cli_web_update_e2e.py`（真实入口），扩展现有 `tests/test_web_update.py`、`tests/test_managed_install.py`、`tests/test_update_lifecycle.py`、`tests/test_update_transaction.py`。所有 fixture 使用测试临时 HOME、fake Release/API、合成签名或隔离测试密钥；禁用实际公网下载和生产数据，真实发行的冷缓存验证另作为公开包专项。不得依赖真实个人路径、token/私钥或日志。

| ID | 场景 | 必须断言 |
|---|---|---|
| A01 | 旧 launcher + 新 CLI、旧 app + 新 bootstrap、新新组合 | 前两者只读/拒绝提交；新新组合无写者租约；维护期观察可用 |
| A02 | CLI 真实 --wait + Web 活跃空闲升级 | 不因自身 writer.lock 卡住，切换后真实版本/commit正确 |
| A03 | 普通命令仍持共享锁；参数中含 update 的非 update 命令 | 无免锁逃逸；真实其他 writer 阻挡且旧版完整 |
| A04 | 用户关闭 CLI / WS handler 取消 / shutdown | 已接纳工作线程先结算；无二次请求、无泄漏、不提前释放 inflight |
| B01 | 自定义端口和 IPv6，XDG/XSGENT_HOME，多实例 | 正确发现；多实例明确指定；错误 root 拒绝 |
| B02 | 陈旧 ready marker、伪 HMAC、错误 nonce、坏 token、外部地址/redirect | 不发送任何凭据/写请求；错误可辨识 |
| B03 | HTTP_PROXY/ALL_PROXY 指向本地捕获器，proxyUrl 合法与非法 | CLI 控制连接直连；下载代理只传无凭据数值回环；代理不见 Cookie/token |
| B04 | 维护期 503/WS 断开，重复认证/探活 | 有界恢复，未验证目标不送 auth，不放开通用写请求 |
| C01 | TTY/pipe/JSON、已有 0/10/20–24 exit code | 无非 TTY prompt，JSON 可解析、stdout 单对象，兼容原脚本 |
| C02 | 无更新/未找到 Release/preview 未签名/旧 sequence | 不提交、区分提示；签名和防降级未弱化 |
| C03 | Source 正确 SHA/已当前/候选被改/无 opt-in | 只有显式确认原候选提交；拒绝不匹配及重复部署 |
| C04 | 切换未知目录、回滚不安全、--yes 无独立风险 opt-in | 拒绝，不发未授权 mutation；目录只取服务端候选 |
| C05 | 两端同时提交同 revision；CLI 丢响应后查询 | 至多一个动作进入事务；原 ID 对账，无偷偷重试 |
| C06 | 全终态表：主动回滚、自动回滚、cancelRequested→cancelled、writer_busy、recovery_required、记录被替换 | 状态、退出码与真实目标一致；unknown 不报成功 |
| C07 | Ctrl+C / timeout / 当前任务进入 switching | 只退出等待；cancel 只作用于指定 ID，切换后拒绝取消 |
| D01 | Web 发起升级→CLI 看进度/取消；CLI 发起→Web 展示 | 同 operationId/stateRevision；不重复下载/事务；两端终态一致 |
| D02 | Stable/Preview 签名包、Source 隔离部署、主动 rollback/switch | 同一个监督器、版本目录并存；各自高水位；未签名风险声明不弱化 |
| D03 | 真实安装失败、探活失败、SIGTERM/SIGKILL 各阶段；重启及维护排空 | 原版本/旧收据与会话数据保留，未完成租约正确回收；恢复结果如实展示 |
| D04 | 已经运行任务、审批、终端、审计导出 | 不强杀；按已有维护策略排空或 staged，关闭进程后手动重试 |
| D05 | Windows/macOS/普通 editable 安装 | 不声称受管在线更新，旧手动/只读流程可用；无 fcntl 非平台 import 崩溃 |
| D06 | 用户指定 --no-systemd；旧签名 bootstrap 未迁移 | 不静默启动事务；可理解的迁移提示 |

最小本地门禁（新增测试文件存在后）：

```bash
uv run pytest -q tests/test_update_client.py tests/test_cli_update_interactive.py \
  tests/test_cli_web_update_e2e.py tests/test_web_update.py tests/test_managed_install.py \
  tests/test_update_lifecycle.py tests/test_update_transaction.py \
  tests/test_supervisor_install_proxy.py tests/test_layering.py tests/test_architecture_contracts.py
uv run ruff check .
uv run pyright
uv run python scripts/gen_web_protocol_dts.py --check
node --test tests/js/*.test.mjs
uv lock --check
```

运行整仓 CI（Linux、Windows、真实 Chromium、eval fake/dry-run、lint/types）；目标平台 E2E 必须实际运行，不能把网络、Socket、系统服务受限导致的 skip 写为通过。E1 付费评测不是本变更前提，不产生模型费用。真实 Web 更新界面验收将版本/commit、关闭与重连、取消/回滚结果截图及脱敏断言留档，不上传真实用户配置。

## 10. Definition of Done 与止损

- [ ] 真实 launcher 不再由更新客户端自己占住 writer.lock；普通数据写者隔离未退化，旧 bootstrap 安全降级。
- [ ] CLI/Web 复用同一 RPC、UpdateService、事务、签名信任根、取消仲裁和唯一 supervisor；没有第二份下载/解包/指针逻辑。
- [ ] 手动 Stable / Preview / Source、明确 opt-in、切换与回滚能力一致，无自动检查、自动部署或任意 SHA/URL。
- [ ] 断连、Ctrl+C、并发、跨重启、维护排空、取消、超时分别有可证明终态；未知状态不假成功。
- [ ] 旧子命令脚本兼容边界和 --no-systemd 迁移明确，真实终端、真实浏览器与真实安装态通过。
- [ ] README/usage/current-status/0046 索引同步；最新正式签名包与 bootstrap 迁移状态明确；未实施/未验收的项目不得写作已完成。

若真实认证、免锁或跨版本降级尚未通过，宁可只合入设计与测试/安全底座，关闭 CLI mutation，继续使用已经验证的 Web 更新入口。禁止为完成菜单而绕过基础工程约束。
