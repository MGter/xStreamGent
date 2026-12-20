# 0009 改名为 xsgent 并统一使用 ~/.xsgent

日期：2026-12-20

## 背景

项目/命令此前沿用了 `gent` 这个名字，运行数据又分散在 XDG 约定的
`~/.config/gent`、`~/.local/share/gent`、`~/.local/state/gent` 三个目录中。
实际使用时容易和项目名 `xStreamGent` 混淆，也不方便像 DSH 的
`~/.dsh` 那样集中管理。

## 决定

### 1. 品牌和入口统一为 xsgent

- Python 包名、源码包目录、命令行脚本统一为 `xsgent`：
  `src/xsgent/`、`xsgent = "xsgent.cli:main"`；所有代码/测试 import 改为 `xsgent`。
- 环境变量统一前缀 `XSGENT_`：`XSGENT_API_KEY`、`XSGENT_BASE_URL`、
  `XSGENT_MODEL`、`XSGENT_MAX_CONTEXT_TOKENS`、`XSGENT_AGENT_NAME`、
  `XSGENT_USER_NAME`；旧 `GENT_*` 不再读取。`OPENAI_API_KEY` /
  `OPENAI_BASE_URL` 仍作为兼容回退。
- 聊天里的默认显示名称保持助手 `xSgent`、用户 `user`；项目标题/目录名
  （`xStreamGent`）和仓库位置不变。

### 2. 所有运行数据放在 ~/.xsgent

- 新增 `config.xsgent_home()`：默认 `~/.xsgent`，可用 `XSGENT_HOME` 覆盖根目录
  （测试/临时环境用）。
- 目录布局：

  ```text
  ~/.xsgent/
  ├── config.toml       # 配置（原 ~/.config/gent/config.toml）
  ├── sessions/         # 会话 JSONL（原 ~/.local/share/gent/sessions/）
  ├── history           # 输入历史（原 ~/.local/state/gent/history）
  ├── venv/             # 安装环境
  └── bin/xsgent        # 安装入口
  ```

- 不再读取 `XDG_CONFIG_HOME` / `XDG_DATA_HOME` / `XDG_STATE_HOME`。
- 会话摘要、`/session`、`/sessions` 等原有行为不变，只是路径改为
  `~/.xsgent/sessions/<id>.jsonl`。

### 3. 安装集中在 ~/.xsgent

- 安装环境创建在 `~/.xsgent/venv`，项目以 editable 方式安装（依赖和入口在
  `~/.xsgent/venv`，源码仍在本仓库，便于研发时立即生效）。
- `~/.xsgent/bin/xsgent` 指向 venv 里的入口；`~/.local/bin/xsgent` 只作为 PATH
  上的符号链接。
- 已有数据迁移：5 个会话文件、`config.toml`、`history` 已移动到 `~/.xsgent/`，
  旧的三个 `gent` 目录已清空删除。旧会话没有标题时仍显示“（未命名）”，下次成功
  对话后自动补标题。

## 影响与兼容性

- 命令行必须用 `xsgent`；原 `gent` 命令/`import gent` 不再可用。
- 环境变量需改用 `XSGENT_*`；配置文件内容键名不变（`api_key`/`base_url`/`model` 等）。
- 旧数据已迁移，当前 `~/.xsgent/sessions` 可见此前的会话；如果用户从其他机器
  复制旧数据，需要手动放到 `~/.xsgent/`。
- 仓库里的开发 `.venv` 也更新为 `xsgent` 的入口，旧 `gent` 元数据已清理。

## 验收记录

- `uv run pytest`（用 `.venv` 开发环境）：168 passed
- `uv run ruff check .`：通过
- `uv run pyright`：0 errors
- `~/.local/bin/xsgent sessions`：能列出从旧目录迁移来的 5 个会话及元数据
