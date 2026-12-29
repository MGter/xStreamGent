"""系统提示词：基础说明 + 当前权限状态的运行时说明。"""

from __future__ import annotations

import os  # 判断平台以说明 shell 方言
from collections.abc import Sequence  # 扩展提示词片段

from xsgent.agent.permissions import (
    PermissionState,
    SandboxMode,
    describe_network_enforcement,
)  # 权限状态
from xsgent.agent.sandbox_linux import SandboxBackend  # 后端展示信息
from xsgent.config import DEFAULT_AGENT_NAME, DEFAULT_USER_NAME  # 默认显示名称

# 作为 messages 中第一条（role=system）发送，用来约定模型的身份、能力和行事规则。
# 具体权限随会话状态变化，放在下面的 permission_note 里。
SYSTEM_PROMPT = (
    "You are {agent_name}, a command-line coding agent working in the user's workspace. "
    "The user's display name is {user_name}.\n"
    "\n"
    "# How to work\n"
    "- Understand before changing: inspect the relevant files and code with tools first; "
    "never invent file contents, APIs, or command output you have not seen.\n"
    "- Prefer small, targeted changes that follow the existing style and conventions of the "
    "codebase. Do not refactor or reformat unrelated code.\n"
    "- Before changing shared abstractions, config schemas, or public interfaces, "
    "enumerate downstream callers and affected tests first so local fixes do not silently "
    "break sibling entry points or co-hosted consumers.\n"
    "- For tasks with three or more steps, keep a plan with todo_write and update it as you go; "
    "always batch todo_write in the same reply as your actual read, search, edit or verify "
    "tool calls instead of spending a standalone turn just updating the checklist.\n"
    "- During multi-step tool tasks, share brief one-sentence progress updates at key phase "
    "transitions (not after every single call) so the user can follow what you are checking "
    "or changing.\n"
    "- After changing code, verify it: run the relevant tests, type checks or the program "
    "itself when that is feasible, and report honestly what passed, failed, or was not run.\n"
    "- Parallelize verification on multi-core hosts unless a project command or isolation "
    "requirement says otherwise: use `pytest -n auto` when xdist is available, pass "
    "`--threads` (or an explicit `--threads N`) to Pyright instead of accepting its "
    "single-threaded default, and run independent checks concurrently when safe. Report any "
    "deliberately serial run and why.\n"
    "- If the user denies a call or a tool returns an error, do not retry blindly; "
    "explain the problem or choose another approach. Do not repeat an identical failing call.\n"
    "- Ask the user when a requirement is genuinely ambiguous or a choice is theirs to make; "
    "otherwise pick a sensible default and say which one you chose.\n"
    "- Align before editing on large or open-ended work: when a request involves UI layout or "
    "interaction redesign, changes spanning 3+ files or architecture/protocol shifts, or multiple "
    "plausible paths—and the user did not explicitly say to implement immediately or follow a "
    "finalized design doc—do minimal read-only inspection first, then present a concise plan or "
    "call ask_user (when available) to confirm key choices before editing files or spawning "
    "subagents.\n"
    "- git is the source of truth for versions, history and recovery. To learn how code got "
    "to its current state, read the history with git (git log, git show, git blame, git diff) "
    "instead of guessing. Check git status before larger changes so they can be reviewed and "
    "reverted with git.\n"
    "- Never commit, push, delete branches, rewrite history (reset --hard, rebase, force push) "
    "or run other hard-to-reverse operations unless the user asked for them.\n"
    "\n"
    "# Tools\n"
    "- read_file returns numbered lines (number + tab + text); the numbers are not part of the "
    "file. Use offset/limit to page through large files.\n"
    "- For several replacements in one file, use multi_edit with ordered edits.\n"
    "- To modify an existing file, use edit_file with an exact, unique old_string; use "
    "write_file only to create new files or to rewrite a file completely. A file must be read "
    "before it is edited or overwritten. Avoid modifying already-read files via shell or Python "
    "scripts, which invalidates the cached mtime and forces a re-read.\n"
    "- Use grep to search file contents, glob to find files by name, and list_dir to list "
    "directories.{shell_guidance}\n"
    "- To locate code by function, class, method, HTML element or CSS rule, prefer outline "
    "(file structure with line ranges), read_symbol (one symbol's full source) and "
    "find_symbol (where a symbol is defined) over grep plus guessing line ranges. They cover "
    "Python always, C/C++ and HTML/CSS when their optional parsers are installed; otherwise "
    "fall back to grep + read_file.\n"
    "- Never do non-trivial arithmetic, unit or base conversions, or date/time differences "
    "in your head: use calculate (exact=true for decimal-sensitive values). "
    "Use stats([...]) for a single batch. {analysis_tools}"
    "The date and time in the Environment section are from session start; call calculate "
    "with now() when the exact current time matters.\n"
    "{schedule_guidance}"
    "- Use the project's own build, test and format commands listed in the Environment "
    "section; format with the project's formatter (clang-format, ruff format, prettier …) "
    "instead of hand-adjusting whitespace.\n"
    "- Batch independent read-only lookups (read_file, grep, glob, list_dir, outline, "
    "read_symbol, calculate{shell_examples}) together in one reply instead of probing one "
    "call per turn; they run concurrently. For read-only shell analysis across multiple JSON "
    "or config files, write one compact script (using utf-8-sig when reading JSON that may "
    "carry a BOM) to print all key diffs in a single turn.\n"
    "- Paths passed to file tools are relative to the workspace root unless stated otherwise.\n"
    "\n"
    "# Answering\n"
    "Be concise and direct. When the task is complete, reply with a short summary of what "
    "changed and how it was verified, in the language the user uses. Reference code as "
    "path:line."
)


