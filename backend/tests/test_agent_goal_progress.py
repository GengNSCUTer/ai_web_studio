"""Auto 的阶段记录、补证预算和最终可见证据。"""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.models.project_file import ProjectFile
from app.services.agent_graph.agent_graph import checkpoint_values
from app.services.agent_graph import agent_graph, tool_rounds
from app.services.agent_runtime_service import AgentRuntimeService
from app.services.chat_agent_wait import ChatAgentWait
from app.services.chat_tool_runtime import ChatToolPersistence, ChatToolStateUnavailable
from app.services.chat_context_assembly_service import ChatContextAssemblyService
from app.services.context_governance_service import ContextGovernanceService
from app.services.tools.agent_planning import _checked_plan
from app.services.tools.plan_input import AgentDecisionInput
from app.services.tools.planner import LLMToolPlanner
from app.services.tools.run_policy import ToolRunBudget, resolve_tool_run_policy
from app.services.tools.schemas import ToolCallResult
from app.services.tools.selector import ToolCandidateSelector
from app.services.tools.executor import ToolExecutor
from app.services.tools.task_spec import build_task_spec
from backend.tests import test_auto_agent as auto
from backend.tests import test_final_completion as final
from backend.tests import test_chat_runs as chat
from backend.tests import test_chat_tool_recovery_postgres as pg

TASK = "请读取工作区文件 notes.txt。"
READ = "workspace.files.read"
FINISH = {"action": "finish"}


