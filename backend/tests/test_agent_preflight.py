"""Auto 业务变更前置条件、回执与工作流的联合验证。"""

import json
import unittest
from types import SimpleNamespace

from app.services.tokenizer_service import TokenizerEstimator
from app.services.tools import runtime_codec, task_progress
from app.services.tools.agent_planning import (
    _checked_plan, _messages, _native_decision, _native_request, prepare_observations,
)
from app.services.tools.catalog import ToolCatalog
from app.services.tools.plan_input import AgentDecisionInput
from app.services.tools.planner import LLMToolPlanner, PlannerRuntime
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.schemas import ToolCallResult, ToolDefinition
from app.services.tools.validation import ToolSchemaValidationError
from app.services.tools.workflow import ToolRunCallLedger, ToolWorkflowService
from backend.tests.test_tool_workflow import (
    ApprovalDraftExecutor, FakeWorkflowExecutor, FailingFirstExecutor, StructuredBindingExecutor,
)


def call(key, value, **fields):
    return dict(tool_key=key, arguments={"item": value}, **fields)


class PreflightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        schema = dict(type="object", properties={"item": {"type": "string"}}, required=["item"],
                      additionalProperties=False)
        catalog = ToolCatalog()
        # 宿主只在本地内存中操作，候选工具的业务效果依旧有读写之分。
        catalog._definitions = {key: ToolDefinition(key, "local", "example", key, key, input_schema=schema,
                                adapter={"auth_type": "none"}) for key in ("peek", "apply")}
        self.tools = [dict(tool_key=k, description=k, input_schema=schema, read_only=k == "peek")
                      for k in catalog._definitions]
        self.planner = LLMToolPlanner(catalog=catalog)
        service = SimpleNamespace(registry=catalog, run_policy=resolve_tool_run_policy("auto"))
        self.context = SimpleNamespace(query="处理项目", recent_messages=[], skill_context=None, service=service)
        self.state = dict(agent_state={}, sources=[], observations=[], round_index=1, routed_query=self.context.query,
                          call_ledger=ToolRunCallLedger())

    def plan(self, *calls, check=None, allowed=None):
        data = AgentDecisionInput(action="call", calls=list(calls), preflight=check)
        return _checked_plan(self.planner, data, allowed or {"peek", "apply"}, self.tools, self.state, self.context)

    async def execute(self, plan, executor):
        service = ToolWorkflowService(executor=executor, registry=self.planner.catalog)
        options = dict(plan=plan, query=self.context.query, call_ledger=self.state["call_ledger"])
        wave = service.start_round(**options, max_parallel_calls=2)
        while wave["pending"]:
            await service.run_wave(wave, **options, deadline=None, dispatch=lambda step: lambda: executor.execute(step))
        return service.finish_round(wave, plan).step_outcomes

    def test_discovery_and_native_schema_only_when_applicable(self):
        runtime = PlannerRuntime("openai-compatible", "https://api.openai.com/v1", None, "test")
        observation = prepare_observations(self.state, self.context)
        tokenizer = TokenizerEstimator()
        for tools in (self.tools, self.tools[:1]):
            aliases, native = _native_request(runtime, tools)
            self.assertEqual(len(aliases), len(tools))
            schema = native[0]["function"]["parameters"]
            self.assertEqual("preflight" in schema["properties"], len(tools) == 2)
            for discoverable in (True, False):
                messages, size, _ = _messages(self.state, self.context, tools, observation, tokenizer, 8192, "",
                                              runtime=runtime, schema_chars=len(json.dumps(native)),
                                              discoverable=discoverable)
                system = messages[0]["content"]
                payload = json.loads(messages[-1]["content"])
                self.assertLessEqual(size, 8192)
                if len(tools) == 2:
                    self.assertIn("agent_control", system)
                    self.assertEqual("discover" in system, discoverable)
                    self.assertIn("next_step", payload)
                else:
                    self.assertNotIn("preflight", system)
                    self.assertNotIn("next_step", payload)

    def test_history_is_role_separated_and_previous_decision_not_reused(self):
        self.context.recent_messages = [dict(role="user", content="原请求"), dict(role="assistant", content="clarify")]
        observation = prepare_observations(self.state, self.context)

        def render(tools, prior=None):
            messages, _, _ = _messages(self.state, self.context, tools, observation,
                                       TokenizerEstimator(), 8192, "", prior_turn=prior)
            return messages[0]["content"], json.loads(messages[-1]["content"])

        system, payload = render(self.tools)
        self.assertEqual(payload["history"], self.context.recent_messages)
        self.assertIn("补充参数要与原请求合并", payload["next_step"])
        self.assertNotIn("prior_turn", payload)
        self.assertNotIn("未完成的原请求", system)
        prior = dict(awaiting_input=True, steps=[])
        system, payload = render(self.tools[:1], prior)
        self.assertIn("未完成的原请求", system)
        self.assertIn("句末标点", system)
        self.assertEqual(payload["prior_turn"], prior)
        for field in (dict(tool_key="apply", argument="item"), dict(tool_key="peek", argument="withdrawn")):
            _, payload = render(self.tools[:1], dict(prior, clarification=field))
            self.assertNotIn("prior_turn", payload)
        self.context.recent_messages[-1]["content"] = "很长的回答。" * 2200
        for tools, marker in ((self.tools, None), (self.tools[:1], prior)):
            system, payload = render(tools, marker)
            self.assertNotIn("history", payload)
            self.assertNotIn("prior_turn", payload)
            self.assertNotIn("未完成的原请求", system)
            self.assertNotIn("补充参数要与原请求合并", payload.get("next_step", ""))

    def test_business_repair_hints_require_visible_platform_feedback(self):
        def hint(kind="tool_quality_feedback", category="business_rejected_no_effect", tool="apply", outcome="failed"):
            self.state["observations"] = [dict(source_type=kind, error_category=category, tool_key=tool,
                                                outcome=outcome, quality_status="not_applicable", next_action="block")]
            observation = prepare_observations(self.state, self.context)
            messages, _, _ = _messages(self.state, self.context, self.tools, observation, TokenizerEstimator(), 8192, "")
            return json.loads(messages[-1]["content"])["next_step"]

        self.assertIn("未生效", hint())
        self.assertIn("不能视为成功或重发", hint(category="side_effect_unknown"))
        self.assertNotIn("未生效", hint(kind="tool_error_feedback"))
        self.assertNotIn("未生效", hint(tool="hidden"))
        self.assertNotIn("未生效", hint(outcome="succeeded"))

    def test_pending_targets_are_optional_and_consumed_only_by_matching_valid_calls(self):
        observation = prepare_observations(self.state, self.context)

        def prompt(tools, limit=8192):
            messages, size, _ = _messages(self.state, self.context, tools, observation,
                                          TokenizerEstimator(), limit, "")
            return json.loads(messages[-1]["content"]), size

        base, limit = prompt(self.tools)
        self.plan(call("peek", "x"), check=dict(missing="lookup", targets=["peek", "apply", "apply"]))
        self.assertEqual(prompt(self.tools)[0]["pending_targets"]["tools"], ["apply"])
        self.assertNotIn("pending_targets", prompt(self.tools[:1])[0])
        self.assertEqual(prompt(self.tools, limit)[0], base)
        with self.assertRaises(ToolSchemaValidationError):
            self.plan(call("apply", 123), check=dict(missing="none", targets=["peek"]))
        self.assertEqual(self.state["agent_state"]["pending_targets"], ["apply"])
        self.plan(call("apply", "x"), check=dict(missing="none", targets=["apply", "peek"]))
        self.assertEqual(prompt(self.tools)[0]["pending_targets"]["tools"], ["peek"])
        self.plan(call("peek", "y"))
        self.assertNotIn("pending_targets", prompt(self.tools)[0])

    def test_clarification_can_only_name_a_disclosed_non_secret_input(self):
        field = {"tool_key": "peek", "argument": "item"}
        self.tools[0]["input_schema"]["properties"]["api_key"] = {"type": "string"}

        def check(value, action="clarify"):
            decision = AgentDecisionInput(action=action, clarification=value)
            return _checked_plan(self.planner, decision, {"peek"}, self.tools[:1], self.state, self.context)

        self.assertFalse(check(field).calls)
        self.assertEqual(self.state["agent_state"]["clarification"], field)
        for value in (dict(field, tool_key="hidden"), dict(field, argument="absent"), dict(field, argument="api_key")):
            with self.assertRaises(ToolSchemaValidationError):
                check(value)
        with self.assertRaises(ToolSchemaValidationError):
            check(field, "finish")
        with self.assertRaises(ValueError):
            check(dict(field, value="private"))
        other = dict(field, argument="unit")
        self.tools[0]["input_schema"]["properties"]["unit"] = {"type": "string"}
        check(other)
        self.assertEqual(self.state["agent_state"]["clarification"], other)
        with self.assertRaises(ValueError):
            check([field, other])
        check(None)
        self.assertNotIn("clarification", self.state["agent_state"])

    def test_previous_task_requires_complete_pair_and_spare_budget(self):
        summary = dict(action="clarify", steps=[], pending=[], tools=["peek"],
                       clarification=dict(tool_key="peek", argument="item"))
        history = [dict(role="user", content="原请求"), dict(role="assistant", content="请提供标识。")]
        observation = prepare_observations(self.state, self.context)

        def render(rows, previous=None, limit=8192):
            self.context.recent_messages = rows
            messages, size, _ = _messages(self.state, self.context, self.tools, observation,
                                          TokenizerEstimator(), limit, "", previous_task=previous)
            return json.loads(messages[-1]["content"]), size

        baseline, size = render(history)
        self.assertEqual(render(history, summary, size)[0], baseline)
        self.assertNotIn("previous_task", render(history[:1], summary)[0])
        payload = render(history, summary)[0]
        self.assertNotIn("prior_turn", payload)
        self.assertEqual(payload["previous_task"]["clarification"], summary["clarification"])
        self.assertNotIn("previous_task", render(history, dict(summary, steps=None))[0])
        self.assertNotIn("previous_task", render(history, dict(summary, pending=None))[0])

    def test_new_tools_only_restart_an_exact_request_without_previous_steps(self):
        history = [dict(role="user", content=self.context.query), dict(role="assistant", content="finish")]
        previous = dict(action="finish", tools=["peek"], steps=[], pending=[])
        observation = prepare_observations(self.state, self.context)

        def render(summary=previous, rows=history, tools=None, limit=8192):
            self.context.recent_messages = rows
            result, size, _ = _messages(self.state, self.context, tools or self.tools,
                                         observation,
                                         TokenizerEstimator(), limit, "", previous_task=summary)
            return json.loads(result[-1]["content"]), size

        prompt, size = render()
        self.assertEqual(prompt["previous_task"]["newly_disclosed"], ["apply"])
        self.assertIn("重新规划", prompt["next_step"])
        self.assertNotIn("previous_task", render(limit=size - 1)[0])
        self.assertNotIn("previous_task", render(tools=self.tools[:1])[0])
        self.assertNotIn("previous_task", render(rows=[])[0])
        self.assertNotIn("previous_task", render(rows=history[:1])[0])
        changed = [dict(history[0], content=self.context.query + "！"), history[1]]
        self.assertNotIn("previous_task", render(rows=changed)[0])
        done = dict(tool_key="hidden", count=1, status="returned")
        carried, _ = render(dict(previous, tools=["hidden", "peek"], steps=[done]))
        self.assertIn("勿重复操作", carried["next_step"])
        self.assertNotIn("重新规划", carried["next_step"])
        self.assertNotIn("hidden", json.dumps(carried))

        self.plan(call("peek", "x"), check=dict(missing="lookup", targets=["peek", "apply"]))
        self.state["round_index"] += 1
        self.state["agent_state"]["step_status"] = [dict(done, tool_key="peek")]
        self.assertNotIn("推进原目标", render()[0]["next_step"])
        self.state["agent_state"].update(settled_batches=1, step_refs={"1": dict(batch=1, tool_key="peek", write=False)})
        observation["observations"] = [dict(ref=1, observation_kind="tool_evidence_projection",
                                            metadata=dict(tool_key="peek", item="x"))]
        following, _ = render()
        self.assertNotIn("previous_task", following)
        self.assertIn("推进原目标", following["next_step"])
        self.assertEqual(following["pending_targets"]["tools"], ["apply"])
        self.state["agent_state"]["last_change_batch"] = 1
        self.assertNotIn("推进原目标", render()[0]["next_step"])

    def test_non_call_actions_with_writable_candidates(self):
        for action in ("finish", "clarify", "discover"):
            plan = _checked_plan(self.planner, AgentDecisionInput(action=action), {"peek", "apply"},
                                 self.tools, self.state, self.context)
            self.assertFalse(plan.calls)
            self.assertFalse(plan.agent_write_keys)
            self.assertEqual(plan.agent_action, action)

    def test_stop_before_preparation_and_allow_lookup_only(self):
        for missing in ("capability", "user"):
            with self.subTest(missing=missing), self.assertRaises(ToolSchemaValidationError):
                self.plan(call("peek", "x"), check=dict(missing=missing))
        with self.assertRaisesRegex(ToolSchemaValidationError, "discover"):
            self.plan(call("apply", "x"), check=dict(missing="none", targets=["hidden"]))
        lookup = dict(missing="lookup", targets=["apply"])
        with self.assertRaisesRegex(ToolSchemaValidationError, "只读"):
            self.plan(call("peek", "x"), call("apply", "x"), check=lookup)
        plan = self.plan(call("peek", "x"), call("peek", "y"), check=lookup)
        self.assertTrue(all(c.can_parallel and not c.depends_on for c in plan.calls))

    def test_whole_batch_still_checks_permission_schema_and_cycles(self):
        with self.assertRaises(ToolSchemaValidationError):
            self.plan(call("apply", "x"), allowed={"peek"})
        with self.assertRaises(ToolSchemaValidationError):
            self.plan(call("apply", "x"), dict(tool_key="apply", arguments={}))
        with self.assertRaises(ToolSchemaValidationError):
            self.plan(call("peek", "x", id="r", depends_on=["w"]), call("apply", "x", id="w"),
                      check=dict(missing="none", ordered=True))

    async def test_native_control_and_legacy_aliases_block_after_failure(self):
        aliases = {"a": self.tools[0], "b": self.tools[1]}
        raw = dict(action="call", calls=[call("peek", "x", id="first"), call("apply", "x")],
                   preflight=dict(missing="none", ordered=True))
        for batch in ([("c", "agent_control", json.dumps(raw))],
                      [("first", "a", '{"item":"x"}'), ("next", "b", '{"item":"x"}')]):
            with self.subTest(batch=batch):
                self.state["call_ledger"] = ToolRunCallLedger()
                decision = _native_decision("", batch, aliases)
                plan = self.plan(*decision["calls"], check=decision.get("preflight"))
                self.assertEqual(plan.calls[1].depends_on, ["first"])
                executor = FailingFirstExecutor()
                steps = await self.execute(plan, executor)
                self.assertEqual(len(executor.calls), 1)
                self.assertEqual([s.execution_status for s in steps], ["failed", "blocked"])
                self.assertFalse(self.state["call_ledger"].returned_writes({"apply"}))

    async def test_return_survives_checkpoint_without_excerpt_replay_or_argument_disclosure(self):
        executor = FakeWorkflowExecutor()
        original = call("apply", "private-value")
        plan = self.plan(original)
        replay = self.plan(original)
        outcomes = await self.execute(plan, executor)
        task_progress.settle_steps(self.state["agent_state"], outcomes, write_keys=plan.agent_write_keys)
        snapshot = runtime_codec.dumps(self.state["call_ledger"])
        self.assertNotIn("private-value", snapshot)
        self.state["call_ledger"] = runtime_codec.loads(snapshot)
        observation = prepare_observations(self.state, self.context)
        messages, *_ = _messages(self.state, self.context, self.tools, observation, TokenizerEstimator(), 8192, "")
        self.assertNotIn("private-value", str(messages))
        self.assertEqual(json.loads(messages[-1]["content"])["execution"]["returned_writes"],
                         [{"tool_key": "apply", "receipt": 1}])
        self.assertFalse(self.state["call_ledger"].returned_writes({"peek"}))
        await self.execute(self.plan(call("peek", "x")), executor)
        with self.assertRaisesRegex(ToolSchemaValidationError, "已返回"):
            self.plan(original)
        messages, *_ = _messages(self.state, self.context, self.tools, observation, TokenizerEstimator(), 8192, "")
        self.assertEqual(json.loads(messages[-1]["content"])["pending_targets"]["steps"][0]["rejected"], 1)
        self.assertNotIn("private-value", str(messages))
        self.assertEqual((await self.execute(replay, executor))[0].error_category, "already_returned")
        for step in (self.plan(original, check=dict(missing="none", repeat_of=1)), self.plan(call("apply", "y"))):
            await self.execute(step, executor)
        await self.execute(self.plan(original), executor)
        self.assertEqual(len(executor.calls), 5)

    async def test_approval_is_not_a_completed_write_and_never_unlocked_by_repeat(self):
        executor = ApprovalDraftExecutor()
        first = (await self.execute(self.plan(call("apply", "x")), executor))[0]
        self.assertEqual(first.execution_status, "waiting_approval")
        self.assertFalse(self.state["call_ledger"].returned_writes({"apply"}))
        with self.assertRaisesRegex(ToolSchemaValidationError, "回执"):
            self.plan(call("apply", "x"), check=dict(missing="none", repeat_of=1))
        again = self.plan(call("apply", "x"))
        self.assertEqual((await self.execute(again, executor))[0].error_category, "duplicate_across_run")
        self.assertEqual(len(executor.calls), 1)

    def test_reject_broken_graph_before_independent_change_and_guessed_receipts(self):
        for steps in ([call("peek", "x", id="a", depends_on=["b"])],
                      [call("peek", "x", id="a"), call("peek", "y", id="a")],
                      [call("peek", "x", id="a", depends_on=["b"]), call("peek", "y", id="b", depends_on=["a"])]):
            with self.subTest(steps=steps), self.assertRaises(ToolSchemaValidationError):
                self.plan(call("apply", "first"), *steps, check=dict(missing="none"))
        with self.assertRaisesRegex(ToolSchemaValidationError, "回执"):
            self.plan(call("apply", "x"), call("apply", "x"), check=dict(missing="none", repeat_of=1))

    def test_old_checkpoint_defaults_and_late_budget_reduction(self):
        plan = self.plan(call("apply", "first"), call("apply", "second"))
        ledger = self.state["call_ledger"]
        old = runtime_codec.encode(plan)
        for key in ("agent_write_keys", "agent_repeat_of"):
            del old["fields"][key]
        self.assertFalse(runtime_codec.decode(old).agent_write_keys)
        old = runtime_codec.encode(ledger)
        del old["fields"]["_returned_writes"]
        self.assertFalse(runtime_codec.decode(old).returned_writes({"apply"}))
        workflow = ToolWorkflowService(executor=FakeWorkflowExecutor(), registry=self.planner.catalog)
        wave = workflow.start_round(plan=plan, query=self.context.query, call_ledger=ledger, max_tool_calls=1)
        self.assertFalse(wave["pending"])
        self.assertEqual([s.error_category for s in wave["result"].step_outcomes], ["tool_call_budget_exceeded"] * 2)

    async def test_result_binding_uses_resolved_arguments_for_replay(self):
        executor = StructuredBindingExecutor()
        first = call("peek", "address", id="geo")
        second = dict(tool_key="apply", depends_on=["geo"], result_bindings=[dict(source_call_id="geo",
                      source_path="/sources/0/metadata/raw/geocodes/0/location", target_argument="item")])
        plan = self.plan(first, second)
        self.assertTrue((await self.execute(plan, executor))[-1].unlocks_strict_dependents)
        self.assertEqual(executor.calls[-1].arguments, {"item": "114.0579,22.5431"})
        replay = await self.execute(self.plan(first, second), executor)
        self.assertEqual(replay[-1].error_category, "already_returned")
        self.assertEqual(len(executor.calls), 3)

    async def test_retryable_failure_can_recover_and_valid_empty_answer_is_not_reissued(self):
        class Recovering(FakeWorkflowExecutor):
            async def execute(self, step):
                self.calls.append(step)
                if len(self.calls) == 1:
                    return ToolCallResult(call=step, status="failed", sources=[], elapsed_ms=1, retryable=True), []
                return ToolCallResult(call=step, status="success", sources=[], elapsed_ms=1,
                                      quality_status="valid", result_semantics="empty_answer"), []

        executor = Recovering()
        step = call("apply", "x")
        self.assertTrue((await self.execute(self.plan(step), executor))[0].retryable)
        self.assertTrue((await self.execute(self.plan(step), executor))[0].unlocks_strict_dependents)
        with self.assertRaisesRegex(ToolSchemaValidationError, "已返回"):
            self.plan(step)
        self.assertEqual(len(executor.calls), 2)