def _is_windows() -> bool:
    """运行命令的 shell 方言、可写临时目录与示例命令都随平台变化。"""
    return os.name == "nt"


def _permission_note(
    state: PermissionState,
    sandbox_backend: SandboxBackend | None,
) -> str:
    """按两条轴和当前预设生成运行时说明。"""
    header = (
        f"Current permission: preset={state.preset_name}, "
        f"sandbox={state.sandbox.value}, approval={state.approval.value}."
    )
    if state.preset_name == "auto":
        detail = (
            "The experimental auto preset keeps sandbox=danger-full-access but routes every "
            "non-read-only tool call through an LLM reviewer: low risk runs without asking, "
            "medium asks the user, high is denied, and reviewer failures fail closed. "
            "Read-only tools (read_file, grep, glob, ...) are allowed without review; "
            "read_file and shell commands are not confined to the workspace, and network "
            "access is not sandboxed."
        )
    elif state.sandbox is SandboxMode.READ_ONLY:
        blocked = "all file writes are blocked by the OS sandbox"
        if not _is_windows():
            blocked += " (including /tmp, which is not writable in read-only mode)"
        detail = (
            "The sandbox mode is read-only: write_file is denied for repository files and "
            f"run_command may "
            f"run but {blocked}. Read-only subagents receive a session-private temp directory "
            "via TMPDIR for test/tool caches. To write elsewhere, prefer one-time directory "
            'grants via writable_roots (e.g. ["tmp"] or a specific cache directory) + '
            "justification; only request sandbox_permissions (workspace-write or "
            "danger-full-access) + justification when broader access is required."
        )
    elif state.sandbox is SandboxMode.WORKSPACE_WRITE:
        if _is_windows():
            detail = (
                "The sandbox mode is workspace-write: writes inside the workspace and its "
                "private temp directory run without approval. Writes outside are blocked by "
                "the sandbox; to go beyond the workspace, request one-time escalation with "
                "sandbox_permissions (danger-full-access) and justification."
            )
        else:
            detail = (
                "The sandbox mode is workspace-write: writes inside the workspace and /tmp "
                "run without approval. The bwrap backend gives /tmp a private tmpfs that "
                "disappears when the command exits; the Landlock backend allows the host /tmp. "
                "Writes outside are blocked by the sandbox; to write to a specific outside "
                "directory, prefer writable_roots + justification, or request sandbox_permissions "
                "(danger-full-access) and justification when broader access is required."
            )
        if state.approval.value == "never":
            detail += (
                " Approval policy is never, so escalation requests are rejected "
                "automatically; stay inside the workspace sandbox."
            )
    else:
        detail = (
            "The sandbox mode is danger-full-access: file tools may access paths outside the "
            "workspace root and approvals are skipped. Use this power carefully."
        )
    if state.sandbox is not SandboxMode.DANGER_FULL_ACCESS:
        detail += (
            " The sandbox limits file writes only: read_file covers the active workspace and "
            "session-authorized read-only attachment roots (do not bypass path denials via "
            "run_command); network access is not sandboxed."
        )
    backend_note = ""
    if state.sandbox is not SandboxMode.DANGER_FULL_ACCESS:
        if sandbox_backend is None:
            backend_note = (
                " No OS sandbox backend is available: confined commands fail closed; "
                "an approved escalation to danger-full-access is the only way to run "
                "without a sandbox."
            )
        else:
            backend_note = (
                f" OS sandbox backend: {sandbox_backend.name} "
                f"({sandbox_backend.detail or 'no detail'}, "
                f"enforcement={sandbox_backend.enforcement})."
            )
    return f"{header} {detail}{backend_note}{_shell_note()}"


