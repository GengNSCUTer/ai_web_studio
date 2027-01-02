"""Auto 规划工作集、验收范围和累计预算的边界。"""

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from app.services.agent_graph.tool_progress import control_signal
from app.services.tools.agent_planning import _checked_plan, _messages, _planning_limit, decide_agent_step, prepare_observations
from app.services.tokenizer_service import TokenizerEstimator
from app.services.tools.schemas import ExternalSource
from app.services.tools.agent_requirements import merge_requirements
from app.services.tools.plan_input import AgentDecisionInput, PlanInput
from app.services.tools.planner import LLMToolPlanner, PlannerRuntime
from app.services.tools.run_policy import MAX_CALLS_PER_PLAN, ToolRunBudget, resolve_tool_run_policy
from app.services.tools.validation import ToolSchemaValidationError
from backend.tests.test_auto_agent import ScriptedModel


class WorksetTests(unittest.IsolatedAsyncioTestCase):
    def test_grant_requires_real_progress_near_target_and_survives_checkpoint(self):
        runtime = PlannerRuntime("test", "", None, "test", 8192, 512, cumulative_input_basis=1000)
        agent = dict(planning_tokens=3000, progress_signal="first_inspection")
        with patch("app.services.tools.agent_planning.settings", SimpleNamespace(agent_planner_total_token_limit=9500)) as cfg:
            self.assertEqual(_planning_limit(runtime, agent, round_index=4), 4000)
            agent["progress_signal"] = "new_evidence"
            self.assertEqual(_planning_limit(runtime, agent, round_index=4), 6000)
            replay = json.loads(json.dumps(agent))
            self.assertEqual(_planning_limit(runtime, replay, round_index=4), 6000)
            replay["planning_tokens"] = 5200
            replay["progress_signal"] = "none"
            self.assertEqual(_planning_limit(runtime, replay, round_index=5), 6000)
            replay["progress_signal"] = "goal_verified"
            self.assertEqual(_planning_limit(runtime, replay, round_index=5), 8600)
            cfg.agent_planner_total_token_limit = 5000
            self.assertEqual(_planning_limit(runtime, replay, round_index=6), 5000)
            self.assertEqual(_planning_limit(replace(runtime, cumulative_input_basis=1),
                dict(planning_tokens=0, progress_signal="new_evidence"), round_index=2), 4)

    def test_call_limit_comes_from_server_and_legacy_boundary_stays_intact(self):
        planner = LLMToolPlanner()
        policy = replace(resolve_tool_run_policy("auto"), max_calls_per_plan=7, max_total_tool_calls=18)
        budget = ToolRunBudget(policy)
        context = SimpleNamespace(service=SimpleNamespace(run_policy=policy), skill_context=None)
        key = "workspace.files.read"
        calls = [dict(tool_key=key, id=str(i), arguments={"file_id": str(i)}) for i in range(7)]
        data = AgentDecisionInput(action="call", calls=calls)
        state = dict(routed_query="请读取工作区资料", budget=budget)
        self.assertEqual(len(_checked_plan(planner, data, {key}, [], state, context).calls), 7)
        budget.tool_calls_used = policy.max_total_tool_calls - 6
        with self.assertRaises(ToolSchemaValidationError):
            _checked_plan(planner, data, {key}, [], state, context)
        with self.assertRaises(ValidationError):
            PlanInput(should_use_tools=True, calls=calls)
        with self.assertRaises(ValidationError):
            AgentDecisionInput(action="call", calls=[calls[0]] * (MAX_CALLS_PER_PLAN + 1))
        with self.assertRaises(ValidationError):
            AgentDecisionInput(action="finish", max_calls_per_plan=32)

    def test_stateful_single_step_follows_batch_budget_not_parallelism(self):
        tokenizer = TokenizerEstimator(model_name="test")
        context = SimpleNamespace(query="调整计划", skill_context=None, recent_messages=[])
        candidates = [dict(tool_key="local.change", description="变更", read_only=False, input_schema={"type": "object"})]
        policy = replace(resolve_tool_run_policy("auto"), max_parallel_calls=1)
        for active, used, single in ((policy, 0, False), (replace(policy, max_calls_per_plan=1), 0, True),
                                     (replace(policy, max_total_tool_calls=10), 9, True)):
            for seen in (False, True):
                budget = ToolRunBudget(active, tool_calls_used=used)
                rows = [{"ref": 1, "tool_key": "local.query", "excerpt": "已查证"}] if seen else []
                messages, _, _ = _messages({"agent_state": {}, "budget": budget}, context, candidates,
                                            {"observations": rows}, tokenizer, 8192, "")
                payload = json.loads(messages[1]["content"])
                self.assertEqual(payload["progress"]["max_calls_this_plan"], budget.batch_limit)
                for text in [messages[0]["content"]] + ([payload["next_step"]] if seen else []):
                    self.assertEqual("同批" in text, not single)
                    self.assertEqual("只提交第一项" in text, single)
                    self.assertEqual("targets 保持完整" in text, single)

    def test_requirements_and_inspect_have_no_fixed_small_batch_cutoff(self):
        names = [f"case{i}.md" for i in range(40)]
        query = "读取" + "、".join(names)
        requirements = [dict(kind="resource", target=name, anchor=name) for name in names]
        data = AgentDecisionInput(action="inspect", refs=list(range(1, 41)), requirements=requirements)
        items = [row.model_dump() for row in data.requirements]
        accepted = merge_requirements([], items + items, query)
        self.assertEqual([item["target"] for item in accepted], names)
        self.assertEqual(len(data.refs), len(names))

    async def test_budgeted_schemas_and_catalog_reuse_only_current_definitions(self):
        planner = LLMToolPlanner()
        model = planner.chat_provider = ScriptedModel(*[{"action": "finish"}] * 4)
        seed = planner.catalog.get("workspace.files.list")
        definitions = [replace(seed, tool_key=f"visible.item.{n}") for n in range(50)]
        selector = planner.candidate_selector = SimpleNamespace(_eligible=lambda *_: definitions,
            select_async=AsyncMock(return_value=(definitions[:10], {"type": "tool_candidate_selection"})))
        guard = SimpleNamespace(check=lambda *_: SimpleNamespace(allowed=True))
        service = SimpleNamespace(db=None, registry=planner.catalog, run_policy=resolve_tool_run_policy("auto"),
                                  executor=SimpleNamespace(action_guard=guard))
        context = SimpleNamespace(query="核对资料", enabled=True, skill_context=None, recent_messages=[],
                                  service=service, persistence=None)
        agent = dict(clock_date="2026-12-16", planning_tokens=0, compactions=0)
        state = dict(agent_state=agent, routed_query=context.query, sources=[], observations=[], round_index=1)

        async def run(window):
            runtime = PlannerRuntime("test", "", None, "test", window, 512)
            await decide_agent_step(planner, state, context, runtime)
            self.assertLessEqual(runtime.diagnostics["planner_input_tokens"] + 512, window)
            return model.requests[-1]

        full = await run(32768)
        self.assertEqual((len(full["tools"]), len(full["catalog"])), (10, 40))
        revoked = definitions.pop(0).tool_key
        selector.select_async.return_value = ([], {"type": "tool_candidate_selection"})
        agent["focus"] = ",".join([revoked] + [row.tool_key for row in definitions[-6:]])
        after = await run(32768)
        self.assertNotIn('"' + revoked + '"', json.dumps(after))
        self.assertEqual(len(after["tools"]), 15)
        self.assertEqual(after["tools"][0]["tool_key"], definitions[-6].tool_key)
        agent["planning_tokens"] = 0
        context.recent_messages = [{"role": "user", "content": "上一轮的信息"},
                                   {"role": "assistant", "content": "最近的回复"}]
        narrow = await run(2200)
        self.assertLess(len(narrow["tools"]), 15)
        self.assertEqual(narrow["tools"][0], after["tools"][0])
        self.assertIn("最近的回复", str(narrow["history"]))

    async def test_natural_discovery_preempts_full_remembered_window_and_rechecks_revocation(self):
        planner = LLMToolPlanner()
        focus = "我需要模拟洪峰传播速度"
        model = planner.chat_provider = ScriptedModel({"action": "discover", "focus": focus},
                                                     {"action": "discover", "focus": focus}, {"action": "finish"})
        seed = planner.catalog.get("workspace.files.list")
        old = [replace(seed, tool_key=f"old.{i:02}") for i in range(12)]
        target = replace(seed, tool_key="water.model", display_name="流域模型", description="模拟洪峰传播并计算速度")
        planner.catalog._definitions = {tool.tool_key: tool for tool in [*old, target]}
        guard = SimpleNamespace(check=lambda *_: SimpleNamespace(allowed=True))
        service = SimpleNamespace(db=None, registry=planner.catalog, run_policy=resolve_tool_run_policy("auto"),
                                  executor=SimpleNamespace(action_guard=guard))
        context = SimpleNamespace(query="查找工作区文件", enabled=True, skill_context=None, recent_messages=[],
                                  service=service, persistence=None)
        agent = dict(clock_date="2026-12-16", planning_tokens=0, compactions=0)
        state = dict(agent_state=agent, routed_query=context.query, sources=[], observations=[], round_index=1)
        runtime = PlannerRuntime("test", "", None, "test", 2048, 512)

        async def step():
            plan = await decide_agent_step(planner, state, context, runtime)
            self.assertLessEqual(runtime.diagnostics["planner_input_tokens"] + 512, runtime.max_input_tokens)
            agent["signal"] = control_signal(agent, plan)
            state["round_index"] += 1
            agent["focus"] = plan.agent_focus
            return model.requests[-1]

        first = await step()
        self.assertTrue(first["tools"])
        self.assertNotIn(target.tool_key, str(first))
        agent["used_tool_keys"] = list(agent["loaded_tool_keys"])
        found = await step()
        self.assertEqual(found["tools"][0]["tool_key"], target.tool_key)
        self.assertEqual(agent["signal"], "new_capability")
        self.assertIn("能力描述", model.calls[0]["messages"][0]["content"])
        planner.catalog._definitions.pop(target.tool_key)
        agent["focus"] = target.tool_key
        planner.candidate_selector.select_async = AsyncMock(side_effect=AssertionError("模型焦点不能发往外部"))
        self.assertNotIn(target.tool_key, str(await step()))

    async def test_discovery_cannot_override_original_skip_or_knowledge_only(self):
        planner = LLMToolPlanner()
        model = planner.chat_provider = ScriptedModel(*[{"action": "finish"}] * 4)
        guard = SimpleNamespace(check=lambda *_: SimpleNamespace(allowed=True))
        service = SimpleNamespace(db=None, registry=planner.catalog, run_policy=resolve_tool_run_policy("auto"),
                                  executor=SimpleNamespace(action_guard=guard))
        runtime = PlannerRuntime("test", "", None, "test", 2048, 512)
        for query, enabled in [("根据Redis知识库回答缓存策略，不使用外部工具。", True),
                               ("不要调用任何工具", True), ("好的", True), ("查找工作区文件", False)]:
            with self.subTest(query=query):
                context = SimpleNamespace(query=query, enabled=enabled, skill_context=None, recent_messages=[],
                                          service=service, persistence=None)
                agent = dict(clock_date="2026-12-16", planning_tokens=0, compactions=0,
                             focus="workspace.files.list", loaded_tool_keys=["workspace.files.read"])
                state = dict(agent_state=agent, routed_query=query, sources=[], observations=[], round_index=2)
                plan = await decide_agent_step(planner, state, context, runtime)
                self.assertEqual(plan.agent_action, "finish")
                self.assertFalse(model.calls)

    def test_wide_and_narrow_observations_keep_audited_batches(self):
        planner = LLMToolPlanner()
        read = "workspace.files.read"
        definition = planner.catalog.get(read)
        # 仅修改测试目录，真实工具仍按各自的审核配置控制摘录。
        planner.catalog._definitions[read] = replace(definition, evidence_projection={
            **definition.evidence_projection, "max_sources": 8})
        service = SimpleNamespace(registry=planner.catalog)
        context = SimpleNamespace(query="核对工作区资料", skill_context=None, recent_messages=[], service=service)
        sources = [ExternalSource("workspace_file_read", "workspace", "命中", "证据",
            metadata={"tool_key": read, "file_id": f"id-{i}", "call_id": "batch",
                      "raw": {"content": f"证据编号{i}" + "内容" * 100}}) for i in range(8)]
        categories = ["tool_execution_failed", "executor_exception", "quality_result_not_usable",
                      "duplicate_across_run", "duplicate_within_plan", "dependency_not_succeeded",
                      "duplicate_call_id", "schema_or_scope_blocked"]
        failures = [dict(source_type="tool_quality_feedback", tool_key=read, outcome="failed",
                         quality_status="invalid", next_action="block", error_category=category,
                         retryable=False, reasons=["私有"]) for category in categories]
        waits = [dict(source_type="agent_wait_result", round=3, metadata={"status": status})
                 for status in ("rejected", "succeeded")]
        state = dict(agent_state={"refs": [1]}, sources=sources, round_index=4,
                     observations=[*failures, failures[0], {**failures[0], "tool_key": "revoked"}, *waits])
        observation = prepare_observations(state, context)
        tokenizer = TokenizerEstimator(model_name="test")

        def render(limit):
            messages, tokens, _ = _messages(state, context, [{"tool_key": read, "read_only": True}],
                                             observation, tokenizer, limit, "")
            self.assertLessEqual(tokens, limit)
            self.assertNotIn("私有", str(messages))
            self.assertNotIn("revoked", str(messages))
            return json.loads(messages[-1]["content"])["execution"]

        wide = render(16384)
        self.assertEqual(sum(bool(row["excerpt"]) for row in wide["observations"]), 8)
        self.assertEqual(len(wide["recent_feedback"]), 10)
        self.assertEqual(sum(row.get("count", 1) for row in wide["recent_feedback"][:-2]), 9)
        narrow = render(1850)
        self.assertEqual(narrow["observations"][0]["ref"], 1)
        self.assertEqual(narrow["observations"][0]["excerpt"], wide["observations"][0]["excerpt"])
        self.assertLess(len(narrow["observations"]), 8)
        self.assertTrue(all(item in narrow["recent_feedback"] for item in waits))
