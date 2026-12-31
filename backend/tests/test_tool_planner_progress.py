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
        self.assertGreater(progress.pop("remaining_wall_clock_ms"), 0)
        self.assertEqual(progress, {
            "planning_tokens_reserved": 0, "progress_signal": "none",
            "at_target": True, "remaining_tool_calls": policy.max_total_tool_calls - 1,
            "max_calls_this_plan": policy.max_calls_per_plan, "remaining_planning_rounds": 0, "stagnant_rounds": 2,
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

    def test_long_history_is_a_contiguous_suffix_in_both_modes(self):
        planner = LLMToolPlanner()
        tokenizer = TokenizerEstimator(model_name="test")
        long_text = '资料"\\' * 240 + '末尾的文件编号'
        rows = [{"role": "user", "content": "不能跳过中间消息"},
                {"role": "assistant", "content": "超长记录" * 6000},
                {"role": "user", "content": long_text}]
        rows.extend(SimpleNamespace(role="assistant", content=f"回复{i}") for i in range(10))
        context = SimpleNamespace(query="继续核对", skill_context=None, recent_messages=rows)
        messages, size, compacted = _messages({"agent_state": {}}, context, [], {"observations": []},
                                               tokenizer, 4096, "")
        self.assertTrue(compacted)
        self.assertLessEqual(size, 4096)
        self.assertEqual(size, tokenizer.estimate_messages_tokens(messages, image_equiv_tokens=0))
        history = json.loads(messages[1]["content"])["history"]
        self.assertEqual(history, ["user: " + long_text] + [f"assistant: 回复{i}" for i in range(10)])
        _, plain = planner._build_planner_messages(query=context.query, recent_messages=rows,
                                                   candidate_tools=[], observations=[])
        self.assertIn("\n".join(history), plain["content"])
        self.assertNotIn("不能跳过", plain["content"])

    def test_pressure_keeps_inspect_and_recent_gaps_before_other_evidence(self):
        tokenizer = TokenizerEstimator(model_name="test")
        state = {"agent_state": {"refs": [9], "requirement_report": [{"missing": "日期"}]}}
        context = SimpleNamespace(query="核对资料", skill_context=None, recent_messages=[])
        feedback = [{"source_type": "task_completion_feedback", "metadata": {"missing_targets": ["a.md"]}},
                    {"source_type": "tool_quality_feedback", "metadata": {"reason": "缺日期"}}]
        core = {"index": [{"ref": 9}], "observations": [{"ref": 9, "excerpt": '日期"待核实"'}],
                "recent_feedback": feedback, "focus": "核对日期"}
        def build(data, limit):
            return _messages(state, context, [], data, tokenizer, limit, "修正字段")

        _, limit, _ = build(core, 4096)
        context.recent_messages = [{"role": "user", "content": "旧讨论"}]
        noisy = {**core, "index": core["index"] + [{"ref": 2}],
                 "observations": [{"ref": 2}] + core["observations"],
                 "recent_feedback": [{"source_type": "tool_quality_feedback", "text": "过期" * 200}] + feedback}
        messages, size, compacted = build(noisy, limit)
        self.assertTrue(compacted)
        self.assertEqual(size, limit)
        self.assertIn("修正字段", json.loads(messages[1]["content"])["correction"])
        data = json.loads(messages[1]["content"])
        self.assertEqual(data["requirements"], state["agent_state"]["requirement_report"])
        self.assertEqual(data["execution"], core)

    def test_plain_planner_compacts_before_single_provider_call(self):
        import asyncio
        from unittest.mock import AsyncMock
        from app.services.tools.planner import PlannerRuntime

        provider = SimpleNamespace(complete_chat=AsyncMock(return_value='{"should_use_tools":false,"calls":[]}'))
        planner = LLMToolPlanner(chat_provider=provider)
        runtime = PlannerRuntime("test", "", None, "test", 8192, 512)
        feedback = {"source_type": "task_completion_feedback", "metadata": {"missing_targets": ["a.md"]}}
        recent = {"source_type": "web", "metadata": {"call_id": "latest"}}
        observations = [{"source_type": "web", "metadata": {"text": "旧证据" * 5000}}, feedback, recent]
        asyncio.run(planner.plan(query="深圳和广州天气怎么样", enabled=True, runtime=runtime, observations=observations))
        provider.complete_chat.assert_awaited_once()
        request = provider.complete_chat.await_args.kwargs
        messages = request["messages"]
        text = messages[1]["content"].split("【已经获得的工具观察结果】\n")[1].split("\n\n【可用工具 JSON】")[0]
        self.assertEqual(json.loads(text), [feedback, recent])
        size = TokenizerEstimator(model_name="test").estimate_messages_tokens(messages, image_equiv_tokens=0)
        self.assertEqual(request["max_tokens"], 512)
        self.assertLessEqual(size + request["max_tokens"], runtime.max_input_tokens)

    def test_latest_turn_can_exceed_soft_limit_but_never_leave_an_orphan_reply(self):
        tokenizer = TokenizerEstimator(model_name="test")
        long_text = " detail" * 3500 + " END"
        rows = [{"role": "user", "content": "更早的问题"}, {"role": "user", "content": long_text},
                {"role": "assistant", "content": "按上述编号继续"}]
        context = SimpleNamespace(query="继续", skill_context=None, recent_messages=rows)

        def build(limit):
            return _messages({"agent_state": {}}, context, [], {"observations": []}, tokenizer, limit, "")

        messages, size, _ = build(6000)
        self.assertEqual(json.loads(messages[1]["content"])["history"],
                         ["user:" + long_text, "assistant: 按上述编号继续"])
        tight, _, _ = build(size - 1)
        self.assertNotIn("history", json.loads(tight[1]["content"]))
        rows.pop()
        single, _, _ = build(6000)
        self.assertEqual(json.loads(single[1]["content"])["history"], ["user:" + long_text])

    def test_large_observation_batch_bounds_full_prompt_tokenizations(self):
        from unittest.mock import Mock

        tokenizer = TokenizerEstimator(model_name="test")
        tokenizer.estimate_messages_tokens = Mock(wraps=tokenizer.estimate_messages_tokens)
        context = SimpleNamespace(query="核对", skill_context=None, recent_messages=[])
        items = [{"ref": i, "facts": {"text": "过长" * 100}} for i in range(200)] + [{"ref": 201}]
        _, baseline, _ = _messages({"agent_state": {}}, context, [], {"observations": []}, tokenizer, 4096, "")
        messages, size, _ = _messages({"agent_state": {}}, context, [], {"observations": items},
                                      tokenizer, baseline + 40, "")
        self.assertLess(tokenizer.estimate_messages_tokens.call_count, 20)
        self.assertEqual(json.loads(messages[1]["content"])["execution"]["observations"], [{"ref": 201}])
        self.assertLessEqual(size, baseline + 40)

    def test_auto_exposes_only_catalog_before_discovery_and_trims_small_windows(self):
        import asyncio
        from unittest.mock import AsyncMock
        from app.services.tools.agent_planning import decide_agent_step
        from app.services.tools.planner import PlannerRuntime
        from app.services.tools.action_guard import ToolActionGuard, ActionScope

        task = "本地查看项目资料，禁止联网"
        provider = SimpleNamespace(complete_chat=AsyncMock(return_value='{"action":"finish"}'))
        planner = LLMToolPlanner(chat_provider=provider)
        policy = resolve_tool_run_policy("auto")
        executor = SimpleNamespace(action_guard=ToolActionGuard(ActionScope(task, allow_external=False)))
        service = SimpleNamespace(db=None, registry=planner.catalog, run_policy=policy, executor=executor)
        context = SimpleNamespace(query=task, enabled=True, skill_context=None, recent_messages=[],
            service=service, persistence=None)
        agent = {"clock_date": "2026-12-16", "planning_tokens": 0, "compactions": 0}
        state = {"agent_state": agent, "routed_query": task, "sources": [], "observations": [], "round_index": 1}

        def run(limit=8192):
            agent["planning_tokens"] = 0
            runtime = PlannerRuntime("test", "", None, "test", limit, 512)
            plan = asyncio.run(decide_agent_step(planner, state, context, runtime))
            payload = json.loads(provider.complete_chat.await_args.kwargs["messages"][-1]["content"])
            return plan, payload, runtime.diagnostics["planner_input_tokens"] + runtime.diagnostics["planner_output_reserved"]

        _, first, charge = run()
        self.assertTrue(first["tools"])
        self.assertTrue(first["catalog"])
        self.assertTrue(all(set(row) == {"tool_key", "read_only", "summary"} for row in first["catalog"]))
        self.assertFalse(any(row["tool_key"].startswith("web.") for row in first["catalog"] + first["tools"]))
        cold = first["catalog"][0]["tool_key"]
        provider.complete_chat.side_effect = [json.dumps({"action":"call", "calls":[{"id":"x", "tool_key":cold,
            "arguments":{}}]}), json.dumps({"action":"discover", "focus":cold})]
        plan, retried, _ = run()
        self.assertEqual((plan.calls, plan.agent_action, plan.agent_focus), ([], "discover", cold))
        self.assertIn("本轮未提供", retried["correction"])
        provider.complete_chat.side_effect = None
        agent["focus"] = plan.agent_focus
        _, expanded, _ = run()
        self.assertEqual(expanded["tools"][0]["tool_key"], cold)
        self.assertEqual(expanded["tools"][1:], first["tools"])
        self.assertIn("input_schema", expanded["tools"][0])
        agent.pop("focus")
        agent.pop("loaded_tool_keys")
        _, smaller, actual = run(charge - 1)
        self.assertLess(actual, charge)
        self.assertLess(len(smaller.get("catalog", [])), len(first["catalog"]))
        self.assertEqual(smaller["tools"], first["tools"])
        while smaller.get("catalog"):
            _, smaller, actual = run(actual - 1)
        _, tiny, _ = run(actual - 1)
        self.assertLess(len(tiny["tools"]), len(first["tools"]))

    def test_auto_request_and_cumulative_limits_are_independent(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock, patch
        from app.services.tools.agent_planning import decide_agent_step
        from app.services.tools.planner import PlannerRuntime

        provider = SimpleNamespace(complete_chat=AsyncMock(return_value='{"action":"finish"}'))
        planner = LLMToolPlanner(chat_provider=provider)
        tool = planner.catalog.get("web.tavily.search")
        planner.candidate_selector = SimpleNamespace(_eligible=Mock(return_value=[tool]),
            select_async=AsyncMock(return_value=([tool], {})))
        service = Mock(db=None, registry=planner.catalog, run_policy=resolve_tool_run_policy())
        service.executor.action_guard.check.return_value.allowed = True
        reserve = Mock(side_effect=lambda charge, limit: charge)
        context = SimpleNamespace(query="查资料", enabled=True, skill_context=None, recent_messages=[],
            service=service, persistence=SimpleNamespace(reserve_planning_tokens=reserve))
        agent = {"clock_date": "2026-12-16", "planning_tokens": 0}
        state = {"agent_state": agent, "routed_query": context.query, "sources": [], "observations": [], "round_index": 1}
        tokenizer = TokenizerEstimator(model_name="test")

        def decide(runtime):
            return asyncio.run(decide_agent_step(planner, state, context, runtime))

        legacy = PlannerRuntime("test", "", None, "test", 8192, 512)
        settings = SimpleNamespace(agent_planner_total_token_limit=50000, agent_planner_output_token_target=512)
        with patch("app.services.tools.agent_planning.settings", settings):
            decide(legacy)
            prompt = tokenizer.estimate_messages_tokens(provider.complete_chat.await_args.kwargs["messages"],
                                                        image_equiv_tokens=0)
            self.assertEqual((legacy.diagnostics["planner_input_tokens"], legacy.diagnostics["planner_output_reserved"],
                              legacy.diagnostics["planner_window"]), (prompt, 512, 8192))
            charge = prompt + 512
            reserve.assert_called_once_with(charge, 4 * 8192)
            # 恰好容纳提示和一次输出预留，累计上限仍以未加回输出的输入为基数。
            runtime = PlannerRuntime("test", "", None, "test", charge, 512, cumulative_input_basis=prompt)
            agent["planning_tokens"] = 0
            decide(runtime)
            reserve.assert_called_with(charge, 4 * prompt)
            self.assertEqual(agent["planning_tokens"], charge)
            agent["planning_tokens"] = 4 * prompt - charge + 1
            with self.assertRaisesRegex(AgentPlanningBudgetExhausted, "agent_planning_tokens_exhausted"):
                decide(runtime)
            self.assertEqual(provider.complete_chat.await_count, 2)
            self.assertEqual(reserve.call_count, 2)
            with patch.object(settings, "agent_planner_total_token_limit", charge):
                agent["planning_tokens"] = 0
                decide(runtime)
                reserve.assert_called_with(charge, charge)
