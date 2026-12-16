from __future__ import annotations

import asyncio
import unittest

from app.services.agent_graph.agent_graph import run_tool_plan
from app.services.tools.catalog import ToolCatalog
from app.services.tools.schemas import (
    ExternalSource,
    PlannedToolCall,
    ToolCallResult,
    ToolDefinition,
    ToolPlan,
    ToolResultBinding,
    ToolTraceEvent,
)
from app.services.tools.workflow import (
    ToolExecutionFailed,
    ToolRunCallLedger,
    ToolWorkflowAggregate,
    ToolWorkflowService,
    decide_workflow_action,
)


class FakeWorkflowExecutor:
    def __init__(self) -> None:
        self.calls: list[PlannedToolCall] = []

    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        return (
            ToolCallResult(
                call=call,
                status="success",
                sources=[
                    ExternalSource(
                        source_type=call.category,
                        provider=call.provider,
                        title=f"{call.display_name}结果",
                        display_text=f"{call.tool_key} result",
                    )
                ],
                elapsed_ms=1,
            ),
            [
                ToolTraceEvent(
                    type="tool_call_end",
                    payload={
                        "call_id": call.call_id,
                        "tool_key": call.tool_key,
                        "status": "success",
                        "sources_count": 1,
                    },
                )
            ],
        )


class ConcurrencyProbeExecutor(FakeWorkflowExecutor):
    """记录 Executor 实际并发量，验证外层 Policy 不是只写 Trace。"""

    def __init__(self) -> None:
        super().__init__()
        self.active_calls = 0
        self.max_active_calls = 0

    async def execute(self, call: PlannedToolCall):
        self.active_calls += 1
        self.max_active_calls = max(self.max_active_calls, self.active_calls)
        try:
            await asyncio.sleep(0.01)
            return await super().execute(call)
        finally:
            self.active_calls -= 1


class FailingFirstExecutor(FakeWorkflowExecutor):
    async def execute(self, call: PlannedToolCall):
        if call.call_id == "first":
            self.calls.append(call)
            return (
                ToolCallResult(
                    call=call,
                    status="failed",
                    sources=[],
                    elapsed_ms=1,
                    error_message="simulated failure",
                ),
                [],
            )
        return await super().execute(call)


class RaisingExecutor(FakeWorkflowExecutor):
    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        if call.call_id == "broken":
            raise ToolExecutionFailed("internal endpoint and secret must not escape")
        return await super().execute(call)


class RaisingFallbackExecutor(FakeWorkflowExecutor):
    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        if call.tool_key == "web.tavily.search":
            raise ToolExecutionFailed("fallback internal secret")
        return (
            ToolCallResult(
                call=call,
                status="failed",
                sources=[],
                elapsed_ms=1,
                error_message="primary failed",
            ),
            [],
        )


class QualityGateExecutor(FakeWorkflowExecutor):
    def __init__(self, quality_status: str) -> None:
        super().__init__()
        self.quality_status = quality_status

    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        return (
            ToolCallResult(
                call=call,
                status="success",
                sources=[
                    ExternalSource(
                        source_type=call.category,
                        provider=call.provider,
                        title=f"{call.display_name}结果",
                        display_text="低质量但非空结果",
                    )
                ],
                elapsed_ms=1,
                quality_status=self.quality_status,
                quality_reasons=[f"test_{self.quality_status}"],
            ),
            [],
        )


class NonSuccessSourceExecutor(FakeWorkflowExecutor):
    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        return (
            ToolCallResult(
                call=call,
                status="failed",
                sources=[
                    ExternalSource(
                        source_type=call.category,
                        provider=call.provider,
                        title="failed evidence",
                        display_text="must not reach the answer prompt",
                    )
                ],
                elapsed_ms=1,
                error_message="simulated failure",
            ),
            [],
        )


class ConfirmationEvidenceExecutor(FakeWorkflowExecutor):
    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        return (
            ToolCallResult(
                call=call,
                status="confirmation_required",
                sources=[
                    ExternalSource(
                        source_type="workspace_file_edit_approval",
                        provider="workspace",
                        title="pending diff",
                        display_text="awaiting confirmation",
                    )
                ],
                elapsed_ms=1,
                error_message="waiting for confirmation",
            ),
            [
                ToolTraceEvent(
                    type="tool_confirmation_required",
                    payload={"status": "waiting_approval"},
                )
            ],
        )


class ApprovalDraftExecutor(FakeWorkflowExecutor):
    """模拟已通过草案合同、但尚未修改文件的本地编辑预览。"""

    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        return (
            ToolCallResult(
                call=call,
                status="success",
                sources=[
                    ExternalSource(
                        source_type="workspace_file_edit_preview",
                        provider="workspace",
                        title="编辑预览（尚未写入）",
                        display_text="-旧内容\n+新内容",
                        metadata={"raw": {"file_id": "file-1", "applied": False}},
                    )
                ],
                elapsed_ms=1,
                quality_status="valid",
                result_semantics="approval_draft",
            ),
            [],
        )


class SameCategoryFallbackContractExecutor(FakeWorkflowExecutor):
    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        if call.tool_key == "test.primary":
            return (
                ToolCallResult(
                    call=call,
                    status="failed",
                    sources=[],
                    elapsed_ms=1,
                    error_message="primary failed",
                ),
                [],
            )
        return (
            ToolCallResult(
                call=call,
                status="success",
                sources=[
                    ExternalSource(
                        source_type="lookup",
                        provider="test",
                        title="fallback",
                        display_text="fallback evidence",
                        metadata={"raw": {"other": "value"}},
                    )
                ],
                elapsed_ms=1,
            ),
            [],
        )


class StructuredBindingExecutor(FakeWorkflowExecutor):
    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        metadata = {}
        if call.call_id == "geo":
            metadata = {"raw": {"geocodes": [{"location": "114.0579,22.5431"}]}}
        return (
            ToolCallResult(
                call=call,
                status="success",
                sources=[
                    ExternalSource(
                        source_type=call.category,
                        provider=call.provider,
                        title=f"{call.display_name}结果",
                        display_text="structured result",
                        metadata=metadata,
                    )
                ],
                elapsed_ms=1,
            ),
            [],
        )


