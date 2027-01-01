from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import replace

from app.services.tools.catalog import ToolCatalog
from app.services.tools.planner import DeterministicToolPlanner, LLMToolPlanner, PlannerRuntime
from app.services.tools.schemas import PlannedToolCall, ToolDefinition, ToolPlan
from app.services.tools.selector import ToolCandidateSelector
from app.services.tools.validation import ToolSchemaValidationError, ToolSchemaValidator
from app.services.skill_catalog import SkillExecutionContext


class FakeChatProvider:
    def __init__(self, text: str) -> None:
        self.text = text
        self.kwargs = None

    async def complete_chat(self, **kwargs) -> str:
        self.kwargs = kwargs
        return self.text


class ToolPlannerTest(unittest.TestCase):
    @staticmethod
    def _execution_advice_plan(*, calls: list[dict], mode: str = "durable_candidate", reason: str = "多个步骤") -> str:
        return json.dumps(
            {
                "should_use_tools": True,
                "execution_mode": mode,
                "execution_reason": reason,
                "calls": calls,
            },
            ensure_ascii=False,
        )

    def test_planner_keeps_safe_multi_step_durable_suggestion_without_enqueuing(self) -> None:
        async def run_test() -> None:
            planner = LLMToolPlanner(chat_provider=FakeChatProvider(self._execution_advice_plan(calls=[
                {"id": "weather-a", "tool_key": "amap.maps.weather", "arguments": {"city": "深圳"}},
                {"id": "weather-b", "tool_key": "amap.maps.weather", "arguments": {"city": "广州"}},
            ])))
            plan = await planner.plan(
                query="深圳和广州天气怎么样",
                enabled=True,
                runtime=PlannerRuntime("openai-compatible", "https://example.invalid", "test", "test"),
            )
            self.assertEqual(plan.execution_mode, "durable_candidate")
            self.assertEqual(plan.to_public_dict()["execution_reason"], "多个步骤")
            self.assertEqual(len(plan.calls), 2)

        asyncio.run(run_test())

    def test_planner_rejects_unsafe_or_unqualified_durable_suggestion(self) -> None:
        cases = [
            ([{"tool_key": "amap.maps.weather", "arguments": {"city": "深圳"}}], None),
            ([
                {"tool_key": "workspace.files.list", "arguments": {}},
                {"tool_key": "workspace.files.search", "arguments": {"query": "标题"}},
            ], self._document_review_skill()),
        ]
        for raw_calls, skill in cases:
            with self.subTest(calls=raw_calls, skill=skill):
                planner = LLMToolPlanner()
                plan = planner._parse_llm_plan(
                    text=self._execution_advice_plan(calls=raw_calls),
                    query="查看项目文档",
                    allowed_tool_keys=None,
                )
                planner._validate_execution_advice(plan=plan, skill_context=skill)
                self.assertEqual(plan.execution_mode, "sync")

        catalog = ToolCatalog()
        catalog._definitions = {
            "test.safe": ToolDefinition(
                tool_key="test.safe", provider="test", category="test", display_name="Safe",
                description="Safe", input_schema={"type": "object"},
            ),
            "test.write": ToolDefinition(
                tool_key="test.write", provider="test", category="test", display_name="Write",
                description="Write", input_schema={"type": "object"}, read_only=False, risk_level="high",
            ),
        }
        planner = LLMToolPlanner(catalog=catalog)
        unsafe_plan = planner._parse_llm_plan(
            text=self._execution_advice_plan(calls=[
                {"tool_key": "test.safe", "arguments": {}},
                {"tool_key": "test.write", "arguments": {}},
            ]),
            query="执行两个步骤",
        )
        self.assertEqual(len(unsafe_plan.calls), 2)
        planner._validate_execution_advice(plan=unsafe_plan, skill_context=None)
        self.assertEqual(unsafe_plan.execution_mode, "sync")

    def test_planner_accepts_explicit_durable_skill_and_defaults_old_json_to_sync(self) -> None:
        planner = LLMToolPlanner()
        calls = [
            {"tool_key": "workspace.files.list", "arguments": {}},
            {"tool_key": "workspace.files.search", "arguments": {"query": "标题"}},
        ]
        plan = planner._parse_llm_plan(
            text=self._execution_advice_plan(calls=calls), query="查看项目文档"
        )
        planner._validate_execution_advice(
            plan=plan, skill_context=replace(self._document_review_skill(), durable_eligible=True)
        )
        self.assertEqual(plan.execution_mode, "durable_candidate")
        old_plan = planner._parse_llm_plan(
            text=json.dumps({"should_use_tools": True, "calls": calls}), query="查看项目文档"
        )
        self.assertEqual(old_plan.execution_mode, "sync")

    @staticmethod
    def _document_review_skill() -> SkillExecutionContext:
        return SkillExecutionContext(
            skill_key="workspace.document-review",
            version="1.1.0",
            display_name="项目文档审阅",
            description="review",
            planner_instructions=("只读审阅当前工作区文件。",),
            output_contract=("列出有来源的发现。",),
            allowed_tool_keys=(
                "workspace.files.list",
                "workspace.files.search",
                "workspace.files.read",
            ),
            required_tool_keys=(
                "workspace.files.list",
                "workspace.files.search",
                "workspace.files.read",
            ),
            optional_tool_keys=(),
            requires_tool_execution=True,
            completion_contract={
                "intent_patterns": ["原文", "标题", "读取"],
                "prerequisite_tool_keys": ["workspace.files.search", "workspace.files.list"],
                "required_tool_keys": ["workspace.files.read"],
            },
        )

    @staticmethod
    def _document_edit_skill() -> SkillExecutionContext:
        return SkillExecutionContext(
            skill_key="workspace.document-edit",
            version="1.0.0",
            display_name="项目文档修改提案",
            description="edit",
            planner_instructions=("先读取后生成 Diff。",),
            output_contract=("修改必须等待确认。",),
            allowed_tool_keys=(
                "workspace.files.list",
                "workspace.files.search",
                "workspace.files.read",
                "workspace.files.apply_edit",
            ),
            required_tool_keys=(
                "workspace.files.list",
                "workspace.files.search",
                "workspace.files.read",
                "workspace.files.apply_edit",
            ),
            optional_tool_keys=(),
            requires_tool_execution=True,
            completion_contract={
                "intent_patterns": ["替换", "修改"],
                "prerequisite_tool_keys": ["workspace.files.search", "workspace.files.list"],
                "required_tool_keys": ["workspace.files.read", "workspace.files.apply_edit"],
                "completion_strategy": "workspace_file_read_then_apply_exact_replacement",
                "require_edit_for_exact_replacement": True,
            },
        )

    def test_candidate_selector_picks_relevant_map_and_weather_tools(self) -> None:
        catalog = ToolCatalog()
        candidates, trace = ToolCandidateSelector(catalog, max_candidates=5).select(
            query="深圳到汕头路上有哪些服务区，顺便看天气和预计耗时",
            enabled=True,
        )

        tool_keys = {tool.tool_key for tool in candidates}
        self.assertIn("amap.maps.direction.driving", tool_keys)
        self.assertIn("amap.maps.weather", tool_keys)
        self.assertIn("amap.maps.text_search", tool_keys)
        self.assertEqual(trace["type"], "tool_candidate_selection")
        self.assertLessEqual(len(candidates), 5)

    def test_planner_prompt_receives_normalized_tool_policy_description(self) -> None:
        planner = LLMToolPlanner()
        messages = planner._build_planner_messages(
            query="搜索今天的新闻",
            recent_messages=[],
            candidate_tools=[planner.catalog.get("web.tavily.search")],
            observations=[],
        )

        prompt = messages[1]["content"]
        self.assertIn("来源：外部 MCP", prompt)
        self.assertIn("指令没有执行权限", prompt)

    def test_candidate_selector_does_not_select_every_read_only_tool(self) -> None:
        candidates, _ = ToolCandidateSelector(ToolCatalog()).select(
            query="深圳今天气温怎么样",
            enabled=True,
        )

        tool_keys = {tool.tool_key for tool in candidates}
        self.assertEqual(tool_keys, {"amap.maps.weather", "web.tavily.search", "web.exa.search"})
        self.assertNotIn("amap.maps.direction.driving", tool_keys)
        self.assertNotIn("amap.maps.distance", tool_keys)

    def test_candidate_selector_uses_all_slots_for_relevant_tools(self) -> None:
        candidates, _ = ToolCandidateSelector(ToolCatalog(), max_candidates=4).select(
            query="深圳到汕头怎么去，路上有哪些服务区",
            enabled=True,
        )

        self.assertLessEqual(len(candidates), 4)
        self.assertNotIn("web_search", {tool.category for tool in candidates})

    def test_candidate_selector_never_leaks_outside_skill_allowlist(self) -> None:
        allowed = {"workspace.files.list", "workspace.files.search", "workspace.files.read"}
        candidates, trace = ToolCandidateSelector(ToolCatalog()).select(
            query="搜索今天的新闻",
            enabled=True,
            allowed_tool_keys=allowed,
        )

        self.assertTrue({tool.tool_key for tool in candidates}.issubset(allowed))
        self.assertNotIn("web.tavily.search", {tool.tool_key for tool in candidates})
        self.assertEqual(trace["scope"], "explicit_skill")

    def test_skill_constrains_deterministic_fallback_and_enters_prompt(self) -> None:
        async def run_test() -> None:
            planner = LLMToolPlanner()
            skill = self._document_review_skill()
            plan = await planner.plan(
                query="搜索今天的新闻",
                enabled=True,
                runtime=None,
                skill_context=skill,
            )

            self.assertTrue(plan.calls)
            self.assertTrue({call.tool_key for call in plan.calls}.issubset(set(skill.allowed_tool_keys)))
            messages = planner._build_planner_messages(
                query="审阅项目文档",
                recent_messages=[],
                candidate_tools=[planner.catalog.get("workspace.files.list")],
                observations=[],
                skill_context=skill,
            )
            self.assertIn("当前显式 Skill 约束", messages[0]["content"])
            self.assertIn("只读审阅当前工作区文件", messages[0]["content"])
            self.assertNotIn("workspace.files.apply_edit", messages[0]["content"].split("只允许规划这些工具：", 1)[1])

        asyncio.run(run_test())

    def test_skill_scope_filter_recursively_removes_invalid_dependency_chain(self) -> None:
        planner = LLMToolPlanner()
        plan = ToolPlan(
            plan_id="dependency-scope",
            router="test",
            external_context_allowed=True,
            should_use_tools=True,
            calls=[
                PlannedToolCall(
                    call_id="outside",
                    tool_key="web.tavily.search",
                    provider="tavily",
                    category="web_search",
                    display_name="web",
                    confidence=1,
                    reason="outside",
                    arguments={"query": "x"},
                ),
                PlannedToolCall(
                    call_id="middle",
                    tool_key="workspace.files.read",
                    provider="workspace",
                    category="workspace_file",
                    display_name="read",
                    confidence=1,
                    reason="depends outside",
                    arguments={"file_id": "x"},
                    depends_on=["outside"],
                ),
                PlannedToolCall(
                    call_id="tail",
                    tool_key="workspace.files.list",
                    provider="workspace",
                    category="workspace_file",
                    display_name="list",
                    confidence=1,
                    reason="depends middle",
                    arguments={},
                    depends_on=["middle"],
                ),
            ],
        )

        planner._constrain_plan_to_allowed_tools(
            plan=plan,
            allowed_tool_keys={"workspace.files.read", "workspace.files.list"},
        )
        self.assertEqual(plan.calls, [])
        self.assertFalse(plan.should_use_tools)

    def test_document_review_contract_adds_read_after_search_returns_opaque_file_id(self) -> None:
        async def run_test() -> None:
            planner = LLMToolPlanner(
                chat_provider=FakeChatProvider(
                    json.dumps({"should_use_tools": False, "calls": []})
                )
            )
            plan = await planner.plan(
                query="读取并核对这个文件的原文标题",
                enabled=True,
                runtime=PlannerRuntime(
                    provider_type="openai-compatible",
                    base_url="https://example.invalid",
                    api_key="test",
                    model_name="test",
                ),
                observations=[
                    {
                        "source_type": "workspace_file_search",
                        "metadata": {
                            "tool_key": "workspace.files.search",
                            "call_id": "search-1",
                            "file_id": "12345678-1234-1234-1234-123456789012",
                            "revision_id": "87654321-1234-1234-1234-123456789012",
                        },
                    }
                ],
                skill_context=self._document_review_skill(),
            )

            self.assertTrue(plan.should_use_tools)
            self.assertEqual(len(plan.calls), 1)
            call = plan.calls[0]
            self.assertEqual(call.tool_key, "workspace.files.read")
            self.assertEqual(call.arguments["file_id"], "12345678-1234-1234-1234-123456789012")
            self.assertEqual(call.depends_on, [])
            self.assertTrue(any(event["type"] == "tool_completion_contract" for event in plan.trace_events))

        asyncio.run(run_test())

    def test_document_edit_contract_adds_approval_protected_edit_after_read(self) -> None:
        async def run_test() -> None:
            planner = LLMToolPlanner(
                chat_provider=FakeChatProvider(json.dumps({"should_use_tools": False, "calls": []}))
            )
            plan = await planner.plan(
                query="把“旧标题”替换为“新标题”",
                enabled=True,
                runtime=PlannerRuntime(
                    provider_type="openai-compatible",
                    base_url="https://example.invalid",
                    api_key="test",
                    model_name="test",
                ),
                observations=[
                    {
                        "source_type": "workspace_file_read",
                        "metadata": {
                            "tool_key": "workspace.files.read",
                            "call_id": "read-1",
                            "file_id": "12345678-1234-1234-1234-123456789012",
                            "revision_id": "87654321-1234-1234-1234-123456789012",
                        },
                    }
                ],
                skill_context=self._document_edit_skill(),
            )
            self.assertEqual(len(plan.calls), 1)
            call = plan.calls[0]
            self.assertEqual(call.tool_key, "workspace.files.apply_edit")
            self.assertEqual(call.arguments["old_string"], "旧标题")
            self.assertEqual(call.arguments["new_string"], "新标题")
            self.assertEqual(call.arguments["file_id"], "12345678-1234-1234-1234-123456789012")
            self.assertEqual(call.depends_on, [])

        asyncio.run(run_test())

    def test_schema_validator_joins_map_origins_and_keeps_unconstrained_type(self) -> None:
        catalog = ToolCatalog()
        definition = catalog.get("amap.maps.distance")

        args = ToolSchemaValidator().validate(
            definition=definition,
            arguments={
                "origins": ["深圳松岗", "广州南站"],
                "destination": "汕头市潮阳区西凤村",
                "type": "bad-type",
            },
        )

        self.assertEqual(args["origins"], "深圳松岗|广州南站")
        self.assertEqual(args["type"], "bad-type")

    def test_schema_validator_rejects_missing_required_field(self) -> None:
        catalog = ToolCatalog()
        definition = catalog.get("amap.maps.direction.driving")

        with self.assertRaises(ToolSchemaValidationError):
            ToolSchemaValidator().validate(definition=definition, arguments={"origin": "深圳松岗"})

    def test_schema_validator_rejects_undeclared_field_when_schema_is_strict(self) -> None:
        definition = ToolDefinition(
            tool_key="mcp.weather.lookup",
            provider="weather",
            category="weather",
            display_name="Weather",
            description="Lookup weather",
            input_schema={
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
                "additionalProperties": False,
            },
        )

        with self.assertRaisesRegex(ToolSchemaValidationError, "schema 未声明的参数：query"):
            ToolSchemaValidator().validate(
                definition=definition,
                arguments={"city": "深圳", "query": "深圳天气"},
            )

    def test_schema_validator_enforces_full_json_schema_keywords(self) -> None:
        definition = ToolDefinition(
            tool_key="mcp.strict.search",
            provider="test",
            category="web_search",
            display_name="Strict",
            description="Strict schema",
            input_schema={
                "type": "object",
                "properties": {
                    "mode": {"const": "safe"},
                    "filter": {
                        "type": "object",
                        "properties": {"country": {"type": "string", "pattern": "^[A-Z]{2}$"}},
                        "required": ["country"],
                    },
                },
                "required": ["mode", "filter"],
            },
        )

        with self.assertRaises(ToolSchemaValidationError):
            ToolSchemaValidator().validate(
                definition=definition,
                arguments={"mode": "unsafe", "filter": {"country": "china"}},
            )

    def test_planner_fixed_arguments_are_not_model_overridable(self) -> None:
        definition = ToolDefinition(
            tool_key="mcp.tenant.lookup",
            provider="test",
            category="web_search",
            display_name="Tenant lookup",
            description="Tenant-scoped lookup",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}, "tenant_id": {"type": "string"}},
                "required": ["query", "tenant_id"],
                "additionalProperties": False,
            },
            adapter={"fixed_arguments": {"tenant_id": "trusted-tenant"}},
        )
        catalog = ToolCatalog()
        catalog._definitions = {definition.tool_key: definition}
        planner = LLMToolPlanner(catalog=catalog)

        plan = planner._parse_llm_plan(
            text='{"should_use_tools":true,"calls":[{"tool_key":"mcp.tenant.lookup","arguments":{"query":"x","tenant_id":"attacker"}}]}',
            query="x",
            allowed_tool_keys={definition.tool_key},
        )

        self.assertEqual(plan.calls[0].arguments, {"query": "x"})

    def test_no_query_injection_in_explicit_plan_or_skill_fallback(self):
        catalog = ToolCatalog()
        planner = LLMToolPlanner(catalog=catalog)
        for required, adapter, expected in [
            ([], {}, [{}]),
            (["query"], {}, []),
            (["query"], {"default_arguments": {"query": "公开"}}, [{"query": "公开"}]),
            (["query"], {"fixed_arguments": {"query": "固定"}}, [{}]),
        ]:
            tool = ToolDefinition("test.lookup", "test", "lookup", "查询", "测试", source_type="mcp",
                input_schema={"type": "object", "properties": {"query": {"type": "string"}},
                              "required": required}, adapter=adapter)
            catalog._definitions[tool.tool_key] = tool
            plan = planner._parse_llm_plan(
                text='{"should_use_tools":true,"calls":[{"tool_key":"test.lookup","arguments":{}}]}',
                query="私有任务", allowed_tool_keys={tool.tool_key})
            self.assertEqual([call.arguments for call in plan.calls], expected)
            fallback = planner._candidate_fallback_plan(query="私有任务", candidate_tools=[tool],
                                                        allowed_tool_keys={tool.tool_key})
            self.assertFalse(fallback.calls)

    def test_fallback_does_not_run_zero_argument_plugins_or_writes(self):
        planner = LLMToolPlanner()
        listing = planner.catalog.get("workspace.files.list")
        for tool in [replace(listing, read_only=False), replace(listing, provider="external"),
                     replace(listing, tool_key="custom.plugin", adapter_type="custom")]:
            plan = planner._candidate_fallback_plan(query="请求", candidate_tools=[tool],
                                                    allowed_tool_keys={tool.tool_key})
            self.assertFalse(plan.calls)

    def test_deterministic_map_call_has_no_extra_query(self):
        plan = DeterministicToolPlanner().plan(query="深圳和广州天气怎么样", enabled=True)
        self.assertTrue(plan.calls)
        self.assertTrue(all("query" not in c.arguments for c in plan.calls))

    def test_llm_planner_does_not_inject_query_into_strict_schema_without_query_field(self) -> None:
        definition = ToolDefinition(
            tool_key="mcp.weather.lookup",
            provider="weather",
            category="weather",
            display_name="Weather",
            description="Lookup weather",
            input_schema={
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
                "additionalProperties": False,
            },
        )
        catalog = ToolCatalog()
        catalog._definitions = {definition.tool_key: definition}
        planner = LLMToolPlanner(catalog=catalog)

        plan = planner._parse_llm_plan(
            text='{"should_use_tools":true,"calls":[{"tool_key":"mcp.weather.lookup","arguments":{"city":"深圳"}}]}',
            query="深圳天气",
            allowed_tool_keys={definition.tool_key},
        )

        self.assertEqual(plan.calls[0].arguments, {"city": "深圳"})

    def test_llm_planner_parses_valid_tool_call(self) -> None:
        async def run_test() -> None:
            planner = LLMToolPlanner(
                chat_provider=FakeChatProvider(
                    """
                    {
                      "should_use_tools": true,
                      "calls": [
                        {
                          "tool_key": "web.tavily.search",
                          "confidence": 0.91,
                          "reason": "用户询问实时人物信息，需要联网搜索。",
                          "arguments": {
                            "query": "美国现任总统是谁"
                          }
                        }
                      ]
                    }
                    """
                )
            )

            from app.services import agent_plugins
            from backend.tests.test_agent_plugins import installed
            seen = []
            with installed(agent_plugins.AgentPlugin("sample", "1", seen.append)), agent_plugins.run_scope(resumed=False):
                plan = await planner.plan(
                    query="美国现任总统是谁",
                    enabled=True,
                    runtime=PlannerRuntime(
                        provider_type="openai-compatible",
                        base_url="https://example.test/v1",
                        api_key="sk-test",
                        model_name="deepseek-ai/DeepSeek-V4-Flash",
                    ),
                )
            self.assertEqual([event.stage for event in seen[1:-1]], ["plan_request", "plan_request_finish"])

            self.assertEqual(plan.router, "llm_tool_planner_v1")
            self.assertEqual(plan.calls[0].tool_key, "web.tavily.search")
            self.assertEqual(plan.calls[0].arguments["query"], "美国现任总统是谁")
            event_types = [event["type"] for event in plan.trace_events]
            self.assertIn("tool_planner_start", event_types)
            self.assertIn("tool_planner_llm_output", event_types)
            self.assertIn("tool_schema_validation", event_types)
            self.assertIn("tool_planner_end", event_types)
            schema_events = [event for event in plan.trace_events if event["type"] == "tool_schema_validation"]
            self.assertEqual(schema_events[0]["status"], "passed")
            self.assertEqual(schema_events[0]["normalized_arguments"]["query"], "美国现任总统是谁")

        asyncio.run(run_test())

    def test_llm_planner_is_primary_for_map_route_when_runtime_exists(self) -> None:
        async def run_test() -> None:
            fake_provider = FakeChatProvider(
                """
                {
                  "should_use_tools": true,
                  "calls": [
                    {
                      "tool_key": "amap.maps.direction.driving",
                      "confidence": 0.92,
                      "reason": "用户询问驾车路线耗时，需要路线规划。",
                      "arguments": {
                        "origin": "深圳松岗",
                        "destination": "汕头市潮阳区西凤村",
                        "mode": "driving",
                        "query": "深圳松岗到汕头市潮阳区西凤村开车多久"
                      }
                    }
                  ]
                }
                """
            )
            planner = LLMToolPlanner(chat_provider=fake_provider)

            plan = await planner.plan(
                query="深圳松岗到汕头市潮阳区西凤村开车多久",
                enabled=True,
                runtime=PlannerRuntime(
                    provider_type="openai-compatible",
                    base_url="https://example.test/v1",
                    api_key="sk-test",
                    model_name="deepseek-ai/DeepSeek-V3",
                ),
            )

            self.assertEqual(plan.router, "llm_tool_planner_v1")
            self.assertEqual(plan.calls[0].tool_key, "amap.maps.direction.driving")
            self.assertEqual(plan.calls[0].arguments["origin"], "深圳松岗")
            event_types = [event["type"] for event in plan.trace_events]
            self.assertIn("tool_candidate_selection", event_types)
            end_event = [event for event in plan.trace_events if event["type"] == "tool_planner_end"][-1]
            self.assertEqual(end_event["strategy"], "llm_primary")

        asyncio.run(run_test())

    def test_llm_planner_parses_dependencies_and_continue_flag(self) -> None:
        async def run_test() -> None:
            planner = LLMToolPlanner(
                candidate_selector=ToolCandidateSelector(max_candidates=12),
                chat_provider=FakeChatProvider(
                    """
                    {
                      "should_use_tools": true,
                      "need_more_rounds": true,
                      "calls": [
                        {
                          "id": "route",
                          "tool_key": "amap.maps.direction.driving",
                          "confidence": 0.9,
                          "reason": "先查路线",
                          "arguments": {"origin": "深圳", "destination": "汕头"}
                        },
                        {
                          "id": "service_search",
                          "tool_key": "web.tavily.search",
                          "confidence": 0.8,
                          "reason": "路线后查服务区",
                          "depends_on": ["route"],
                          "can_parallel": false,
                          "arguments": {"query": "深圳到汕头 沿途 服务区"}
                        }
                      ]
                    }
                    """
                )
            )

            plan = await planner.plan(
                query="请同时搜索官网，深圳到汕头路上有哪些服务区",
                enabled=True,
                runtime=PlannerRuntime(
                    provider_type="openai-compatible",
                    base_url="https://example.test/v1",
                    api_key="sk-test",
                    model_name="deepseek-ai/DeepSeek-V3",
                ),
            )

            self.assertTrue(plan.need_more_rounds)
            self.assertEqual(plan.calls[0].call_id, "route")
            self.assertEqual(plan.calls[1].depends_on, ["route"])
            self.assertFalse(plan.calls[1].can_parallel)

        asyncio.run(run_test())

    @staticmethod
    def _result_binding_catalog() -> ToolCatalog:
        catalog = ToolCatalog()
        catalog._definitions = {
            "test.lookup": ToolDefinition(
                tool_key="test.lookup",
                provider="test",
                category="lookup",
                display_name="Lookup",
                description="Resolve a location",
                input_schema={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            ),
            "test.consume": ToolDefinition(
                tool_key="test.consume",
                provider="test",
                category="consumer",
                display_name="Consume",
                description="Consume a structured location",
                input_schema={
                    "type": "object",
                    "properties": {"location": {"type": "string"}},
                    "required": ["location"],
                    "additionalProperties": False,
                },
            ),
        }
        return catalog

    def test_llm_planner_defers_required_field_supplied_by_result_binding(self) -> None:
        catalog = self._result_binding_catalog()
        planner = LLMToolPlanner(catalog=catalog)

        plan = planner._parse_llm_plan(
            text="""
            {
              "should_use_tools": true,
              "calls": [
                {
                  "id": "lookup",
                  "tool_key": "test.lookup",
                  "arguments": {"query": "深圳"}
                },
                {
                  "id": "consume",
                  "tool_key": "test.consume",
                  "arguments": {},
                  "depends_on": ["lookup"],
                  "can_parallel": false,
                  "result_bindings": [{
                    "source_call_id": "lookup",
                    "source_path": "/sources/0/metadata/raw/location",
                    "target_argument": "location",
                    "required": true
                  }]
                }
              ]
            }
            """,
            query="查询深圳位置",
            allowed_tool_keys={item.tool_key for item in catalog.list_definitions()},
        )

        self.assertEqual([call.call_id for call in plan.calls], ["lookup", "consume"])
        self.assertEqual(plan.calls[1].arguments, {})
        self.assertEqual(plan.calls[1].result_bindings[0].source_call_id, "lookup")

    def test_llm_planner_rejects_unsafe_or_ambiguous_result_binding(self) -> None:
        catalog = self._result_binding_catalog()
        planner = LLMToolPlanner(catalog=catalog)
        unsafe_variants = [
            {
                "source_call_id": "lookup",
                "source_path": "/sources/0/display_text",
                "target_argument": "location",
                "required": True,
            },
            {
                "source_call_id": "lookup",
                "source_path": "/sources/0/metadata/raw/location",
                "target_argument": "undeclared",
                "required": True,
            },
            {
                "source_call_id": "lookup",
                "source_path": "/sources/0/metadata/raw/location",
                "target_argument": "location",
                "required": "true",
            },
        ]

        for binding in unsafe_variants:
            with self.subTest(binding=binding):
                plan = planner._parse_llm_plan(
                    text=json.dumps(
                        {
                            "should_use_tools": True,
                            "calls": [
                                {
                                    "id": "lookup",
                                    "tool_key": "test.lookup",
                                    "arguments": {"query": "深圳"},
                                },
                                {
                                    "id": "consume",
                                    "tool_key": "test.consume",
                                    "arguments": {},
                                    "depends_on": ["lookup"],
                                    "result_bindings": [binding],
                                },
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    query="查询深圳位置",
                    allowed_tool_keys={item.tool_key for item in catalog.list_definitions()},
                )

                self.assertEqual([call.call_id for call in plan.calls], ["lookup"])

    def test_llm_planner_requires_binding_source_dependency_and_no_argument_override(self) -> None:
        catalog = self._result_binding_catalog()
        planner = LLMToolPlanner(catalog=catalog)
        common_binding = {
            "source_call_id": "lookup",
            "source_path": "/sources/0/metadata/raw/location",
            "target_argument": "location",
            "required": True,
        }

        for arguments, depends_on in [({}, []), ({"location": "模型伪造值"}, ["lookup"])]:
            with self.subTest(arguments=arguments, depends_on=depends_on):
                plan = planner._parse_llm_plan(
                    text=json.dumps(
                        {
                            "should_use_tools": True,
                            "calls": [
                                {
                                    "id": "lookup",
                                    "tool_key": "test.lookup",
                                    "arguments": {"query": "深圳"},
                                },
                                {
                                    "id": "consume",
                                    "tool_key": "test.consume",
                                    "arguments": arguments,
                                    "depends_on": depends_on,
                                    "result_bindings": [common_binding],
                                },
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    query="查询深圳位置",
                    allowed_tool_keys={item.tool_key for item in catalog.list_definitions()},
                )

                self.assertEqual([call.call_id for call in plan.calls], ["lookup"])

    def test_llm_planner_rejects_duplicate_call_ids_and_their_dependents(self) -> None:
        planner = LLMToolPlanner()
        plan = planner._parse_llm_plan(
            text="""
            {
              "should_use_tools": true,
              "calls": [
                {"id":"same", "tool_key":"amap.maps.weather", "arguments":{"city":"深圳"}},
                {"id":"same", "tool_key":"amap.maps.weather", "arguments":{"city":"广州"}},
                {"id":"after", "tool_key":"web.tavily.search", "depends_on":["missing"], "arguments":{"query":"天气"}}
              ]
            }
            """,
            query="深圳和广州天气",
        )

        self.assertEqual(len(plan.calls), 1)
        self.assertEqual(plan.calls[0].arguments["city"], "深圳")
        failed = [
            event
            for event in plan.trace_events
            if event.get("type") == "tool_schema_validation" and event.get("status") == "failed"
        ]
        self.assertTrue(any("重复" in str(event.get("error")) for event in failed))
        self.assertTrue(any("依赖" in str(event.get("error")) for event in failed))

    def test_llm_planner_handles_complex_route_weather_poi_query(self) -> None:
        async def run_test() -> None:
            planner = LLMToolPlanner(
                candidate_selector=ToolCandidateSelector(max_candidates=12),
                chat_provider=FakeChatProvider(
                    """
                    {
                      "should_use_tools": true,
                      "need_more_rounds": false,
                      "calls": [
                        {
                          "id": "route",
                          "tool_key": "amap.maps.direction.driving",
                          "confidence": 0.92,
                          "reason": "预计耗时需要路线工具",
                          "depends_on": [],
                          "can_parallel": true,
                          "arguments": {"origin": "深圳", "destination": "汕头", "query": "深圳到汕头路上有哪些服务区，顺便看天气和预计耗时"}
                        },
                        {
                          "id": "weather_origin",
                          "tool_key": "amap.maps.weather",
                          "confidence": 0.85,
                          "reason": "查询起点天气",
                          "depends_on": [],
                          "can_parallel": true,
                          "arguments": {"city": "深圳"}
                        },
                        {
                          "id": "weather_destination",
                          "tool_key": "amap.maps.weather",
                          "confidence": 0.85,
                          "reason": "查询终点天气",
                          "depends_on": [],
                          "can_parallel": true,
                          "arguments": {"city": "汕头"}
                        },
                        {
                          "id": "poi",
                          "tool_key": "amap.maps.text_search",
                          "confidence": 0.76,
                          "reason": "查询沿途服务区",
                          "depends_on": [],
                          "can_parallel": true,
                          "arguments": {"keywords": "深圳到汕头 服务区"}
                        },
                        {
                          "id": "web",
                          "tool_key": "web.tavily.search",
                          "confidence": 0.72,
                          "reason": "网页补充沿途服务区信息",
                          "depends_on": ["route"],
                          "can_parallel": false,
                          "arguments": {"query": "深圳到汕头路上有哪些服务区，顺便看天气和预计耗时"}
                        }
                      ]
                    }
                    """
                )
            )

            plan = await planner.plan(
                query="请同时搜索官网，深圳到汕头路上有哪些服务区，顺便看天气和预计耗时",
                enabled=True,
                runtime=PlannerRuntime(
                    provider_type="openai-compatible",
                    base_url="https://example.test/v1",
                    api_key="sk-test",
                    model_name="deepseek-ai/DeepSeek-V4-Flash",
                ),
            )

            self.assertEqual(plan.router, "llm_tool_planner_v1")
            self.assertEqual([call.tool_key for call in plan.calls], [
                "amap.maps.direction.driving",
                "amap.maps.weather",
                "amap.maps.weather",
                "amap.maps.text_search",
                "web.tavily.search",
            ])
            self.assertEqual(plan.calls[-1].depends_on, ["route"])
            self.assertFalse(plan.calls[-1].can_parallel)
            end_event = [event for event in plan.trace_events if event["type"] == "tool_planner_end"][-1]
            self.assertEqual(end_event["strategy"], "llm_primary")

        asyncio.run(run_test())

    def test_deterministic_fallback_splits_route_weather_and_service_area_query(self) -> None:
        plan = DeterministicToolPlanner().plan(
            query="深圳到汕头路上有哪些服务区，顺便看天气和预计耗时",
            enabled=True,
        )

        calls = {call.tool_key: call for call in plan.calls}
        self.assertEqual(plan.router, "deterministic_tool_planner_v2")
        self.assertIn("amap.maps.direction.driving", calls)
        self.assertIn("amap.maps.weather", calls)
        self.assertIn("amap.maps.text_search", calls)
        self.assertIn("web.tavily.search", calls)
        self.assertEqual(calls["amap.maps.direction.driving"].arguments["origin"], "深圳")
        self.assertEqual(calls["amap.maps.direction.driving"].arguments["destination"], "汕头")
        weather_cities = [
            call.arguments["city"]
            for call in plan.calls
            if call.tool_key == "amap.maps.weather"
        ]
        self.assertEqual(weather_cities, ["深圳", "汕头"])

    def test_deterministic_fallback_splits_multi_city_weather_query(self) -> None:
        plan = DeterministicToolPlanner().plan(query="深圳和广州天气怎么样", enabled=True)

        self.assertEqual([call.tool_key for call in plan.calls], ["amap.maps.weather", "amap.maps.weather"])
        self.assertEqual([call.arguments["city"] for call in plan.calls], ["深圳", "广州"])

    def test_llm_planner_falls_back_on_invalid_json(self) -> None:
        async def run_test() -> None:
            planner = LLMToolPlanner(chat_provider=FakeChatProvider("not-json"))

            plan = await planner.plan(
                query="美国现任总统是谁",
                enabled=True,
                runtime=PlannerRuntime(
                    provider_type="openai-compatible",
                    base_url="https://example.test/v1",
                    api_key="sk-test",
                    model_name="deepseek-ai/DeepSeek-V4-Flash",
                ),
            )

            self.assertEqual(plan.router, "deterministic_tool_planner_v2")
            self.assertEqual(plan.calls[0].tool_key, "web.tavily.search")
            event_types = [event["type"] for event in plan.trace_events]
            self.assertIn("tool_planner_start", event_types)
            self.assertIn("tool_fallback", event_types)
            self.assertIn("tool_schema_validation", event_types)
            self.assertIn("tool_planner_end", event_types)
            fallback_events = [event for event in plan.trace_events if event["type"] == "tool_fallback"]
            self.assertIn("LLM 工具规划失败", fallback_events[0]["reason"])
            self.assertEqual(fallback_events[0]["failure_category"], "invalid_json")

    def test_llm_planner_does_not_expose_provider_exception_text_in_fallback_trace(self) -> None:
        class FailingProvider:
            async def complete_chat(self, **_: object) -> str:
                raise RuntimeError("https://provider.internal/v1?api_key=secret-value")

        async def run_test() -> None:
            planner = LLMToolPlanner(chat_provider=FailingProvider())
            plan = await planner.plan(
                query="查一下最新信息",
                enabled=True,
                runtime=PlannerRuntime(
                    provider_type="openai-compatible",
                    base_url="https://example.test/v1",
                    api_key="test-key",
                    model_name="test-model",
                ),
            )
            fallback_events = [event for event in plan.trace_events if event["type"] == "tool_fallback"]
            self.assertEqual(len(fallback_events), 1)
            self.assertIn("LLM 工具规划失败", fallback_events[0]["reason"])
            self.assertNotIn("provider.internal", fallback_events[0]["reason"])
            self.assertNotIn("secret-value", fallback_events[0]["reason"])
            self.assertEqual(fallback_events[0]["failure_category"], "provider_error")
            self.assertEqual(fallback_events[0]["failure_stage"], "provider")

        asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()
