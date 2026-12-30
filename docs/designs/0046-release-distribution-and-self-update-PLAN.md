# 0046 正式发布、安装器与在线升级闭环实施 PLAN

- 状态：**设计待实施**；本文不代表已经提供 Release、自更新或自动回滚。
- 日期：2026-12-30（UTC+8）
- 源码基线：`cab43cf` / v0.25.1；以实际实施时重新同步的 master 为准。
- 目标：用户在 Linux 上安装一次后，点击 Web UI 版本号即可检查正式版本、查看变更、下载、安装、在安全时机重启和恢复连接；失败可回到上一份可用程序。
- 关系：独立于 [0042](0042-stabilization-and-evidence-closure-PLAN.md) 的运行稳定性主线，不改变 Agent Core、模型协议、工具权限和分支编排；Windows 复用现有 0029 桌面安装器，macOS 后续适配。

## 1. 现状复核与取舍

| 位置 | 当前已具备 | 尚缺 |
| --- | --- | --- |
| `scripts/package.sh` | uv build wheel，导出 uv.lock 的约束，打包 wheel、constraints.txt、install.sh | 正式发布流水线、带哈希依赖、包清单及签名证明 |
| `scripts/install.sh` | 当前用户安装，uv tool install --force --reinstall；可指定 extras；已提示 systemd 重启 | 独立版本目录、安装收据、跨进程锁、回滚及迁移 |
| `docs/usage.md` | editable/打包安装、systemd 用户服务说明、Windows 安装包说明 | managed 安装及升级入口、服务更新约束 |
| `.github/workflows/ci.yml` | master/main push 和 PR 测试；五个作业 | 固定已测试 SHA 的发布、构建验证、Release 资产 |
| `scripts/build-windows.ps1` / `packaging/windows/` | PyInstaller onedir + NSIS 当前用户安装 | 原生发布测试、签名及外部更新/回滚 |
| `web/ops/sessions.py:handle_hello` | version、gitSha、assetVersion | managed 能力、安装位置/生效版本的非敏感摘要 |
| `web/static/js/app.js`、`dialogs.js` | 页脚与设置的版本显示；重连时根据 assetVersion 更新 UI | 版本按钮、更新任务状态与错误显示 |
| `web/ops/settings.py:handle_server_restart`、`web/server.py:_restart_argv` | 提示活跃回合，调用重启；Linux 使用当前 sys.executable 原地 execv | 不能复用旧解释器来切新版，更新时须外部监督器协调 |
| `paths.py:xsgent_home()` | XSGENT_HOME 或 ~/.xsgent 作为运行数据根 | 与程序安装目录分开；维护窗口及迁移兼容检查 |

现有打包方式不是离线完整发行版：安装需要 uv、Python ≥3.12 及可获取的依赖。无需第一期改成单二进制，也无需额外托管网站、PyPI、容器镜像、长驻更新守护进程、Electron 或自制加密协议。

**唯一推荐路线**：GitHub Releases 作为正式版本源；现有打包器产出受验证的不可变包；安装器从覆盖式升级改为 managed 并存；应用端只负责操作/展示；独立更新器拥有安装事务；systemd 用户服务拥有程序生命周期。master 是开发源，Release 是产品发布源。默认不跟随 master 自动安装。

## 2. 用户体验与三个安装模式

### 2.1 发布者

1. 开发、测试、push master（此时不影响已安装用户）。
2. 确认需要发行的版本，GitHub Actions 通过后使用 Release workflow 的手动入口，指定版本及目标 SHA。只有该 SHA 通过所有规定 CI 和发行包门禁才可进入发布。
3. workflow 构建资产、验签验证、创建 draft、上传全部资产、复核后公开。Stable 来自正式 Release；Beta 后续可选，不能误推稳定客户端。
4. 所有设备无需 git checkout、git pull 或 GitHub 写权限。更新只依赖目标 Release、受信验证器及版本包。

### 2.2 使用者

Web 页脚版本与设置版本均打开同一个对话框，不改变现有工作区环境按钮的含义：

```text
xSgent v0.25.1
安装类型：受管理安装  |  更新通道：Stable
最新版本：v0.26.0（示例）
更新日志  |  包大小  |  最近检查时间
[检查更新] [下载并安装] [关闭]
```

- 查到版本时列出实际发布版本、发布时间、变更摘要、平台、包大小和兼容条件；已经最新、请求失败、无正式 Release、平台不支持、校验失败分别显示。
- 下载和准备依赖可以在任务运行时进行；真正切换必须在维护窗口。默认等待当前任务结算，不能强制打断任务、审批或工具。
- 允许用户取消等待和下载；切换阶段不可取消，必须完成提交或补偿。Web 可关闭，任务状态仍由本机更新器维护。
- 更新的是当前连接的 **Web 宿主机程序**，不是访问网页的浏览器设备，也不是 SSH 工作区机器。显示经过脱敏的宿主标识及当前程序版本，防止选错主机。
- 首期只做手动检查及可选低频自动查询（安装者默认关闭自动查询）；不提供无人确认自动安装，不做跨机器批量部署。查询不上传会话、配置、API key、文件路径或设备 ID。

