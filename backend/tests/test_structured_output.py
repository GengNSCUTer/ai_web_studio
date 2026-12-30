"""非流式 JSON 的协议边界、证据审核与检索降级。所有响应均为模拟。"""

import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from openai import APIStatusError, AsyncOpenAI
from pydantic import BaseModel

from app.services.agent_answer_review import AnswerReview, review_agent_answer
from app.services.branch_service import BranchBudgetExceeded
from app.services.chat_provider_service import ChatProviderService, bounded_requests
from app.services.knowledge_query_expansion import KnowledgeQueryExpansionService
from app.services.knowledge_query_rewriter import KnowledgeQueryRewriteService
from app.services.provider_capabilities import ProviderOutputLimit
from app.services.structured_output import StructuredOutputError, complete_structured


class _Child(BaseModel):
    active: bool


class _Response(BaseModel):
    supported: bool
    child: _Child | None = None
    scores: list[float] | None = None


OK = '{"supported":true}'
ARGS = dict(schema=_Response, temperature=0, max_tokens=100, timeout=3, provider_type="openai-compatible",
            api_key="test", base_url="https://api.deepseek.com/v1", model_name="deepseek-flash",
            messages=[dict(role="user", content="只输出 JSON")])
CHARGE = "app.services.chat_tool_runtime.charge_auxiliary_request"


def provider(*responses):
    return SimpleNamespace(complete_chat=AsyncMock(side_effect=responses))


class StructuredOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_strict_complete_object_without_error_echo(self):
        for raw in ("", "{}", "null", "[]", "true", OK[:-1], OK + "说明", OK + OK, f"```json\n{OK}\n```",
                    '{"supported":1}', '{"supported":"true"}', '{"supported":false,"supported":true}',
                    '{"supported":true,"child":{"active":false,"active":true}}',
                    '{"supported":true,"child":{"active":true,"secret":"隐私"}}',
                    '{"supported":true,"隐私":0,"隐私":1}', '{"supported":true,"scores":[NaN]}',
                    '{"supported":true,"scores":[Infinity]}', '{"supported":true,"scores":[1e9999]}'):
            with self.subTest(raw=raw), self.assertRaises(StructuredOutputError) as failure:
                await complete_structured(provider(raw), **ARGS)
            self.assertNotIn("隐私", str(failure.exception))
            self.assertIsNone(failure.exception.__context__)
        result = await complete_structured(provider("  " + OK + "\n"), **ARGS)
        self.assertIsInstance(result, _Response)
        self.assertIs(result.supported, True)

    async def test_json_only_for_declared_nonstream_providers(self):
        for kind, url, enabled in (
            ("openai-compatible", "https://api.openai.com/v1", True),
            ("vllm", "https://server.invalid", True),
            ("openai-compatible", "https://api.deepseek.com.other.invalid/v1", False),
            ("openai-compatible", "https://api.siliconflow.cn/v1", False),
            ("anthropic", "https://api.anthropic.com", False),
            ("ollama", "https://server.invalid", False),
        ):
            service = provider(OK)
            await complete_structured(service, **dict(ARGS, provider_type=kind, base_url=url))
            options = service.complete_chat.await_args.kwargs
            self.assertEqual("response_format" in options, enabled)
            self.assertNotIn("top_p", options)
            self.assertTrue(options["require_complete"])

    async def test_sdk_stop_refusal_output_limit_and_no_retry(self):
        calls = []
        choice = dict(index=0, message=dict(role="assistant", content=OK), finish_reason="stop")
        data = dict(choices=[choice])

        async def respond(request):
            calls.append(json.loads(request.content))
            return httpx.Response(503 if not data else 200, json=data)

        def client(**options):
            return AsyncOpenAI(**options, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

        with patch("app.services.chat_provider_service.AsyncOpenAI", client):
            service = ChatProviderService()
            result = await complete_structured(service, **ARGS)
            self.assertTrue(result.supported)
            self.assertEqual(calls[0]["response_format"], {"type": "json_object"})
            self.assertEqual(calls[0]["thinking"], {"type": "disabled"})
            self.assertFalse(calls[0]["stream"])
            self.assertNotIn("require_complete", calls[0])
            for choices in ([], [choice, choice], [dict(choice, finish_reason="content_filter")],
                            [dict(choice, message=None)], [dict(choice, message={"content": [OK]})],
                            [dict(choice, finish_reason="tool_calls")], [dict(choice, finish_reason=None)],
                            [dict(choice, message=dict(choice["message"], refusal="拒绝"))]):
                data["choices"] = choices
                with self.assertRaises(StructuredOutputError):
                    await complete_structured(service, **ARGS)
            data["choices"] = [dict(choice, finish_reason="length")]
            with self.assertRaises(ProviderOutputLimit):
                await complete_structured(service, **ARGS)
            data.clear()
            before = len(calls)
            with self.assertRaises(APIStatusError):
                await complete_structured(service, **ARGS)
            self.assertEqual(len(calls), before + 1)

    async def test_http_200_invalid_json_or_encoding_falls_back_without_echo(self):
        for content in (b"not-json-private", b"\xffprivate"):
            def client(**options):
                transport = httpx.MockTransport(lambda request: httpx.Response(
                    200, headers={"content-type": "application/json"}, content=content))
                return AsyncOpenAI(**options, http_client=httpx.AsyncClient(transport=transport))

            with patch("app.services.chat_provider_service.AsyncOpenAI", client):
                with self.assertRaises(StructuredOutputError) as failure:
                    await complete_structured(ChatProviderService(), **ARGS)
                self.assertIsNone(failure.exception.__context__)
                self.assertNotIn("private", str(failure.exception))
                result = await KnowledgeQueryRewriteService().rewrite_async(
                    query="它能做什么？", recent_messages=[dict(role="user", content="解析器")],
                    provider_type=ARGS["provider_type"], base_url=ARGS["base_url"],
                    api_key=ARGS["api_key"], model_name=ARGS["model_name"])
                self.assertFalse(result.did_rewrite)

    async def test_non_openai_protocols_refuse_partial_or_tool_results(self):
        service = ChatProviderService()
        for data in (dict(stop_reason="refusal", content=[dict(type="text", text=OK)]),
                     dict(stop_reason="end_turn", content=[dict(type="text", text=OK), dict(type="tool_use")])):
            with patch.object(service, "_anthropic_json_request", return_value=data) as call:
                with self.assertRaises(StructuredOutputError):
                    await complete_structured(service, **dict(ARGS, provider_type="anthropic"))
                self.assertNotIn("response_format", call.await_args.kwargs["json_body"])
        for data in (dict(done=False, message=dict(content=OK)),
                     dict(done=True, message=dict(content=OK, tool_calls=[{}]))):
            response = httpx.Response(200, json=data, request=httpx.Request("POST", "https://mock.invalid"))
            with patch.object(httpx.AsyncClient, "post", return_value=response) as call:
                with self.assertRaises(StructuredOutputError):
                    await complete_structured(service, **dict(ARGS, provider_type="ollama"))
                self.assertNotIn("response_format", call.await_args.kwargs["json"])

    async def test_timeout_cancel_and_outer_request_scope(self):
        async def wait(**kwargs):
            self.assertTrue(bounded_requests.get())
            await asyncio.Event().wait()

        with self.assertRaises(TimeoutError):
            await complete_structured(SimpleNamespace(complete_chat=wait), **dict(ARGS, timeout=0.02))
        self.assertFalse(bounded_requests.get())
        token = bounded_requests.set(True)
        try:
            for error in (asyncio.CancelledError, BranchBudgetExceeded, PermissionError):
                with self.assertRaises(error):
                    await complete_structured(provider(error()), **ARGS)
                self.assertTrue(bounded_requests.get())
        finally:
            bounded_requests.reset(token)


class CallSiteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = SimpleNamespace(provider_type=ARGS["provider_type"], base_url=ARGS["base_url"],
            api_key=ARGS["api_key"], resolved_model="test", max_tokens=256,
            context_stats={}, context_details={}, external_sources=[])
        self.rewrite = dict(query="它如何运行？", recent_messages=[dict(role="user", content="解析器")],
            provider_type=self.context.provider_type, base_url=self.context.base_url, api_key="test", model_name="test")
        config = SimpleNamespace(provider_type=self.context.provider_type, api_base_url=self.context.base_url,
                                 default_model="test", ollama_base_url="")
        self.expander = KnowledgeQueryExpansionService(SimpleNamespace(
            get_or_create_user_settings=lambda uid: config, resolve_provider_api_key=lambda uid: "test"))
        self.expander.cache.clear()
        self.addCleanup(self.expander.cache.clear)

    async def test_ambiguous_or_chained_edit_never_gets_a_second_vote(self):
        for raw in ('{"supported":false,"supported":true}', '{"supported":true,"revision":"替代"}',
                    '{"supported":false,"revision":"全文","edits":[{"old_text":"a","new_text":"b"}]}',
                    '{"supported":false,"edits":[{"old_text":"ab","new_text":"x"},{"old_text":"bc","new_text":"y"}]}',
                    '{"supported":false,"edits":[{"old_text":"a","new_text":"x"},{"old_text":"x","new_text":"y"}]}'):
            service = provider(raw, OK)
            answer, status = await review_agent_answer(self.context, service, query="问", draft="abc")
            self.assertIsNone(answer)
            self.assertIn(status, ("unsupported", "unavailable"))
            service.complete_chat.assert_awaited_once()
        self.assertFalse(AnswerReview(supported=False, edits=[dict(old_text="aa", new_text="b")]).revised("aaa"))

    async def test_disjoint_edits_are_applied_to_original_then_reviewed_once(self):
        service = provider('{"supported":false,"edits":[{"old_text":"c","new_text":"a"},{"old_text":"a","new_text":"z"}]}', OK)
        with patch(CHARGE, new_callable=AsyncMock) as charge:
            result = await review_agent_answer(self.context, service, query="问", draft="abc")
        self.assertEqual(result, ("zba", "revised"))
        self.assertEqual(charge.await_count, 2)
        self.assertEqual(service.complete_chat.await_count, 2)
        self.assertEqual(json.loads(service.complete_chat.await_args.kwargs["messages"][1]["content"])["answer"], "zba")

    async def test_retrieval_rejects_extra_duplicate_and_non_boolean_fields(self):
        for raw in ('{"resolved":true,"standalone_query":"x","extra":1}',
                    '{"resolved":1,"standalone_query":"x"}',
                    '{"resolved":false,"resolved":true,"standalone_query":"x"}'):
            service = provider(raw)
            result = await KnowledgeQueryRewriteService().rewrite_async(**self.rewrite, provider_service=service)
            self.assertEqual(result.rewritten_query, self.rewrite["query"])
            prompt = service.complete_chat.await_args.kwargs["messages"][0]["content"]
            self.assertIn('{"resolved":true,', prompt)
            self.assertIn('{"resolved":false,', prompt)
        for raw in ('{"english_query":"x","extra":1}', '{"english_query":"x","english_query":"y"}',
                    '{"english_query":23}'):
            with patch.object(ChatProviderService, "complete_chat", return_value=raw):
                result = await self.expander.expand(user_id="u", query="解析器")
            self.assertEqual(result, ("解析器", "invalid_output"))
            self.assertFalse(self.expander.cache)

    async def test_no_provider_call_after_charge_failure_or_permission_loss(self):
        service = provider(OK)
        with patch(CHARGE, side_effect=BranchBudgetExceeded), patch.object(ChatProviderService, "complete_chat") as call:
            for operation in (review_agent_answer(self.context, service, query="问", draft="abc"),
                              KnowledgeQueryRewriteService().rewrite_async(**self.rewrite, provider_service=service),
                              self.expander.expand(user_id="u", query="解析器")):
                with self.assertRaises(BranchBudgetExceeded):
                    await operation
            call.assert_not_awaited()
        self.context.verify_memory = AsyncMock(side_effect=PermissionError)
        with self.assertRaises(PermissionError):
            await review_agent_answer(self.context, service, query="问", draft="abc")
        service.complete_chat.assert_not_awaited()