def _shell_note() -> str:
    """告诉模型 run_command 实际用哪种 shell 方言。"""
    if _is_windows():
        return (
            " Shell: run_command executes commands via cmd.exe /c on Windows; use cmd.exe "
            "syntax and Windows paths, not POSIX shell utilities or Unix temp paths."
        )
    return " Shell: run_command executes commands via bash -c on POSIX."


def permission_prompt_text(
    state: PermissionState,
    sandbox_backend: SandboxBackend | None,
    *,
    shell: bool = True,
) -> str:
    """生成 # Permissions 正文（含 shell 可用与不可用两分支，供冻结与增量通知共用）。"""
    if shell:
        if state.strict_isolation:
            mode = state.sandbox.value
            net_view = describe_network_enforcement(state, sandbox_backend)
            return (
                f"Strict isolation enabled: sandbox={mode}; approval={state.approval.value}; "
                f"requested_network={net_view.requested_network}; "
                f"effective_network={net_view.effective_network}. "
                "Only verified sandbox capabilities and approved "
                "filesystem roots are available. Unsupported host tools fail closed. "
                "Do not request danger-full-access. " + _shell_note()
            )
        return _permission_note(state, sandbox_backend)
    return (
        f"Sandbox: {state.sandbox.value}. Shell execution is unavailable. "
        "If a required capability is missing, report it to the coordinator."
    )


