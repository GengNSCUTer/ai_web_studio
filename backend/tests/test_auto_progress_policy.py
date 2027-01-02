"""Auto 续轮依据、累计时间和接管。"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from app.models.project_file import ProjectFile
from app.services.agent_graph import tool_rounds
from app.services.agent_graph.agent_graph import checkpoint_values
from app.services.agent_graph.tool_progress import assess_progress, control_signal
from app.services.external_context_service import ExternalContextService
from app.services.tools.planner import PlannerRuntime
from app.services.tools.run_policy import ToolRunBudget, resolve_tool_run_policy
from backend.tests import test_auto_agent as auto


class ProgressPolicyTest(unittest.TestCase):
    def test_thresholds_apply_to_stalls_duplicates_and_grants(self):
        policy = replace(resolve_tool_run_policy("auto"), stagnant_limit=4, duplicate_limit=1, productive_threshold=3)
        budget = ToolRunBudget(policy, planning_rounds_used=3)
        agent = {}
        for _ in range(3):
            self.assertIsNone(assess_progress(agent, budget, "none", repeated=False))
        self.assertEqual(assess_progress(agent, budget, "none", repeated=False), "stagnant_rounds")
        self.assertEqual(assess_progress({}, budget, "none", repeated=True), "duplicate_calls")
        budget.wall_deadline = time.time() + 10
        for _ in range(2):
            assess_progress(agent, budget, "goal_verified", repeated=False)
            self.assertEqual(budget.granted_seconds, 0)
        assess_progress(agent, budget, "goal_verified", repeated=False)
        self.assertGreater(budget.granted_seconds, 0)

    def test_discovery_requires_new_schema_or_authorized_key(self):
        agent = {"discovered_keys": ["b"]}
        plan = SimpleNamespace(agent_action="discover", trace_events=[
            {"type": "tool_candidate_selection", "schema_keys": ["a"]}])
        self.assertEqual(control_signal(agent, plan), "new_capability")
        agent["discovered_keys"] = ["a", "b"]
        self.assertEqual(control_signal(agent, plan), "none")
        plan.trace_events[0]["focus_schema_keys"] = ["d"]
        plan.trace_events[0]["schema_keys"].append("c")
        self.assertEqual(control_signal(agent, plan), "none")
        plan.trace_events[0]["schema_keys"].append("d")
        self.assertEqual(control_signal(agent, plan), "new_capability")
        self.assertEqual(control_signal(agent, plan), "none")

    def test_natural_discovery_immediately_calls_only_a_fresh_matched_key(self):
        def first_call(key):
            state = {"pending_discovery": True, "seen_schema_keys": ["old"]}
            plan = SimpleNamespace(agent_action="call", calls=[SimpleNamespace(tool_key=key)], trace_events=[
                {"type": "tool_candidate_selection", "schema_keys": ["old", "match", "other"],
                 "focus_schema_keys": ["match", "old", "hidden"]}])
            return state, plan

        state, plan = first_call("match")
        self.assertEqual(control_signal(state, plan), "new_capability")
        self.assertEqual(state["new_call_keys"], ["match"])
        state["pending_discovery"] = True
        self.assertEqual(control_signal(state, plan), "none")
        self.assertNotIn("new_call_keys", state)
        for key in ("old", "other", "hidden"):
            self.assertEqual(control_signal(*first_call(key)), "none")

    def test_sync_target_does_not_turn_one_miss_into_a_stop(self):
        for mode in ("quick_chat", "guided_research", "edit_proposal", "workspace_review"):
            policy = resolve_tool_run_policy(mode)
            budget = ToolRunBudget(policy, planning_rounds_used=policy.target_planning_rounds)
            agent = {}
            self.assertTrue(budget.at_target)
            self.assertIsNone(assess_progress(agent, budget, "none", repeated=True))
            self.assertIsNone(assess_progress(agent, budget, "new_evidence", repeated=False))
            self.assertIsNone(assess_progress(agent, budget, "none", repeated=True))
            self.assertEqual(assess_progress(agent, budget, "none", repeated=True), "duplicate_calls")

    def test_auto_soft_target_allows_recovery_until_actual_stall_or_deadline(self):
        budget = ToolRunBudget(replace(resolve_tool_run_policy("auto"), target_tool_calls=1),
                               planning_rounds_used=2, tool_calls_used=2)
        budget.wall_deadline = time.time() + 1
        self.assertTrue(budget.at_target)
        self.assertGreater(budget.round_cost_ms, budget.remaining_wall_clock_ms)
        agent = {}
        for _ in range(2):
            self.assertIsNone(assess_progress(agent, budget, "none", repeated=False))
            self.assertEqual(agent["stagnant_rounds"], 1)
            self.assertIsNone(assess_progress(agent, budget, "new_evidence", repeated=False))
        for _ in range(budget.policy.stagnant_limit - 1):
            self.assertIsNone(assess_progress(agent, budget, "none", repeated=False))
        self.assertEqual(assess_progress(agent, budget, "none", repeated=False), "stagnant_rounds")
        self.assertEqual(budget.granted_seconds, 0)
        budget.wall_deadline = time.time() - 1
        self.assertEqual(budget.replan_limit_reason(), "tool_wall_clock_budget_exhausted")


class AutoProgressTest(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    create = auto.AutoAgentTest.create
    call = auto.AutoAgentTest.call
    fixture = auto.AutoAgentTest.fixture
    run_agent = auto.AutoAgentTest.run_agent
    expire_and_claim = auto.AutoAgentTest.expire_and_claim

    async def test_unpersisted_auto_also_advances_without_resetting_progress(self):
        self.fixture()
        policy = replace(resolve_tool_run_policy("auto"), target_tool_calls=1)
        model = auto.ScriptedModel(auto.plan_call("workspace.files.list"),
                                   auto.plan_call("workspace.files.read", {"file_id": "f"}, "read"),
                                   {"action": "finish"})
        with self.sessions() as db:
            service = ExternalContextService(db=db, user_id="u", project_id="p", conversation_id="c",
                                             run_policy=policy)
            service.planner.chat_provider = model
            service.planner.candidate_selector.semantic_retriever = None
            await service.build_context(query="请列出工作区文件，然后读取 notes.txt。", enabled=True,
                max_chars=5000, allow_external=False,
                planner_runtime=PlannerRuntime("openai-compatible", "https://example.test/v1", None, "test"))
        self.assertNotIn("turn", model.requests[0]["progress"])
        second = model.requests[1]["progress"]
        self.assertEqual((second["turn"], second["step"]), (2, 1))
        self.assertIsNone(second["remaining_tool_calls"])
        self.assertEqual(second["previous_turn"]["reason"], "progress_at_target")
        self.assertEqual(model.requests[2]["progress"]["step"], 2)

    async def test_repeated_success_advises_once_and_allows_a_new_route(self):
        from app.services import agent_plugins
        from backend.tests.test_agent_plugins import installed

        _, _, store = self.fixture()
        events = []

        def change_route(request):
            hint = request["progress"]["next_step"]
            self.assertIn("工具和参数相同", hint)
            self.assertNotIn("file_id", hint)
            self.assertNotIn("sha256", hint)
            return auto.plan_call("workspace.files.list", call_id="list")

        model = auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}),
                                   auto.plan_call("workspace.files.read", {"file_id": "f"}, "again"),
                                   change_route, {"action": "finish"})
        with installed(agent_plugins.AgentPlugin("sample", "1", events.append)), agent_plugins.run_scope(resumed=False):
            await self.run_agent(store, model, "请读取工作区文件 notes.txt 并列出其他文件。")
        self.assertEqual(len(model.requests), 4)
        self.assertEqual(sum("工具和参数相同" in r["progress"].get("next_step", "") for r in model.requests), 1)
        self.assertEqual(store.attempts_used(), 2)
        self.assertEqual([e.stage for e in events if e.stage.startswith("tool_")],
                         ["tool_start", "tool_finish", "tool_reused", "tool_start", "tool_finish"])

    async def test_identical_search_with_new_match_is_progress(self):
        _, _, store = self.fixture()

        def add_file(request):
            with self.sessions.begin() as db:
                db.add(ProjectFile(id="g", file_name="next.txt", user_id="u", project_id="p", storage_key="tests/g",
                                   kind="text", mime_type="text/plain", parsed_text="短事务需要核对执行结果。"))
            return auto.plan_call("workspace.files.search", {"query": "短事务"}, "again")

        model = auto.ScriptedModel(auto.plan_call("workspace.files.search", {"query": "短事务"}),
                                   add_file, {"action": "finish"})
        result = await self.run_agent(store, model, "请搜索工作区文件中提到短事务的资料。")
        self.assertEqual({source.metadata["file_id"] for source in result.sources}, {"f", "g"})
        self.assertEqual(store.attempts_used(), 2)
        self.assertEqual(model.requests[-1]["progress"]["stagnant_rounds"], 0)
        self.assertNotIn("next_step", model.requests[-1]["progress"])

    async def test_first_inspection_crosses_target_but_repeat_stops(self):
        _, _, store = self.fixture()
        model = auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}),
                                   *([{"action": "inspect", "refs": [1]}] * 4))
        result = await self.run_agent(store, model, "读取 notes.txt。", policy=replace(
            resolve_tool_run_policy("auto"), target_planning_rounds=2))
        events = [e.payload for e in result.tool_events if e.type == "tool_agent_progress"]
        self.assertEqual(events[1]["progress_signal"], "first_inspection")
        self.assertEqual(events[-1]["limit_reason"], "stagnant_rounds")
        self.assertEqual(store.attempts_used(), 1)

    async def test_two_different_finish_gaps_can_be_corrected(self):
        _, _, store = self.fixture()
        with self.sessions.begin() as db:
            db.add(ProjectFile(id="g", file_name="next.txt", user_id="u", project_id="p", storage_key="tests/g",
                               kind="text", mime_type="text/plain", parsed_text="第二份有效资料。"))
        finish = {"action": "finish"}
        model = auto.ScriptedModel(finish, auto.plan_call("workspace.files.read", {"file_id": "f"}),
                                   finish, auto.plan_call("workspace.files.read", {"file_id": "g"}, "next"), finish)
        result = await self.run_agent(store, model, "读取 notes.txt 和 next.txt。")
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "completed")
        self.assertEqual(sum(e.payload.get("reason") == "finish_correction" for e in result.tool_events), 2)
        self.assertEqual(store.attempts_used(), 2)
        self.assertEqual(model.requests[3]["progress"]["previous_turn"]["reason"], "fewer_gaps")

    async def test_granted_deadline_survives_worker_takeover(self):
        rid, _, store = self.fixture()
        query = "请列出工作区文件，然后读取 notes.txt。"
        request = tool_rounds.request_plan

        async def interrupt(state, context):
            if state["round_index"] == 3:
                raise asyncio.CancelledError
            return await request(state, context)

        def near_deadline(policy):
            return ToolRunBudget(policy, started_at=time.perf_counter() - 90)

        model = auto.ScriptedModel(auto.plan_call("workspace.files.list"),
                                   auto.plan_call("workspace.files.read", {"file_id": "f"}, "read"))
        with patch("app.services.external_context_service.ToolRunBudget", side_effect=near_deadline), \
                patch.object(tool_rounds, "request_plan", interrupt), self.assertRaises(asyncio.CancelledError):
            await self.run_agent(store, model, query)
        with self.sessions() as db:
            saved = checkpoint_values(db, f"chat-run:{rid}")["budget"]
        self.assertGreater(saved.granted_seconds, 0)
        second = self.expire_and_claim(rid)
        result = await self.run_agent(second, auto.ScriptedModel({"action": "finish"}), query)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "completed")
        with self.sessions() as db:
            resumed = checkpoint_values(db, f"chat-run:{rid}")["budget"]
        self.assertEqual(resumed.wall_deadline, saved.wall_deadline)
        self.assertEqual(resumed.granted_seconds, saved.granted_seconds)
        self.assertEqual(second.attempts_used(), 2)
