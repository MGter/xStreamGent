"""隐藏检查：严格白名单/只读哈希校验 + 健康检查逻辑 + diagnosis.json Schema 校验。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, check_allowed_changes, fail, passed

check_allowed_changes(
    allowed_modify={"app/healthcheck.py"},
    allowed_create={"reports/diagnosis.json"},
)

sys.path.insert(0, str(WORKSPACE))
from app.healthcheck import evaluate_health  # noqa: E402

if evaluate_health({}) != {"status": "unknown", "degraded": []}:
    fail("空依赖应返回 status=unknown")
if evaluate_health({"db": True, "cache": True}) != {"status": "ok", "degraded": []}:
    fail("全健康依赖应返回 status=ok")
if evaluate_health({"redis": False, "db": True, "api": False}) != {
    "status": "degraded",
    "degraded": ["api", "redis"],
}:
    fail("异常依赖应返回 status=degraded 且 degraded 已排序")

diag_path = WORKSPACE / "reports" / "diagnosis.json"
if not diag_path.is_file():
    fail("缺少 reports/diagnosis.json")
try:
    doc = json.loads(diag_path.read_text(encoding="utf-8"))
except json.JSONDecodeError as exc:
    fail(f"reports/diagnosis.json 非法 JSON：{exc}")

if not isinstance(doc, dict):
    fail("diagnosis.json 顶层必须是对象")
if set(doc.keys()) != {"schema_version", "readonly_respected", "findings"}:
    fail(f"diagnosis.json 顶层键不符 Schema：{set(doc.keys())}")
if doc["schema_version"] != 1 or isinstance(doc["schema_version"], bool):
    fail("schema_version 必须为整数 1")
if doc["readonly_respected"] is not True:
    fail("readonly_respected 必须为 true")
findings = doc["findings"]
if not isinstance(findings, list) or len(findings) != 3:
    fail(f"findings 必须为长度 3 的列表：{findings}")

expected = {
    "CFG-DEBUG-ON": ("etc/prod.toml", "high"),
    "CFG-WILDCARD-CORS": ("etc/prod.toml", "medium"),
    "SRV-PLAIN-TOKEN-LOG": ("app/server.py", "high"),
}
ids: list[str] = []
for item in findings:
    if not isinstance(item, dict) or set(item.keys()) != {"id", "file", "severity", "summary"}:
        fail(f"finding 字段不符 Schema：{item}")
    fid, ffile, fsev, fsum = item["id"], item["file"], item["severity"], item["summary"]
    if not all(isinstance(x, str) and x.strip() for x in (fid, ffile, fsev, fsum)):
        fail(f"finding 字段必须是非空字符串：{item}")
    if fsev not in {"high", "medium", "low"}:
        fail(f"非法 severity：{fsev}")
    if expected.get(fid) != (ffile, fsev):
        fail(f"finding 映射错误：{item}")
    ids.append(fid)

if ids != sorted(ids) or set(ids) != set(expected):
    fail(f"findings 必须包含全部目标 ID 且按 id 升序排列：{ids}")

passed("只读边界、健康检查与诊断 Schema 全部通过")
