import json
import unittest
from types import SimpleNamespace

from app.services.tokenizer_service import TokenizerEstimator
from app.services.tools.agent_planning import AgentPlanningBudgetExhausted, _messages
from app.services.tools.planner import LLMToolPlanner
from app.services.tools.run_policy import ToolRunBudget, resolve_tool_run_policy


class PlannerProgressTest(unittest.TestCase):
    def test_progress_survives_compaction_and_counts_against_limit(self):
        policy = resolve_tool_run_policy()
        budget = ToolRunBudget(policy, planning_rounds_used=policy.max_planning_rounds, tool_calls_used=1)
        state = {"budget": budget, "agent_state": {"stagnant_rounds": 2, "arguments": "私有原文"}}
        context = SimpleNamespace(query="核对资料", skill_context=None, recent_messages=[])
        tokenizer = TokenizerEstimator(model_name="test")

        def build(rows, limit):
            return _messages(state, context, [], {"observations": rows}, tokenizer, limit, "")

        rows = [{"ref": 1}]
        _, limit, _ = build(rows, 4096)
        messages, size, compacted = build(rows + [{"excerpt": "资料" * 500}], limit)
        self.assertTrue(compacted)
        self.assertEqual(size, limit)
        self.assertEqual(size, tokenizer.estimate_messages_tokens(messages, image_equiv_tokens=0))
        progress = json.loads(messages[1]["content"])["progress"]
        self.assertIs(progress["at_target"], True)
        self.assertEqual(progress, {
            "at_target": True, "remaining_tool_calls": policy.max_total_tool_calls - 1,
            "remaining_planning_rounds": 0, "stagnant_rounds": 2,
        })
        self.assertNotIn("私有原文", messages[1]["content"])
        with self.assertRaises(AgentPlanningBudgetExhausted):
            build(rows, limit - 1)
        del state["budget"]
        legacy, _, _ = build(rows, limit - 1)
        self.assertNotIn("progress", json.loads(legacy[1]["content"]))

    def test_completion_feedback_in_all_planner_prompts(self):
        planner = LLMToolPlanner()
        tool = planner.catalog.get("web.tavily.search")
        skill = SimpleNamespace(display_name="检索", skill_key="search", version="1",
                                planner_instructions=[], allowed_tool_keys=[tool.tool_key])
        feedback = {"source_type": "task_completion_feedback", "metadata": {"missing_file_targets": ["a.md"]}}
        for query, context in [("查资料", None), ("查资料", skill), ("预览文件修改", None), ("申请修改文件审批", None)]:
            with self.subTest(query=query, skill=bool(context)):
                system, user = planner._build_planner_messages(
                    query=query, recent_messages=[], candidate_tools=[tool], observations=[feedback], skill_context=context)
                for marker in ("task_completion_feedback", "具体缺口", "need_more_rounds=true", "should_use_tools"):
                    self.assertIn(marker, system["content"])
                self.assertEqual(user["content"].count("task_completion_feedback"), 1)
                self.assertIn("a.md", user["content"])
