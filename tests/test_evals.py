"""评测任务自检：每个任务的检查脚本对参考解通过、对初始文件失败；运行器的统计与对比。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

EVALS_DIR = Path(__file__).resolve().parents[1] / "evals"


def _load_runner() -> Any:
    spec = importlib.util.spec_from_file_location("xsgent_evals_run", EVALS_DIR / "run.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass 需要能按模块名找到自己
    spec.loader.exec_module(module)
    return module


runner = _load_runner()
TASK_IDS = sorted(
    p.name for p in (EVALS_DIR / "tasks").iterdir() if p.is_dir() and not p.name.startswith(".")
)


def test_task_set_size_and_mix() -> None:
    tasks = runner.discover_tasks()
    assert len(tasks) == len(TASK_IDS) >= 10
    c_family = [t for t in tasks if t.id.startswith(("c-", "cpp-"))]
    python = [t for t in tasks if t.id.startswith("py-")]
    assert len(c_family) >= 3 and len(python) >= 5


@pytest.mark.parametrize("task_id", TASK_IDS)
def test_dry_run_validates_task(task_id: str) -> None:
    task = runner.load_task(EVALS_DIR / "tasks" / task_id)
    result = runner.dry_run_task(task)
    if result.skipped:
        pytest.skip(result.skipped)
    assert result.ok, result.problems


def test_load_task_rejects_bad_files(tmp_path: Path) -> None:
    bad = tmp_path / "bad"
    (bad / "files").mkdir(parents=True)
    (bad / "solution").mkdir()
    (bad / "task.toml").write_text('prompt = ""\ncheck = "true"\n', encoding="utf-8")
    with pytest.raises(runner.TaskError, match="prompt"):
        runner.load_task(bad)
    (bad / "task.toml").write_text('prompt = "x"\ncheck = "true"\nextra = 1\n', encoding="utf-8")
    with pytest.raises(runner.TaskError, match="未知字段"):
        runner.load_task(bad)
    (bad / "task.toml").write_text('prompt = "x"\ncheck = "true"\ntimeout = 0\n', encoding="utf-8")
    with pytest.raises(runner.TaskError, match="timeout"):
        runner.load_task(bad)


FAKE_XSGENT = r"""
import json
import sys
from pathlib import Path

args = sys.argv[1:]
cwd = Path(args[args.index("--cwd") + 1])
prompt = args[-1]
assert args[:5] == ["run", "--output-format", "json", "--permission", "workspace-write"], args
assert (cwd / ".git").is_dir()  # 工作区已经 git init 并提交
print(json.dumps({
    "session_id": None,
    "result": "过程……\nANSWER: overwrite",
    "is_error": False,
    "error": None,
    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    "duration_ms": 5,
}))
"""


def test_run_and_compare_with_fake_xsgent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = tmp_path / "fake_xsgent.py"
    fake.write_text(FAKE_XSGENT, encoding="utf-8")
    monkeypatch.setenv("XSGENT_EVAL_CMD", f"{sys.executable} {fake}")
    first = tmp_path / "a.json"
    code = runner.main(["--filter", "c-explain-only", "--repeat", "2", "--output", str(first)])
    assert code == 0
    report = json.loads(first.read_text(encoding="utf-8"))
    assert [r["passed"] for r in report["results"]] == [True, True]
    assert report["summary"]["c-explain-only"]["tokens"] == 120
    assert report["summary"]["__all__"]["pass_rate"] == 1.0
    assert "c-explain-only" in capsys.readouterr().out

    # 构造一个“改动后”的结果：token 降一半、一次失败
    second = tmp_path / "b.json"
    changed = json.loads(first.read_text(encoding="utf-8"))
    for record in changed["results"]:
        record["tokens"]["total_tokens"] = 60
    changed["results"][1]["passed"] = False
    changed.pop("summary")
    second.write_text(json.dumps(changed), encoding="utf-8")
    assert runner.main(["--compare", str(first), str(second)]) == 0
    text = capsys.readouterr().out
    assert "通过 100%→50% (-50)" in text
    assert "token 120→60 -50%" in text


def test_pass_at_k_pass_pow_k_and_cost_compare(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """repeat > 1 时正确计算 pass@k / pass^k 与费用均值并在表格和对比中展示。"""
    old_results = [
        {
            "task": "t1",
            "attempt": 1,
            "passed": True,
            "tokens": {"total_tokens": 100},
            "turns": 2,
            "tool_calls": 3,
            "duration_s": 5.0,
            "cost_usd": 0.02,
        },
        {
            "task": "t1",
            "attempt": 2,
            "passed": False,
            "tokens": {"total_tokens": 120},
            "turns": 3,
            "tool_calls": 4,
            "duration_s": 6.0,
            "cost_usd": 0.04,
        },
    ]
    new_results = [
        {
            "task": "t1",
            "attempt": 1,
            "passed": True,
            "tokens": {"total_tokens": 90},
            "turns": 2,
            "tool_calls": 2,
            "duration_s": 4.0,
            "cost_usd": 0.01,
        },
        {
            "task": "t1",
            "attempt": 2,
            "passed": True,
            "tokens": {"total_tokens": 110},
            "turns": 2,
            "tool_calls": 3,
            "duration_s": 5.0,
            "cost_usd": 0.01,
        },
    ]
    s_old = runner.summarize(old_results)
    assert s_old["t1"]["pass_at_k"] == 1.0
    assert s_old["t1"]["pass_pow_k"] == 0.0
    assert s_old["t1"]["cost"] == pytest.approx(0.03)
    assert s_old["__all__"]["pass_at_k"] == 1.0
    assert s_old["__all__"]["pass_pow_k"] == 0.0

    table = runner.format_table(s_old)
    assert "pass^k" in table and "pass@k" in table and "费用$" in table

    old_f = tmp_path / "old.json"
    new_f = tmp_path / "new.json"
    old_f.write_text(json.dumps({"results": old_results}), encoding="utf-8")
    new_f.write_text(json.dumps({"results": new_results}), encoding="utf-8")
    assert runner.main(["--compare", str(old_f), str(new_f)]) == 0
    out = capsys.readouterr().out
    assert "pass^k 0%→100% (+100)" in out
    assert "pass@k 100%→100% (+0)" in out
    assert "费用$ 0.0300→0.0100 -67%" in out