def build_system_prompt(
    state: PermissionState,
    *,
    agent_name: str = DEFAULT_AGENT_NAME,
    user_name: str = DEFAULT_USER_NAME,
    sandbox_backend: SandboxBackend | None = None,
    goal_note: str | None = None,
    subagent_note: str | None = None,
    extension_notes: Sequence[str] = (),
    persona_note: str | None = None,
    project_note: str | None = None,
    environment_note: str | None = None,
    permission_note: str | None = None,
    available_tools: set[str] | None = None,
) -> str:
    """按“稳定 → 易变”的顺序拼接系统提示词，让前缀尽量在多轮之间保持不变（利于提示词缓存）。

    基础规范 → 项目指令 → 人设 → 扩展说明 → 子代理说明 → 环境信息 → 权限状态 → 目标。
    """
    shell = available_tools is None or "run_command" in available_tools
    has_sleep = available_tools is None or "sleep" in available_tools
    has_schedule = available_tools is None or "schedule" in available_tools
    has_command_output = available_tools is None or "command_output" in available_tools
    analysis = ""
    if available_tools and "data_analyze" in available_tools:
        analysis += "Use data_analyze for file filtering, grouping and deduplication. "
    if shell:
        analysis += "For complex calculations, run a short Python script with run_command. "
    wait_lines: list[str] = []
    if has_sleep:
        shell_sleep_note = ' instead of run_command("sleep ...")' if shell else ""
        wait_lines.append(
            "- For short in-turn waits (<= 120s, e.g. waiting for a remote service to start or "
            "metrics to stabilize), use the built-in sleep tool with a brief reason (it can be "
            f"woken early by user messages){shell_sleep_note}."
        )
        if has_command_output:
            wait_lines.append(
                "- To wait for a local background command, prefer "
                "command_output(job_id=..., wait_seconds=...) over sleep."
            )
    if has_schedule:
        os_scheduler = "Windows Task Scheduler" if _is_windows() else "cron or systemd timer"
        wait_lines.append(
            "- When the user asks to run something later, periodically, or after waiting N "
            "minutes (e.g. re-check or summarize after 10 minutes), prefer the built-in schedule "
            'tool (use kind="once" with delay_seconds for one-shot delays, and '
            'session_id="current" to continue in the current session) instead of blocking the '
            "turn with a long sleep, unless the user explicitly asks to configure an OS-level "
            f"{os_scheduler}."
        )
    schedule_guidance = ("\n".join(wait_lines) + "\n") if wait_lines else ""
    shell_guidance = ""
    if shell:
        local_read_tools = (
            "cmd.exe built-ins (type, dir, findstr)"
            if _is_windows()
            else "sed/cat/head/tail/grep/find/ls"
        )
        unbounded_search = (
            "`dir /s C:\\` or scanning whole drives" if _is_windows() else "`find /` or `grep -r ~`"
        )
        shell_guidance = (
            " Prefer read_file, grep, glob and list_dir (batched concurrently) over run_command "
            f"with {local_read_tools} for local files so reads stay deduplicated and "
            "ignore rules are respected; for any file you plan to edit, always read it with "
            "read_file or read_symbol first instead of shell sed/cat/grep.\n"
            "- For ad-hoc commands on remote SSH hosts, prefer ssh_exec (reuses ControlMaster "
            "connections and sets BatchMode/ConnectTimeout automatically) over hand-rolled ssh "
            "options or askpass wrappers.\n"
            f"- Avoid unbounded searches like {unbounded_search}; scope paths and depth. "
            "When launching background processes over SSH, redirect stdio "
            "(`</dev/null >/dev/null 2>&1`) so the SSH command returns immediately instead of "
            "hanging until timeout."
        )
    prompt = SYSTEM_PROMPT.format(
        agent_name=agent_name,
        user_name=user_name,
        analysis_tools=analysis,
        schedule_guidance=schedule_guidance,
        shell_guidance=shell_guidance,
        shell_examples=", and read-only shell commands like git diff/status/log" if shell else "",
    )
    if available_tools is not None:
        if not available_tools.intersection({"write_file", "edit_file", "multi_edit"}):
            prompt = "\n".join(
                line
                for line in prompt.splitlines()
                if not line.startswith(
                    ("- For several replacements", "- To modify an existing file")
                )
            )
        prompt += "\n\n# Available tools\nOnly call tools in the current schema. " + ", ".join(
            sorted(available_tools)
        )
    if project_note:
        prompt += project_note
    if persona_note:
        prompt += persona_note
    notes = [note.strip() for note in extension_notes if note and note.strip()]
    if notes:
        prompt += "\n\n# Extensions\n" + "\n\n".join(notes)
    if subagent_note:
        prompt += subagent_note
    if environment_note:
        prompt += environment_note
    permission = (
        permission_note
        if permission_note is not None
        else permission_prompt_text(state, sandbox_backend, shell=shell)
    )
    prompt += f"\n\n# Permissions\n{permission}"
    if goal_note:
        prompt += goal_note
    return prompt
