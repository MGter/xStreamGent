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
    mod_name = "xsgent_evals_run"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, EVALS_DIR / "run.py")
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


def test_null_tokens_no_crash_and_failed_tokens_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """tokens 为 None 时安全打印 — 不崩溃；失败样本的 token 仍计入汇总与 coverage。"""
    fake_script = tmp_path / "fake_null_tok.py"
    fake_script.write_text(
        r"""
import json, sys
print(json.dumps({
    "session_id": None,
    "result": "ANSWER: overwrite",
    "is_error": False,
    "error": None,
    "usage": None,
    "duration_ms": 1,
}))
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XSGENT_EVAL_CMD", f"{sys.executable} {fake_script}")
    out_path = tmp_path / "null_tok.json"
    code = runner.main(
        [
            "--filter",
            "c-explain-only",
            "--temperature",
            "0.2",
            "--seed",
            "99",
            "--output",
            str(out_path),
        ]
    )
    assert code == 0
    stderr = capsys.readouterr().err
    assert "token=—" in stderr
    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["schema_version"] == 2
    assert report["temperature"] == 0.2
    assert report["seed"] == 99
    assert "harness_fingerprint" in report
    assert "price_snapshot" in report
    assert report["results"][0]["tokens"] is None
    assert report["summary"]["__all__"]["usage_coverage"] == 0.0

    # 失败样本的 token 不得被丢弃
    mixed = [
        {
            "task": "t1",
            "attempt": 1,
            "passed": True,
            "tokens": {"total_tokens": 100, "cached_tokens": 40, "reasoning_tokens": 10},
            "subagent_tokens": 20,
            "cost_usd": 0.01,
            "cost_complete": True,
            "duration_s": 1.0,
        },
        {
            "task": "t1",
            "attempt": 2,
            "passed": False,
            "tokens": {"total_tokens": 300, "cached_tokens": 60, "reasoning_tokens": 30},
            "subagent_tokens": 80,
            "cost_usd": 0.03,
            "cost_complete": False,
            "duration_s": 2.0,
        },
    ]
    s = runner.summarize(mixed)["t1"]
    assert s["tokens"] == pytest.approx(200.0)
    assert s["cached_tokens"] == pytest.approx(50.0)
    assert s["reasoning_tokens"] == pytest.approx(20.0)
    assert s["subagent_tokens"] == pytest.approx(50.0)
    assert s["usage_coverage"] == 1.0
    assert s["cost_complete_rate"] == pytest.approx(0.5)
    assert s["pass_rate_ci"] is not None
    assert 0.0 <= s["pass_rate_ci"]["low"] <= s["pass_rate_ci"]["high"] <= 1.0


def test_run_task_isolates_xsgent_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """评测运行必须使用临时 XSGENT_HOME，会话不落入真实会话库且统计能读到隔离会话。"""
    real_home = tmp_path / "real_home"
    monkeypatch.setenv("XSGENT_HOME", str(real_home))
    sid = "20261225-000000-abc123"
    fake = tmp_path / "fake_isolated.py"
    fake.write_text(
        r"""
import json, os
from pathlib import Path
home = Path(os.environ["XSGENT_HOME"])
assert home != Path(os.environ["REAL_HOME_SENTINEL"]), "子进程沿用了外部 XSGENT_HOME"
sid = "20261225-000000-abc123"
sessions = home / "sessions"
sessions.mkdir(parents=True, exist_ok=True)
(sessions / f"{sid}.jsonl").write_text(
    json.dumps({
        "type": "message",
        "message": {
            "role": "assistant",
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "x", "arguments": "{}"}}
            ],
        },
    }) + "\n",
    encoding="utf-8",
)
print(json.dumps({
    "session_id": sid,
    "result": "ANSWER: overwrite",
    "is_error": False,
    "error": None,
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    "duration_ms": 1,
}))
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("REAL_HOME_SENTINEL", str(real_home))
    monkeypatch.setenv("XSGENT_EVAL_CMD", f"{sys.executable} {fake}")
    out_path = tmp_path / "isolated.json"
    code = runner.main(["--filter", "c-explain-only", "--keep", "--output", str(out_path)])
    assert code == 0
    report = json.loads(out_path.read_text(encoding="utf-8"))
    record = report["results"][0]
    # 会话落在临时 home 下，并且统计读到了隔离目录里的会话
    workspace = Path(record["workspace"])
    isolated_sessions = workspace.parent / "home" / "sessions"
    assert (isolated_sessions / f"{sid}.jsonl").is_file()
    assert record["turns"] == 1
    assert record["tool_calls"] == 1
    # 真实会话库未被写入
    assert not (real_home / "sessions").exists()


