# 0029 Windows 桌面端与 exe 安装包

日期：2026-12-25

## 背景

Windows 上直接跑 `xsgent` 需要装 Python/uv 再敲命令，不适合分发。目标是在 Windows 上
提供双击即用的 exe 安装包：首次点击后在后台挂起本地 Web 服务，再点一次图标能重新打开
界面。参考 MultViewer 的打包思路，但 xStreamGent 的界面本来就是 Web（`xsgent web`），
所以桌面壳只负责“挂服务 + 托盘 + 打开界面”，不需要重写 UI。界面形态上默认用系统
浏览器打开本地 URL，`--window` 可选 WebView2 原生窗口。

## 决定

1. **桌面壳与 Web 服务分离**：`xsgent.desktop` 作为独立壳进程，本地 Web 服务放在另一个
   子进程（同一个 exe 的 `--serve` 模式，开发模式为 `python -m xsgent.desktop --serve`）。
   壳崩溃或关窗口不影响正在跑的回合；壳退出时只停自己拉起（或通过 `state.json` 接管）的
   服务进程。端口优先级：用户指定 > 上次保存 > 5080 > 系统分配空闲端口，只监听
   `127.0.0.1`。健康检查通过访问首页判断是否为 xSgent（401 + 登录页含 `xSgent`），
   绕开系统代理。窗口化 exe 没有控制台，`--serve` 启动时调用
   `xsgent.winconsole.ensure_hidden_console()` 分配隐藏控制台，子进程（git / rg / 命令壳 /
   LSP 等）统一带 `CREATE_NO_WINDOW`，避免每次派生子进程都在桌面弹出黑框。
2. **默认浏览器打开，`--window` 为可选项**：首次启动自动打开
   `http://127.0.0.1:<端口>/?token=<web-token>`，令牌从 `~/.xsgent/web-token` 现读，
   服务端换取 Cookie；托盘菜单提供“打开 xSgent / 复制访问地址 / 重启后台服务 /
   打开数据目录 / 退出”。`--window` 使用 pywebview（WebView2）原生窗口，关闭时隐藏到
   托盘；窗口起不来时退回浏览器模式。`--minimized` 用于开机自启，只挂服务和托盘。
   桌面端 `--serve` 调用 `load_settings(require_model=False)`：首次安装还没有 API key
   时也先启动 Web 界面（日志提示到网页设置里添加模型来源），只有配置本身损坏才退出。
   窗口化 exe 原本的 stdout/stderr 可能按系统代码页（中文 Windows 为 cp936）包装，
   `_ensure_streams` 在 `--serve` 时始终用 UTF-8 重开 `server.log` 并替换 sys.stdout/
   sys.stderr，helper 模式则把已有流 reconfigure 成 UTF-8，避免错误弹窗里的中文乱码。
   服务子进程环境另外设置 `PYTHONUTF8=1`。
3. **单实例**：Windows 命名互斥量 `Local\xsgent-desktop-mutex` 保证只有一个桌面壳；
   再次启动时设置命名事件 `Local\xsgent-desktop-show` 并立即退出，主实例监听线程收到
   后把界面重新打开或唤起窗口。非 Windows 平台退化为直通。
4. **打包形态**：PyInstaller onedir 同时产出窗口化 `xSgent.exe`（桌面壳、`--serve` 服务进程、
   `--sandbox-helper` 沙箱 helper 复用同一入口）与控制台 `xsgent-cli.exe`（等同 `xsgent` 命令，
   供 cmd / PowerShell 调用；Windows 文件名不区分大小写，故加 `-cli` 后缀避免与 `xSgent.exe` 冲突）。
   数据文件用
   `collect_data_files("xsgent")` 收 Web 静态资源、skills 与桌面图标；隐藏导入收集
   uvicorn 子模块；排除 tkinter、textual、pytest、numpy 等无关包。图标由
   `packaging/windows/make_icons.py` 按 `icon.svg` 生成。
