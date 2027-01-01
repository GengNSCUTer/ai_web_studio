"""最终回答的流式协议检查。错误只公开固定代码，不附带响应原文。"""

import json
import math
import random
from typing import Literal, TypeGuard

from openai import APIStatusError


class ProviderStreamError(RuntimeError):
    def __init__(self, code: Literal["provider_stream_invalid", "provider_stream_incomplete", "provider_refused"]):
        super().__init__(code)


def is_provider_busy(exc: BaseException) -> TypeGuard[APIStatusError]:
    return isinstance(exc, APIStatusError) and exc.status_code in (429, 500, 503)


def retry_delay(exc: BaseException) -> float | None:
    """仅返回 Worker 可采用的等待秒数。HTTP 日期、歧义值和过长等待均放弃补试。"""
    if not is_provider_busy(exc):
        return None
    headers = exc.response.headers
    if any(item.strip().lower() == "false" for item in headers.get_list("x-should-retry", split_commas=True)):
        return None
    delays = []
    for name, scale in (("retry-after-ms", 1000), ("retry-after", 1)):
        if name in headers:
            raw = headers[name].strip()
            whole, dot, fraction = raw.partition(".")
            if not raw.isascii() or not whole.isdecimal() or (dot and not fraction.isdecimal()):
                return None
            delay = float(raw) / scale
            if not math.isfinite(delay) or delay > 10:
                return None
            delays.append(delay)
    return max(delays) if delays else random.uniform(0.45, 0.55)


def parse_frame(raw):
    try:
        data = json.loads(raw)
    except ValueError:
        raise ProviderStreamError("provider_stream_invalid") from None
    if not isinstance(data, dict) or "error" in data:
        raise ProviderStreamError("provider_stream_invalid")
    return data


def field(item, name):
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


def text_field(item, name):
    value = field(item, name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ProviderStreamError("provider_stream_invalid")
    return value


def text_delta(delta):
    """仅接受文字和推理。本轮未请求工具，工具输出和拒答都不能当作空答。"""
    if text_field(delta, "refusal"):
        raise ProviderStreamError("provider_refused")
    if (field(delta, "role") in ("tool", "function") or field(delta, "reasoning_details") not in (None, [])
            or field(delta, "tool_calls") not in (None, []) or field(delta, "function_call") is not None
            or field(delta, "audio") is not None):
        raise ProviderStreamError("provider_stream_invalid")
    reasoning = [text_field(delta, name) for name in ("reasoning_content", "reasoning", "thinking")]
    return next(filter(None, reasoning), ""), text_field(delta, "content")


def openai_delta(chunk, finished):
    """SDK 消费 [DONE]，这里以唯一选择的 finish_reason 为准，末尾允许单独计量帧。"""
    choices = field(chunk, "choices")
    if choices == [] and field(chunk, "usage") is not None:
        return None
    if finished or not isinstance(choices, list) or len(choices) != 1:
        raise ProviderStreamError("provider_stream_invalid")
    choice = choices[0]
    index = field(choice, "index")
    reason = field(choice, "finish_reason")
    if type(index) is not int or index != 0:
        raise ProviderStreamError("provider_stream_invalid")
    if reason == "content_filter":
        raise ProviderStreamError("provider_refused")
    if reason not in (None, "stop", "length"):
        raise ProviderStreamError("provider_stream_invalid")
    delta = field(choice, "delta")
    if not isinstance(delta, dict) and not hasattr(delta, "content"):
        raise ProviderStreamError("provider_stream_invalid")
    thinking, content = text_delta(delta)
    return thinking, content, reason
