from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
from typing import Literal

import httpx

from app.core.config import settings


class ProviderOutputLimit(ValueError):
    """模型达到输出限制，返回的正文或工具参数可能不完整。"""


@lru_cache(maxsize=4)
def _model_token_limits(value: str) -> dict[tuple[str, str, str], tuple[int, int | None]]:
    limits = {}
    for entry in json.loads(value):
        key = (entry["provider"], entry["base_url"].rstrip("/"), entry["model"])
        window, output = entry["context_window"], entry.get("max_output_tokens")
        if (type(window) is not int or window < 2 or
                (output is not None and (type(output) is not int or output < 1)) or key in limits):
            raise ValueError("模型 Token 限额无效或重复")
        limits[key] = (window, output)
    return limits


def resolve_model_token_limits(provider: str, base_url: str, model: str | None) -> tuple[int, int | None] | None:
    return _model_token_limits(settings.provider_model_token_limits).get((provider, base_url.rstrip("/"), model or ""))


PromptCacheMode = Literal[
    "none",
    "provider_automatic",
    "server_automatic",
    "explicit_breakpoint",
]


@dataclass(frozen=True)
class ProviderCapabilities:
    """Request and observability features that are safe for one provider family."""

    family: str
    prompt_cache_mode: PromptCacheMode
    request_cache_key_field: str | None = None
    request_cache_key_in_extra_body: bool = False
    request_stream_usage: bool = False
    try_native_tools: bool = False
    json_mode: bool = False
    cache_usage_support: Literal["none", "provider", "server_config"] = "none"


def resolve_provider_capabilities(*, provider_type: str, base_url: str) -> ProviderCapabilities:
    normalized_type = (provider_type or "").strip().lower()
    host = _normalized_host(base_url)

    if normalized_type == "anthropic":
        return ProviderCapabilities(
            family="anthropic",
            prompt_cache_mode="explicit_breakpoint",
            cache_usage_support="provider",
        )
    if normalized_type == "ollama":
        return ProviderCapabilities(family="ollama", prompt_cache_mode="none", json_mode=True)
    if normalized_type == "vllm":
        return ProviderCapabilities(
            family="vllm",
            prompt_cache_mode="server_automatic",
            request_cache_key_field="cache_salt",
            request_cache_key_in_extra_body=True,
            request_stream_usage=True,
            json_mode=True,
            try_native_tools=True,
            # vLLM only returns cached token details when its server is started
            # with the corresponding prompt-token-details option.
            cache_usage_support="server_config",
        )
    if host == "api.deepseek.com" and is_deepseek_endpoint(base_url):
        return ProviderCapabilities(
            family="deepseek",
            prompt_cache_mode="provider_automatic",
            request_stream_usage=True,
            json_mode=True,
            cache_usage_support="provider",
        )
    if host == "api.openai.com":
        return ProviderCapabilities(
            family="openai",
            prompt_cache_mode="provider_automatic",
            request_cache_key_field="prompt_cache_key",
            request_stream_usage=True,
            json_mode=True,
            try_native_tools=True,
            cache_usage_support="provider",
        )
    if host in {"api.siliconflow.cn", "api.siliconflow.com"}:
        return ProviderCapabilities(
            family="siliconflow",
            try_native_tools=True,
            prompt_cache_mode="provider_automatic",
            # SiliconFlow documents cache hit/miss usage, but not OpenAI's
            # prompt_cache_key request field. Stable prefixes are sufficient.
            cache_usage_support="provider",
        )
    return ProviderCapabilities(
        family="openai_compatible",
        prompt_cache_mode="none",
    )


def supports_low_effort_planning(provider_type: str, base_url: str, model_name: str) -> bool:
    return (provider_type == "openai-compatible" and model_name == "deepseek-flash"
            and resolve_provider_capabilities(provider_type=provider_type, base_url=base_url).family == "deepseek")


def _normalized_host(base_url: str) -> str:
    try:
        return (httpx.URL(base_url).host or "").lower()
    except Exception:
        return ""


def is_deepseek_endpoint(base_url: str) -> bool:
    """仅官方 HTTPS 端点使用专属参数，不能根据模型名推断转发服务的能力。"""
    try:
        url = httpx.URL(base_url)
        return url.scheme == "https" and url.host == "api.deepseek.com" and url.port in (None, 443)
    except (httpx.InvalidURL, TypeError):
        return False
