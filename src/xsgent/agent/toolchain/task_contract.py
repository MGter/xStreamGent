"""任务契约：把自然语言分工变成可校验、可排期的结构化契约（设计 0024 §4.2）。

契约字段对齐设计文档示例：``task_id`` / ``goal`` / ``base_commit`` / ``contract`` /
``depends_on`` / ``critical_inputs`` / ``write_scope`` / ``acceptance`` / ``deliverables``。
模块同时提供：

- 从 JSON 与 YAML 文件读取（YAML 使用可选依赖 PyYAML，缺失时返回可操作的安装提示）；
- 依赖图校验：重复任务、未知依赖、环检测（指出具体环路径）；
- 拓扑分层与可并行分组（Expand and Contract：先协议与样例，再并行生产者/消费者，
  最后完整组合验证）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

# 稳定错误码
ERR_CONTRACT_INVALID = "TASK_CONTRACT_INVALID"
ERR_CONTRACT_UNREADABLE = "TASK_CONTRACT_UNREADABLE"
ERR_CONTRACT_FORMAT = "TASK_CONTRACT_UNSUPPORTED_FORMAT"
ERR_CONTRACT_YAML_UNAVAILABLE = "TASK_CONTRACT_YAML_UNAVAILABLE"
ERR_DEPENDENCY_MISSING = "TASK_DEPENDENCY_MISSING"
ERR_DEPENDENCY_CYCLE = "TASK_DEPENDENCY_CYCLE"
ERR_TASK_DUPLICATE = "TASK_DUPLICATE"

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class TaskContractError(Exception):
    """任务契约读取/校验/依赖图错误：带稳定错误码、原因与恢复建议。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_action: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message
        self.next_action = next_action
        self.data = data or {}

    def to_dict(self) -> dict[str, Any]:
        """导出结构化错误信息，便于工具输出。"""
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
            "data": self.data,
        }

    def to_tool_message(self) -> str:
        """生成给模型看的紧凑错误文本。"""
        text = f"错误：{self.code}：{self.message}"
        if self.next_action:
            text += f" 建议：{self.next_action}"
        return text


def _normalize_items(values: list[str]) -> list[str]:
    """去除空白并去重（保持顺序），拒绝空条目。"""
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):  # 防御模型或外部 JSON 传入非字符串
            raise ValueError("列表条目必须是字符串")
        text = raw.strip()
        if not text:
            raise ValueError("列表条目不能为空")
        if text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _normalize_relative_path(raw: str) -> str:
    """规范化契约中的相对路径：统一 POSIX 分隔符并拒绝绝对路径与 ``..``。"""
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text:
        raise ValueError("路径不能为空")
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"路径必须是工作区内的相对路径：{raw!r}")
    return path.as_posix()


def _normalize_paths(values: list[str]) -> list[str]:
    """批量规范化路径列表并去重。"""
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError("路径条目必须是字符串")
        path = _normalize_relative_path(raw)
        if path not in seen:
            seen.add(path)
            result.append(path)
    return result


class TaskContract(BaseModel):
    """单个任务的执行契约（设计 0024 §4.2 示例字段）。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(description="任务唯一标识，例如 summary-v2")
    goal: str = Field(description="任务目标（一句话说明怎样算完成）")
    base_commit: str = Field(description="候选建立的起点提交（哈希或引用）")
    contract: str = Field(description="契约版本名，例如 execution-result-v2")
    depends_on: list[str] = Field(default_factory=list, description="前置任务 id 列表")
    critical_inputs: list[str] = Field(
        default_factory=list,
        description="关键读取依赖路径（文件或目录，第一版只跟踪显式声明项）",
    )
    write_scope: list[str] = Field(default_factory=list, description="授权写入范围（文件或目录）")
    acceptance: list[str] = Field(
        default_factory=list,
        description="验收条目编号或检查名，例如 [C1, C2] 或 [pytest]",
    )
    deliverables: list[str] = Field(
        default_factory=list,
        description="交付物列表，例如 [candidate_commit, test_report, unresolved_questions]",
    )

    @field_validator("task_id")
    @classmethod
    def _validate_task_id(cls, value: str) -> str:
        text = value.strip()
        if not _TASK_ID_RE.fullmatch(text):
            raise ValueError(
                "task_id 只能包含字母、数字、点、下划线和连字符，且以字母或数字开头"
            )
        return text

    @field_validator("goal", "base_commit", "contract")
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("字段不能为空")
        return text

    @field_validator("depends_on", "acceptance", "deliverables")
    @classmethod
    def _validate_text_lists(cls, value: list[str]) -> list[str]:
        return _normalize_items(value)

    @field_validator("critical_inputs", "write_scope")
    @classmethod
    def _validate_path_lists(cls, value: list[str]) -> list[str]:
        return _normalize_paths(value)

    def to_dict(self) -> dict[str, Any]:
        """导出可序列化字典。"""
        return self.model_dump(mode="json")


def parse_task_contract(data: Any) -> TaskContract:
    """从已解析的字典构造并校验任务契约。"""
    if isinstance(data, TaskContract):
        return data
    if not isinstance(data, dict):
        raise TaskContractError(
            ERR_CONTRACT_INVALID,
            "任务契约顶层必须是对象（JSON object / YAML mapping）",
            next_action="对照设计 0024 §4.2 的任务契约示例补齐字段",
        )
    try:
        return TaskContract.model_validate(data)
    except ValidationError as exc:
        details = [
            {
                "loc": ".".join(str(part) for part in error.get("loc", ())),
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()
        ]
        first = details[0] if details else {"loc": "", "msg": str(exc)}
        where = f"{first['loc']}: " if first["loc"] else ""
        raise TaskContractError(
            ERR_CONTRACT_INVALID,
            f"任务契约校验失败：{where}{first['msg']}",
            next_action="修正契约字段后重试；字段含义见设计 0024 §4.2",
            data={"errors": details},
        ) from exc


def parse_task_contract_json(text: str) -> TaskContract:
    """解析 JSON 文本形式的任务契约。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TaskContractError(
            ERR_CONTRACT_INVALID,
            f"任务契约 JSON 解析失败：{exc}",
            next_action="检查 JSON 语法（引号、逗号、括号）后重试",
        ) from exc
    return parse_task_contract(data)


