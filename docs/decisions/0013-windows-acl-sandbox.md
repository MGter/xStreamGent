# 0013 Windows ACL 受限令牌沙箱

> **当前能力澄清**：受限令牌、ACL、Job 是兼容写约束的部分强制执行；后续新增明确继承句柄白名单和白名单环境块，严格隔离请求 fail-closed。当前 Windows 定向 CI 与仍需原生验收的项目见[当前状态](../current-status.md)及[0034](../designs/0034-delivery-verification-runtime-audit.md#15-整改补丁复审与收口记录2026-12-29)。

日期：2026-12-21

## 背景

决策 0011 完成了 Windows 平台适配，但沙箱仍只有 Linux 的 bwrap/Landlock 实现，
Windows 上默认预设的 `run_command` 只能 fail-closed。用户要求补上此前建议的 Windows
沙箱部分：受限令牌 + Low 完整性 + NTFS ACL + Job Object，只限制写，不做网络/读隔离；
做完测试后提交。

## 决定

1. **后端与选择**：新增 `agent/sandbox_windows.py`（`WindowsRestrictedTokenProvider`）
   与 `agent/sandbox_windows_exec.py`（helper）。后端名 `windows-acl`，显示详情
   `Low IL + Job`，`enforcement=partial`。`select_sandbox_provider()` 在 Windows 上返回
   该后端，macOS 等平台仍返回 `None`。
2. **helper 包装**：provider 的 `confine()` 校验工作区/额外可写根后把命令包装成
   `python -m xsgent.agent.sandbox_windows_exec --mode ... --workspace ... [--writable ...]
   -- <argv>`。helper 以当前用户运行，负责令牌、ACL、标签、Job 和子进程生命周期；
   初始化失败输出 `xsgent-sandbox: ` 前缀并以 125 退出，被分类为 runner failure。
3. **写限制机制**（每次 `workspace-write` 命令）：
   - 为每个可写根按规范路径派生确定性 capability SID（`S-1-4-x-y`，SHA-256），用
     `SetNamedSecurityInfoW` 补可继承的 Modify ACE（含 DELETE，不含 WRITE_DAC /
     WRITE_OWNER）。ACE 已存在则跳过；工作区/额外根的 ACE 持久保留以便下次复用，避免
     每次遍历整棵目录树。
   - 用 `CreateRestrictedToken` 创建 `WRITE_RESTRICTED | DISABLE_MAX_PRIVILEGE |
     LUA_TOKEN` 受限令牌，restricting SIDs 为 `[登录 SID, Everyone, 各 capability SID]`，
     再用 `SetTokenInformation(TokenIntegrityLevel)` 降为 Low。登录 SID 和 Everyone 是
     保活不变式，缺失会导致 DLL 初始化失败（`0xC0000142`）或进程无法启动。
   - 用 `icacls <root> /setintegritylevel (OI)(CI)Low` 把可写根（工作区、额外可写根、
     每次运行创建的私有临时目录）标为 Low，命令结束后恢复 `(OI)(CI)Medium`。Low
     完整性同时封住“通过父目录 `FILE_DELETE_CHILD` 删除工作区外文件”的绕过。
   - `read-only` 不授予任何可写根和 capability SID，只保留 `[登录 SID, Everyone]` 与
     Low 完整性，命令可跑但写入/删除都失败。
   - 私有临时目录用 `Path.mkdir()` 创建（不用 `tempfile.mkdtemp()`：它带只有 OWNER
     RIGHTS 的受限 ACL，受限令牌的普通访问检查会失败），通过环境块把子进程的
     `TEMP`/`TMP` 指向它，命令结束后删除。
4. **进程生命周期**：`CreateProcessAsUserW` 以挂起方式启动目标命令（继承 helper 的
   std 句柄、Unicode 环境块、cwd=工作区），加入设置了 `KILL_ON_JOB_CLOSE` 的 Job
   Object 后 `ResumeThread` 并等待；退出码原样透传。不使用 `CREATE_NO_WINDOW`
   （受限令牌下会因控制台初始化失败退出）。helper 正常退出时清理标签、临时目录并关闭
   Job；超时被 `taskkill /T /F` 强杀后 Job 随句柄关闭杀掉残留子进程，父进程
   `tools.py` 额外尽力把可写根标签恢复为 Medium。
5. **命令行与失败分类**：helper 对 `[cmd.exe, /d, /s, /c, command]` 特殊构造原始
   命令行（避免 `list2cmdline` 把引号转义成 `\"`），其它 argv 仍用 `list2cmdline`。
   Windows 拒绝方言同时收录中英文；cmd 把重定向失败打到 stdout，所以 Windows 上分类
   使用合并后的输出而不是只看 stderr。
6. **测试**：新增 `tests/test_sandbox_windows.py`（仅 Windows 运行），覆盖后端选择与
   argv 包装、工作区新建/覆盖、越界写入与删除拒绝、read-only、额外可写根、私有临时
   目录与清理、超时终止与标签恢复、helper 失败退出码 125 + 前缀。既有测试同步更新
   平台选择断言。

## 影响与限制

- 只限制写：读取与网络保持调用者原有能力，与项目既有沙箱语义一致。
- enforcement 为 `partial`：硬链接别名、其他带 Low 标签且 Everyone 可写的目录、
  工作区与临时目录重叠等边界仍可能绕过，文档和 UI 会显示“部分强制执行”。
- 工作区会留下一个 capability SID 的持久 ACE（inert，只被本沙箱令牌使用）；完整性
  标签会恢复正常完成后的 Medium。异常强杀可能残留 `%TEMP%\xsgent-sbx-*` 目录。
- 工作区需要具备正常的用户写访问 ACE（用户目录/项目目录通常继承自
  `Authenticated Users` 或用户本身）；仅带 `OWNER RIGHTS` ACE 的目录（如
  `tempfile.mkdtemp` 创建的目录）在受限令牌下无法通过普通检查，需要避免。
- 与 Linux 路径一样，网络不隔离、`read_file` 与 shell 的读取范围不一致。

## 验证

- Windows 本机 `uv run pytest -q`：225 passed, 8 skipped（Windows 沙箱 9 项全部通过；
  8 项跳过为 5 个 Landlock 集成测试、符号链接权限、Linux 探测顺序、macOS-only 断言）。
- `uv run ruff check src tests`：All checks passed。
- `uv run pyright`：0 errors。
- 集成测试实测：工作区内新建/覆盖成功；工作区外写入/删除被拒绝且文件保持不变；
  read-only 写入被拒绝；额外可写根可写；`%TEMP%` 私有目录可写且结束后清理；超时命令
  被终止且标签恢复；helper 初始化失败输出固定前缀并以 125 退出。