### 2.3 支持边界

| 安装模式 | 检查版本 | 应用内安装 | 处理 |
| --- | --- | --- | --- |
| managed Linux（本期） | 支持 | 支持（已验证监督器和维护门禁时） | 新版本目录 + 安全切换 |
| uv tool 普通包安装 | 支持 | 迁移前禁用 | 一次性运行新安装器迁移 |
| uv tool --editable / uv run | 支持版本信息 | 禁用 | 开发者自行 git pull，不覆盖源码、dirty tree、Git 状态 |
| pip、系统包、未知安装 | 支持只读查询 | 禁用 | 显示对应手动更新说明，不接管 |
| Windows NSIS / portable | 支持 | 后续独立验收 | 已有外部安装器适配，portable 暂不自动替换 |
| macOS | 支持查询 | 待真机验证 | 后续 managed + launchd |
| 无 systemd 或监督器未验证 | 支持 | 不允许网页自动切换 | CLI 预下载/停止全部进程后显式安装；首期无需自动重启 |

不要以“看起来像安装包”作为识别。安装收据、真实运行入口、解释器/程序路径、版本及受信安装根一致且通过 ownership 校验才视为 managed。未知即只读。

## 3. 发布规范与 CI（U1）

### 3.1 版本约束

沿用仓库 SemVer 单源守卫：项目版本、`src/xsgent/__init__.py`、`uv.lock` 对应项目项、现有 README/current-status 和 Node preview 版本保持同步；新增 Release tag 必须等于 `v<package version>`（预发布实现时明确 SemVer 与 Python PEP 440 的映射）。版本比较通过规范化解析，不做字符串大小比较。官方版本不允许同号换包；失败发布可重试未公开的 draft，已公开版本出现缺陷必须迭代 patch，不覆盖或移动 tag。

### 3.2 构建与发布

新增 `.github/workflows/release.yml` 与必要的 `scripts/verify/release_manifest.py`。建议首期 workflow_dispatch + 受保护 release 环境；以后可以增加明确的 tag 触发，但不把每次 push 当正式发行。

- 首期只允许从受保护 master 触发 workflow_dispatch，选择的完整 SHA 必须等于本次 workflow 的 github.sha，checkout 后 HEAD 再核验一致；版本相同、原始 CI 的结论为 success 且 head SHA 精确匹配才继续。拒绝用 master 上的发布脚本去构建任意历史 SHA（避免证明中的 workflow SHA 与实际构建对象不一致）；历史版本专项另行设计。发布本身不执行未信任 PR/fork 的代码。
- 最小权限分作业：构建/测试只读 contents；可信签名作业按官方要求授予 OIDC 与 attestations 权限；仅最终发行作业具备 contents:write。使用 GitHub Actions 提供的临时凭据，不嵌入 PAT/SSH 私钥。外部 Action 固定经审阅的真实 commit SHA。
- Linux 复用 `scripts/package.sh`。构建阶段锁定 uv、Python 主次版本及构建依赖，`uv lock --check`；只打包构建产物和声明文件，不从 HOME、工作区、测试审计目录、.env、.git、用户配置复制内容。打包器新增所选 extras 的独立带哈希 requirements export（固定支持的 profile，不生成所有 extras 的不可控组合）；旧 constraints.txt 仅作为兼容资产，不用于 managed 安全更新。
- 首期实际允许安装的平台矩阵：Linux x86_64 / aarch64 逐个验证，推荐 CPython 3.12（后续 3.13/3.14 单独加入）、glibc 主流发行版。Python wheel 可以是跨平台通用 wheel，但依赖及解释器并非必然跨平台可用。只在实际完成干净环境安装/冒烟/升级回滚的组合标记 supported；未测 ARM、musl、旧 glibc 不宣传支持。
- 先在全新 HOME、空工作区中安装实际待发布压缩包，校验 --version、--help、import、静态资源、Web hello、无密钥启动、可选组件与测试依赖；绝不调用真实付费模型。执行从 N-1 的迁移及更新/回滚测试。Windows 后续复用原生 runner 的 build-windows.ps1，经 NSIS 安装和启动验证后方可加入正式清单。
- 生成 release-manifest.json、SHA256SUMS、资产证明（GitHub artifact attestations）；签名绑定原始 manifest bytes、每个资产 digest、仓库身份、受信 workflow 与目标 commit。workflow_dispatch 的 provenance ref 是 master，不要求其伪装成未来 tag；正式 tag 与 commit 的对应由已签名 manifest 和最终 Release 共同验证。生成 SBOM 后续可选。用独立验证步骤检查同一份资产再发布。
- draft 上传所有文件（优先启用 GitHub release immutability；此项由仓库所有者配置）。核实文件数量、大小和摘要，再公开；发布中途失败保留 draft、不向客户端展示“最新”。客户端也必须拒绝资产缺失/证明缺失的半成品。
- 发布后复查 GitHub API 与资产可读取性，记录 tag、SHA、CI URL、构建平台、manifest SHA-256、合成升级验收结果，不能用代码提交成功代替发行成功。

