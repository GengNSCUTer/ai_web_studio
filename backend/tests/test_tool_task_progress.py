"""同轮工具结算与相邻用户请求之间的最小状态投影。"""

from dataclasses import replace
import json
import unittest
from types import SimpleNamespace

from app.services.external_context_service import ExternalContextService
from app.services.tools import runtime_codec
from app.services.tools.schemas import ExternalSource, ToolTraceEvent
from app.services.tools.task_progress import (
    observation_timing, previous_hint, progress_hint, remember_targets, repeated_request, settle_steps, turn_summary,
    write_notice,
)
from app.services.tools.workflow import ToolStepOutcome


def outcome(key="apply", fingerprint="private-a", status="failed", error="", quality="not_applicable"):
    return ToolStepOutcome("internal", key, "内部名称", status, quality, (), error, "continue",
                           (), False, fingerprint, 0)


def returned(key="apply", fingerprint="private-a"):
    return outcome(key, fingerprint, status="succeeded", quality="valid")


class TaskProgressTests(unittest.TestCase):
    def setUp(self):
        self.tools = [dict(tool_key=key, input_schema={"properties": {"item": {}, "api_key": {}}})
                      for key in ("apply", "peek")]
        self.visible = {"apply", "peek"}

    def test_unrelated_receipt_does_not_erase_blocked_or_failed_targets(self):
        agent = {}
        remember_targets(agent, ["peek", "apply"], [SimpleNamespace(tool_key="peek")])
        remember_targets(agent, [], [SimpleNamespace(tool_key="peek")])
        self.assertEqual(agent["pending_targets"], ["apply"])
        remember_targets(agent, [], [SimpleNamespace(tool_key="apply")])
        settle_steps(agent, [outcome(), outcome(fingerprint="private-b", status="blocked")])
        agent = runtime_codec.loads(runtime_codec.dumps(agent))
        settle_steps(agent, [returned("peek"), returned(fingerprint="private-c")])
        progress = progress_hint(agent, self.visible)
        self.assertEqual(progress["tools"], [])
        self.assertEqual([r["status"] for r in progress["steps"]][:2], ["failed", "blocked"])
        self.assertNotIn("private", json.dumps(progress))
        self.assertIsNone(progress_hint(agent, {"peek"}))
        settle_steps(agent, [returned(), returned(fingerprint="private-b")])
        self.assertIsNone(progress_hint(agent, self.visible))
        remember_targets(agent, ["apply"], [SimpleNamespace(tool_key="peek")])
        self.assertEqual(progress_hint(agent, self.visible)["tools"], ["apply"])

    def test_unknown_or_unbound_fingerprint_does_not_resolve_and_wait_uses_own_receipt(self):
        for fingerprint in ("", "private-a"):
            agent = {}
            settle_steps(agent, [outcome(fingerprint=fingerprint, status="blocked")],
                         calls=[SimpleNamespace(call_id="internal", result_bindings=[object()])])
            settle_steps(agent, [returned(fingerprint=fingerprint)])
            self.assertEqual(progress_hint(agent, self.visible)["steps"][0]["status"], "blocked")
        agent = {}
        settle_steps(agent, [outcome(status="waiting_approval")])
        self.assertIsNone(progress_hint(agent, self.visible))

    def test_success_then_duplicates_or_later_failure(self):
        agent = {}
        settle_steps(agent, [returned()])
        for reason in ("already_returned", "duplicate_across_run", "duplicate_within_plan"):
            settle_steps(agent, [outcome(status="blocked", error=reason)])
        self.assertEqual(progress_hint(agent, self.visible)["steps"],
                         [dict(tool_key="apply", status="returned", count=1, rejected=3)])
        self.assertIsNone(turn_summary(agent, "finish", self.tools))
        settle_steps(agent, [outcome()])
        self.assertEqual([r["status"] for r in progress_hint(agent, self.visible)["steps"]], ["failed", "returned"])
        settle_steps(agent, [outcome(status="succeeded", quality="uncertain")])
        self.assertEqual(progress_hint(agent, self.visible)["steps"][0]["status"], "unverified")
        settle_steps(agent, [returned()])
        self.assertIsNone(progress_hint(agent, self.visible))

    def test_summary_is_not_an_authorization_or_a_value_store(self):
        agent = dict(clarification={"tool_key": "peek", "argument": "item"})
        settle_steps(agent, [outcome()])
        summary = turn_summary(agent, "clarify", self.tools)
        self.assertNotIn("private", json.dumps(summary))
        hint = previous_hint(summary, self.tools[:1])
        self.assertNotIn("peek", json.dumps(hint))
        self.assertNotIn("clarification", hint)
        self.assertEqual(previous_hint(summary, self.tools)["clarification"], agent["clarification"])
        for key in ("steps", "pending", "tools"):
            for invalid in (None, "bad", {}, [None]):
                self.assertIsNone(previous_hint({**summary, key: invalid}, self.tools))
        self.assertIsNone(previous_hint({**summary, "clarification": {"argument": "item", "value": "secret"}},
                                        self.tools))

    def test_rejection_history_is_per_target_and_survives_unrelated_changes(self):
        agent = {}
        reject = outcome(error="business_rejected_no_effect")
        for _ in range(2):
            settle_steps(agent, [reject], write_keys=("apply",))
        settle_steps(agent, [outcome(status="blocked", error="duplicate_across_run")], write_keys=("apply",))
        settle_steps(agent, [outcome(fingerprint="private-b", error="precondition_unmet")], write_keys=("apply",))
        agent = runtime_codec.loads(runtime_codec.dumps(agent))
        settle_steps(agent, [returned(fingerprint="private-c")], write_keys=("apply",))
        settle_steps(agent, [returned("peek")])
        rows = progress_hint(agent, self.visible)["steps"]
        self.assertEqual(rows[0]["failures"], {"business_rejected_no_effect": 2})
        self.assertEqual(rows[0]["rejected"], 1)
        self.assertEqual(rows[1]["failures"], {"precondition_unmet": 1})
        self.assertEqual([row["timing"] for row in rows[2:]], ["write_receipt", "later_read"])
        self.assertTrue(write_notice(agent))
        settle_steps(agent, [returned()], write_keys=("apply",))
        left = progress_hint(agent, self.visible)["steps"]
        self.assertEqual([r["failures"] for r in left if r.get("failures")], [{"precondition_unmet": 1}])
        settle_steps(agent, [returned(fingerprint="private-b")], write_keys=("apply",))
        self.assertIsNone(progress_hint(agent, self.visible))
        self.assertFalse(write_notice(agent))

    def test_unknown_effect_takes_precedence_and_never_carries_unsafe_fields(self):
        agent = {}
        settle_steps(agent, [outcome("peek", error="private-error")])
        self.assertFalse(write_notice(agent))
        for error in ("side_effect_unknown", "dependency_not_succeeded", "private-text"):
            settle_steps(agent, [outcome(error=error)], write_keys=("apply",))
        self.assertIn("影响未知", write_notice(agent))
        summary = turn_summary(agent, "finish", self.tools)
        payload = previous_hint(summary, self.tools)
        self.assertNotIn("private", json.dumps(payload))
        self.assertIn("side_effect_unknown", payload["steps"][1]["failures"])
        self.assertNotIn("side_effect_unknown", json.dumps(previous_hint(summary, self.tools[1:])))
        for bad in ({"failures": {"side_effect_unknown": "private"}}, {"failures": {"danger": 1}},
                    {"failures": None}, {"rejected": -1}, {"timing": "other"}, {"fingerprint": "no"}):
            malformed = dict(summary, steps=[dict(summary["steps"][0], **bad)])
            self.assertIsNone(previous_hint(malformed, self.tools))

    def test_merge_reuse_and_same_wave_do_not_fabricate_a_later_read(self):
        agent, sources = {}, []

        def source(call):
            return ExternalSource("record", "example", "title", "body", url="https://example.invalid/" + call,
                                  metadata={"tool_key": "peek", "call_id": call})

        def batch(*ids):
            return ToolTraceEvent("tool_workflow_batch", dict(call_ids=list(ids)))

        first = source("reused")
        sources.append(first)
        settle_steps(agent, [replace(returned("peek"), call_id="reused")], sources=sources, incoming=[first])
        second, later = source("parallel"), source("later")
        sources.extend([second, later])
        settle_steps(agent, [returned(), replace(returned("peek", "b"), call_id="parallel"),
                             replace(returned("peek", "c"), call_id="later")], write_keys=("apply",),
                     sources=sources, incoming=[second, later], events=[batch("internal", "parallel"), batch("later")])
        self.assertEqual([observation_timing(agent, i, item) for i, item in enumerate(sources, 1)],
                         ["earlier_read", "same_batch", "later_read"])
        for replace_old, expected in ((False, "earlier_read"), (True, "later_read")):
            first.metadata["agent_evidence_stale"] = replace_old
            accepted, _ = ExternalContextService._merge_sources(sources, [source("reused")])
            settle_steps(agent, [replace(returned("peek"), call_id="reused")], sources=sources, incoming=accepted)
            self.assertEqual(observation_timing(agent, 1, sources[0]), expected)

    def test_empty_finish_and_new_tool_only_matters_for_exact_repeat(self):
        summary = turn_summary({}, "finish", self.tools[:1])
        history = [{"role": "user", "content": "原请求"}, {"role": "assistant", "content": "先前回答"}]
        context = SimpleNamespace(query="另一个请求", recent_messages=history)
        self.assertFalse(repeated_request(context))
        self.assertIsNone(previous_hint(summary, self.tools))
        context.query = history[0]["content"]
        self.assertTrue(repeated_request(context))
        self.assertEqual(previous_hint(summary, self.tools, repeated=True)["newly_disclosed"], ["peek"])
        self.assertIsNone(previous_hint(summary, self.tools[:1], repeated=True))
        field = dict(tool_key="apply", argument="item")
        old = turn_summary(dict(clarification=field), "clarify", self.tools[:1])
        renewed = previous_hint(old, self.tools, repeated=True)
        self.assertNotIn("action", renewed)
        self.assertNotIn("clarification", renewed)
        self.assertEqual(renewed["newly_disclosed"], ["peek"])
        self.assertEqual(previous_hint(old, self.tools)["clarification"], field)
        context.recent_messages = history[-1:]
        self.assertFalse(repeated_request(context))


class GuardReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_full_matching_disclosed_lookup_after_denial_is_suggested(self):
        from app.services.tools.guard_review import review
        from app.services.tools.observation_projection import PlannerObservationProjection
        from app.services.tools.preconditions import planner_conditions
        from backend.tests.test_tool_plugin_guards import GuardTests, LOOKUP, QUOTE, quote

        fixture = GuardTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        executor = fixture.executor()
        resolve = executor.catalog.get_or_none
        tools = [dict(tool_key=key, input_schema=resolve(key).input_schema,
                      read_only=True, precondition=resolve(key).precondition) for key in (QUOTE, LOOKUP)]
        denied = quote("A")
        query = replace(denied, call_id="inspect", tool_key=LOOKUP, arguments={"product": "pear"})
        first = await fixture.run_calls(executor, denied)
        second = await fixture.run_calls(executor, query)
        sources = second.sources
        item, = PlannerObservationProjection.project_sources(round_index=2, sources=sources, definition_resolver=resolve)
        item["ref"] = 1

        def settled(target=denied, lookup=query):
            state = {}
            settle_steps(state, first.step_outcomes, calls=[target], resolve=resolve)
            settle_steps(state, second.step_outcomes, calls=[lookup], resolve=resolve, sources=sources, incoming=sources)
            return runtime_codec.loads(runtime_codec.dumps(state))

        def hint(state, candidates=tools, rows=(item,)):
            return review(state, planner_conditions(candidates), candidates, dict(observations=rows), sources)

        agent = settled()
        self.assertEqual(hint(agent), dict(target=QUOTE, ref=1, fields=["product", "batch"]))
        feedback = progress_hint(agent, {QUOTE, LOOKUP}, review=hint(agent))
        self.assertNotIn("pear", json.dumps(feedback))
        self.assertNotIn("须先修复", feedback["hint"])
        self.assertIsNone(hint(agent, tools[:1]))
        self.assertIsNone(hint(agent, tools[1:]))
        self.assertIsNone(hint(agent, rows=[]))
        self.assertIsNone(hint(agent, rows=[dict(item, metadata=dict(item["metadata"], batch=""))]))
        self.assertIsNone(hint(agent, rows=[dict(item, excerpt_status="not_eligible")]))
        self.assertIsNone(hint(settled(lookup=replace(query, arguments={"product": "other"}))))
        self.assertIsNone(hint(settled(target=replace(denied, result_bindings=[object()]))))
        self.assertIsNone(hint(settled(lookup=replace(query, result_bindings=[object()]))))
        self.assertIsNone(hint(dict(agent, last_change_batch=2)))
        self.assertIsNone(hint(dict(agent, step_refs={})))
        parallel = settled()
        parallel["step_refs"]["1"]["batch"] = 1
        self.assertIsNone(hint(parallel))
        success = await fixture.run_calls(executor, quote())
        settle_steps(agent, success.step_outcomes, calls=[quote()], resolve=resolve)
        self.assertIsNone(hint(agent))
        self.assertTrue(progress_hint(agent, {QUOTE, LOOKUP})["steps"][0]["failures"])
