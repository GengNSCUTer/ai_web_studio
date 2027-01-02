"""同轮工具结算与相邻用户请求之间的最小状态投影。"""

import json
import unittest
from types import SimpleNamespace

from app.services.tools import runtime_codec
from app.services.tools.task_progress import (
    previous_hint, progress_hint, remember_targets, repeated_request, settle_steps, turn_summary,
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
        self.assertIsNone(progress_hint(agent, self.visible))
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
