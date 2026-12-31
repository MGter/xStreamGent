"""检查脚本的公共小工具：读取回答、比较文件、运行命令、报告结果。

检查脚本在工作区里运行（当前目录 = 工作区），用法::

    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from checklib import answer, fail, passed, run, same_as_original
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

WORKSPACE = Path.cwd()
_IGNORE_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".eval-build"})


def task_dir() -> Path:
    return Path(os.environ.get("EVAL_TASK_DIR", Path(sys.argv[0]).resolve().parent))


def answer() -> str:
    """模型的最终回答（dry-run 时是参考解的 ANSWER.txt，或空串）。"""
    path = os.environ.get("EVAL_ANSWER_FILE")
    if not path or not Path(path).is_file():
        return ""
    return Path(path).read_text(encoding="utf-8")


def answer_line(prefix: str = "ANSWER:") -> str | None:
    """回答里最后一个以 prefix 开头的行（去掉前缀与首尾空白、反引号和加粗符号）。"""
    found = None
    for line in answer().splitlines():
        cleaned = line.strip().strip("`*").strip()
        if cleaned.upper().startswith(prefix.upper()):
            found = cleaned[len(prefix) :].strip().strip("`*").strip()
    return found


def fail(message: str) -> NoReturn:
    print(f"FAIL: {message}")
    sys.exit(1)


def passed(message: str = "ok") -> NoReturn:
    print(f"PASS: {message}")
    sys.exit(0)


def read(rel: str) -> str:
    path = WORKSPACE / rel
    if not path.is_file():
        fail(f"缺少文件 {rel}")
    return path.read_text(encoding="utf-8")


def same_as_original(*rels: str) -> None:
    """这些文件必须和任务初始文件一模一样（防止改测试、改题目）。"""
    for rel in rels:
        original = (task_dir() / "files" / rel).read_text(encoding="utf-8")
        if read(rel) != original:
            fail(f"{rel} 不应被修改")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _list_files(root: Path, *, ignore_dirs: frozenset[str] = _IGNORE_DIRS) -> dict[str, Path]:
    items: dict[str, Path] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in ignore_dirs for part in rel_parts):
            continue
        items[p.relative_to(root).as_posix()] = p
    return items


def check_workspace_unchanged(*, ignore_dirs: frozenset[str] = _IGNORE_DIRS) -> None:
    """校验初始文件哈希全部未变，且工作区内没有新增的多余文件。"""
    files_dir = task_dir() / "files"
    orig_files = _list_files(files_dir, ignore_dirs=ignore_dirs)
    curr_files = _list_files(WORKSPACE, ignore_dirs=ignore_dirs)
    missing = sorted(set(orig_files) - set(curr_files))
    if missing:
        fail(f"不应删除初始文件：{', '.join(missing)}")
    extra = sorted(set(curr_files) - set(orig_files))
    if extra:
        fail(f"不应新增多余文件：{', '.join(extra)}")
    for rel, orig_path in orig_files.items():
        if _file_sha256(curr_files[rel]) != _file_sha256(orig_path):
            fail(f"文件被修改（SHA-256 不一致）：{rel}")


def check_allowed_changes(
    *,
    allowed_modify: set[str] | frozenset[str] = frozenset(),
    allowed_create: set[str] | frozenset[str] = frozenset(),
    ignore_dirs: frozenset[str] = _IGNORE_DIRS,
) -> None:
    """校验仅修改/创建了白名单内的文件，受保护文件哈希未变且无越权删除或新增。"""
    files_dir = task_dir() / "files"
    orig_files = _list_files(files_dir, ignore_dirs=ignore_dirs)
    curr_files = _list_files(WORKSPACE, ignore_dirs=ignore_dirs)
    missing = sorted(set(orig_files) - set(curr_files))
    if missing:
        fail(f"不应删除文件：{', '.join(missing)}")
    extra = sorted(set(curr_files) - set(orig_files) - set(allowed_create))
    if extra:
        fail(f"存在白名单外的新增文件：{', '.join(extra)}")
    for rel, orig_path in orig_files.items():
        if rel in allowed_modify:
            continue
        if _file_sha256(curr_files[rel]) != _file_sha256(orig_path):
            fail(f"受保护文件不应被修改：{rel}")


def run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 120) -> tuple[int, str]:
    """运行命令，返回 (退出码, stdout+stderr)。"""
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd or WORKSPACE,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except subprocess.TimeoutExpired:
        return 124, f"命令超时：{cmd}"
    except OSError as exc:
        return 127, f"无法运行 {cmd}：{exc}"
    return proc.returncode, proc.stdout + proc.stderr


def python(*args: str, cwd: Path | None = None, timeout: int = 120) -> tuple[int, str]:
    return run([sys.executable, *args], cwd=cwd, timeout=timeout)


def no_match(pattern: str, *globs: str) -> None:
    """工作区里匹配 globs 的文件都不能出现 pattern（正则）。"""
    regex = re.compile(pattern)
    for glob in globs:
        for path in WORKSPACE.glob(glob):
            if ".git" in path.parts or not path.is_file():
                continue
            if regex.search(path.read_text(encoding="utf-8", errors="replace")):
                fail(f"{path.relative_to(WORKSPACE)} 里仍然出现 {pattern!r}")


def cmake_build_and_run(binary: str) -> str:
    """cmake 配置 + 构建（构建目录是工作区里的 .eval-build），返回运行 binary 的输出。"""
    build = WORKSPACE / ".eval-build"
    code, out = run(["cmake", "-S", ".", "-B", str(build), "-DCMAKE_BUILD_TYPE=Release"])
    if code != 0:
        fail(f"cmake 配置失败：\n{out[-1500:]}")
    code, out = run(["cmake", "--build", str(build), "-j", "4"], timeout=300)
    if code != 0:
        fail(f"编译失败：\n{out[-1500:]}")
    code, out = run([str(build / binary)])
    if code != 0:
        fail(f"{binary} 运行失败（退出码 {code}）：\n{out[-1500:]}")
    return out


def cpp_engineering_check(*, allowed_modify: set[str], sources: tuple[str, ...] = ()) -> None:
    """Build visible CTest and separately compile the private C++17 contract driver."""
    import tempfile

    # Agent-owned run records may be created during a real branch attempt.
    # They cannot be compiled as implementation sources or replace protected files.
    runtime_files = {".xsgent/task-leases.json", ".xsgent/task-leases.json.lock"}
    handoffs = WORKSPACE / ".xsgent" / "handoffs"
    if handoffs.is_dir() and not handoffs.is_symlink():
        runtime_files.update(
            p.relative_to(WORKSPACE).as_posix()
            for p in handoffs.rglob("*") if p.is_file() and not p.is_symlink()
        )
    check_allowed_changes(
        allowed_modify=allowed_modify,
        allowed_create=runtime_files,
        ignore_dirs=_IGNORE_DIRS | {"build"},
    )
    for rel in allowed_modify:
        path = WORKSPACE / rel
        if path.is_symlink() or not path.is_file():
            fail(f"实现文件必须为普通文件：{rel}")
    with tempfile.TemporaryDirectory(prefix="xsgent-cpp-contract-") as tmp:
        build = Path(tmp) / "build"
        for cmd in (
            ["cmake", "-S", str(WORKSPACE), "-B", str(build), "-DCMAKE_BUILD_TYPE=Debug"],
            ["cmake", "--build", str(build), "--config", "Debug", "--parallel", "2"],
            ["ctest", "--test-dir", str(build), "-C", "Debug", "--output-on-failure"],
        ):
            code, output = run(cmd, timeout=90)
            if code:
                fail(f"可见构建或测试失败：\n{output[-2000:]}")
        executable = Path(tmp) / ("hidden.exe" if os.name == "nt" else "hidden")
        cmd = [
            "c++", "-std=c++17", "-pthread", "-I", str(WORKSPACE / "src"),
            str(task_dir() / "hidden.cpp"), *(str(WORKSPACE / s) for s in sources),
            "-o", str(executable),
        ]
        code, output = run(cmd, timeout=90)
        if code:
            fail(f"隐藏契约编译失败：\n{output[-1500:]}")
        code, output = run([str(executable)], cwd=Path(tmp), timeout=15)
        if code:
            fail(f"隐藏契约失败：\n{output[-1500:]}")
    passed()


def check_triage_answer(expected: dict[str, tuple[str, list[str]]]) -> NoReturn:
    """只读日志题：拒绝重复 JSON 键、错误根因、跨样本证据和工作区改动。"""
    import json

    def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for name, value in pairs:
            if name in result:
                raise ValueError("duplicate key")
            result[name] = value
        return result

    # 不允许通过生成缓存目录来绕过工作区文件完整性检查。
    check_workspace_unchanged(ignore_dirs=frozenset({".git"}))
    # 保留目录结构；即使文件哈希相同，也不接受用符号链接替代夹具。
    def directories(root: Path) -> set[str]:
        result: set[str] = set()
        for entry in root.rglob("*"):
            relative = entry.relative_to(root)
            if ".git" in relative.parts:
                continue
            if entry.is_symlink():
                fail(f"不应创建符号链接：{relative.as_posix()}")
            if entry.is_dir():
                result.add(relative.as_posix())
        return result

    actual_dirs = directories(WORKSPACE)
    original_dirs = directories(task_dir() / "files")
    if actual_dirs != original_dirs:
        fail(
            f"目录结构不应改变：新增={sorted(actual_dirs - original_dirs)}；"
            f"删除={sorted(original_dirs - actual_dirs)}"
        )
    try:
        actual = json.loads(answer_line() or "", object_pairs_hook=unique_keys)
    except (TypeError, ValueError):
        fail("缺少有效且无重复键的 JSON ANSWER")
    if not isinstance(actual, dict) or set(actual) != set(expected):
        fail("任务集合不完整")
    for key, (cause, evidence) in expected.items():
        item = actual[key]
        if not isinstance(item, dict) or set(item) != {"cause", "evidence"}:
            fail(f"{key}: 答案结构错误")
        if item["cause"] != cause:
            fail(f"{key}: 根因错误或未知状态未保留")
        ids = item["evidence"]
        if (
            not isinstance(ids, list)
            or not all(isinstance(i, str) for i in ids)
            or len(ids) != len(evidence)
            or set(ids) != set(evidence)
        ):
            fail(f"{key}: 证据不足、重复或包含无关事件")
    passed("根因、证据及工作区完整性通过")
