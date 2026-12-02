"""验证外部只读适配器的请求归属、分页和结果转换。"""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.catalog import ToolCatalog
from app.services.tools.providers.feishu_docs import read_feishu_docx
from app.services.tools.schemas import ToolExecutionFeedbackError


class ExternalReadConnectorsTest(unittest.IsolatedAsyncioTestCase):
    async def test_feishu_uses_fixed_host_token_and_explicit_cursor(self):
        original = httpx.AsyncClient

        def page(request):
            self.assertEqual(request.url.host, "open.feishu.cn")
            self.assertEqual(request.headers["Authorization"], "Bearer test-user-credential")
            self.assertEqual(request.url.params["page_token"], "cursor-a")
            return httpx.Response(200, json={"code": 0, "data": {"has_more": True, "page_token": "cursor-b",
                "items": [{"text": {"elements": [{"text_run": {"content": "分页正文"}}]}}]}})

        call = SimpleNamespace(arguments={"document": "https://company.feishu.cn/docx/abcdefghij", "page_token": "cursor-a"})
        with patch("app.services.tools.providers.feishu_docs.httpx.AsyncClient",
                side_effect=lambda **kw: original(transport=httpx.MockTransport(page), **kw)):
            sources, meta = await read_feishu_docx(call, "test-user-credential")
        self.assertEqual(sources[0].display_text, "分页正文")
        self.assertEqual(sources[0].metadata["next_page_token"], "cursor-b")
        self.assertTrue(meta["has_more"])
        call.arguments["document"] = "https://feishu.cn.example.test/docx/abcdefghij"
        with self.assertRaises(ToolExecutionFeedbackError):
            await read_feishu_docx(call, "test-user-credential")

    async def test_github_preserves_only_declared_read_method_with_provider_guard(self):
        call = SimpleNamespace(arguments={"owner": "octocat", "repo": "Hello-World", "issue_number": 1})
        definition = ToolCatalog().get("github.issue.read")
        with patch("app.services.tools.adapters.McpHttpClient") as client:
            client.return_value.call_tool = AsyncMock(return_value=SimpleNamespace(raw={"result": {
                "structuredContent": {"title": "Issue", "body": "本文", "html_url": "https://github.com/octocat/Hello-World/issues/1"}}}))
            sources, _ = await ToolAdapterRunner().run(definition=definition, call=call, api_key="example")
        self.assertEqual(client.call_args.kwargs["extra_headers"]["X-MCP-Readonly"], "true")
        self.assertEqual(client.return_value.call_tool.call_args.kwargs["tool_name"], "issue_read")
        self.assertEqual(client.return_value.call_tool.call_args.kwargs["arguments"]["method"], "get")
        self.assertEqual(sources[0].url, "https://github.com/octocat/Hello-World/issues/1")