### 3.3 资产命名与清单

保留现有 `xsgent-<version>.tar.gz` 名称，新增 schema_version=1 清单；示例如下，所有数字、哈希和版本均为说明占位，不能作为真实发布数据：

```json
{
  "schema_version": 1,
  "repository": "MGter/xStreamGent",
  "version": "0.26.0",
  "tag": "v0.26.0",
  "commit": "<40-hex SHA>",
  "channel": "stable",
  "release_sequence": 1,
  "published_at": "<UTC RFC3339>",
  "minimum_updater_protocol": 1,
  "data_compatibility": {
    "reads_min": 1,
    "writes": 1,
    "rollback_compatible_to": ["0.25.1"]
  },
  "assets": [
    {
      "kind": "linux-wheel-bundle",
      "name": "xsgent-0.26.0.tar.gz",
      "size_bytes": 1,
      "sha256": "<64-hex SHA256>",
      "supported": [{"os": "linux", "arch": "x86_64", "python": "3.12", "libc": "glibc"}],
      "profiles": ["base", "cpp-langs", "web-cpp-langs"]
    }
  ]
}
```

schema 严格校验字段、有效版本、SHA、大小、唯一资产名、平台与发布序号，未支持的 schema/minimum_updater_protocol fail closed。数据 schema 数值以实施前真实盘点为准，并非当前已有统一 schema。发布者按实际测试填写兼容范围，不能简单声称所有旧版本兼容。Release notes 仅作展示，不能成为执行指令或信任依据。

## 4. 安装器与稳定启动入口（U2）

### 4.1 目录和状态所有权

Linux 按 XDG（未设置则 ~/.local/share）管理程序，运行数据始终由 xsgent_home() 定位：

```text
$XDG_DATA_HOME/xsgent/                # 默认 ~/.local/share/xsgent
  bootstrap/                         # 固定启动器、独立更新器/验证器信任入口
    launcher
    updater
  versions/
    0.25.1-<sha12>/                   # 已验证旧版
      .venv/
      install-receipt.json
    0.26.0-<sha12>/                   # 候选/新版
      .venv/
      install-receipt.json
  current -> versions/0.25.1-<sha12>/
  previous -> versions/...
  update/
    lock
    transaction.json                 # 事务唯一事实源，包含恢复所需状态
    downloads/                       # 私有临时下载
    history.jsonl                    # 有界、无凭据全文
~/.local/bin/xsgent                   # 指向稳定 launcher
$XSGENT_HOME/                        # 默认 ~/.xsgent：不放到 versions 里
  config.toml
  sessions/ ...                      # 现有路径与资源原样保留
```

- `launcher` 是稳定的 OS/用户安装入口，只从经过校验的 current 指针执行绝对路径下的 `.venv/bin/python -m xsgent`，保留 argv/cwd/正常环境。不得搜索可由工作区影响的 Python，也不得把用户输入拼接成 shell。
- 更新器独立于 current 环境：首期优先小型固定 bootstrap（系统可信 Python >=3.12 的独立环境或经过验证的解释器，绝对路径固定；不复用 current/.venv），没有模型调用、插件、Agent registry 或业务 import，不能自身被正在替换的应用卸载。bootstrap 自更新须后续单独版本化、验证和回滚。旧版本无法识别协议时提示手动升级 bootstrap，不降级验证。
- 收据记录 schema、版本、commit、manifest digest、包摘要、平台、安装 profile/extra、解释器路径、程序入口、安装时间、数据根与监督方式；不可向网页泄露私有路径。禁止将 worktree、Git 中间态、远端工作区当安装目录使用。
- 共享锁只保护一次安装事务；`transaction.json` 持有 intent、old/new target、phase、进度、错误码、journal revision；写入临时文件 fsync + 原子替换 + 父目录 fsync。current/previous 指针同文件系统原子替换，journal 与指针不是单次文件系统事务，启动恢复必须按 journal intent 和实际指针校验、补偿。

### 4.2 安装过程（不使用原地 uv tool 重装）

1. 获取当前用户更新排他文件锁，校验根目录 ownership、权限及路径不跨越外部 symlink；必要磁盘空间；拒绝 root 及非空未知版本目录。
2. 在最终的唯一版本路径建立候选 venv（Python venv 的 shebang/路径通常不可移动，不将已经安装好的 venv 从临时目录整体 rename 到其他路径）。未写好 verified receipt 的目录永远不允许被 current 指向。
3. 使用可信的 uv 绝对路径 `uv venv --python 3.12 <candidate>/.venv`，将 release 携带的精确 profile requirements 以 `uv pip sync --python <candidate>/.venv/bin/python --require-hashes --only-binary :all: <requirements>` 同步依赖。由签名 manifest 绑定的 wheel 单独校验后 `uv pip install --python ... --no-deps <wheel>`；`uv pip check --python ...` 检查依赖完整。实际命令参数须在锁定版本 uv 上通过安装 CI；缺 platform wheel 或哈希时退出，不回退到 sdist/任意构建命令。
4. 只允许已发布 profile，保留旧 extras（若旧组合不在清单，明确阻塞或让用户在 CLI 选择；不默默删组件）。安装环境中禁止继承 API keys、代理凭据、PIP/UV 自定义 index、PYTHONPATH、工作区 CWD；使用固定允许的索引或经过本机管理员显式固定且完整验证的镜像。依赖来源不可由模型、网页或 release notes 改写。系统无可信解释器时提示手动安装，不隐式下载未验证的解释器。
5. 在隔离的临时 XSGENT_HOME 和无密钥环境下跑轻量 preflight（version 与 manifest 完全匹配、import、check、静态资源和 Web 本地无模型健康检查）。验证通过才原子写完整收据，准备切换，不触碰 current、原环境或实际数据。