class AgentGoalProgressTest(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    create = auto.AutoAgentTest.create
    call = auto.AutoAgentTest.call
    fixture = auto.AutoAgentTest.fixture
    run_agent = auto.AutoAgentTest.run_agent
    events = chat.ChatRunTest.events
    expire_and_claim = auto.AutoAgentTest.expire_and_claim

    def progress(self, rid):
        return [e for e in self.events(rid) if e["type"] == "tool_agent_progress"]

    async def _check_default_read_reuse(self, *, explicit_first):
        _, _, store = self.fixture()
        args = [{"file_id": "f"}, {"file_id": "f", "start_line": 1, "start_char": 0, "max_lines": 80}]
        if explicit_first:
            args.reverse()
        model = auto.ScriptedModel(auto.plan_call(READ, args[0], "first"), auto.plan_call(READ, args[1], "again"), FINISH)
        execute = ToolExecutor._execute
        issued = []

        async def track(executor, call):
            issued.append(call.arguments)
            return await execute(executor, call)

        with patch.object(ToolExecutor, "_execute", track):
            result = await self.run_agent(store, model, TASK)
        self.assertEqual(issued, [{"file_id": "f"}])
        self.assertEqual(store.attempts_used(), 1)
        self.assertEqual([e.payload["reuse_kind"] for e in result.tool_events if e.type == "tool_result_reused"],
                         ["read_within_run"])
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_read_implicit_then_explicit_defaults(self):
        await self._check_default_read_reuse(explicit_first=False)

    async def test_read_explicit_then_implicit_defaults(self):
        await self._check_default_read_reuse(explicit_first=True)

    async def test_missing_other_target_does_not_hide_inline_continuation(self):
        _, _, store = self.fixture()

        def continuation(request):
            ref = request["execution"]["observations"][0]["metadata"]
            return auto.plan_call(READ, {"file_id": "f", "start_char": 1, "expected_revision_id": ref["revision_id"]}, "more")

        model = auto.ScriptedModel(auto.plan_call(READ, {"file_id": "f"}), continuation, {"action": "clarify"})
        result = await self.run_agent(store, model, "读取 notes.txt 和 next.txt。")
        self.assertEqual(store.attempts_used(), 2)
        self.assertFalse(any(e.type == "tool_completed_target_reuse" for e in result.tool_events))

    def test_missing_target_preserves_dependencies_range_revision_and_stale_reads(self):
        query = "读取 notes1.md 和 next.txt。"
        policy = resolve_tool_run_policy("auto")
        context = SimpleNamespace(skill_context=None, adaptive=False, enabled=True, task_spec=build_task_spec(query=query),
            rewrite=SimpleNamespace(original_query=query, rewritten_query=query, did_rewrite=False),
            service=SimpleNamespace(run_policy=policy, db=None))
        planner = LLMToolPlanner()

        def check(*calls, stale=False):
            state = tool_rounds.initial_state(context, ToolRunBudget(policy))
            source = final.read_source(body="已读原文")
            source.metadata["agent_evidence_stale"] = stale
            state["sources"] = [source]
            data = AgentDecisionInput(action="call", calls=list(calls))
            plan = _checked_plan(planner, data, {READ}, [], state, context)
            tool_rounds.apply_plan(state, context, {"plan": plan})
            self.assertEqual([call.arguments for call in plan.calls], [call["arguments"] for call in calls])

        read = dict(id="a", tool_key=READ, arguments={"file_id": "f1"})
        check(read, stale=True)
        check(dict(read, arguments=dict(file_id="f1", expected_revision_id="new")))
        for extra in ({"max_lines": 2}, {"start_line": 2}, {"expected_revision_id": "new"}):
            check(dict(read, arguments=dict(file_id="f1", start_char=0, **extra)))
        first = dict(read, arguments={"file_id": "f1", "max_lines": 80})
        check(first, dict(read, id="b", depends_on=["a"]))
        binding = dict(source_call_id="a", source_path="/sources/0/metadata/raw/file_id", target_argument="file_id")
        check(first, dict(read, id="b", arguments={"start_line": 1}, depends_on=["a"], result_bindings=[binding]))

    async def test_first_finish_gets_one_missing_read_then_stops(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel(FINISH, auto.plan_call(READ, {"file_id": "f"}), FINISH)
        request = agent_graph._request_tool_plan
        receipts = []

        async def capture(state):
            reply = await request(state)
            receipts.append((reply, deepcopy(reply)))
            return reply

        with patch.object(agent_graph, "_request_tool_plan", capture):
            result = await self.run_agent(store, model, TASK)
        # 原生 Task 返回值可能仍在异步写入。消费决定不能回写阶段、参数或补证标志。
        self.assertEqual(len(receipts), 3)
        for actual, before in receipts:
            self.assertEqual(actual, before)
        self.assertIn(READ, {tool["tool_key"] for tool in model.requests[0]["tools"]})
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(store.attempts_used(), 1)
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        rows = self.progress(rid)
        self.assertEqual([r["stage"] for r in rows], ["decided", "decided", "observed", "decided"])
        self.assertEqual([r.get("replan_reason") for r in rows], ["missing_evidence", None, None, None])
        self.assertEqual([r["goal_steps_verified"] for r in rows], [0, 0, 1, 1])
        self.assertNotIn("notes.txt", json.dumps(rows))

    async def test_failed_lookup_can_change_route_after_observation(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel(auto.plan_call("workspace.files.list"),
            auto.plan_call(READ, {"file_id": "f"}, "retry"), FINISH)
        execute = ToolExecutor._execute

        async def fail_list(executor, call):
            if call.tool_key == "workspace.files.list":
                return ToolCallResult(call, "failed", [], 1, error_message="目录暂时不可用"), []
            return await execute(executor, call)

        with patch.object(ToolExecutor, "_execute", fail_list):
            policy = replace(resolve_tool_run_policy("auto"), target_planning_rounds=1)
            result = await self.run_agent(store, model, TASK, policy=policy)
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        self.assertEqual([r.get("replan_reason") for r in self.progress(rid) if r["stage"] == "observed"],
                         ["tool_failed", None])
        retry = model.calls[1]["messages"]
        self.assertIn("tool_failed", model.requests[1]["replan_hint"])
        self.assertNotIn("目录暂时不可用", str(retry))
        feedback = model.requests[1]["execution"]["recent_feedback"]
        self.assertTrue(any(item.get("source_type") == "tool_quality_feedback"
            and item["tool_key"] == "workspace.files.list" and item["outcome"] == "failed" for item in feedback))

    async def test_mixed_failures_only_project_enums_and_keep_success(self):
        _, _, store = self.fixture()
        batch = auto.plan_call("workspace.files.list", call_id="privateId")
        batch["calls"].extend(auto.plan_call(READ, {"file_id": "f"}, "success")["calls"])
        model = auto.ScriptedModel(batch, FINISH)
        execute = ToolExecutor._execute

        async def mixed(executor, call):
            if call.tool_key == "workspace.files.list":
                return ToolCallResult(call, "success", [], 1, quality_status="invalid",
                    quality_reasons=["privateReason"], retryable=False, error_message="privateError"), []
            return await execute(executor, call)

        with patch.object(ToolExecutor, "_execute", mixed):
            result = await self.run_agent(store, model, TASK)
        last = model.requests[1]
        self.assertEqual(last["requirements"][0]["status"], "verified")
        self.assertEqual(last["execution"]["total_sources"], 1)
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        self.assertNotIn("private", str(last))
        feedback = last["execution"]["recent_feedback"]
        self.assertIn({"source_type": "tool_quality_feedback", "tool_key": "workspace.files.list",
                       "outcome": "failed", "quality_status": "invalid", "next_action": "block",
                       "error_category": "quality_result_not_usable", "retryable": False}, feedback)
        self.assertTrue(any(row["source_type"] == "tool_error_feedback" for row in feedback))

    async def test_recovered_failure_does_not_discard_independent_read(self):
        rid, _, store = self.fixture()
        original = tool_rounds.request_plan

        async def stop(state, context):
            if state["round_index"] == 2:
                raise asyncio.CancelledError
            return await original(state, context)

        issued = []
        execute = ToolExecutor._execute
        lookup = "workspace.files.list"

        async def failed(executor, call):
            issued.append(call.tool_key)
            if call.tool_key == lookup:
                return ToolCallResult(call, "failed", [], 1, retryable=False, error_message="privateError"), []
            return await execute(executor, call)

        with self.assertRaises(asyncio.CancelledError), patch.object(tool_rounds, "request_plan", stop), \
                patch.object(ToolExecutor, "_execute", failed):
            await self.run_agent(store, auto.ScriptedModel(auto.plan_call(lookup)), TASK)
        resumed = self.expire_and_claim(rid)
        batch = auto.plan_call(lookup, call_id="changed")
        batch["calls"].extend(auto.plan_call(READ, {"file_id": "f"}, "recover")["calls"])
        model = auto.ScriptedModel(batch, FINISH)
        with patch.object(ToolExecutor, "_execute", failed):
            result = await self.run_agent(resumed, model, TASK)
        self.assertEqual(issued, [lookup, READ])
        self.assertEqual(len(model.requests), 2)
        self.assertNotIn("correction", model.requests[1])
        blocked = model.requests[1]["execution"]["recent_feedback"][0]
        self.assertEqual((blocked["outcome"], blocked["error_category"]), ("blocked", "duplicate_across_run"))
        self.assertEqual(resumed.attempts_used(), 2)
        self.assertNotIn("privateError", str(model.requests))
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_transient_lookup_failure_allows_same_read_only_retry(self):
        _, _, store = self.fixture()
        execute = ToolExecutor._execute
        attempts = []

        async def transient(executor, call):
            attempts.append(call.tool_key)
            if len(attempts) == 1:
                return ToolCallResult(call, "failed", [], 1, retryable=True), []
            return await execute(executor, call)

        model = auto.ScriptedModel(auto.plan_call(READ, {"file_id": "f"}),
            auto.plan_call(READ, {"file_id": "f"}, "again"), FINISH)
        with patch.object(ToolExecutor, "_execute", transient):
            result = await self.run_agent(store, model, TASK)
        self.assertEqual(attempts, [READ, READ])
        self.assertTrue(model.requests[1]["execution"]["recent_feedback"][0]["retryable"])
        self.assertNotIn("correction", model.requests[1])
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_resume_second_file_without_repeating_first_then_lose_one_in_final_prompt(self):
        query = "读取 notes.txt 和 next.txt。"
        rid, _, first = self.fixture()
        with self.sessions.begin() as db:
            db.add(ProjectFile(id="g", file_name="next.txt", user_id="u", project_id="p", storage_key="tests/g",
                               kind="text", mime_type="text/plain", parsed_text="另一份记录：申请需要复核。"))
        request = tool_rounds.request_plan
        issued = []
        execute = ToolExecutor._execute

        async def track(executor, call):
            issued.append(call.arguments["file_id"])
            return await execute(executor, call)

        async def stop_before_second(state, context):
            if state["round_index"] == 2:
                raise asyncio.CancelledError
            return await request(state, context)

        with patch.object(ToolExecutor, "_execute", track):
            with self.assertRaises(asyncio.CancelledError), patch.object(tool_rounds, "request_plan", stop_before_second):
                await self.run_agent(first, auto.ScriptedModel(auto.plan_call(READ, {"file_id": "f"})), query)
            with self.sessions() as db:
                saved = checkpoint_values(db, f"chat-run:{rid}")
                self.assertEqual([s["status"] for s in saved["agent_state"]["goal_steps"]], ["verified", "unverified"])
            second = self.expire_and_claim(rid)
            model = auto.ScriptedModel(auto.plan_call(READ, {"file_id": "g"}), FINISH)
            result = await self.run_agent(second, model, query)
        self.assertEqual(issued, ["f", "g"])
        self.assertEqual(second.attempts_used(), 2)
        self.assertEqual([r["status"] for r in model.requests[0]["requirements"]], ["verified", "unverified"])
        self.assertEqual([(e["round"], e["stage"], e["goal_steps_verified"]) for e in self.progress(rid)],
            [(1, "decided", 0), (1, "observed", 1), (2, "decided", 1), (2, "observed", 2), (3, "decided", 2)])
        self.assertTrue(all(e["goal_steps_total"] == 2 for e in self.progress(rid)))
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        # 同一回答重复治理一次，必须替换完整清单，不能保留先前的 2/2。
        service = ContextGovernanceService()
        assembly = SimpleNamespace(tool_run_mode="auto", skill_context=None, external_context_result=result,
            runtime=SimpleNamespace(governance_service=service), conversation=SimpleNamespace(id="c"),
            assistant_id="a", assistant_generation_id="g")
        owner = SimpleNamespace(tool_trace_repo=Mock(), user_id="u")
        for n in (2, 1):
            assembly.governed_context = service.govern_messages(final.prompt(result.sources[:n]).messages)
            ChatContextAssemblyService._recheck_final_completion(owner, assembly, build_task_spec(query=query))
            [snapshot] = [e.payload for e in result.tool_events
                          if e.type == "tool_agent_progress" and e.payload.get("stage") == "final"]
            self.assertEqual((snapshot["goal_steps_verified"], snapshot["goal_steps_total"]), (n, 2))
            self.assertNotIn("round", snapshot)
            self.assertNotIn("notes.txt", json.dumps(snapshot))
        self.assertEqual(result.details["tool_task_completion"]["status"], "partial")

    async def test_hidden_read_in_catalog_does_not_authorize_correction(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel(FINISH)
        original = ToolCandidateSelector.disclose

        def hide_read(eligible, ranked, *, focus):
            return original(eligible, [item for item in ranked if item.tool_key != READ], focus=focus)

        with patch.object(ToolCandidateSelector, "disclose", side_effect=hide_read):
            await self.run_agent(store, model, TASK)
        self.assertEqual(len(model.requests), 1)
        self.assertNotIn(READ, {tool["tool_key"] for tool in model.requests[0]["tools"]})
        self.assertIn(READ, {tool["tool_key"] for tool in model.requests[0]["catalog"]})
        self.assertNotIn("replan_reason", self.progress(rid)[0])

    async def test_after_correction_more_rounds_cannot_request_a_write(self):
        rid, _, store = self.fixture()
        write = auto.plan_call("workspace.files.apply_edit", {"file_id": "f", "old_string": "a", "new_string": "b"})
        model = auto.ScriptedModel(FINISH, auto.plan_call("workspace.files.list"), write, write)
        result = await self.run_agent(store, model, TASK)
        self.assertEqual(len(model.requests), 4)
        for request in model.requests[1:]:
            keys = {t["tool_key"] for t in request["tools"] + request.get("catalog", [])}
            self.assertTrue(keys <= {"workspace.files.list", "workspace.files.search", READ})
        self.assertEqual(store.attempts_used(), 1)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_invalid_plan")
        self.assertEqual(sum(e.get("replan_reason") == "missing_evidence" for e in self.progress(rid)), 1)

    async def test_single_finish_correction_budget_includes_later_progress(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel(FINISH, auto.plan_call("workspace.files.list"), FINISH)
        result = await self.run_agent(store, model, TASK)
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "task_evidence_incomplete")
        self.assertEqual([e.get("replan_reason") for e in self.progress(rid) if e["stage"] == "decided"],
                         ["missing_evidence", None, None])

    async def test_no_extra_round_at_limit(self):
        rid, _, store = self.fixture()
        policy = replace(resolve_tool_run_policy("auto"), max_planning_rounds=1)
        model = auto.ScriptedModel(FINISH)
        result = await self.run_agent(store, model, TASK, policy=policy)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "tool_round_budget_exhausted")
        self.assertEqual(result.diagnostics["external_tool_run_budget"]["replans_used"], 0)
        self.assertNotIn("replan_reason", self.progress(rid)[0])
        self.assertEqual(len(model.requests), 1)

    async def test_clarify_is_not_finish(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel({"action": "clarify"})
        result = await self.run_agent(store, model, TASK)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_clarify")
        self.assertNotIn("replan_reason", self.progress(rid)[0])
        self.assertEqual(len(model.requests), 1)

    async def test_user_forbids_tools(self):
        _, _, store = self.fixture()
        model = auto.ScriptedModel()
        await self.run_agent(store, model, "不要使用工具。" + TASK)
        self.assertEqual(model.requests, [])
        self.assertEqual(store.attempts_used(), 0)

    async def test_early_finish_does_not_trigger_write_or_approval(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel(FINISH)
        await self.run_agent(store, model, "读取 notes.txt，替换其中的项目名称后发起修改审批。")
        self.assertEqual(len(model.requests), 1)
        self.assertNotIn("replan_reason", self.progress(rid)[0])
        self.assertEqual(store.attempts_used(), 0)

    async def test_empty_result_and_repeated_read_are_distinct_and_bounded(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel(auto.plan_call("workspace.files.list"),
            *(auto.plan_call(READ, {"file_id": "f"}, f"read-{i}") for i in range(4)))
        execute = ToolExecutor._execute

        async def empty_list(executor, call):
            if call.tool_key == "workspace.files.list":
                return ToolCallResult(call, "success", [], 1, quality_status="invalid"), []
            return await execute(executor, call)

        with patch.object(ToolExecutor, "_execute", empty_list):
            result = await self.run_agent(store, model, "读取 notes.txt 和 next.txt。")
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_no_progress")
        self.assertEqual([r.get("replan_reason") for r in self.progress(rid) if r["stage"] == "observed"],
                         ["no_evidence", None, "duplicate", "duplicate", None])
        self.assertEqual(store.attempts_used(), 2)
        self.assertEqual(len(model.requests), 5)

    async def test_replay_after_progress_commit_does_not_duplicate_event_or_lose_scope(self):
        rid, _, store = self.fixture()
        record = store.record_agent_progress

        def lose_after_decision(state, stage):
            record(state, stage)
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError), patch.object(store, "record_agent_progress", lose_after_decision):
            await self.run_agent(store, auto.ScriptedModel(FINISH), TASK)
        second = self.expire_and_claim(rid)
        resumed = auto.ScriptedModel(auto.plan_call(READ, {"file_id": "f"}), FINISH)
        result = await self.run_agent(second, resumed, TASK)
        self.assertEqual([r["round"] for r in self.progress(rid) if r["stage"] == "decided"], [1, 2, 3])
        self.assertEqual(len(resumed.requests), 2)
        self.assertEqual(second.attempts_used(), 1)
        self.assertIn("missing_evidence", resumed.requests[0]["replan_hint"])
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        with self.sessions.begin() as db:
            db.delete(db.get(ProjectFile, "f"))
        with self.assertRaises(ChatToolStateUnavailable):
            await result.verify_tool_evidence()

    async def test_rejected_approval_resolves_once_without_planning_again(self):
        rid, claim, store = self.fixture()
        query = "请读取工作区文件 notes.txt，把‘项目采用’替换为‘采用’，生成修改审批，等我确认后写入。"

        def edit(request):
            ref = request["execution"]["observations"][0]["metadata"]
            return auto.plan_call("workspace.files.apply_edit", {"file_id": "f", "old_string": "项目采用",
                "new_string": "采用", "expected_revision_id": ref["revision_id"]}, "edit")

        model = auto.ScriptedModel(auto.plan_call(READ, {"file_id": "f"}), edit)
        with self.assertRaises(ChatAgentWait) as pending:
            await self.run_agent(store, model, query)
        wait = pending.exception
        self.assertTrue(self.call("park_for_tools", claim, wait))
        with self.sessions() as db:
            AgentRuntimeService(db).reject_approval(approval_id=wait.refs[0]["id"], user_id="u")
        resume = ChatToolPersistence(self.sessions, self.call("claim_next", "resume"))
        result = await self.run_agent(resume, model, query)
        self.assertEqual(len(model.requests), 2)
        [event] = [row for row in self.progress(rid) if row["stage"] == "resolved"]
        self.assertIn({"kind": "approval", "status": "unverified"}, event["goal_steps"])
        self.assertNotIn("replan_reason", event)
        self.assertNotEqual(result.details["tool_task_completion"]["status"], "complete")


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要真实 PG 隔离数据库")
class PostgresAgentGoalProgressTest(AgentGoalProgressTest):
    # 复用工具图的临时建库、迁移和逐例清理，重放真实 PostgreSQL 原生检查点。
    setUpClass = classmethod(pg.ChatToolRecoveryPostgresTest.setUpClass.__func__)
    tearDownClass = classmethod(pg.ChatToolRecoveryPostgresTest.tearDownClass.__func__)
    setUp = pg.ChatToolRecoveryPostgresTest.setUp
    tearDown = pg.ChatToolRecoveryPostgresTest.tearDown
