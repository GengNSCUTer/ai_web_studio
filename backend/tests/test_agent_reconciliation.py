"""仅指定模型决策，工具、审批、工作区和运行日志走实际链路。"""

import json
import unittest

from sqlalchemy import select

from app.models.agent_runtime import AgentApproval
from app.models.project_file import ProjectFile
from backend.tests import test_agent_previous_turn as previous
from backend.tests.test_auto_agent import plan_call
from backend.tests.test_tool_plugin_guards import LOOKUP, QUOTE, StockPlugin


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

    async def test_quote_rechecks_current_batch_before_invocation(self):
        stock = StockPlugin()

        def quote_current(prompt):
            current = prompt["execution"]["observations"][0]["metadata"]
            return plan_call(QUOTE, dict(product=current["product"], batch=current["batch"]), "new")

        with stock.installed():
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