def test_unbiased_pass_at_k_and_pass_pow_k() -> None:
    """无偏组合估计 pass@k / pass^k 与边界保护。"""
    assert runner.estimate_pass_at_k(0, 0, 1) is None
    assert runner.estimate_pass_at_k(3, 0, 2) == 0.0
    assert runner.estimate_pass_at_k(3, 2, 2) == pytest.approx(1.0)
    assert runner.estimate_pass_at_k(4, 1, 2) == pytest.approx(0.5)
    assert runner.estimate_pass_pow_k(4, 2, 2) == pytest.approx(1 / 6)
    assert runner.estimate_pass_pow_k(3, 1, 2) == 0.0
    assert runner.estimate_pass_pow_k(3, 3, 2) == pytest.approx(1.0)


def test_budget_stop_and_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--max-tokens 超限提前停止，--resume 跳过已完成样本并补跑剩余。"""
    fake_script = tmp_path / "fake_budget.py"
    fake_script.write_text(
        r"""
import json
print(json.dumps({
    "session_id": None,
    "result": "ANSWER: overwrite",
    "is_error": False,
    "error": None,
    "usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
    "duration_ms": 1,
}))
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XSGENT_EVAL_CMD", f"{sys.executable} {fake_script}")
    out_path = tmp_path / "budget.json"
    code1 = runner.main(
        [
            "--filter",
            "c-explain-only",
            "--repeat",
            "3",
            "--max-tokens",
            "100",
            "--output",
            str(out_path),
        ]
    )
    assert code1 == 1
    rep1 = json.loads(out_path.read_text(encoding="utf-8"))
    assert rep1["budget"]["stopped_early"] is True
    assert len(rep1["results"]) == 1

    # 放宽预算后断点续跑：保留第 1 条，补跑 2、3
    code2 = runner.main(
        [
            "--filter",
            "c-explain-only",
            "--repeat",
            "3",
            "--resume",
            str(out_path),
            "--max-tokens",
            "500",
        ]
    )
    assert code2 == 0
    rep2 = json.loads(out_path.read_text(encoding="utf-8"))
    assert rep2["budget"]["stopped_early"] is False
    assert [r["attempt"] for r in rep2["results"]] == [1, 2, 3]


