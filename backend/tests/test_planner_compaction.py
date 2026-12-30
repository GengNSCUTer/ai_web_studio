"""使用两个真实规划模板验证压力下的连续历史与证据保留。"""

from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.services.tokenizer_service import TokenizerEstimator
from app.services.tools.agent_planning import AgentPlanningBudgetExhausted, _messages
from app.services.tools.planner import LLMToolPlanner, PlannerRuntime


class PlannerCompactionTests(unittest.TestCase):
    def setUp(self):
        self.tokenizer = TokenizerEstimator(model_name="test")
        self.query = "继续核对样本"
        self.rows = [dict(role="user", content='只能使用样本 "A\\B"。不要提交。'),
                     dict(role="assistant", content="仅核对样本，等待确认。")]
        self.items = [dict(ref=i, source_type="web", metadata={"id": i}, excerpt="原文数据" * 60,
                           excerpt_status="included") for i in range(1, 5)]
        self.ordinary = LLMToolPlanner()

    def build(self, rows, items, limit=8192, *, ordinary=False, refs=(), extra=None, max_chars=None,
              schema_chars=0, constraints=""):
        runtime = PlannerRuntime("test", "", None, "test", limit, 128, constraints=constraints, max_chars=max_chars,
                                 history_sequences=tuple(range(11, len(rows) + 11)))
        if ordinary:
            messages = self.ordinary._build_planner_messages(query=self.query, recent_messages=rows, candidate_tools=[],
                                                            observations=items, runtime=runtime)
            body = messages[-1]["content"]
            data = body.split("【已经获得的工具观察结果】\n")[1].split("\n\n【可用工具 JSON】")[0]
            result = {"observations": json.loads(data) if data != "无" else []}
        else:
            context = SimpleNamespace(query=self.query, skill_context=None, recent_messages=rows)
            messages, size, _ = _messages({"agent_state": {"refs": refs}}, context, [],
                {"observations": items, **(extra or {})}, self.tokenizer, limit, "", runtime=runtime,
                schema_chars=schema_chars)
            body = messages[-1]["content"]
            result = json.loads(body)["execution"]
            self.assertEqual(size, self.size(messages))
        return messages, result, runtime.diagnostics

    def size(self, messages):
        return self.tokenizer.estimate_messages_tokens(messages, image_equiv_tokens=0)

    def test_one_token_short_recovers_latest_complete_turn_without_losing_facts(self):
        original = deepcopy(self.items)
        for plain in (True, False):
            with self.subTest(ordinary=plain):
                full, _, _ = self.build(self.rows, self.items, ordinary=plain)
                limit = self.size(full) + (128 if plain else 0) - 1
                messages, result, stats = self.build(self.rows, self.items, limit, ordinary=plain)
                self.assertEqual(stats["planner_history_kept"], 2)
                self.assertEqual(stats["planner_excerpts_compacted"], 1)
                self.assertEqual(stats["planner_history_rebalanced"], 1)
                self.assertLess(self.size(messages), self.size(full))
                kept = result["observations"]
                self.assertEqual([item["metadata"] for item in kept], [item["metadata"] for item in original])
                self.assertEqual(kept[-1 if plain else 0], original[-1 if plain else 0])
        self.assertEqual(self.items, original)

    def test_inspect_reserves_both_facts_before_first_excerpt(self):
        first, second = self.items[:2]
        refs = [first["ref"], second["ref"]]
        limit = self.size(self.build([], [first], refs=refs)[0])
        _, data, _ = self.build([], [first, second], limit, refs=refs)
        self.assertEqual([x["metadata"] for x in data["observations"]], [first["metadata"], second["metadata"]])

    def test_only_contiguous_latest_turn_recovered_with_constraints_and_escaped_text(self):
        rows = [dict(role="user", content="早期问题"), dict(role="assistant", content="旧资料" * 1000)] + self.rows
        constraints = json.dumps({"protected": ['项目 "A\\B" 不可写入']}, ensure_ascii=False)
        options = dict(constraints=constraints, refs=[2], extra={"index": [{"ref": 2}, {"ref": 4, "tool": "x" * 100}]})
        messages, _, _ = self.build(self.rows, self.items, **options)
        chars = sum(len(row["content"]) for row in messages)
        schema = 113
        result, kept, stats = self.build(rows, self.items, max_chars=chars + schema - 1, schema_chars=schema, **options)
        body = json.loads(result[-1]["content"])
        self.assertLess(sum(len(row["content"]) for row in result), chars)
        self.assertEqual(body["history"], [f"{r['role']}: {r['content']}" for r in self.rows])
        self.assertEqual(body["conversation_context"], json.loads(constraints))
        self.assertEqual(kept["index"], [{"ref": 2}])
        self.assertEqual(kept["observations"], self.items)
        self.assertEqual((stats["planner_index_dropped"], stats["planner_history_dropped"],
                          stats["planner_dropped_from_sequence"], stats["planner_dropped_through_sequence"]),
                         (1, 2, 11, 12))
        self.assertTrue(all(type(value) is int for value in stats.values()))

    def test_protected_items_and_inspect_bodies_are_never_traded_for_history(self):
        replies = [dict(source_type="agent_wait_result", round=3, metadata={"status": status})
                   for status in ("rejected", "succeeded")]
        replies += [dict(source_type=kind, metadata={"missing": "目标文件"}) for kind in
                    ("tool_error_feedback", "tool_quality_feedback", "task_completion_feedback")]
        options = dict(refs=[2, 3], extra={"recent_feedback": replies})
        messages, _, _ = self.build([], self.items, **options)
        limit = self.size(messages)
        _, kept, stats = self.build(self.rows, self.items, limit, **options)
        self.assertEqual(kept["recent_feedback"], replies)
        self.assertEqual(kept["observations"][:3], self.items[:3])
        self.assertEqual(stats["planner_history_kept"], 2)
        huge = [self.rows[0], dict(role="assistant", content="历史内容" * 3000)]
        result, kept, stats = self.build(huge, self.items, limit, **options)
        self.assertEqual(result, messages)
        self.assertEqual((stats["planner_history_kept"], stats["planner_history_rebalanced"]), (0, 0))
        self.assertEqual(kept["observations"], self.items)
        with self.assertRaises(AgentPlanningBudgetExhausted):
            self.build(self.rows, [], self.size(self.build([], [])[0]), **options)

    def test_many_facts_without_excerpts_drop_by_priority_with_bounded_full_counts(self):
        items = [dict(ref=i, metadata={"value": str(i)}) for i in range(200)]
        for plain in (True, False):
            with self.subTest(ordinary=plain):
                full, _, _ = self.build([], items, 20000, ordinary=plain)
                limit = self.size(full) + (128 if plain else 0)
                with (patch("app.services.tools.planner.TokenizerEstimator", return_value=self.tokenizer),
                      patch.object(self.tokenizer, "estimate_messages_tokens",
                                   wraps=self.tokenizer.estimate_messages_tokens) as estimate):
                    messages, result, stats = self.build(self.rows, items, limit, ordinary=plain)
                    self.assertLess(estimate.call_count, 25)
                self.assertEqual(stats["planner_history_kept"], 2)
                kept = result["observations"]
                self.assertGreater(len(kept), 0)
                self.assertLess(len(kept), len(items))
                self.assertEqual(kept, items[-len(kept):] if plain else items[:len(kept)])
                self.assertLessEqual(self.size(messages), self.size(full))

    def test_no_rebalance_when_full_turn_already_fits_or_latest_reply_is_missing(self):
        full, kept, stats = self.build(self.rows, self.items)
        self.assertEqual(kept["observations"], self.items)
        self.assertEqual(stats["planner_history_rebalanced"], 0)
        self.assertEqual(stats["planner_history_kept"], 2)
        for partial in (self.rows[:1], self.rows[1:], self.rows + [dict(role="assistant", content="")]):
            limit = self.size(self.build([], self.items)[0])
            _, kept, stats = self.build(partial, self.items, limit)
            self.assertEqual(kept["observations"], self.items)
            self.assertEqual(stats["planner_history_rebalanced"], 0)
            self.assertLess(limit, self.size(full))
