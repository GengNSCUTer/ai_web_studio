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
from app.services.provider_stream import ProviderStreamError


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


def parse_json_object(raw: str, *, allow_empty=False) -> dict:
    """仅原生无参工具允许空对象，不从自然语言、围栏或截断响应中猜测参数。"""
    try:
        if isinstance(raw, str):
            value = jiter.from_json(raw.encode(), allow_inf_nan=False, catch_duplicate_keys=True,
                                    partial_mode=False, cache_mode="none")
            if isinstance(value, dict) and (value or allow_empty) and _finite(value):
                return value
    except (ValueError, TypeError, OverflowError):
        pass
    raise StructuredOutputError("未收到符合约定的完整 JSON 对象")


def _validate(raw: str, schema: type[Model]) -> Model:
    value = parse_json_object(raw)
    try:
        return schema.model_validate(value, strict=True, extra="forbid")
    except (ValueError, TypeError, OverflowError):
        pass
    raise StructuredOutputError("未收到符合约定的完整 JSON 对象")


async def request_structured_text(provider: ChatProviderService, *, timeout: float | None, **options) -> str:
    """一次受限请求。规划器沿用外层整轮截止时间，并在调用侧生成安全字段反馈。"""
    kind = options["provider_type"]
    if kind in OPENAI_COMPATIBLE_PROVIDER_TYPES and resolve_provider_capabilities(
            provider_type=kind, base_url=options["base_url"]).json_mode:
        options["response_format"] = {"type": "json_object"}
    token = bounded_requests.set(True)
    try:
        raw = await asyncio.wait_for(provider.complete_chat(**options, require_complete=True), timeout=timeout)
    except (json.JSONDecodeError, UnicodeDecodeError):
        # HTTP 200 的响应体也可能不是 JSON，解码异常本身保留了原始字节。
        raw = ""
    finally:
        bounded_requests.reset(token)
    return raw


async def complete_structured(
    provider: ChatProviderService, *, schema: type[Model], timeout: float, provider_type: str,
    base_url: str, api_key: str | None, model_name: str, messages: list[dict[str, Any]],
    temperature: float, max_tokens: int, top_p: float | None = None,
) -> Model:
    """只请求一次。已知支持 JSON 的兼容端启用对象模式，其余沿用文本补全。"""
    options: dict[str, Any] = {}
    if top_p is not None:
        options["top_p"] = top_p
    try:
        raw = await request_structured_text(provider, timeout=timeout, provider_type=provider_type, base_url=base_url,
                                            api_key=api_key, model_name=model_name, messages=messages,
                                            temperature=temperature, max_tokens=max_tokens, **options)
    except ProviderStreamError:
        # 显式拒答在原有结构化调用中仍按未取得有效对象处理。
        raw = ""
    return _validate(raw, schema)