### 4.3 从现有安装迁移：首次一次性显式操作

保留 `scripts/install.sh` 的用户入口和 `scripts/package.sh --install`，新增 managed 安装模式；dev/editable 继续保持，不强行迁移。新安装默认 managed，legacy 模式可显式选择用于过渡；迁移已有 uv tool 安装时：

- `xsgent install-info`（计划命令）识别真实启动链接、uv tool 环境、已装版本、extras、服务参数、实际 XSGENT_HOME；不从路径猜测。
- 新安装器并行安装到 managed root，保留原 uv tool 环境及现有 service 文件不动，先验证候选。让用户确认迁移并停止该安装关联的所有 CLI/TUI/Web/desktop/后台任务；未知写者禁止继续。
- 将原 ~/.local/bin/xsgent 的 link/入口和原 service 内容备份（只备份必要程序配置，私有权限）。安装稳定 launcher，原 unit 若使用 ~/.local/bin/xsgent 已可复用；若 ExecStart 指向旧 venv，明确改为 launcher，完整保留 --host/--port/--cwd/TLS/XSGENT_HOME、用户、环境及其他参数。无法可靠解析的自定义 unit 不自动修改，给出人工迁移指引。
- 首次启动后验证身份；成功保留原环境作为迁移回退，提示不要继续用 uv tool install 覆盖 managed launcher。失败恢复旧 link 和 unit，恢复服务；不无条件 uv tool uninstall（可能删除新入口或旧回退）。
- `xsgent update status`、`xsgent update check`、`xsgent update install`、`xsgent update rollback` 为计划 CLI；与 Web 同一更新服务。卸载默认仅移除本机 managed 程序、入口及相关 unit，明确确认后才做，永不默认删除 XSGENT_HOME。

## 5. 更新信任、网络与包安全（U1/U2 P0）

更新器不是模型工具；不得使用 run_command、任意脚本执行 RPC 或 LLM 来构造/选择 URL、命令、版本及路径。上游可信身份默认固定为 GitHub 官方仓库 MGter/xStreamGent 的不可变 repository ID（实施时从可信仓库查询并固定），预置可信 release workflow 标识及信任材料；禁止把仓库选择、mirror、任意 URL 做成 Web 设置项。

1. 查询 `https://api.github.com/repos/MGter/xStreamGent/releases/latest`，公开仓库优先匿名 HTTPS，ETag/If-None-Match 缓存 15 分钟，手动检查限频 30 秒；429/403 限流按 Retry-After / reset 时间退避，错误不当作无更新。上游不可达不影响日常使用。默认固定发布源，企业镜像另案。
2. 只接受目标仓库正式非 draft、非 prerelease Release 的 manifest。交叉核验 tag、版本、release ID、commit（解析实际 tag 目标，不把 target_commitish 文本当作 SHA）、asset ID、name、digest、size。比较 SemVer 和持久化最高已验证发行序号；普通自动升级不降级。显式回滚仅允许已验证本地旧版本，不放开任意远端低版本。
3. 首期采用 GitHub 官方 artifact attestation 做来源验证，**不仅比较 SHA256SUMS**。固定/审计的 bootstrap 验证器使用受信 gh CLI 或官方验证实现，验证 manifest 及资产完整签名、受信 workflow、仓库 ID、commit/ref 及证明签名链。可使用 `gh attestation verify <local-file> -R MGter/xStreamGent --signer-workflow MGter/xStreamGent/.github/workflows/release.yml` 作为实现起点；需读取结构化验证结果，核验预期主体、SHA 与签名声明，不只判断 exit code；固定实际 verifier 版本。正式上线前验证无用户 GitHub 账号场景（公开仓库 REST/离线 bundle 验证，必要时随包附官方可信根和证明，根更新须受信；若验证器真实匿名行为未通过，禁用远程自动安装，保留手工受验证安装）。不得默认为“有 HTTPS/哈希就可信”，不得在故障时跳过验证。
4. 下载必须从可信 release asset 来源开始，仅允许 HTTPS 和已审计的 GitHub asset CDN 跳转；每步校验 host/port/地址不落入本地/内网/metadata，限制重定向次数，不转发认证头至跨主机；禁止 file/http、任意用户 URL。使用流式写私有 .part 文件，限制响应及实际流量（首期 Linux 包 256 MiB；按发布实际体积评审调整）、超时、磁盘空间；校验准确大小、digest 后完成原子改名。未知大小进度不显示假百分比。
5. 解压独立私有目录；限制成员数、总解压字节（首期 2 GiB）、成员长度及深度；拒绝绝对路径、..、设备/FIFO、符号/硬链接、重复/大小写碰撞目标、setuid/setgid 等，禁止覆盖外部文件；只允许白名单 wheel/requirements/manifest/安装说明等。不可直接 tar.extractall 到真实 HOME，也不执行包内 install.sh 作为更新机制，更新器使用固定参数安装工具链。
6. 文件权限根与日志私有，完整性校验针对实际将使用的文件；本机同 UID 恶意进程仍能修改通常属于该用户的所有文件，managed 更新不是新的操作系统安全隔离边界。严禁声称抵挡已拥有同 UID 任意代码执行的攻击者。更新能力只能对安装所有者启用，必要时由本机管理员禁用，运行于受信宿主。签名防止下载通道污染，不防止已被攻陷的发布权限；应保护 GitHub 账号、release workflow、tag 和审阅权限。

