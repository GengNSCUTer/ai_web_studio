from __future__ import annotations

from dataclasses import replace
import os
import unittest
from unittest.mock import patch

from app.core.config import Settings, settings
from app.services.tools import run_policy

from app.services.tools.run_policy import ToolRunBudget, ToolRunPolicy, resolve_tool_run_policy
from app.services.tools.runtime_codec import decode, encode


class ToolRunPolicyTest(unittest.TestCase):
    def test_default_policies_and_legacy_limits(self) -> None:
        self.assertEqual(resolve_tool_run_policy().mode, "quick_chat")
        for mode, rounds, calls, per_plan, parallel, seconds, chars in (
            ("auto", 30, 24, 4, 3, 120, 8000),
            ("quick_chat", 5, 10, 3, 2, 35, 6000),
            ("guided_research", 8, 16, 3, 3, 75, 8000),
            ("workspace_review", 6, 12, 3, 2, 50, 6000),
            ("edit_proposal", 4, 6, 2, 1, 35, 4000),
        ):
            with self.subTest(mode=mode):
                policy = resolve_tool_run_policy(mode)
                legacy = ToolRunPolicy(mode, rounds, calls, per_plan, parallel, rounds - 1, seconds, chars)
                self.assertEqual(policy.legacy_public_dict(), legacy.to_public_dict())
                percent = settings.tool_run_headroom_percent
                hard_rounds = rounds + rounds * percent // 100
                expected = dict(
                    legacy.to_public_dict(), target_planning_rounds=rounds, target_tool_calls=calls,
                    max_planning_rounds=hard_rounds, max_total_tool_calls=calls + calls * percent // 100,
                    max_replans=hard_rounds - 1,
                )
                if mode == "auto":
                    self.assertIn(expected, policy.compatible_public_policies())
                    expected.update(max_calls_per_plan=8, target_wall_clock_seconds=120, max_wall_clock_seconds=240,
                                    stagnant_limit=3, duplicate_limit=2, productive_threshold=2)
                self.assertEqual(policy.to_public_dict(), expected)
                trace = ToolRunBudget(policy).to_trace_payload()
                self.assertEqual({key: trace[key] for key in expected}, expected)
                self.assertEqual(decode(encode(policy)).legacy_public_dict(), legacy.to_public_dict())

    def test_headroom_environment_and_rounding(self) -> None:
        key = "TOOL_RUN_HEADROOM_PERCENT"
        with patch.dict(os.environ):
            os.environ.pop(key, None)
            self.assertEqual(Settings().tool_run_headroom_percent, 100)
        legacy = ToolRunPolicy("quick_chat", 5, 10, 3, 2, 4, 35, 6000)
        durable = resolve_tool_run_policy("durable_task")
        for raw, rounds, calls in (("0", 5, 10), ("33", 6, 13), ("100", 10, 20), ("200", 15, 30)):
            with self.subTest(raw=raw), patch.dict(os.environ, {key: raw}):
                with patch.object(run_policy, "settings", Settings()):
                    policy = run_policy._default_policy(legacy)
                    self.assertEqual(policy, replace(
                        legacy, target_planning_rounds=5, target_tool_calls=10,
                        max_planning_rounds=rounds, max_total_tool_calls=calls, max_replans=rounds - 1,
                    ))
                    self.assertEqual(policy.legacy_public_dict(), legacy.to_public_dict())
                    self.assertEqual(run_policy._default_policy(durable), durable)

    def test_configured_auto_policy_and_legacy_safety(self):
        legacy = run_policy._LEGACY_POLICIES["auto"]
        with patch.dict(os.environ, AUTO_TARGET_ROUNDS="6", AUTO_TARGET_CALLS="32", AUTO_CALLS_PER_PLAN="32",
                        AUTO_PARALLEL_CALLS="10", AUTO_TARGET_SECONDS="30", AUTO_MAX_SECONDS="90"):
            with patch.object(run_policy, "settings", Settings()):
                policy = run_policy._default_policy(legacy)
                self.assertEqual((policy.target_planning_rounds, policy.max_total_tool_calls,
                                  policy.max_calls_per_plan, policy.max_parallel_calls), (6, 64, 32, 10))
                self.assertNotIn(legacy.to_public_dict(), policy.compatible_public_policies())
                self.assertNotIn(run_policy._with_headroom(legacy).to_public_dict(), policy.compatible_public_policies())
        for invalid in (dict(AUTO_TARGET_SECONDS="0"), dict(AUTO_MAX_SECONDS="100"),
                        dict(AUTO_CALLS_PER_PLAN="33"), dict(AUTO_TARGET_CALLS="2"),
                        dict(AUTO_PARALLEL_CALLS="9"), dict(AUTO_TARGET_ROUNDS="2.0"),
                        dict(AUTO_STAGNANT_LIMIT="0"), dict(AUTO_DUPLICATE_LIMIT="17"), dict(AUTO_PRODUCTIVE_THRESHOLD="1")):
            with self.subTest(invalid=invalid), patch.dict(os.environ, invalid), self.assertRaises(ValueError):
                with patch.object(run_policy, "settings", Settings()):
                    run_policy._default_policy(legacy)

    def test_time_grant_is_bounded_and_does_not_restart_elapsed_time(self):
        policy = resolve_tool_run_policy("auto")
        with patch.object(run_policy.time, "time", return_value=100):
            budget = ToolRunBudget(policy, wall_deadline=110, planning_rounds_used=2)
            self.assertEqual(budget.grant_time_for_progress(), 110)
            self.assertEqual(budget.elapsed_ms, 110000)
            restored = decode(encode(budget))
        with patch.object(run_policy.time, "time", return_value=210):
            self.assertEqual(restored.remaining_wall_clock_ms, 10000)
            self.assertEqual(restored.grant_time_for_progress(), 10)
            self.assertEqual(restored.effective_seconds, 240)
            self.assertEqual(restored.grant_time_for_progress(), 0)
        with patch.object(run_policy.time, "time", return_value=230):
            self.assertEqual(restored.grant_time_for_progress(), 0)
            self.assertEqual(restored.terminal_limit_reason(), "tool_wall_clock_budget_exhausted")
        with self.assertRaises(ValueError):
            replace(restored, granted_seconds=121)

    def test_invalid_headroom_fails_at_startup(self) -> None:
        for raw in ("-1", "201", "", "abc", "1.5", "1_0", " 10", "+5"):
            with self.subTest(raw=raw), patch.dict(os.environ, {"TOOL_RUN_HEADROOM_PERCENT": raw}):
                with self.assertRaisesRegex(ValueError, r"TOOL_RUN_HEADROOM_PERCENT.*0\.\.200"):
                    Settings()

    def test_targets_are_positive_integers_independent_of_hard_limits(self) -> None:
        policy = resolve_tool_run_policy()
        for name in ("target_planning_rounds", "target_tool_calls"):
            for value in (0, -1, True, 1.5, "1"):
                with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, name):
                    replace(policy, **{name: value})
        tight = replace(policy, max_planning_rounds=1)
        self.assertEqual(tight.legacy_public_dict(), tight.to_public_dict())
        budget = ToolRunBudget(tight, planning_rounds_used=1)
        self.assertFalse(budget.at_target)
        self.assertEqual(budget.terminal_limit_reason(), "tool_round_budget_exhausted")

    def test_durable_task_is_unchanged(self) -> None:
        policy = resolve_tool_run_policy("durable_task")
        self.assertEqual(policy, ToolRunPolicy("durable_task", 1, 20, 20, 4, 1, 30, 8000, False))
        self.assertEqual(policy.legacy_public_dict(), policy.to_public_dict())
        self.assertNotIn("target_planning_rounds", policy.to_public_dict())
        self.assertNotIn("target_tool_calls", policy.to_public_dict())

    def test_old_checkpoint_keeps_original_hard_limits(self) -> None:
        fields = dict(mode="quick_chat", max_planning_rounds=5, max_total_tool_calls=10,
                      max_calls_per_plan=3, max_parallel_calls=2, max_replans=4,
                      max_wall_clock_seconds=35, max_evidence_chars=6000, synchronous=True)
        budget = decode({"$type": "ToolRunBudget", "fields": {
            "policy": {"$type": "ToolRunPolicy", "fields": fields}, "planning_rounds_used": 5,
        }})
        self.assertEqual(budget.policy.to_public_dict(), fields)
        self.assertEqual(budget.policy.legacy_public_dict(), fields)
        self.assertIsNone(budget.policy.target_planning_rounds)
        self.assertIsNone(budget.policy.target_tool_calls)
        self.assertFalse(budget.at_target)
        self.assertNotIn("target_planning_rounds", budget.to_trace_payload())
        self.assertNotIn("target_tool_calls", budget.to_trace_payload())
        self.assertEqual(budget.terminal_limit_reason(), "tool_round_budget_exhausted")

    def test_custom_limits_are_never_replaced_with_mode_defaults(self) -> None:
        custom = ToolRunPolicy("quick_chat", 2, 3, 2, 1, 1, 10, 500)
        self.assertEqual(custom.legacy_public_dict(), custom.to_public_dict())
        budget = ToolRunBudget(custom, tool_calls_used=3)
        self.assertFalse(budget.at_target)
        self.assertEqual(budget.terminal_limit_reason(), "tool_call_budget_exhausted")
        changed = replace(resolve_tool_run_policy(), max_wall_clock_seconds=10)
        self.assertEqual(changed.legacy_public_dict(), changed.to_public_dict())
        partial = replace(custom, target_tool_calls=2)
        budget = ToolRunBudget(partial, tool_calls_used=2)
        self.assertTrue(budget.at_target)
        self.assertNotIn("target_planning_rounds", budget.to_trace_payload())
        self.assertEqual(budget.to_trace_payload()["target_tool_calls"], 2)

    def test_either_target_is_observable_without_stopping(self) -> None:
        policy = replace(resolve_tool_run_policy(), max_planning_rounds=10, max_total_tool_calls=20)
        self.assertFalse(ToolRunBudget(policy, planning_rounds_used=4, tool_calls_used=9).at_target)
        for rounds, calls in ((5, 0), (0, 10), (6, 11)):
            budget = ToolRunBudget(policy, planning_rounds_used=rounds, tool_calls_used=calls)
            self.assertTrue(budget.at_target)
            self.assertIsNone(budget.terminal_limit_reason())
            self.assertTrue(budget.can_replan())
            budget.begin_round()

    def test_hard_limits_still_validate_and_stop_replanning(self) -> None:
        policy = resolve_tool_run_policy()
        for changes in ({"max_replans": 0}, {"max_calls_per_plan": policy.max_total_tool_calls + 1}, {"max_parallel_calls": 4}):
            with self.assertRaises(ValueError):
                replace(policy, **changes)
        with self.assertRaisesRegex(ValueError, "tool_replan_budget_exhausted"):
            ToolRunBudget(policy, replans_used=policy.max_replans).consume_replan()
        with self.assertRaisesRegex(ValueError, "tool_wall_clock_budget_exhausted"):
            ToolRunBudget(policy, wall_deadline=0).begin_round()

    def test_unknown_mode_fails_closed(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported tool run mode"):
            resolve_tool_run_policy("unbounded_agent")

    def test_budget_counts_attempts_without_allowing_overdraw(self) -> None:
        policy = resolve_tool_run_policy("edit_proposal")
        budget = ToolRunBudget(policy=policy)

        budget.begin_round()
        budget.record_attempted_tool_calls(100)

        self.assertEqual(budget.tool_calls_used, policy.max_total_tool_calls)
        self.assertEqual(budget.remaining_tool_calls, 0)
        self.assertEqual(budget.terminal_limit_reason(), "tool_call_budget_exhausted")

    def test_replan_budget_is_bounded_by_round_and_replan_limits(self) -> None:
        policy = resolve_tool_run_policy("quick_chat")
        budget = ToolRunBudget(policy=policy)

        for _ in range(policy.max_replans):
            budget.begin_round()
            self.assertTrue(budget.can_replan())
            budget.consume_replan()

        budget.begin_round()
        self.assertFalse(budget.can_replan())
        self.assertEqual(budget.replan_limit_reason(), "tool_round_budget_exhausted")


if __name__ == "__main__":
    unittest.main()