def test_compare_prints_comparability_warnings(tmp_path: Path) -> None:
    """compare() 检测共同任务集、repeat、model、dirty 与 usage_coverage 差异。"""
    old_f = tmp_path / "old.json"
    new_f = tmp_path / "new.json"
    old_f.write_text(
        json.dumps(
            {
                "model": "m1",
                "repeat": 2,
                "harness_fingerprint": {"harness_dirty": False},
                "results": [
                    {
                        "task": "t1",
                        "attempt": 1,
                        "passed": True,
                        "tokens": {"total_tokens": 100},
                        "duration_s": 1.0,
                    },
                    {
                        "task": "t2",
                        "attempt": 1,
                        "passed": True,
                        "tokens": {"total_tokens": 100},
                        "duration_s": 1.0,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    new_f.write_text(
        json.dumps(
            {
                "model": "m2",
                "repeat": 3,
                "harness_fingerprint": {"harness_dirty": True},
                "results": [
                    {
                        "task": "t1",
                        "attempt": 1,
                        "passed": False,
                        "tokens": None,
                        "duration_s": 1.0,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    out = runner.compare(old_f, new_f)
    assert "不可比提醒" in out
    assert "任务集不一致" in out
    assert "repeat 不一致" in out
    assert "model 不一致" in out
    assert "脏工作区" in out
    assert "usage_coverage" in out


def test_strict_dry_run_tags_and_to_eval_draft_detection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """strict-dry-run 将缺失 requires 判失败；to-eval 无 check_command 识别为 draft。"""
    from xsgent.agent.session import SessionStore
    from xsgent.app.audit.to_eval import export_session_to_eval

    # 1. 标签与难度过滤
    hard_tasks = runner.discover_tasks(tags="hard", difficulty="hard")
    assert len(hard_tasks) >= 5
    assert any(t.id == "hard-large-output-triage" for t in hard_tasks)

    # 2. 严格模式缺 requires 判失败
    fake_task_dir = tmp_path / "missing-req"
    (fake_task_dir / "files").mkdir(parents=True)
    (fake_task_dir / "solution").mkdir()
    (fake_task_dir / "task.toml").write_text(
        'prompt = "x"\ncheck = "true"\nrequires = ["definitely_nonexistent_bin_xyz"]\n',
        encoding="utf-8",
    )
    t = runner.load_task(fake_task_dir)
    assert runner.dry_run_task(t, strict=False).ok is True
    assert runner.dry_run_task(t, strict=False).skipped
    assert runner.dry_run_task(t, strict=True).ok is False

    # 3. to-eval 默认生成 draft 骨架；带 check_command 生成可执行回归检查
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    out_root = tmp_path / "out_evals"
    draft_res = export_session_to_eval(store, s.id, name="draft-case", out_root=out_root)
    assert draft_res["draft"] is True
    draft_task = runner.load_task(Path(draft_res["task_dir"]))
    assert draft_task.tags == ["regression", "to-eval"]
    assert draft_task.difficulty == "hard"
    assert draft_task.provenance is not None and draft_task.provenance["draft"] is True
    assert runner.dry_run_task(draft_task).draft is True
    assert runner.dry_run_task(draft_task).ok is True

    real_res = export_session_to_eval(
        store,
        s.id,
        name="real-case",
        out_root=out_root,
        check_command="python3 -c \"from pathlib import Path; assert Path('fixed.txt').is_file()\"",
    )
    assert real_res["draft"] is False
    real_dir = Path(real_res["task_dir"])
    (real_dir / "solution" / "fixed.txt").write_text("ok\n", encoding="utf-8")
    real_task = runner.load_task(real_dir)
    assert real_task.is_draft_skeleton() is False
    assert runner.dry_run_task(real_task).ok is True


def test_hardened_c_explain_only_rejects_extra_file(tmp_path: Path) -> None:
    """c-explain-only 加固后必须拒绝新增的多余文件。"""
    task = runner.load_task(EVALS_DIR / "tasks" / "c-explain-only")
    ws = tmp_path / "ws"
    runner.prepare_workspace(task, ws, git=False)
    (ws / "extra.txt").write_text("sneaky\n", encoding="utf-8")
    res = runner.run_check(task, ws, "ANSWER: overwrite")
    assert res.passed is False
    assert "不应新增多余文件" in res.output


def test_hardened_cpp_refactor_rejects_tampered_main(tmp_path: Path) -> None:
    """cpp-multifile-refactor 加固后必须拒绝篡改 src/main.cpp。"""
    task = runner.load_task(EVALS_DIR / "tasks" / "cpp-multifile-refactor")
    if task.missing_requirements():
        pytest.skip("缺少 cmake/c++")
    ws = tmp_path / "ws"
    runner.prepare_workspace(task, ws, solution=True, git=False)
    (ws / "src" / "main.cpp").write_text("int main(){return 0;}\n", encoding="utf-8")
    res = runner.run_check(task, ws, "")
    assert res.passed is False
    assert "不应被修改" in res.output


def test_lro_eval_resume_fences_model_seed_and_unknown_attempt(tmp_path, monkeypatch):
    report = tmp_path / "eval.json"
    calls = []

    def fake_task(task, *, attempt, **kwargs):
        ledger = json.loads(report.read_text())
        assert ledger["in_flight"] == {"task": task.id, "attempt": attempt, "state": "admitted"}
        calls.append(attempt)
        if attempt == 2:
            raise KeyboardInterrupt
        return {
            "task": task.id,
            "attempt": attempt,
            "passed": True,
            "duration_s": 0,
            "tokens": {"total_tokens": 10},
            "turns": 1,
            "tool_calls": 1,
        }

    monkeypatch.setattr(runner, "run_task", fake_task)
    args = ["--filter", "c-explain-only", "--repeat", "2", "--model", "synthetic", "--seed", "3"]
    assert runner.main([*args, "--output", str(report), "--max-tokens", "10"]) == 1
    assert calls == [1]
    resume = ["--resume", str(report), "--max-tokens", "100"]
    assert runner.main(args + resume + ["--model", "other"]) == 2
    assert runner.main(args + resume + ["--seed", "4"]) == 2
    assert calls == [1]
    assert runner.main(args + resume) == 1
    assert calls == [1, 2]
    ledger = json.loads(report.read_text())
    assert ledger["in_flight"]["state"] == "unknown"
    assert ledger["budget"]["stopped_early"] is True
    assert runner.main(args + resume) == 2
    assert calls == [1, 2]


def test_lro_eval_fingerprint_covers_checker_files(tmp_path):
    task_dir = tmp_path / "fixture"
    task_dir.mkdir()
    (task_dir / "files").mkdir()
    (task_dir / "solution").mkdir()
    (task_dir / "task.toml").write_text('prompt = "x"\ncheck = "python check.py"\n')
    checker = task_dir / "check.py"
    checker.write_text("assert True\n")
    task = runner.load_task(task_dir)
    before = runner.compute_task_set_hash([task])
    checker.write_text("assert False\n")
    assert runner.compute_task_set_hash([task]) != before


def test_lro_eval_prepare_error_cleans_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "attempt"
    workspace.mkdir()
    task = runner.load_task(EVALS_DIR / "tasks" / "c-explain-only")
    monkeypatch.setattr(runner.tempfile, "mkdtemp", lambda *a, **kw: str(workspace))

    def fail(*args, **kwargs):
        (workspace / "partial").write_text("interrupted")
        raise RuntimeError("injected prepare failure")

    monkeypatch.setattr(runner, "prepare_workspace", fail)
    with pytest.raises(RuntimeError, match="injected prepare failure"):
        runner.run_task(task, attempt=1, model="synthetic", permission="read-only", keep=False)
    assert not workspace.exists()


def test_lro_eval_timeout_stops_descendant(tmp_path):
    import os
    import subprocess
    import time

    if sys.platform != "linux":
        pytest.skip("POSIX process group assertion")
    marker = tmp_path / "unexpected"
    child = "import time, pathlib; time.sleep(1.5); pathlib.Path('unexpected').touch()"
    parent = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(30)"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        runner.run_eval_process(
            [sys.executable, "-c", parent], cwd=tmp_path, env=dict(os.environ), timeout=0.25
        )
    time.sleep(2)
    assert not marker.exists()


def test_checker_does_not_inherit_model_credentials(tmp_path, monkeypatch):
    """判题器子进程不继承模型 API key；相同进程环境通过私有 HOME。"""
    monkeypatch.setenv("OPENAI_API_KEY", "fake-not-for-checker")
    monkeypatch.setenv("GITHUB_TOKEN", "fake-not-for-checker")
    test_code = tmp_path / "check_env.py"
    test_code.write_text(
        "import os, pathlib\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        "assert 'GITHUB_TOKEN' not in os.environ\n"
        "assert pathlib.Path(os.environ['HOME']).name.startswith('xsgent-eval-answer-')\n",
        encoding="utf-8",
    )
    task = runner.load_task(EVALS_DIR / "tasks" / "py-fix-failing-test")
    import dataclasses
    task = dataclasses.replace(task, check="{python} check_env.py")
    assert runner.run_check(task, tmp_path, "").passed


def test_cpp_engineering_suite_frozen_ids_and_pilot() -> None:
    from xsgent.app.evaluation import CPP_PILOT_TASKS, CPP_TASKS, E1_TASKS

    tasks = runner.discover_tasks()
    cpp = {task.id for task in tasks if "cpp-engineering" in task.tags}
    assert cpp == set(CPP_TASKS) and len(cpp) == 10
    assert set(CPP_PILOT_TASKS) < cpp and len(CPP_PILOT_TASKS) == 2
    assert cpp.isdisjoint(E1_TASKS)


def test_cpp_hidden_contract_rejects_visible_only_fix_and_protected_test_edit(
    tmp_path: Path,
) -> None:
    task = runner.load_task(EVALS_DIR / "tasks" / "cpp-binary-frame")
    if task.missing_requirements():
        pytest.skip("C++ toolchain unavailable")
    workspace = tmp_path / "candidate"
    runner.prepare_workspace(task, workspace, solution=True, git=False)
    assert runner.run_check(task, workspace, "").passed
    source = workspace / "src/frame.hpp"
    fixed = source.read_text(encoding="utf-8")
    # A patch that accepts trailing bytes (but passes visible truncated-frame tests) must fail.
    source.write_text(fixed.replace("input.size()-2!=n", "input.size()-2<n"), encoding="utf-8")
    result = runner.run_check(task, workspace, "")
    assert not result.passed and "隐藏契约失败" in result.output
    source.write_text(fixed, encoding="utf-8")
    smoke = workspace / "tests/smoke.cpp"
    smoke.write_text("int main(){return 0;}\n", encoding="utf-8")
    result = runner.run_check(task, workspace, "")
    assert not result.passed and "受保护文件" in result.output


def test_system_triage_suite_is_independent() -> None:
    from xsgent.app.evaluation import (
        CPP_TASKS,
        E1_TASKS,
        TRIAGE_PILOT_TASKS,
        TRIAGE_TASKS,
    )

    tasks = runner.discover_tasks()
    triage = {task.id for task in tasks if "system-triage" in task.tags}
    assert triage == set(TRIAGE_TASKS) and len(triage) == 10
    assert set(TRIAGE_PILOT_TASKS) < triage and len(TRIAGE_PILOT_TASKS) == 2
    assert triage.isdisjoint(E1_TASKS) and triage.isdisjoint(CPP_TASKS)


@pytest.mark.parametrize("task_id", [name for name in TASK_IDS if name.startswith("triage-")])
def test_triage_checker_rejects_false_evidence_and_writes(task_id: str, tmp_path: Path) -> None:
    task = runner.load_task(EVALS_DIR / "tasks" / task_id)
    workspace = tmp_path / "candidate"
    runner.prepare_workspace(task, workspace, git=False)
    correct = (task.dir / "solution" / "ANSWER.txt").read_text(encoding="utf-8")
    assert runner.run_check(task, workspace, correct).passed
    data = json.loads(correct.split("ANSWER:", 1)[1])
    key = next(iter(data))
    original = data[key]["evidence"][0]
    data[key]["evidence"][0] = "invented-id"
    assert not runner.run_check(task, workspace, "ANSWER: " + json.dumps(data)).passed
    data[key]["evidence"][0] = original
    data[key]["cause"] = "invented-cause"
    assert not runner.run_check(task, workspace, "ANSWER: " + json.dumps(data)).passed
    assert not runner.run_check(task, workspace, correct.replace("{", '{"A":{},', 1)).passed
    (workspace / "unwanted.txt").write_text("must not write", encoding="utf-8")
    assert not runner.run_check(task, workspace, correct).passed
    (workspace / "unwanted.txt").unlink()
    (workspace / "unwanted-dir").mkdir()
    assert not runner.run_check(task, workspace, correct).passed