## 6. 事务、维护窗口和崩溃恢复（U2/U3）

### 6.1 更新器状态机

```text
idle -> checking -> available
     -> downloading -> verifying -> preparing -> staged
     -> waiting_idle -> draining -> switching -> starting -> health_check
     -> committed
                  \-> rollback -> rolled_back
                  \-> recovery_required
```

任何切换前失败返回旧运行版本，删除或保留受控诊断候选；用户取消仅适用于 switching 前且撤销 drain。更新器持续记录单调 stateRevision，operationId 保证重复提交幂等，所有状态按安装 root 共享。禁止并行更新/回滚/迁移和版本清理。阶段转换重试要可重入，不能用时间超限或 PID 不存在的猜测强抢锁；使用 OS 排他锁并记录持有者、交易 ID，恢复时区分原实际运行/未知写者。

### 6.2 真正的全局空闲，而不是页面 running=0

Web 当前 `hub.views` 只能统计自己持有的活跃会话，不代表 CLI/TUI、调度、远端分支、终端进程、文件写者通通结束。U3 必须证明这一点：

- 在应用层入口新增安装生命周期 gate，不进入 agent/kernel。受管理启动器为 CLI/TUI/Web/Desktop 及其必须等待的后台工作保留共享运行 lease；所有会写持久数据的入口受同一套锁/维护信号约束。Linux 首期可采用独立安装全局锁：正常运行持共享 lease，维护标记阻止新启动/新任务，更新器等待现有 lease 释放后获取排他 lease。锁的继承、取消、崩溃与派生子进程必须测试；其他 unmanaged 写同一 XSGENT_HOME 的进程必须被明确拒绝或认定无法证明独占。
- Web 进入 drain：暂停接受新 turn、resume、定时器发起和写入型 RPC，当前 turn/branch/recovery/session persistence 完整结算；待审批/提问/PTY/外部后台任务应提示并等待用户正常结束，不能悄悄退出。浏览器未保存文件、设置和待输入草稿先提示、保全或明确放弃，不能用其他标签页的旧快照判断全局安全。
- 使用维护标记和原子 admission gate 消除“检查空闲后下一刻有新任务”的竞态；Web drain ACK 后由监督器停止它并释放共享 lease。其余活跃命令提示用户正常退出；超时不 kill、不切换，恢复旧版运行并公开 blocked 原因。
- 维护期间跨进程写者未知、分支活跃度不完整、恢复未结算、数据兼容不可确认均阻断。可以退回只下载和提示手动停机，不假装零损失。

### 6.3 Linux 服务托管与切换

已有 xsgent-web.service 经稳定 launcher 启动。不要使用 `server.restart` 的旧 `sys.executable` 重启新版，也不要让 updater 作为同一 Web unit 的普通子进程，在重启时一起被 cgroup 杀掉。用一次性独立 systemd 用户 unit（固定受信 updater 路径和参数，由安装器建立，不允许 Web 提交任意 systemd 指令）或外部 CLI 进程执行更新；首期 systemd --user 名称固定，非标准 unit 需安装器明确登记。

顺序：candidate preflight -> 维护标记 -> drain -> stop Web -> 全部 lease 消失且持有排他权 -> 持久化 switch intent -> 原子切 current -> 启动新 Web（监督器限定的健康模式，保持维护标记禁止新任务及真实数据写入；bootstrap 启动方式必须能在维护状态下明确只放行候选健康进程，而不放行普通 CLI/TUI）-> 探测 -> 提交/回滚 -> 解锁并解除维护。原命令行参数与网络绑定不变，不打开新浏览器。手动模式只允许在已停止全部进程、持排他权的场景切换，用户自行启动；不承诺网页自动重启。

健康检查不能只依据 systemctl 返回成功。以原服务监听位置的本机受认证或专用一次性私有健康端点确认：
- 实际进程属于预期 UID/unit，运行版本、完整 commit/receipt id、事务 nonce 均匹配；
- 正确加载实际静态资源和用户配置读取，不运行模型、不读取或输出真实会话正文；真实数据写权限仍保持禁用；
- 预设连续 3 次间隔 2 秒通过，60 秒总预算（可据 native 测量调整）；
- health 失败则停候选、原子恢复 old pointer、启动并检查旧版。旧版也不可用时停止自动重试，标记 recovery_required，保留所有版本与最小诊断信息，用户手动恢复。

