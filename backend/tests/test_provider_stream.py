"""经真实 SDK 和离线 HTTP 响应检查终止、拒答、用量与单次请求。"""

import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
from openai import APIStatusError

from app.services.chat_provider_service import ChatProviderService
from app.services.provider_client_pool import ProviderClientPool
from app.services.provider_stream import ProviderStreamError, is_provider_busy, retry_delay


def frame(finish=None, **delta):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def stream(*frames):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in frames) + "data: [DONE]\n\n"


class ProviderStreamTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, body, provider="openai-compatible", *, pool=None):
        async def respond(_, request):
            self.requests += 1
            if isinstance(body, int):
                return httpx.Response(body, json={"error": {"message": "server error"}})
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

        self.events, self.requests = [], 0
        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", respond):
            events = ChatProviderService(client_pool=pool).stream_chat_events(
                provider_type=provider, base_url="https://api.deepseek.com/v1" if provider == "openai-compatible"
                else "https://fixture.invalid", api_key="fixture", model_name="deepseek-flash",
                messages=[{"role": "user", "content": "test"}], temperature=0.1, top_p=1, max_tokens=100)
            # 模拟 Worker 分次在不同任务中等待下一帧。
            while True:
                try:
                    self.events.append(await asyncio.create_task(anext(events)))
                except StopAsyncIteration:
                    return

    async def assert_rejected(self, body, code="invalid", provider="openai-compatible"):
        expected = "provider_refused" if code == "refused" else "provider_stream_" + code
        with self.assertRaisesRegex(ProviderStreamError, "^" + expected + "$"):
            await self.collect(body, provider)
        self.assertNotIn("provider_finish", [e.type for e in self.events])
        self.assertEqual(self.requests, 1)

    async def test_missing_finish_never_becomes_a_completed_answer(self):
        await self.assert_rejected(stream(frame(content="partial")), "incomplete")

    async def test_no_output_or_finish_override_after_terminal_choice(self):
        for extra in (frame(content="secret"), frame(reasoning_content="secret"), frame("stop"), frame("length")):
            with self.subTest(extra=extra):
                await self.assert_rejected(stream(frame("stop", content="ok"), extra))
                self.assertNotIn("secret", str(self.events))

    async def test_refusals_never_expose_rejected_content(self):
        for denied in (frame("content_filter", content="secret"), frame(refusal="secret", content="secret")):
            await self.assert_rejected(stream(denied), "refused")
            self.assertFalse(self.events)
        stop = dict(type="message_delta", delta={"stop_reason": "refusal"})
        await self.assert_rejected(stream(stop), "refused", "anthropic")

    async def test_tool_deltas_are_not_silently_ignored(self):
        for delta in (dict(function_call={"name": "secret"}), dict(role="tool"),
                      dict(reasoning_details=[{"data": "secret"}]),
                      dict(tool_calls=[{"index": 0, "function": {"name": "secret"}}])):
            with self.subTest(delta=delta):
                await self.assert_rejected(stream(frame(content="secret", **delta), frame("stop")))
                self.assertFalse(self.events)

    async def test_no_hidden_sdk_retry_with_or_without_a_pool(self):
        pool = ProviderClientPool()
        self.addAsyncCleanup(pool.close_all)
        for client_pool in (None, pool):
            with self.subTest(pooled=bool(client_pool)), self.assertRaises(APIStatusError):
                await self.collect(503, pool=client_pool)
            self.assertEqual(self.requests, 1)

    async def test_terminal_choice_retains_content_and_reports_usage_only_once(self):
        for reason in ("stop", "length"):
            usage = dict(prompt_tokens=13, completion_tokens=6, prompt_cache_hit_tokens=7)
            await self.collect(stream(dict(frame(content="first"), usage=dict(completion_tokens=2)),
                                      frame(reason, reasoning_content="think", content="last"),
                                      dict(choices=[], usage=usage)))
            self.assertEqual([(e.type, e.text) for e in self.events],
                             [("answer_delta", "first"), ("reasoning_delta", "think"), ("answer_delta", "last"),
                              ("provider_usage", ""), ("provider_finish", "")])
            self.assertEqual(self.events[-2].data["output_tokens"], 6)
            self.assertEqual(self.events[-2].data["cached_input_tokens"], 7)
            self.assertEqual(self.events[-1].data["finish_reason"], reason)
            self.assertEqual(self.requests, 1)

    async def test_empty_stop_and_supported_reasoning_aliases(self):
        await self.collect(stream(frame("stop")))
        self.assertEqual([(e.type, e.data) for e in self.events], [("provider_finish", {"finish_reason": "stop"})])
        for alias in ("reasoning_content", "reasoning", "thinking"):
            await self.collect(stream(frame("stop", **{alias: "thought"})), "vllm")
            self.assertEqual(self.events[0].type, "reasoning_delta")
            await self.assert_rejected(stream(frame("stop", **{alias: ["private"]})))

    async def test_malformed_and_non_text_frames_fail_closed(self):
        frames = [{"choices": [dict(index=i, delta={}, finish_reason="stop")]} for i in (-1, 1, True, None, "0")]
        frames.extend([{"choices": frame("stop")["choices"] * 2}, {"choices": []}, frame("stop", content=123),
                       frame("stop", content=["secret"]), {"error": {"message": "secret"}}])
        frames.extend(frame(reason, content="secret") for reason in (
            "tool_calls", "function_call", "insufficient_system_resource", "aborted", "unknown"))
        for record in frames:
            with self.subTest(frame=record):
                await self.assert_rejected(stream(record))
                self.assertFalse(self.events)
        await self.assert_rejected("data: not-json\n\n")

    async def test_anthropic_exact_end_marker_and_known_text_blocks(self):
        start = dict(type="message_start", message={"usage": {"input_tokens": 12}})
        block = dict(type="content_block_delta", delta={"type": "text_delta", "text": "answer"})
        end = dict(type="message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 3})
        stop = dict(type="message_stop")
        await self.collect(stream(start, block, end, stop), "anthropic")
        self.assertEqual([e.type for e in self.events], ["answer_delta", "provider_usage", "provider_finish"])
        self.assertEqual(self.events[1].data, dict(provider="anthropic", input_tokens=12, output_tokens=3))
        for frames in ((block,), (block, end), (block, stop)):
            await self.assert_rejected(stream(*frames), "incomplete", "anthropic")
        signature = dict(type="content_block_delta", delta={"type": "signature_delta", "signature": "secret"})
        await self.assert_rejected(stream(signature, end, stop), provider="anthropic")
        thought = dict(type="content_block_delta", delta={"type": "thinking_delta", "thinking": "thought"})
        await self.collect(stream(thought, signature, block, end, stop), "anthropic")
        self.assertEqual([e.text for e in self.events[:2]], ["thought", "answer"])
        self.assertNotIn("secret", str(self.events))
        tool = dict(type="content_block_start", content_block={"type": "tool_use", "name": "secret"})
        for frames in ((tool, end, stop), (end, block, stop), (end, stop, block), (end, end, stop)):
            await self.assert_rejected(stream(*frames), provider="anthropic")

    async def test_ollama_legacy_done_and_invalid_end_frames(self):
        finish = '{"message":{"content":"last"},"done":true}\n'
        await self.collect(finish, "ollama")
        self.assertEqual(self.events[0].text, "last")
        self.assertEqual(self.events[-1].data, {"finish_reason": "stop"})
        await self.assert_rejected('{"message":{"content":"partial"}}\n', "incomplete", "ollama")
        for body in (finish + finish, finish + '{"message":{"content":"more"}}\n',
                     '{"message":{"tool_calls":[{}]},"done":true}\n', '{"done":true,"done_reason":"failed"}\n',
                     '{"done":1}\n', 'invalid\n', '{"error":"secret"}\n'):
            await self.assert_rejected(body, provider="ollama")


class RetryDelayTests(unittest.TestCase):
    @staticmethod
    def status(code, **headers):
        response = httpx.Response(code, headers=headers, request=httpx.Request("POST", "https://mock.invalid"))
        return APIStatusError("private", response=response, body=None)

    def test_only_explicit_statuses_and_short_numeric_waits(self):
        for status in (429, 500, 503):
            self.assertTrue(is_provider_busy(self.status(status)))
            self.assertTrue(0.45 <= retry_delay(self.status(status)) <= 0.55)
            self.assertEqual(retry_delay(self.status(status, **{"Retry-After": "0"})), 0)
            self.assertEqual(retry_delay(self.status(status, **{"retry-after-ms": "250"})), 0.25)
            self.assertEqual(retry_delay(self.status(status, **{"retry-after": "10.0"})), 10.0)
        self.assertIsNone(retry_delay(self.status(503, **{"X-Should-Retry": "False"})))

    def test_other_failures_and_ambiguous_waits_are_not_retried(self):
        for failure in (RuntimeError(), TimeoutError(), httpx.ReadTimeout(""), asyncio.CancelledError(),
                        ProviderStreamError("provider_stream_incomplete"), ProviderStreamError("provider_refused"),
                        self.status(502), self.status(408)):
            self.assertFalse(is_provider_busy(failure))
            self.assertIsNone(retry_delay(failure))
        for value in ("", "-1", "11", "NaN", "Inf", "1, 2", "１".encode(), ".1", "1.", "1e0", "0.2.3", "Wed, 21 Oct 2015 07:28:00 GMT"):
            self.assertIsNone(retry_delay(self.status(429, **{"retry-after": value})))
        self.assertIsNone(retry_delay(self.status(503, **{"retry-after-ms": "10001", "Retry-After": "1"})))
