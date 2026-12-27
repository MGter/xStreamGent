"""以 git 为中心的检查点与 worktree（H9）。

检查点：每个用户回合开始前给工作区拍一个快照提交，挂在
``refs/xsgent/checkpoints/<会话>/<序号>``。快照用临时 index 生成（``git add -A`` 遵守
.gitignore，包含未跟踪文件），**不动**用户的分支、暂存区和 stash 列表。

``/rewind`` 恢复到某个检查点：先给当前状态再拍一个快照（可以撤销这次恢复），然后用临时
index 把检查点里的文件写回工作区，删除检查点之后新增的文件。

非 git 目录用 xsgent 主目录下的影子仓库（``GIT_DIR`` 指向影子仓库，工作树是工作区），
同一套逻辑；文件太多（> MAX_SHADOW_FILES）时不做检查点。

worktree：可写的并行子代理与 ``--worktree`` 会话在 ``<仓库>/.xsgent/worktrees/<label>``
里工作，分支 ``xsgent/<label>`` 以当前工作区快照为起点（包含未提交的改动）。子代理完成后
把改动提交到该分支，父代理审阅 diff 后用 ``git diff <base> <branch> | git apply`` 应用回来。
仓库根目录的 ``.worktreeinclude``（.gitignore 风格）列出要一并复制进新 worktree 的忽略文件
（例如 ``.env``）。
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from xsgent.config import xsgent_home
from xsgent.winconsole import hidden_window_kwargs

GIT_TIMEOUT = 30
MAX_SHADOW_FILES = 5000
CHECKPOINT_REF_PREFIX = "refs/xsgent/checkpoints"
WORKTREE_DIR = ".xsgent/worktrees"
WORKTREE_INCLUDE = ".worktreeinclude"
_SHADOW_EXCLUDES = (
    ".git/",
    "node_modules/",
    ".venv/",
    "venv/",
    "__pycache__/",
    "build/",
    "dist/",
    "target/",
    ".cache/",
    "*.o",
    "*.so",
    "*.a",
    "*.pyc",
)
_AUTHOR = {
    "GIT_AUTHOR_NAME": "xsgent",
    "GIT_AUTHOR_EMAIL": "xsgent@localhost",
    "GIT_COMMITTER_NAME": "xsgent",
    "GIT_COMMITTER_EMAIL": "xsgent@localhost",
}


class GitStateError(Exception):
    """git 操作失败。"""


@dataclass(frozen=True)
class Repo:
    """工作区对应的 git 仓库：真实仓库，或非 git 目录的影子仓库。"""

    root: Path  # 工作树根
    git_dir: Path | None = None  # 影子仓库的 GIT_DIR；真实仓库为 None
    shadow: bool = False

    def _filter_override_flags(self) -> list[str]:
        """收集仓库/全局配置里的 filter.<name>.*，在快照时禁用外部过滤器执行。"""
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        if self.git_dir is not None:
            env["GIT_DIR"] = str(self.git_dir)
            env["GIT_WORK_TREE"] = str(self.root)
        proc = subprocess.run(
            [
                "git",
                "--literal-pathspecs",
                "-c",
                "core.fsmonitor=false",
                "config",
                "--name-only",
                "--get-regexp",
                r"^filter\.",
            ],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            **hidden_window_kwargs(),
        )
        if proc.returncode != 0:
            return []
        names: set[str] = set()
        for line in proc.stdout.splitlines():
            parts = line.strip().split(".")
            if len(parts) >= 3 and parts[0] == "filter":
                names.add(".".join(parts[1:-1]))
        flags: list[str] = []
        for name in sorted(names):
            flags.extend(
                [
                    "-c",
                    f"filter.{name}.clean=",
                    "-c",
                    f"filter.{name}.smudge=",
                    "-c",
                    f"filter.{name}.process=",
                    "-c",
                    f"filter.{name}.required=false",
                ]
            )
        return flags

    def run(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        check: bool = True,
        input_text: str | None = None,
        isolate: bool = False,
    ) -> str:
        merged = {**os.environ, **_AUTHOR, **(env or {})}
        if not (env and "GIT_INDEX_FILE" in env):
            merged.pop("GIT_INDEX_FILE", None)  # 不继承外部的临时 index
        if self.git_dir is not None:
            merged["GIT_DIR"] = str(self.git_dir)
            merged["GIT_WORK_TREE"] = str(self.root)
        cmd = ["git"]
        if isolate:
            # 隔离快照/探测：禁用可选锁、文件监视器、钩子与外部 clean/smudge/process 过滤器
            merged["GIT_OPTIONAL_LOCKS"] = "0"
            cmd.extend(
                [
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    f"core.hooksPath={os.devnull}",
                    *self._filter_override_flags(),
                ]
            )
        cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.root,
                env=merged,
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT,
                input=input_text,
                **hidden_window_kwargs(),
            )
        except FileNotFoundError as exc:
            raise GitStateError("未在 PATH 中找到 git 可执行文件") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitStateError(f"git {args[0]} 执行失败：{exc}") from exc
        if check and proc.returncode != 0:
            raise GitStateError(f"git {' '.join(args[:3])} 失败：{proc.stderr.strip()[:300]}")
        return proc.stdout


def _real_repo_root(path: Path) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=10,
            **hidden_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip())


def git_available() -> bool:
    return shutil.which("git") is not None


def open_repo(root: Path, *, allow_shadow: bool = True) -> Repo | None:
    """找到工作区的仓库；非 git 目录按需建影子仓库；没有 git 时返回 None。"""
    if not git_available():
        return None
    root = root.resolve()
    real = _real_repo_root(root)
    if real is not None:
        return Repo(real)
    if not allow_shadow:
        return None
    key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    git_dir = xsgent_home() / "checkpoints" / f"{key}.git"
    repo = Repo(root, git_dir=git_dir, shadow=True)
    if not (git_dir / "HEAD").exists():
        git_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "-q", "--bare", str(git_dir)],
            capture_output=True,
            timeout=30,
            **hidden_window_kwargs(),
        )
        repo.run("config", "core.bare", "false")
        info = git_dir / "info"
        info.mkdir(exist_ok=True)
        (info / "exclude").write_text("\n".join(_SHADOW_EXCLUDES) + "\n", encoding="utf-8")
    return repo


def ensure_excluded(repo: Repo, pattern: str) -> None:
    """把 xsgent 自己的目录加入仓库本地的 info/exclude（不改用户的 .gitignore）。"""
    if repo.shadow:
        return
    try:
        git_dir = Path(repo.run("rev-parse", "--git-common-dir").strip())
    except GitStateError:
        return
    if not git_dir.is_absolute():
        git_dir = repo.root / git_dir
    exclude = git_dir / "info" / "exclude"
    try:
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if pattern not in text.splitlines():
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_text(
                text + ("" if text.endswith("\n") or not text else "\n") + pattern + "\n",
                encoding="utf-8",
            )
    except OSError:
        pass


_ensure_excluded = ensure_excluded


def list_git_worktrees(repo: Repo) -> list[dict[str, str]]:
    """解析 ``git worktree list --porcelain``，返回每个 worktree 的字段字典列表。"""
    out = repo.run("worktree", "list", "--porcelain", check=False)
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for raw in out.splitlines():
        line = raw.strip()
        if not line:
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, val = line.partition(" ")
        current[key] = val
    if current:
        entries.append(current)
    return entries


def safe_name(name: str) -> str:
    return _safe(name)


def snapshot(repo: Repo, message: str) -> str:
    """用临时 index 把工作区（含未跟踪、不含忽略文件）写成一个提交，返回提交 id。"""
    _ensure_excluded(repo, "/.xsgent/")
    if repo.shadow:
        listed = repo.run("ls-files", "--others", "--cached", "--exclude-standard", "-z")
        if listed.count("\0") > MAX_SHADOW_FILES:
            raise GitStateError(f"工作区文件超过 {MAX_SHADOW_FILES} 个，不做检查点")
    with tempfile.TemporaryDirectory(prefix="xsgent-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        head = repo.run("rev-parse", "--verify", "-q", "HEAD", check=False, isolate=True).strip()
        if head:
            repo.run("read-tree", head, env=env, isolate=True)
        repo.run("add", "-A", "--", ".", env=env, isolate=True)
        tree = repo.run("write-tree", env=env, isolate=True).strip()
    parents = ["-p", head] if head else []
    return repo.run("commit-tree", tree, *parents, "-m", message, isolate=True).strip()


@dataclass(frozen=True)
class Checkpoint:
    index: int
    ref: str
    commit: str
    label: str


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", name)[:80] or "x"


def create_checkpoint(root: Path, session_id: str, index: int, label: str) -> Checkpoint | None:
    """回合开始前的检查点；工作区与上一个检查点相同也照样记录（便于按回合定位）。"""
    repo = open_repo(root)
    if repo is None:
        return None
    commit = snapshot(repo, f"xsgent checkpoint {session_id} #{index}: {label[:60]}")
    ref = f"{CHECKPOINT_REF_PREFIX}/{_safe(session_id)}/{index}"
    repo.run("update-ref", ref, commit)
    return Checkpoint(index, ref, commit, label)


def changed_files(root: Path, commit: str) -> list[str]:
    """检查点之后到现在变化过的文件（git diff --name-status 风格）。"""
    repo = open_repo(root)
    if repo is None:
        return []
    current = snapshot(repo, "xsgent probe")
    out = repo.run("diff", "--name-status", "--no-renames", commit, current)
    return [line for line in out.splitlines() if line.strip()]


def restore(root: Path, commit: str, session_id: str) -> tuple[str, list[str]]:
    """把工作区恢复到检查点；返回 (恢复前状态的备份提交, 变化文件列表)。"""
    repo = open_repo(root)
    if repo is None:
        raise GitStateError("没有可用的 git，无法恢复")
    backup = snapshot(repo, f"xsgent rewind backup {session_id}")
    repo.run("update-ref", f"{CHECKPOINT_REF_PREFIX}/{_safe(session_id)}/rewind-backup", backup)
    diff = repo.run("diff", "--name-status", "--no-renames", commit, backup)
    changes = [line for line in diff.splitlines() if line.strip()]
    with tempfile.TemporaryDirectory(prefix="xsgent-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        repo.run("read-tree", commit, env=env)
        repo.run("checkout-index", "-a", "-f", env=env)
    for line in changes:
        status, _, path = line.partition("\t")
        if status == "A":  # 检查点之后新增的文件：删除
            target = repo.root / path
            try:
                target.unlink()
            except OSError:
                continue
            parent = target.parent
            while parent != repo.root and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
    return backup, changes


def history(root: Path, since: str, limit: int = 20) -> str:
    """会话期间的提交（git log --stat）；非 git 仓库返回空串。"""
    repo = open_repo(root, allow_shadow=False)
    if repo is None:
        return ""
    return repo.run(
        "log",
        f"--since={since}",
        f"-n{limit}",
        "--stat",
        "--date=format:%m-%d %H:%M",
        "--pretty=format:%h %ad %s",
        check=False,
    ).strip()


def diff_stat(root: Path, commit: str) -> str:
    repo = open_repo(root)
    if repo is None:
        return ""
    current = snapshot(repo, "xsgent probe")
    return repo.run("diff", "--stat", commit, current, check=False).strip()


# ---- worktree ---------------------------------------------------------------------


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str
    base: str  # 起点快照提交
    repo_root: Path


def _include_matches(path: str, pattern: str) -> bool:
    """仓库相对路径是否匹配 .worktreeinclude 里的一行（支持通配符与目录前缀）。"""
    anchored = pattern.startswith("/")
    pattern = pattern.lstrip("/")
    if pattern.endswith("/"):
        pattern += "**"
    candidate = path if anchored or "/" in pattern else path.rsplit("/", 1)[-1]
    if fnmatch.fnmatchcase(candidate, pattern):
        return True
    return not anchored and fnmatch.fnmatchcase(path, pattern)


def copy_worktree_includes(worktree: Worktree) -> list[str]:
    """按仓库根目录的 .worktreeinclude 把被忽略的文件复制进 worktree，返回复制的路径。"""
    repo = Repo(worktree.repo_root)
    try:
        lines = (repo.root / WORKTREE_INCLUDE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    patterns = [
        line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")
    ]
    if not patterns:
        return []
    listed = repo.run("ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    copied: list[str] = []
    for relative in listed.split("\0"):
        if not relative or relative.startswith((".git/", ".xsgent/")):
            continue
        if not any(_include_matches(relative, pattern) for pattern in patterns):
            continue
        source = repo.root / relative
        if not source.is_file():
            continue
        target = worktree.path / relative
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except OSError:
            continue
        copied.append(relative)
    return copied


def create_worktree(root: Path, label: str) -> Worktree:
    """建 worktree（子代理或 --worktree 会话）：以当前工作区快照（含未提交改动）为起点。"""
    repo = open_repo(root, allow_shadow=False)
    if repo is None:
        raise GitStateError("工作区不是 git 仓库，不能用 worktree 隔离")
    _ensure_excluded(repo, "/.xsgent/")
    base = snapshot(repo, f"xsgent worktree base for {label}")
    name = _safe(label)
    path = repo.root / WORKTREE_DIR / name
    branch = f"xsgent/{name}"
    if path.exists():
        raise GitStateError(f"worktree 已存在：{path}")
    repo.run("worktree", "add", "-q", "-b", branch, str(path), base)
    worktree = Worktree(path=path, branch=branch, base=base, repo_root=repo.root)
    copy_worktree_includes(worktree)
    # 子代理/会话在 worktree 里看到的相对位置与父工作区一致
    return worktree


def finish_worktree(worktree: Worktree, message: str) -> str:
    """把子代理在 worktree 里的改动提交到它的分支，返回 diff --stat（没有改动返回空串）。"""
    repo = Repo(worktree.path)
    repo.run("add", "-A")
    if not repo.run("status", "--porcelain").strip():
        return ""
    repo.run("commit", "-q", "-m", message)
    return repo.run("diff", "--stat", worktree.base, "HEAD").strip()


def remove_worktree(worktree: Worktree, *, delete_branch: bool) -> None:
    repo = Repo(worktree.repo_root)
    repo.run("worktree", "remove", "--force", str(worktree.path), check=False)
    if delete_branch:
        repo.run("branch", "-D", worktree.branch, check=False)


def subpath_in_worktree(worktree: Worktree, workspace_root: Path) -> Path:
    """父工作区若是仓库子目录，子代理也进入 worktree 里对应的子目录。"""
    try:
        relative = workspace_root.resolve().relative_to(worktree.repo_root)
    except ValueError:
        return worktree.path
    return worktree.path / relative
