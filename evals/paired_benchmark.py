"""单 Agent / 多 Agent / Swarm 配对对照评测框架。

在固定任务集合、重复次数、模型、思考强度、权限模式与 Harness 指纹下，
配对评估 4 种执行策略并输出可复现的统计与置信区间：

- ``single``：单 Agent 直接执行；
- ``subagent_readonly``：主 Agent + 只读调查子代理；
- ``subagent_worktree``：主 Agent + 独立 Worktree 写入子代理；
- ``swarm_verified``：Swarm + 独立 verifier 验收。

用法示例（在仓库根目录）::

    # 离线自检（无需真实模型费用，全流程跑通并输出 Markdown + JSON）
    uv run python evals/paired_benchmark.py --fake --repeat 3 --output /tmp/bench.json

    # 指定策略与任务子集
    uv run python evals/paired_benchmark.py --fake --strategies single,swarm_verified \\
        --filter py- --repeat 2 --output /tmp/bench_sub.json

    # 跨两次实验结果文件进行配对比较（自动检测不可比较告警）
    uv run python evals/paired_benchmark.py --compare /tmp/a.json /tmp/b.json
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import importlib.util
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypeGuard, cast
from urllib.parse import urlsplit

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent
if (EVALS_DIR / "bundle-files.json").is_file():
    from xsgent.paths import xsgent_home

    RESULTS_DIR = xsgent_home() / "evaluations" / "cli-results"
else:
    RESULTS_DIR = EVALS_DIR / "results"
MAX_CHECK_OUTPUT = 2000
WILSON_Z_95 = 1.959963984540054


@dataclass(frozen=True)
class StrategySpec:
    """一种对照策略的元信息与提示词附加指令。"""

    name: str
    title: str
    description: str
    instruction: str
    uses_subagent: bool = False
    uses_worktree: bool = False
    uses_swarm: bool = False
    uses_verifier: bool = False


STRATEGIES: dict[str, StrategySpec] = {
    "single": StrategySpec(
        name="single",
        title="单 Agent",
        description="单 Agent 顺序执行读取、修改与验证。",
        instruction=(
            "[benchmark strategy: single] Do not delegate to subagents or start a swarm. "
            "Complete the task directly in this single agent session."
        ),
    ),
    "subagent_readonly": StrategySpec(
        name="subagent_readonly",
        title="主 Agent + 只读子代理",
        description="主 Agent 负责修改与验证，只读子代理隔离调查与取证。",
        instruction=(
            "[benchmark strategy: subagent_readonly] Delegate read-only investigation, "
            "file tracing, or hypothesis checks to read-only subagent(s), then perform "
            "final verification in the main agent, and edit files only if the task requires edits. "
            "For read-only tasks, keep the workspace unchanged."
        ),
        uses_subagent=True,
    ),
    "subagent_worktree": StrategySpec(
        name="subagent_worktree",
        title="主 Agent + Worktree 子代理",
        description='主 Agent 将写入任务派发到独立 isolation="worktree" 子代理，审阅后合并验证。',
        instruction=(
            "[benchmark strategy: subagent_worktree] Delegate file edits to subagent(s) "
            'with isolation="worktree", review the diff, apply cleanly, and verify in '
            "the main workspace."
        ),
        uses_subagent=True,
        uses_worktree=True,
    ),
    "swarm_verified": StrategySpec(
        name="swarm_verified",
        title="分支协作 + 独立验收",
        description=(
            "使用 branch_spawn 派发 worker，并配置独立 verifier 运行可证伪检查后"
            "通过 branch_review 验收闭环。"
        ),
        instruction=(
            "[benchmark strategy: swarm_verified] Follow the full verified branch lifecycle: "
            "1) Use branch_spawn(verify=true, wait=true, isolation='none', "
            "acceptance=...) for workers with explicit disjoint write scopes. "
            "2) The engine automatically creates the independent verifier; do not use "
            "a fictitious reviewer_of tool argument. Specify a targeted read-only test "
            "command in acceptance that the verifier must actually run on the final revision. "
            "3) Wait for valid branch_review and remediation if rejected. "
            "4) Retrieve approved worker results explicitly via branch_wait(branch_ids=[...], "
            "until='done') and do not edit the reviewed workspace afterwards. "
            "Independent check evidence and branch retrieval are required; never merely claim "
            "checks passed. Do not hard-code the hidden judge or run its private files."
        ),
        uses_swarm=True,
        uses_verifier=True,
    ),
}

OBSERVER_SCHEMA_VERSION = 3
STRATEGY_SCHEMA_VERSION = 5
SCHEDULE_POLICY = "balanced_ab_ba_v1"
E1_PILOT_TASK_IDS: tuple[str, ...] = (
    "py-fix-failing-test",
    "hard-subagent-parallel-audit",
)

DEFAULT_STRATEGIES: tuple[str, ...] = (
    "single",
    "subagent_readonly",
    "subagent_worktree",
    "swarm_verified",
)

# 跨报告对比时用于判定“是否可比较”的核心指纹字段
STRICT_COMPARABILITY_FIELDS: tuple[str, ...] = (
    "task_set_hash",
    "repeat",
    "model",
    "reasoning_effort",
    "harness_dirty",
    "benchmark_mode",
    "observer_schema_version",
    "strategy_schema_version",
    "strategy_instructions_hash",
    "agents_md_bootstrap_disabled",
    "require_verifier_checks_strategies",
)
SECONDARY_COMPARABILITY_FIELDS: tuple[str, ...] = (
    "harness_git_sha",
    "permission_mode",
    "prompt_hash",
    "tools_hash",
    "order_hash",
    "provider_config_hash",
    "price_snapshot_hash",
)


def _load_eval_runner() -> Any:
    """动态加载 evals/run.py，复用任务发现、工作区准备、检查与会话统计。"""
    mod_name = "xsgent_evals_run_shared"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, EVALS_DIR / "run.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载评测运行器：{EVALS_DIR / 'run.py'}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _sha256_text(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _sha256_json(data: Any, length: int = 16) -> str:
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _sha256_text(payload, length=length)


# ---------------- 实验指纹 ----------------


def compute_task_set_hash(tasks: Sequence[Any]) -> str:
    """Reuse the single-runner task input/checker fingerprint."""
    return str(_load_eval_runner().compute_task_set_hash(list(tasks)))


def compute_prompt_hash(tasks: Sequence[Any]) -> str:
    """对基准任务提示词集合计算稳定指纹。"""
    pairs = [[t.id, t.prompt] for t in sorted(tasks, key=lambda t: t.id)]
    return _sha256_json(pairs, length=16)


def compute_tools_hash() -> str:
    """对内置默认工具 Schema 计算稳定指纹。"""
    try:
        from xsgent.agent.tools import build_default_registry

        with tempfile.TemporaryDirectory(prefix="xsgent-tools-hash-") as tmp:
            schemas = build_default_registry(Path(tmp)).schemas()
        return _sha256_json(schemas, length=16)
    except Exception:
        return "unavailable"


def _read_harness_git_info() -> dict[str, Any]:
    """读取 Harness 版本指纹（优先复用 xsgent.agent.telemetry.harness_fingerprint）。"""
    try:
        from xsgent.agent.telemetry import harness_fingerprint

        fp = harness_fingerprint()
        return {
            "harness_git_sha": fp.get("harness_git_sha"),
            "harness_dirty": bool(fp.get("harness_dirty", False)),
            "harness_source_hash": fp.get("harness_source_hash"),
            "harness_artifact_sha256": fp.get("harness_artifact_sha256"),
        }
    except Exception:
        return {
            "harness_git_sha": None,
            "harness_dirty": False,
            "harness_source_hash": None,
        }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """原子写入 JSON 检查点，避免中途中断损坏已完成样本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _probe_live_harness(command: Sequence[str]) -> dict[str, Any]:
    """Verify the actual interpreter's source checkout or installed artifact without a model call.

    Arbitrary wrapper commands cannot reliably identify the code they execute.
    Require a Python executable with the exact -m xsgent entry point.
    """
    if len(command) != 3 or list(command[1:]) != ["-m", "xsgent"]:
        raise ValueError("真实评测需要可验证的 Python 路径 + -m xsgent；不支持不透明包装命令")
    executable = Path(command[0])
    if not executable.is_absolute() or not executable.is_file():
        raise ValueError("真实评测需要绝对解释器路径")
    probe = """
import hashlib, json, tempfile
from pathlib import Path
from xsgent.agent import telemetry
from xsgent.agent.git_state import run_internal_git
root = Path(telemetry.__file__).resolve().parents[3]
fp = telemetry.harness_fingerprint()
if (root / ".git").exists():
    sha = run_internal_git(root, "rev-parse", "HEAD", timeout=5)
    status = run_internal_git(
        root, "status", "--porcelain", "--untracked-files=all", "--", "src/",
        timeout=5, disable_filters=True,
    )
    if sha.returncode != 0 or status.returncode != 0:
        raise RuntimeError("unverified checkout")
    fp["harness_git_sha"] = sha.stdout.strip()
    fp["harness_dirty"] = bool(status.stdout.strip())
else:
    from xsgent.agent.evaluation_identity import verify_installed_artifact
    # Fresh verification per dispatch, not telemetry's process-local snapshot.
    fp["harness_artifact_sha256"] = verify_installed_artifact()
    fp["harness_git_sha"] = None
    fp["harness_dirty"] = False
from xsgent.agent.tools import build_default_registry
with tempfile.TemporaryDirectory(prefix="xsgent-eval-tools-") as tmp:
    schemas = build_default_registry(Path(tmp)).schemas()
fp["tools_hash"] = hashlib.sha256(json.dumps(
    schemas, ensure_ascii=False, sort_keys=True, separators=(",", ":")
).encode("utf-8")).hexdigest()[:16]
print(json.dumps(fp))
"""
    try:
        with tempfile.TemporaryDirectory(prefix="xsgent-eval-probe-") as tmp:
            result = subprocess.run(
                [str(executable), "-I", "-c", probe],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=20,
                check=True,
                stdin=subprocess.DEVNULL,
            )
        info = json.loads(result.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        raise ValueError("真实评测无法验证被测 Harness 源码或安装产物") from exc
    sha = info.get("harness_git_sha") if isinstance(info, dict) else None
    artifact = info.get("harness_artifact_sha256") if isinstance(info, dict) else None
    git_ok = isinstance(sha, str) and len(sha) in (40, 64) and all(
        ch in "0123456789abcdef" for ch in sha.lower()
    )
    wheel_ok = sha is None and isinstance(artifact, str) and len(artifact) == 64 and all(
        ch in "0123456789abcdef" for ch in artifact
    )
    if (
        not isinstance(info, dict) or info.get("harness_dirty") is not False
        or not (git_ok or wheel_ok)
    ):
        raise ValueError("真实评测需要干净 Git 签出或已校验的安装产物")
    return info


def _finite_nonnegative(value: Any) -> TypeGuard[int | float]:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _read_evaluator_sha() -> str | None:
    if (EVALS_DIR / "bundle-files.json").is_file():
        return None
    try:
        from xsgent.agent.git_state import run_internal_git

        result = run_internal_git(REPO_ROOT, "rev-parse", "HEAD", timeout=5)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _sanitize_base_url(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    parsed = urlsplit(raw.strip())
    if not parsed.scheme or not parsed.hostname:
        return None
    port = f":{parsed.port}" if parsed.port is not None else ""
    return f"{parsed.scheme.lower()}://{parsed.hostname.lower()}{port}{parsed.path}"


def _resolve_config_home(*, fake: bool) -> Path | None:
    raw_home = os.environ.get("XSGENT_HOME")
    if raw_home:
        return Path(raw_home).expanduser()
    if fake:
        return None
    return Path.home() / ".xsgent"


_FORBIDDEN_EVAL_CONFIG_KEYS = frozenset(
    {"plugins", "hooks", "mcp", "mcp_servers", "worktree_post_apply_cmd"}
)


def _toml_header_root(line: str) -> str | None:
    """解析 TOML 表头（[a.b] / [[a.b]]）的首段键名；非表头返回 None。"""
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    inner = stripped[2:-2] if stripped.startswith("[[") and stripped.endswith("]]") else ""
    if not inner and stripped.startswith("[") and stripped.endswith("]"):
        inner = stripped[1:-1]
    inner = inner.split("#", 1)[0].strip() if inner else ""
    if not inner:
        return None
    if inner[0] in ('"', "'"):
        m = re.match(r"""^(['"])([^'"]+)\1(?:\s*\.|$)""", inner)
        return m.group(2) if m else None
    m = re.match(r"^([A-Za-z0-9_-]+)(?:\s*\.|$)", inner)
    return m.group(1) if m else None


def _strip_external_eval_extensions(raw_toml: bytes, cfg: dict[str, Any]) -> bytes:
    """从冻结评测配置副本中安全剥离外部执行扩展，并经回读全等断言保障隔离。"""
    if not any(key in cfg for key in _FORBIDDEN_EVAL_CONFIG_KEYS):
        return raw_toml
    text = raw_toml.decode("utf-8")
    expected = {k: v for k, v in cfg.items() if k not in _FORBIDDEN_EVAL_CONFIG_KEYS}
    kept: list[str] = []
    in_forbidden_section = False
    in_top_level = True
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and (stripped.endswith("]") or "#" in stripped):
            header_no_comment = stripped.split("#", 1)[0].strip()
            root = _toml_header_root(header_no_comment)
            if root is not None:
                in_top_level = False
                in_forbidden_section = root in _FORBIDDEN_EVAL_CONFIG_KEYS
                if in_forbidden_section:
                    continue
                kept.append(line)
                continue
        if in_forbidden_section:
            continue
        if in_top_level and "=" in line:
            m = re.match(r"""^\s*(?:(['"])([^'"]+)\1|([A-Za-z0-9_-]+))\s*(?:\.|=)""", line)
            top_key = (m.group(2) or m.group(3)) if m else None
            if top_key in _FORBIDDEN_EVAL_CONFIG_KEYS:
                continue
        kept.append(line)
    sanitized = "".join(kept).encode("utf-8")
    try:
        parsed = tomllib.loads(sanitized.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            "真实评测无法安全剥离外部执行扩展，请使用隔离的 config.toml"
        ) from exc
    if parsed != expected or any(k in parsed for k in _FORBIDDEN_EVAL_CONFIG_KEYS):
        raise ValueError("真实评测无法安全剥离外部执行扩展，请使用隔离的 config.toml")
    return sanitized


def _capture_eval_config_files() -> dict[str, bytes]:
    """仅冻结本地评测所需配置；绝不复制会话、历史、技能、附件或日志。"""
    home = _resolve_config_home(fake=False)
    assert home is not None
    files: dict[str, bytes] = {}
    for name in ("config.toml", "providers.json"):
        path = home / name
        if path.is_file():
            with path.open("rb") as handle:
                data = handle.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                raise ValueError("评测配置文件超过 4 MiB 上限")
            files[name] = data
    # A benchmark must not acquire authority over the author's other workspaces
    # or execute project-external extensions merely because it copied config.
    raw_toml = files.get("config.toml", b"")
    cfg = tomllib.loads(raw_toml.decode("utf-8"))
    workspace = cfg.get("workspace")
    if (
        os.environ.get("XSGENT_ADDITIONAL_DIRS", "").strip()
        or cfg.get("additional_dirs")
        or (isinstance(workspace, dict) and workspace.get("additional_dirs"))
    ):
        raise ValueError("真实评测需要隔离配置（禁止额外工作目录和外部执行扩展）")
    if raw_toml:
        files["config.toml"] = _strip_external_eval_extensions(raw_toml, cfg)
    return files


def _materialize_eval_config(home: Path, files: dict[str, bytes]) -> None:
    """在独立、私有临时 HOME 中提供相同的模型来源及价格表。"""
    for name, data in files.items():
        if name not in ("config.toml", "providers.json"):
            raise ValueError("非法评测配置文件名")
        fd = os.open(home / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)


def _frozen_model_price(model: str | None, files: dict[str, bytes] | None) -> Any:
    """只读冻结配置：绝不在尝试结束后重新读取 Magpie 动态价。"""
    if not model or not files or "config.toml" not in files:
        return None
    from xsgent.config import ModelPrice

    cfg = tomllib.loads(files["config.toml"].decode("utf-8"))
    pricing = cfg.get("pricing")
    if isinstance(pricing, dict) and isinstance(entry := pricing.get(model), dict):
        rates = _validated_price_entry(entry)
        if {"input_per_million", "output_per_million"} <= rates.keys():
            return ModelPrice(model=model, **rates)
    return None


def _price_from_snapshot(model: str, snapshot: dict[str, Any]) -> Any:
    from xsgent.config import ModelPrice

    entry = snapshot.get("pricing")
    if not isinstance(entry, dict):
        return None
    rates = _validated_price_entry(entry)
    if not {"input_per_million", "output_per_million"} <= rates.keys():
        return None
    price = ModelPrice(model=model, **rates)
    return price if price.currency == "USD" else None


def _with_frozen_price(
    files: dict[str, bytes], model: str, snapshot: dict[str, Any],
) -> dict[str, bytes]:
    """将确认费率固化到临时评测 HOME，子进程预算与事后统计用同一真源。"""
    price = _price_from_snapshot(model, snapshot)
    if price is None:
        return files  # 实际真实尝试将在派发前拒绝无定价。
    prior = _frozen_model_price(model, files)
    if prior is not None:
        if prior != price:
            raise ValueError("评测定价快照与配置费率冲突")
        return files
    # 不重写用户配置，仅在内存副本追加缺少的模型定价。
    rates = price.model_dump(exclude={"model"}, exclude_none=True)
    section = f"\n[pricing.{json.dumps(model, ensure_ascii=False)}]\n"
    section += "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in rates.items())
    updated = {**files, "config.toml": files.get("config.toml", b"") + section.encode("utf-8")}
    try:
        if _frozen_model_price(model, updated) != price:
            raise ValueError("评测定价未能冻结")
    except tomllib.TOMLDecodeError as exc:
        raise ValueError("无法追加评测定价，请在 config.toml 显式配置该模型费率") from exc
    return updated


def _read_toml_safely(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _capture_provider_config_snapshot(*, fake: bool) -> dict[str, Any]:
    """采集脱敏后的提供方与运行配置身份（绝不含密钥或凭据）。"""
    snapshot: dict[str, Any] = {
        "base_url": _sanitize_base_url(
            os.environ.get("XSGENT_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
        ),
        "provider": os.environ.get("XSGENT_PROVIDER") or None,
        "api_format": os.environ.get("XSGENT_API_FORMAT") or None,
        "max_turns": os.environ.get("XSGENT_MAX_TURNS") or None,
        "goal_max_rounds": os.environ.get("XSGENT_GOAL_MAX_ROUNDS") or None,
        "llm_timeout_seconds": os.environ.get("XSGENT_LLM_TIMEOUT_SECONDS") or None,
        "max_context_tokens": os.environ.get("XSGENT_MAX_CONTEXT_TOKENS") or None,
    }
    home = _resolve_config_home(fake=fake)
    if home is not None:
        cfg = _read_toml_safely(home / "config.toml")
        if snapshot["base_url"] is None and isinstance(cfg.get("base_url"), str):
            snapshot["base_url"] = _sanitize_base_url(cfg.get("base_url"))
        if snapshot["api_format"] is None and isinstance(cfg.get("api_format"), str):
            snapshot["api_format"] = cfg.get("api_format")
        providers_path = home / "providers.json"
        if providers_path.is_file():
            try:
                pdata = json.loads(providers_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pdata = None
            if isinstance(pdata, dict):
                active = pdata.get("active")
                if isinstance(active, str) and active:
                    snapshot["active_provider_id"] = active
                    for item in pdata.get("providers") or []:
                        if isinstance(item, dict) and item.get("id") == active:
                            snapshot["active_provider_base_url"] = _sanitize_base_url(
                                item.get("base_url")
                                if isinstance(item.get("base_url"), str)
                                else None
                            )
                            snapshot["active_provider_api_format"] = (
                                item.get("api_format")
                                if isinstance(item.get("api_format"), str)
                                else None
                            )
                            break
    return snapshot


_PRICE_RATE_FIELDS = (
    "input_per_million",
    "output_per_million",
    "cached_input_per_million",
    "cache_write_per_million",
    "cache_write_5m_per_million",
    "cache_write_1h_per_million",
)


def _validated_price_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """记录仅限数值费率和三位币种；禁止把任意 JSON 文本带入报告。"""
    result: dict[str, Any] = {}
    for key in _PRICE_RATE_FIELDS:
        if key not in entry:
            continue
        value = entry[key]
        if value is None and key not in ("input_per_million", "output_per_million"):
            result[key] = None
        elif _finite_nonnegative(value):
            result[key] = value
        else:
            raise ValueError("定价快照中的费率必须是非负有限数值")
    if "currency" in entry:
        currency = entry["currency"]
        if (
            not isinstance(currency, str)
            or len(currency) != 3
            or not (currency.isascii() and currency.isalpha())
        ):
            raise ValueError("定价快照中的币种必须是三位字母")
        result["currency"] = currency.upper()
    return result


def _capture_price_snapshot(model: str | None, *, fake: bool) -> dict[str, Any]:
    """采集模型定价快照（仅含费率字段，不含密钥）。"""
    raw_override = os.environ.get("XSGENT_PRICE_SNAPSHOT")
    if raw_override:
        try:
            parsed = json.loads(raw_override)
        except json.JSONDecodeError as exc:
            raise ValueError("定价快照环境变量必须是有效 JSON 对象") from exc
        if not isinstance(parsed, dict):
            raise ValueError("定价快照环境变量必须是有效 JSON 对象")
        entry = parsed.get(model, parsed) if model else parsed
        if not isinstance(entry, dict):
            raise ValueError("定价快照缺少有效模型费率")
        return {
            "source": "env",
            "model": model or "unknown",
            "pricing": _validated_price_entry(entry),
        }

    home = _resolve_config_home(fake=fake)
    if home is not None:
        cfg = _read_toml_safely(home / "config.toml")
        pricing_tbl = cfg.get("pricing")
        if isinstance(pricing_tbl, dict):
            # 不把无关的模型名称或任意配置字段写入报告。
            entry = pricing_tbl.get(model) if model else None
            if isinstance(entry, dict):
                return {
                    "source": "config",
                    "model": model or "unknown",
                    "pricing": _validated_price_entry(entry),
                }
    if not fake and model:
        from xsgent.agent.magpie_prices import magpie_prices

        mp = magpie_prices().get(model)
        if mp is not None and mp.currency == "USD":
            return {
                "source": "magpie",
                "model": model,
                "pricing": _validated_price_entry(mp.model_dump()),
            }
    return {
        "source": "fake_default" if fake else "unconfigured",
        "model": model or "unknown",
        "pricing": None,
    }


def build_balanced_schedule(
    tasks: Sequence[Any],
    strategies: Sequence[str],
    repeat: int,
    *,
    seed: int = 42,
    pilot_tasks: Sequence[str] | None = None,
) -> dict[str, Any]:
    """生成确定性、对内平衡（AB/BA）的冻结执行计划。

    当 ``strategies`` 为 2 个策略时，同一 ``(task, attempt)`` 对内交错 AB/BA，
    由 ``seed`` 决定首对顺序并按 ``(start_offset + task_idx + attempt - 1) % 2`` 轮转，
    同时保证全局、阶段内、每轮次与每任务均尽可能平衡（例如 10 任务 × 3 重复为
    试点 3 AB / 3 BA + 剩余 12 AB / 12 BA = 总计 15 AB / 15 BA）。
    """
    if repeat <= 0:
        raise ValueError("repeat 必须为正整数")
    task_by_id = {str(t.id): t for t in tasks}
    if pilot_tasks is not None:
        pilot_ids = [tid for tid in dict.fromkeys(str(x) for x in pilot_tasks) if tid in task_by_id]
    elif len(tasks) > len(E1_PILOT_TASK_IDS) and all(
        tid in task_by_id for tid in E1_PILOT_TASK_IDS
    ):
        pilot_ids = list(E1_PILOT_TASK_IDS)
    else:
        pilot_ids = []

    pilot_set = set(pilot_ids)
    pilot_group = [task_by_id[tid] for tid in pilot_ids]
    rest_group = [t for t in tasks if str(t.id) not in pilot_set]

    n = len(strategies)
    start_offset = (
        int.from_bytes(hashlib.sha256(f"schedule:{seed}".encode()).digest()[:4], "big") % n
        if n > 0
        else 0
    )

    entries: list[dict[str, Any]] = []
    ab_count = 0
    ba_count = 0
    pilot_ab = 0
    pilot_ba = 0

    def _append_group(group: Sequence[Any], *, is_pilot: bool) -> None:
        nonlocal ab_count, ba_count, pilot_ab, pilot_ba
        for attempt in range(1, repeat + 1):
            for task_idx, task in enumerate(group):
                shift = (start_offset + task_idx + (attempt - 1)) % n if n > 0 else 0
                if n == 2:
                    if shift == 0:
                        pair_strats = [strategies[0], strategies[1]]
                        ab_count += 1
                        if is_pilot:
                            pilot_ab += 1
                    else:
                        pair_strats = [strategies[1], strategies[0]]
                        ba_count += 1
                        if is_pilot:
                            pilot_ba += 1
                else:
                    pair_strats = list(strategies[shift:]) + list(strategies[:shift])
                for strat in pair_strats:
                    entries.append({"attempt": attempt, "task": str(task.id), "strategy": strat})

    _append_group(pilot_group, is_pilot=True)
    _append_group(rest_group, is_pilot=False)

    order_hash = _sha256_json([[e["attempt"], e["task"], e["strategy"]] for e in entries])
    schedule: dict[str, Any] = {
        "policy": SCHEDULE_POLICY,
        "order_hash": order_hash,
        "pilot_tasks": pilot_ids,
        "entries": entries,
    }
    if n == 2:
        schedule["ab_ba_counts"] = {
            "ab": ab_count,
            "ba": ba_count,
            "pilot_ab": pilot_ab,
            "pilot_ba": pilot_ba,
            "remaining_ab": ab_count - pilot_ab,
            "remaining_ba": ba_count - pilot_ba,
        }
    return schedule


def build_experiment_fingerprint(
    tasks: Sequence[Any],
    *,
    model: str | None,
    reasoning_effort: str | None,
    permission_mode: str,
    repeat: int,
    tools_hash: str | None = None,
    prompt_hash: str | None = None,
    task_set_hash: str | None = None,
    harness_info: dict[str, Any] | None = None,
    evaluator_git_sha: str | None = None,
    harness_command: str | None = None,
    order_hash: str | None = None,
    schedule_policy: str | None = None,
    budget_config: dict[str, Any] | None = None,
    provider_config_hash: str | None = None,
    price_snapshot_hash: str | None = None,
) -> dict[str, Any]:
    """生成完整实验指纹，用于严格控制实验变量与可比性校验。"""
    local_info = _read_harness_git_info()
    hinfo = dict(harness_info) if harness_info is not None else local_info
    eval_cmd = harness_command if harness_command is not None else os.environ.get("XSGENT_EVAL_CMD")
    fp: dict[str, Any] = {
        "evaluator_git_sha": (
            evaluator_git_sha if evaluator_git_sha is not None else _read_evaluator_sha()
        ),
        "harness_command": eval_cmd or None,
        "evaluator_source_hash": _sha256_json(
            {
                p.name: _sha256_text(p.read_text(encoding="utf-8"))
                for p in (
                    EVALS_DIR / "paired_benchmark.py",
                    EVALS_DIR / "run.py",
                    EVALS_DIR / "checklib.py",
                )
            }
        ),
        "harness_git_sha": hinfo.get("harness_git_sha"),
        "harness_dirty": bool(hinfo.get("harness_dirty", False)),
        "harness_source_hash": hinfo.get("harness_source_hash"),
        "model": model or "unknown",
        "reasoning_effort": reasoning_effort or "default",
        "permission_mode": permission_mode,
        "repeat": int(repeat),
        "task_set_hash": task_set_hash or compute_task_set_hash(tasks),
        "prompt_hash": prompt_hash or compute_prompt_hash(tasks),
        "tools_hash": tools_hash or compute_tools_hash(),
        "observer_schema_version": OBSERVER_SCHEMA_VERSION,
        "strategy_schema_version": STRATEGY_SCHEMA_VERSION,
        "agents_md_bootstrap_disabled": True,
        "require_verifier_checks_strategies": sorted(
            name for name in DEFAULT_STRATEGIES if STRATEGIES[name].uses_verifier
        ),
        "strategy_instructions_hash": _sha256_json({
            name: spec.instruction for name, spec in STRATEGIES.items()
        }),
    }
    if hinfo.get("harness_artifact_sha256") is not None:
        fp["harness_artifact_sha256"] = hinfo["harness_artifact_sha256"]
    if schedule_policy is not None:
        fp["schedule_policy"] = schedule_policy
    if order_hash is not None:
        fp["order_hash"] = order_hash
    if budget_config is not None:
        fp["budget_config"] = budget_config
    if provider_config_hash is not None:
        fp["provider_config_hash"] = provider_config_hash
    if price_snapshot_hash is not None:
        fp["price_snapshot_hash"] = price_snapshot_hash
    return fp


def _split_comparability(
    fp_a: dict[str, Any],
    fp_b: dict[str, Any],
    *,
    allow_commit_diff: bool = False,
) -> tuple[list[str], list[str]]:
    """检查两组实验指纹的可比性，返回 (不可比较原因列表, 实验自变量说明列表)。

    ``allow_commit_diff=True`` 时，将 ``harness_git_sha``（及双方均干净时的
    ``harness_source_hash``）视为跨提交实验自变量而非混杂因素。
    """
    reasons: list[str] = []
    independent_vars: list[str] = []
    for key in STRICT_COMPARABILITY_FIELDS:
        va = fp_a.get(key)
        vb = fp_b.get(key)
        if va != vb:
            reasons.append(f"{key} 不一致：{va!r} vs {vb!r}")
    if fp_a.get("evaluator_source_hash") != fp_b.get("evaluator_source_hash"):
        reasons.append("evaluator_source_hash 不一致")
    artifact_a = fp_a.get("harness_artifact_sha256")
    artifact_b = fp_b.get("harness_artifact_sha256")
    if bool(artifact_a) != bool(artifact_b):
        reasons.append("源码与已安装产物是不同身份，不可直接混作对照")
    elif artifact_a and artifact_a != artifact_b:
        if allow_commit_diff:
            independent_vars.append("harness_artifact_sha256（实验自变量）不同")
        else:
            reasons.append("harness_artifact_sha256 不一致")
    either_dirty = bool(fp_a.get("harness_dirty") or fp_b.get("harness_dirty"))
    if fp_a.get("harness_source_hash") != fp_b.get("harness_source_hash"):
        if either_dirty:
            reasons.append(
                "harness_source_hash 不一致："
                f"{fp_a.get('harness_source_hash')!r} vs {fp_b.get('harness_source_hash')!r}"
            )
        elif allow_commit_diff:
            independent_vars.append(
                "harness_source_hash（实验自变量）："
                f"{fp_a.get('harness_source_hash')!r} vs {fp_b.get('harness_source_hash')!r}"
            )
    for key in SECONDARY_COMPARABILITY_FIELDS:
        va = fp_a.get(key)
        vb = fp_b.get(key)
        if va is not None and vb is not None and va != vb:
            if key == "harness_git_sha" and allow_commit_diff:
                independent_vars.append(f"harness_git_sha（实验自变量）：{va!r} vs {vb!r}")
            else:
                reasons.append(f"{key} 不一致：{va!r} vs {vb!r}")
    return reasons, independent_vars


def check_comparability(
    fp_a: dict[str, Any],
    fp_b: dict[str, Any],
    *,
    allow_commit_diff: bool = False,
) -> list[str]:
    """检查两组实验指纹是否可公平比较，返回全部不可比较原因。"""
    reasons, _ = _split_comparability(fp_a, fp_b, allow_commit_diff=allow_commit_diff)
    return reasons


# ---------------- 统计与置信区间 ----------------


def _percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(max(0.0, float(v)) for v in values)
    n = len(ordered)
    if n == 1:
        return round(ordered[0], 4)
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 4)


def _mean(values: Sequence[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def wilson_ci_95(wins: int, total: int, z: float = WILSON_Z_95) -> dict[str, float] | None:
    """二项比例的 Wilson 95% 置信区间；total<=0 返回 None。"""
    if total <= 0:
        return None
    p = wins / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    return {
        "low": round(max(0.0, center - margin), 4),
        "high": round(min(1.0, center + margin), 4),
    }


def paired_bootstrap_ci_95(
    diffs: Sequence[float],
    *,
    iterations: int = 2000,
    seed: int = 42,
) -> dict[str, Any] | None:
    """配对差值的确定性 Bootstrap 95% 置信区间；空列表返回 None。"""
    n = len(diffs)
    if n == 0:
        return None
    if n == 1:
        val = round(float(diffs[0]), 4)
        return {"low": val, "high": val, "iterations": 0, "seed": seed}
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(iterations):
        sample_sum = 0.0
        for _ in range(n):
            sample_sum += float(diffs[rng.randrange(n)])
        means.append(sample_sum / n)
    means.sort()
    lo_idx = int(0.025 * (iterations - 1))
    hi_idx = int(0.975 * (iterations - 1))
    return {
        "low": round(means[lo_idx], 4),
        "high": round(means[hi_idx], 4),
        "iterations": iterations,
        "seed": seed,
    }


def summarize_strategy(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """按策略汇总通过率、pass@k、pass^k、成功任务成本、费用覆盖率、耗时分位与审批率。"""
    if not records:
        return {
            "runs": 0,
            "tasks": 0,
            "passed_runs": 0,
            "pass_rate": None,
            "pass_at_k": None,
            "pass_pow_k": None,
            "cost_per_successful_task": None,
            "cost_coverage": 0.0,
            "total_cost_usd": None,
            "duration_p50_s": None,
            "duration_p90_s": None,
            "duration_p95_s": None,
            "tokens_mean": None,
            "usage_coverage": 0.0,
            "human_intervention_rate": 0.0,
            "approval_denied_rate": 0.0,
            "telemetry_known": 0,
            "telemetry_unknown": 0,
            "telemetry_coverage": 0.0,
            "strategy_adherence_rate": None,
            "compliant_runs": 0,
            "non_compliant_runs": 0,
            "unknown_adherence_runs": 0,
            "compliant_subset": {
                "runs": 0,
                "passed_runs": 0,
                "pass_rate": None,
                "cost_per_successful_task": None,
                "duration_p50_s": None,
                "tokens_mean": None,
            },
        }

    by_task: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_task.setdefault(str(rec["task"]), []).append(rec)

    total_runs = len(records)
    passed_runs = sum(1 for r in records if r.get("passed"))
    pass_at_k_vals = [1.0 if any(r.get("passed") for r in rs) else 0.0 for rs in by_task.values()]
    pass_pow_k_vals = [1.0 if all(r.get("passed") for r in rs) else 0.0 for rs in by_task.values()]

    real = any(r.get("fake") is False for r in records)
    known_costs = [r for r in records if _finite_nonnegative(r.get("cost_usd"))]
    cost_records = [
        r for r in known_costs if r.get("fake") is not False or r.get("cost_complete") is True
    ]
    cost_coverage = len(cost_records) / total_runs
    total_cost = sum(float(r["cost_usd"]) for r in known_costs) if known_costs else None
    passed_with_cost = sum(1 for r in cost_records if r.get("passed"))
    cost_per_success = (
        round(total_cost / passed_with_cost, 6)
        if total_cost is not None and passed_with_cost > 0 and (not real or cost_coverage == 1)
        else None
    )

    durations = [
        float(r["duration_s"]) for r in records if isinstance(r.get("duration_s"), int | float)
    ]
    tok_vals = [
        float(r["tokens"]["total_tokens"])
        for r in records
        if isinstance(r.get("tokens"), dict)
        and isinstance(r["tokens"].get("total_tokens"), int | float)
        and (r.get("fake") is not False or r.get("usage_verified") is True)
    ]

    intervened = sum(
        1
        for r in records
        if (r.get("approvals_asked") or 0) > 0 or (r.get("approvals_denied") or 0) > 0
    )
    denied = sum(1 for r in records if (r.get("approvals_denied") or 0) > 0)
    adherence_flags = [
        bool(r["strategy_adhered"]) for r in records if isinstance(r.get("strategy_adhered"), bool)
    ]
    compliant_recs = [r for r in records if r.get("strategy_adhered") is True]
    non_compliant_count = sum(1 for r in records if r.get("strategy_adhered") is False)
    unknown_adherence_count = total_runs - len(compliant_recs) - non_compliant_count

    comp_passed = sum(1 for r in compliant_recs if r.get("passed"))
    comp_costs = [
        r for r in compliant_recs if _finite_nonnegative(r.get("cost_usd"))
        and (r.get("fake") is True or r.get("cost_complete") is True)
    ]
    comp_total_cost = sum(float(r["cost_usd"]) for r in comp_costs) if comp_costs else None
    comp_passed_cost = sum(1 for r in comp_costs if r.get("passed"))
    comp_cost_per_success = (
        round(comp_total_cost / comp_passed_cost, 6)
        if comp_total_cost is not None and comp_passed_cost > 0
        and len(comp_costs) == len(compliant_recs)
        else None
    )
    comp_durations = [
        float(r["duration_s"])
        for r in compliant_recs
        if isinstance(r.get("duration_s"), int | float)
    ]
    comp_toks = [
        float(r["tokens"]["total_tokens"])
        for r in compliant_recs
        if isinstance(r.get("tokens"), dict)
        and isinstance(r["tokens"].get("total_tokens"), int | float)
        and (r.get("fake") is not False or r.get("usage_verified") is True)
    ]
    compliant_subset = {
        "runs": len(compliant_recs),
        "passed_runs": comp_passed,
        "pass_rate": round(comp_passed / len(compliant_recs), 4) if compliant_recs else None,
        "cost_per_successful_task": comp_cost_per_success,
        "cost_coverage": (
            round(len(comp_costs) / len(compliant_recs), 4) if compliant_recs else None
        ),
        "duration_p50_s": _percentile(comp_durations, 0.50),
        "tokens_mean": round(sum(comp_toks) / len(comp_toks), 1) if comp_toks else None,
    }

    return {
        "runs": total_runs,
        "tasks": len(by_task),
        "passed_runs": passed_runs,
        "pass_rate": round(passed_runs / total_runs, 4),
        "pass_at_k": round(sum(pass_at_k_vals) / len(pass_at_k_vals), 4),
        "pass_pow_k": round(sum(pass_pow_k_vals) / len(pass_pow_k_vals), 4),
        "cost_per_successful_task": cost_per_success,
        "cost_coverage": round(cost_coverage, 4),
        "total_cost_usd": round(total_cost, 6) if total_cost is not None else None,
        "duration_p50_s": _percentile(durations, 0.50),
        "duration_p90_s": _percentile(durations, 0.90),
        "duration_p95_s": _percentile(durations, 0.95),
        "tokens_mean": round(sum(tok_vals) / len(tok_vals), 1) if tok_vals else None,
        "usage_coverage": round(len(tok_vals) / total_runs, 4),
        "human_intervention_rate": round(intervened / total_runs, 4),
        "approval_denied_rate": round(denied / total_runs, 4),
        "telemetry_known": len(adherence_flags),
        "telemetry_unknown": total_runs - len(adherence_flags),
        "telemetry_coverage": round(len(adherence_flags) / total_runs, 4),
        "strategy_adherence_rate": (
            round(sum(1 for f in adherence_flags if f) / len(adherence_flags), 4)
            if adherence_flags
            else None
        ),
        "compliant_runs": len(compliant_recs),
        "non_compliant_runs": non_compliant_count,
        "unknown_adherence_runs": unknown_adherence_count,
        "compliant_subset": compliant_subset,
    }


def compare_paired(
    strategy_a: str,
    records_a: Sequence[dict[str, Any]],
    strategy_b: str,
    records_b: Sequence[dict[str, Any]],
    *,
    fingerprint_a: dict[str, Any] | None = None,
    fingerprint_b: dict[str, Any] | None = None,
    allow_commit_diff: bool = False,
    seed: int = 42,
    bootstrap_iterations: int = 2000,
) -> dict[str, Any]:
    """仅在共同任务集合上对两种策略做配对比较，输出胜负平、置信区间与不可比较告警。"""
    tasks_a = {str(r["task"]) for r in records_a}
    tasks_b = {str(r["task"]) for r in records_b}
    common_tasks = sorted(tasks_a & tasks_b)
    only_a = sorted(tasks_a - tasks_b)
    only_b = sorted(tasks_b - tasks_a)

    map_a = {
        (str(r["task"]), int(r.get("attempt", 1))): r
        for r in records_a
        if str(r["task"]) in common_tasks
    }
    map_b = {
        (str(r["task"]), int(r.get("attempt", 1))): r
        for r in records_b
        if str(r["task"]) in common_tasks
    }
    common_keys = sorted(set(map_a) & set(map_b))
    unmatched_pairs = len(set(map_a) ^ set(map_b))

    wins = losses = tie_both_pass = tie_both_fail = 0
    diffs: list[float] = []
    for key in common_keys:
        pa = bool(map_a[key].get("passed"))
        pb = bool(map_b[key].get("passed"))
        diffs.append((1.0 if pa else 0.0) - (1.0 if pb else 0.0))
        if pa and not pb:
            wins += 1
        elif pb and not pa:
            losses += 1
        elif pa and pb:
            tie_both_pass += 1
        else:
            tie_both_fail += 1

    ties = tie_both_pass + tie_both_fail
    decisive = wins + losses
    total_pairs = len(common_keys)
    win_rate = round(wins / decisive, 4) if decisive > 0 else None
    overall_win_rate = round(wins / total_pairs, 4) if total_pairs > 0 else None
    pass_rate_a = (
        round(sum(1 for k in common_keys if map_a[k].get("passed")) / total_pairs, 4)
        if total_pairs > 0
        else None
    )
    pass_rate_b = (
        round(sum(1 for k in common_keys if map_b[k].get("passed")) / total_pairs, 4)
        if total_pairs > 0
        else None
    )
    pass_rate_diff = _mean(diffs)

    incomparable_reasons: list[str] = []
    independent_variables: list[str] = []
    if fingerprint_a is not None and fingerprint_b is not None:
        reasons, ind_vars = _split_comparability(
            fingerprint_a, fingerprint_b, allow_commit_diff=allow_commit_diff
        )
        incomparable_reasons.extend(reasons)
        independent_variables.extend(ind_vars)
    if only_a or only_b:
        incomparable_reasons.append(
            f"任务集合存在非共同任务：仅 {strategy_a} 含 {only_a}，仅 {strategy_b} 含 {only_b}"
        )
    if unmatched_pairs > 0:
        incomparable_reasons.append(f"存在 {unmatched_pairs} 个未配对的 (task, attempt) 样本")
    valid_pairs = sum(
        all(row.get("strategy_adhered") is True and row.get("execution_ok") is True
            and not row.get("budget_failure_reasons")
            for row in (map_a[key], map_b[key]))
        for key in common_keys
    )
    real_pairs = any(
        row.get("fake") is False for key in common_keys for row in (map_a[key], map_b[key])
    )
    if real_pairs and valid_pairs != total_pairs:
        incomparable_reasons.append(
            f"仅 {valid_pairs}/{total_pairs} 组真实配对执行且策略合规，不能判定策略胜出"
        )

    return {
        "strategy_a": strategy_a,
        "strategy_b": strategy_b,
        "common_tasks": common_tasks,
        "common_task_count": len(common_tasks),
        "only_in_a_tasks": only_a,
        "only_in_b_tasks": only_b,
        "total_pairs": total_pairs,
        "unmatched_pairs": unmatched_pairs,
        "valid_strategy_pairs": valid_pairs,
        "wins": wins,
        "ties": ties,
        "tie_both_pass": tie_both_pass,
        "tie_both_fail": tie_both_fail,
        "losses": losses,
        "decisive_pairs": decisive,
        "win_rate": win_rate,
        "overall_win_rate": overall_win_rate,
        "win_rate_ci95_wilson": wilson_ci_95(wins, decisive),
        "pass_rate_a": pass_rate_a,
        "pass_rate_b": pass_rate_b,
        "pass_rate_diff": round(pass_rate_diff, 4) if pass_rate_diff is not None else None,
        "pass_rate_diff_ci95_bootstrap": paired_bootstrap_ci_95(
            diffs, iterations=bootstrap_iterations, seed=seed
        ),
        "comparable": len(incomparable_reasons) == 0,
        "strategy_conclusion_available": len(incomparable_reasons) == 0 and total_pairs > 0,
        "incomparable_reasons": incomparable_reasons,
        "independent_variables": independent_variables,
    }


def compare_reports(
    report_a: dict[str, Any],
    report_b: dict[str, Any],
    *,
    strategy_a: str | None = None,
    strategy_b: str | None = None,
    allow_commit_diff: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    """比较两份已保存的 benchmark JSON 报告。"""
    results_a = report_a.get("results_by_strategy") or {}
    results_b = report_b.get("results_by_strategy") or {}
    if not isinstance(results_a, dict) or not isinstance(results_b, dict):
        raise ValueError("报告缺少 results_by_strategy 字典")
    if strategy_a is None:
        strategy_a = next(iter(results_a), "")
    if strategy_b is None:
        strategy_b = strategy_a if strategy_a in results_b else next(iter(results_b), "")
    if strategy_a not in results_a:
        raise ValueError(f"报告 A 中不存在策略 {strategy_a!r}")
    if strategy_b not in results_b:
        raise ValueError(f"报告 B 中不存在策略 {strategy_b!r}")
    fp_a = dict(report_a.get("fingerprint") or {})
    fp_b = dict(report_b.get("fingerprint") or {})
    fp_a["benchmark_mode"] = report_a.get("mode") or fp_a.get("benchmark_mode")
    fp_b["benchmark_mode"] = report_b.get("mode") or fp_b.get("benchmark_mode")
    return compare_paired(
        f"A:{strategy_a}",
        results_a[strategy_a],
        f"B:{strategy_b}",
        results_b[strategy_b],
        fingerprint_a=fp_a,
        fingerprint_b=fp_b,
        allow_commit_diff=allow_commit_diff,
        seed=seed,
    )


# ---------------- 运行器（真实与离线自检） ----------------


def _strategy_adherence(observed: dict[str, Any], spec: StrategySpec) -> bool | None:
    """判定执行策略是否符合目标策略；遥测缺失/损坏时返回 None（unknown），不伪造合规。"""
    if observed.get("telemetry_status") == "unknown" or observed.get("subagents_spawned") is None:
        return None
    sub_count = int(observed.get("subagents_spawned") or 0)
    branch_used = bool(observed.get("branch_used"))
    wt_used = bool(observed.get("worktree_used"))
    legacy_swarm_used = bool(
        observed.get("legacy_swarm_used")
        if "legacy_swarm_used" in observed
        else observed.get("swarm_used")
    )
    verified_review = bool(
        observed.get("verified_review")
        if "verified_review" in observed
        else observed.get("verifier_used")
    )
    workers_spawned = observed.get("workers_spawned")
    has_worker = (
        (int(workers_spawned) > 0)
        if isinstance(workers_spawned, int)
        else (sub_count > 0 or branch_used)
    )
    if spec.uses_swarm:
        if spec.uses_verifier:
            return (has_worker or legacy_swarm_used) and verified_review
        return legacy_swarm_used or branch_used
    if spec.uses_worktree:
        return sub_count > 0 and wt_used
    if spec.uses_subagent:
        return (
            sub_count > 0 and not wt_used and not legacy_swarm_used
            and not verified_review and not observed.get("verifiers_spawned")
        )
    return (
        sub_count == 0
        and not branch_used
        and not legacy_swarm_used
        and not wt_used
        and not verified_review
    )


def _unknown_observed(reason: str) -> dict[str, Any]:
    return {
        "telemetry_status": "unknown",
        "telemetry_reason": reason,
        "observer_version": OBSERVER_SCHEMA_VERSION,
        "subagents_spawned": None,
        "branch_used": None,
        "worktree_used": None,
        "legacy_swarm_used": None,
        "swarm_used": None,
        "verified_review": None,
        "verifier_used": None,
        "workers_spawned": None,
        "verifiers_spawned": None,
        "review_targets_matched": None,
        "verified_check_receipts": None,
        "valid_approvals": None,
        "valid_rejections": None,
        "unverified_reviews": None,
        "waived_reviews": None,
        "parent_consumed": None,
        "final_delivered": None,
        "unverified_reasons": [reason],
    }


def _receipt_is_valid(receipt: Any, revision: str) -> bool:
    """仅接受由当前 verifier 运行时签发、同版本、有限枚举状态的检查回执。"""
    return (
        isinstance(receipt, dict)
        and receipt.get("source") == "runtime_verification_report"
        and isinstance(receipt.get("receipt_id"), str)
        and bool(receipt["receipt_id"])
        and receipt.get("workspace_revision") == revision
        and receipt.get("status") in {"passed", "failed"}
    )


def _observe_strategy_from_session(
    session_id: str | None, *, sessions_dir: Path | None = None
) -> dict[str, Any]:
    """从会话日志与审计结构提取实际观测到的执行策略指标与独立验收闭环证据。

    严格区分普通 branch、worktree、旧 swarm 与有效独立 verifier review，不混淆策略类别；
    不盲信模型自报 ``reran_checks=True``，要求独立检查回执/工具执行证据且工作区与修订匹配；
    会话缺失、空文件、JSONL 损坏或无有效事件时返回 ``telemetry_status="unknown"``。
    """
    if not session_id:
        return _unknown_observed("missing_session_id")
    try:
        from xsgent.agent.session import SessionStore
        from xsgent.app.audit import build_session_audit

        store = SessionStore(sessions_dir)
        path = store.path_for(session_id)
        if not path.is_file():
            return _unknown_observed("session_file_missing")
        raw_lines = [
            line
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        if not raw_lines:
            return _unknown_observed("session_file_empty")

        parsed_events = 0
        corrupt_lines = 0
        events: list[dict[str, Any]] = []
        for line in raw_lines:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                corrupt_lines += 1
                continue
            if not isinstance(ev, dict):
                corrupt_lines += 1
                continue
            parsed_events += 1
            events.append(ev)

        if corrupt_lines > 0:
            return _unknown_observed("corrupt_jsonl")

        spawned_ids: set[str] = set()
        worker_ids: set[str] = set()
        verifier_ids: set[str] = set()
        reviewer_targets: dict[str, str] = {}
        branch_worktrees: dict[str, str] = {}
        latest_revision: dict[str, str] = {}
        review_events: list[tuple[int, dict[str, Any]]] = []

        execution_seen = False
        legacy_sub_started = 0
        branch_used = False
        worktree_used = False
        legacy_swarm_used = False
        parent_consumed = False
        consumed_at: dict[str, int] = {}
        final_delivered = False
        final_revision: str | None = None
        final_index = -1
        last_branch_or_review_idx = -1

        for idx, ev in enumerate(events):
            ev_type = str(ev.get("type") or "")
            if ev_type in {
                "turn/completed",
                "tool/executed",
                "branch/spawned",
                "branch/completed",
                "branch/reviewed",
                "subagent/started",
                "subagent/completed",
            } or ev_type.startswith("swarm/"):
                execution_seen = True

            if ev_type == "branch/spawned":
                branch_used = True
                last_branch_or_review_idx = idx
                bid = str(ev.get("branch_id") or ev.get("child_id") or f"anon-{idx}")
                spawned_ids.add(bid)
                role = str(ev.get("role") or "")
                if role == "verifier":
                    verifier_ids.add(bid)
                    if ev.get("reviewer_of"):
                        reviewer_targets[bid] = str(ev["reviewer_of"])
                else:
                    worker_ids.add(bid)
                wt = ev.get("worktree_id")
                if wt or ev.get("isolation") == "worktree":
                    worktree_used = True
                    if wt:
                        branch_worktrees[bid] = str(wt)
                rev = ev.get("workspace_revision") or ev.get("head_sha")
                if rev:
                    latest_revision[bid] = str(rev)

            elif ev_type in {"branch/completed", "branch/revision", "worktree/updated"}:
                if ev_type.startswith("branch/"):
                    branch_used = True
                last_branch_or_review_idx = idx
                bid = str(ev.get("branch_id") or ev.get("child_id") or "")
                rev = ev.get("workspace_revision") or ev.get("head_sha")
                if bid and rev:
                    latest_revision[bid] = str(rev)
                if bid and ev.get("worktree_id"):
                    branch_worktrees[bid] = str(ev["worktree_id"])
                    worktree_used = True

            elif ev_type in {"branch/reviewed", "branch/review_invalid"}:
                branch_used = True
                last_branch_or_review_idx = idx
                review_events.append((idx, ev))

            elif ev_type == "branch/consumed":
                branch_used = True
                if ev.get("caller") == "trunk" and ev.get("state") in {"completed", "idle"}:
                    bid = str(ev.get("branch_id") or "")
                    if bid:
                        consumed_at[bid] = idx
                        parent_consumed = True

            elif ev_type == "worktree/applied":
                if not bool(ev.get("check_only", False)):
                    worktree_used = True
                    parent_consumed = True

            elif ev_type == "subagent/started":
                last_branch_or_review_idx = idx
                bid = str(ev.get("branch_id") or ev.get("child_id") or ev.get("id") or "")
                if bid:
                    spawned_ids.add(bid)
                    worker_ids.add(bid)
                else:
                    legacy_sub_started += 1
                if ev.get("isolation") == "worktree" or ev.get("worktree_id"):
                    worktree_used = True

            elif ev_type == "subagent/completed":
                last_branch_or_review_idx = idx
                if ev.get("isolation") == "worktree" or isinstance(ev.get("worktree"), dict):
                    worktree_used = True

            elif ev_type.startswith("swarm/"):
                legacy_swarm_used = True
                last_branch_or_review_idx = idx
                if "review" in ev_type:
                    review_events.append((idx, ev))

            elif ev_type == "tool/executed":
                tool = str(ev.get("tool") or "")
                if tool.startswith("swarm_"):
                    legacy_swarm_used = True

            elif ev_type == "turn/completed":
                if (
                    last_branch_or_review_idx >= 0 and idx > last_branch_or_review_idx
                    and ev.get("status") == "completed"
                ):
                    final_delivered = True
                    final_index = idx
                    final_revision = str(ev.get("workspace_revision") or "") or None

            elif ev_type == "message":
                msg = ev.get("message")
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    for tc in msg.get("tool_calls") or ():
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        tname = str((fn or {}).get("name") or "") if isinstance(fn, dict) else ""
                        if tname.startswith("swarm_"):
                            legacy_swarm_used = True

        if not execution_seen:
            return _unknown_observed("no_execution_events")

        # 逐条核验 branch/reviewed 事件的独立性、检查实证与工作区修订一致性
        review_targets_matched = 0
        verified_check_receipts = 0
        valid_approvals = 0
        valid_rejections = 0
        unverified_reviews = 0
        waived_reviews = 0
        unverified_reasons: set[str] = set()
        target_latest_valid_verdict: dict[str, tuple[bool, str, int]] = {}

        for rev_idx, ev in review_events:
            target_id = str(ev.get("branch_id") or "")
            reviewer_id = str(ev.get("reviewer") or "")
            approve_val = ev.get("approve")
            target_latest_valid_verdict.pop(target_id, None)

            if ev.get("review_items_waived"):
                waived_reviews += 1
                unverified_reviews += 1
                unverified_reasons.add("review_waived")
                continue

            if not reviewer_id:
                unverified_reviews += 1
                unverified_reasons.add("missing_verifier")
                continue

            if reviewer_id == target_id:
                unverified_reviews += 1
                unverified_reasons.add("self_review")
                continue

            if reviewer_targets.get(reviewer_id) != target_id:
                unverified_reviews += 1
                unverified_reasons.add("review_target_mismatch")
                continue

            review_targets_matched += 1

            if ev.get("invalid") is not False or not isinstance(approve_val, bool):
                unverified_reviews += 1
                unverified_reasons.add("review_invalid")
                continue

            if ev.get("reran_checks") is not True:
                unverified_reviews += 1
                unverified_reasons.add("missing_check_evidence")
                continue

            # Worktree 审阅当前未接入目标 checkout 的真实独立验证，拒绝跨树回执。
            if branch_worktrees.get(target_id) or ev.get("worktree_id"):
                unverified_reviews += 1
                unverified_reasons.add("worktree_mismatch")
                continue
            reviewed_rev = str(ev.get("workspace_revision") or "")
            if not ev.get("check_receipts"):
                unverified_reviews += 1
                unverified_reasons.add("missing_check_evidence")
                continue
            if not reviewed_rev or (
                latest_revision.get(target_id) and latest_revision[target_id] != reviewed_rev
            ):
                unverified_reviews += 1
                unverified_reasons.add("stale_workspace_revision")
                continue
            raw_receipts = ev.get("check_receipts")
            inline: list[Any] = raw_receipts if isinstance(raw_receipts, list) else []
            receipts = [r for r in inline if _receipt_is_valid(r, reviewed_rev)]
            if not receipts:
                unverified_reviews += 1
                unverified_reasons.add("missing_check_evidence")
                continue
            # 不允许一个成功回执洗白同版本的失败；重新验收必须明确新版本。
            if approve_val and (
                len(receipts) != len(inline) or any(r["status"] != "passed" for r in receipts)
            ):
                unverified_reviews += 1
                unverified_reasons.add("check_receipt_failed")
                continue
            verified_check_receipts += len({r["receipt_id"] for r in receipts})
            if approve_val:
                valid_approvals += 1
            else:
                valid_rejections += 1
            target_latest_valid_verdict[target_id] = (approve_val, reviewed_rev, rev_idx)

        approved_targets = [
            tid for tid, (is_ok, _, _) in target_latest_valid_verdict.items() if is_ok
        ]
        rejected_without_reverify = [
            tid for tid, (is_ok, _, _) in target_latest_valid_verdict.items() if not is_ok
        ]
        if rejected_without_reverify:
            unverified_reasons.add("rejected_without_reverify")
        if worker_ids - set(approved_targets):
            unverified_reasons.add("workers_without_verified_review")
        # 所有被派发的 worker 都要有验收及验收后的主线检索；不能靠最终文本冒充。
        retrieved = all(
            idx < consumed_at.get(tid, -1) < final_index
            for tid, (ok, _, idx) in target_latest_valid_verdict.items() if ok
        )
        stable_final = bool(final_revision) and all(
            revision == final_revision
            for ok, revision, _ in target_latest_valid_verdict.values() if ok
        )
        if not retrieved:
            unverified_reasons.add("missing_parent_retrieval")
        if not stable_final:
            unverified_reasons.add("final_revision_unverified")

        if not worker_ids and legacy_sub_started == 0 and not legacy_swarm_used:
            unverified_reasons.add("missing_worker")
        if not verifier_ids and not approved_targets:
            unverified_reasons.add("missing_verifier")
        if verifier_ids and not review_events:
            unverified_reasons.add("missing_review")

        verified_review = (
            bool(worker_ids) and worker_ids <= set(approved_targets)
            and not rejected_without_reverify and retrieved and stable_final and final_delivered
        )
        parent_consumed = (retrieved and bool(approved_targets)) or parent_consumed

        sub_count = len(spawned_ids) + legacy_sub_started
        try:
            audit = build_session_audit(store, session_id)
            sub_doc = audit.get("subagents") or {}
            sub_summary = sub_doc.get("summary") or {}
            sub_count = max(sub_count, int(sub_summary.get("count") or 0))
            if int(sub_summary.get("worktree_used") or 0) > 0:
                worktree_used = True
            swarm_doc = sub_doc.get("swarm") or {}
            if isinstance(swarm_doc, dict) and any(
                int(swarm_doc.get(k) or 0) > 0
                for k in ("total_tasks", "tasks_total", "agents", "members")
                if isinstance(swarm_doc.get(k), int | float)
            ):
                legacy_swarm_used = True
        except Exception:
            pass

        if legacy_swarm_used and not verified_review and not review_events:
            unverified_reasons.add("legacy_swarm_unverified")

        return {
            "telemetry_status": "known",
            "observer_version": OBSERVER_SCHEMA_VERSION,
            "subagents_spawned": sub_count,
            "branch_used": branch_used,
            "worktree_used": worktree_used,
            "legacy_swarm_used": legacy_swarm_used,
            "swarm_used": legacy_swarm_used,
            "verified_review": verified_review,
            "verifier_used": verified_review,
            "workers_spawned": len(worker_ids) + legacy_sub_started,
            "verifiers_spawned": len(verifier_ids),
            "review_targets_matched": review_targets_matched,
            "verified_check_receipts": verified_check_receipts,
            "valid_approvals": valid_approvals,
            "valid_rejections": valid_rejections,
            "unverified_reviews": unverified_reviews,
            "waived_reviews": waived_reviews,
            "parent_consumed": parent_consumed,
            "final_delivered": final_delivered,
            "unverified_reasons": [] if verified_review else sorted(unverified_reasons),
        }
    except Exception:
        return _unknown_observed("observer_error")


def _evaluation_execution_spans(session_id: str | None, sessions_dir: Path) -> list[dict[str, Any]]:
    """从根会话的真实准入/逻辑 stream 事件投影相对单调跨度。"""
    if not session_id:
        return []
    from xsgent.agent.session import SessionStore

    spans: list[dict[str, Any]] = []
    try:
        store = SessionStore(sessions_dir)
        for event in store.read_events(session_id):
            if event.get("type") != "llm/budget_admission":
                continue
            kind = event.get("kind")
            if kind == "budget_wait":
                start = event.get("wait_start_mono")
                end = event.get("acquired_mono")
                if end is None:
                    end = event.get("released_mono")
            elif kind == "logical_stream":
                start, end = event.get("start_mono"), event.get("end_mono")
            else:
                continue
            if not _finite_nonnegative(start) or not _finite_nonnegative(end) or end < start:
                continue
            span = {
                key: event[key] for key in (
                    "unit_id", "call_id", "parent_span_id", "outcome", "price_known",
                    "model", "reasoning_effort", "context_window_tokens", "usage",
                    "budget_unknown", "budget_unknown_reason",
                ) if key in event
            }
            span.update(kind=kind, start_ms=float(start) * 1000, end_ms=float(end) * 1000)
            spans.append(span)
    except (OSError, ValueError):
        return []
    if spans:
        origin = min(span["start_ms"] for span in spans)
        for span in spans:
            span["start_ms"] -= origin
            span["end_ms"] -= origin
    return spans


def _approval_counts_from_session(
    session_id: str | None, *, sessions_dir: Path | None = None
) -> tuple[int, int]:
    """从会话日志提取 (approvals_asked, approvals_denied)。"""
    if not session_id:
        return 0, 0
    try:
        from xsgent.agent.session import SessionStore

        store = SessionStore(sessions_dir)
        path = store.path_for(session_id)
        if not path.is_file():
            return 0, 0
        asked = denied = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "turn/completed":
                counts = ev.get("counts") or {}
                asked += int(counts.get("approvals_asked") or 0)
                denied += int(counts.get("approvals_denied") or 0)
        return asked, denied
    except Exception:
        return 0, 0


def _fake_run_task(
    task: Any,
    strategy: StrategySpec,
    *,
    attempt: int,
    seed: int,
) -> dict[str, Any]:
    """离线自检模式：确定性模拟策略差异，零模型调用、零费用。"""
    digest = hashlib.sha256(f"{seed}:{strategy.name}:{task.id}:{attempt}".encode()).digest()
    roll = int.from_bytes(digest[:2], "big") / 65535.0
    # 模拟不同策略在复杂任务上的合理分布差异
    base_prob = {
        "single": 0.62,
        "subagent_readonly": 0.72,
        "subagent_worktree": 0.78,
        "swarm_verified": 0.86,
    }.get(strategy.name, 0.65)
    passed = roll < base_prob
    tok_mult = {
        "single": 1.0,
        "subagent_readonly": 1.25,
        "subagent_worktree": 1.5,
        "swarm_verified": 1.85,
    }.get(strategy.name, 1.0)
    dur_base = {
        "single": 4.0,
        "subagent_readonly": 5.2,
        "subagent_worktree": 7.0,
        "swarm_verified": 8.5,
    }.get(strategy.name, 5.0)
    total_tokens = int((900 + (digest[2] * 7)) * tok_mult)
    prompt_tokens = int(total_tokens * 0.78)
    completion_tokens = total_tokens - prompt_tokens
    duration_s = round(dur_base + (digest[3] / 255.0) * 4.5, 2)
    cost_usd = round(total_tokens * 0.000012, 6)
    asked = 1 if (digest[4] % 5 == 0) else 0
    denied = 1 if (asked and digest[5] % 3 == 0) else 0
    is_branch = strategy.uses_subagent or strategy.uses_swarm
    observed = {
        "telemetry_status": "known",
        "synthetic": True,
        "observer_version": OBSERVER_SCHEMA_VERSION,
        "subagents_spawned": (2 if strategy.uses_verifier else (1 if is_branch else 0)),
        "branch_used": is_branch,
        "worktree_used": strategy.uses_worktree,
        "legacy_swarm_used": False,
        "swarm_used": False,
        "verified_review": strategy.uses_verifier,
        "verifier_used": strategy.uses_verifier,
        "workers_spawned": (1 if is_branch else 0),
        "verifiers_spawned": (1 if strategy.uses_verifier else 0),
        "review_targets_matched": (1 if strategy.uses_verifier else 0),
        "verified_check_receipts": (1 if strategy.uses_verifier else 0),
        "valid_approvals": (1 if strategy.uses_verifier else 0),
        "valid_rejections": 0,
        "unverified_reviews": 0,
        "waived_reviews": 0,
        "parent_consumed": is_branch,
        "final_delivered": True,
        "unverified_reasons": [],
    }
    return {
        "strategy": strategy.name,
        "task": task.id,
        "attempt": attempt,
        "exit_code": 0,
        "execution_ok": True,
        "verification_ok": passed,
        "passed": passed,
        "duration_s": duration_s,
        "tokens": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        },
        "cost_usd": cost_usd,
        "turns": 2 + (digest[6] % 4),
        "tool_calls": 4 + (digest[7] % 6),
        "approvals_asked": asked,
        "approvals_denied": denied,
        "strategy_observed": observed,
        "strategy_adhered": _strategy_adherence(observed, strategy),
        "fake": True,
        "check_output": "fake-pass" if passed else "fake-fail",
    }


def _real_run_task(
    runner: Any,
    task: Any,
    strategy: StrategySpec,
    *,
    attempt: int,
    model: str | None,
    reasoning_effort: str | None,
    permission: str,
    per_attempt_budget_usd: float | None = None,
    command_prefix: Sequence[str] | None = None,
    frozen_config: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    """真实执行一次 xsgent run，复用 evals/run.py 的工作区准备、检查与会话统计。"""
    price = _frozen_model_price(model, frozen_config)
    if per_attempt_budget_usd is not None and (price is None or price.currency != "USD"):
        raise ValueError("真实评测缺少已冻结的 USD 定价，拒绝派发")
    with tempfile.TemporaryDirectory(prefix=f"xsgent-paired-{strategy.name}-{task.id}-") as tmp_dir:
        tmp = Path(tmp_dir)
        workspace = tmp / "work"
        home = tmp / "home"  # 隔离评测会话，避免污染真实 ~/.xsgent/sessions
        home.mkdir(mode=0o700, parents=True)
        if frozen_config is not None:
            _materialize_eval_config(home, frozen_config)
        runner.prepare_workspace(task, workspace)
        scope_note = getattr(runner, "EVAL_WORKSPACE_SCOPE_NOTE", "")
        prompt = (
            f"{strategy.instruction}\n\n{scope_note}\n\n{task.prompt}"
            if scope_note
            else f"{strategy.instruction}\n\n{task.prompt}"
        )
        command = [
            *(command_prefix if command_prefix is not None else runner.xsgent_command()),
            "run",
            "--output-format",
            "json",
            "--permission",
            permission,
            "--cwd",
            str(workspace),
        ]
        if per_attempt_budget_usd is not None:
            command.extend(["--max-budget-usd", str(per_attempt_budget_usd)])
        command.append(prompt)
        env = runner.build_eval_subprocess_env(
            home,
            model=model,
            reasoning_effort=reasoning_effort,
            require_verifier_checks=strategy.uses_verifier,
        )

        record: dict[str, Any] = {
            "strategy": strategy.name,
            "task": task.id,
            "attempt": attempt,
            "fake": False,
        }
        started = time.monotonic()
        payload: dict[str, Any] = {}
        try:
            proc = runner.run_eval_process(
                command,
                cwd=workspace,
                env=env,
                timeout=task.timeout,
            )
            record["exit_code"] = proc.returncode
            try:
                payload = (
                    json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
                )
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict) or not payload:
                payload = {}
                record["error"] = (proc.stderr.strip() or "没有 JSON 输出")[-MAX_CHECK_OUTPUT:]
                record["outcome_unknown"] = True
            elif payload.get("is_error"):
                record["error"] = payload.get("error")
            if payload.get("stop_reason") in ("budget_exceeded", "max_turns", "error", "completed"):
                record["stop_reason"] = payload["stop_reason"]
        except subprocess.TimeoutExpired:
            record["exit_code"] = None
            record["error"] = f"超时（{task.timeout}s）"
            record["outcome_unknown"] = True

        record["duration_s"] = round(time.monotonic() - started, 2)
        raw_usage = payload.get("usage")
        if isinstance(raw_usage, dict) and any(
            isinstance(raw_usage.get(k), int | float)
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
        ):
            record["tokens"] = {
                k: int(raw_usage.get(k, 0))
                for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            }
        else:
            record["tokens"] = None

        session_id = payload.get("session_id")
        sessions_dir = home / "sessions"
        record["observed_harness_sha"] = None
        record["observed_harness_artifact_sha256"] = None
        record["observed_main_models"] = []
        if isinstance(session_id, str) and session_id:
            from xsgent.agent.session import SessionStore

            try:
                store = SessionStore(sessions_dir)
                models: set[str] = set()
                for event in store.read_events(session_id):
                    if event.get("type") == "meta":
                        record["observed_harness_sha"] = event.get("harness_git_sha")
                        record["observed_harness_artifact_sha256"] = event.get(
                            "harness_artifact_sha256"
                        )
                    if event.get("type") == "llm/call" and event.get("purpose") == "main":
                        observed_model = event.get("model")
                        if isinstance(observed_model, str) and observed_model:
                            models.add(observed_model)
                record["observed_main_models"] = sorted(models)
            except (OSError, ValueError):
                pass
        s_stats = dict(
            runner.session_stats(
                session_id,
                sessions_dir=sessions_dir,
                price=price,
            )
        )
        combined_tokens = s_stats.pop("combined_tokens", None)
        main_tokens = s_stats.pop("main_tokens", None)
        subagent_tokens = s_stats.pop("subagent_tokens", None)
        if isinstance(combined_tokens, dict) and combined_tokens.get("total_tokens", 0) > 0:
            record["tokens"] = combined_tokens
        record["main_tokens"] = main_tokens
        record["subagent_tokens"] = subagent_tokens
        record["usage_verified"] = isinstance(combined_tokens, dict) and _finite_nonnegative(
            combined_tokens.get("total_tokens")
        )
        record.update(s_stats)
        asked, denied = _approval_counts_from_session(session_id, sessions_dir=sessions_dir)
        record["approvals_asked"] = asked
        record["approvals_denied"] = denied
        observed = _observe_strategy_from_session(session_id, sessions_dir=sessions_dir)
        record["strategy_observed"] = observed
        record["strategy_adhered"] = _strategy_adherence(observed, strategy)
        record["execution_spans"] = _evaluation_execution_spans(session_id, sessions_dir)
        budget_reasons = sorted({
            str(span.get("budget_unknown_reason") or "unknown")
            for span in record["execution_spans"] if span.get("budget_unknown") is True
        })
        record["budget_failure_reasons"] = budget_reasons
        record["observed_branch_models"] = sorted({
            span["model"] for span in record["execution_spans"]
            if span.get("kind") == "logical_stream" and span.get("unit_id") != "trunk"
            and isinstance(span.get("model"), str)
        })
        if any(reason != "price_unavailable" for reason in budget_reasons):
            # A possibly sent request with no reliable settlement is not covered
            # by the sum of successfully observed logical responses.
            record["cost_complete"] = False
            record["usage_verified"] = False

        answer = payload.get("result") or ""
        check = runner.run_check(task, workspace, answer)
        from xsgent.app.audit.profiling import classify_attempt_diagnostics

        execution_ok = record.get("exit_code") == 0 and not record.get("error")
        record["execution_ok"] = execution_ok
        record["verification_ok"] = check.passed
        record["task_passed"] = bool(check.passed)
        record["evidence_available"] = bool(observed.get("telemetry_status") == "known")
        record["passed"] = bool(execution_ok and check.passed)
        record["check_output"] = check.output
        record["diagnostic_reasons"] = classify_attempt_diagnostics(record, strategy=strategy.name)
        return record


# ---------------- 报告生成与渲染 ----------------


def _observed_matches(expected: Any, observed: Any) -> bool:
    return (
        isinstance(expected, str)
        and isinstance(observed, str)
        and len(observed) in (7, 40, 64)
        and all(ch in "0123456789abcdefABCDEF" for ch in observed)
        and expected.casefold().startswith(observed.casefold())
    )


def _observed_identity_matches(fingerprint: dict[str, Any], rec: dict[str, Any]) -> bool:
    artifact = fingerprint.get("harness_artifact_sha256")
    if artifact is not None:
        return (
            isinstance(artifact, str) and len(artifact) == 64
            and rec.get("observed_harness_artifact_sha256") == artifact
            and rec.get("observed_harness_sha") is None
        )
    return _observed_matches(fingerprint.get("harness_git_sha"), rec.get("observed_harness_sha"))


def _record_total_tokens(rec: dict[str, Any]) -> int | None:
    toks = rec.get("tokens")
    if isinstance(toks, dict) and _finite_nonnegative(toks.get("total_tokens")):
        return int(toks["total_tokens"])
    return None


def _validate_resume_checkpoint(
    prev: dict[str, Any],
    *,
    fingerprint: dict[str, Any],
    strategies: Sequence[str],
    schedule: dict[str, Any] | None = None,
) -> None:
    """校验断点续跑文件的实验指纹、冻结调度与策略集合一致，防止混入不兼容样本。"""
    prev_strats = list((prev.get("results_by_strategy") or {}).keys())
    if prev_strats != list(strategies):
        raise ValueError(f"断点续跑策略集合不一致：{prev_strats!r} != {list(strategies)!r}")
    prev_fp = prev.get("fingerprint")
    if not isinstance(prev_fp, dict):
        raise ValueError("断点续跑文件缺少有效 fingerprint")
    for key in sorted(set(prev_fp) | set(fingerprint)):
        if prev_fp.get(key) != fingerprint.get(key):
            raise ValueError(
                f"断点续跑指纹不一致（{key}）：{prev_fp.get(key)!r} != {fingerprint.get(key)!r}"
            )
    if schedule is not None and prev.get("schedule") != schedule:
        raise ValueError("断点续跑冻结执行顺序不一致")


def _assemble_report(
    *,
    started_at: str,
    fake: bool,
    base: str,
    seed: int,
    fingerprint: dict[str, Any],
    strategy_configs: dict[str, dict[str, Any]],
    results_by_strategy: dict[str, list[dict[str, Any]]],
    strategies: Sequence[str],
    budget_guard: dict[str, Any],
    schedule: dict[str, Any] | None = None,
    provider_snapshot: dict[str, Any] | None = None,
    price_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary_by_strategy = {
        name: summarize_strategy(results_by_strategy[name]) for name in strategies
    }
    comparisons: list[dict[str, Any]] = []
    for name in strategies:
        if name == base:
            continue
        comparisons.append(
            compare_paired(
                name,
                results_by_strategy[name],
                base,
                results_by_strategy[base],
                fingerprint_a=fingerprint,
                fingerprint_b=fingerprint,
                seed=seed,
            )
        )
    report: dict[str, Any] = {
        "schema_version": 1,
        "started_at": started_at,
        "mode": "fake" if fake else "live",
        "baseline": base,
        "seed": seed,
        "fingerprint": fingerprint,
        "budget_guard": budget_guard,
        "strategy_configs": strategy_configs,
        "results_by_strategy": results_by_strategy,
        "summary_by_strategy": summary_by_strategy,
        "comparisons": comparisons,
    }
    if schedule is not None:
        report["schedule"] = schedule
    if provider_snapshot is not None:
        report["provider_snapshot"] = provider_snapshot
    if price_snapshot is not None:
        report["price_snapshot"] = price_snapshot
    return report


def _lock_checkpoint[**P](
    fn: Callable[P, dict[str, Any]],
) -> Callable[P, dict[str, Any]]:
    """Prevent concurrent runs from admitting attempts against the same budget ledger."""

    @functools.wraps(fn)
    def locked(*args: P.args, **kwargs: P.kwargs) -> dict[str, Any]:
        options = cast(dict[str, Any], kwargs)
        path = options.get("checkpoint_path") or options.get("resume_path")
        if path is None:
            return fn(*args, **kwargs)
        checkpoint = Path(path).resolve()
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        lock_path = checkpoint.with_name(checkpoint.name + ".lock")
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise ValueError("评测检查点正在使用或存在未核对锁；禁止并发运行") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            return fn(*args, **kwargs)
        finally:
            lock_path.unlink(missing_ok=True)

    return locked


@_lock_checkpoint
def run_benchmark(
    tasks: Sequence[Any],
    *,
    strategies: Sequence[str] = DEFAULT_STRATEGIES,
    repeat: int = 1,
    model: str | None = None,
    reasoning_effort: str | None = None,
    permission: str = "workspace-write",
    baseline: str | None = None,
    fake: bool = False,
    seed: int = 42,
    max_cost_usd: float | None = None,
    max_tokens: int | None = None,
    per_attempt_budget_usd: float | None = None,
    stop_after_settled: int | None = None,
    stage_max_cost_usd: float | None = None,
    stage_max_tokens: int | None = None,
    pilot_tasks: Sequence[str] | None = None,
    checkpoint_path: Path | None = None,
    resume_path: Path | None = None,
    task_runner: Callable[[Any, StrategySpec, int], dict[str, Any]] | None = None,
    stop_requested: Callable[[], bool] | None = None,
    expected_price: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """执行配对对照评测并返回完整报告字典（支持冻结平衡调度、阶段暂停、累计预算熔断与逐次原子检查点）。"""
    if type(repeat) is not int or repeat <= 0:
        raise ValueError("repeat 必须为正整数")
    if max_cost_usd is not None and (not _finite_nonnegative(max_cost_usd) or max_cost_usd <= 0):
        raise ValueError("max_cost_usd 必须大于 0")
    if max_tokens is not None and (not _finite_nonnegative(max_tokens) or max_tokens <= 0):
        raise ValueError("max_tokens 必须大于 0")
    if per_attempt_budget_usd is not None and (
        not _finite_nonnegative(per_attempt_budget_usd) or per_attempt_budget_usd <= 0
    ):
        raise ValueError("per_attempt_budget_usd 必须为有限正数")
    if stop_after_settled is not None and (
        type(stop_after_settled) is not int or stop_after_settled <= 0
    ):
        raise ValueError("stop_after_settled 必须为正整数")
    if stage_max_cost_usd is not None:
        if not _finite_nonnegative(stage_max_cost_usd) or stage_max_cost_usd <= 0:
            raise ValueError("stage_max_cost_usd 必须为有限正数")
        if max_cost_usd is not None and stage_max_cost_usd > max_cost_usd:
            raise ValueError("stage_max_cost_usd 不得超过预批准总预算 max_cost_usd")
    if stage_max_tokens is not None:
        if type(stage_max_tokens) is not int or stage_max_tokens <= 0:
            raise ValueError("stage_max_tokens 必须为正整数")
        if max_tokens is not None and stage_max_tokens > max_tokens:
            raise ValueError("stage_max_tokens 不得超过预批准总上限 max_tokens")
    if len(set(strategies)) != len(strategies):
        raise ValueError("策略不得重复")
    unknown = [s for s in strategies if s not in STRATEGIES]
    if unknown:
        raise ValueError(f"未知策略：{unknown}；可选：{list(STRATEGIES)}")
    if not strategies:
        raise ValueError("至少需要指定一个策略")
    runner = _load_eval_runner()

    effective_model = model or os.environ.get("XSGENT_MODEL") or ("fake-model" if fake else None)
    if resume_path is not None and not resume_path.is_file():
        raise ValueError("断点续跑文件不存在")
    if not fake:
        if task_runner is not None:
            raise ValueError("注入测试 runner 只允许 fake 模式")
        if not effective_model or max_cost_usd is None or max_tokens is None:
            raise ValueError("真实评测必须明确模型、累计费用与 token 上限")
        if checkpoint_path is None:
            raise ValueError("真实评测必须提供逐次检查点路径")
        if resume_path is not None and resume_path.resolve() != checkpoint_path.resolve():
            raise ValueError("真实续跑必须使用同一份检查点")
        if resume_path is None and checkpoint_path.exists():
            raise ValueError("检查点已存在；请显式续跑或使用新路径")
        missing_tasks = [
            f"{t.id}({','.join(missing)})"
            for t in tasks
            if (missing := list(t.missing_requirements()))
        ]
        if missing_tasks:
            raise ValueError(
                f"真实评测存在缺少外部依赖的任务，禁止静默跳过：{', '.join(missing_tasks)}"
            )

    active_tasks = list(tasks)
    task_map = {str(t.id): t for t in active_tasks}
    schedule = build_balanced_schedule(
        active_tasks,
        strategies,
        repeat,
        seed=seed,
        pilot_tasks=pilot_tasks,
    )
    # Raw private bytes are only retained in memory and isolated per attempt.
    frozen_config = None if fake else _capture_eval_config_files()
    provider_snapshot = _capture_provider_config_snapshot(fake=fake)
    price_snapshot = _capture_price_snapshot(effective_model, fake=fake)
    attempt_config = frozen_config
    if not fake:
        assert effective_model is not None and frozen_config is not None
        price = _price_from_snapshot(effective_model, price_snapshot)
        if expected_price is not None and (price is None or price.model_dump() != expected_price):
            raise ValueError("确认后的模型定价发生变化，拒绝派发")
        attempt_config = _with_frozen_price(frozen_config, effective_model, price_snapshot)
    budget_config: dict[str, Any] = {
        "max_cost_usd": float(max_cost_usd) if max_cost_usd is not None else None,
        "max_tokens": int(max_tokens) if max_tokens is not None else None,
        "per_attempt_budget_usd": (
            float(per_attempt_budget_usd) if per_attempt_budget_usd is not None else None
        ),
    }

    command = runner.xsgent_command() if not fake else None
    target_info = _probe_live_harness(command) if command is not None else None
    fingerprint = build_experiment_fingerprint(
        active_tasks,
        model=effective_model,
        reasoning_effort=reasoning_effort,
        permission_mode=permission,
        repeat=repeat,
        harness_info=target_info,
        tools_hash=target_info.get("tools_hash") if target_info is not None else None,
        harness_command=" ".join(command) if command is not None else None,
        order_hash=schedule["order_hash"],
        schedule_policy=schedule["policy"],
        budget_config=budget_config,
        provider_config_hash=_sha256_json(provider_snapshot),
        price_snapshot_hash=_sha256_json(price_snapshot),
    )

    fingerprint["benchmark_mode"] = "fake" if fake else "live"

    results_by_strategy: dict[str, list[dict[str, Any]]] = {name: [] for name in strategies}
    strategy_configs: dict[str, dict[str, Any]] = {}
    for name in strategies:
        spec = STRATEGIES[name]
        strategy_configs[name] = {
            "title": spec.title,
            "description": spec.description,
            "strategy_prompt_hash": _sha256_text(spec.instruction),
            "uses_subagent": spec.uses_subagent,
            "uses_worktree": spec.uses_worktree,
            "uses_swarm": spec.uses_swarm,
            "uses_verifier": spec.uses_verifier,
        }

    base = (
        baseline
        if baseline in results_by_strategy
        else ("single" if "single" in results_by_strategy else strategies[0])
    )
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")

    settled_keys: set[tuple[int, str, str]] = set()
    spent_cost_usd = 0.0
    spent_tokens = 0
    if resume_path is not None and resume_path.is_file():
        prev = json.loads(resume_path.read_text(encoding="utf-8"))
        _validate_resume_checkpoint(
            prev,
            fingerprint=fingerprint,
            strategies=strategies,
            schedule=schedule,
        )
        if (
            prev.get("mode") != ("fake" if fake else "live")
            or prev.get("seed") != seed
            or prev.get("baseline") != base
        ):
            raise ValueError("断点续跑模式、seed 或基线不一致")
        if prev.get("strategy_configs") != strategy_configs:
            raise ValueError("断点续跑策略配置不一致")
        prior_guard = prev.get("budget_guard") or {}
        if prior_guard.get("in_flight") is not None:
            raise ValueError("存在未结算尝试，需人工核对用量和检查点后才能继续")
        if isinstance(prev.get("started_at"), str):
            started_at = prev["started_at"]
        prev_results = prev.get("results_by_strategy") or {}
        for name in strategies:
            for rec in prev_results.get(name) or []:
                if not isinstance(rec, dict):
                    raise ValueError("断点续跑包含非法记录")
                attempt_no = rec.get("attempt")
                task_id = rec.get("task")
                if (
                    type(attempt_no) is not int
                    or not 1 <= attempt_no <= repeat
                    or task_id not in task_map
                    or rec.get("strategy") != name
                ):
                    raise ValueError("断点续跑包含越界或不一致样本")
                key = (attempt_no, str(task_id), name)
                if key in settled_keys:
                    raise ValueError("断点续跑包含重复样本")
                if (max_cost_usd is not None or stage_max_cost_usd is not None) and (
                    not _finite_nonnegative(rec.get("cost_usd"))
                    or (not fake and rec.get("cost_complete") is not True)
                ):
                    raise ValueError("断点续跑存在未核实费用，不允许继续")
                if (max_tokens is not None or stage_max_tokens is not None) and (
                    _record_total_tokens(rec) is None
                    or (not fake and rec.get("usage_verified") is not True)
                ):
                    raise ValueError("断点续跑存在未核实用量，不允许继续")
                if not fake and not _observed_identity_matches(fingerprint, rec):
                    raise ValueError("断点续跑样本的实际 Harness 版本无法验证")
                if not fake and rec.get("observed_main_models") != [effective_model]:
                    raise ValueError("断点续跑模型观测不一致或缺失")
                settled_keys.add(key)
                results_by_strategy[name].append(rec)
                if _finite_nonnegative(rec.get("cost_usd")):
                    spent_cost_usd += float(rec["cost_usd"])
                tok = _record_total_tokens(rec)
                if tok is not None:
                    spent_tokens += tok

    planned_attempts = len(schedule["entries"])
    stopped_early = False
    stop_reason: str | None = None
    in_flight: dict[str, Any] | None = None

    def _current_guard() -> dict[str, Any]:
        return {
            "max_cost_usd": max_cost_usd,
            "max_tokens": max_tokens,
            "per_attempt_budget_usd": per_attempt_budget_usd,
            "stop_after_settled": stop_after_settled,
            "stage_max_cost_usd": stage_max_cost_usd,
            "stage_max_tokens": stage_max_tokens,
            "spent_cost_usd": round(spent_cost_usd, 6),
            "spent_tokens": spent_tokens,
            "stopped_early": stopped_early,
            "stop_reason": stop_reason,
            "completed_attempts": len(settled_keys),
            "in_flight": in_flight,
            "planned_attempts": planned_attempts,
            "cost_samples_known": sum(
                _finite_nonnegative(r.get("cost_usd")) and (fake or r.get("cost_complete") is True)
                for rows in results_by_strategy.values()
                for r in rows
            ),
            "token_samples_known": sum(
                _record_total_tokens(r) is not None and (fake or r.get("usage_verified") is True)
                for rows in results_by_strategy.values()
                for r in rows
            ),
        }

    def _save_checkpoint() -> None:
        if checkpoint_path is not None:
            _atomic_write_json(
                checkpoint_path,
                _assemble_report(
                    started_at=started_at,
                    fake=fake,
                    base=base,
                    seed=seed,
                    fingerprint=fingerprint,
                    strategy_configs=strategy_configs,
                    results_by_strategy=results_by_strategy,
                    strategies=strategies,
                    budget_guard=_current_guard(),
                    schedule=schedule,
                    provider_snapshot=provider_snapshot,
                    price_snapshot=price_snapshot,
                ),
            )

    def _effective_attempt_budget() -> float | None:
        caps: list[float] = []
        if per_attempt_budget_usd is not None:
            caps.append(float(per_attempt_budget_usd))
        if max_cost_usd is not None:
            caps.append(max(0.0, float(max_cost_usd) - spent_cost_usd))
        if stage_max_cost_usd is not None:
            caps.append(max(0.0, float(stage_max_cost_usd) - spent_cost_usd))
        return min(caps) if caps else None

    for entry in schedule["entries"]:
        if stopped_early:
            break
        attempt = int(entry["attempt"])
        task_id = str(entry["task"])
        name = str(entry["strategy"])
        task = task_map[task_id]
        key = (attempt, task_id, name)
        if key in settled_keys:
            continue

        if stop_requested is not None and stop_requested():
            stopped_early = True
            stop_reason = "operator_paused"
            break
        if max_cost_usd is not None and spent_cost_usd >= max_cost_usd:
            stopped_early = True
            stop_reason = "max_cost_usd_reached"
            break
        if max_tokens is not None and spent_tokens >= max_tokens:
            stopped_early = True
            stop_reason = "max_tokens_reached"
            break
        if stop_after_settled is not None and len(settled_keys) >= stop_after_settled:
            stopped_early = True
            stop_reason = "stop_after_settled_reached"
            break
        if stage_max_cost_usd is not None and spent_cost_usd >= stage_max_cost_usd:
            stopped_early = True
            stop_reason = "stage_max_cost_usd_reached"
            break
        if stage_max_tokens is not None and spent_tokens >= stage_max_tokens:
            stopped_early = True
            stop_reason = "stage_max_tokens_reached"
            break

        if command is not None:
            try:
                unchanged_harness = _probe_live_harness(command) == target_info
            except ValueError:
                unchanged_harness = False
            if compute_task_set_hash(active_tasks) != fingerprint["task_set_hash"]:
                stopped_early = True
                stop_reason = "task_set_changed"
                _save_checkpoint()
                break
            if not unchanged_harness:
                stopped_early = True
                stop_reason = "harness_changed"
                _save_checkpoint()
                break
            try:
                unchanged_route = (
                    _capture_provider_config_snapshot(fake=False) == provider_snapshot
                    and _capture_eval_config_files() == frozen_config
                )
                unchanged_price = (
                    _capture_price_snapshot(effective_model, fake=False) == price_snapshot
                )
            except (ValueError, OSError):
                unchanged_route = unchanged_price = False
            if not unchanged_route or not unchanged_price:
                stopped_early = True
                stop_reason = "provider_config_changed" if not unchanged_route else "price_changed"
                _save_checkpoint()
                break

        if stop_requested is not None and stop_requested():
            stopped_early = True
            stop_reason = "operator_paused"
            break
        spec = STRATEGIES[name]
        # Persist the pending attempt before any potentially billable call.
        in_flight = {"attempt": attempt, "task": task_id, "strategy": name}
        _save_checkpoint()
        if task_runner is not None:
            rec = task_runner(task, spec, attempt)
        elif fake:
            rec = _fake_run_task(task, spec, attempt=attempt, seed=seed)
        else:
            rec = _real_run_task(
                runner,
                task,
                spec,
                attempt=attempt,
                model=effective_model,
                reasoning_effort=reasoning_effort,
                permission=permission,
                command_prefix=command,
                per_attempt_budget_usd=_effective_attempt_budget(),
                frozen_config=attempt_config,
            )

        if (rec.get("attempt"), str(rec.get("task")), rec.get("strategy")) != key:
            raise ValueError("返回样本身份不匹配，保留待核对检查点")
        if not _finite_nonnegative(rec.get("cost_usd")):
            rec["cost_usd"] = None
        if _record_total_tokens(rec) is None:
            rec["tokens"] = None
        if rec.get("outcome_unknown") is True:
            # Retain the pending-attempt marker so even an explicit --resume
            # cannot silently continue spending after ambiguous termination.
            results_by_strategy[name].append(rec)
            stopped_early = True
            stop_reason = "unverified_attempt_outcome"
            _save_checkpoint()
            break
        results_by_strategy[name].append(rec)
        settled_keys.add(key)
        in_flight = None

        cost_val = rec.get("cost_usd")
        if _finite_nonnegative(cost_val):
            spent_cost_usd += float(cost_val)
        tok_val = _record_total_tokens(rec)
        if tok_val is not None:
            spent_tokens += tok_val

        # 价格/用量缺失时不按 0 继续，直接熔断暂停并保留已完成样本
        if not fake and not _observed_identity_matches(fingerprint, rec):
            stopped_early = True
            stop_reason = "unverified_observed_harness"
        elif not fake and rec.get("observed_main_models") != [effective_model]:
            stopped_early = True
            stop_reason = "unverified_observed_model"
        elif not fake and any(
            model != effective_model for model in rec.get("observed_branch_models", [])
        ):
            stopped_early = True
            stop_reason = "unverified_observed_branch_model"
        elif not fake and rec.get("budget_failure_reasons") == ["price_unavailable"]:
            stopped_early = True
            stop_reason = "budget_admission_rejected"
        elif (max_cost_usd is not None or stage_max_cost_usd is not None) and (
            not _finite_nonnegative(cost_val) or (not fake and rec.get("cost_complete") is not True)
        ):
            stopped_early = True
            stop_reason = "unknown_cost_under_budget_limit"
        elif (max_tokens is not None or stage_max_tokens is not None) and (
            tok_val is None or (not fake and rec.get("usage_verified") is not True)
        ):
            stopped_early = True
            stop_reason = "unknown_usage_under_token_limit"
        elif max_cost_usd is not None and spent_cost_usd >= max_cost_usd:
            stopped_early = True
            stop_reason = "max_cost_usd_reached"
        elif max_tokens is not None and spent_tokens >= max_tokens:
            stopped_early = True
            stop_reason = "max_tokens_reached"
        elif (
            len(settled_keys) < planned_attempts
            and stop_after_settled is not None
            and len(settled_keys) >= stop_after_settled
        ):
            stopped_early = True
            stop_reason = "stop_after_settled_reached"
        elif (
            len(settled_keys) < planned_attempts
            and stage_max_cost_usd is not None
            and spent_cost_usd >= stage_max_cost_usd
        ):
            stopped_early = True
            stop_reason = "stage_max_cost_usd_reached"
        elif (
            len(settled_keys) < planned_attempts
            and stage_max_tokens is not None
            and spent_tokens >= stage_max_tokens
        ):
            stopped_early = True
            stop_reason = "stage_max_tokens_reached"

        _save_checkpoint()
        if stopped_early:
            break

    _save_checkpoint()
    return _assemble_report(
        started_at=started_at,
        fake=fake,
        base=base,
        seed=seed,
        fingerprint=fingerprint,
        strategy_configs=strategy_configs,
        results_by_strategy=results_by_strategy,
        strategies=strategies,
        budget_guard=_current_guard(),
        schedule=schedule,
        provider_snapshot=provider_snapshot,
        price_snapshot=price_snapshot,
    )


def _fmt_pct(val: float | None) -> str:
    return "-" if val is None else f"{val * 100:.1f}%"


def _fmt_num(val: float | None, digits: int = 2) -> str:
    return "-" if val is None else f"{val:.{digits}f}"


def _fmt_ci(ci: dict[str, Any] | None, *, pct: bool = False) -> str:
    if ci is None:
        return "-"
    if pct:
        return f"[{ci['low'] * 100:.1f}%, {ci['high'] * 100:.1f}%]"
    return f"[{ci['low']:+.3f}, {ci['high']:+.3f}]"


def format_report_markdown(report: dict[str, Any]) -> str:
    """将评测报告渲染为 Markdown 摘要与表格。"""
    fp = report.get("fingerprint") or {}
    lines = [
        "# 配对对照评测报告",
        "",
        f"- 模式：`{report.get('mode')}` · 基线策略：`{report.get('baseline')}` · "
        f"时间：`{report.get('started_at')}`",
        "",
        "## 实验指纹",
        "",
        "| 字段 | 值 |",
        "| --- | --- |",
    ]
    for key in (
        "evaluator_git_sha",
        "evaluator_source_hash",
        "harness_git_sha",
        "harness_dirty",
        "harness_source_hash",
        "model",
        "reasoning_effort",
        "permission_mode",
        "repeat",
        "task_set_hash",
        "prompt_hash",
        "tools_hash",
        "schedule_policy",
        "order_hash",
        "provider_config_hash",
        "price_snapshot_hash",
        "budget_config",
    ):
        if key in fp:
            lines.append(f"| `{key}` | `{fp.get(key)}` |")
    sched = report.get("schedule") or {}
    ab_ba = sched.get("ab_ba_counts")
    if isinstance(ab_ba, dict):
        lines.append(
            f"| `ab_ba_counts` | `AB={ab_ba.get('ab')} / BA={ab_ba.get('ba')} "
            f"(pilot {ab_ba.get('pilot_ab')}/{ab_ba.get('pilot_ba')})` |"
        )

    guard = report.get("budget_guard") or {}
    if guard:
        lines.extend(
            [
                "",
                "## 预算与进度",
                "",
                f"- 已结算 {guard.get('completed_attempts')} / {guard.get('planned_attempts')}；"
                f"停止原因：{guard.get('stop_reason') or '无'}。",
                f"- 已知费用 USD {guard.get('spent_cost_usd')}；"
                f"已知 token {guard.get('spent_tokens')}；"
                f"完整费用/用量样本 {guard.get('cost_samples_known')} / "
                f"{guard.get('token_samples_known')}。",
            ]
        )
    lines.extend(
        [
            "",
            "## 策略汇总",
            "",
            "| 策略 | 运行数 | 通过率 | pass@k | pass^k | 策略遵守率 | 成功成本($) | 费用覆盖率 | "
            "P50/P90/P95(s) | Token 均值 | 人工介入/拒绝率 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for name, s in (report.get("summary_by_strategy") or {}).items():
        dur = (
            f"{_fmt_num(s.get('duration_p50_s'), 1)}/"
            f"{_fmt_num(s.get('duration_p90_s'), 1)}/"
            f"{_fmt_num(s.get('duration_p95_s'), 1)}"
        )
        human = (
            f"{_fmt_pct(s.get('human_intervention_rate'))} / "
            f"{_fmt_pct(s.get('approval_denied_rate'))}"
        )
        lines.append(
            f"| `{name}` | {s.get('runs', 0)} | {_fmt_pct(s.get('pass_rate'))} | "
            f"{_fmt_pct(s.get('pass_at_k'))} | {_fmt_pct(s.get('pass_pow_k'))} | "
            f"{_fmt_pct(s.get('strategy_adherence_rate'))} | "
            f"{_fmt_num(s.get('cost_per_successful_task'), 4)} | "
            f"{_fmt_pct(s.get('cost_coverage'))} | "
            f"{dur} | {_fmt_num(s.get('tokens_mean'), 0)} | {human} |"
        )

    comps = report.get("comparisons") or []
    if comps:
        lines.extend(
            [
                "",
                "## 配对比较（共同任务集合）",
                "",
                "| 对比 | 共同任务 | 配对数 | 胜/平/负 | 决胜胜率 (Wilson 95%) | "
                "通过率差 (Bootstrap 95%) | 可比较 |",
                "| --- | ---: | ---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for comp in comps:
            lines.append(format_comparison_row(comp))
            for reason in comp.get("incomparable_reasons") or []:
                lines.append(
                    f"> 不可比较告警（{comp['strategy_a']} vs {comp['strategy_b']}）：{reason}"
                )
    return "\n".join(lines)


def format_comparison_row(comp: dict[str, Any]) -> str:
    wlt = f"{comp['wins']}/{comp['ties']}/{comp['losses']}"
    wr = f"{_fmt_pct(comp.get('win_rate'))} {_fmt_ci(comp.get('win_rate_ci95_wilson'), pct=True)}"
    diff = comp.get("pass_rate_diff")
    diff_str = "-" if diff is None else f"{diff:+.3f}"
    delta = f"{diff_str} {_fmt_ci(comp.get('pass_rate_diff_ci95_bootstrap'))}"
    ok = "是" if comp.get("comparable") else "否"
    if comp.get("strategy_conclusion_available") is False:
        wr = "不可判定"
        delta = "不可判定"
    return (
        f"| `{comp['strategy_a']}` vs `{comp['strategy_b']}` | {comp['common_task_count']} | "
        f"{comp['total_pairs']} | {wlt} | {wr} | {delta} | {ok} |"
    )


def format_comparison_markdown(comp: dict[str, Any]) -> str:
    """将单次 --compare 结果渲染为 Markdown。"""
    lines = [
        "# 配对报告对比",
        "",
        "| 对比 | 共同任务 | 配对数 | 胜/平/负 | 决胜胜率 (Wilson 95%) | "
        "通过率差 (Bootstrap 95%) | 可比较 |",
        "| --- | ---: | ---: | :---: | :---: | :---: | :---: |",
        format_comparison_row(comp),
    ]
    ind_vars = comp.get("independent_variables") or []
    if ind_vars:
        lines.extend(["", "## 实验自变量（跨提交允许差异）", ""])
        for item in ind_vars:
            lines.append(f"- {item}")
    reasons = comp.get("incomparable_reasons") or []
    if reasons:
        lines.extend(["", "## 不可比较告警", ""])
        for reason in reasons:
            lines.append(f"- {reason}")
    return "\n".join(lines)


# ---------------- CLI ----------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="单 Agent / 多 Agent / Swarm 配对对照评测框架")
    parser.add_argument(
        "--strategies",
        default=",".join(DEFAULT_STRATEGIES),
        help=f"要评测的策略列表，逗号分隔（可选：{', '.join(STRATEGIES)}）",
    )
    parser.add_argument("--filter", help="只跑 id 含这些子串的任务（逗号分隔）")
    parser.add_argument("--tag", help="只跑含任一指定标签的任务（逗号分隔）")
    parser.add_argument("--difficulty", help="只跑指定难度（逗号分隔）")
    parser.add_argument("--repeat", type=int, default=1, help="每个任务重复次数")
    parser.add_argument("--model", help="模型名（通过 XSGENT_MODEL 传入）")
    parser.add_argument("--reasoning-effort", help="思考强度（如 low/medium/high）")
    parser.add_argument("--permission", default="workspace-write", help="权限预设")
    parser.add_argument("--baseline", help="配对比较的基线策略（默认 single）")
    parser.add_argument("--seed", type=int, default=42, help="Bootstrap 与离线自检随机种子")
    parser.add_argument("--fake", action="store_true", help="离线自检模式，不调用真实模型")
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        help="累计费用上限（USD），超限或未知费用时安全暂停",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        help="累计 token 上限，超限或未知用量时安全暂停",
    )
    parser.add_argument(
        "--per-attempt-budget-usd",
        type=float,
        help="单次尝试传给 CLI 的 --max-budget-usd 上限",
    )
    parser.add_argument(
        "--stop-after-settled",
        type=int,
        help="仅由评测器消费：达到第 N 次已结算边界时主动 checkpoint 并安全暂停（不改实验指纹）",
    )
    parser.add_argument(
        "--stage-max-cost-usd",
        type=float,
        help="可选阶段累计费用准入上限（USD，不得超过 --max-cost-usd，不改实验指纹）",
    )
    parser.add_argument(
        "--stage-max-tokens",
        type=int,
        help="可选阶段累计 token 准入上限（不得超过 --max-tokens，不改实验指纹）",
    )
    parser.add_argument(
        "--pilot-tasks",
        help="可选试点任务 ID 列表（逗号分隔），置于冻结计划最前以支持分阶段暂停与续跑",
    )
    parser.add_argument("--resume", type=Path, help="从已有配对报告检查点断点续跑")
    parser.add_argument("--output", type=Path, help="JSON 报告输出路径")
    parser.add_argument("--markdown-output", type=Path, help="可选 Markdown 报告输出路径")
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="标准输出格式",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("A_JSON", "B_JSON"),
        help="对比两个已保存的评测报告文件",
    )
    parser.add_argument("--strategy-a", help="--compare 时指定报告 A 中的策略")
    parser.add_argument("--strategy-b", help="--compare 时指定报告 B 中的策略")
    parser.add_argument(
        "--allow-commit-diff",
        action="store_true",
        help="跨提交对比时将 harness_git_sha 标为实验自变量，仅对混杂变量判不可比",
    )
    args = parser.parse_args(argv)

    if args.compare:
        path_a, path_b = args.compare
        report_a = json.loads(path_a.read_text(encoding="utf-8"))
        report_b = json.loads(path_b.read_text(encoding="utf-8"))
        comp = compare_reports(
            report_a,
            report_b,
            strategy_a=args.strategy_a,
            strategy_b=args.strategy_b,
            allow_commit_diff=args.allow_commit_diff,
            seed=args.seed,
        )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(comp, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.format == "json":
            print(json.dumps(comp, ensure_ascii=False, indent=2))
        else:
            print(format_comparison_markdown(comp))
        return 0

    runner = _load_eval_runner()
    try:
        tasks = runner.discover_tasks(args.filter, tags=args.tag, difficulty=args.difficulty)
    except Exception as exc:
        print(f"任务加载失败：{exc}", file=sys.stderr)
        return 2
    if not tasks:
        print("没有匹配的任务", file=sys.stderr)
        return 2

    strategies = [s.strip() for s in args.strategies.split(",") if s.strip()]
    pilot_tasks = (
        [s.strip() for s in args.pilot_tasks.split(",") if s.strip()] if args.pilot_tasks else None
    )
    target_output = args.output or args.resume
    report = run_benchmark(
        tasks,
        strategies=strategies,
        repeat=args.repeat,
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        permission=args.permission,
        baseline=args.baseline,
        fake=args.fake,
        seed=args.seed,
        max_cost_usd=args.max_cost_usd,
        max_tokens=args.max_tokens,
        per_attempt_budget_usd=args.per_attempt_budget_usd,
        stop_after_settled=args.stop_after_settled,
        stage_max_cost_usd=args.stage_max_cost_usd,
        stage_max_tokens=args.stage_max_tokens,
        pilot_tasks=pilot_tasks,
        checkpoint_path=target_output,
        resume_path=args.resume,
    )
    md = format_report_markdown(report)
    if args.markdown_output:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_output.write_text(md, encoding="utf-8")
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
