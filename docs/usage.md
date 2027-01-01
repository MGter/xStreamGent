# xStreamGent 使用手册

本文是当前 CLI/TUI/Web/Desktop 的进阶操作参考。项目定位与快速开始见 [README](../README.md)，已实施能力、平台安全边界与验证基准见[当前状态](current-status.md)。
早期独立 HTTP/SSE 练习服务已退役，正式 Web 入口为 `xsgent web`。实际命令与当前版本能力以 `xsgent --help`、
子命令帮助及交互 `/help` 为准。

## 安装与分发

### 当前用户开发安装

在仓库根目录执行以下命令。需要 uv 和 Python 3.12 或更高版本，uv 可按需下载解释器。

```bash
uv tool install --editable .
uv tool list
(cd /tmp && xsgent --help)
```

uv 为当前用户创建独立工具环境，和仓库的 `.venv` 分开。用 `uv tool dir` 查看环境根目录，
用 `uv tool dir --bin` 查看命令目录（Linux 默认 `~/.local/bin`）。若命令目录未加入
`PATH`，执行 `uv tool update-shell` 后重新打开终端。

在其他项目目录运行 `xsgent` 时，工作目录保持不变，Python 从本仓库的 `src` 加载代码。
修改 Python 源码后重启命令即可生效。修改依赖、命令入口或移动仓库后，在仓库根目录执行
`uv tool install --reinstall --editable .`。删除仓库前用 `uv tool uninstall xsgent` 卸载。

### 打包安装

```bash
scripts/package.sh              # 生成 dist/xsgent-<版本>.tar.gz
scripts/package.sh --install    # 打包并装到本机
```

把压缩包拷到其他机器，解压后运行 `./install.sh`（需要 uv，并能访问 PyPI 下载依赖；依赖版本与 `uv.lock` 一致）。
可选组件写在后面，例如 `./install.sh cpp,langs`。重复运行即升级，`~/.xsgent` 里的配置和会话不受影响。

打包安装的是代码快照，会替换上面的 `--editable` 安装：之后改源码要重新打包才生效，想换回来再执行一次
`uv tool install --force --editable .`。

### Linux Web 一键更新（0046）

安装器提供兼容安装（`--legacy`）和受管安装（`--managed`）。只有**通过受管启动器启动的 Linux Web**、本机已安装受信正式签名公钥且发布清单明确兼容当前版本时，才开放一键升级。无正式 Release、没有公钥、非托管运行或不兼容发行版时，仍只支持查询/手工更新。

首次受管安装：从正式 Release 下载对应 Linux 压缩包，解压后运行 `./install.sh --managed web,cpp,langs`；也可从对应已发布 tag 构建：

```bash
scripts/package.sh --managed web,cpp,langs
xsgent web --host 127.0.0.1 --no-open
```

已有 uv tool 安装：先等所有任务/命令和终端结束，退出其他 CLI/TUI/Web 实例；如果使用 systemd，先 `systemctl --user stop xsgent-web`。然后显式迁移：

```bash
scripts/package.sh --managed --migrate web,cpp,langs
# 之前配置了 systemd 用户服务，且 ExecStart 指向 ~/.local/bin/xsgent：
systemctl --user start xsgent-web
```

迁移保留旧环境、原入口的符号链接记录以及用户数据，不自动卸载原 uv tool。自定义 systemd ExecStart 指向旧 venv 时需一次性改为稳定 launcher；不自动编辑服务文件。不确定是否还有旧版写者时停止迁移。
如需从可信内网/HTTPS 上的已认证远端浏览器发起升级，安装时额外显式传入 `--allow-remote-update`（默认仅本机回环可以更新；远端仍可查询）。不要把管理界面暴露在不可信网络。

