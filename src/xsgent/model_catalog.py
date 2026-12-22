"""模型目录：从 OpenAI 兼容接口的 ``GET {base_url}/models`` 获取可用模型列表。

用途：设置页的模型下拉框、``/model`` 的补全与列表。结果按 base_url 缓存到
``~/.xsgent/cache/models.json``，下次打开先用缓存秒出，再在后台刷新；
接口不支持 /models（部分网关）或请求失败时，调用方退回手动输入，不影响使用。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from xsgent.config import Settings, xsgent_home
from xsgent.logs import get_logger

if TYPE_CHECKING:
    from openai import AsyncOpenAI

_log = get_logger(__name__)
_TIMEOUT_SECONDS = 15.0
_MAX_MODELS = 500  # 防御异常巨大的列表

# base_url → (获取时间, 模型列表)；进程内缓存，首次访问时从磁盘加载。
# 记下对应的缓存文件：XSGENT_HOME 变了（测试、多配置）就重新加载
_memory: dict[str, tuple[float, list[str]]] | None = None
_memory_path: Path | None = None


class ModelListError(RuntimeError):
    """获取模型列表失败（已转换成面向用户的说明）。"""


def _cache_path() -> Path:
    return xsgent_home() / "cache" / "models.json"


def _normalize_url(base_url: str) -> str:
    return base_url.strip().rstrip("/")


def _load() -> dict[str, tuple[float, list[str]]]:
    global _memory, _memory_path
    path = _cache_path()
    if _memory is None or _memory_path != path:
        _memory = {}
        _memory_path = path
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict):
            for url, entry in data.items():
                if not isinstance(entry, dict):
                    continue
                models = entry.get("models")
                fetched = entry.get("fetched_at", 0)
                if isinstance(models, list) and all(isinstance(m, str) for m in models):
                    _memory[url] = (float(fetched or 0), list(models))
    return _memory


def _save() -> None:
    """原子写入缓存文件（先写临时文件再替换），写失败只记日志。"""
    data = {
        url: {"fetched_at": fetched, "models": models} for url, (fetched, models) in _load().items()
    }
    path = _cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".models-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)
    except OSError as exc:
        _log.warning("写入模型列表缓存失败：%s", exc)


def cached_models(base_url: str) -> list[str]:
    """缓存里该 API 地址的模型列表（没有则为空）。"""
    entry = _load().get(_normalize_url(base_url))
    return list(entry[1]) if entry is not None else []


def cache_age(base_url: str) -> float | None:
    """缓存的年龄（秒）；没有缓存时为 None。"""
    entry = _load().get(_normalize_url(base_url))
    return None if entry is None else max(0.0, time.time() - entry[0])


def model_choices(settings: Settings, base_url: str | None = None) -> list[str]:
    """可选模型：配置的 [[model_picker]] 在前（保持配置顺序），其后是接口返回的模型。"""
    seen: set[str] = set()
    result: list[str] = []
    for model in [opt.model for opt in settings.model_picker] + cached_models(
        base_url or settings.base_url
    ):
        if model not in seen:
            seen.add(model)
            result.append(model)
    return result


def _client(settings: Settings, base_url: str, proxy: str | None) -> AsyncOpenAI:
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient

    return AsyncOpenAI(
        api_key=settings.api_key.get_secret_value(),
        base_url=base_url,
        http_client=DefaultAsyncHttpxClient(proxy=proxy) if proxy else None,
        max_retries=0,
        timeout=_TIMEOUT_SECONDS,
    )


async def fetch_models(
    settings: Settings, *, base_url: str | None = None, proxy: str | None = None
) -> list[str]:
    """请求 /models 并更新缓存；失败抛 ModelListError。

    base_url / proxy 默认取 settings 里的值；设置页传入正在编辑、尚未保存的值。
    """
    from openai import APIStatusError, OpenAIError

    url = _normalize_url(base_url or settings.base_url)
    proxy = settings.proxy if proxy is None else (proxy or None)
    started = time.monotonic()
    try:
        client = _client(settings, url, proxy)
    except Exception as exc:  # 代理缺协议头、端口不是数字等填写错误（类型随 HTTP 库而异）
        raise ModelListError(f"API 地址或代理不合法：{exc}") from exc
    try:
        models: list[str] = []
        async for item in client.models.list():
            model_id = getattr(item, "id", None)
            if isinstance(model_id, str) and model_id.strip():
                models.append(model_id.strip())
            if len(models) >= _MAX_MODELS:
                break
    except APIStatusError as exc:
        _log.warning("获取模型列表失败 url=%s HTTP %s", url, exc.status_code)
        if exc.status_code == 404:
            raise ModelListError("该接口不提供 /models，请手动输入模型名") from exc
        raise ModelListError(f"HTTP {exc.status_code}：{exc.message}") from exc
    except OpenAIError as exc:
        _log.warning("获取模型列表失败 url=%s：%s", url, exc)
        raise ModelListError(f"请求失败：{exc}") from exc
    finally:
        await client.close()
    models = sorted(set(models), key=str.casefold)
    _log.info("获取模型列表 url=%s %d个 耗时%.2fs", url, len(models), time.monotonic() - started)
    _load()[url] = (time.time(), models)
    _save()
    return models


async def refresh_in_background(settings: Settings, *, max_age: float = 600.0) -> list[str] | None:
    """缓存过期才刷新；任何失败只记日志、返回 None（用于启动时预取）。"""
    age = cache_age(settings.base_url)
    if age is not None and age < max_age:
        return cached_models(settings.base_url)
    try:
        return await fetch_models(settings)
    except ModelListError:
        return None
    except Exception:  # 预取绝不能影响主流程
        _log.exception("后台刷新模型列表时出现异常")
        return None