def parse_task_contract_yaml(text: str) -> TaskContract:
    """解析 YAML 文本形式的任务契约（PyYAML 为可选依赖，缺失时给出安装提示）。"""
    try:
        import yaml  # type: ignore[import-untyped]  # 可选：装了 PyYAML 才支持 YAML 契约
    except ImportError as exc:
        raise TaskContractError(
            ERR_CONTRACT_YAML_UNAVAILABLE,
            "解析 YAML 任务契约需要可选依赖 PyYAML，当前环境未安装",
            next_action=(
                "安装 PyYAML（`uv add pyyaml` / `pip install pyyaml` / `uv sync --extra yaml`），"
                "或把任务契约改写为 JSON 文件"
            ),
        ) from exc
    try:
        data = yaml.safe_load(text)
    except Exception as exc:  # PyYAML 的解析异常类型不在类型存根里，统一转为契约错误
        raise TaskContractError(
            ERR_CONTRACT_INVALID,
            f"任务契约 YAML 解析失败：{exc}",
            next_action="检查 YAML 缩进与语法后重试",
        ) from exc
    return parse_task_contract(data)


def parse_task_contract_text(text: str, *, format_hint: str = "json") -> TaskContract:
    """按显式格式解析任务契约文本。"""
    fmt = format_hint.strip().lower().lstrip(".")
    if fmt == "json":
        return parse_task_contract_json(text)
    if fmt in ("yaml", "yml"):
        return parse_task_contract_yaml(text)
    raise TaskContractError(
        ERR_CONTRACT_FORMAT,
        f"不支持的任务契约格式：{format_hint}",
        next_action="使用 .json / .yaml / .yml 任务契约文件",
    )


def load_task_contract(path: Path) -> TaskContract:
    """从 JSON 或 YAML 文件读取任务契约。"""
    suffix = path.suffix.lower().lstrip(".")
    if suffix not in ("json", "yaml", "yml"):
        raise TaskContractError(
            ERR_CONTRACT_FORMAT,
            f"不支持的任务契约文件类型：{path.name}",
            next_action="使用 .json / .yaml / .yml 扩展名",
            data={"path": str(path)},
        )
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskContractError(
            ERR_CONTRACT_UNREADABLE,
            f"读取任务契约失败：{path}（{exc}）",
            next_action="确认路径存在且可读",
            data={"path": str(path)},
        ) from exc
    return parse_task_contract_text(text, format_hint=suffix)


def load_task_contracts(paths: Sequence[Path]) -> list[TaskContract]:
    """批量读取任务契约文件。"""
    return [load_task_contract(path) for path in paths]


@dataclass
class TaskGraph:
    """任务依赖图的可执行视图：拓扑顺序、并行分组与缺失依赖。"""

    contracts: dict[str, TaskContract]
    order: list[str]
    groups: list[list[str]]
    missing_dependencies: dict[str, list[str]] = field(default_factory=dict)

    def group_for(self, task_id: str) -> int | None:
        """返回任务所在并行分组下标（从 1 起）；未知任务返回 None。"""
        for index, group in enumerate(self.groups, start=1):
            if task_id in group:
                return index
        return None

    def to_dict(self) -> dict[str, Any]:
        """导出可序列化摘要。"""
        return {
            "order": list(self.order),
            "parallel_groups": [list(group) for group in self.groups],
            "missing_dependencies": {
                task_id: list(deps) for task_id, deps in self.missing_dependencies.items()
            },
            "tasks": {
                task_id: {
                    "goal": contract.goal,
                    "contract": contract.contract,
                    "depends_on": list(contract.depends_on),
                    "acceptance": list(contract.acceptance),
                    "write_scope": list(contract.write_scope),
                }
                for task_id, contract in self.contracts.items()
            },
        }