Web 底部或设置中的版本号 → 检查更新 → 安装更新。受管 launcher 的父进程独立于 Web 子进程，进行有签名的发布清单和包摘要校验，准备独立候选环境，等待任务/终端退出、其他受管 CLI 写者释放后切换，重新启动相同监听参数的 Web；新版本探活失败则恢复上一完整程序。旧版和新版必须声明数据向后兼容。更新过程中不切换模型、不向发布源上传会话或凭据，数据根维持原址。
本阶段以真实本地双版本安装包、合成签名密钥和测试下载源进行端到端验证；生产公钥已注册，正式安装包以 [GitHub Releases](https://github.com/MGter/xStreamGent/releases/latest) 的已签名资产为准。支持宿主机已有 HTTPS 代理（只访问受信发布域名）；首次客户环境验收须独立完成。已有 v0.26.x managed 骨架需一次性升级 bootstrap，不可覆盖旧目录。Windows/macOS 仍手动升级。

v0.28.3 起，可信更新器依赖准备允许从监督器启动环境取得无账号密码的 HTTP_PROXY/HTTPS_PROXY（明确数值回环 IP 和端口，例如 http://127.0.0.1:8080 或 http://[::1]:8080）。小写变量优先；不继承远端代理、带认证代理、ALL_PROXY/NO_PROXY、索引、TLS 证书路径覆盖及模型凭据。有效回环代理存在时，固定使用操作系统已信任的 CA，不关闭 TLS 验证；没有有效代理则保持原 TLS 默认。此能力与 Agent sandbox 网络模式完全独立。已有受管安装的固定 bootstrap 不会通过 wheel 升级自动替换，须在含修复的正式签名版本（v0.28.3、v0.29.0 或 v0.30.0）发布后按 [0046 维护说明](designs/0046-release-distribution-and-self-update-PLAN.md#15-v0283-受管安装代理修订) 停止服务并验签刷新 supervisor。

### Windows 桌面端（exe 安装包）

在 Windows 上构建（建议使用 PowerShell 7；只有系统自带的 5.1 也能构建，脚本开头会提示升级）：

```powershell
pwsh -NoProfile -File scripts\build-windows.ps1
pwsh -NoProfile -File scripts\build-windows.ps1 -SkipInstaller   # 只生成免安装目录版
```

产物在 `dist\windows\`：`xSgent\xSgent.exe`（免安装目录版）与 `xSgent-Setup-<版本>.exe`。
安装包按当前用户装到 `%LOCALAPPDATA%\Programs\xSgent`，无需管理员，可选创建桌面快捷方式和
开机自启（`--minimized`，新装默认不勾选，升级时保留已有设置）。安装或卸载前会检测
xSgent 是否正在运行（桌面壳、后台服务或 `xsgent-cli.exe`）：
交互模式会弹窗确认，点“确定”结束这些进程并等待退出后继续，点“取消”中止操作（不会强装）；
静默安装/卸载（`/S`）自动确认结束。安装前若检测到系统只有 Windows PowerShell 5.1，会提示建议先升级
PowerShell 7（`winget install --id Microsoft.PowerShell`），可选择继续安装。

首次运行在后台挂起本地 Web 服务（独立子进程，关掉浏览器或窗口不影响正在跑的回合），并用
系统浏览器打开 `http://127.0.0.1:<端口>/?ticket=...`；首次还没配置 API key 时也会先打开
界面，可在网页“设置”里添加模型来源。再次运行不会重复起服务，而是直接唤出
界面。托盘菜单可打开界面、复制访问地址、重启后台服务、打开数据目录或退出（退出会停止后台
服务）。`--window` 改用 WebView2 原生窗口（缺少运行时自动退回浏览器），`--minimized` 只挂
服务与托盘。运行数据在 `~/.xsgent/desktop/`，卸载保留 `~/.xsgent` 里的配置和会话。设计记录见
[docs/decisions/0029-windows-desktop-packaging.md](decisions/0029-windows-desktop-packaging.md)。

### Shell 补全

xsgent 使用 Click 自带的补全协议，安装后把补全脚本接入 shell（每个 shell 配置只需一次）：

```bash
# bash（~/.bashrc）
eval "$(_XSGENT_COMPLETE=bash_source xsgent)"

# zsh（~/.zshrc）
eval "$(_XSGENT_COMPLETE=zsh_source xsgent)"

# fish（~/.config/fish/config.fish）
_XSGENT_COMPLETE=fish_source xsgent | source
```

支持补全子命令、选项、`--permission` 预设、`--cwd` 路径，以及 `resume <id>`、
`--session`、`--resume` 的会话 id（只读会话目录，不解析会话内容）。
交互模式里 `/permission`、`/name` 等斜杠命令也支持 Tab 补全。

bash 也可以借助 bash-completion 按需加载，而不是每次启动 shell 都执行一次 xsgent：

```bash
_XSGENT_COMPLETE=bash_source xsgent > ~/.local/share/bash-completion/completions/xsgent
```

补全会启动命令获取候选；延迟随运行环境变化。

### 运行数据

配置和会话默认保存在 `~/.xsgent/` 下，独立于 uv 工具环境。

```text
~/.xsgent/
├── config.toml       # 配置文件
├── sessions/         # 会话 JSONL
└── history           # 聊天输入历史
```

运行数据根目录可以用环境变量 `XSGENT_HOME` 覆盖（测试和临时
环境使用）。旧版 `~/.config/gent`、`~/.local/share/gent`、`~/.local/state/gent`
里的配置、会话和历史已迁移到 `~/.xsgent/`，旧的 XDG 路径不再读取。

## CLI 模式

```text
xsgent chat                        # 交互模式（新会话）
xsgent chat --session <id>         # 恢复指定会话并进入交互
xsgent chat -c                     # 继续当前工作目录最近一次会话
xsgent resume <id>                 # 恢复指定会话并进入交互（chat --session 的快捷写法）
xsgent run "修复这个空指针"         # 单次任务，输出后退出
xsgent run --resume <id> "问题"     # 在指定会话里续问一次
xsgent run -c "问题"               # 在当前工作目录最近会话里续问一次
xsgent run --output-format json "问题"   # stdout 只输出一个 JSON（result/usage/is_error…）
git diff | xsgent run "审查这段改动" -     # 参数是指令，stdin 是材料
xsgent sessions                    # 按最近使用倒序列出会话
xsgent tui                         # Textual 全屏界面（默认恢复当前目录上次会话及布局）
xsgent tui -c                      # 用全屏界面继续最近会话
xsgent web                         # 浏览器界面（http://127.0.0.1:5080）
```

公共选项：`--cwd <path>` 指定工作目录；`--permission <name>` 指定权限预设
（`read-only` / `workspace-write` / `danger-full-access`；实验性 `auto` 见下文），也支持 `strict-on`、`strict-off`、`network-allow`、`network-deny`（见[权限预设](#权限预设)）。未指定时新会话用
`workspace-write`，恢复会话沿用会话里保存的权限状态；显式指定会切换并写入会话日志。
`--agent-name <name>` / `--user-name <name>` 设置聊天双方的显示名称。

`xsgent tui` 是 Textual 写的全屏界面（参照 Claude Code 与 Hermes TUI 设计）：提供定制暖黑/暖白主题、
圆角启动欢迎卡片、底部状态栏（版本、标题、模型标签、带色权限徽标、累计用量、工作目录与沙箱后端）、
无框 `❯` 输入栏、输入 `/` 时自动弹出的命令与参数说明浮层、`/goal` 常驻目标条，以及实时阶段动画活动行
（思考中 / 生成中 / 调用工具 / 等待审批 / 压缩上下文 / 评估目标 + 耗时）；`Tab` 接受幽灵建议并对斜杠命令
与参数（`/permission`、`/model`、`/name`、`/goal` 及选择器模型 id）补全/循环候选，`Shift+Tab` 在
`read-only` 与 `workspace-write` 两档安全权限间快速切换，`Ctrl+O` 展开/收起对话里的折叠工具输出与长提示，
`Alt+Z` 最大化当前面板，`Alt+T` 选择配色（移动即预览；含 btop、dracula、gruvbox、nord 等，深色均为黑底），`Alt+H` 打开快捷键与命令速查面板，`Enter` 提交执行；
同样支持 `--session` / `--resume` / `--continue` / `--new` / `--permission` / `--cwd` / `--agent-name` / `--user-name`。

**跳转不用 F 键**（都可以在设置里改）：

| 按键 | 位置 | 按键 | 位置 |
|---|---|---|---|
| `Alt+S` | 会话 | `Alt+A` | 子代理 |
| `Alt+I` | 对话输入框 | `Alt+J` | 终端 |
| `Alt+E` | 目录 | `Alt+P` | 设置 |
| `Alt+G` | Git | `Alt+Z` / `Alt+H` | 最大化 / 帮助 |

也可以像 Vimium 那样：按 `Esc` 离开输入框，再按 `f`，看得见的按钮和列表项会贴上字母，按字母就跳过去；
面板的字母与上表相同。`i` 回到输入框，标签显示时按 `Esc` 取消。Web 界面用同一套按键，另有 `?` 打开帮助。
焦点在哪个面板都可以（终端面板除外，先用 `Alt+I` 等离开）；TUI 里直接按 `Alt+F` 也行。
`Alt` 组合没反应时，把终端设置里的 Option/Alt 改成 Meta（iTerm2：Esc+），或只用 `Esc` `f`。

每个面板独立开关，可以同时显示；对话面板包含消息和输入栏，也可以独立开关。
按定位键或点击顶部按钮时，第一次定位并聚焦面板（隐藏时先打开），第二次才关闭或重新打开当前面板。
直接点击面板边框、标题或内容区也会定位并聚焦该面板。

- `会话`（`Alt+S`）在左侧列出会话，空闲时点选或按 `Enter` 恢复，草稿随会话保留。底部按钮提供 `[+新建]`、`[归档]`/`[活动]` 视图切换、
  `[时间]`/`[工作区]` 排序、`[r改名]` 和 `[a归档]`/`[a恢复]`；聚焦列表时也可用 `n/t/o/r/a`。
  归档视图可查看并恢复归档会话；按工作区排序会分组显示所有工作区，选择其他工作区的会话会同步切换文件、Git 和工具执行目录。
  聊天中也可以用 `/session rename <标题>`、`/session archive` 和 `/session unarchive`。
- `对话`（`Alt+I`）在中间显示消息和输入栏。
- `目录`（`Alt+E`）在右侧浏览文件。点击或按 `Enter` 进入目录或打开 UTF-8 文本、Markdown 和代码。
  文件预览和编辑都在当前文件面板内完成，不会自动全屏或遮盖其他面板。预览按 `v` 进入内置编辑，`Ctrl+S` 保存、`Esc` 返回预览。
  超过 128 KiB 或非 UTF-8 文件仅支持预览。
  选中普通文件后，文件面板右下角显示 `[↑ 上传] [↓ 下载]`：上传调用 `rz` 把文件接收到当前目录，下载调用 `sz` 发送选中的文件。
  两者使用 ZMODEM（需安装 lrzsz 且终端支持 ZMODEM），传输期间暂停 TUI，结束后恢复并刷新列表。
  目录中支持 Vim/yazi 风格按键。`h` 返回上级，`l` 进入目录或打开文件，`j/k` 上下移动，`g/G` 跳到首尾，
  `/` 只过滤当前目录的文件名，输入关键词后按 `Enter` 直接打开匹配文件，`Esc` 取消，`q` 关闭目录面板。
  `Ctrl+U/D` 半页上下翻，`Ctrl+B/F` 上下翻一页。
  `Ctrl+Shift+F` 才执行工作区全文搜索，结果显示文件和命中行号。
- `Git`（`Alt+G`）在右侧按目录列出变更。`s` 切换未暂存和已暂存，选中文件查看 diff，未跟踪文件打开内容。
- `子代理`（`Alt+A`）显示子任务描述、模型、实时阶段、结束状态和用量。
- `设置`（`Alt+P`）打开常用设置，包括默认模型、API Base URL、HTTP(S) 代理和目标评估模型。
  设置保存到 TUI 私有配置，API Key 不会写入该文件。命令行显式参数和会话模型覆盖仍优先。
- `终端`（`Alt+J`）在对话框下方打开终端，默认是当前工作区的 shell（远程工作区时是远端 shell）。
  `/ssh 账号@主机` 连到任意 SSH 主机（可补全 `~/.ssh/config` 里的主机），`/ssh local` 回到工作区终端。
  密码、主机指纹在终端里直接应答。焦点在终端时，除定位面板的键和最大化外，其余按键（含 `Ctrl+C`、`Esc`）都交给终端里的程序；
  隐藏面板不会结束 shell，退出后按 `Enter` 重新打开。终端里的命令是你自己敲的，不经过沙箱和审批。

面板之间的竖线可以拖动，聊天区自动填充剩余宽度，右侧面板始终贴住最右边缘；调整宽度会在退出 TUI 时保存。
每个工作区分别保存会话、面板开关、目录位置、暂存区视图、草稿和面板尺寸。
再次运行 `xsgent tui` 会恢复上次状态。使用 `xsgent tui --new` 可以跳过恢复并新建会话。

文件和 Git 面板中 `r` 刷新，`Esc` 返回列表或上级目录，在根目录返回输入框。预览最多显示前 128 KiB。

`Ctrl+C` 中断当前回合；空闲时有草稿先清空，空输入在 2 秒内连按两次 `Ctrl+C` 退出（首次提示确认），也可用
`Ctrl+Q` 或 `/exit` 退出。每次工具调用与结果合并为一行，命令输出和系统提示也默认单行；折叠时显示
`… +N 行 (Ctrl+O 展开)`，按 `Ctrl+O` 可一次展开/收起当前对话里的全部工具输出与长提示（Web 共用同一快捷键），
也可点击单条展开或收起详情，支持 `git diff` 红绿高亮和 `read_file` 语法着色；长改文件默认显示前 120 行，
`Ctrl+O` 展开完整内容。审批弹窗以单层圆角卡片展示 JSON 参数着色与 `write_file` 的 +N/-M 行 diff 预览。
行模式（`chat` / `run` / `resume`）保持不变。实现取舍见
[设计稿 0002](designs/0002-tui.md)、[决策 0017](decisions/0017-tui-ui-redesign.md) 与
[决策 0024](decisions/0024-ctrl-o-expand.md)。

### Web 界面

```bash
xsgent web                              # 本机使用，自动打开浏览器
xsgent web --no-open --port 3090        # 换端口；--port 0 自动选空闲端口
xsgent web --no-open --host 127.0.0.1 --host 192.168.1.10   # 同时监听本机与内网地址（--host 可重复）
```

把 TUI 搬到浏览器：同样的会话、流式对话、斜杠命令、审批、目录、Git、子代理、设置、远程工作区与终端，
和 TUI 共用会话文件、设置与键位。回合在服务端运行，关掉网页不会中断；重新打开会恢复完整画面和待处理的审批。
手机宽度下一次显示一个面板。网页还可以直接编辑、上传、下载文件（远程编辑/上传/下载能力取决于当前远端适配和界面，按实际提示使用）。

- **删除会话**：侧栏会话（含「已归档」）→「更多操作」→「删除会话」，再次确认标题和不可撤销提示才会删除聊天日志及其封存段。运行中、待审批/提问、有暂存或排队消息、存在活动租约、绑定计划及有关联分支的会话暂不允许删除。操作不会删除工作区或其中的文件，也保留上传附件副本、工具留底、既有审计导出等；不是全量数据擦除。
- **外观预设**：顶栏主题菜单 →「管理外观预设…」或「设置头像与角色身份…」→「管理预设…」，也可由设置「外观与身份」进入。导入皮肤 JSON / 预设 ZIP 后手动应用；从图片创建头像组时可多选图片，自动居中裁剪为不超过 256×256 的静态图片。每组最多 128 图，ZIP 最多 16 MiB。用户包可导出、删除，内置包只能导出；内置包导出后请改为新的合法 ID 再导入。同 ID 不自动覆盖。删除当前皮肤回退同明暗模式默认值，已选用户/助手头像独立保存，不随预设包删除。也可直接维护 `XSGENT_HOME/presets/skins/<id>/manifest.json` 或 `XSGENT_HOME/presets/avatars/<id>/`（manifest 和静态 PNG/JPEG/WebP），点「刷新」重新扫描。写入结果未知时先核对目录，不重复提交。格式、安全限制详见 [0041 手册](designs/0041-web-appearance-preset-packs-implementation-PLAN.md)。
- **界面分区**：桌面宽度不足时自动约束两翼、保留中央对话及用户栏宽偏好；主动关闭后重开对应桌面侧栏恢复 340px；默认等宽，空间不足时两侧等量缩窄，无法同时满足最小宽度时自动只停靠一侧；自动隐藏/缩放不清除偏好；窄屏左右侧栏为互斥抽屉，可按 Esc 或关闭按钮退出。输入区模型/推理/权限与执行按钮按空间重排；≤768px 或粗指针设备将会话状态条收为统计胶囊，点开可实时查看上下文、累计用量、输出速率、缓存命中、主动运行时间，并进入原上下文设置或统计面板；桌面状态条不变。消息区独立滚动，输入区留出底部安全区；窄屏低频过程与建议操作位于会话更多菜单。工具面板按工作区、运行、会话统计、报告分组。欢迎页「使用概览」桌面默认展开、窄屏默认折叠，可手动切换。设置由六组导航管理，移动端使用两级选择；原有草稿保存与 CAS 不变。详见 [UI 契约](architecture/web-ui-contract.md)。
- **多客户端设置**：设置读取和保存携带不透明 revision 与 operationId，跨窗口旧版本保存会显式冲突；独立的非敏感标量改动可以重新核对，重叠字段与密钥修改保留草稿供用户处理，不盲目覆盖。RPC 直接调用 `settings.save` 必须携带读取到的 revision。若返回 `SETTINGS_RECOVERY_REQUIRED`，先停止各客户端写入并核对本机设置，不能删除事务状态文件绕过恢复。可用 `python -c "from xsgent.app.settings_cas import settings_recovery_status; print(settings_recovery_status())"` 本地查看待恢复状态与变更文件名；私有备份可能包含原有密钥，禁止分享。只有完整恢复到原始版本才能安全解除未结算状态；不自动覆盖未知的外部改动。
- **实时上下文与缓存**：上下文窗口仅采用最近一次有效主链请求的实际输入量，缺少该观测时显示估算；辅助模型请求单独统计，不会覆盖主链上下文。缓存状态依据主链观测区分已命中、未命中、首轮待复用、未上报或观测不完整，不以辅助请求命中或无前缀变更记录推断稳定。
- **模型请求隐私代理（实验性）**：在 Web 设置「安全与隐私 → 隐私与脱敏」或 TUI 对话设置启用，默认关闭；开启后可能影响性能与 LLM 对上下文的理解。新配置保留 RFC1918 IPv4 与 IPv6 ULA，Project 名称默认不自动脱敏，可独立打开；旧显式全 IP 脱敏配置不静默放宽。模型看到同一 OS 用户下跨会话/Fork/换模型稳定的类型化短码，实际工具还原仅限本请求已签发且授权的参数。L1 密钥不可逆，不构成匿名化或外发防火墙承诺。严格分享规则独立，仍屏蔽敏感私网地址。不要复制、打印或分享本机隐私主密钥；密钥遗失会拒绝继续，请先恢复备份而不是删除初始化标记。
- **审计作用域导出**：在审计页选择「导出」→「导出日志」，按时间窗、工作区和模型筛选，明确勾选会话及所需的模型审计、内核健康、用户指纹和 RSI 统计模块，默认仅统计 / strict。模块未选时对应统计投影及模型会话指标不进入 ZIP。当前会话快捷报告独立于作用域选择；跨会话对外分享应使用下方预审 ZIP。点击「开始脱敏」，在按钮旁查看读取/脱敏/汇总/打包进度及已完成会话数，完成后点击「下载 ZIP」，下载同一份已验证 ZIP；默认不限制会话数、累计源大小、ZIP 大小与生成时长，实际受系统资源约束。Web 后台任务可在刷新/断线后恢复进度；生成完成的 ZIP 长期留存在「导出记录」，重复下载须确认全文风险，旧规则档案须再次确认；只有用户确认后才删除档案，原始会话不受影响。未完成或取消的任务不提供半成品，过程文件自动清理；服务重启后已完成档案仍可恢复，未提交任务需重新导出。旧同步预审接口的下载句柄限时且一次性。全文需要明确选择至少一个已选会话并确认风险；待生成任务独占执行，档案下载以跨进程读租约防止清理竞态。严格分享强制 Project 标题、稳定 SSH 标识遮盖及完整私有主机名扩展，不改变实时 LLM 的 TERM 路径还原规则。只含允许的逻辑消息文本，不附原始命令参数、附件和任意原始日志。仅统计档位区分配置模型与已观测主/辅助线路、实际耗时覆盖率和过滤计量覆盖/冲突；包含 RSI、choices、traces 的专用聚合白名单（仅所选会话与窗口；辅助来源缺失标识 unknown，损坏、结构非法或变化时拒绝）。费用估算默认不导出金额，勾选「包含已知费用估算」或 CLI `--include-cost` 才纳入匿名 USD 已知估算及覆盖状态；未知/未定价不视为 0。关键词规则在本机管理，Web 不接受任意正则或替换原文。安全 ZIP 不支持关闭脱敏；绝不承诺完全匿名化。 下载与预审临时数据持有私有目录独占租约直至线程结算；仅 Linux 在同 boot/PID namespace 验证所有者已退出时自动回收，未知/旧目录和 Windows/macOS 残留不自动删除。显式本机价格配置优先于本地价格快照；不可变预审包固定价格版本。
- **下载**：目录面板每一行悬停出现下载按钮（目录打成 zip，不含 `.git` 与软链接，上限 20 000 个文件 / 2 GiB）；
  对话里提到的工作区文件（行内代码、相对链接）和读写文件的工具行后面也有；代码块可以存成文件，
  整条回答可以存成 Markdown。`/download [序号|路径]` 三端通用：网页走浏览器，TUI 与行模式走 ZMODEM 的
  `sz`（终端不支持时 20 秒内自动取消，不会卡住）。
- **终端面板**：一个面板只连一处——顶栏切换“本机 / SSH”，SSH 先选主机再连接；要同时用两边就开两个面板。
  支持查找（Ctrl+Shift+F）、网址可点、重新打开。
- **布局**：“分屏与布局”菜单里的“设为默认布局”把当前面板的排布、方向和大小记为默认，“恢复默认布局”回到它。

在交互终端启动时打印带短期票据的配对链接，5 分钟内可用一次，登录后换成 Cookie。作为服务运行时不打印票据。链接失效后，可在登录页输入 `~/.xsgent/web-token` 中的长期令牌；不再接受 URL 中的长期令牌。删除令牌文件并重启即可让所有设备重新登录。
**能登录网页就等于能在这台机器上执行命令**，默认只监听本机。监听其他地址时请用可信网络，或加
`--tls-cert` / `--tls-key` 启用 HTTPS。不要让 TUI 和网页同时在同一个会话里跑回合。

需要常驻时建 systemd 用户服务 `~/.config/systemd/user/xsgent-web.service`，再执行
`systemctl --user enable --now xsgent-web`（`loginctl enable-linger` 后无需登录也会随开机启动）：

```ini
[Unit]
Description=xSgent Web
StartLimitIntervalSec=0

[Service]
ExecStart=%h/.local/bin/xsgent web --no-open --cwd %h/develop --host 127.0.0.1 --host <内网地址>
Environment=LANG=zh_CN.UTF-8
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Restart=always
RestartSec=5
TimeoutStopSec=30
KillMode=mixed

[Install]
WantedBy=default.target
```

API key 写在 `~/.xsgent/config.toml` 里，服务可以直接读到。更新代码后要执行 `systemctl --user restart xsgent-web`，
正在运行的回合会被中断。其他设备连不上时先检查防火墙，例如
`sudo ufw allow from 192.168.1.0/24 to any port 5080 proto tcp`。

设计取舍见[决策 0019](decisions/0019-web-ui-and-terminal.md)。

## 远程工作区

```bash
xsgent remote check user@host:~/proj
xsgent run --remote user@host:~/proj "查看测试失败原因"
xsgent chat --remote ssh://user@host:2222/srv/repo
xsgent tui --remote user@host:~/proj
```

模型、会话、审批保留在本机；工作区操作通过 SSH 在目标机器执行。认证沿用 SSH 配置、密钥和 agent；
若确需密码可交互输入。可在会话中使用 `/remote`、`/remote status`、`/remote cd [目录]`、`/remote off`。
远程路径按目标平台解释，不能用本地路径规则代替。远端沙箱依原生平台能力；strict 请求由客户端和宿主双端检查 policy version 与能力，旧版或能力不足的宿主必须拒绝，不得静默降级。远端不应假定本地临时目录与单次写授权能够直接转移；混合版本和授权路径仍须对应平台验证。
真实双向 SSH、Windows/macOS 宿主组合与冻结发行包的验证边界见 [0033](designs/0033-cross-platform-implementation-review.md)。

## 会话、目标与分支

会话使用 JSONL 保存消息、工具结果、模型设置、权限、压缩检查点及目标状态；通过 `xsgent chat -c` 或
`xsgent resume <id>` 恢复。需要主动缩减历史时使用 `/compact [关注点]`；摘要不是原始记录的无损替代。
`/stats` 查看用量、成本估算与 Harness 观察数据。

- `/plan <目标>` 只读规划，方案确认后实施。
- `/branch [status|signals|graph|fork [标题]]` 查看分支及信号或从会话派生。多任务协作使用 `branch_spawn` / `branch_send` / `branch_review` 等统一 Branch Engine 工具；`/swarm [-n 人数] [--context clean|summary|fork] <目标>` 是多分支预设。
- `/goal <条件>` 可长期推进；`/goal pause|resume|clear|budget <N>` 管理状态。确定性验证：`/goal <条件> --check "<命令>"`；混合评估：`/goal <条件> --verify-mode check-then-llm --check "<命令>"`。自动推进受轮次、预算和无进展护栏约束。
- `xsgent branch --help`、`xsgent worktree --help`、`xsgent audit --help`、`xsgent schedule --help` 查看真实控制面参数。Worktree 应用与恢复会改变工作区，操作前检查差异与目标范围。

详见 [0017 统一分支引擎](designs/0017-unified-branch-engine.md)、[0034 验收与运行时审核](designs/0034-delivery-verification-runtime-audit.md)。

### 工作树异常恢复

`xsgent worktree status <id> --json` 显示写者 phase、generation、run ID 与阻断状态。
存在未结算写者时不能删除、重开、提交或交付该工作树；心跳超时不是退出证据。
`xsgent worktree recovery <id> --json` 是只读诊断。仅在返回 `recoverable: true`
（可证明同一 Linux boot/PID namespace 的原写者在启动前退出，且 HEAD、工作区证据一致）时，
允许以返回的完整预期事实执行：

```bash
xsgent worktree recovery <id> --expected-generation <n> --expected-head <sha> --expected-workspace-digest <digest> --json
```

恢复后重新建立分支运行并重新验证。已启动、取消未结算、远端脱离、旧记录或无法证明退出的写者保持阻断；
不得手工改写 lease JSON 解锁。Windows/macOS 不假装拥有 Linux 进程身份能力。

## 权限预设

基础权限预设由 `sandbox`（文件写范围）和 `approval`（`ask` / `never`）两轴组成，另有独立的 strict/network 策略（不随普通预设切换而丢失）：

| 预设 | sandbox | approval | 兼容模式下的实际行为 |
|---|---|---|---|
| `read-only` | `read-only` | `ask` | `write_file` 直接拒绝；命令可执行但写入被内核拒绝 |
| `workspace-write`（默认） | `workspace-write` | `ask` | 工作区内与 `/tmp` 可写（普通写不询问）；命令在沙箱中执行；越权需升权审批 |
| `danger-full-access` | `danger-full-access` | `never` | 跳过沙箱与审批并放开路径限制 |
| `auto`（实验性，默认关闭） | `danger-full-access` | `ask` | 每个非只读工具调用由 LLM 评审：low 放行 / medium 审批 / high 拒绝，失败按拒绝 |

权限状态保存在会话日志中（`sandbox/mode`、`approval/policy`、`permission/isolation`，另记
`permission/preset` 审计），恢复会话时可重放；`custom` 表示基础两轴的组合不匹配任何
内置预设。`xsgent chat` 里用 `/permission` 查看，`/permission <preset>` 切换。

审批结果封闭为 `allowed-once` / `rejected` / `cancelled` / `unavailable`，只有
`allowed-once` 继续执行；`approval=never` 不询问任何应答者，直接返回 `rejected`；
没有可用审批通道时 fail-closed 为 `unavailable`。每次审批按 `request_id` 写入成对的
`approval/asked` / `approval/decided` 审计事件（不进入模型上下文）。只有真正的终端
才启用 y/n 应答者；非交互 stdin 没有审批通道。

### 兼容写隔离（默认）

Linux 探测 bwrap → Landlock；Windows 为受限令牌 ACL/Job；macOS Seatbelt 仅实验性显式 opt-in。探测在进程内缓存。后端展示的 legacy enforcement 指既有写约束，不代表所有读取、IPC、网络、环境与进程能力均经过验证。

- bwrap 的 workspace-write 允许工作区及私有 /tmp 写入；read-only 不授予宿主 /tmp 写权限（一次性授权与只读角色临时目录是例外）。Landlock 的临时目录语义不同，可放行宿主 /tmp；Windows 具体写边界依 ACL 后端。注意兼容模式的 Linux shell 仍可读广泛宿主文件，不保证网络隔离。
- `network_mode=deny` 是严格策略的默认意图，**不是兼容模式已经禁网的证明**。没有支持的写约束后端时，受约束命令拒绝执行，不会静默裸跑。
- 模型可同时提供 `sandbox_permissions` 与 `justification` 申请一次性更宽文件写模式，只有 `allowed-once` 对当次生效；当前或更窄权限 no-op，`approval=never` 自动拒绝。额外可写根及路径级授权见 [0025](designs/0025-scoped-write-grants.md)。严格模式禁止整档升至 danger-full-access。

### 严格隔离（显式启用）

/permission 展示 requested_network（请求意图）与 effective_network（按当前模式和后端能力推导的状态）：enforced-deny / user-allowed / not-enforced / unavailable / unknown。它是策略与能力的展示，不是单次命令成功执行的证明。兼容模式默认 deny 不代表已断网。

新会话可用：

```bash
xsgent run --permission strict-on "阅读项目并运行工作区内的测试"
xsgent chat --permission strict-on
```

交互模式：`/permission strict-on`、`/permission strict-off`、`/permission network-allow`、`/permission network-deny`。strict-on 默认 deny，network-allow 是用户显式放开整个网络轴，不是按域名限制；network-deny 收回。strict-off 明确恢复兼容语义，再开启 strict 时网络默认 deny。普通预设切换不取消 strict；不允许与 danger-full-access 共存。权限保存在会话事件中，重载不会丢失。已启动的旧任务及用户亲自操作的终端不自动被追溯隔离。

| 后端 | strict 当前状态 |
|---|---|
| Linux bwrap | 完整 profile 的合成读写、网络、IPC/PID namespace、环境与进程测试已在指定原生 CI 通过；当前宿主无法验证必要维度时拒绝 |
| Linux Landlock | 现有写约束不足以证明完整严格读/网络/IPC，拒绝 strict |
| Windows 受限令牌 | 部分写约束与进程 Job，拒绝 strict |
| macOS Seatbelt | `XSGENT_EXPERIMENTAL_MACOS_SEATBELT=1` 且探测成功才启用实验性后端；未有实际 macOS 完整 profile 验收，拒绝 strict |
| 无可用后端 / 远端旧版本 | 受约束请求拒绝；不要以自动降级方式规避 |

严格模式的实际命令通过批准的工作区、只读工具链目录和私有临时目录执行；模型角色 tmp 与控制面会话目录分离。只读工作区不允许写入，私有 tmpfs/显式授权临时路径为区别于宿主写入的受限范围。路径与敏感目录重叠须拒绝。未接入严格执行的扩展、宿主 worktree 与 hook 等路径会明确拒绝或不运行。子进程环境净化与宿主启动器环境分级独立于写约束；用户 PTY、外部 MCP 和宿主控制面不自动获得严格沙箱保护。

切换 strict 后如出现 `POLICY_UNAVAILABLE`，查看 `/permission` 和后端能力，选择有实际验证的 Linux 后端/远端，或由用户明确决定是否接受兼容模式。不要要求模型隐式升权。挂载中的 Unix socket、硬链接/路径身份竞态、跨平台覆盖以及受信 Git 执行仍有专项待验收；详见[当前状态](current-status.md)和[0036](designs/0036-process-environment-and-sandbox-hardening.md)。

**实验性 Auto review（阶段 3，默认关闭）：** 配置 `[auto_review] enabled = true`
（或环境变量 `XSGENT_AUTO_REVIEW_ENABLED=true`）后，`/permission auto` 与
`--permission auto` 才可用；评审模型走 `[aux_models].auto_review`
（`XSGENT_AUTO_REVIEW_MODEL`，未配置跟随主模型）。`auto` 预设固定
`sandbox=danger-full-access` + `approval=ask`，但通过 `tools/pre-execute` waterfall
门控把每个非只读工具调用交给 LLM 评审：`low` 放行、`medium` 走审批（不记忆、不能
被审批规则 allow 或审批记忆绕过）、`high` 拒绝；评审器未启用、超时、输出不合法或
审计写入失败都按 fail-closed 拒绝。只读工具（`read_file`/grep 等）不经过评审直接放行，
因此 `auto` 下读取不受工作区限制；网络仍不在沙箱范围内。评审结果记入
`auto_review/decided` 审计事件与 `tool/executed` 遥测，不进模型上下文。规则表 `deny`
仍优先于评审。若会话已保存为 `auto` 但当前未启用评审器，启动会警告，所有工具都被
fail-closed 拒绝。设计与决策见 [决策 0036](decisions/0036-tool-pipeline-and-auto-review.md)。

设计与实现记录见
[docs/designs/0001-sandbox-and-approval.md](designs/0001-sandbox-and-approval.md)、
[docs/decisions/0010-sandbox-stage-2.md](decisions/0010-sandbox-stage-2.md)
和 [docs/decisions/0036-tool-pipeline-and-auto-review.md](decisions/0036-tool-pipeline-and-auto-review.md)
（阶段 1、阶段 2 均已实现；阶段 3 为实验性、默认关闭）。

## 配置

优先级：环境变量 > 配置文件 > 默认值。空环境变量不覆盖下一级。

| 配置项 | 环境变量 | 配置文件键 | 默认值 |
|---|---|---|---|
| API key | `XSGENT_API_KEY`（回退 `OPENAI_API_KEY`） | `api_key` | 必填 |
| Base URL | `XSGENT_BASE_URL`（回退 `OPENAI_BASE_URL`） | `base_url` | `https://api.openai.com/v1` |
| 模型 | `XSGENT_MODEL` | `model` | `gpt-4o-mini` |
| 上下文预算（估算 Token） | `XSGENT_MAX_CONTEXT_TOKENS` | `max_context_tokens` | `256000`（模型已知上限较小时自动收窄） |
| 压缩后保留的最近原文量 | `XSGENT_COMPACT_KEEP_TOKENS` | `compact_keep_tokens` | `15000` |
| 单个目标最多自动推进轮数 | `XSGENT_GOAL_MAX_ROUNDS` | `goal_max_rounds` | `10` |
| `/goal` 评估器模型 | `XSGENT_JUDGE_MODEL` | `judge_model` | 空（用主模型） |
| 项目指令清洗阈值（估算 Token） | `XSGENT_INSTRUCTIONS_CLEAN_THRESHOLD` | `instructions_clean_threshold` | `4000`（`0` 关闭） |
| 项目指令清洗模型 | `XSGENT_INSTRUCTIONS_CLEAN_MODEL` | `instructions_clean_model` | 空（用主模型） |
| 分支最大嵌套深度 | `XSGENT_MAX_BRANCH_DEPTH` | `max_branch_depth` | `2` |
| 同时活跃分支上限 | `XSGENT_MAX_ACTIVE_BRANCHES` | `max_active_branches` | `4` |
| 单次分支超时（秒） | `XSGENT_BRANCH_TIMEOUT_SECONDS` | `branch_timeout_seconds` | `1200` |
| 助手名称 | `XSGENT_AGENT_NAME` | `agent_name` | `xSgent` |
| 用户名称 | `XSGENT_USER_NAME` | `user_name` | `user` |
| 模型选择器 | —（仅配置文件的 `[[model_picker]]` 数组） | `model_picker` | 空 |
| MCP 服务器 | —（仅配置文件的 `[mcp_servers.<名字>]` 表） | `mcp_servers` | 空 |
| 插件 | —（仅配置文件的 `[plugins.<名字>]` 表） | `plugins` | 空 |

所有运行数据默认放在 `~/.xsgent/`（可用环境变量 `XSGENT_HOME` 覆盖根目录）：
配置文件为 `~/.xsgent/config.toml`，TOML 顶层键：

```toml
api_key = "..."
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini"
max_context_tokens = 256000
# compact_keep_tokens = 15000  # 可选：保留旧显式固定额度；不设时按比例计算
goal_max_rounds = 10
judge_model = ""   # 留空或删除表示用主模型；例如 "gpt-4o-mini"
# 可选：AGENTS.md 等超过阈值时先经模型清洗再注入（规则保留、其余章节留带行号的索引）
instructions_clean_threshold = 4000   # 0 表示关闭
instructions_clean_model = ""   # 留空表示跟随当前模型
max_branch_depth = 2
max_active_branches = 4
# 旧 subagent_* 配置仍作兼容回退，新配置优先使用 branch_* 键。
agent_name = "xSgent"
user_name = "user"

# 可选：/model 选择器选项（按顺序展示；label 省略时用 model，description 可选）
[[model_picker]]
model = "gpt-4o-mini"
label = "默认模型"
description = "日常任务"
```

### 模型窗口与压缩比例（0043）

未显式指定窗口时使用 256000 Tokens（十进制）。实际有效窗口不超过模型目录已知上限；
目录上限未知时用户配置为暂定预算，而非服务端能力证明。已保存的显式窗口设置继续生效，
可以在模型支持的情况下向上调整。输出预留及固定前缀会占用输入可用预算。

全局比例可通过 TOML 设定；Web 设置页默认模型下的「模型上下文画像」可按稳定来源 ID/模型名编辑窗口、预警、自动/提前压缩及保留比例，修改走统一 CAS。切换模型保留不同路由草稿，留空窗口继承全局；清除本路由画像继承全局，恢复 TOML 基准恢复文件中配置。比例可单独禁用对应提前压缩，降低自动压缩比例时同步约束预警与已启用提前阈值，非法输入阻止保存。
不填写比例表时保留既有提前压缩兼容阈值；如需全程按比例运行可显式启用：

```toml
# 顶层键，默认 full；compact 为内置低频工具按需发现试点
tool_exposure_profile = "compact"

[context_ratio_profile]
warning_pct = 70.0
auto_compact_pct = 80.0
keep_recent_pct = 15.0
max_keep_recent_pct = 25.0
phase_early_pct = 35.0
ordinary_early_pct = 50.0

[model_context_profiles."provider/model"]
window_tokens = 512000  # 示例；仍受模型实际已知上限约束

[model_context_profiles."provider/model".ratios]
warning_pct = 70.0
auto_compact_pct = 80.0
keep_recent_pct = 15.0
max_keep_recent_pct = 25.0
phase_early_pct = 35.0
ordinary_early_pct = 50.0
```

`phase_early_pct` 与 `ordinary_early_pct` 可置为 `false` 禁用对应提前压缩。
旧的显式 `compact_keep_tokens` 保留兼容语义；模型级窗口与比例表可覆盖全局配置。
`tool_exposure_profile="compact"` 只改变暴露目录，不改变工具权限和执行审批；
`defer_builtin_tools=false` 关闭内置工具延迟暴露。真实模型成本收益仍待付费对照实验验证。

角色编排配置可保存非 direct 候选，但本版本实际执行始终是 direct；未接入的角色规划、分支调度与复核不会自动触发付费调用。
现有建议开关保留用户配置，会话覆盖优先于全局；关闭、切换会话、新输入或无人观看时不发布迟到建议，候选真实采纳率与收益仍待评测。

MCP 服务器同样只从配置文件读取（设计见
[docs/decisions/0018-mcp-client.md](decisions/0018-mcp-client.md)）：

```toml
# stdio 服务器：command + args；stderr 写入 ~/.xsgent/logs/mcp/<名字>.log
[mcp_servers.fs]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "."]
env = { LOG_LEVEL = "info" }        # 可选：额外明文环境变量
env_vars = ["GITHUB_TOKEN"]         # 可选：从当前环境转发的变量名（服务器默认只继承安全白名单）
cwd = "."                           # 可选：相对 --cwd；默认就是 --cwd
trusted_tools = ["read_text_file"]  # 可选：这些工具不逐次审批
# trust = true                      # 可选：整个服务器的工具都不逐次审批
# enabled_tools = ["..."]           # 可选：只暴露这些工具
# disabled_tools = ["..."]          # 可选：不暴露这些工具
# enabled = false                   # 可选：暂时禁用
startup_timeout_seconds = 30        # 可选：启动 + 握手 + 列工具超时
tool_timeout_seconds = 120          # 可选：单次工具调用超时

# Streamable HTTP 服务器：url；token 放环境变量，不写进配置
[mcp_servers.remote]
url = "https://example.com/mcp"
bearer_token_env_var = "REMOTE_MCP_TOKEN"
headers = { "X-Client" = "xsgent" }
```

插件把“某个产品怎么接”的知识（凭据发现、工具分档、使用规范）封装起来，用户只写开关和选项。
内置插件 `openviking`：

```toml
[plugins.openviking]                 # 写了表就是启用；地址/key 按 选项 > OPENVIKING_URL/OPENVIKING_API_KEY > ~/.openviking/ovcli.conf
# url = "http://127.0.0.1:1933"
# account = "default"
# user = "default"
# server_name = "openviking"         # 工具名 mcp__openviking__*
# auto_approve_reads = true          # search/find/read/grep 等只读工具免逐次审批
# privacy_tools = false              # privacy_* 默认隐藏（privacy_resolve 会把明文 token 交给模型）
# admin_tools = false                # ACL/用户管理默认隐藏
# extra_instructions = "..."         # 追加给模型的使用说明
```

第三方插件可以作为 Python 包发布，在 `pyproject.toml` 声明
`[project.entry-points."xsgent.plugins"] <名字> = "pkg.module:PluginClass"`，安装后在配置里
`[plugins.<名字>]` 启用；插件契约见 `src/xsgent/extensions/api.py`。`/plugins` 查看插件状态。

模型来源可以有多个：顶层的 `base_url` + `api_key` 是默认来源，其余写成 `[providers.<id>]`
（或在 TUI / Web 设置的“模型来源”里添加，保存在 `~/.xsgent/providers.json`，仅本人可读）。
其他来源的模型全名是 `<来源 id>/<模型 id>`，`/model` 把所有来源的模型一起列出。

```toml
api = "openai-chat"            # 默认来源的接口形式：openai-chat / openai-responses / anthropic / gemini
reasoning_effort = "high"      # 思考强度：off / minimal / low / medium / high / xhigh / max；不写即 auto

[providers.claude]
api = "anthropic"              # 地址省略时用该形式的官方地址
api_key_env = "ANTHROPIC_API_KEY"
models = ["claude-sonnet-4-5"] # 省略则用接口返回的全部模型

[providers.relay]
name = "公司网关"
base_url = "https://gateway.example/v1"
api_key = "sk-..."
```

`/providers` 查看来源，`/providers test [id]` 测试连通（列模型，再用它的接口形式真正说一句话）；
`/effort [档位|auto|default]` 查看或设置当前会话的思考强度。设计见
[docs/designs/0009-interaction-and-model-sources.md](designs/0009-interaction-and-model-sources.md)。

`[[model_picker]]` 只从配置文件读取；`/model` 会列出带序号、标签和说明的选项，
可用 `/model <序号>`、`/model <标签>` 或 `/model <模型名>` 切换（`/model default` 清除）。
启动横幅与 TUI 状态栏会用「标签（模型 id）」展示当前模型。

API key 只从环境变量或本地配置文件读取，不写进仓库。

### Web 语音来源与实时听写（0045）

1. 打开 Web 设置 → **语音来源**，添加豆包实时语音账号。语音密钥与模型/方舟密钥分开，默认关闭；填写昵称、独立 API Key，选择默认来源并启用后保存。
2. 可用「测试连接」建立/关闭上游会话，或「试识别（静音样本）」发送固定 80 ms 合成静音。二者都需要确认，可能发生厂商计费；试识别只验证传输与会话关闭，不衡量识别准确率，绝不自动读取麦克风。
3. 在 HTTPS 或 localhost 安全上下文中点击输入框的麦克风，允许浏览器采集设备。停止后等尾句定稿：未修改的草稿按原光标插入一次，修改过的草稿或异常断线仅保留已定稿文本供手动插入。取消/切换会话/关闭页面释放录音；**不会自动发送聊天消息**。
4. 单会话最多一路录音，服务端进程有统一并发上限；单次最多 180 秒、音频帧与队列有界，空闲超时 30 秒。未配置、失败或停用不自动切换其他厂商。音频仅在内存桥接至已配置官方端点，不落盘，不进入聊天历史与审计正文。

DeepSeek ASR 为非流式模式：配置独立密钥、固定官方 HTTPS 端点；浏览器停止后才组装 16 kHz 单声道 PCM16 WAV 上传，服务端最长 120 秒。异常空闲、断开或取消不发起新上传；已经发出的请求无法保证撤回或免计费。只提供明确确认的静音 WAV 样本测试，不把上传冒充无音频连接测试。未连接真实厂商验收。

来源保存在本机 `speech-sources.json`，密钥留在服务端；空密钥输入保留旧密钥，显式清除才删除。全部保存走共享设置 CAS。损坏或未知版本配置会拒绝读取/激活/覆盖，请先备份并人工修复文件，不要绕过设置恢复门禁。识别档位支持低延迟/均衡/高准确率，映射到官方 delay 字段 low/medium/high；自动标点暂未接线。使用固定 2.0 模型与官方嵌套 VAD 会话协议；实际厂商效果仍待验收。现有浏览器回归采用合成 WAV 和模拟语音服务，未验证真实厂商、实体蓝牙设备、Safari/WebView 权限或公网部署。

### Web 开发与正式入口

自 v0.36.0 起已退役根目录 Node 独立 UI 预览及 `npm start`，正式界面只使用 `xsgent web`（Python 服务）。Node 仅用于开发期类型检查与原生 JS 测试：`npm ci --ignore-scripts`、`npm run check:web`、`node --test tests/js/*.test.mjs`。生产运行不依赖 Node。

### 联网搜索 web_search 与网页抓取 web_fetch

是否启用由当前设置和来源决定；未显式配置搜索时，如模型来源具有官方 HTTPS 端点 `api.deepseek.com:443` 及密钥，可自动按 `provider = "deepseek"` 启用 `web_search` 与 `web_fetch`。Web 设置 → **搜索来源** 支持多个账号、独立密钥或显式引用已启用的同源 HTTPS 模型来源、设为默认、停用和删除。首次有实质编辑时旧版 `web-search.json` 迁移为多来源；无变化的旧客户端保存不会覆盖列表，旧客户端实际编辑已迁移配置会被拒绝。启用后只使用明确选中的默认来源，关闭/失败不自动借用其他账号。带凭据新来源必须使用 HTTPS，自托管无密钥 SearXNG 可以 HTTP。服务端草稿测试使用固定公开词、真实协议、至多一条结果，显式确认及匹配设置 revision 后执行，不会保存草稿。

配置优先级为环境变量、`~/.xsgent/config.toml` 的 `[web_search]`、Web 保存的 `web-search.json`、自动发现。外部配置覆盖时 Web 显示只读；v2 的外部路由/鉴权覆盖视为独立来源，不混用已保存密钥。两个工具均为只读免审批，可与其他只读工具并发执行，远端工作区下也由本地发起请求。

- **`deepseek`（默认直连）**：`POST {base_url}/v1/tools/search` 与 `/fetch`（默认 `https://api.deepseek.com`），Bearer 鉴权，不消耗模型轮次；严格校验响应、单实例 5 QPS 限速（仅 Search API）。
- **`deepseek-official`（原生模型通道）**：Anthropic 兼容 `POST {base_url}/anthropic/v1/messages` + `web_search_20250305` 服务端工具，支持独立 `model`（默认 `deepseek-v4-flash`，每次搜索额外消耗一次模型轮次）；只解析结构化 `web_search_tool_result` 块。
- **其他搜索提供方**：兼容 `tavily` / `brave` / `serper` / `searxng`（仅注册 `web_search`，不注册 `web_fetch`）。
- **多查询并发**：`web_search` 支持 `queries`（1–`search_max_queries`，默认 10 条）并发扇出与部分成功返回（显式列出失败查询及原因，仅全部失败才报错），保留单 `query` 兼容。
- **隔离裁剪（`web_digest`）**：超阈值（默认 3000 字符）的搜索候选与长 `web_fetch` 正文先 `redact()` 脱敏并留底到 `out-N`，再经无工具单轮 Micro-Fork 按问题抽取（模型走 `[aux_models].web_digest` / `XSGENT_WEB_DIGEST_MODEL`，未配置跟随主模型）；URL/标题/日期一律由代码按 ID 回填，失败或未缩短自动回退确定性裁剪。
- **可选异步回注（`wait=false`）**：`web_search` 与 `web_fetch` 默认 `wait=true` 同步返回；显式传 `wait=false` 时立即返回 `job_id`（`web-N`）与 `status: "running"`，完成后经 `InboxEnvelope(kind="web_result")` 热注入回发起方信箱（Trunk 回 Trunk、子分支仅回自身信箱；回合收尾时自动等待在飞任务；失败必回注并按 `request_id` 隔离过期回合结果；受 `max_inflight_async` 限制）。

```toml
# ~/.xsgent/config.toml
[web_search]
provider = "deepseek"              # deepseek | deepseek-official | tavily | brave | serper | searxng
# source = "default"               # 可选：复用指定模型来源的密钥/端点 origin
# api_key = "sk-..."               # 也可用 DEEPSEEK_API_KEY / TAVILY_API_KEY / BRAVE_SEARCH_API_KEY / SERPER_API_KEY
# base_url = "https://api.deepseek.com"  # deepseek-official 默认 https://api.deepseek.com/anthropic/v1；searxng 必填
# fetch_base_url = ""              # 可选：覆盖 Fetch API 地址
# model = "deepseek-v4-flash"      # 仅 deepseek-official 生效，与聊天模型独立
# max_tokens = 4096                # 仅 deepseek-official（1–32768）
# max_uses = 5                     # 仅 deepseek-official（1–20）
max_results = 5                    # 1–50（单次工具调用上限仍为 10）
search_max_queries = 10            # 1–10
timeout_seconds = 20               # 0 < t <= 120
requests_per_second = 5            # 仅 deepseek Search API（1–50）
send_original_question = false     # 默认关闭；开启后仅 depth==0 真实用户回合先脱敏再截前 128 字发送
fetch = true                       # 是否注册 web_fetch（仅 deepseek / deepseek-official）
fetch_max_chars = 200000           # 1000–1000000
digest = true                      # 是否启用 web_digest Micro-Fork 隔离裁剪
digest_threshold_chars = 3000      # 500–50000
max_inflight_async = 3             # wait=false 单会话在飞上限（1–10）
# enabled = true                   # 设 false 可强制关闭自动启用

[aux_models]
# web_digest = "deepseek-chat"     # 可选：隔离裁剪模型（未配跟随主模型）
# auto_review = "deepseek-chat"    # 可选：auto 预设的 LLM 评审器模型（未配跟随主模型）

[auto_review]
# enabled = false                  # 实验性 auto 预设的 LLM 评审器；默认关闭
# timeout_seconds = 15             # 评审超时（1–60 秒），失败按 fail-closed 拒绝
```

环境变量遵循 `XSGENT_WEB_SEARCH_<UPPER>`（如 `PROVIDER`、`API_KEY`、`SOURCE`、`BASE_URL`、`FETCH_BASE_URL`、`MODEL`、`MAX_TOKENS`、`MAX_USES`、`MAX_RESULTS`、`MAX_QUERIES`、`REQUESTS_PER_SECOND`、`SEND_ORIGINAL_QUESTION`、`FETCH`、`FETCH_MAX_CHARS`、`DIGEST`、`DIGEST_THRESHOLD_CHARS`、`MAX_INFLIGHT_ASYNC`、`ENABLED`、`TIMEOUT_SECONDS`），另兼容 `DEEPSEEK_SEARCH_BASE_URL`（仅 `deepseek-official`）与 `XSGENT_WEB_DIGEST_MODEL`。所有 provider 均禁止自动跟随 3xx 重定向，错误消息不泄露原始响应体，外部内容固定附加不可信提示。实现见[决策 0025](decisions/0025-web-search.md) 与 [决策 0034](decisions/0034-deepseek-official-web.md)。

## 开发者增量验证

### 本地增量测试

`uv sync --locked` 会安装开发依赖 pytest-testmon。在仓库根目录执行，默认 pytest 和 CI 仍跑全量。

```bash
uv run pytest --testmon        # 首次全量建立依赖记录，之后按上次执行过的 Python 代码筛选
uv run pytest --lf             # 重跑上次失败项，无失败记录时默认全跑
uv run pytest --no-testmon     # 临时全量，保留 testmon 缓存，不更新依赖记录
uv run pytest -q               # 提交或提 PR 前全量兜底，与 CI 一致

# 切分支、改 tests/conftest.py、pytest 配置或依赖后，等测试进程退出再重建
uv sync --locked
rm -f .testmondata .testmondata-{wal,shm,journal}  # Bash
uv run pytest --testmon
```

日常改 Python 后跑第一条即可。testmon 按运行时依赖筛选，不能保证覆盖所有受影响测试。
全局 fixture、收集阶段的动态导入、环境变量（如 `XSGENT_HOME`）、外部数据和子进程都可能漏选。
改 `src/xsgent/web/static/` 下的 JS、配置或其他文件输入时直接全跑。分层守卫通过 AST 读取源码，
涉及分层的改动仍须单跑 `uv run pytest -q tests/test_layering.py`。
覆盖率统计请单独全量运行，避免 `--cov` 或 `coverage run` 干扰 testmon 的依赖采集。


### 更新中心（三渠道）
点击 Web 版本号，可手动检查 Stable（默认）、签名 Preview 或官方 Source 分支。Source 渠道支持先查询远端分支列表并选择目标分支，且可在 `GitHub API` 与不占 REST API 限额的 `git ls-remote` 之间切换检查途径；遇到 GitHub API 限流（HTTP 403/429）时会提示配额重置时间。Preview 仅在人工生成并发布后出现。Source 需明确确认未经签名的风险，不提供使用后数据无损回滚保证。旧受管 Supervisor 必须先依照 [0046](designs/0046-release-distribution-and-self-update-PLAN.md) 使用正式签名发行刷新，不能用未验签的源码覆盖；部署非 `master` 分支需监督器声明 `XSGENT_UPDATE_DEV_BRANCHES=branch-v1`。源码工作树只查状态，停止服务后手动同步；受管模式才支持独立目录一键部署并重启。

#### CLI / Web 同一更新中心（受管 Linux，0049）

使用已签名且具备新版 bootstrap 与 rpc-v1 安装收据的受管 Linux 安装；
运行中的 Web 服务是唯一控制面，CLI 不另外启动更新器。

```bash
xsgent update                          # TTY 交互菜单；非 TTY 查询状态
xsgent update status --json            # 服务离线则本地只读快照
xsgent update branches --source git_ls_remote  # 查询远端可用源码分支（不占 API 限额）
xsgent update check --channel stable   # 退出 10：有新版本；0：无更新
xsgent update check --channel source --branch master --source git_ls_remote
xsgent update install --channel stable --yes --wait
xsgent update install --channel source --branch <branch> --source git_ls_remote --yes --allow-unverified-dev --wait
xsgent update wait --operation-id <ID>
xsgent update cancel --operation-id <ID> --yes
xsgent update rollback --yes --wait
```

自定义 Web 端口可用 `--url http://127.0.0.1:5080`；仅接受本机回环，
先验证服务身份再连接认证 RPC。Source 必须显式确认未签名风险，
客户端从不自动重试写操作；Ctrl+C 或等待超时仅结束本地观察，
后台事务继续，另用 cancel 才能请求取消。切换后不允许取消。
旧固定 bootstrap 不会经 Python wheel 更新自动替换；请依照
[0046](designs/0046-release-distribution-and-self-update-PLAN.md) 验签刷新固定文件并安装
声明 rpc-v1 的版本，不得手工修改收据绕过限制。未迁移前继续使用 Web 更新。
源码已接入，正式签名包与真实跨版本升级、回滚仍须单独验收。


### 性能基准（v0.37.1）

可用 `uv run python scripts/bench_io_memory.py --rows 20000 --redact-iters 2000 --json` 运行纯本地合成基准，无需模型凭据，不产生 API 费用。报告逐行解析、合成日志实际命中、脱敏吞吐和事件循环抖动。审计大包继续经导出中心分阶段落盘及手动下载，不新增整体限额；结果仍受磁盘资源及显式选择规则约束。

### Web 评测 Session

在左侧 Project/会话树下方点击「评测」，在中央标签中打开独立评测 Session，
不关闭或修改普通聊天会话。源码安装及自 v0.39.1 起的 Python wheel（含 Linux 受管安装）
可选择免费严格预检（全部 46 个内置题目）、免费模拟配对或真实模型试点（12 次）。
题库可选「通用 E1」、「C++ 工程专项」与「日志与系统排障」，各自固定十题、双策略、三重复共 60 次；
排障专项使用单 Agent 对照只读子代理，不要求构建/测试回执，不修改工作区。
旧 E1 题组与预算不变，C++ 任务单独结算、导出和比较。原先 v0.39.0 wheel 缺少评测器，请更新完整安装产物。
不需要克隆第二个仓库或启动第二个 Web。仍须在服务 PATH 中提供 Git、CMake、C++ 编译器等
测试任务依赖；缺失时报明确失败，不静默跳过。冻结的 Windows 桌面 EXE 不在本次验收范围。

打包只收入 Git 已跟踪的评测器、合成夹具及冻结文件清单，不收入本地未跟踪的题库草稿、
原始审计与结果。安装包更新仍由既有签名流程保护；运行时检查 wheel RECORD 的 SHA-256、
实际安装文件集合、冻结评测清单与版本，生成独立安装产物身份摘要，并与真正执行评测子的
会话元数据匹配。该摘要不是 Git SHA，也不是替代发布签名或防同用户篡改的安全边界；
依赖环境仍需单独控制。源码和安装产物不能直接混为同一实验基线。

真实模式必须选择已有 USD 定价的明确模型及推理档位，填写单次、试点和完整计划的
费用/Token 门禁，确认将消耗 API 或 Coding Plan 额度。USD 只是本地已知计量估算；
订阅的真实剩余额度不可由该面板推断，单次请求/尝试可能越过累计门禁，
应另设供应商独立限额。完整计划预算不是续跑授权，试点完成后需再次点击确认。
务必在可信独立评测主机/账户运行：判题器执行候选代码，环境清洗并不等于 OS 强隔离。
评测仅使用内置合成任务和独立临时工作区，复制必要模型配置，不复制真实会话；
外部扩展/额外目录受既有真实评测门禁限制。

评测 Session 使用现有 paired runner 和逐次原子 ledger，不是新的编排器；一台主机同一
数据根仅一个评测写者。切换标签、刷新只重读持久记录；手动「暂停评测」在当前尝试真实
结算后停止派发，安全暂停可明确续跑。关闭 Web 服务时先尝试暂停结算，无法结算则中断、
保留待核对证据，不自动启动或续跑，未知扣费须用户人工核对方能新建真实评测。
源码同步与评测准入互斥。已知费用、Token 与成功率按覆盖量显示，模拟结果明确标注合成。
v0.39.2 将预算分组展示、提供具体校验提示、标明阶段进度与中断待核对状态。
v0.40.0 可在评测记录中一键导出已停止记录的脱敏 JSON（含版本、日期、模型、逐次结果、
预算及计量覆盖；不含原始输出、凭据和 provider 配置），保留本机 Magpie USD 定价与用户显式覆盖；
真实试点采用确认后冻结的价格，定价变化禁止继续派发。删除评测需二次确认；真实中断须核对扣费，
运行中不允许删除，删除后旧操作 ID 不再重用，残留文件会在读取时清理。
v0.41.0 修订了 E1 题目和策略指纹：旧试点不能续跑拼接。真实评测导出附带脱敏策略合规、预算等待/逻辑模型流与计量证据；独立工作树核验与因果关键路径尚未闭环，未知不标为通过。
本机记录位于 XSGENT_HOME 的 evaluations 下，不自动外发。CLI 仍可使用
[evals/README.md](../evals/README.md) 的原有入口。

### 本地离线诊断与执行时间轴（v0.38.0）

```bash
xsgent audit inspect context --session SESSION_ID --format json
xsgent audit inspect calls --session SESSION_ID --format text
xsgent audit bundle --session SESSION_ID --execution-trace --out audit.zip
```

Web 导出中心亦可勾选「执行时间轴（Perfetto）」，默认关闭。解压后在本地查看器打开 `traces/execution_trace.chrome.json`；不会自动上传。独立会话以相对墙钟派生时间表示，不可据此认定跨会话同时发生。费用默认不导出；显式 `--include-cost` 时按已知配置估价，未知写价和不明物理 attempt 费用不冒充已知。context 中最后一次已观测输入与累计输入是不同量纲，局部折叠和前缀候选不等于实际服务商缓存未命中。新版 calls 单列实际传输观测及估价覆盖率（无法证实完整物理账本时保持未知），context 使用进程级密钥 HMAC 比较实际出站 HTTP JSON 结构，不是服务商实际命中证明。Trace 逐会话投影、流式聚合到归档，不宣称单会话或 dry-run 常量内存。

### 真实评测版本隔离

自 v0.43.3 起，同模型对照在独立评测进程锁定子分支模型，IPC、交接与租约写入独立运行时目录；判题仍检查工作区完整性。预算准入拒绝或未知结算不视为模型能力失败，非合规策略不可判定胜出。旧试点须创建新评测，不能续跑混用指纹。正式安装包使用校验过的产物摘要而非伪造 Git SHA。