class EmptyAnswerBindingExecutor(FakeWorkflowExecutor):
    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        return (
            ToolCallResult(
                call=call,
                status="success",
                sources=[
                    ExternalSource(
                        source_type="workspace_file_search",
                        provider="workspace",
                        title="工作区文件搜索",
                        display_text="当前项目中未找到与本次查询匹配的文件。",
                        metadata={"result_semantics": "empty_answer"},
                    )
                ],
                elapsed_ms=1,
                quality_status="valid",
                result_semantics="empty_answer",
            ),
            [],
        )


class ArgumentMutatingInvalidExecutor(FakeWorkflowExecutor):
    """Simulates Executor normalization without changing the planned intent."""

    async def execute(self, call: PlannedToolCall):
        self.calls.append(call)
        call.arguments = {**call.arguments, "executor_normalized": True}
        return (
            ToolCallResult(
                call=call,
                status="success",
                sources=[
                    ExternalSource(
                        source_type=call.category,
                        provider=call.provider,
                        title="invalid result",
                        display_text="quality gate must block this result",
                    )
                ],
                elapsed_ms=3,
                quality_status="invalid",
                quality_reasons=["test_invalid"],
            ),
            [],
        )


class ToolWorkflowTest(unittest.TestCase):
    @staticmethod
    def _binding_catalog() -> ToolCatalog:
        catalog = ToolCatalog()
        catalog._definitions = {
            "test.geo": ToolDefinition(
                tool_key="test.geo",
                provider="test",
                category="map",
                display_name="地理编码",
                description="resolve location",
                input_schema={
                    "type": "object",
                    "properties": {"address": {"type": "string"}},
                    "required": ["address"],
                    "additionalProperties": False,
                },
                adapter={"auth_type": "none"},
            ),
            "test.route": ToolDefinition(
                tool_key="test.route",
                provider="test",
                category="map",
                display_name="路线",
                description="route lookup",
                input_schema={
                    "type": "object",
                    "properties": {
                        "origin": {"type": "string"},
                        "destination": {"type": "string"},
                    },
                    "required": ["origin", "destination"],
                    "additionalProperties": False,
                },
                adapter={"auth_type": "none"},
            ),
        }
        return catalog

    def test_binds_structured_upstream_value_into_downstream_argument(self) -> None:
        async def run_test() -> None:
            executor = StructuredBindingExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=self._binding_catalog())
            plan = ToolPlan(
                plan_id="plan-binding",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="geo",
                        tool_key="test.geo",
                        provider="test",
                        category="map",
                        display_name="地理编码",
                        confidence=1.0,
                        reason="first",
                        arguments={"address": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="route",
                        tool_key="test.route",
                        provider="test",
                        category="map",
                        display_name="路线",
                        confidence=1.0,
                        reason="second",
                        arguments={"origin": "113.2644,23.1291"},
                        depends_on=["geo"],
                        can_parallel=False,
                        result_bindings=[
                            ToolResultBinding(
                                source_call_id="geo",
                                source_path="/sources/0/metadata/raw/geocodes/0/location",
                                target_argument="destination",
                            )
                        ],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="广州到深圳")

            self.assertEqual([call.call_id for call in executor.calls], ["geo", "route"])
            self.assertEqual(executor.calls[1].arguments["destination"], "114.0579,22.5431")
            binding_events = [event for event in result.events if event.type == "tool_result_binding"]
            self.assertEqual(binding_events[0].payload["status"], "resolved")

        asyncio.run(run_test())

    def test_missing_required_binding_skips_downstream_execution(self) -> None:
        async def run_test() -> None:
            executor = StructuredBindingExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=self._binding_catalog())
            plan = ToolPlan(
                plan_id="plan-missing-binding",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="geo",
                        tool_key="test.geo",
                        provider="test",
                        category="map",
                        display_name="地理编码",
                        confidence=1.0,
                        reason="first",
                        arguments={"address": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="route",
                        tool_key="test.route",
                        provider="test",
                        category="map",
                        display_name="路线",
                        confidence=1.0,
                        reason="second",
                        arguments={"origin": "113.2644,23.1291"},
                        depends_on=["geo"],
                        can_parallel=False,
                        result_bindings=[
                            ToolResultBinding(
                                source_call_id="geo",
                                source_path="/sources/0/metadata/raw/geocodes/9/location",
                                target_argument="destination",
                            )
                        ],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="广州到深圳")

            self.assertEqual([call.call_id for call in executor.calls], ["geo"])
            failed = [
                event
                for event in result.events
                if event.type == "tool_result_binding" and event.payload.get("status") == "failed"
            ]
            self.assertEqual(len(failed), 1)

        asyncio.run(run_test())

    def test_result_binding_without_dependency_is_fail_closed(self) -> None:
        async def run_test() -> None:
            executor = StructuredBindingExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=self._binding_catalog())
            plan = ToolPlan(
                plan_id="plan-binding-without-dependency",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="geo",
                        tool_key="test.geo",
                        provider="test",
                        category="map",
                        display_name="地理编码",
                        confidence=1.0,
                        reason="first",
                        arguments={"address": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="route",
                        tool_key="test.route",
                        provider="test",
                        category="map",
                        display_name="路线",
                        confidence=1.0,
                        reason="模型试图绕过依赖",
                        arguments={"origin": "113.2644,23.1291"},
                        # 故意不声明 depends_on；绑定校验必须阻止提前执行。
                        result_bindings=[
                            ToolResultBinding(
                                source_call_id="geo",
                                source_path="/sources/0/metadata/raw/geocodes/0/location",
                                target_argument="destination",
                            )
                        ],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="广州到深圳")

            self.assertEqual([call.call_id for call in executor.calls], ["geo"])
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["route"].execution_status, "blocked")
            self.assertEqual(outcomes["route"].error_category, "result_binding_invalid")
            self.assertEqual(result.aggregate.independent_failed_steps, 0)
            self.assertEqual(result.aggregate.dependency_blocked_steps, 0)

        asyncio.run(run_test())

    def test_stable_arguments_use_canonical_nested_json(self) -> None:
        common = {
            "call_id": "call",
            "tool_key": "test.tool",
            "provider": "test",
            "category": "test",
            "display_name": "Test",
            "confidence": 1.0,
            "reason": "test",
        }
        first = PlannedToolCall(arguments={"filter": {"b": 2, "a": 1}}, **common)
        second = PlannedToolCall(arguments={"filter": {"a": 1, "b": 2}}, **common)

        self.assertEqual(
            ToolWorkflowService._stable_arguments(first),
            ToolWorkflowService._stable_arguments(second),
        )
        self.assertEqual(
            ToolWorkflowService.call_fingerprint_for(first),
            ToolWorkflowService.call_fingerprint_for(second),
        )

    def test_run_ledger_blocks_same_invalid_call_across_replans(self) -> None:
        async def run_test() -> None:
            executor = ArgumentMutatingInvalidExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            ledger = ToolRunCallLedger()
            common = {
                "tool_key": "amap.maps.weather",
                "provider": "amap",
                "category": "weather",
                "display_name": "高德天气",
                "confidence": 1.0,
                "reason": "same canonical request",
                "arguments": {"city": "深圳"},
            }
            first_plan = ToolPlan(
                plan_id="ledger-first",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[PlannedToolCall(call_id="first", **common)],
            )
            second_plan = ToolPlan(
                plan_id="ledger-second",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[PlannedToolCall(call_id="second", **common)],
            )

            first_result = await run_tool_plan(workflow, plan=first_plan, query="深圳天气", call_ledger=ledger)
            second_result = await run_tool_plan(workflow, plan=second_plan, query="深圳天气", call_ledger=ledger)

            self.assertEqual([call.call_id for call in executor.calls], ["first"])
            self.assertEqual(first_result.step_outcomes[0].execution_status, "failed")
            self.assertEqual(first_result.step_outcomes[0].quality_status, "invalid")
            duplicate = second_result.step_outcomes[0]
            self.assertEqual(duplicate.execution_status, "blocked")
            self.assertEqual(duplicate.error_category, "duplicate_across_run")
            self.assertEqual(duplicate.next_action, "replan")
            self.assertEqual(second_result.aggregate_status, "blocked")
            feedback = next(item.to_planner_observation(round_index=2) for item in second_result.feedback
                            if item.error_category == "duplicate_across_run")
            self.assertEqual(feedback["source_type"], "tool_quality_feedback")
            self.assertEqual(feedback["error_category"], "duplicate_across_run")
            self.assertNotIn("深圳", feedback["display_text"])
            self.assertNotIn("深圳", duplicate.call_fingerprint)
            self.assertTrue(duplicate.call_fingerprint.startswith("sha256:"))

        asyncio.run(run_test())

    def test_run_ledger_allows_same_tool_with_different_arguments(self) -> None:
        async def run_test() -> None:
            executor = QualityGateExecutor("invalid")
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            ledger = ToolRunCallLedger()

            def build_plan(*, plan_id: str, call_id: str, city: str) -> ToolPlan:
                return ToolPlan(
                    plan_id=plan_id,
                    router="test",
                    external_context_allowed=True,
                    should_use_tools=True,
                    calls=[
                        PlannedToolCall(
                            call_id=call_id,
                            tool_key="amap.maps.weather",
                            provider="amap",
                            category="weather",
                            display_name="高德天气",
                            confidence=1.0,
                            reason="changed city is a legitimate re-plan",
                            arguments={"city": city},
                        )
                    ],
                )

            await run_tool_plan(workflow, plan=build_plan(plan_id="first", call_id="first", city="深圳"), query="天气", call_ledger=ledger)
            second_result = await run_tool_plan(workflow,
                plan=build_plan(plan_id="second", call_id="second", city="广州"),
                query="天气",
                call_ledger=ledger,
            )

            self.assertEqual([call.arguments["city"] for call in executor.calls], ["深圳", "广州"])
            self.assertEqual(second_result.step_outcomes[0].error_category, "quality_result_not_usable")
            self.assertNotEqual(second_result.step_outcomes[0].error_category, "duplicate_across_run")

        asyncio.run(run_test())

    def test_unbound_call_does_not_require_workflow_catalog_definition(self) -> None:
        async def run_test() -> None:
            executor = FakeWorkflowExecutor()
            catalog = ToolCatalog()
            catalog._definitions = {}
            workflow = ToolWorkflowService(executor=executor, registry=catalog)
            plan = ToolPlan(
                plan_id="plan-dynamic-unbound",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="dynamic",
                        tool_key="dynamic.test.tool",
                        provider="dynamic",
                        category="test",
                        display_name="Dynamic",
                        confidence=1.0,
                        reason="executor owns final catalog enforcement",
                        arguments={"query": "test"},
                    )
                ],
            )

            await run_tool_plan(workflow, plan=plan, query="test")

            self.assertEqual([call.call_id for call in executor.calls], ["dynamic"])

        asyncio.run(run_test())

    def test_executes_multiple_planned_calls_with_limits(self) -> None:
        async def run_test() -> None:
            executor = FakeWorkflowExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog(), max_tool_calls=2)
            plan = ToolPlan(
                plan_id="plan-1",
                router="llm_tool_planner_v1",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="call-1",
                        tool_key="amap.maps.direction.driving",
                        provider="amap",
                        category="map_route",
                        display_name="高德路线",
                        confidence=0.9,
                        reason="route",
                        arguments={"query": "深圳到汕头"},
                    ),
                    PlannedToolCall(
                        call_id="call-2",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="高德天气",
                        confidence=0.8,
                        reason="weather",
                        arguments={"city": "深圳", "query": "深圳天气"},
                    ),
                    PlannedToolCall(
                        call_id="call-3",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Tavily 搜索",
                        confidence=0.7,
                        reason="web",
                        arguments={"query": "深圳到汕头"},
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳到汕头路上天气怎么样")

            self.assertEqual(len(executor.calls), 2)
            self.assertEqual(len(result.sources), 2)
            self.assertEqual(result.selected_tool, "weather")
            event_types = [event.type for event in result.events]
            self.assertIn("tool_workflow_start", event_types)
            self.assertIn("tool_workflow_batch", event_types)
            self.assertIn("tool_workflow_step", event_types)
            self.assertIn("tool_workflow_step_state", event_types)
            self.assertIn("tool_workflow_step_outcome", event_types)
            self.assertIn("tool_workflow_end", event_types)
            batch = [event for event in result.events if event.type == "tool_workflow_batch"][0]
            self.assertEqual(batch.payload["mode"], "parallel")
            call_one_states = [
                event.payload["state"]
                for event in result.events
                if event.type == "tool_workflow_step_state" and event.payload["call_id"] == "call-1"
            ]
            self.assertEqual(call_one_states, ["pending", "ready", "running"])
            # The executor completed the two admitted calls.  The third declared
            # call was not silently discarded: the workflow records its budget
            # block, therefore the plan is only partially completed.
            self.assertEqual(result.aggregate_status, "partial")
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["call-3"].execution_status, "blocked")
            self.assertEqual(outcomes["call-3"].error_category, "tool_call_budget_exceeded")

        asyncio.run(run_test())

    def test_respects_dependencies_between_calls(self) -> None:
        async def run_test() -> None:
            executor = FakeWorkflowExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog(), max_tool_calls=3)
            plan = ToolPlan(
                plan_id="plan-deps",
                router="llm_tool_planner_v1",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="route",
                        tool_key="amap.maps.direction.driving",
                        provider="amap",
                        category="map_route",
                        display_name="高德路线",
                        confidence=0.9,
                        reason="route first",
                        arguments={"origin": "深圳", "destination": "汕头"},
                    ),
                    PlannedToolCall(
                        call_id="service_areas",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Tavily 搜索",
                        confidence=0.8,
                        reason="search after route",
                        arguments={"query": "深圳到汕头 沿途 服务区"},
                        depends_on=["route"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳到汕头路上有哪些服务区")

            self.assertEqual([call.call_id for call in executor.calls], ["route", "service_areas"])
            batches = [event for event in result.events if event.type == "tool_workflow_batch"]
            self.assertEqual(len(batches), 2)
            self.assertEqual(batches[0].payload["call_ids"], ["route"])
            self.assertEqual(batches[1].payload["call_ids"], ["service_areas"])
            self.assertEqual(result.aggregate_status, "succeeded")
            self.assertEqual(result.aggregate.total_steps, 2)
            self.assertEqual(result.aggregate.executed_successfully_steps, 2)
            self.assertEqual(result.aggregate.completed_valid_steps, 2)
            self.assertEqual(result.aggregate.failed_steps, 0)
            self.assertEqual(result.aggregate.blocked_steps, 0)

        asyncio.run(run_test())

    def test_skips_duplicate_tool_and_arguments_within_one_plan(self) -> None:
        async def run_test() -> None:
            executor = FakeWorkflowExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            common = {
                "tool_key": "amap.maps.weather",
                "provider": "amap",
                "category": "weather",
                "display_name": "高德天气",
                "confidence": 0.9,
                "reason": "weather",
                "arguments": {"city": "深圳"},
            }
            plan = ToolPlan(
                plan_id="plan-duplicate",
                router="llm_tool_planner_v1",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(call_id="weather-1", **common),
                    PlannedToolCall(call_id="weather-2", **common),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual([call.call_id for call in executor.calls], ["weather-1"])
            skipped = [event for event in result.events if event.type == "tool_workflow_step_skipped"]
            self.assertEqual(skipped[0].payload["reason"], "duplicate_tool_call")

        asyncio.run(run_test())

    def test_duplicate_call_id_is_not_silently_overwritten(self) -> None:
        async def run_test() -> None:
            executor = FakeWorkflowExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-duplicate-id",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="same",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="深圳天气",
                        confidence=1.0,
                        reason="first",
                        arguments={"city": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="same",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="广州天气",
                        confidence=1.0,
                        reason="second",
                        arguments={"city": "广州"},
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="天气")

            self.assertEqual([call.arguments["city"] for call in executor.calls], ["深圳"])
            skipped = [event for event in result.events if event.type == "tool_workflow_step_skipped"]
            self.assertEqual(skipped[0].payload["reason"], "duplicate_call_id")

        asyncio.run(run_test())

    def test_executor_exception_is_isolated_and_sanitized(self) -> None:
        async def run_test() -> None:
            executor = RaisingExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-isolation",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id=call_id,
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name=display_name,
                        confidence=1.0,
                        reason="parallel",
                        arguments={"city": city},
                    )
                    for call_id, display_name, city in [
                        ("broken", "故障天气", "深圳"),
                        ("healthy", "正常天气", "广州"),
                    ]
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="天气")

            self.assertEqual(len(result.sources), 1)
            errors = [event for event in result.events if event.type == "tool_call_error"]
            self.assertEqual(len(errors), 1)
            self.assertNotIn("secret", errors[0].payload["error"])
            self.assertIn("正常天气", result.sources[0].title)
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["broken"].execution_status, "failed")
            self.assertEqual(outcomes["healthy"].execution_status, "succeeded")
            self.assertEqual(result.aggregate_status, "partial")
            # 阶段 3.1：部分成功不能只留下一个字符串状态。外层 Chat 还需要
            # 知道有多少可靠结果可用、哪些分支失败，才能在后续决定部分回答
            # 还是重新规划。
            self.assertEqual(result.aggregate.total_steps, 2)
            self.assertEqual(result.aggregate.completed_valid_steps, 1)
            self.assertEqual(result.aggregate.failed_steps, 1)
            self.assertEqual(result.aggregate.blocked_steps, 0)
            self.assertEqual(result.aggregate.independent_failed_steps, 1)
            self.assertEqual(result.aggregate.dependency_blocked_steps, 0)
            self.assertTrue(result.aggregate.to_trace_payload()["has_independent_soft_failure"])
            self.assertTrue(result.aggregate.to_trace_payload()["has_reliable_completed_result"])
            workflow_end = [event for event in result.events if event.type == "tool_workflow_end"][-1]
            self.assertEqual(workflow_end.payload["aggregate"], result.aggregate.to_trace_payload())

        asyncio.run(run_test())

    def test_fallback_is_deduplicated_and_counted_in_hard_budget(self) -> None:
        async def run_test() -> None:
            executor = FailingFirstExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog(), max_tool_calls=2)
            plan = ToolPlan(
                plan_id="plan-fallback-budget",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                fallback_tool_key="web.tavily.search",
                calls=[
                    PlannedToolCall(
                        call_id="first",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="高德天气",
                        confidence=1.0,
                        reason="primary",
                        arguments={"city": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="planned-web",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Tavily 搜索",
                        confidence=1.0,
                        reason="already planned",
                        arguments={"query": "深圳天气"},
                    ),
                ],
            )

            await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual(len(executor.calls), 2)
            self.assertEqual([call.tool_key for call in executor.calls].count("web.tavily.search"), 1)

        asyncio.run(run_test())

    def test_web_search_never_falls_back_to_itself(self) -> None:
        async def run_test() -> None:
            executor = FailingFirstExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog(), max_tool_calls=5)
            plan = ToolPlan(
                plan_id="plan-no-self-fallback",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                fallback_tool_key="web.tavily.search",
                calls=[
                    PlannedToolCall(
                        call_id="first",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Tavily 搜索",
                        confidence=1.0,
                        reason="primary",
                        arguments={"query": "深圳天气"},
                    )
                ],
            )

            await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual(len(executor.calls), 1)

        asyncio.run(run_test())

    def test_fallback_executor_exception_is_isolated_and_sanitized(self) -> None:
        async def run_test() -> None:
            executor = RaisingFallbackExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog(), max_tool_calls=2)
            plan = ToolPlan(
                plan_id="plan-fallback-exception",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                fallback_tool_key="web.tavily.search",
                calls=[
                    PlannedToolCall(
                        call_id="weather",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="高德天气",
                        confidence=1.0,
                        reason="primary",
                        arguments={"city": "深圳"},
                    )
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气")

            errors = [event for event in result.events if event.type == "tool_call_error"]
            self.assertEqual(len(errors), 1)
            self.assertNotIn("secret", errors[0].payload["error"])
            self.assertEqual(result.sources, [])

        asyncio.run(run_test())

    def test_high_risk_fallback_is_not_automatically_executed(self) -> None:
        async def run_test() -> None:
            catalog = ToolCatalog()
            fallback = catalog.get("web.tavily.search")
            fallback.risk_level = "high"
            fallback.read_only = False
            executor = FailingFirstExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=catalog, max_tool_calls=2)
            plan = ToolPlan(
                plan_id="plan-high-risk-fallback",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                fallback_tool_key="web.tavily.search",
                calls=[
                    PlannedToolCall(
                        call_id="first",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="Weather",
                        confidence=1.0,
                        reason="weather",
                    )
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual([call.call_id for call in executor.calls], ["first"])
            decision = [event for event in result.events if event.type == "tool_result_quality_decision"]
            self.assertEqual(decision[0].payload["fallback_available"], False)
            self.assertEqual(decision[0].payload["action"], "replan")

        asyncio.run(run_test())

    def test_web_fallback_does_not_satisfy_structured_dependency_contract(self) -> None:
        async def run_test() -> None:
            executor = FailingFirstExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog(), max_tool_calls=3)
            plan = ToolPlan(
                plan_id="plan-fallback-contract",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                fallback_tool_key="web.tavily.search",
                calls=[
                    PlannedToolCall(
                        call_id="first",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="高德天气",
                        confidence=1.0,
                        reason="primary",
                        arguments={"city": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="downstream",
                        tool_key="amap.maps.text_search",
                        provider="amap",
                        category="map_poi",
                        display_name="依赖天气的下游",
                        confidence=1.0,
                        reason="depends on structured result",
                        arguments={"keywords": "公园"},
                        depends_on=["first"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气和公园")

            self.assertEqual(len(result.sources), 1)
            self.assertNotIn("downstream", [call.call_id for call in executor.calls])
            blocked = [event for event in result.events if event.type == "quality_gate_blocked"]
            self.assertEqual(blocked[-1].payload["reason"], "dependency_quality_not_usable")
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["first"].quality_status, "invalid")
            self.assertEqual(outcomes["downstream"].execution_status, "blocked")

        asyncio.run(run_test())

    def test_stops_cyclic_dependencies_without_executing_calls(self) -> None:
        async def run_test() -> None:
            executor = FakeWorkflowExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-cycle",
                router="llm_tool_planner_v1",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="a",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="A",
                        confidence=0.9,
                        reason="cycle",
                        arguments={"city": "深圳"},
                        depends_on=["b"],
                    ),
                    PlannedToolCall(
                        call_id="b",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="B",
                        confidence=0.9,
                        reason="cycle",
                        arguments={"query": "深圳天气"},
                        depends_on=["a"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual(executor.calls, [])
            skipped = [event for event in result.events if event.type == "tool_workflow_step_skipped"]
            self.assertEqual(len(skipped), 2)
            self.assertTrue(all(event.payload["reason"] == "unresolved_or_cyclic_dependencies" for event in skipped))

        asyncio.run(run_test())

    def test_failed_dependency_skips_downstream_call(self) -> None:
        async def run_test() -> None:
            executor = FailingFirstExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-failed-dependency",
                router="llm_tool_planner_v1",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="first",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="First",
                        confidence=0.9,
                        reason="fails",
                        arguments={"city": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="second",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Second",
                        confidence=0.9,
                        reason="runs after first completes",
                        arguments={"query": "深圳天气"},
                        depends_on=["first"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual([call.call_id for call in executor.calls], ["first"])
            skipped = [event for event in result.events if event.type == "tool_workflow_step_skipped"]
            self.assertEqual(skipped[0].payload["reason"], "dependency_not_succeeded")
            self.assertEqual(skipped[0].payload["failed_dependencies"], ["first"])
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["first"].execution_status, "failed")
            self.assertEqual(outcomes["second"].execution_status, "blocked")
            self.assertEqual(outcomes["second"].quality_status, "not_applicable")
            self.assertEqual(result.aggregate_status, "failed")
            self.assertEqual(result.aggregate.total_steps, 2)
            self.assertEqual(result.aggregate.failed_steps, 1)
            self.assertEqual(result.aggregate.blocked_steps, 1)
            self.assertEqual(result.aggregate.independent_failed_steps, 1)
            self.assertEqual(result.aggregate.dependency_blocked_steps, 1)
            self.assertTrue(result.aggregate.to_trace_payload()["has_strict_dependency_block"])
            self.assertFalse(result.aggregate.to_trace_payload()["has_reliable_completed_result"])
            feedback = {item.call_id: item.to_planner_observation(round_index=1) for item in result.feedback}
            self.assertEqual(feedback["first"]["failure_scope"], "independent")
            self.assertEqual(feedback["second"]["failure_scope"], "dependency_blocked")
            self.assertIn("严格依赖下游", feedback["second"]["display_text"])

        asyncio.run(run_test())

    def test_invalid_quality_blocks_downstream_dependency(self) -> None:
        async def run_test() -> None:
            executor = QualityGateExecutor("invalid")
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-invalid-quality",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="first",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="First",
                        confidence=1.0,
                        reason="invalid result",
                        arguments={"city": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="second",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Second",
                        confidence=1.0,
                        reason="requires first",
                        arguments={"query": "深圳天气"},
                        depends_on=["first"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual([call.call_id for call in executor.calls], ["first"])
            blocked = [event for event in result.events if event.type == "quality_gate_blocked"]
            self.assertTrue(blocked)
            self.assertEqual(blocked[-1].payload["dependency_quality"]["first"], "invalid")
            decisions = [event for event in result.events if event.type == "tool_result_quality_decision"]
            self.assertEqual(decisions[0].payload["action"], "replan")
            self.assertEqual(result.sources, [])
            suppressed = [event for event in result.events if event.type == "quality_evidence_suppressed"]
            self.assertEqual(suppressed[-1].payload["exposed_to_prompt"], False)
            self.assertEqual(
                [(feedback.call_id, feedback.outcome, feedback.next_action) for feedback in result.feedback],
                [
                    ("first", "failed", "replan"),
                    ("second", "blocked", "replan"),
                ],
            )
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["first"].execution_status, "failed")
            self.assertEqual(outcomes["first"].quality_status, "invalid")
            self.assertEqual(outcomes["second"].execution_status, "blocked")
            self.assertEqual(outcomes["second"].depends_on, ("first",))
            self.assertEqual(result.aggregate_status, "failed")

        asyncio.run(run_test())

    def test_uncertain_quality_does_not_unlock_downstream_dependency(self) -> None:
        async def run_test() -> None:
            executor = QualityGateExecutor("uncertain")
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-uncertain-quality",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="first",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="First",
                        confidence=1.0,
                        reason="uncertain result",
                        arguments={"city": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="second",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Second",
                        confidence=1.0,
                        reason="requires first",
                        arguments={"query": "深圳天气"},
                        depends_on=["first"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual([call.call_id for call in executor.calls], ["first"])
            blocked = [event for event in result.events if event.type == "quality_gate_blocked"]
            self.assertTrue(blocked)
            self.assertEqual(blocked[-1].payload["dependency_quality"]["first"], "uncertain")
            decisions = [event for event in result.events if event.type == "tool_result_quality_decision"]
            self.assertEqual(decisions[0].payload["action"], "replan")
            self.assertEqual(result.sources, [])

        asyncio.run(run_test())

    def test_unknown_quality_status_is_suppressed_and_blocks_downstream(self) -> None:
        async def run_test() -> None:
            executor = QualityGateExecutor("unexpected")
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-unknown-quality",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="first",
                        tool_key="amap.maps.weather",
                        provider="amap",
                        category="weather",
                        display_name="First",
                        confidence=1.0,
                        reason="unexpected result status",
                        arguments={"city": "深圳"},
                    ),
                    PlannedToolCall(
                        call_id="second",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Second",
                        confidence=1.0,
                        reason="requires first",
                        arguments={"query": "深圳天气"},
                        depends_on=["first"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="深圳天气")

            self.assertEqual([call.call_id for call in executor.calls], ["first"])
            self.assertEqual(result.sources, [])
            blocked = [event for event in result.events if event.type == "quality_gate_blocked"]
            self.assertEqual(blocked[-1].payload["dependency_quality"]["first"], "invalid")
            suppressed = [event for event in result.events if event.type == "quality_evidence_suppressed"]
            self.assertEqual(suppressed[-1].payload["reason"], "quality_gate")

        asyncio.run(run_test())

    def test_non_success_sources_are_not_exposed_to_prompt(self) -> None:
        async def run_test() -> None:
            executor = NonSuccessSourceExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-failed-evidence",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="failed",
                        tool_key="web.tavily.search",
                        provider="tavily",
                        category="web_search",
                        display_name="Search",
                        confidence=1.0,
                        reason="failed evidence",
                        arguments={"query": "test"},
                    )
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="test")

            self.assertEqual(result.sources, [])
            suppressed = [event for event in result.events if event.type == "tool_evidence_suppressed"]
            self.assertEqual(len(suppressed), 1)
            self.assertEqual(suppressed[0].payload["reason"], "non_success_result")

        asyncio.run(run_test())

    def test_confirmation_diff_is_explicitly_exposed_as_evidence(self) -> None:
        async def run_test() -> None:
            executor = ConfirmationEvidenceExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-confirmation-evidence",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="edit",
                        tool_key="workspace.files.edit",
                        provider="workspace",
                        category="workspace_file_edit",
                        display_name="Edit",
                        confidence=1.0,
                        reason="edit",
                        arguments={"file_id": "file-1"},
                    )
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="edit")

            self.assertEqual(len(result.sources), 1)
            self.assertEqual(result.sources[0].title, "pending diff")
            self.assertEqual(
                [event for event in result.events if event.type == "tool_evidence_suppressed"],
                [],
            )
            decision = [event for event in result.events if event.type == "tool_result_quality_decision"]
            self.assertEqual(decision[0].payload["status"], "uncertain")
            self.assertEqual(decision[0].payload["action"], "clarify")
            self.assertEqual(result.aggregate_status, "waiting_approval")
            self.assertEqual(result.aggregate.completed_valid_steps, 0)
            self.assertEqual(result.aggregate.waiting_approval_steps, 1)
            self.assertEqual(result.aggregate.blocked_steps, 0)
            self.assertTrue(result.aggregate.to_trace_payload()["has_pending_user_confirmation"])
            self.assertFalse(result.aggregate.to_trace_payload()["has_reliable_completed_result"])
            self.assertEqual(len(result.step_outcomes), 1)
            outcome = result.step_outcomes[0]
            self.assertEqual(outcome.execution_status, "waiting_approval")
            self.assertEqual(outcome.quality_status, "uncertain")
            self.assertTrue(outcome.prompt_eligible)
            self.assertEqual(result.feedback[0].error_category, "approval_required")

        asyncio.run(run_test())

    def test_approval_draft_is_visible_but_cannot_unlock_a_dependent_step(self) -> None:
        async def run_test() -> None:
            executor = ApprovalDraftExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=ToolCatalog())
            plan = ToolPlan(
                plan_id="plan-approval-draft-boundary",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="preview",
                        tool_key="workspace.files.propose_edit",
                        provider="workspace",
                        category="workspace_file",
                        display_name="编辑预览",
                        confidence=1.0,
                        reason="先给用户审查 Diff",
                        arguments={"file_id": "file-1", "old_string": "旧内容", "new_string": "新内容"},
                    ),
                    PlannedToolCall(
                        call_id="read-after-preview",
                        tool_key="workspace.files.read",
                        provider="workspace",
                        category="workspace_file",
                        display_name="读取修改后文件",
                        confidence=1.0,
                        reason="依赖已写入版本",
                        arguments={"file_id": "file-1"},
                        depends_on=["preview"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="预览并修改文件")

            self.assertEqual([call.call_id for call in executor.calls], ["preview"])
            self.assertEqual(len(result.sources), 1)
            self.assertEqual(result.aggregate_status, "waiting_approval")
            self.assertEqual(result.aggregate.total_steps, 2)
            self.assertEqual(result.aggregate.completed_valid_steps, 0)
            self.assertEqual(result.aggregate.waiting_approval_steps, 1)
            self.assertEqual(result.aggregate.blocked_steps, 1)
            self.assertTrue(result.aggregate.to_trace_payload()["has_pending_user_confirmation"])
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["preview"].execution_status, "waiting_approval")
            self.assertEqual(outcomes["preview"].quality_status, "valid")
            self.assertTrue(outcomes["preview"].prompt_eligible)
            self.assertFalse(outcomes["preview"].unlocks_strict_dependents)
            self.assertEqual(outcomes["preview"].error_category, "approval_draft_ready")
            self.assertEqual(outcomes["read-after-preview"].execution_status, "blocked")
            self.assertEqual(outcomes["read-after-preview"].error_category, "dependency_not_succeeded")
            self.assertEqual(result.feedback[0].next_action, "clarify")

        asyncio.run(run_test())

    def test_empty_answer_cannot_supply_a_structured_result_binding(self) -> None:
        async def run_test() -> None:
            catalog = ToolCatalog()
            catalog._definitions = {
                "test.empty-search": ToolDefinition(
                    tool_key="test.empty-search",
                    provider="workspace",
                    category="workspace_file",
                    display_name="空文件搜索",
                    description="returns a legitimate no-match answer",
                    adapter={"auth_type": "none"},
                ),
                "test.consume": ToolDefinition(
                    tool_key="test.consume",
                    provider="test",
                    category="lookup",
                    display_name="消费文件 ID",
                    description="requires a bound file id",
                    input_schema={
                        "type": "object",
                        "properties": {"file_id": {"type": "string", "minLength": 1}},
                        "required": ["file_id"],
                        "additionalProperties": False,
                    },
                    adapter={"auth_type": "none"},
                ),
            }
            executor = EmptyAnswerBindingExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=catalog)
            plan = ToolPlan(
                plan_id="plan-empty-answer-binding",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id="search",
                        tool_key="test.empty-search",
                        provider="workspace",
                        category="workspace_file",
                        display_name="空文件搜索",
                        confidence=1.0,
                        reason="没有匹配文件也是正常业务结果",
                    ),
                    PlannedToolCall(
                        call_id="consume",
                        tool_key="test.consume",
                        provider="test",
                        category="lookup",
                        display_name="消费文件 ID",
                        confidence=1.0,
                        reason="需要上游文件 ID",
                        depends_on=["search"],
                        result_bindings=[
                            ToolResultBinding(
                                source_call_id="search",
                                source_path="/sources/0/metadata/raw/file_id",
                                target_argument="file_id",
                            )
                        ],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="搜索一个不存在的文件")

            self.assertEqual([call.call_id for call in executor.calls], ["search"])
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["search"].execution_status, "succeeded")
            self.assertEqual(outcomes["search"].quality_status, "valid")
            self.assertEqual(outcomes["consume"].execution_status, "blocked")
            self.assertEqual(outcomes["consume"].error_category, "result_binding_invalid")

        asyncio.run(run_test())

    def test_same_category_fallback_must_satisfy_parent_quality_contract(self) -> None:
        async def run_test() -> None:
            catalog = ToolCatalog()
            catalog._definitions = {
                "test.primary": ToolDefinition(
                    tool_key="test.primary",
                    provider="test",
                    category="lookup",
                    display_name="Primary",
                    description="primary",
                    quality_contract={
                        "required_paths": ["/sources/0/metadata/raw/value"],
                    },
                    adapter={"auth_type": "none"},
                ),
                "test.fallback": ToolDefinition(
                    tool_key="test.fallback",
                    provider="test",
                    category="lookup",
                    display_name="Fallback",
                    description="fallback",
                    adapter={"auth_type": "none"},
                ),
                "test.downstream": ToolDefinition(
                    tool_key="test.downstream",
                    provider="test",
                    category="lookup",
                    display_name="Downstream",
                    description="downstream",
                    adapter={"auth_type": "none"},
                ),
            }
            executor = SameCategoryFallbackContractExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=catalog, max_tool_calls=3)
            plan = ToolPlan(
                plan_id="plan-fallback-quality-contract",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                fallback_tool_key="test.fallback",
                calls=[
                    PlannedToolCall(
                        call_id="primary",
                        tool_key="test.primary",
                        provider="test",
                        category="lookup",
                        display_name="Primary",
                        confidence=1.0,
                        reason="primary",
                    ),
                    PlannedToolCall(
                        call_id="downstream",
                        tool_key="test.downstream",
                        provider="test",
                        category="lookup",
                        display_name="Downstream",
                        confidence=1.0,
                        reason="requires structured primary result",
                        depends_on=["primary"],
                    ),
                ],
            )

            result = await run_tool_plan(workflow, plan=plan, query="lookup")

            self.assertEqual(executor.calls[0].call_id, "primary")
            self.assertEqual(executor.calls[1].tool_key, "test.fallback")
            self.assertEqual(len(executor.calls), 2)
            blocked = [
                event
                for event in result.events
                if event.type == "quality_gate_blocked"
                and event.payload.get("stage") == "fallback_dependency_contract"
            ]
            self.assertEqual(len(blocked), 1)
            fallback_decisions = [
                event
                for event in result.events
                if event.type == "tool_result_quality_decision"
                and event.payload.get("stage") == "fallback"
            ]
            self.assertEqual(fallback_decisions[0].payload["status"], "valid")
            self.assertEqual(fallback_decisions[0].payload["action"], "continue")

        asyncio.run(run_test())

    def test_workflow_action_maps_partial_failure_to_finalize_partial(self) -> None:
        action = decide_workflow_action(
            aggregate=ToolWorkflowAggregate(
                status="partial",
                total_steps=2,
                completed_valid_steps=1,
                failed_steps=1,
            ),
            has_sources=True,
            planner_need_more_rounds=False,
            quality_replan_required=False,
        )

        self.assertEqual(action.action, "finalize_partial")
        self.assertEqual(action.reason, "partial_result_available")
        self.assertIn("部分工具", action.notice)

    def test_workflow_action_replans_when_quality_check_fails(self) -> None:
        action = decide_workflow_action(
            aggregate=ToolWorkflowAggregate(status="failed", total_steps=1, failed_steps=1),
            has_sources=False,
            has_error=True,
            planner_need_more_rounds=False,
            quality_replan_required=True,
        )

        self.assertEqual(action.action, "replan")
        self.assertEqual(action.reason, "tool_result_quality")

    def test_successful_workflow_follows_planner_request(self) -> None:
        for followup, expected in ((False, "stop"), (True, "replan")):
            with self.subTest(followup=followup):
                action = decide_workflow_action(
                    aggregate=ToolWorkflowAggregate(status="succeeded", total_steps=1, completed_valid_steps=1),
                    has_sources=True,
                    planner_need_more_rounds=followup,
                    quality_replan_required=False,
                )
                self.assertEqual(action.action, expected)

    def test_workflow_action_requires_user_clarification_for_blocked_or_approval(self) -> None:
        blocked = decide_workflow_action(
            aggregate=ToolWorkflowAggregate(
                status="blocked",
                total_steps=1,
                blocked_steps=1,
                dependency_blocked_steps=1,
            ),
            has_sources=False,
            planner_need_more_rounds=True,
            quality_replan_required=False,
        )
        approval = decide_workflow_action(
            aggregate=ToolWorkflowAggregate(
                status="waiting_approval",
                total_steps=1,
                waiting_approval_steps=1,
            ),
            has_sources=False,
            planner_need_more_rounds=False,
            quality_replan_required=False,
        )

        self.assertEqual(blocked.action, "clarify")
        self.assertEqual(blocked.reason, "dependency_blocked")
        self.assertEqual(approval.action, "clarify")
        self.assertEqual(approval.reason, "waiting_approval")

    def test_policy_limit_caps_executor_parallelism_and_plan_calls(self) -> None:
        async def run_test() -> None:
            catalog = ToolCatalog()
            catalog._definitions = {
                key: ToolDefinition(
                    tool_key=key,
                    provider="test",
                    category="lookup",
                    display_name=key,
                    description="test",
                    adapter={"auth_type": "none"},
                )
                for key in ("test.one", "test.two", "test.three")
            }
            executor = ConcurrencyProbeExecutor()
            workflow = ToolWorkflowService(executor=executor, registry=catalog, max_tool_calls=5)
            plan = ToolPlan(
                plan_id="policy-limits",
                router="test",
                external_context_allowed=True,
                should_use_tools=True,
                calls=[
                    PlannedToolCall(
                        call_id=key,
                        tool_key=key,
                        provider="test",
                        category="lookup",
                        display_name=key,
                        confidence=1.0,
                        reason="parallel probe",
                    )
                    for key in ("test.one", "test.two", "test.three")
                ],
            )

            result = await run_tool_plan(workflow,
                plan=plan,
                query="probe",
                max_tool_calls=2,
                max_parallel_calls=1,
            )

            self.assertEqual([call.call_id for call in executor.calls], ["test.one", "test.two"])
            self.assertEqual(executor.max_active_calls, 1)
            outcomes = {outcome.call_id: outcome for outcome in result.step_outcomes}
            self.assertEqual(outcomes["test.three"].error_category, "tool_call_budget_exceeded")
            self.assertEqual(result.aggregate.attempted_steps, 2)
            batches = [event for event in result.events if event.type == "tool_workflow_batch"]
            self.assertTrue(all(event.payload["max_parallel_calls"] == 1 for event in batches))

        asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()