独立监督进程按持久 journal 将结果保留到 reconnect 后，Web 旧连接断开不能意味成功。维护服务与旧版启动器均需支持查询/恢复事务；机器掉电重启时 bootstrap/update recovery 在普通服务启动之前进入；无法读取可信 journal 时 fail closed，而非启动不明版本。

### 6.4 数据迁移与回滚边界

- **程序回滚不等于数据回滚**。首期只发行经 N-1/N 双向数据兼容验证的更新，不就地破坏数据 schema。实际数据目录、模型账号、用户资源、会话/附件、工作区全部原址保留。
- 新版本健康模式尽量只读实际配置与 schema metadata，用临时 XSGENT_HOME 测写；对任何会在初始化写真实数据的路径做审计并禁止未提交阶段写入。协议/数据格式不兼容的发行版必须标出，P0 禁止自动切换；未来专项引入带一致性检查的迁移/备份方案，不在本期靠复制整个 ~/.xsgent 假装可回滚。
- 后续若需不可逆迁移，维护窗口内先确认用户与计划，独占后按文件级事务备份并验证可恢复，失败不自动覆盖用户更新之后的新数据；保留手工恢复入口，不允许自动降级跨过 incompatible schema。
- 版本清理只在提交稳定后进行，默认保留当前+上一可用版本（可额外保留 1 个），不删 current/previous/journal 引用、不删活跃 lease、未知状态不清理。下载缓存/失败候选按大小和保留期限限额；绝不清理用户会话。卸载和显式回滚同一事务锁。

## 7. Web/CLI 协议与 UI（U4）

新增独立应用服务适配（例如 `src/xsgent/app/update.py`），负责 payload 校验、维护握手、更新器 IPC，不拥有更新器状态；Web `ops/update.py` 注册 typed RPC，`web/protocol.py` 声明 schema + `scripts/gen_web_protocol_dts.py` 同步；CLI 复用同一服务。新 UI 放 `static/js/update_dialog.js` + `update_state.js`，沿用原生 ES Module 与现有 CSS 变量。Node preview 不获得真实安装能力，只呈现 unavailable/mock 明示状态。

| RPC（建议） | 请求 | 响应/语义 |
| --- | --- | --- |
| update.check | {} | currentInstalled / currentRunning / latestVersion / channel / candidateId / publishedAt / assetSize / blockedReason / checkedAt |
| update.install | candidateId, expectedRevision, operationId, confirmationNonce | accepted / operationId / stateRevision；candidateId 绑定受验证清单快照和平台，nonce 短效一次性 |
| update.status | operationId? | phase, receivedBytes/totalBytes?, stateRevision, activeVersion, candidateVersion, retryable, errorCode |
| update.cancel | operationId, expectedRevision | 仅切换前有效，幂等；切换后明确 too_late |
| update.rollback | candidateId（本地已验证目标）, expectedRevision, operationId, confirmationNonce | 显式确认、兼容性和维护门禁同安装 |

- 已认证同源 WebSocket/RPC 才允许访问（复用现有 auth 与 anti-origin 检查）；本机安装 policy 必须显式开启更新控制能力，远端 Web 访问不能仅凭登录态推定安装者授权。首期推荐 CLI 启用设备更新控制并生成短效本地确认机制，或由安装者初始化时明示允许现有 Web 管理主体操作；默认远端未授权/updater 不可用为只读，不新造多用户角色系统，更不对 Agent 工具暴露。更新操作的授权必须由用户交互确认，普通聊天内容、tool call、release notes 无权调用。
- candidate snapshot 绑定 version、tag、artifact digest、release ID/issuer、当前 running/install revision、过期时间（建议 10 分钟）和确认范围；二次查验后不相同则重新展示并确认。重复 operationId 返回同一事务，冲突则拒绝；跨标签页共用真实状态，不接受浏览器直接传下载 URL、命令、路径、任意 unit 名称或 token。
- `update_state.js` 仅通过 operationId 和单调 stateRevision 归约进度，忽略旧请求/重连迟到消息。下载、验签、准备、等待空闲、切换、重连、回滚、恢复需人工分开显示；不将网络断开显示为“安装成功”。
- 复用现有 api reconnect 和 `hello.assetVersion` 变化刷新机制；重连后必须读取 update.status，且 hello 版本/commit/receipt 同新事务终态匹配才显示成功。版本变化时保留设置/文件草稿的现有保护，不无条件 reload。
- CLI 退出码建议：0 正常，10 有更新（check 专用），20 blocked/不支持，21 网络，22 验证失败，23 回滚完成但更新失败，24 恢复需人工；正式实现时形成帮助/协议测试，未知状态不显示为成功。

## 8. Windows/macOS 扩展（U5/U6，首期不宣称支持）

