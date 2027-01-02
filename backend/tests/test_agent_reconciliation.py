"""仅指定模型决策，工具、审批、工作区和运行日志走实际链路。"""

import json
import unittest
from unittest.mock import patch

from sqlalchemy import select

from app.models.agent_runtime import AgentApproval
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.services import agent_plugins
from app.services.tools.selector import ToolCandidateSelector
from backend.tests import test_agent_previous_turn as previous
from backend.tests.test_auto_agent import plan_call
from backend.tests.test_tool_plugin_guards import LOOKUP, QUOTE, StockPlugin


async def quote_only(selector, *, query, allowed_tool_keys, **kwargs):
    """模拟只检索到报价工具。授权范围、候选披露与执行器均走正式路径。"""
    ranked = [selector.catalog.get(QUOTE)] if QUOTE in allowed_tool_keys else []
    return ranked, selector._trace(query=query, candidates=[], reason="quote_only")


async def no_match(selector, *, query, **kwargs):
    return [], selector._trace(query=query, candidates=[], reason="no_match")


class ReconciliationTests(unittest.IsolatedAsyncioTestCase):
    setUp = previous.PreviousTurnTests.setUp
    chat = previous.PreviousTurnTests.chat

    async def test_stale_revision_relist_read_and_finish_without_write(self):
        await self.check_recovery("先按旧版本 old 尝试，版本有变就核对目录、以最新版为准。",
                                  dict(file_id="x", expected_revision_id="old"))

    async def test_invalid_id_has_no_evidence_and_can_relist(self):
        await self.check_recovery("先试旧标识 old，不存在就查目录核实。", dict(file_id="old"))

    async def check_recovery(self, instruction, initial):
        read = "workspace.files.read"

        def read_current(prompt):
            current = prompt["execution"]["observations"][0]["metadata"]
            return plan_call(read, {"file_id": current["first_file_id"]}, "current")

        run, prompts = await self.chat(
            "只读核对工作区里唯一文件的标记，" + instruction,
            plan_call(read, initial, "old"),
            plan_call("workspace.files.list", {}, "list"),
            read_current,
            dict(action="finish"), first=True, reply="标记为 QZ913。[T2]",
        )
        self.assertEqual(len(prompts), 4)
        error = prompts[1]["execution"]["recent_feedback"][0]
        self.assertEqual((error["outcome"], error["error_category"]), ("failed", "tool_execution_failed"))
        self.assertFalse(error["retryable"])
        self.assertFalse(prompts[2]["execution"]["recent_feedback"])
        self.assertFalse(prompts[1]["execution"]["observations"])
        self.assertIn("x.md", json.dumps(prompts[2]["execution"]))
        self.assertNotIn("QZ913", json.dumps(prompts[:3]))
        self.assertIn("QZ913", json.dumps(prompts[3]["execution"]))
        self.assertEqual(json.loads(run.context_json)["stats"]["external_agent_terminal_reason"], "completed")
        self.assertTrue(all(t["read_only"] for p in prompts for t in p["tools"]))
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(AgentApproval)))
            self.assertEqual(db.get(ProjectFile, "x").parsed_text, "核对专用标记 QZ913。")

    async def test_repeat_does_not_cancel_an_independent_lookup(self):
        read = "workspace.files.read"
        old = dict(file_id="x", expected_revision_id="old")
        batch = plan_call(read, old, "repeat")
        batch["calls"].extend(plan_call("workspace.files.list", {}, "locate")["calls"])
        run, prompts = await self.chat(
            "按旧版本 old 读取唯一文件，版本失效时核实目录并读取最新版。",
            plan_call(read, old, "first"), batch, plan_call(read, {"file_id": "x"}, "current"),
            dict(action="finish"), first=True, reply="核对标记 QZ913。[T2]",
        )
        self.assertEqual(len(prompts), 4)
        feedback = prompts[2]["execution"]["recent_feedback"][0]
        self.assertEqual((feedback["outcome"], feedback["error_category"]), ("blocked", "duplicate_across_run"))
        self.assertEqual(prompts[2]["execution"]["observations"][0]["metadata"]["first_file_id"], "x")
        step = next(row for row in prompts[2]["pending_targets"]["steps"] if row["tool_key"] == read)
        self.assertEqual(step["failures"], {"tool_execution_failed": 1})
        self.assertEqual(step["rejected"], 1)
        self.assertNotIn("QZ913", json.dumps(prompts[:3]))
        self.assertIn("QZ913", json.dumps(prompts[3]["execution"]))
        self.assertEqual(json.loads(run.context_json)["stats"]["external_agent_terminal_reason"], "completed")

    async def test_repeated_failed_read_stops_as_no_progress(self):
        read = "workspace.files.read"
        old = dict(file_id="x", expected_revision_id="old")
        run, prompts = await self.chat("按旧版本 old 只读核对工作区唯一文件。",
            plan_call(read, old, "once"), plan_call(read, old, "twice"), first=True, reply="版本已失效。")
        self.assertEqual(len(prompts), 2)
        self.assertEqual(json.loads(run.context_json)["stats"]["external_agent_terminal_reason"], "agent_no_progress")
        self.assertNotIn("QZ913", json.dumps(prompts))

    async def test_quote_only_route_exposes_verifier_and_uses_current_value(self):
        stock = StockPlugin()

        def check_batch(prompt):
            self.assertEqual([tool["tool_key"] for tool in prompt["tools"]], [QUOTE, LOOKUP])
            self.assertIn("批次不明时先核实", prompt["tools"][0]["description"])
            self.assertNotIn(LOOKUP, {item["tool_key"] for item in prompt.get("catalog", [])})
            return plan_call(prompt["preconditions"][QUOTE]["verify_with"], dict(product="pear"))

        def quote_current(prompt):
            facts = prompt["execution"]["observations"][0]["metadata"]
            return plan_call(QUOTE, {key: facts[key] for key in ("product", "batch")})

        with stock.installed(), patch.object(ToolCandidateSelector, "select_async", quote_only):
            _, prompts = await self.chat("请查询商品 pear 的当前报价。", check_batch, quote_current,
                                         dict(action="finish"), first=True, reply="报价 42。[T2]")
        self.assertEqual(stock.invoked, [(LOOKUP, dict(product="pear")), (QUOTE, dict(product="pear", batch="B"))])
        self.assertIn("42", json.dumps(prompts[-1]["execution"]))
        self.assertTrue(all(len(p["tools"]) == 2 for p in prompts))

    async def test_disabled_verifier_cannot_be_disclosed_from_guard(self):
        stock = StockPlugin()
        with stock.installed(), patch.object(ToolCandidateSelector, "select_async", quote_only):
            await self.chat("请查询当前报价。", dict(action="clarify"), first=True, reply="请指定商品。")
            with self.sessions.begin() as db:
                db.add(WorkspaceToolSetting(project_id="project", tool_key=LOOKUP, is_enabled=False))
            _, prompts = await self.chat("请查询商品 pear 当前报价。", dict(action="finish"), reply="未核实。")
        self.assertNotIn(LOOKUP, json.dumps(prompts))
        self.assertNotIn("verify_with", prompts[0]["preconditions"][QUOTE])
        self.assertFalse(stock.invoked)

    async def test_explicit_discovery_links_verifier_after_named_target(self):
        stock = StockPlugin()
        with stock.installed(), patch.object(ToolCandidateSelector, "select_async", no_match):
            _, prompts = await self.chat("请查询商品 pear 的当前报价。", dict(action="discover", focus=QUOTE),
                                         dict(action="finish"), first=True, reply="待核实。")
        self.assertFalse(prompts[0]["tools"])
        self.assertEqual([tool["tool_key"] for tool in prompts[1]["tools"]], [QUOTE, LOOKUP])
        self.assertEqual(prompts[1]["preconditions"][QUOTE]["verify_with"], LOOKUP)
        self.assertFalse(stock.invoked)

    async def test_plugin_filtered_verifier_does_not_expand_recovered_read_scope(self):
        stock = StockPlugin()
        restrict = agent_plugins.restrict

        def hide_reader(stage, keys, *args, **kwargs):
            allowed = restrict(stage, keys, *args, **kwargs)
            return allowed - {LOOKUP} if stage == "candidates" else allowed

        with stock.installed():
            with patch.object(ToolCandidateSelector, "select_async", quote_only), patch.object(
                    agent_plugins, "restrict", hide_reader):
                _, initial = await self.chat("请查询当前报价。", dict(action="clarify"), first=True, reply="请指定商品。")
            self.assertNotIn(LOOKUP, json.dumps(initial))
            with patch.object(ToolCandidateSelector, "select_async", no_match):
                _, restored = await self.chat("pear", dict(action="finish"), reply="待核实。")
        self.assertIn("prior_turn", restored[0])
        self.assertEqual([tool["tool_key"] for tool in restored[0]["tools"]], [QUOTE])
        self.assertNotIn("verify_with", restored[0]["preconditions"][QUOTE])
        self.assertFalse(stock.invoked)

    async def test_quote_rechecks_current_batch_before_invocation(self):
        stock = StockPlugin()

        def quote_current(prompt):
            current = prompt["execution"]["observations"][0]["metadata"]
            return plan_call(QUOTE, dict(product=current["product"], batch=current["batch"]), "new")

        with stock.installed(), patch.object(ToolCandidateSelector, "select_async", quote_only):
            run, prompts = await self.chat(
                "请查询商品 pear 当前在售批次的报价，原批次 A，若有变化请按最新批次查询。",
                plan_call(QUOTE, dict(product="pear", batch="A"), "old"),
                plan_call(LOOKUP, dict(product="pear"), "current"),
                quote_current,
                dict(action="finish"), first=True, reply="当前批次 B，报价 42。[T2]",
            )
        self.assertEqual(stock.invoked, [(LOOKUP, dict(product="pear")), (QUOTE, dict(product="pear", batch="B"))])
        self.assertEqual(stock.checked[0]["batch"], "A")
        self.assertEqual(stock.checked[-1]["batch"], "B")
        self.assertEqual(prompts[1]["execution"]["recent_feedback"][0]["error_category"], "precondition_unmet")
        self.assertFalse(prompts[1]["execution"]["observations"])
        review = prompts[2]["pending_targets"]["guard_review"]
        self.assertEqual(review, dict(target=QUOTE, ref=1, fields=["product", "batch"]))
        self.assertNotIn("guard_review", prompts[3]["pending_targets"])
        self.assertTrue(any(t["tool_key"] == QUOTE and t["status"] == "blocked"
                            for t in prompts[3]["pending_targets"]["steps"]))
        facts = prompts[2]["execution"]["observations"][0]["metadata"]
        self.assertEqual(facts["batch"], "B")
        self.assertNotIn("price", facts)
        self.assertEqual(prompts[3]["execution"]["observations"][0]["metadata"]["price"], "42")
        self.assertTrue(all(t["read_only"] for p in prompts for t in p["tools"]))
        self.assertEqual(json.loads(run.context_json)["stats"]["external_agent_terminal_reason"], "completed")
