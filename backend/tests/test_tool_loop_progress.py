"""通过真实工具图验证目标、硬预算和去重后的证据进展。"""

from dataclasses import replace
import unittest

from app.services.external_context_service import ExternalContextService
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.schemas import ExternalSource, PlannedToolCall, ToolCallResult, ToolPlan


class SearchScenario:
    def __init__(self, width=1, finish_at=None, repeat_at=()):
        self.width = width
        self.finish_at = finish_at
        self.repeat_at = repeat_at
        self.rounds = 0
        self.attempts = 0

    async def plan(self, **kwargs):
        self.rounds += 1
        calls = []
        for index in range(self.width):
            key = f"{self.rounds}-{index}"
            calls.append(PlannedToolCall(
                call_id=f"search-{key}", tool_key="web.tavily.search", provider="tavily",
                category="web_search", display_name="搜索", confidence=1.0, reason="核对资料",
                arguments={"query": f"报告{key}"},
            ))
        return ToolPlan(plan_id=f"plan-{self.rounds}", router="fake", external_context_allowed=True,
                        should_use_tools=True, need_more_rounds=self.rounds != self.finish_at, calls=calls)

    async def execute(self, call):
        self.attempts += 1
        # 不同查询也可能命中同一篇资料，调用成功本身不足以证明有进展。
        key = "报告1-0" if self.rounds in self.repeat_at else call.arguments["query"]
        source = ExternalSource(source_type="web_search", provider="tavily", title=key,
                                url=f"https://example.test/{key}", display_text=f"{key} 的统计结果。")
        return ToolCallResult(call, "success", [source], 1, quality_status="valid"), []


class ToolLoopProgressTest(unittest.IsolatedAsyncioTestCase):
    def test_same_url_recovers_unusable_evidence_only_once(self):
        valid = ExternalSource(source_type="web_search", provider="tavily", title="报告",
                               url="https://example.test/report", display_text="有效正文")
        for case, previous in (
            ("stale", replace(valid, display_text="旧正文", metadata={"agent_evidence_stale": True})),
            ("empty", replace(valid, display_text="")),
            ("placeholder", replace(valid, display_text="暂无数据", metadata={"empty_reason": "no_results"})),
        ):
            with self.subTest(case=case):
                sources = [previous]
                added, duplicates = ExternalContextService._merge_sources(sources, [valid])
                self.assertEqual(sources, [valid])
                self.assertEqual(added, [valid])
                self.assertEqual(duplicates, 0)

                added, duplicates = ExternalContextService._merge_sources(sources, [replace(valid), previous])
                self.assertEqual(sources, [valid])
                self.assertEqual(added, [])
                self.assertEqual(duplicates, 2)

    async def run_search(self, scenario, rounds, attempts, reason, *, policy=None):
        service = ExternalContextService(planner=scenario, executor=scenario, run_policy=policy)
        result = await service.build_context(query="搜索并核对公开报告", enabled=True, max_chars=6000)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], reason)
        self.assertEqual((scenario.rounds, scenario.attempts), (rounds, attempts))
        budget = result.diagnostics["external_tool_run_budget"]
        self.assertEqual((budget["planning_rounds_used"], budget["tool_calls_used"]), (rounds, attempts))
        return result

    async def test_success_needs_no_followup(self):
        await self.run_search(SearchScenario(finish_at=1), 1, 1, "completed")

    async def test_progress_crosses_both_targets_then_finishes(self):
        result = await self.run_search(SearchScenario(width=2, finish_at=6), 6, 12, "completed")
        self.assertEqual(len(result.sources), 12)
        self.assertIn("报告6-1", result.context_text)

    async def test_continued_progress_still_respects_each_hard_limit(self):
        for width, rounds, attempts, reason in (
            (1, 10, 10, "tool_round_budget_exhausted"),
            (3, 7, 20, "tool_call_budget_exhausted"),
        ):
            with self.subTest(width=width):
                policy = replace(resolve_tool_run_policy(), max_planning_rounds=10, max_total_tool_calls=20)
                result = await self.run_search(SearchScenario(width), rounds, attempts, reason, policy=policy)
                self.assertEqual(len(result.sources), attempts)

    async def test_consecutive_stalls_after_target_stop_and_keep_prior_evidence(self):
        result = await self.run_search(SearchScenario(repeat_at={6, 7, 8}), 8, 8, "agent_no_progress")
        self.assertEqual(len(result.sources), 5)
        self.assertIn("报告1-0", result.context_text)
        self.assertTrue(result.details["execution_status_text"])
        self.assertIn(result.details["execution_status_text"], result.context_text)

    async def test_call_target_is_visible_without_blocking_recovery(self):
        scenario = SearchScenario(width=3, repeat_at={4}, finish_at=5)
        result = await self.run_search(scenario, 5, 15, "completed")
        self.assertEqual(len(result.sources), 12)
        progress = [e.payload for e in result.tool_events if e.type == "tool_agent_progress"]
        self.assertTrue(progress[3]["at_target"])
        self.assertEqual(progress[3]["stagnant_rounds"], 1)

    async def test_new_evidence_resets_stagnation_before_target(self):
        result = await self.run_search(SearchScenario(repeat_at={2, 3}, finish_at=5), 5, 5, "completed")
        self.assertEqual(len(result.sources), 3)
