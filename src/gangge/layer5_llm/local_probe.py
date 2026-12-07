"""Probe metadata from local OpenAI-compatible inference servers.

本地模型最常踩的坑不是接口不通，而是"窗口填错了"：程序默认按 128K 算，
实际模型只有 8K/32K，一上来就把 prompt 撑爆。这里直接问服务端要真实
窗口，用户不用手填。

各家的字段并不统一，所以按厂商分别取：

* llama.cpp  ``GET /props`` → ``default_generation_settings.n_ctx``
* Ollama     ``POST /api/show`` → ``model_info[*].context_length``
* LM Studio  ``GET /api/v0/models`` → ``max_context_length``
* vLLM       ``GET /v1/models`` → ``max_model_len``

探测失败一律返回 0，调用方回退到原来的默认值——不能因为服务没开就阻塞启动。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

_CACHE: dict[tuple[str, str, str], tuple[float, int]] = {}
_CACHE_TTL = 60.0
_TIMEOUT = 0.6

#: 低于 2K 或高于 2M 的值基本是解析错了，不要拿它去覆盖配置。
_MIN_TOKENS = 2_048
_MAX_TOKENS = 2_000_000


def _root(base_url: str) -> str:
    root = (base_url or "").rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return root


def _sane(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if _MIN_TOKENS <= number <= _MAX_TOKENS else 0


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": "Bearer not-needed"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def _post_json(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer not-needed",
        },
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def _detect_llamacpp(base_url: str) -> int:
    try:
        data = _get_json(_root(base_url) + "/props")
        settings = data.get("default_generation_settings") or {}
        value = _sane(settings.get("n_ctx") or data.get("n_ctx"))
        if value:
            return value
    except Exception:  # noqa: BLE001 - 老版本没有 /props
        pass
    try:
        data = _get_json(base_url.rstrip("/") + "/models")
        first = (data.get("data") or [{}])[0]
        return _sane((first.get("meta") or {}).get("n_ctx_train"))
    except Exception:  # noqa: BLE001
        return 0


def _detect_lmstudio(base_url: str) -> int:
    for url in (_root(base_url) + "/api/v0/models", base_url.rstrip("/") + "/models"):
        try:
            data = _get_json(url)
            first = (data.get("data") or [{}])[0]
            value = _sane(
                first.get("max_context_length") or first.get("loaded_context_length")
            )
            if value:
                return value
        except Exception:  # noqa: BLE001
            continue
    return 0


def _detect_ollama(base_url: str, model: str) -> int:
    if model:
        try:
            data = _post_json(_root(base_url) + "/api/show", {"name": model})
            info = data.get("model_info") or {}
            for key, value in info.items():
                if key.endswith(".context_length"):
                    amount = _sane(value)
                    if amount:
                        return amount
        except Exception:  # noqa: BLE001
            pass
    try:
        data = _get_json(_root(base_url) + "/api/ps")
        for item in data.get("models") or []:
            amount = _sane(item.get("context_length"))
            if amount:
                return amount
    except Exception:  # noqa: BLE001
        pass
    return 0


def _detect_vllm(base_url: str) -> int:
    try:
        data = _get_json(base_url.rstrip("/") + "/models")
        first = (data.get("data") or [{}])[0]
        return _sane(first.get("max_model_len"))
    except Exception:  # noqa: BLE001
        return 0


def _detect(provider: str, base_url: str, model: str) -> int:
    provider = (provider or "").lower()
    if provider == "llamacpp":
        return _detect_llamacpp(base_url)
    if provider == "lmstudio":
        return _detect_lmstudio(base_url)
    if provider == "ollama":
        return _detect_ollama(base_url, model)
    if provider == "vllm":
        return _detect_vllm(base_url)
    return 0


def detect_context_window(provider: str, base_url: str, model: str = "") -> int:
    """返回本地服务上报的上下文窗口；拿不到返回 0。

    结果缓存 60 秒：桌面端每开一个任务都会重新构造适配器，但没必要每次都
    去问一遍服务端。
    """
    key = (provider or "", (base_url or "").rstrip("/"), model or "")
    now = time.time()
    cached = _CACHE.get(key)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    value = _detect(provider, base_url, model)
    _CACHE[key] = (now, value)
    if value:
        logger.info("[LLM] %s 上下文窗口自动识别：%s tokens", provider, value)
    return value
