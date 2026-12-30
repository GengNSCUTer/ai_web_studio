"""非流式结构化补全。请求计费和失败后的业务选择由调用方负责。"""

import asyncio
import json
import math
from typing import Any, TypeVar

import httpx
import jiter
from openai import APIError
from pydantic import BaseModel

from app.services.chat_provider_service import OPENAI_COMPATIBLE_PROVIDER_TYPES, ChatProviderService, bounded_requests
from app.services.provider_capabilities import resolve_provider_capabilities


Model = TypeVar("Model", bound=BaseModel)


class StructuredOutputError(ValueError):
    """没有取得符合约定的完整对象。错误信息不包含原文。"""


# 仅在请求边界降级。应用的预算、授权和取消信号仍交给上层处理。
REQUEST_ERRORS = (StructuredOutputError, APIError, httpx.HTTPError, TimeoutError, ConnectionError, RuntimeError)


def _finite(value) -> bool:
    # 禁用 NaN 和 Infinity 字面量后，合法数字的指数仍可能让浮点数溢出。
    if isinstance(value, dict):
        return all(map(_finite, value.values()))
    if isinstance(value, list):
        return all(map(_finite, value))
    return not isinstance(value, float) or math.isfinite(value)


def _validate(raw: str, schema: type[Model]) -> Model:
    try:
        if isinstance(raw, str):
            value = jiter.from_json(raw.encode(), allow_inf_nan=False, catch_duplicate_keys=True,
                                    partial_mode=False, cache_mode="none")
            if isinstance(value, dict) and value and _finite(value):
                return schema.model_validate(value, strict=True, extra="forbid")
    except (ValueError, TypeError, OverflowError):
        # 解析器和字段错误可能带有键名或原始输入，不把异常链交给调用方。
        pass
    raise StructuredOutputError("未收到符合约定的完整 JSON 对象")


async def complete_structured(
    provider: ChatProviderService, *, schema: type[Model], timeout: float, provider_type: str,
    base_url: str, api_key: str | None, model_name: str, messages: list[dict[str, Any]],
    temperature: float, max_tokens: int, top_p: float | None = None,
) -> Model:
    """只请求一次。已知支持 JSON 的兼容端启用对象模式，其余沿用文本补全。"""
    options: dict[str, Any] = {}
    if top_p is not None:
        options["top_p"] = top_p
    if provider_type in OPENAI_COMPATIBLE_PROVIDER_TYPES and resolve_provider_capabilities(
            provider_type=provider_type, base_url=base_url).json_mode:
        options["response_format"] = {"type": "json_object"}
    token = bounded_requests.set(True)
    try:
        raw = await asyncio.wait_for(provider.complete_chat(
            provider_type=provider_type, base_url=base_url, api_key=api_key, model_name=model_name, messages=messages,
            temperature=temperature, max_tokens=max_tokens, require_complete=True, **options), timeout=timeout)
    except (json.JSONDecodeError, UnicodeDecodeError):
        # HTTP 200 的响应体也可能不是 JSON，解码异常本身保留了原始字节。
        raw = ""
    finally:
        bounded_requests.reset(token)
    return _validate(raw, schema)
