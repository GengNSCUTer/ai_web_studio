import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from app.core.config import settings
from app.services.provider_capabilities import ProviderOutputLimit, resolve_model_token_limits
from app.services.provider_client_pool import ProviderClientPool, get_provider_client_pool


@dataclass(frozen=True)
class OllamaChatEvent:
    type: str
    text: str = ""
    data: dict | None = None


class OllamaService:
    def __init__(
        self,
        base_url: str | None = None,
        *,
        client_pool: ProviderClientPool | None = None,
    ):
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")
        self._client_pool = client_pool

    @asynccontextmanager
    async def _http_client(self):
        pool = self._client_pool or get_provider_client_pool()
        if pool is not None:
            async with pool.acquire_http(provider_type="ollama", base_url=self.base_url, api_key=None) as client:
                yield client
        else:
            async with httpx.AsyncClient(timeout=None) as client:
                yield client

    async def list_models(self) -> list[str]:
        async with self._http_client() as client:
            response = await client.get(f"{self.base_url}/api/tags", timeout=30.0)
            response.raise_for_status()
            payload = response.json()
        return [item["name"] for item in payload.get("models", [])]

    def _context_options(self, model_name: str) -> dict[str, int]:
        limits = resolve_model_token_limits("ollama", self.base_url, model_name)
        return {"num_ctx": limits[0]} if limits else {}

    async def stream_chat(
        self,
        *,
        model_name: str,
        messages: list[dict[str, str]],
    ) -> AsyncGenerator[str, None]:
        async for event in self.stream_chat_events(
            model_name=model_name,
            messages=messages,
            thinking_enabled=False,
        ):
            if event.type == "answer_delta":
                yield event.text

    async def stream_chat_events(
        self,
        *,
        model_name: str,
        messages: list[dict[str, str]],
        thinking_enabled: bool = False,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> AsyncGenerator[OllamaChatEvent, None]:
        payload = {
            "model": model_name,
            "messages": messages,
            "stream": True,
            "think": thinking_enabled,
            "keep_alive": settings.ollama_keep_alive,
        }
        if json_mode:
            payload["format"] = "json"
        options = self._context_options(model_name)
        if max_tokens is not None:
            options["num_predict"] = max(1, int(max_tokens))
        if options:
            payload["options"] = options

        async with self._http_client() as client:
            try:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/api/chat",
                    json=payload,
                    timeout=settings.ollama_request_timeout_seconds,
                ) as response:
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code == 404:
                            raise RuntimeError(f"模型不存在：{model_name}") from exc
                        raise RuntimeError("Ollama 推理失败，请检查模型服务状态") from exc

                    async for line in response.aiter_lines():
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        message = data.get("message", {})
                        thinking = message.get("thinking", "")
                        if thinking:
                            yield OllamaChatEvent(type="reasoning_delta", text=thinking)
                        chunk = message.get("content", "")
                        if chunk:
                            yield OllamaChatEvent(type="answer_delta", text=chunk)
                        if data.get("done"):
                            if "eval_count" in data or "prompt_eval_count" in data:
                                yield OllamaChatEvent(type="provider_usage", data={"provider": "ollama",
                                    **{key: data[field] for key, field in (
                                        ("input_tokens", "prompt_eval_count"), ("output_tokens", "eval_count")
                                    ) if field in data}})
                            reason = data.get("done_reason")
                            if reason in {"length", "stop"}:
                                yield OllamaChatEvent(type="provider_finish", data={"finish_reason": reason})
                            break
            except httpx.ConnectError as exc:
                raise RuntimeError("无法连接到 Ollama 服务，请检查地址和服务状态") from exc
            except httpx.TimeoutException as exc:
                raise RuntimeError("Ollama 响应超时，请稍后重试") from exc

    async def complete_chat(
        self,
        *,
        model_name: str,
        messages: list[dict[str, str]],
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        require_complete: bool = False,
    ) -> str:
        options: dict[str, float | int] = {**self._context_options(model_name)}
        if temperature is not None:
            options["temperature"] = temperature
        if top_p is not None:
            options["top_p"] = top_p
        if max_tokens is not None:
            options["num_predict"] = max_tokens

        payload = {
            "model": model_name,
            "messages": messages,
            "stream": False,
            "think": False,
            "keep_alive": settings.ollama_keep_alive,
        }
        if options:
            payload["options"] = options

        async with self._http_client() as client:
            try:
                response = await client.post(
                    f"{self.base_url}/api/chat",
                    json=payload,
                    timeout=settings.ollama_request_timeout_seconds,
                )
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        raise RuntimeError(f"模型不存在：{model_name}") from exc
                    raise RuntimeError("Ollama 推理失败，请检查模型服务状态") from exc
            except httpx.ConnectError as exc:
                raise RuntimeError("无法连接到 Ollama 服务，请检查地址和服务状态") from exc
            except httpx.TimeoutException as exc:
                raise RuntimeError("Ollama 响应超时，请稍后重试") from exc

        data = response.json()
        if require_complete and not isinstance(data, dict):
            return ""
        if data.get("done_reason") == "length":
            raise ProviderOutputLimit()
        message = data.get("message", {})
        if require_complete and (data.get("done") is False or data.get("done_reason") not in (None, "stop")
                                 or not isinstance(message, dict) or not isinstance(message.get("content"), str)
                                 or message.get("tool_calls") or message.get("refusal")):
            return ""
        return (message.get("content") or "").strip()