统一 manifest、版本规则、候选与安全门禁，平台只差安装和监督器。不要为了跨平台提前引入大规模插件系统。

| 平台 | 复用 | 新增 |
| --- | --- | --- |
| Windows | build-windows.ps1、PyInstaller onedir、xsgent.nsi、desktop/service.py 与 tray | 原生 runner 产出正式 exe/zip；Authenticode 发布签名与信任测试（签名证书未配置之前不得自动升级）；独立 updater 等待全部进程正常退出，明确 UAC/同 UID 安装范围；Windows 锁文件和 junction/原子切换需专项验证。现有 NSIS 覆盖式安装不等同可回滚，先保留手动升级，改造两版本并存后才宣称自动回滚。 |
| macOS | wheel/uv、managed 安装协议 | launchd 用户 agent、arm64/x86_64 原生测试、签名/隔离属性及必要 notarization；依赖真实平台门禁，当前实验性沙箱能力不因发布而升级。 |
| 容器、企业系统包 | 相关工具自己的分发方式 | 应用内检查可选，更新由管理员/镜像部署控制，不在运行容器内替换。 |

## 9. 具体实施 PR 与交付边界

| PR | 优先级 / 目标 | 改动面 | 合入门禁 |
| --- | --- | --- | --- |
| U1a | P0 发布包可重复生成 | scripts/package.sh、manifest 生成/验证、profile requirements、测试 | 干净 HOME install smoke、无 secrets、真实 SHA/version 一致 |
| U1b | P0 正式发行通道 | release.yml、官方签名证明、draft 流程、发布操作手册 | 先 dry-run/不可发布测试；验证错误不发 Release；仓库所有者确认首个正式标签 |
| U2a | P0 Linux managed 安装/迁移 | scripts/install.sh、packaging/bootstrap/launcher/updater、收据与目录 | 新装、legacy 迁移、editable 拒绝、extras 保留、失败不覆盖 |
| U2b | P0 可信更新与事务 | 独立 updater 的 metadata、下载验证、锁、日志、恢复 | 篡改/并发/断电测试、签名验证、路径逃逸、指针回滚 |
| U3 | P0 进程生命周期 | systemd 安装模板、app 生命周期 gate、CLI 启动/后台 lease、Web drain | 真实 Linux 原生 systemd 场景，活动任务或未知写者阻塞，健康失败自动回滚 |
| U4 | P1 Web 一键和 CLI | app/update、web ops/protocol、update_dialog/state、CLI 入口、文档 | typed 协议/生成声明、JS unit、真实 Chromium login/check/confirm/update/reconnect/rollback |
| U5 | P2 Windows | PyInstaller/NSIS/desktop adapter | Windows 真机签名、进程退出、文件锁、多版本与恢复 |
| U6 | P2 macOS | managed+launchd adapter | 真机 arm64/x86_64（按实测支持），签名及回滚 |

U1 可独立先上线供手动下载；U2 可先通过 CLI 在全部进程停止时验证；U3 通过前 Web 只能查询/预下载，不提供自动更新按钮。U4 完成即满足本期用户目标。并行保持 0042/E1 与其他既有路线，不以新增更新系统为理由暂停证据治理。

## 10. 测试清单与验收证据

具体新增测试文件建议 `tests/test_release_manifest.py`、`tests/test_managed_install.py`、`tests/test_update_transaction.py`、`tests/test_update_lifecycle.py`、`tests/test_web_update.py`、`tests/js/update_state.test.mjs`、`tests/test_web_update_e2e.py`；独立 updater 测试可以直接加载 bootstrap 模块，避免引入 Core 依赖。测试服务全部用合成 release 元数据、假包/Test signing key 或本地 fake server，验签不能以 mock 代替正式发行证明实测。

