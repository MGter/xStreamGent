"""斜杠命令说明与补全菜单构建（TUI 与 Web 共用，不依赖 Textual / CLI）。"""

from __future__ import annotations

from dataclasses import replace

from xsgent.agent.session import Session
from xsgent.app import commands
from xsgent.app.commands import CompletionContext
from xsgent.app.turns import EFFORT_LABELS, effective_effort
from xsgent.config import Settings

# 以命令表 describe() 为底（覆盖全部命令），再叠加交互界面里更具体的说明与用法
_LEGACY_SLASH_COMMAND_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "/model": ("[序号|名称|default]", "查看或切换当前会话模型"),
    "/permission": ("[预设]", "查看或切换沙箱与审批预设"),
    "/goal": ("[条件|pause|resume|clear]", "设置或管理长任务自动推进目标"),
    "/compact": ("[关注点]", "把较早对话历史压缩成交接摘要"),
    "/session": ("[rename <标题>]", "查看当前会话或修改标题"),
    "/tools": ("", "列出可用工具及当前权限下的策略"),
    "/prompt": ("[reload]", "查看当前会话的系统提示词（reload 清空冻结快照）"),
    "/stats": ("[multi]", "效率统计：实时上下文与阈值告警、审计增量摘要；multi 看近 7 天总览"),
    "/checkpoints": ("", "列出本会话的 git 检查点（每个回合开始前的工作区快照）"),
    "/rewind": ("<#序号>", "把工作区文件恢复到某个回合开始前（恢复前状态另存备份）"),
    "/history": ("", "本会话期间的 git 提交与工作区变化"),
    "/jobs": ("[kill <job-id>]", "后台命令列表（run_command background=true），可结束"),
    "/branch": ("", "查看当前会话分支树、活跃信号与路由日志摘要"),
    "/swarm": (
        "[-n 人数] [--budget TOKENS] [--context clean|summary|fork] <目标>|board",
        "多分支协同快捷预设（默认 context=fork）",
    ),
    "/remote": ("[账号@IP[:目录]|cd|off]", "连接远程工作区（密码可选），连上后可再选目录"),
    "/ssh": ("[账号@主机|local]", "在对话框下方的终端面板里打开 SSH，local 回到工作区终端"),
    "/download": ("[序号|路径]", "把工作区里的文件下载到本机（sz）；不带参数列出对话里提到的文件"),
    "/effort": ("[档位|auto|default]", "查看或设置本会话的思考强度"),
    "/providers": ("[test [id]]", "查看模型来源，或测试它们能不能连通"),
    "/mcp": ("[restart [名字]]", "查看 MCP 服务器状态与工具，或重新连接"),
    "/plugins": ("", "查看插件的启用状态与贡献的 MCP 服务器"),
    "/name": ("[user|agent <名称>]", "查看或修改显示名称（保存为全局默认）"),
    "/clear": ("", "开启新会话（继承权限、名称与模型）"),
    "/help": ("", "在对话区输出完整命令说明"),
    "/exit": ("", "退出 xSgent"),
    "/config": ("", "打开设置页"),
    "/theme": ("[名字]", "查看或切换配色主题"),
    "/copy": ("[N]", "复制最近第 N 条助手回答到剪贴板"),
}

SLASH_COMMAND_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    **{name: (usage, summary) for name, (summary, usage) in commands.describe().items()},
    **_LEGACY_SLASH_COMMAND_DESCRIPTIONS,
}

_PERMISSION_DESCRIPTIONS: dict[str, str] = {
    "read-only": "只读沙箱：禁止写文件，命令写入由内核拦截",
    "workspace-write": "工作区可写：默认安全模式，越界需升权审批",
    "danger-full-access": "完全访问：跳过沙箱与审批（仅限受信任环境）",
}

_REMOTE_SUBCOMMAND_DESCRIPTIONS: dict[str, str] = {
    "cd": "在当前远端机器上更换工作区目录",
    "status": "查看当前远程连接",
    "off": "断开远端，回到本机工作区",
}

_GOAL_SUBCOMMAND_DESCRIPTIONS: dict[str, str] = {
    "clear": "清除当前长任务目标",
    "pause": "暂停目标自动评估与续跑",
    "resume": "恢复已暂停的目标并立即推进",
    "budget": "设置本目标的 Token 预算上限",
}

_NAME_TARGET_DESCRIPTIONS: dict[str, str] = {
    "user": "设置用户的聊天显示名称",
    "agent": "设置助手的聊天显示名称",
}


