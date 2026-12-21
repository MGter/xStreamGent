# 0016 启动横幅、常驻状态与配置化模型选择器

日期：2026-12-21
状态：已实现
背景：对照 Claude Code v2.1.351 的启动界面与配置（devbox 实际安装）梳理出的两项低风险改进。

## 1. 借鉴点

- Claude Code 启动时用紧凑横幅展示版本、模型/路由、目录；输入区常驻当前模型与权限模式
  （`auto mode on (shift+tab to cycle)`），切换入口一眼可见。
- 模型选择由 `settings.json` 的 `modelPicker.options` 驱动：每项有可读 `label`、
  `description` 和实际 `model`，可整体替换内置列表；`/model` 据此展示可选模型。

本次先落两件与现有架构匹配的事：

1. xsgent 行模式 `chat` / `resume` 的紧凑启动横幅 + 空闲提示行；TUI 状态栏补版本与模型标签、
   `#hint` 空闲时展示快捷键。
2. `config.toml` 新增 `[[model_picker]]`；`/model` 展示带说明的模型列表，支持按序号/
   模型名/标签切换，Tab 补全包含配置的模型 id。

**不做**：权限模式快捷键循环（`Shift+Tab`）、`--safe-mode`/`--plain`、模型能力档位
（effort）、hooks、内置模型列表替换；这些留作后续独立项。

## 2. 模型选择器配置

```toml
[[model_picker]]
model = "group/swam[1m]"          # 必填：实际模型 id（非空、≤200 字符）
label = "swarm · routing group"   # 可选：可读标签（≤80 字符，省略时等于 model）
description = "via magpie"        # 可选：一句话说明（≤200 字符）
```

- `config.py` 新增冻结 `ModelOption(model, label, description)`；`Settings.model_picker`
  为按配置顺序排列的 `tuple[ModelOption, ...]`，默认空元组。
- 仅从配置文件读取（与环境变量/CLI 无关）；`[[model_picker]]` 必须为表数组。
- 校验失败抛 `ConfigError` 并带 `model_picker 第 N 项` 定位：`model` 必填且非空字符串、
  走 `normalize_model_name`；`label` 必填非空字符串；`description` 允许空串；两者禁止
  控制字符并限长。
- `find_model_option(settings, model)` 按模型 id 查项（重复取第一项）；
  `model_label(settings, model)` 返回标签（无配置或标签等于 id 时返回模型名）；
  `model_display(settings, model)` 返回 `标签（模型 id）` 或模型名，供横幅/状态栏使用。

## 3. `/model` 与补全

```text
/model                  当前模型、来源与模型显示名；配置了选择器时列出带序号/标签/说明的选项
/model <模型名>         直接指定（原行为不变）
/model <标签>           按选择器标签指定（如 `/model swarm · routing group`）
/model <序号>           按 1 起始的列表序号指定（仅配置了选择器时；越界报可选范围）
/model default          清除会话覆盖，回到全局默认（别名 reset / clear / inherit）
```

- 解析顺序：精确匹配模型 id > 精确匹配标签 > 全数字时按序号（配置了选择器）> 当作普通
  模型名继续走 `normalize_model_name`。非法序号与非法模型名都只提示错误，不改会话状态。
- 切换提示附标签：`会话模型已切换为：<id>（<标签>）`（标签不同时）。
- `_slash_candidates("/model ", settings)` 返回 `default` 加配置的模型 id（去重），行模式
  readline 补全（`_load_input_history(settings)`）与 TUI 补全都使用它。

## 4. 启动横幅与常驻状态

### 4.1 行模式（`chat` / `resume`）

- 启动打印两行紧凑横幅（`TerminalRenderer.banner`，不再逐条打印旧会话/帮助行）：

  ```text
  ▌ xSgent v0.1.0 · 模型 swarm · routing group（group/swam[1m]） · 权限 workspace-write · 沙箱 <后端> · 目录 <cwd>
  ▌ 会话：<id> · 标题：<title>            # 恢复时为 已恢复会话：<id>（N 条消息） · 标题：…
  ```

- 关键警告照常单独输出：危险模式、沙箱后端不可用、仅部分强制执行（`_print_permission_warning`
  新增 `show_backend`，横幅已含后端时不再重复打印 `沙箱后端：…` 信息行）。
- 空闲提示行（`TerminalRenderer.idle_status`）：仅启用状态行（`--no-status` 未关闭、
  真 TTY）时，在每次交互输入前打印一行暗色
  `  · 模型 <display> · 权限 <preset> · 用量 <total> · /model 模型 · /permission 权限 · /help 命令`；
  非 TTY / `--no-status` 不打印（保持管道与现有测试输出干净）。
- `xsgent run` 保持原输出（仅恢复会话时打印旧会话信息），不加横幅/空闲行。

### 4.2 TUI

- 顶部状态栏增加 `xSgent v0.1.0` 前缀，模型用 `model_display` 展示标签与模型 id，仍常驻
  标题、权限、沙箱、累计用量（`refresh_status`）。
- `#hint` 空闲时显示快捷键：`Enter 发送 · ↑↓ 历史 · Ctrl+C 中断 · /model 切换模型 ·
  /permission 切换权限 · /help 命令`；忙碌时仍显示 `生成中…  Ctrl+C 中断当前回合`，回合结束
  恢复（`_set_idle_hint` / `_end_busy`）。
- TUI 启动时不再重复打印 `沙箱后端` 信息行（状态栏已有），其余启动提示保留。

## 5. 文件与验证

- 改动：`src/xsgent/config.py`、`src/xsgent/cli.py`、`src/xsgent/render.py`、
  `src/xsgent/tui/app.py`；测试：`tests/test_config.py`（选择器解析/校验/显示）、
  `tests/test_cli.py`（横幅、空闲提示、`/model` 列表与序号/标签/default、补全）、
  `tests/test_render.py`（横幅/空闲行）、`tests/test_tui.py`（状态栏版本与标签、空闲提示）。
- 验证（Windows）：`pytest` 314 passed / 8 skipped、`ruff check`、`pyright` 0 errors。
- 未做：真实终端下的人工视觉验收（窄终端横幅折行、TUI 状态栏长标签截断）。
