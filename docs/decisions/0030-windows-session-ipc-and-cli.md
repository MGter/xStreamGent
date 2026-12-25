# 0030 Windows 会话 IPC 与命令行入口

## 背景

- 会话级在线控制原先只用 Unix Domain Socket（`asyncio.start_unix_server`）。Windows 的
  asyncio 事件循环不实现 `create_unix_connection` / `create_unix_server`，CPython 在 Windows
  上也不暴露 `socket.AF_UNIX`，因此外部 `xsgent agent send|wait|stop` 在 Windows 不可用。
- Windows 安装包只有窗口化的 `xSgent.exe`（GUI 子系统，`console=False`），没有可直接运行的
  `xsgent` 控制台命令。

## 决策

1. **Windows 走命名管道**：`src/xsgent/agent/ipc.py` 按平台选择传输：
   - POSIX 保持 Unix socket：`.xsgent/run/<session_id>.sock`；
   - Windows 使用命名管道 `\\.\pipe\xsgent-<session>-<pid>-<nonce>`，管道名与一次性随机
     `authkey` 写入 `.xsgent/run/<session_id>.pipe`（会话结束删除），`find_active_session_socket`
     在 Windows 上按 `*.pipe` 定位。
   - 服务端用标准库 `multiprocessing.connection.Listener(..., family="AF_PIPE", authkey=...)`
     在后台线程只负责 `accept`，每个连接提交给 `ThreadPoolExecutor` 并发处理，避免长请求
     （如 `agent.wait`）阻塞 `agent.stop`/`status` 或关闭流程；通过
     `asyncio.run_coroutine_threadsafe` 调回事件循环里的 handler，再写回响应。`accept()`
     连续异常时带可中断退避并在达到阈值后停止监听；关闭时先置停止标志并取消在途 future，
     再用独立 daemon 线程发起已认证的空连接唤醒 `accept`（限时等待），防止关闭被挂起。
   - 载荷统一采用 `send_bytes` / `recv_bytes` + UTF-8 JSON（带 16 MiB 上限与 15 秒读取超时），
     完全不使用 `pickle`；`authkey` 仅用于挑战应答认证，描述文件读取时严格校验
     `\\.\pipe\` 前缀与最小 `authkey` 长度。客户端 `call_session_ipc` 在 Windows 上用
     `asyncio.to_thread` 跑同步 `multiprocessing.connection.Client`，带 `poll(timeout)` 超时
     与统一 `HOST_NOT_RUNNING` 错误信封。
2. **安装包增加控制台 CLI**：同一份 PyInstaller onedir 同时产出 `xSgent.exe`（窗口化）与
   `xsgent-cli.exe`（控制台子系统）；`packaging/windows/launcher.py` 优先拦截冻结态内部 helper
   参数（`--sandbox-helper` / `--regex-helper`）交由 `xsgent.desktop.app.main` 处理（确保
   `xsgent-cli.exe` 通过 `sys.executable` 自调用 helper 不会误入 Click CLI），其余再按
   `sys.executable` 文件名分发到 `xsgent.desktop.app.main` 或 `xsgent.cli.main`。安装器卸载时
   删除该 exe；不自动改写用户 PATH，文档给完整路径调用方式，避免截断/污染用户 PATH。
   由于安装包排除了 `textual` 以控制体积，`xsgent-cli.exe tui` 会捕获缺模块错误并给出
   友好提示，引导使用 `chat` / `run` 或桌面端浏览器界面。
3. **提示词随平台变化**：`src/xsgent/prompt.py` 在 Windows 下输出 cmd.exe 方言与
   `%TEMP%` 可写说明、Windows 搜索示例与任务计划程序文案，不再注入 `/tmp`、`bash -c`、
   `sed/cat/...`、`cron/systemd` 等 POSIX 文案；POSIX 保持原提示词。

## 后果与边界

- Windows 上 CLI 入口名为 `xsgent-cli.exe`（不是 `xsgent.exe`，因与 `xSgent.exe` 大小写冲突）；
  在安装目录下可直接用完整路径（如 `%LOCALAPPDATA%\Programs\xSgent\xsgent-cli.exe`）调用。
- Windows IPC 依赖命名管道与 `multiprocessing.connection`；若运行环境无法创建管道，
  会话 IPC 启动失败会按原有 `OSError` 降级（记录 debug 日志），不影响主流程。
- `tests/test_agent_runtime.py` 的 IPC 回环/异常/无宿主测试在两类平台上均运行；
  `tests/test_prompt.py` 覆盖 Windows / POSIX 两套提示词分支。