def build_slash_menu_items(
    line: str,
    settings: Settings | None,
    session: Session | None = None,
    *,
    context: CompletionContext | None = None,
) -> list[tuple[str, str, str]]:
    """根据当前输入构造补全浮层条目：(完整替换值, 左列显示词, 右列说明)。"""
    if not line.startswith("/"):
        return []
    if context is None:
        context = CompletionContext(settings=settings, session=session)
    elif context.session is None and session is not None:
        context = replace(context, session=session)

    extra_commands = context.extensions.commands if context.extensions is not None else None
    slash_commands = commands.names(extra_commands)
    described = commands.describe(extra_commands)
    if " " not in line:
        items: list[tuple[str, str, str]] = []
        for cmd in slash_commands:
            if cmd.startswith(line):
                usage, desc = SLASH_COMMAND_DESCRIPTIONS.get(
                    cmd, (described.get(cmd, ("", ""))[1], described.get(cmd, ("", ""))[0])
                )
                display = f"{cmd} {usage}".strip() if not line[1:] else cmd
                items.append((cmd, display, desc))
        return items

    command, _, rest = line.partition(" ")
    tokens = rest.split()
    if line.endswith(" "):
        token_prefix = ""
        prior_tokens = tokens
    else:
        token_prefix = tokens[-1] if tokens else ""
        prior_tokens = tokens[:-1]
    del prior_tokens  # 命令表按已输入的参数给出下一词候选，多级参数同样适用
    replace_prefix = line[: len(line) - len(token_prefix)]
    effective_context = replace(context, settings=settings) if settings is not None else context
    candidates = [
        cand
        for cand in commands.candidates(replace_prefix, effective_context)
        if cand.startswith(token_prefix)
    ]
    if not candidates:
        return []

    current_model = (
        (session.model or settings.model)
        if (session is not None and settings is not None)
        else (settings.model if settings is not None else "")
    )
    current_perm = session.permission.preset_name if session is not None else ""
    options_by_id = (
        {opt.model: opt for opt in settings.model_picker} if settings is not None else {}
    )

    result: list[tuple[str, str, str]] = []
    for cand in candidates:
        full_value = replace_prefix + cand
        desc = ""
        if command == "/permission":
            desc = _PERMISSION_DESCRIPTIONS.get(cand, "")
            if cand == current_perm:
                desc = f"{desc}（当前）" if desc else "当前预设"
        elif command == "/model":
            if cand == "default":
                default_name = settings.model if settings is not None else "默认"
                desc = f"清除会话覆盖，回到全局默认（{default_name}）"
            elif cand in options_by_id:
                opt = options_by_id[cand]
                label = opt.label if opt.label != opt.model else ""
                parts = [p for p in (label, opt.description) if p]
                desc = " · ".join(parts) if parts else "配置的模型选项"
            else:
                desc = "接口提供的模型"
            if cand == current_model:
                desc = f"{desc}（当前）" if desc else "当前模型"
        elif command == "/effort":
            current_effort = (
                (effective_effort(settings, session) or "auto")
                if (session is not None and settings is not None)
                else "auto"
            )
            if cand == "default":
                default_effort = (
                    (settings.reasoning_effort or "auto") if settings is not None else "auto"
                )
                desc = f"清除会话指定，回到全局默认（{default_effort}）"
            else:
                desc = EFFORT_LABELS.get(cand, cand)
            if cand == current_effort and cand != "default":
                desc = f"{desc}（当前）" if desc else "当前档位"
        elif command == "/goal":
            desc = _GOAL_SUBCOMMAND_DESCRIPTIONS.get(cand, "")
        elif command == "/remote":
            desc = _REMOTE_SUBCOMMAND_DESCRIPTIONS.get(cand, "")
        elif command == "/ssh":
            desc = "回到当前工作区的终端" if cand == "local" else "~/.ssh/config 里的主机"
        elif command == "/name":
            desc = _NAME_TARGET_DESCRIPTIONS.get(cand, "")
        elif command == "/prompt" and cand == "reload":
            desc = "清空冻结快照，下一回合重新读取指令、人设、环境与权限"
        elif command == "/mcp" and cand == "restart":
            desc = "重新连接全部或指定的 MCP 服务器"
        result.append((full_value, cand, desc))
    return result


def slash_suggestion(value: str) -> str | None:
    """输入以 / 开头的命令词时，给出第一个匹配的斜杠命令（完整命令名）。"""
    if not value.startswith("/") or " " in value or "\n" in value:
        return None
    for command in commands.names():
        if command.startswith(value) and command != value:
            return command
    return None
