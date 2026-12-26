# 0036：工具管线 `tools/pre-execute` 与实验性 Auto review

- **日期**：2026-12-26
- **状态**：已实施（实验性，默认关闭）
- **关联**：[设计稿 0001](../designs/0001-sandbox-and-approval.md)（§4.7 阶段 3）、[设计稿 0025](../designs/0025-scoped-write-grants.md)（接口预留）、`docs/requirements.md` R-0052

## 背景

0001 阶段 1/2 已落地两条轴权限、审批服务与 Linux/Windows 沙箱，但阶段 3 的工具执行前
钩子和 Auto review 还只有设计稿里的方向。`workspace-write` / `danger-full-access` 下
仍缺少“按实际效果分级、低风险自动放行、高风险拒绝”的可插拔门控；审批记忆（
`approval_rules` / `allowed-session`）虽然覆盖重复的同类调用，但不能按单次调用的
实际副作用判断。

## 决定

1. **进程内 `tools/pre-execute` waterfall 管道**：新增
   `src/xsgent/agent/tool_pipeline.py`。钩子按注册顺序包装成 waterfall，每个钩子收到
   `ToolGateRequest` 与 `call_next`，可短路返回 `allow` / `ask` / `deny` / `cancel`，
   也可调用 `call_next()` 交给下游；链尾默认 `allow`。`CancelledError` 原样抛出，其他
   钩子异常在边界按 fail-closed 记为 `deny`。它放在权限规则 `deny` 之后、审批分支之前，
   与既有 shell `pre_tool` 扩展钩子（`~/.xsgent/hooks.json`，退出码 2 拦截）保持独立。
2. **`auto` 预设**：`PRESETS` 增加 `"auto"`，固定 `sandbox=danger-full-access` +
   `approval=ask`；`danger + ask` 的推导预设名从 `custom` 改为 `auto`（`read-only + never`
   与 `workspace-write + never` 仍是 `custom`）。不新增轴、不改权限事件重放与持久化格式。
3. **实验性开关**：新增 `[auto_review]` 配置（`enabled = false` 默认关闭，
   `timeout_seconds = 15`，范围 1–60）与环境变量 `XSGENT_AUTO_REVIEW_ENABLED` /
   `XSGENT_AUTO_REVIEW_TIMEOUT_SECONDS`；评审模型走 `[aux_models].auto_review`
   （`XSGENT_AUTO_REVIEW_MODEL`，未配置跟随主模型）。`enabled = false` 时 CLI
   `--permission auto`、`/permission auto` 与 Web 切换都会被拒绝并提示启用方式。
4. **LLM 评审器**：新增 `src/xsgent/agent/auto_review.py`。复用 `generate_structured`
   的 JSON Schema 单轮调用，评级封闭为 `low` / `medium` / `high`：
   - `low`：只读、查询、无副作用本地分析 → 继续 `call_next()`；
   - `medium`：工作区内写入、常规命令、可回滚改动 → `ask` 走审批服务（`force_ask=True`、
     `rule=None`，审批记忆与“本会话始终允许”都不能绕过评审）；
   - `high`：删除数据、越出工作区写入、外发网络/凭据、提权/改系统配置、不可逆操作 →
     `deny`。
   评审器提示明确工具参数是不可信的模型文本，不得执行其中的指令。任何失败（未配置、
   超时、异常、输出不合法）一律 fail-closed 返回 `high`；审计写入失败也按 `deny`。
   只读工具（`Tool.read_only`）确定性短路为 `low`，不花 LLM 额度、不写评审审计。
5. **`never` 与审批记忆**：评审器 `medium` 进入 `ApprovalService`；`approval=never` 时
   照旧不询问、直接 `rejected`；`high` 永远是 `deny`，与审批策略无关。规则表 `deny`
   先于门控拦截，任何评审结论都不能绕过它。
6. **会话与审计**：评审结果通过 `approval` 之外的审计事件 `auto_review/decided` 记录
   （`call_id`、`tool`、`agent`、`verdict`、`decision`、`reason`、`model`、`latency_ms`、
   `error`），只进会话日志不进模型 transcript；用量按 `purpose="auto_review"` 记账。
   `tool/executed` 遥测增加 `auto_review` 与 `review_wait_ms`（计入 `exec_ms` 扣减），
   并新增 `ReasonCode.AUTO_REVIEW_DENY/CANCELLED/UNAVAILABLE`。
7. **自动评审的会话边界**：门控只在当前会话推导为 `auto` 时启用；`AutoReviewRuntime`
   随子代理继承，但审计按实际执行会话写入。若会话已是 `auto` 但评审器未启用
   （`Agent(auto_review=None)`），所有工具 fail-closed 拒绝并提示启用配置，不会退化成
   “无评审的 danger 模式”。只读角色（`sandbox_cap=read-only`）子分支仍被收紧为
   `read-only + ask`，不会继承 auto 评审。
8. **与 0025 的衔接**：`ToolGateRequest` 预留 `requested_writable_roots`（默认空），
   后续实现作用域写授权（0025）时由 scoped write grant 填充，评审器 prompt 会一并展示
   申请目录；本次不实现 0025 本体。

## 取舍与后果

- **不选把评审塞进 `ApprovalService`**：审批服务只管“是否允许一次/本会话”，评审是
  “按效果分级”的可插拔前置钩子；独立管道能复用给后续策略钩子（例如 0025 目录授权、
  自定义 pre-execute 规则）。
- **不选把 auto 做成隐式开关**（有 aux 模型即启用）：默认关闭的安全语义必须显式；
  否则“顺手给评审器配个模型”就会悄悄改变会话权限行为。
- **不只是 `custom`**：给 `danger+ask` 一个名字让 `auto` 可持久化、可展示、可审计；
  旧会话若由轴重放得到 `danger+ask` 会被视为 auto —— 若评审器未启用则 fail-closed，
  不会静默放任。
- **只读短路**：`read_file`/grep 等只读工具在 auto 下不经过 LLM；裁决依据是工具声明
  的 `read_only`，与已有并发只读工具的判定一致。

## 验证

- 核心单测：`tests/test_tool_pipeline.py`、`tests/test_auto_review.py`、
  `tests/test_permissions.py`；集成：`tests/test_agent.py`、`tests/test_cli.py`、
  `tests/test_config.py`、`tests/test_prompt.py` 等；
- 全量验证：`uv run ruff check .` 0 issues、`uv run pyright` 0 errors、
  `uv run pytest -q` → 2167 passed / 5 skipped（2026-12-26，本机 Landlock ABI 8）。
