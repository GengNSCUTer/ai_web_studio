"""从目录、输入合同、执行范围直至下一步可见事实的算术回归。"""

import unittest

from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.catalog import ToolCatalog
from app.services.tools.observation_projection import PlannerObservationProjection
from app.services.tools.schemas import PlannedToolCall, ToolExecutionFeedbackError
from app.services.tools.selector import ToolCandidateSelector
from app.services.tools.validation import ToolSchemaValidator, ToolSchemaValidationError


class LocalCalculationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.catalog = ToolCatalog()
        self.tool = self.catalog.get("calculation.compute")

    async def run_steps(self, *steps):
        tool = self.tool
        arguments = ToolSchemaValidator().validate(definition=tool, arguments={"steps": list(steps)})
        call = PlannedToolCall("c", tool.tool_key, tool.provider, tool.category, tool.display_name, 1, "", arguments)
        sources, _ = await ToolAdapterRunner().run(definition=tool, call=call, api_key=None)
        source, = sources
        self.assertEqual(source.source_type, "calculation")
        source.metadata.update(tool_key=tool.tool_key)
        projected, = PlannerObservationProjection.project_sources(
            round_index=2, sources=sources, definition_resolver=self.catalog.get_or_none)
        self.assertFalse(projected.get("excerpt"))
        self.assertNotIn("operands", str(projected))
        return projected["metadata"]

    def test_ordinary_local_tool_stays_inside_existing_scope(self):
        tool = self.tool
        self.assertTrue(tool.read_only)
        self.assertFalse(tool.credential_required)
        self.assertFalse(ToolActionGuard.is_network_tool(tool))
        self.assertTrue(ToolActionGuard(ActionScope("不联网，核算差额。", allow_external=False)).check(tool, {}).allowed)
        self.assertFalse(ToolActionGuard(ActionScope("不要使用工具")).check(tool, {}).allowed)
        selector = ToolCandidateSelector(self.catalog)
        self.assertNotIn(tool, selector._eligible("计算总数", {"workspace.files.read"}))
        self.assertIn(tool, selector._eligible("计算总数", {tool.tool_key}))
        tool.enabled_by_default = False
        self.assertNotIn(tool, selector._eligible("计算总数", None))

    async def test_steps_preserve_exact_fractions_and_round_only_on_request(self):
        p = await self.run_steps(dict(op="add", operands=[0.1, "0.2"]),
                                 dict(op="divide", operands=[1, 3]),
                                 dict(op="multiply", operands=["@2", 3]),
                                 dict(op="subtract", operands=["@3", "@1"], unit="元"),
                                 dict(op="percent", operands=["@4", 2], places=1))
        self.assertEqual(p["results"], "@1=0.3，@2=1/3，@3=1，@4=0.7元，@5=35.0%")
        self.assertEqual(p["value"], "35.0")
        q = await self.run_steps(dict(op="divide", operands=["-1.005", 1], places=2),
                                 dict(op="add", operands=["@1", 1]),
                                 dict(op="floor_divide", operands=[-7, 2]),
                                 dict(op="ceil_divide", operands=[13, 4], unit="箱"))
        self.assertEqual(q["results"], "@1=-1.01，@2=-0.01，@3=-4，@4=4箱")

    async def test_cannot_expand_steps_or_submit_code(self):
        for op, values in (("divide", [1, 0]), ("multiply", [True, 1]), ("subtract", ["@1", 1]),
                           ("add", ["1+2", 3]), ("add", ["1e999999", 3]), ("percent", [1, 2, 3]),
                           ("multiply", ["9"*64]*8), ("divide", [1, *(["9"*64]*8)])):
            with self.subTest(op=op), self.assertRaises((ToolSchemaValidationError, ToolExecutionFeedbackError)):
                await self.run_steps(dict(op=op, operands=values))
        step = dict(op="add", operands=[1, 2])
        for args in ([step]*17, [dict(step, places=100000)], [dict(step, unknown="1")]):
            with self.assertRaises(ToolSchemaValidationError):
                await self.run_steps(*args)