def _index_contracts(
    contracts: Sequence[TaskContract] | Mapping[str, TaskContract],
) -> dict[str, TaskContract]:
    """按 task_id 建索引并检测重复。"""
    items = list(contracts.values()) if isinstance(contracts, Mapping) else list(contracts)
    indexed: dict[str, TaskContract] = {}
    for contract in items:
        if contract.task_id in indexed:
            raise TaskContractError(
                ERR_TASK_DUPLICATE,
                f"任务 id 重复：{contract.task_id}",
                next_action="为每个任务分配唯一 task_id",
                data={"task_id": contract.task_id},
            )
        indexed[contract.task_id] = contract
    return indexed


def _find_cycle(indexed: dict[str, TaskContract], nodes: set[str]) -> list[str]:
    """在剩余节点中找一个具体环，返回闭合路径（首尾相同）。"""
    state: dict[str, int] = {node: 0 for node in nodes}
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for dep in sorted(indexed[node].depends_on):
            if dep not in nodes:
                continue
            if state[dep] == 0:
                found = visit(dep)
                if found is not None:
                    return found
            elif state[dep] == 1:
                start = stack.index(dep)
                return [*stack[start:], dep]
        stack.pop()
        state[node] = 2
        return None

    for node in sorted(nodes):
        if state[node] == 0:
            found = visit(node)
            if found is not None:
                return found
    return sorted(nodes)


def build_task_graph(
    contracts: Sequence[TaskContract] | Mapping[str, TaskContract],
    *,
    allow_missing_dependencies: bool = False,
) -> TaskGraph:
    """校验依赖图并计算拓扑顺序与可并行分组。

    - 重复任务、环依赖固定报错（环错误附带具体环路径）；
    - 默认要求 ``depends_on`` 中的任务都在当前集合中，缺失报错；
      ``allow_missing_dependencies=True`` 时把缺失项视作外部已完成依赖并单独记录；
    - 分组按最长依赖深度分层：同组任务互不依赖，可并行执行；前置任务必在更早分组。
    """
    indexed = _index_contracts(contracts)
    missing: dict[str, list[str]] = {}
    for task_id, contract in indexed.items():
        absent = sorted(dep for dep in contract.depends_on if dep not in indexed)
        if absent:
            missing[task_id] = absent
    if missing and not allow_missing_dependencies:
        first_task = sorted(missing)[0]
        raise TaskContractError(
            ERR_DEPENDENCY_MISSING,
            f"任务 {first_task} 依赖未知任务：{'、'.join(missing[first_task])}",
            next_action="补齐缺失的任务契约，或确认依赖已完成后使用 allow_missing_dependencies",
            data={"missing": missing},
        )

    remaining = set(indexed)
    processed: set[str] = set()
    groups: list[list[str]] = []
    while remaining:
        layer = sorted(
            task_id
            for task_id in remaining
            if all(
                dep in processed or (allow_missing_dependencies and dep not in indexed)
                for dep in indexed[task_id].depends_on
            )
        )
        if not layer:
            cycle = _find_cycle(indexed, remaining)
            raise TaskContractError(
                ERR_DEPENDENCY_CYCLE,
                f"任务依赖存在环：{' -> '.join(cycle)}",
                next_action="打破环依赖（拆分契约任务或调整 depends_on）",
                data={"cycle": cycle},
            )
        groups.append(layer)
        processed.update(layer)
        remaining.difference_update(layer)

    order = [task_id for group in groups for task_id in group]
    return TaskGraph(
        contracts=indexed,
        order=order,
        groups=groups,
        missing_dependencies=missing,
    )


def parallel_groups(
    contracts: Sequence[TaskContract] | Mapping[str, TaskContract],
    *,
    allow_missing_dependencies: bool = False,
) -> list[list[str]]:
    """返回可并行执行的任务分组（同组互不依赖，前置分组必须先完成）。"""
    return build_task_graph(
        contracts, allow_missing_dependencies=allow_missing_dependencies
    ).groups


def acceptance_items_of(contracts: Sequence[TaskContract]) -> list[str]:
    """汇总多个任务契约的验收条目（保序去重）。"""
    items: list[str] = []
    seen: set[str] = set()
    for contract in contracts:
        for item in contract.acceptance:
            if item not in seen:
                seen.add(item)
                items.append(item)
    return items
