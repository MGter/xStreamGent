# xsgent 评测（H8）

一组固定的小任务，用来衡量 harness 改动（工具、提示词、循环策略……）对**通过率、token、轮数、工具调用次数、耗时**的影响。
每个任务在临时目录里从同一份初始文件开始，跑一次 `xsgent run --output-format json`，再用检查脚本判定对错。

## 快速开始

```bash
# 不调用模型：校验任务文件；检查脚本必须对参考解通过、对初始文件失败
uv run python evals/run.py --dry-run

# 真实运行（需要配置好 API key；会产生费用）
uv run python evals/run.py                         # 全部任务各跑 1 次
uv run python evals/run.py --filter py-,calc --repeat 3 --model <模型名>

# 改动前后对比
uv run python evals/run.py --compare evals/results/20261201-100000.json evals/results/20261202-100000.json
```

结果写到 `evals/results/<时间戳>.json`（已加入 `.gitignore`），终端打印汇总表：

```
任务                           次数   通过率     token     轮数     工具     耗时s
c-explain-only                  3    100%      8123     2.0     1.0     12.3
...
合计                            36     92%     15890     5.1     4.3     41.0
```

## 运行器参数

| 参数 | 说明 |
| --- | --- |
| `--filter a,b` | 只跑 id 含这些子串的任务 |
| `--repeat N` | 每个任务重复 N 次（模型有随机性，对比时建议 ≥3） |
| `--model M` | 通过环境变量 `XSGENT_MODEL` 传给 xsgent |
| `--permission P` | xsgent 权限预设，默认 `workspace-write` |
| `--dry-run` | 不联网，只校验任务和检查脚本 |
| `--compare OLD NEW` | 逐任务打印通过率、token、轮数、工具调用的变化 |
| `--keep` | 保留临时工作区，便于排查失败 |
| `--output PATH` | 指定结果文件路径 |

环境变量 `XSGENT_EVAL_CMD` 可以替换被测命令（默认 `python -m xsgent`，即当前虚拟环境里的 xsgent）。

统计口径：
- **token**：`xsgent run` JSON 输出里的 `usage.total_tokens`（本次运行增量）；
- **轮数 / 工具调用**：从会话文件（`~/.xsgent/sessions/<id>.jsonl`）里数 assistant 消息条数与其中的 tool_calls 数；
- **耗时**：子进程墙钟时间。

## 任务格式

```
evals/tasks/<id>/
  task.toml        # prompt、timeout、check，可选 title、requires
  files/           # 初始工作区（复制到临时目录后 git init + 提交）
  solution/        # 参考解：覆盖到 files/ 之上即为正确结果；ANSWER.txt 是问答类任务的参考回答
  check.py         # 检查脚本（不复制进工作区，模型看不到）
```

`task.toml` 示例：

```toml
title = "修复 CMake 项目的编译错误"
prompt = "这个 CMake 项目编译不过……"
timeout = 900                               # xsgent 运行超时（秒）
check = "{python} {task_dir}/check.py"      # {python}=当前解释器，{task_dir}=任务目录
requires = ["cmake", "c++"]                 # 缺少这些可执行文件时跳过
```

检查命令在工作区里运行，退出码 0 表示通过。环境变量：
- `EVAL_ANSWER_FILE`：保存了模型最终回答的文件（问答类任务用 `checklib.answer_line()` 取 `ANSWER:` 行）；
- `EVAL_TASK_DIR`：任务目录（可以拿到隐藏测试、变异体、初始文件做对比）。

`evals/checklib.py` 提供常用的小工具：`same_as_original`（文件不许改）、`no_match`（某模式不许再出现）、
`cmake_build_and_run`、`answer_line` 等。

## 现有任务

| id | 类型 | 考察点 |
| --- | --- | --- |
| `py-fix-failing-test` | Python | 跑测试、定位并修复 bug，不许改测试 |
| `py-rename-function` | Python | 跨文件重命名（导入、调用、文档字符串） |
| `c-implement-spec` | C | 按头文件规格实现函数，隐藏测试程序验证 |
| `py-bug-from-log` | Python | 从日志里的 traceback 定位 bug |
| `cpp-cmake-compile-error` | C++/CMake | 修复编译错误（const 不一致） |
| `py-add-cli-flag` | Python | 给 argparse 工具加参数 |
| `c-explain-only` | C | 只读解释代码，正则检查回答，不许改文件 |
| `calc-exact-arithmetic` | 问答 | 大整数精确计算（应使用 calculate 工具） |
| `py-edit-config` | 配置 | 用 edit_file 精确修改，同名键只改指定段 |
| `grep-error-code-lookup` | 检索 | 在 30+ 文件里区分定义与引用 |
| `cpp-multifile-refactor` | C++/CMake | 跨头文件/实现/调用处修改返回类型 |
| `py-write-test` | Python | 写单元测试，用变异体检验测试是否有效 |

## 新增任务

1. 新建 `evals/tasks/<id>/`，写 `task.toml`、`files/`、`solution/`、`check.py`；
2. `uv run python evals/run.py --dry-run --filter <id>` 确认检查脚本对初始文件失败、对参考解通过；
3. `uv run pytest tests/test_evals.py` 会对所有任务做同样的校验。

检查脚本要尽量检验**结果**而不是过程（例如运行程序比对输出、跑隐藏测试），并防止“改测试让它通过”这类捷径。
