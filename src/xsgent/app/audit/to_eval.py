"""从真实失败回合脱敏生成 ``evals/tasks/<slug>/`` 回归评测骨架（设计 0010 §9.2）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionStore
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.redact import dry_run_scan, redact_text

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _safe_slug(raw: str) -> str:
    cleaned = _SLUG_RE.sub("-", raw.strip().lower()).strip("-_")
    return cleaned[:48] or "audit-regression"


def generate_eval_skeleton(
    store: SessionStore,
    session_id: str,
    *,
    name: str,
    turn_id: str | None = None,
    out_root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """将指定会话（或回合）脱敏转化为可被 ``evals/run.py`` 识别的任务骨架。"""
    slug = _safe_slug(name)
    audit = build_session_audit(store, session_id, include_messages=True)
    ws = audit["session"].get("cwd") or ""

    # 抽取首个匹配 turn_id 的用户提问（找不到则取首条用户提问）
    prompt = ""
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
    payload = {"prompt": prompt, "failed_commands": failed_cmds}
    report = dry_run_scan(payload, profile="strict", workspace=ws)
    target_dir = (out_root if out_root is not None else Path("evals/tasks")) / slug

    if dry_run:
        return {"task_dir": str(target_dir), "redaction": report.to_dict(), "written": False}

    redacted_prompt = redact_text(prompt, profile="strict", workspace=ws)
    check_hint = failed_cmds[0]["command_prefix"] if failed_cmds else "pytest -q"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "files").mkdir(exist_ok=True)
    (target_dir / "solution").mkdir(exist_ok=True)

    task_toml = (
        f'title = "Regression: {slug}"\n'
        f"timeout = 300\n"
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
    check_py = (
        '"""自动生成的回归检查脚本骨架：请补充针对最小复现的断言。"""\n'
        "from __future__ import annotations\n\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        f"# 参考原失败命令：{check_hint}\n"
        "if __name__ == '__main__':\n"
        "    # TODO: 替换成真实断言\n"
        "    ok = Path('FIXED.flag').is_file()\n"
        "    sys.exit(0 if ok else 1)\n"
    )
    (target_dir / "check.py").write_text(check_py, encoding="utf-8")
    (target_dir / "provenance.json").write_text(
        json.dumps(
            {
                "source_session": session_id,
                "source_turn": turn_id,
                "redaction": report.to_dict(),
                "failed_count": len(failed_cmds),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return {"task_dir": str(target_dir), "redaction": report.to_dict(), "written": True}
