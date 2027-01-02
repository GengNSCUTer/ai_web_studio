"""正式图入口：StateGraph控制续轮，原业务执行器仍负责预算和安全。"""

import asyncio
from copy import deepcopy
from dataclasses import replace
import unittest
from unittest.mock import patch

from app.services.agent_graph.agent_graph import build_agent_graph
from app.services.external_context_service import ExternalContextService
from app.services.tools.run_policy import resolve_tool_run_policy
from backend.tests.test_tool_deadline import DeadlineExecutor, DeadlinePlanner, make_call, make_plan, short_remaining_budget


class SequencePlanner:
    def __init__(self, plans):
        self.plans = plans
        self.observations = []
        self.calls = 0

    async def plan(self, **kwargs):
        self.observations.append(deepcopy(kwargs["observations"]))
        plan = self.plans[min(self.calls, len(self.plans)-1)]
        self.calls += 1
        return deepcopy(plan)


class SyncToolGraphTest(unittest.IsolatedAsyncioTestCase):
    def service(self, *, planner=None, executor=None, policy=None):
        executor = executor or DeadlineExecutor(slow=set())
        planner = planner or DeadlinePlanner(make_plan([make_call("one")]))
        return ExternalContextService(planner=planner,
            executor=executor,
            run_policy=policy), executor, planner

    async def run_service(self, service, query="汇总测试查询"):
        return await service.build_context(query=query, enabled=True, max_chars=4000)

    def test_graph_has_distinct_nodes_and_conditional_loop(self):
        graph = build_agent_graph().get_graph()
        self.assertTrue({"plan", "execute", "finalize"}.issubset(graph.nodes))
        edges = {(edge.source, edge.target) for edge in graph.edges}
        self.assertIn(("execute", "wave"), edges)
        self.assertIn(("wave", "wave"), edges)
        self.assertIn(("wave", "reserve"), edges)
        self.assertIn(("reserve", "plan"), edges)
        self.assertIn(("plan", "finalize"), edges)
        self.assertIn(("wave", "wait"), edges)
        self.assertIn(("__start__", "background_wave"), edges)
        self.assertIn(("background_wave", "background_execute"), edges)
        self.assertIn(("background_execute", "background_wave"), edges)
        self.assertIsNone(build_agent_graph().checkpointer)

    async def test_no_tool_skips_execution_and_finishes_once(self):
        service, executor, planner = self.service(planner=DeadlinePlanner(make_plan([])))
        result = await self.run_service(service)
        self.assertEqual(executor.started, [])
        nodes = [e.payload["node"] for e in result.tool_events if e.type == "tool_graph_node"]
        self.assertEqual(nodes, ["plan", "finalize"])
        self.assertEqual(result.diagnostics["external_orchestrator"], "langgraph")
        self.assertEqual(result.details["tool_task_completion"]["status"], "not_assessed")

    async def test_declared_read_with_empty_plan_is_blocked_and_traced(self):
        service, executor, _ = self.service(planner=DeadlinePlanner(make_plan([])))
        result = await self.run_service(service, query="读取文件内容")
        verdict = result.details["tool_task_completion"]
        self.assertEqual(verdict["status"], "blocked")
        self.assertIn("workspace.files.read", verdict["missing"])
        self.assertFalse(executor.started)
        events = [e.payload for e in result.tool_events if e.type == "tool_task_completion"]
        self.assertEqual(events, [verdict])
        self.assertEqual(result.diagnostics["external_tool_task_completion"], verdict)

    async def test_successful_search_does_not_satisfy_declared_file_read(self):
        service, executor, _ = self.service()
        result = await self.run_service(service, query="读取文件内容")
        self.assertTrue(executor.started)
        self.assertEqual(result.details["tool_workflow_aggregate_status"], "succeeded")
        self.assertEqual(result.details["tool_task_completion"]["status"], "partial")

    async def test_two_rounds_pass_observations_and_scope_duplicate_ids(self):
        first = make_plan([make_call("same")], continue_planning=True)
        second = make_plan([make_call("same")])
        second.calls[0].arguments = {"query": "different evidence"}
        planner = SequencePlanner([first, second])
        service, executor, _ = self.service(planner=planner)
        result = await self.run_service(service)
        self.assertEqual(planner.calls, 2)
        self.assertTrue(planner.observations[1])
        self.assertEqual(len(set(executor.started)), 2)
        nodes = [e.payload["node"] for e in result.tool_events if e.type == "tool_graph_node"]
        self.assertEqual(nodes, ["plan", "execute", "observe", "plan", "execute", "observe", "finalize"])

    async def test_partial_result_keeps_good_evidence_and_business_events(self):
        executor = DeadlineExecutor(slow=set(), invalid={"bad"})
        service, _, _ = self.service(executor=executor,
            planner=DeadlinePlanner(make_plan([make_call("good"), make_call("bad")])))
        result = await self.run_service(service)
        self.assertIn("good", result.context_text)
        self.assertEqual(result.details["tool_workflow_aggregate_status"], "partial")
        self.assertTrue(any(e.type == "tool_workflow_step_outcome" for e in result.tool_events))
        self.assertTrue(any(e.type == "tool_graph_node" for e in result.tool_events))

    async def test_catalog_serializes_write_even_when_plan_requests_parallel(self):
        write = make_call("write")
        write.tool_key = "workspace.files.apply_edit"
        write.can_parallel = True
        plan = make_plan([make_call("read-one"), write, make_call("read-two")])
        service, _, _ = self.service(planner=DeadlinePlanner(plan))
        result = await self.run_service(service)
        calls = [e.payload["call_ids"] for e in result.tool_events if e.type == "tool_workflow_batch"]
        self.assertEqual(calls, [["write"], ["read-one", "read-two"]])

    async def test_nonpersistent_parallel_calls_have_distinct_sessions(self):
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import Session
        from app.services.tools.executor import ToolExecutor

        engine = create_engine("sqlite://")
        with Session(engine) as planning_db:
            executor = ToolExecutor(db=planning_db)
            entered = asyncio.Event()
            sessions = []

            async def execute(scoped, call):
                self.assertEqual(scoped.db.scalar(text("select 1")), 1)
                sessions.append(scoped.db)
                if len(sessions) == 2:
                    entered.set()
                await asyncio.wait_for(entered.wait(), 1)
                return await DeadlineExecutor(slow=set()).execute(call)

            service, _, _ = self.service(executor=executor,
                planner=DeadlinePlanner(make_plan([make_call("one"), make_call("two")])))
            with patch.object(ToolExecutor, "_execute", execute):
                result = await self.run_service(service)
            self.assertEqual(result.details["tool_workflow_aggregate_status"], "succeeded")
            self.assertEqual(len(set(sessions)), 2)
            self.assertNotIn(planning_db, sessions)
        engine.dispose()

    async def test_guided_research_progress_reaches_policy_limit_without_graph_recursion(self):
        policy = replace(resolve_tool_run_policy("guided_research"), max_planning_rounds=65)
        limit = policy.max_planning_rounds
        plans = [make_plan([make_call(str(i))], continue_planning=True) for i in range(limit)]
        planner = SequencePlanner(plans)
        service, executor, _ = self.service(planner=planner, policy=policy)
        result = await self.run_service(service)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "tool_round_budget_exhausted")
        self.assertEqual(result.diagnostics["external_tool_run_budget"]["planning_rounds_used"], limit)
        self.assertEqual(planner.calls, limit)
        self.assertEqual(len(set(executor.finished)), limit)
        progress = [e.payload for e in result.tool_events if e.type == "tool_agent_progress"]
        self.assertEqual([step["new_usable_sources"] for step in progress], [1] * limit)
        if limit > policy.target_planning_rounds:
            self.assertTrue(progress[policy.target_planning_rounds - 1]["at_target"])
            self.assertGreater(progress[-1]["round"], policy.target_planning_rounds)

    async def test_zero_remaining_budget_never_runs_planner(self):
        service, executor, planner = self.service()
        def exhausted(policy):
            budget = short_remaining_budget(policy)
            budget.started_at -= 1
            return budget
        with patch("app.services.external_context_service.ToolRunBudget", side_effect=exhausted):
            result = await self.run_service(service)
        self.assertEqual(planner.calls, 0)
        self.assertFalse(executor.started)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "tool_wall_clock_budget_exhausted")

    async def test_cancel_does_not_execute_legacy_fallback(self):
        planner = DeadlinePlanner(make_plan([make_call("one")]), wait_on_call=1)
        service, executor, _ = self.service(planner=planner)
        task = asyncio.create_task(self.run_service(service))
        await planner.started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(executor.started)
        self.assertTrue(planner.cancelled)

    async def test_unexpected_exception_is_not_hidden_by_engine_fallback(self):
        class BrokenPlanner:
            calls = 0
            async def plan(self, **kwargs):
                self.calls += 1
                raise RuntimeError("受控规划错误")
        service, executor, planner = self.service(planner=BrokenPlanner())
        with self.assertRaisesRegex(RuntimeError, "受控规划错误"):
            await self.run_service(service)
        self.assertEqual(planner.calls, 1)
        self.assertFalse(executor.started)

    async def test_internal_tool_failure_stops_before_dependent_and_replan(self):
        class BrokenExecutor:
            async def execute(self, call):
                self.started.append(call.call_id)
                raise RuntimeError("工具内部错误")

        executor = BrokenExecutor()
        executor.started = []
        plan = make_plan([make_call("first"), make_call("child", depends_on=["first"])], continue_planning=True)
        service, _, planner = self.service(executor=executor, planner=DeadlinePlanner(plan))
        with self.assertRaisesRegex(RuntimeError, "工具内部错误"):
            await self.run_service(service)
        self.assertEqual(executor.started, ["first"])
        self.assertEqual(planner.calls, 1)

    async def test_separate_requests_do_not_share_budget_or_sources(self):
        left, _, _ = self.service(planner=DeadlinePlanner(make_plan([make_call("left")])) )
        right, _, _ = self.service(planner=DeadlinePlanner(make_plan([make_call("right")])) )
        a, b = await asyncio.gather(self.run_service(left), self.run_service(right))
        self.assertIn("left", a.context_text)
        self.assertNotIn("right", a.context_text)
        self.assertIn("right", b.context_text)
        self.assertEqual(a.diagnostics["external_tool_run_budget"]["tool_calls_used"], 1)
        self.assertEqual(b.diagnostics["external_tool_run_budget"]["tool_calls_used"], 1)

    async def test_host_trace_setting_does_not_enable_external_graph_tracing(self):
        from langsmith import utils
        class CheckingPlanner:
            async def plan(self, **kwargs):
                self.enabled = utils.tracing_is_enabled()
                return make_plan([])
        planner = CheckingPlanner()
        service, _, _ = self.service(planner=planner)
        with patch.dict("os.environ", {"LANGSMITH_TRACING": "true"}):
            await self.run_service(service)
        self.assertFalse(planner.enabled)

    async def test_obsolete_environment_cannot_switch_to_legacy(self):
        with patch.dict("os.environ", {"TOOL_ORCHESTRATION_ENGINE": "legacy"}):
            service, _, _ = self.service(planner=DeadlinePlanner(make_plan([])))
            result = await self.run_service(service)
        self.assertEqual(result.diagnostics["external_orchestrator"], "langgraph")


if __name__ == "__main__":
    unittest.main()
