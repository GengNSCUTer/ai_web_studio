"""自动规划整批校验、预算内纠正与工具账本边界。全部 HTTP 响应留在模拟传输内。"""

import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select

from app.models.chat_run import ChatRun, ChatRunEvent
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.chat_run_service import ChatLeaseLost
from app.services.tools import agent_planning
from backend.tests import test_chat_runs as chat
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.agent_planning import AgentPlanningBudgetExhausted, decide_agent_step
from app.services.tools.file_scope import FileScope, ToolRestriction
from app.services.tools.planner import LLMToolPlanner, PlannerRuntime
from app.services.tools.run_policy import ToolRunBudget, resolve_tool_run_policy
from backend.tests import test_auto_agent as auto


READ = "workspace.files.read"
CALL = json.dumps(auto.plan_call(READ, {"file_id": "f"}), separators=(",", ":"))


def thinking_runtime(**kwargs):
    return replace(PlannerRuntime("openai-compatible", "https://api.deepseek.com/v1", "fixture",
                                  "deepseek-flash", 16384, 8192, thinking_enabled=True), **kwargs)


def native(key="capability_1", ident="one", arguments='{"file_id":"f"}'):
    return dict(id=ident, type="function", function=dict(name=key, arguments=arguments))


def repairs(events):
    return [e for e in events if e.get("type") == "tool_agent_plan_repair"]


class AutoDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, *replies, native_mode=False, tool=READ, persistence=None,
                      task="根据工作区文件核对内容", file_scope=None, budget=None, runtime=None, round_index=1,
                      history=(), policy=None):
        planner = LLMToolPlanner()
        definition = planner.catalog.get(tool)
        planner.candidate_selector = SimpleNamespace(_eligible=lambda *_: [definition],
            select_async=AsyncMock(return_value=([definition], {"type": "tool_candidate_selection"})))
        executor = SimpleNamespace(action_guard=ToolActionGuard(ActionScope(task, allow_external=False)))
        service = SimpleNamespace(db=None, registry=planner.catalog, run_policy=policy or resolve_tool_run_policy("auto"),
                                  executor=executor)
        context = SimpleNamespace(query=task, enabled=True, skill_context=None, recent_messages=list(history),
                                  service=service, persistence=persistence, file_scope=file_scope)
        state = dict(agent_state=dict(clock_date="2026-12-16", planning_tokens=0, compactions=0), routed_query=task,
                     sources=[], observations=[], round_index=round_index)
        if budget:
            state["budget"] = budget
        self.state = state
        url = "https://api.openai.com/v1" if native_mode else "https://api.deepseek.com/v1"
        runtime = runtime or PlannerRuntime("openai-compatible", url, "fixture", "test", 16384, 512)
        self.calls = []

        async def respond(_, request):
            self.calls.append(json.loads(request.content))
            reply = replies[min(len(self.calls), len(replies)) - 1]
            if callable(reply):
                reply = reply()
            if isinstance(reply, httpx.Response):
                return reply
            if isinstance(reply, int):
                return httpx.Response(reply, json={"error": {"message": "tools unsupported"}})
            if isinstance(reply, list):
                reply = dict(finish_reason="tool_calls", message={"tool_calls": reply})
            if isinstance(reply, str):
                reply = dict(finish_reason="stop", message={"content": reply})
            choice = {"index": 0, **reply}
            return httpx.Response(200, json={"choices": [choice]})

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", respond):
            return await decide_agent_step(planner, state, context, runtime)

    async def test_opted_in_flash_json_uses_low_effort_and_charges_full_output(self):
        for index in (1, 2):
            runtime = thinking_runtime()
            message = dict(content=CALL, reasoning_content="private-thinking")
            plan = await self.request(dict(finish_reason="stop", message=message), runtime=runtime, round_index=index)
            request, = self.calls
            self.assertEqual(request["response_format"], {"type": "json_object"})
            self.assertEqual(request["thinking"], {"type": "enabled"})
            self.assertEqual(request["reasoning_effort"], "low")
            self.assertEqual(request["max_tokens"], 4096)
            stats = runtime.diagnostics
            self.assertEqual(stats["planner_thinking_enabled"], 1)
            self.assertEqual(stats["planner_output_reserved"], request["max_tokens"])
            self.assertEqual(self.state["agent_state"]["planning_tokens"], stats["planner_input_tokens"] + 4096)
            self.assertNotIn("private-thinking", str((self.state, stats, plan)))
            self.assertEqual(len(plan.calls), 1)

    async def test_small_window_unselected_or_unsupported_keep_original_json_budget(self):
        for options in (dict(thinking_enabled=False), dict(max_input_tokens=6144), dict(max_output_tokens=4095),
                        dict(model_name="deepseek-other"), dict(base_url="https://api.deepseek.com.invalid/v1")):
            with self.subTest(options=options):
                runtime = thinking_runtime(**options)
                plan = await self.request(CALL, runtime=runtime)
                request, = self.calls
                self.assertEqual(len(plan.calls), 1)
                self.assertEqual(runtime.diagnostics["planner_thinking_enabled"], 0)
                self.assertNotIn("reasoning_effort", request)
                self.assertNotEqual(request.get("thinking"), {"type": "enabled"})
                self.assertLess(request["max_tokens"], 4096)

    async def test_flash_length_limit_does_not_execute_partial_json_or_replay_thinking(self):
        clipped = dict(finish_reason="length", message=dict(content=CALL, reasoning_content="private-thinking"))
        for followup, action in ((clipped, "clarify"), ('{"action":"finish"}', "finish")):
            runtime = thinking_runtime()
            plan = await self.request(clipped, followup, runtime=runtime)
            self.assertFalse(plan.calls)
            self.assertEqual(plan.agent_action, action)
            first, retry = self.calls
            self.assertNotIn("private-thinking", str(self.calls))
            self.assertEqual(first["reasoning_effort"], "low")
            self.assertNotIn("reasoning_effort", retry)
            self.assertEqual(retry["thinking"], {"type": "disabled"})
            self.assertIn("输出上限", json.loads(retry["messages"][-1]["content"])["correction"])
            self.assertLess(retry["max_tokens"], first["max_tokens"])
            self.assertEqual(runtime.diagnostics["planner_thinking_enabled"], 0)
            self.assertEqual(runtime.diagnostics["planner_output_reserved"], retry["max_tokens"])

    async def test_complete_json_only_and_deepseek_no_hidden_retries(self):
        for raw in ("前缀 " + CALL, "\x60\x60\x60json\n" + CALL + "\n\x60\x60\x60", CALL + CALL,
                    CALL.replace('"file_id":"f"', '"file_id":"secret","file_id":"f"'),
                    CALL.replace('"f"', "NaN"), CALL.replace('"f"', "1e999")):
            with self.subTest(raw=raw):
                plan = await self.request(raw)
                self.assertEqual((len(self.calls), plan.calls, plan.agent_action), (2, [], "clarify"))
                self.assertEqual([e["status"] for e in repairs(plan.trace_events)], ["scheduled", "exhausted"])
                for call in self.calls:
                    self.assertEqual(call["response_format"], {"type": "json_object"})
                    self.assertEqual(call["thinking"], {"type": "disabled"})
                self.assertNotIn("secret", str(self.calls[1]))
        plan = await self.request(503)
        self.assertEqual((len(self.calls), plan.calls), (1, []))

    async def test_clarify_example_only_in_repair_accepts_compact_action(self):
        plan = await self.request('{"action":"clarify","question":"secret"}', '{"action":"clarify"}')
        self.assertEqual((len(self.calls), plan.calls, plan.agent_action), (2, [], "clarify"))
        self.assertEqual([e["status"] for e in repairs(plan.trace_events)], ["scheduled", "repaired"])
        hint = '缺少必要用户信息时只返回 {"action":"clarify"}，具体追问留到回答阶段。'
        self.assertNotIn("correction", json.loads(self.calls[0]["messages"][1]["content"]))
        self.assertEqual(self.calls[0]["messages"][0], self.calls[1]["messages"][0])
        self.assertIn(hint, json.loads(self.calls[1]["messages"][1]["content"])["correction"])
        self.assertNotIn("secret", str(self.calls[1]))

    async def test_explicit_refusal_is_terminal_for_both_protocols(self):
        for protocol in (False, True):
            for finish, answer in (("content_filter", {"content": CALL}), ("stop", {"content": CALL, "refusal": "secret"})):
                plan = await self.request(dict(finish_reason=finish, message=answer), native_mode=protocol)
                self.assertEqual((len(self.calls), plan.calls, repairs(plan.trace_events)), (1, [], []))
                self.assertNotIn("secret", str(plan.trace_events))

    async def test_invalid_native_item_rejects_its_entire_batch(self):
        for extra in (native(), native(ident=None), native(ident=" "), native(key="unknown", ident="two"),
                      native(key="agent_control", ident="two", arguments=CALL),
                      dict(type="custom", id="two", custom={"name": "secret"}),
                      native(ident="two", arguments='{"file_id":"secret","file_id":"f"}'),
                      native(ident="two", arguments='{"file_id":NaN}'), native(ident="two", arguments='{"file_id"')):
            with self.subTest(extra=extra):
                plan = await self.request([native(), extra], native_mode=True)
                self.assertEqual((len(self.calls), plan.calls, plan.agent_action), (2, [], "clarify"))
                self.assertNotIn("secret", str(self.calls[1]))
                self.assertNotIn("secret", str(plan.trace_events))
        for choice in (dict(finish_reason="stop", message={"tool_calls": [native()]}),
                       dict(finish_reason="tool_calls", message={"content": CALL, "tool_calls": [native()]})):
            self.assertFalse((await self.request(choice, native_mode=True)).calls)

    async def test_native_candidate_lookup_requires_control_for_same_step_declaration(self):
        scope = FileScope(ToolRestriction(frozenset({"f"})), frozenset(), candidates=(("notes.txt", "f"),))
        plan = json.loads(CALL)
        plan["requirements"] = [dict(kind="resource", anchor="notes.txt", target="notes.txt")]
        result = await self.request([native()], [native("agent_control", arguments=json.dumps(plan))],
                                    native_mode=True, task="Key decisions in notes.txt?", file_scope=scope)
        self.assertEqual((len(self.calls), len(result.calls), result.router), (2, 1, "agent_native"))
        self.assertEqual(result.agent_requirements[0]["target"], "notes.txt")
        self.assertEqual([e["status"] for e in repairs(result.trace_events)], ["scheduled", "repaired"])
        self.assertIn("requirements", json.loads(self.calls[1]["messages"][1]["content"])["correction"])

    async def test_repair_and_native_fallback_use_the_same_second_slot(self):
        for first, reason in ((400, "native_unsupported"), (dict(finish_reason="length", message={"content": CALL}),
                                                          "output_limit")):
            result = await self.request(first, CALL, native_mode=True)
            self.assertEqual((len(self.calls), len(result.calls)), (2, 1))
            self.assertEqual(repairs(result.trace_events), [dict(type="tool_agent_plan_repair", round=1,
                reason=reason, status=status) for status in ("scheduled", "repaired")])
            if first == 400:
                self.assertNotIn("tools", self.calls[1])
                self.assertEqual(self.calls[1]["response_format"], {"type": "json_object"})
        listed = await self.request([native(arguments="{}")], tool="workspace.files.list", native_mode=True)
        self.assertEqual((len(self.calls), len(listed.calls)), (1, 1))
        self.assertEqual(listed.calls[0].tool_key, "workspace.files.list")

    async def test_two_different_argument_errors_can_be_corrected(self):
        extra = json.dumps(auto.plan_call(READ, {"file_id": "f", "private-key": "private-value"}))
        missing = json.dumps(auto.plan_call(READ))
        plan = await self.request(extra, missing, CALL)
        self.assertEqual((len(self.calls), len(plan.calls)), (3, 1))
        self.assertNotIn("private-", str(self.calls))
        self.assertEqual([e["status"] for e in repairs(plan.trace_events)], ["scheduled", "repaired"])
        refused = await self.request(extra, missing, extra, CALL)
        self.assertEqual((len(self.calls), refused.calls), (3, []))

    async def test_different_corrections_share_configured_stall_budget(self):
        extra = json.dumps(auto.plan_call(READ, {"file_id": "f", "private-key": "private-value"}))
        policy = replace(resolve_tool_run_policy("auto"), stagnant_limit=1)
        plan = await self.request(extra, json.dumps(auto.plan_call(READ)), CALL, policy=policy)
        self.assertEqual((len(self.calls), plan.calls), (2, []))
        self.assertEqual(plan.router, "agent_invalid_plan")

    async def test_invalid_schema_does_not_echo_unknown_key_or_value(self):
        bad = json.dumps(auto.plan_call(READ, {"file_id": "f", "private-key": "private-value"}))
        plan = await self.request(bad, CALL)
        self.assertEqual(len(plan.calls), 1)
        self.assertNotIn("private-", str(self.calls[1]))
        self.assertEqual(repairs(plan.trace_events)[0]["reason"], "invalid_arguments")


