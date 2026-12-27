"""从真实失败回合脱敏生成 ``evals/tasks/<slug>/`` 回归评测骨架（设计 0010 §9.2）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionStore
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.redact import dry_run_scan, redact_text
from xsgent.app.audit.review import append_review_entry

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _safe_slug(raw: str) -> str:
    cleaned = _SLUG_RE.sub("-", raw.strip().lower()).strip("-_")
    return cleaned[:48] or "audit-regression"


def _extract_turn_prompt(store: SessionStore, session_id: str, turn_id: str | None) -> str:
    """按 ``turn_id`` 定位对应回合的用户提问。

    实际事件顺序是先记录 ``turn/started``，再写入本轮用户消息。
    优先匹配消息自身携带的 ``turn_id``；旧日志缺少该字段时，按 ``turn/started``
    之后的第一条非插话用户消息归属。指定 ``turn_id`` 但找不到时抛出 ``ValueError``。
    """
    if not store.exists(session_id):
        if turn_id:
            raise ValueError(f"找不到会话日志：{session_id}")
        return ""

    first_prompt = ""
    exact_prompt: str | None = None
    in_order_prompts: dict[str, str] = {}
    saw_target_turn = False
    active_turn: str | None = None
    try:
        for raw in store.iter_lines(session_id):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            ev_type = ev.get("type")
            if ev_type == "turn/started":
                active_turn = str(ev.get("turn_id") or "")
                if turn_id and active_turn == turn_id:
                    saw_target_turn = True
            elif ev_type == "message":
                msg = ev.get("message")
                if isinstance(msg, dict) and msg.get("role") == "user":
                    content = msg.get("content")
                    if not isinstance(content, str) or not content.strip():
                        continue
                    text = content.strip()
                    is_interjection = text.startswith("[用户在你工作时补充]")
                    if not first_prompt and not is_interjection:
                        first_prompt = text
                    msg_tid = ev.get("turn_id")
                    if turn_id and msg_tid == turn_id and not is_interjection:
                        exact_prompt = text
                        break
                    if (
                        active_turn
                        and active_turn not in in_order_prompts
                        and not is_interjection
                    ):
                        in_order_prompts[active_turn] = text
    except OSError:
        if turn_id:
            raise ValueError(f"读取会话日志失败：{session_id}") from None

    if turn_id:
        if exact_prompt is not None:
            return exact_prompt
        if turn_id in in_order_prompts:
            return in_order_prompts[turn_id]
        if not saw_target_turn:
            raise ValueError(f"找不到指定回合：{turn_id}")
        raise ValueError(f"指定回合 {turn_id} 未记录对应的用户提问")
    return first_prompt


def generate_eval_skeleton(
    store: SessionStore,
    session_id: str,
    *,
    name: str,
    turn_id: str | None = None,
    out_root: Path | None = None,
    dry_run: bool = False,
    check_command: str | None = None,
    cluster_key: str | None = None,
    definition_version: str | None = None,
    local_simulation: bool = False,
) -> dict[str, Any]:
    """将指定会话（或回合）脱敏转化为可被 ``evals/run.py`` 识别的任务骨架，并回填审核关联。

    当传入 ``check_command`` 时生成可直接执行的回归 ``check.py``；
    否则生成包含 ``EXIT_DRAFT_TODO = 2`` 与 ``provenance.json`` 读取逻辑的待补全骨架，
    供 ``evals/run.py --dry-run`` 清晰识别为 ``draft`` 而非普通失败任务。
    可附带根因簇关联字段（cluster_key + definition_version），供复核后进入 evals/ 闭环。
    """
    slug = _safe_slug(name)
    audit = build_session_audit(store, session_id, include_messages=True)
    ws = audit["session"].get("cwd") or ""

    prompt = _extract_turn_prompt(store, session_id, turn_id)
    if not prompt:
        for item in audit.get("messages") or ():
            msg = item.get("message") if isinstance(item, dict) else None
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    prompt = content.strip()
                    break
    if not prompt:
        prompt = "请根据脱敏后的问题描述完成修复并通过检查。"

    failed_cmds = [
        r
        for r in audit["commands"]["records"]
        if (turn_id is None or r.get("turn_id") == turn_id)
        and r.get("status") in ("failed", "timeout")
    ]
    raw_check_cmd = check_command.strip() if isinstance(check_command, str) else ""
    is_draft = not raw_check_cmd
    payload: dict[str, Any] = {"prompt": prompt, "failed_commands": failed_cmds}
    if raw_check_cmd:
        payload["check_command"] = raw_check_cmd
    report = dry_run_scan(payload, profile="strict", workspace=ws)
    target_dir = (out_root if out_root is not None else Path("evals/tasks")) / slug

    if dry_run:
        return {
            "task_dir": str(target_dir),
            "redaction": report.to_dict(),
            "written": False,
            "draft": is_draft,
        }

    redacted_prompt = redact_text(prompt, profile="strict", workspace=ws)
    redacted_check_cmd = (
        redact_text(raw_check_cmd, profile="strict", workspace=ws) if raw_check_cmd else ""
    )
    check_hint = failed_cmds[0]["command_prefix"] if failed_cmds else "pytest -q"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "files").mkdir(exist_ok=True)
    (target_dir / "solution").mkdir(exist_ok=True)

    task_toml = (
        f'title = "Regression: {slug}"\n'
        f"timeout = 300\n"
        f'tags = ["regression", "to-eval"]\n'
        f'difficulty = "hard"\n'
        f'check = "{{python}} {{task_dir}}/check.py"\n'
        f"prompt = '''\n{redacted_prompt[:2000]}\n'''\n"
    )
    (target_dir / "task.toml").write_text(task_toml, encoding="utf-8")
    (target_dir / "files" / "README.txt").write_text(
        f"请在此放入最小复现初始文件（来源会话 {session_id}）。\n", encoding="utf-8"
    )
    (target_dir / "solution" / "README.txt").write_text(
        "请在此放入参考解文件（覆盖 files/ 后 check.py 须通过）。\n", encoding="utf-8"
    )
    if redacted_check_cmd:
        check_py = (
            '"""由 to-eval 自动生成的回归检查脚本（执行显式验证命令）。"""\n'
            "from __future__ import annotations\n\n"
            "import json\n"
            "import subprocess\n"
            "import sys\n"
            "from pathlib import Path\n\n"
            f"CHECK_COMMAND = {redacted_check_cmd!r}\n\n"
            "def _load_provenance() -> dict:\n"
            "    path = Path(__file__).resolve().parent / 'provenance.json'\n"
            "    if not path.is_file():\n"
            "        return {}\n"
            "    try:\n"
            "        data = json.loads(path.read_text(encoding='utf-8'))\n"
            "        return data if isinstance(data, dict) else {}\n"
            "    except (OSError, json.JSONDecodeError):\n"
            "        return {}\n\n"
            "if __name__ == '__main__':\n"
            "    _ = _load_provenance()\n"
            "    proc = subprocess.run(\n"
            "        CHECK_COMMAND,\n"
            "        shell=True,\n"
            "        cwd=Path.cwd(),\n"
            "        capture_output=True,\n"
            "        text=True,\n"
            "        check=False,\n"
            "    )\n"
            "    if proc.stdout:\n"
            "        sys.stdout.write(proc.stdout)\n"
            "    if proc.stderr:\n"
            "        sys.stderr.write(proc.stderr)\n"
            "    sys.exit(proc.returncode)\n"
        )
    else:
        check_py = (
            '"""自动生成的回归检查脚本骨架：请补充针对最小复现的断言。"""\n'
            "from __future__ import annotations\n\n"
            "import json\n"
            "import sys\n"
            "from pathlib import Path\n\n"
            "EXIT_DRAFT_TODO = 2\n\n"
            f"# 参考原失败命令：{check_hint}\n"
            "def _load_provenance() -> dict:\n"
            "    path = Path(__file__).resolve().parent / 'provenance.json'\n"
            "    if not path.is_file():\n"
            "        return {}\n"
            "    try:\n"
            "        data = json.loads(path.read_text(encoding='utf-8'))\n"
            "        return data if isinstance(data, dict) else {}\n"
            "    except (OSError, json.JSONDecodeError):\n"
            "        return {}\n\n"
            "if __name__ == '__main__':\n"
            "    prov = _load_provenance()\n"
            "    src = prov.get('source_session', 'unknown')\n"
            "    # TODO: 替换成真实最小复现断言后删除下面的 EXIT_DRAFT_TODO 退出逻辑\n"
            "    sys.stderr.write(\n"
            "        f'TODO: 尚未补全回归检查断言（to-eval 骨架，来源会话 {src}）\\n'\n"
            "    )\n"
            "    sys.exit(EXIT_DRAFT_TODO)\n"
        )
    (target_dir / "check.py").write_text(check_py, encoding="utf-8")
    (target_dir / "provenance.json").write_text(
        json.dumps(
            {
                "source_session": session_id,
                "source_turn": turn_id,
                "redaction": report.to_dict(),
                "failed_count": len(failed_cmds),
                "draft": is_draft,
                "check_command": redacted_check_cmd or None,
                "cluster_key": cluster_key,
                "definition_version": definition_version,
                "local_simulation": bool(local_simulation),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    append_review_entry(
        store,
        session_id,
        verdict="actionable",
        reviewer="to-eval",
        note=f"已生成回归评测任务{'骨架' if is_draft else ''}：{slug}",
        tags=["to-eval"],
        linked_eval_task=slug,
    )
    return {
        "task_dir": str(target_dir),
        "redaction": report.to_dict(),
        "written": True,
        "draft": is_draft,
        "eval_id": slug,
        "cluster_key": cluster_key,
        "definition_version": definition_version,
        "local_simulation": bool(local_simulation),
    }


def export_session_to_eval(
    store: SessionStore,
    session_id: str,
    *,
    name: str,
    turn_id: str | None = None,
    out_root: Path | None = None,
    dry_run: bool = False,
    check_command: str | None = None,
    cluster_key: str | None = None,
    definition_version: str | None = None,
    local_simulation: bool = False,
) -> dict[str, Any]:
    """``generate_eval_skeleton`` 的语义化别名，便于外部评测闭环调用。"""
    return generate_eval_skeleton(
        store,
        session_id,
        name=name,
        turn_id=turn_id,
        out_root=out_root,
        dry_run=dry_run,
        check_command=check_command,
        cluster_key=cluster_key,
        definition_version=definition_version,
        local_simulation=local_simulation,
    )
