"""从原请求到模型目录，验证自然语言提示与权限各自的边界。"""

import unittest
from unittest.mock import Mock

from app.services.external_context_service import ExternalContextService
from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.planner import LLMToolPlanner, PlannerRuntime
from app.services.tools.public_research import map_public_research_text
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.selector import ToolCandidateSelector
from backend.tests.test_auto_agent import ScriptedModel


class AgentToolRoutingTest(unittest.IsolatedAsyncioTestCase):
    async def test_auto_uses_original_task_and_can_discover_by_key_without_a_keyword(self):
        for query in ("找找我们上次留下的成品。", "Which of our earlier drafts is the latest one?"):
            with self.subTest(query=query):
                key = "agent.artifacts.list"
                service = ExternalContextService(run_policy=resolve_tool_run_policy("auto"))
                service.query_rewriter.rewrite = Mock(side_effect=AssertionError("Auto 不应改写原文"))
                service.planner.chat_provider = model = ScriptedModel(
                    {"action": "discover", "focus": key}, {"action": "finish"})
                await service.build_context(query=query, enabled=True, max_chars=5000, allow_external=False,
                    planner_runtime=PlannerRuntime("openai-compatible", "https://example.invalid", None, "test"))
                initial, after = model.requests
                self.assertEqual(initial["task"], query)
                disclosed = initial["tools"] + initial.get("catalog", [])
                self.assertIn(key, {row["tool_key"] for row in disclosed})
                self.assertEqual(after["tools"][0]["tool_key"], key)
                self.assertTrue({row["tool_key"] for row in initial["tools"]}.issubset(
                    row["tool_key"] for row in after["tools"]))
                for row in disclosed:
                    definition = service.registry.get(row["tool_key"])
                    self.assertFalse(service.executor.action_guard.is_network_tool(definition))
                    self.assertFalse(definition.external_network_side_effect)

    def test_discovery_cannot_restore_excluded_tools_or_bypass_skill(self):
        selector = ToolCandidateSelector()
        read, web = "workspace.files.read", "web.tavily.search"
        for query in ("别联网，看看这些笔记。", "Do not search the web. What did we settle on?"):
            with self.subTest(query=query):
                eligible = selector._eligible(query, {read, web})
                expanded, summaries = selector.disclose(eligible, [], focus=web)
                self.assertEqual(expanded, [])
                self.assertEqual([item["tool_key"] for item in summaries], [read])
                self.assertEqual(selector._eligible(query, set()), [])
        self.assertEqual(selector._eligible("Do not use any tools.", {read, web}), [])

    def test_structured_plans_do_not_extract_objects_from_prose(self):
        self.assertEqual(LLMToolPlanner._loads_json_object('```json\n{"calls":[]}\n```'), {"calls": []})
        for text in ('prefix {"calls":[]}', '{"calls":[],"calls":[]}', '{"calls":[]} {}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                LLMToolPlanner._loads_json_object(text)

    def test_coordinates_prefer_structured_values_and_keep_negative_signs(self):
        payload = {"location": "-122.4,37.7", "text": "别处 116.4,39.9"}
        self.assertEqual(ToolAdapterRunner._extract_amap_location(payload), "-122.4,37.7")
        self.assertEqual(ToolAdapterRunner._extract_amap_location({"text": "坐标：-122.4,37.7。"}), "-122.4,37.7")
        for value in ("1e10,2.0", "NaN,0", "111.0,222", "11.0,1.2,3.4"):
            self.assertFalse(ToolAdapterRunner._is_amap_location(value))

    def test_invalid_source_does_not_extend_previous_evidence(self):
        body = "有出处的摘要" * 10
        text = f"Title: 可靠资料\r\nURL: https://example.org\r\n{body}\r\nTitle: 错误\r\nSource: invalid\r\n" + "无效正文" * 20
        sources = map_public_research_text(payload=text, provider="exa", profile="web_pages")
        self.assertEqual([source.display_text for source in sources], [body])