class RepairLedgerTests(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    fixture = auto.AutoAgentTest.fixture
    create = auto.AutoAgentTest.create
    call = auto.AutoAgentTest.call
    run_agent = auto.AutoAgentTest.run_agent
    request = AutoDecisionTests.request

    def recorded(self, rid):
        with self.sessions() as db:
            return repairs([json.loads(value) for value in db.scalars(select(ChatRunEvent.event_json)
                .where(ChatRunEvent.run_id == rid).order_by(ChatRunEvent.sequence))])

    async def test_repaired_event_is_persisted_once_not_streamed_twice(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel("前缀" + CALL, CALL, {"action": "finish"})
        result = await self.run_agent(store, model, "请读取工作区文件 notes.txt 的内容，不联网。")
        self.assertEqual(store.attempts_used(), 1)
        self.assertEqual(len(model.calls), 3)
        self.assertNotIn("tool_agent_plan_repair", [event.type for event in result.tool_events])
        store.finish_plan_repair(1, "exhausted")
        self.assertEqual(self.recorded(rid), [dict(type="tool_agent_plan_repair", round=1,
            reason="invalid_json", status=status) for status in ("scheduled", "repaired")])

    async def test_repeated_invalid_feedback_and_replay_do_not_execute_any_tool(self):
        rid, _, store = self.fixture()
        model = auto.ScriptedModel('{"action":"call","extra-secret":"private"}', "前缀" + CALL, "前缀" + CALL)
        await self.run_agent(store, model, "请读取工作区文件 notes.txt 的内容，不联网。")
        self.assertEqual((len(model.calls), store.attempts_used()), (3, 0))
        self.assertNotIn("extra-secret", str(model.calls[1:]))
        self.assertEqual(self.recorded(rid), [dict(type="tool_agent_plan_repair", round=1,
            reason="invalid_plan", status=status) for status in ("scheduled", "exhausted")])
        with self.assertRaises(ChatToolStateUnavailable):
            store.reserve_planning_tokens(1, 100000, round_index=1)
        self.assertEqual(len(self.recorded(rid)), 2)

    async def test_budget_or_revocation_before_repair_never_spends_second_request(self):
        rid, _, store = self.fixture()
        with patch.object(store, "_verify_skill", side_effect=[None, ChatToolStateUnavailable()]):
            with self.assertRaises(ChatToolStateUnavailable):
                await self.request("bad", CALL, persistence=store)
        self.assertEqual(len(self.calls), 1)
        with self.sessions.begin() as db:
            chat = db.get(ChatRun, rid)
            progress = json.loads(chat.tool_progress_json)
            self.assertGreater(progress["planning_tokens"], 0)
            # 剩余额度只允许同样大小的首轮请求，纠正前必须再次检查并拒绝。
            cap = progress["planning_tokens"] * 2
        with patch("app.services.tools.agent_planning.settings", SimpleNamespace(
                   agent_planner_output_token_target=512, agent_planner_total_token_limit=cap)):
            with self.assertRaises(AgentPlanningBudgetExhausted):
                await self.request("bad", CALL, persistence=store)
        self.assertEqual((len(self.calls), self.recorded(rid)), (1, []))

    async def test_transport_failure_during_repair_marks_exhausted_without_another_retry(self):
        rid, _, store = self.fixture()
        plan = await self.request("bad", 503, persistence=store)
        self.assertEqual((len(self.calls), plan.calls, plan.agent_action), (2, [], "clarify"))
        self.assertEqual([e["status"] for e in self.recorded(rid)], ["scheduled", "exhausted"])

    async def test_cancellation_after_reservation_only_records_scheduled(self):
        rid, _, store = self.fixture()
        def cancel():
            raise asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.request("bad", cancel, persistence=store)
        self.assertEqual([e["status"] for e in self.recorded(rid)], ["scheduled"])

    async def test_repair_can_advance_from_json_to_arguments_but_replay_is_rejected(self):
        rid, _, store = self.fixture()
        bad = json.dumps(auto.plan_call(READ, {"file_id": "f", "unknown": "private"}))
        plan = await self.request("bad", bad, CALL, persistence=store)
        self.assertEqual((len(self.calls), len(plan.calls)), (3, 1))
        self.assertNotIn("private", str(self.calls[2]))
        self.assertEqual([item["status"] for item in self.recorded(rid)], ["scheduled", "repaired"])
        with self.assertRaises(ChatToolStateUnavailable):
            store.reserve_planning_tokens(1, 100000, round_index=1)

    async def test_repair_must_not_cycle_back_to_invalid_json(self):
        _, _, store = self.fixture()
        invalid = json.dumps(auto.plan_call(READ, {"unknown": "private"}))
        plan = await self.request("bad", invalid, "bad", CALL, persistence=store)
        self.assertEqual((len(self.calls), plan.calls), (3, []))


class BusyRetryTests(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    fixture = auto.AutoAgentTest.fixture
    create = auto.AutoAgentTest.create
    call = auto.AutoAgentTest.call
    run_agent = auto.AutoAgentTest.run_agent
    expire_and_claim = auto.AutoAgentTest.expire_and_claim
    request = AutoDecisionTests.request
    recorded = RepairLedgerTests.recorded

    def progress(self, rid):
        with self.sessions() as db:
            return json.loads(db.get(ChatRun, rid).tool_progress_json)

    @staticmethod
    def busy(code=503, **headers):
        return httpx.Response(code, headers=headers or {"retry-after": "0"},
                              json={"error": {"message": "private-provider-detail"}})

    async def decide(self, store, *responses, **options):
        return await self.request(*responses, persistence=store,
                                  budget=ToolRunBudget(resolve_tool_run_policy("auto")), **options)

    async def test_low_effort_retry_reuses_request_and_full_charge(self):
        rid, _, store = self.fixture()
        runtime = thinking_runtime()
        await self.decide(store, self.busy(), CALL, runtime=runtime)
        first, second = self.calls
        self.assertEqual(first, second)
        self.assertEqual(first["reasoning_effort"], "low")
        self.assertEqual(self.progress(rid)["planning_tokens"], 2 * (runtime.diagnostics["planner_input_tokens"] + 4096))

    async def test_retry_keeps_complete_previous_task_before_optional_thinking(self):
        _, _, store = self.fixture()
        runtime = thinking_runtime(max_input_tokens=8192, previous_turn=object())
        query = "根据工作区文件核对内容"
        history = [dict(role="user", content=query), dict(role="assistant", content="请补充。")]
        prior = dict(action="clarify", tools=[], steps=[], pending=[])

        def count(messages, **kwargs):
            # 历史完整可见，但关联提示只有回退到普通预留才装得下。
            return 5000 if "previous_task" in json.loads(messages[-1]["content"]) else 1500

        with patch("app.services.tools.previous_turn.pending_reads", return_value=([], {"previous_task": prior})), \
                patch.object(agent_planning.TokenizerEstimator, "estimate_messages_tokens", side_effect=count):
            await self.decide(store, self.busy(), CALL, runtime=runtime, task=query, history=history)
        first, retry = self.calls
        self.assertEqual(first, retry)
        self.assertEqual(first["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", first)
        data = json.loads(first["messages"][-1]["content"])
        self.assertEqual(data["history"], history)
        self.assertEqual(data["previous_task"]["newly_disclosed"], [READ])

    async def test_busy_json_retries_once_with_same_payload_and_double_charge(self):
        rid, _, store = self.fixture()
        charges = []
        def success():
            charges.append(self.progress(rid)["planning_tokens"])
            return CALL
        def busy():
            charges.append(self.progress(rid)["planning_tokens"])
            return self.busy(429)
        plan = await self.decide(store, busy, success)
        self.assertGreater(charges[0], 0)
        self.assertEqual(charges[1], 2 * charges[0])
        with self.sessions() as db:
            self.assertEqual(db.get(ChatRun, rid).model_attempts, 0)
            retries = [item for item in map(json.loads, db.scalars(select(ChatRunEvent.event_json)
                       .where(ChatRunEvent.run_id == rid))) if item.get("type") == "provider_retry"]
        self.assertEqual(retries, [dict(type="provider_retry", reason="provider_busy", stage="planning",
                                       round=1, delay_seconds=0)])
        with self.assertRaises(ChatToolStateUnavailable):
            store.check_planning_retry(1, charges[1], disclosures=[])
        self.assertEqual((len(self.calls), len(plan.calls)), (2, 1))
        self.assertEqual(self.calls[0], self.calls[1])
        progress = self.progress(rid)
        self.assertEqual(progress["planning_tokens"], self.state["agent_state"]["planning_tokens"])
        self.assertNotIn("private-provider-detail", str(progress) + str(plan.trace_events))
        self.assertEqual(self.recorded(rid), [])

    async def test_native_protocol_retries_once_across_fallback_and_repair(self):
        rid, _, store = self.fixture()
        plan = await self.decide(store, self.busy(500), 400, "bad", self.busy(), CALL, native_mode=True)
        self.assertEqual((len(self.calls), plan.calls), (4, []))
        self.assertIn("tools", self.calls[0])
        self.assertEqual(self.calls[0], self.calls[1])
        self.assertNotIn("tools", self.calls[2])
        self.assertEqual([e["status"] for e in self.recorded(rid)], ["scheduled", "exhausted"])

    async def test_busy_during_repair_preserves_stage_and_does_not_reset_it(self):
        rid, _, store = self.fixture()
        plan = await self.decide(store, "bad", self.busy(), "bad", CALL)
        self.assertEqual((len(self.calls), plan.calls), (3, []))
        self.assertEqual(self.calls[1], self.calls[2])
        self.assertEqual([e["status"] for e in self.recorded(rid)], ["scheduled", "exhausted"])

    async def test_worker_planning_and_final_answer_have_separate_sdk_attempts(self):
        from app.services.chat_execution_service import ChatExecutionService
        from app.services.chat_run_worker import ChatRunWorker
        from app.services.chat_tool_runtime import current_tool_persistence

        rid = self.create(tool_run_mode="auto")
        final_calls = []

        async def prepare(service, data):
            decision = await self.decide(current_tool_persistence.get(), self.busy(), '{"action":"finish"}')
            self.assertEqual(decision.agent_action, "finish")
            return await original(service, data)

        async def respond(_, request):
            final_calls.append(json.loads(request.content))
            if len(final_calls) == 1:
                return self.busy()
            frame = {"choices": [{"index": 0, "delta": {"content": "完成"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode())

        with chat.ChatRunTest.fake_prepare(self) as original, patch.object(
                ChatExecutionService, "prepare_existing_turn_execution", prepare), patch.object(
                httpx.AsyncHTTPTransport, "handle_async_request", respond):
            await ChatRunWorker(session_factory=self.sessions).run_once()
        snap = chat.ChatRunTest.snapshot(self, rid)
        self.assertEqual((snap["status"], snap["model_attempts"]), ("succeeded", 2))
        self.assertEqual((len(self.calls), len(final_calls)), (2, 2))
        retries = [e for e in chat.ChatRunTest.events(self, rid) if e["type"] == "provider_retry"]
        self.assertEqual([(e.get("stage"), e.get("attempt")) for e in retries], [("planning", None), (None, 2)])

    async def test_worker_graph_does_not_repeat_tool_after_busy_next_decision(self):
        rid, _, store = self.fixture()
        def busy(_):
            raise chat.ChatRunTest.busy()
        model = auto.ScriptedModel(CALL, busy, {"action": "finish"})
        result = await self.run_agent(store, model, "读取 notes.txt。")
        self.assertEqual((len(model.calls), store.attempts_used()), (3, 1))
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        self.assertEqual(self.progress(rid)["planning_busy_round"], 2)

    async def test_backoff_cancelled_before_send_does_not_reopen_on_takeover(self):
        rid, _, store = self.fixture()
        async def cancel(seconds):
            self.assertEqual(seconds, 0.25)
            self.assertEqual(self.progress(rid)["planning_busy_round"], 1)
            raise asyncio.CancelledError
        with patch.object(agent_planning, "asyncio", SimpleNamespace(sleep=cancel, to_thread=asyncio.to_thread)):
            with self.assertRaises(asyncio.CancelledError):
                await self.decide(store, self.busy(**{"Retry-After-Ms": "250"}), CALL)
        self.assertEqual(len(self.calls), 1)
        resumed = self.expire_and_claim(rid)
        with self.assertRaises(ChatToolStateUnavailable):
            resumed.check_planning_retry(1, self.progress(rid)["planning_tokens"], disclosures=[])
        with self.assertRaises(ChatToolStateUnavailable):
            await self.decide(resumed, CALL)
        self.assertEqual(self.calls, [])

    async def test_live_lease_required_after_backoff(self):
        rid, _, store = self.fixture()
        async def cancel(_):
            with self.sessions.begin() as db:
                db.get(ChatRun, rid).status = "cancel_requested"
        with patch.object(agent_planning, "asyncio", SimpleNamespace(sleep=cancel, to_thread=asyncio.to_thread)):
            with self.assertRaises(ChatLeaseLost):
                await self.decide(store, self.busy(), CALL)
        self.assertEqual(len(self.calls), 1)

    async def test_file_changed_during_wait_cannot_be_sent_a_second_time(self):
        from app.models.project_file import ProjectFile
        _, _, store = self.fixture()

        def busy(_):
            with self.sessions.begin() as db:
                db.get(ProjectFile, "f").parsed_text = "替换后的新正文"
            raise chat.ChatRunTest.busy()

        model = auto.ScriptedModel(CALL, busy, {"action": "finish"})
        with self.assertRaises(ChatToolStateUnavailable) as caught:
            await self.run_agent(store, model, "读取 notes.txt。")
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual((len(model.calls), store.attempts_used()), (2, 1))

    async def test_revoke_after_reservation_blocks_retry(self):
        _, _, store = self.fixture()
        with patch.object(store, "_verify_skill", side_effect=[None, None, ChatToolStateUnavailable()]):
            with self.assertRaises(ChatToolStateUnavailable):
                await self.decide(store, self.busy(), CALL)
        self.assertEqual(len(self.calls), 1)

    async def test_never_wait_when_disabled_unavailable_or_not_enough_time(self):
        rid, _, store = self.fixture()
        for response in (self.busy(403), self.busy(502), self.busy(**{"x-should-retry": "false"}),
                         self.busy(**{"Retry-After": "15"})):
            plan = await self.decide(store, response, CALL)
            self.assertEqual((len(self.calls), plan.agent_action), (1, "clarify"))
        with patch.object(agent_planning, "settings", replace(agent_planning.settings, auto_planner_busy_retry=False)):
            await self.decide(store, self.busy(), CALL)
        self.assertEqual(len(self.calls), 1)
        budget = ToolRunBudget(replace(resolve_tool_run_policy("auto"), target_wall_clock_seconds=2))
        await self.request(self.busy(**{"Retry-After": "3"}), CALL, persistence=store, budget=budget)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("planning_busy_round", self.progress(rid))

    async def test_cumulative_token_budget_must_cover_second_request(self):
        rid, _, store = self.fixture()
        await self.decide(store, CALL)
        first = self.progress(rid)["planning_tokens"]
        with patch.object(agent_planning, "settings", replace(agent_planning.settings,
                          agent_planner_total_token_limit=first * 2 + 200)):
            with self.assertRaises(AgentPlanningBudgetExhausted):
                await self.decide(store, self.busy(), CALL)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("planning_busy_round", self.progress(rid))