| 编号 | 场景 | 必须断言 |
| --- | --- | --- |
| R01 | 版本正常、最新、v0.9/v0.10、预发布、未知 schema | 正确比较；stable 不收 beta；未知 fail closed |
| R02 | 相同版本不同 SHA、旧序号、缺资产/错 repo/错 tag | 拒绝，不触碰旧版 |
| R03 | API 304、403/429、offline、超时 | 缓存与退避正确；错误不写“已最新” |
| R04 | 哈希篡改、签名缺失、错工作流/仓库身份、重定向内网 | 任一失败即停止；不运行包内代码、无凭据外发 |
| R05 | 截断下载、磁盘满、超额、压缩炸弹、绝对/../symlink/hardlink | 不写安装根以外，不误识别完整资产 |
| R06 | fresh install、两个非 root HOME、用户自定义 XSGENT_HOME、extras | 同版本、独立环境、数据路径和 profile 保留 |
| R07 | 已装 uv tool、editable、手改 unit、未知 package manager | 一次性迁移或只读；旧 link/服务可恢复；不覆盖开发树 |
| R08 | 双标签/双 CLI 同时安装、重复 operationId、旧 Revision | 仅一个事务；重复幂等，其余冲突 |
| R09 | 旧进程执行中、新回合抢占空闲、活跃分支/调度/审批、未知写者 | 不切换、不强杀；安全准入控制可证明 |
| R10 | download/preflight/pointer switch/health 阶段 kill/断电注入 | 每个状态起点恢复后的 current 只能指向完整 old 或 new；未知状态要求人工恢复 |
| R11 | 新版 health 错版本、错误 nonce、监听未启动；旧版恢复正常/失败 | 背景监督器不被 Web cgroup 杀；一次回滚或 recovery_required |
| R12 | 客户端未保存设置/文件、重连迟到回包、浏览器关页 | 草稿不丢；成功基于运行身份和持久终态；进度不可伪造 |
| R13 | 数据格式 N-1/N 双向读写、不可逆升级 | 兼容样本完整；不兼容的清单阻断一键升级 |
| R14 | 清理旧版本、卸载、取消 | 保留活跃/previous；不删 XSGENT_HOME；取消无需恢复数据 |
| R15 | 实际可信正式构建证明、干净 Linux 系统下载安装 | 普通用户无 GitHub 写权限可验证；缺 verifier/凭据的情形按设计阻断 |
| R16 | 其他进程通过 CLI/TUI/SSH/脚本持有 lease，进程崩溃后状态 | 不因 PID 复用或未知写者误判安全 |
| R17 | 旧版 supervisor、bootstrap 协议过低或重复 recovery | 明确人工引导；不会自动降级信任或死循环 |
| R18 | 私有配置/凭据/Audit 原文 | 包、日志、RPC 与 GitHub 请求不泄露；只记录版本、阶段、耗时、脱敏错误码 |

附加交付测试：既有全量 CI 通过；改 app/web 跑 test_layering.py、test_architecture_contracts.py、ruff、pyright、protocol.d.ts --check、node --test、真实 Playwright。必须至少做一次 Linux **真实 systemd 用户服务** 更新演练（实际 release-like 待交付包和两版本、同一 XSGENT_HOME、运行任务阻断、健康失败回滚、跨页重连），普通容器无 user bus 的 skip 不计作通过。Windows/macOS 各自验收后才能改能力表。

性能只报告实测：查询 P50/P95、包体积、下载字节/耗时、安装/等待/重启/回滚耗时，更新与普通模型调用隔离；不新增永久 LLM 遥测、模型调用或远端上报。目标是任务不中断与可恢复，而不是追求零秒切换。发布记录必须区分模拟测试与真实官方 Release/原生平台验收。

## 11. 发布操作手册（实现后的目标流程）

作者日常仅修改源码、迭代版本、push master。需要发布时确认测试、选择 UI workflow_dispatch 指定版本和 full SHA；查看 draft 资产、签名验证和升级测试；首次正式发布须由作者确认，CI 可采用受保护 environment。以后同一可信流程可自动公开经授权的版本。示例 release tag v0.26.0 不代表已确定下一版版本号。

用户首次安装从正式 GitHub Releases 下载对应资产并按可信 bootstrap 安装说明验证（首次信任建立不能用未验证的 curl|bash；官网/仓库管理员可信渠道发布 verifier 信任材料）。现有设备运行一次迁移入口。后续只需点版本号 → 检查 → 查看变更 → 下载并安装 → 等待安全重启 → 验证新版本；失败时界面显示已回到哪一版，以及明确错误。CLI 可以在 Web 异常时用稳定 launcher/updater 状态查询；若恢复后旧版 UI 不理解新协议，查看本地 updater 的 status 和手工启动提示，不能谎报成功。

## 12. 文档同步与非目标

- 实施 PR 按真实完成状态更新 README、docs/usage.md、docs/current-status.md，记录安装类型与平台对照、升级/回滚前提及测试证据；设计稿仅列计划，不提前宣布功能。
- 维护并行备份/版本的成本可量化；不强制引入 PyPI、自动后台升级、差分下载、增量补丁、镜像服务、集中设备管理、Telemetry 服务。仅在真实发布安装数据证明必要后另案。
- 公开 GitHub 仓库与拥有再分发许可证不是一回事；面向更广社区发放之前由作者确认 LICENSE 及第三方依赖分发合规，不替作者决定许可。
- 固定更新发布、验证与执行权限不归模型控制。新增分发层不得侵入 Core 或扩张工作区沙箱权限。

## 13. 官方资料

- [GitHub Releases](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)、[Releases REST API](https://docs.github.com/en/rest/releases/releases#get-the-latest-release)、[Release assets API](https://docs.github.com/en/rest/releases/assets)
- [GitHub artifact attestations](https://docs.github.com/en/actions/concepts/security/artifact-attestations)、[建立构建来源证明](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations)、[离线证明验证](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/verify-attestations-offline)
- [不可变正式版本](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases)、[启用不可变 Release](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/establish-provenance-and-integrity/prevent-release-changes)
- [uv lock 导出](https://docs.astral.sh/uv/concepts/projects/export/)、[依赖锁定与哈希](https://docs.astral.sh/uv/pip/compile/)、[uv CLI](https://docs.astral.sh/uv/reference/cli/)
- [systemctl](https://www.freedesktop.org/software/systemd/man/latest/systemctl)、[systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)
