# 0028 /name 全局保存与专家的 skill 选择器

日期：2026-12-22
状态：已实现

## 背景

1. `/name user <名字>` 只写当前会话的 `identity/user` 事件，新会话又变回默认的 `user`；
   提示“名称已更新”却没说只对本会话有效。全局名字只有设置页会写（`~/.xsgent/identity.json`）。
2. 专家的默认 skill 要手敲逗号分隔的名字，而且只能用 xsgent 自己目录里的 skill；
   本机其他 agent（Codex、Claude Code 等）装的 skill 用不上。

## 决定

1. `/name` 改完当前会话后，把被改的那一项写进 `identity.json`（另一项保持原样，
   不会把 `--agent-name` 之类的临时名带进去）；会话名没变也照样保存。运行中的 TUI / Web
   随即更新内存里的设置，之后新建的会话不用重启就采用。环境变量
   `XSGENT_USER_NAME` / `XSGENT_AGENT_NAME` 仍然优先，此时会提示。其他已有会话不变。
2. 专家编辑器的“默认 skill”改成多选：TUI 是可筛选的勾选列表，Web 是可筛选的按钮，
   点一下选中、再点取消；已选的排在最前，选了但本机找不到的标“未找到”，方便取消。
3. 候选 = xsgent 自己的 skill（内置 / 用户 / 项目）+ 本机其他 agent 的 skill（来源记为 device）：
   `~/.agents/skills`、`~/.claude/skills`、`~/.codex/skills`，工作区里的 `.agents/skills`、
   `.claude/skills`，以及 `~/.xsgent/skills.json` 里 `extra_dirs` 列出的目录。
4. device skill **只供专家选用**：不进主代理的 Skills 提示词，也不能用 `/<名字>` 调用；
   专家选中后才在它的子代理提示词里加载正文，而且用到时才扫描这些目录。
   与 xsgent 自己的 skill 同名时以自己的为准；自己的被停用时不会改用别人的同名 skill。
5. 新增内置 skill `gdb`（非交互的批处理用法：崩溃、core、附加进程、断点脚本、观察点）
   和内置专家 `cpp-debugger`（全部工具，默认 skill `gdb` + `cpp-build`，只取证不改源码）。
   原来的 `cpp-expert` 仍是只读分析，不能运行命令，所以不给它 gdb。

## 取舍

- 没有把 device skill 直接并入 `discover_skills`：本机可能有上百个，全部列进主提示词会白占上下文，
  其中多数与写代码无关。
- 约定目录写死三个最常见的，其余用 `extra_dirs` 配置，不去猜各家工具的私有路径。
- `parse_frontmatter` 现在跳过缩进行并支持 `>-` / `|` 多行说明（很多第三方 skill 这样写）。

实现：`cli.py`（`/name`）、`persona.py`、`extensions/features.py`、`tui/feature_settings.py`、
`web/hub.py`、`web/static/js/dialogs.js`、`extensions/builtin/skills/gdb/SKILL.md`。
