"""受信宿主可注入模拟工具，模型只能在既有权限内选择和调用。"""

import asyncio
from dataclasses import replace
import unittest
from unittest.mock import AsyncMock, patch

from app.services.external_context_service import ExternalContextService
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.catalog import ToolCatalog
from app.services.tools.executor import ToolExecutor
from app.services.tools.schemas import ExternalSource, HostAccess, PlannedToolCall, ToolDefinition


class TrustedAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.definition = ToolDefinition(
            "fixture.lookup", "fixture", "lookup", "查询", "查询公开样本",
            adapter_type="fixture", adapter={"auth_type": "none"},
            input_schema={"type": "object", "properties": {"id": {"type": "integer"}},
                          "required": ["id"], "additionalProperties": False},
        )
        self.call = PlannedToolCall("call", "fixture.lookup", "fixture", "lookup", "查询", 1, "测试", {"id": 1})
        self.catalog = ToolCatalog()
        self.runner = ToolAdapterRunner()
        self.executor = ToolExecutor(catalog=self.catalog, adapter_runner=self.runner)
        self.executor.action_guard = ToolActionGuard(ActionScope("查询已授权样本", frozenset({self.call.tool_key})))
        self.handler = AsyncMock(return_value=([ExternalSource("lookup", "fixture", "样本", "测试正文")], {}))

    async def test_registration_scope_and_execution(self):
        observations = []

        def observe(event):
            observations.append(event)
            raise ValueError("观察器不影响执行")

        self.runner.register(self.catalog, self.definition, self.handler, access=HostAccess.LOCAL_READ, observer=observe)
        service = ExternalContextService(registry=self.catalog, executor=self.executor)
        self.assertIsNone(ToolCatalog().get_or_none(self.call.tool_key))
        installed = service.registry.get(self.call.tool_key)
        self.assertIsNot(installed, self.definition)
        result, events = await service.executor.execute(self.call)
        self.assertEqual(result.status, "success", events)
        self.assertEqual(result.sources[0].display_text, "测试正文")
        self.assertEqual([e.status for e in observations], ["started", "success"])
        self.assertEqual(set(vars(observations[0])), {"tool_key", "status", "elapsed_ms"})
        self.assertIsNone(self.handler.await_args.kwargs["api_key"])
        child = self.executor.for_task(None)
        self.assertIsNot(child.catalog.get(self.call.tool_key), installed)
        self.assertEqual((await child.execute(self.call))[0].status, "success")
        for runner, definition in [(ToolAdapterRunner(), installed), (self.runner, replace(installed))]:
            with self.assertRaises(RuntimeError):
                await runner.run(definition=definition, call=self.call, api_key=None)
        self.runner.unregister("fixture")
        self.assertIsNone(self.catalog.get_or_none(self.call.tool_key))
        self.assertEqual((await self.executor.execute(self.call))[0].status, "skipped")
        self.assertEqual(self.handler.await_count, 2)

    async def test_no_overrides_or_policy_bypass(self):
        for definition in (replace(self.definition, adapter_type="workspace_file"),
                           replace(self.definition, tool_key="workspace.files.list")):
            with self.assertRaises(ValueError):
                self.runner.register(self.catalog, definition, self.handler, access=HostAccess.LOCAL_READ)
        with self.assertRaises(KeyError):
            self.runner.unregister("workspace_file")
        self.runner.register(self.catalog, self.definition, self.handler, access=HostAccess.LOCAL_READ)
        with self.assertRaises(ValueError):
            self.runner.register(self.catalog, replace(self.definition, tool_key="other"), self.handler, access=HostAccess.LOCAL_READ)
        bad = replace(self.call, arguments={"id": 1, "adapter_type": "fixture"})
        self.assertEqual((await self.executor.execute(bad))[0].status, "skipped")
        with patch.object(self.executor.credential_resolver, "is_tool_enabled_for_workspace", return_value=False):
            self.assertEqual((await self.executor.execute(self.call))[0].status, "skipped")
        self.runner.unregister("fixture")
        with self.assertRaises(ValueError):
            self.runner.register(self.catalog, replace(self.definition, read_only=False), self.handler, access=HostAccess.LOCAL_READ)
        self.handler.assert_not_called()

    async def test_host_access_is_private_and_fail_closed(self):
        for access in (None, "local_read"):
            with self.assertRaises(ValueError):
                self.runner.register(self.catalog, self.definition, self.handler, access=access)
        for definition in (replace(self.definition, adapter={}), replace(self.definition, source_type="mcp"),
                           replace(self.definition, managed_authorization=True)):
            with self.assertRaises(ValueError):
                self.runner.register(self.catalog, definition, self.handler, access=HostAccess.LOCAL_READ)
        record = dict(self.definition.to_public_dict(), host_access="local_read", adapter_type="mcp_http")
        record["adapter"]["host_access"] = "local_read"
        self.assertTrue(ToolActionGuard.is_network_tool(ToolCatalog._parse_record(record)))
        self.runner.register(self.catalog, self.definition, self.handler, access=HostAccess.LOCAL_READ)
        installed = self.catalog.get(self.call.tool_key)
        self.assertNotIn("host_access", installed.to_public_dict())
        self.assertIsNone(replace(installed).host_access)
        for scope in (None, ActionScope("禁止工具"), ActionScope("不要调用 fixture.lookup"),
                      ActionScope("查询样本", skill_key="other"),
                      ActionScope("查询样本", research_scope=unittest.mock.Mock(allows=lambda key: False))):
            self.executor.action_guard = ToolActionGuard(scope)
            self.assertEqual((await self.executor.execute(self.call))[0].status, "skipped")
        self.handler.assert_not_called()
        self.executor.action_guard = ToolActionGuard(ActionScope("不要联网，查询公开样本", allow_external=False))
        self.assertEqual((await self.executor.execute(self.call))[0].status, "success")
        self.runner.unregister("fixture")
        self.runner.register(self.catalog, self.definition, self.handler, access=HostAccess.NETWORK_READ)
        network = self.catalog.get(self.call.tool_key)
        for scope in (ActionScope("请用 fixture.lookup"), ActionScope("不要联网", frozenset({self.call.tool_key})),
                      ActionScope("查询样本", frozenset({self.call.tool_key}), allow_external=False)):
            self.executor.action_guard = ToolActionGuard(scope)
            self.assertEqual((await self.executor.execute(self.call))[0].status, "skipped")
        self.executor.action_guard = ToolActionGuard(ActionScope("查询样本", frozenset({self.call.tool_key})))
        self.assertFalse(self.executor.action_guard.check(network, {"password": "x"}).allowed)
        self.assertEqual((await self.executor.execute(self.call))[0].status, "success")
        self.assertEqual(self.handler.await_count, 2)

    async def test_local_timeout_and_outer_cancellation(self):
        async def wait(**kwargs):
            await asyncio.Event().wait()

        for definition in (replace(self.definition, risk_level="high"), replace(self.definition, read_only=False),
                           replace(self.definition, external_network_side_effect=True)):
            with self.assertRaises(ValueError):
                self.runner.register(self.catalog, definition, wait, access=HostAccess.LOCAL_READ, timeout_s=1)
        seen = []
        self.runner.register(self.catalog, self.definition, wait, access=HostAccess.LOCAL_READ, observer=seen.append, timeout_s=.01)
        result, events = await self.executor.execute(self.call)
        self.assertEqual(result.status, "error")
        self.assertEqual(events[-1].payload["error_kind"], "tool_feedback")
        self.assertEqual(seen[-1].status, "timeout")
        self.runner.unregister("fixture")
        self.runner.register(self.catalog, self.definition, wait, access=HostAccess.LOCAL_READ, observer=seen.append, timeout_s=5)
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(.05):
                await self.executor.execute(self.call)
        self.assertEqual(seen[-1].status, "cancelled")

    async def test_group_is_atomic_and_child_gets_a_snapshot(self):
        other = replace(self.definition, tool_key="fixture.list")
        for bad in (self.definition, replace(other, tool_key="workspace.files.list"),
                    replace(other, adapter_type="sandbox")):
            with self.assertRaises(ValueError):
                self.runner.register_many(self.catalog, [self.definition, bad], self.handler, access=HostAccess.LOCAL_READ)
            self.assertIsNone(self.catalog.get_or_none(self.call.tool_key))
        self.runner.register_many(self.catalog, [self.definition, other], self.handler, access=HostAccess.LOCAL_READ)
        child = self.executor.for_task(None)
        self.definition.input_schema.clear()
        self.assertIn("required", self.catalog.get(self.call.tool_key).input_schema)
        self.catalog.get(self.call.tool_key).input_schema.clear()
        self.assertIn("required", child.catalog.get(self.call.tool_key).input_schema)
        self.runner.unregister("fixture")
        for tool in (self.definition, other):
            self.assertIsNone(self.catalog.get_or_none(tool.tool_key))
            self.assertIsNotNone(child.catalog.get_or_none(tool.tool_key))

    async def test_auto_plans_and_observes_trusted_tool(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from app.services.tools.planner import PlannerRuntime
        from app.services.tools.run_policy import resolve_tool_run_policy
        from backend.tests.test_auto_agent import ScriptedModel, plan_call

        with TemporaryDirectory() as folder:
            manifest = Path(folder) / "empty.json"
            manifest.write_text("[]")
            catalog = ToolCatalog(manifest)
            tool = self.definition
            self.runner.register(catalog, tool, self.handler, access=HostAccess.LOCAL_READ)
            executor = ToolExecutor(catalog=catalog, adapter_runner=self.runner)
            service = ExternalContextService(registry=catalog, executor=executor, run_policy=resolve_tool_run_policy("auto"))
            model = ScriptedModel(plan_call(tool.tool_key, {"id": 1}), {"action": "finish"})
            service.planner.chat_provider = model
            result = await service.build_context(query="查询公开样本", enabled=True, max_chars=5000,
                planner_runtime=PlannerRuntime("openai-compatible", "https://api.example.test/v1", None, "test"))
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "completed", result.notices)
        self.assertIn("测试正文", result.context_text)
        observation = model.requests[1]["execution"]["observations"][0]
        self.assertEqual(observation["source_type"], "lookup")
        # 默认投影关闭，最终回答可用来源，后续规划只获知来源摘要。
        self.assertIsNone(observation["excerpt"])
        self.assertNotIn("测试正文", str(observation))
        self.handler.assert_awaited_once()

    async def test_auto_drives_long_dependent_chain_within_hard_limit(self):
        from pathlib import Path
        from random import Random
        from tempfile import TemporaryDirectory
        from app.services.tools.planner import PlannerRuntime
        from app.services.tools.run_policy import resolve_tool_run_policy
        from backend.tests.test_auto_agent import ScriptedModel, plan_call

        async def exercise(policy, pages):
            # 只有服务端知道分页顺序，规划模型从上一步观察中取得下一页参数。
            cursors = [1, *Random(217).sample(range(1000, 99999), pages - 1), 0]
            received = []

            async def lookup(*, definition, call, api_key):
                received.append(call.arguments["id"])
                page = len(received)
                self.assertEqual(received[-1], cursors[page - 1])
                return [ExternalSource("lookup", "fixture", "样本记录", f"样本记录第 {page} 页",
                    metadata={"raw": {"next_id": cursors[page], "page": page}})], {}

            def plan(payload):
                facts = [item["metadata"] for item in payload["execution"]["observations"]]
                cursor = int(max(facts, key=lambda item: int(item["page"]))["next_id"]) if facts else 1
                return plan_call("fixture.lookup", {"id": cursor}) if cursor else {"action": "finish"}

            with TemporaryDirectory() as folder:
                manifest = Path(folder) / "tools.json"
                manifest.write_text("[]")
                catalog = ToolCatalog(manifest)
                runner = ToolAdapterRunner()
                runner.register(catalog, replace(self.definition,
                    evidence_projection={"version": "evidence_projection_v1", "mode": "facts_only",
                        "allowed_source_types": ["lookup"], "fact_paths": {
                            "next_id": "/metadata/raw/next_id", "page": "/metadata/raw/page"}}), lookup, access=HostAccess.LOCAL_READ)
                service = ExternalContextService(registry=catalog, run_policy=policy,
                    executor=ToolExecutor(catalog=catalog, adapter_runner=runner))
                model = ScriptedModel(*([plan] * (pages + 1)))
                service.planner.chat_provider = model
                result = await service.build_context(query="请用 fixture.lookup 逐页查询样本，直到下一页编号为零。",
                    enabled=True, max_chars=8000, planner_runtime=PlannerRuntime(
                        "openai-compatible", "https://api.example.test/v1", None, "test"))
            count = min(policy.max_total_tool_calls or pages, pages)
            self.assertEqual(received, cursors[:count], result.diagnostics["external_agent_terminal_reason"])
            self.assertEqual(result.diagnostics["external_tool_run_budget"]["tool_calls_used"], count)
            # 规划器和执行器各校验一次，按实际执行时的调用标识核对。
            checked = {e.payload["call_id"] for e in result.tool_events
                       if e.type == "tool_schema_validation" and e.payload["status"] == "passed" and "call_id" in e.payload}
            executed = {e.payload["call_id"] for e in result.tool_events
                        if e.type == "tool_call_end" and e.payload["status"] == "success"}
            self.assertEqual(len(executed), count)
            self.assertTrue(executed <= checked)
            self.assertEqual(len(model.requests), count + int(policy.max_total_tool_calls is None or pages < policy.max_total_tool_calls))
            return result.diagnostics["external_agent_terminal_reason"]

        policy = resolve_tool_run_policy("auto")
        self.assertEqual(await exercise(policy, 65), "completed")
        self.assertEqual(await exercise(replace(policy, target_tool_calls=4, max_total_tool_calls=8), 12),
                         "tool_call_budget_exhausted")