5. **NSIS 安装包**：NSIS 3 + MUI2 简体中文，按当前用户安装到
   `%LOCALAPPDATA%\Programs\xSgent`（`RequestExecutionLevel user`，不弹 UAC），组件为
   核心（必需）、桌面快捷方式、开机自动启动（HKCU Run 写入 `--minimized`，新装默认不勾选，
   升级时若已有 Run 项则自动保持勾选）。
   安装/卸载的 `PrepareUpdate` 宏用 `EnumProcesses` + `QueryFullProcessImageNameW` 按归一化后的
   映像路径匹配运行中的进程（当前与注册表旧 `InstallDir` 下的 `xSgent.exe` 和 `xsgent-cli.exe`，
   桌面壳、`--serve` 服务、helper 与 CLI 共用 `_internal` 运行库）；发现运行中实例时交互模式先
   弹窗询问：点“确定”用 `TerminateProcess` 结束并 `WaitForSingleObject` 等待退出后继续，
   点“取消”直接 `Abort` 不执行安装/卸载；静默安装/卸载用 `/SD IDOK` 自动确认；之后等待
   `xSgent.exe` 与 `xsgent-cli.exe` 文件解锁，失败可重试。卸载保留 `%USERPROFILE%\.xsgent` 里的
   配置、会话和令牌。`.nsi` 以 UTF-8 保存，makensis 显式传 `/INPUTCHARSET UTF8`。
6. **冻结后的沙箱 helper**：GUI 子系统 exe 没有控制台，受限令牌下的 cmd.exe 等控制台
   子进程会初始化失败（退出码 5）。`sandbox_windows_exec._ensure_hidden_console()` 在
   frozen 且无控制台时先 `AllocConsole()` 隐藏控制台、保存并恢复调用方重定向的
   std 句柄，再用 `ShowWindow(SW_HIDE)` 隐藏；`confine()` 在 frozen 分支用
   `[sys.executable, "--sandbox-helper", ...]` 替代 `python -m`。
7. **构建脚本用 PowerShell**：`scripts/build-windows.ps1`（UTF-8 BOM）执行
   `uv sync --extra desktop --group packaging` → PyInstaller → makensis，产物在
   `dist\windows\`。脚本开头检测当前 PowerShell 版本并提示升级到 PowerShell 7，
   查找 `pwsh.exe` 的顺序参考 codex（`codex-rs/shell-command/src/powershell.rs`）：
   先 `cmd /C pwsh -NoProfile -Command "$PSHOME"` 拼 `$PSHOME\pwsh.exe`，再 PATH 里的
   `pwsh.exe`，最后 `%ProgramFiles%\PowerShell\7\pwsh.exe`，每个候选都实际执行
   `-NoLogo -NoProfile -Command "Write-Output ok"` 校验；只有 5.1 时给出
   `winget install --id Microsoft.PowerShell --source winget` 与改用 `pwsh -File` 的
   提示，但继续用当前 PowerShell 构建。NSIS 安装程序在 `.onInit` 也做同样探测
   （`SearchPath pwsh.exe` 与默认安装目录），未找到 PowerShell 7 时在安装前弹出提示
   建议升级（`/SD IDOK` 保证静默安装不被阻塞），用户可选取消退出。

## 影响

- 新增可选依赖组 `desktop`（pillow、pystray、pywebview）与打包依赖组 `packaging`
  （pyinstaller），普通 `uv sync` 不引入这些依赖；新增脚本入口 `xsgent-desktop`。
- 桌面端运行数据在 `~/.xsgent/desktop/`（`state.json`、`server.log`、`desktop.log`、
  `webview/`），不污染原有会话与配置。
- 桌面壳默认不弹原生窗口，浏览器标签页即界面；`--window` 在缺少 WebView2 运行时的
  机器上会回退到浏览器。
- 构建机建议使用 PowerShell 7；Windows 自带的 5.1 仍可完成构建，但会看到升级提示。
  安装包在目标机器检测到仅有 Windows PowerShell 5.1 时会在安装前提示升级
  PowerShell 7（不影响继续安装）。
