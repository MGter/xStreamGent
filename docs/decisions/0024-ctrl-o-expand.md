# 0024 类似 Claude Code 的 `(Ctrl+O 展开)` 折叠输出

日期：2026-12-22
状态：已实现
需求：R-0036

## 1. 需求

运行输出里长工具结果以折叠形态展示，像 Claude Code 的 `… +159 lines (ctrl+o to expand)`：
折叠时提示还剩多少行以及快捷键，按 `Ctrl+O` 展开/收起查看完整内容。TUI 与 Web 共用键位设置。

## 2. 交互与实现

- **快捷键**：新增可改键动作 `expand`（默认 `Ctrl+O`，`toggle_expand`）；原“最大化当前面板”默认键改为
  `F8`（设置页仍可重新录制）。`load_keymap()` 会为新增动作避让用户已有自定义键，设置页与 F12 帮助自动展示新动作。
- **TUI**（`tui/widgets.py`、`tui/app.py`、`tui/formatting.py`）：
  - `ToolResultBlock` 折叠时摘要显示 `… +N 行 (Ctrl+O 展开)`；改文件条目默认展开前 120 行，超出时显示
    `… +N 行 (Ctrl+O 展开)`，按 `Ctrl+O` 后使用 `ChangeView.full_lines` 显示完整 diff；点击仍可单独展开/收起。
  - `SystemLine` 的长提示（系统提示词等）也纳入同一个全局开关。
  - `action_toggle_expand` 对当前对话区所有可展开块执行全展开或全收起；处于全展开状态时新到达的结果自动保持展开。
  - `ToolResultBlock` 摘要文案动态读取 `key_label("expand")`，改键后提示同步变化。
- **Web**（`web/transcript.py`、`static/js/chat.js`、`app.js`、`app.css`）：
  - 工具条目额外下发 `hiddenLines`；改文件条目下发 `hiddenLines`，超过默认上限时附带 `fullLines`。
  - 折叠/展开提示同样显示剩余行数与当前快捷键；`Ctrl+O` 遍历所有对话面板，若有收起项则全部展开（按需请求详情、
    长改文件切到完整 diff），否则全部收起；原生 `<details>` 长提示同步打开/关闭。

## 3. 边界

- 行模式（`chat` / `run`）没有全屏交互，不提供 `Ctrl+O`，仍显示“还有 N 行未显示”的文本提示。
- 旧的自定义键位若把原 `maximize` 绑在 `Ctrl+O`，加载时会给 `expand` 另找空闲 F 键以保留用户设置。
- 验证：`tests/test_tui.py` 新增 `test_tui_ctrl_o_expands_and_collapses_all_outputs`，原有最大化测试改用 `F8`；
  `tests/test_change_view.py` 覆盖 `full_lines`/`hidden_lines`。
