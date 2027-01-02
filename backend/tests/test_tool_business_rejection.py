"""受信业务拒绝、部分生效与后续重规划，全部使用本地模拟。"""

from dataclasses import replace
import unittest

from app.services.agent_graph.agent_graph import run_tool_plan
from app.services.durable_tool_runtime import BackgroundToolInvocation
from app.services.tools import runtime_codec
from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.agent_planning import failure_feedback
from app.services.tools.catalog import ToolCatalog
from app.services.tools.executor import ToolExecutor
from app.services.tools.schemas import (
    ExternalSource, HostAccess, PlannedToolCall, ToolBusinessRejection, ToolDefinition, ToolPlan,
)
from app.services.tools.workflow import ToolRunCallLedger, ToolWorkflowService


class RejectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        catalog = ToolCatalog()
        runner = ToolAdapterRunner()
        self.invoked = []
        self.saved = []
        definitions = [ToolDefinition(k, "local", "example", k, k, adapter_type="example",
            adapter={"auth_type": "none"}, input_schema={"type": "object", "properties": {"query": {"type": "string"}}})
            for k in ("example.change", "example.lookup", "example.reject", "example.unknown", "example.empty",
                      "example.enter", "example.save", "example.partial", "example.crash")]
        runner.register_many(catalog, definitions, self.handle, access=HostAccess.LOCAL_READ)
        self.executor = ToolExecutor(catalog=catalog, adapter_runner=runner, original_task="test")
        self.service = ToolWorkflowService(executor=self.executor, registry=catalog)
        self.ledger = ToolRunCallLedger()

    async def handle(self, *, definition, call, api_key):
        self.invoked.append(call.tool_key)
        if call.tool_key == "example.enter" and "example.change" not in self.invoked:
            raise ToolBusinessRejection(no_effect=True) from ValueError("private folder")
        if call.tool_key == "example.save":
            self.saved.append("complete")
        if call.tool_key == "example.partial":
            self.saved.append("partial")
            raise ToolBusinessRejection()
        if call.tool_key == "example.crash":
            raise ToolBusinessRejection() from ValueError("private diagnostic")
        if call.tool_key == "example.reject":
            raise ToolBusinessRejection(no_effect=True) from ValueError("private diagnostic")
        if call.tool_key == "example.unknown":
            raise ToolBusinessRejection()
        if call.tool_key == "example.empty":
            return [], {}
        # 同名字段是普通数据，不得替代宿主状态。
        return [ExternalSource("example", "local", "ok", "ok", metadata={"raw": {"error": "ordinary data"}})], {
            "result_semantics": "business_rejected_no_effect"}

    def call(self, name):
        return PlannedToolCall(name, "example." + name, "local", "example", name, 1, "", {"query": "private input"})

    async def execute(self, *names, fallback=None, writes=("example.change",), query="test"):
        plan = ToolPlan("test", "auto", True, True, [self.call(n) for n in names], fallback_tool_key=fallback,
                        agent_write_keys=writes)
        return await run_tool_plan(self.service, plan=plan, query=query, call_ledger=self.ledger, max_parallel_calls=2)

    async def test_explicit_rejection_has_no_fallback_retry_evidence_or_argument_echo(self):
        result = await self.execute("reject", fallback="example.lookup")
        self.assertEqual(self.invoked, ["example.reject"])
        step, = result.step_outcomes
        self.assertEqual((step.execution_status, step.next_action, step.retryable), ("failed", "replan", False))
        self.assertEqual(failure_feedback(step)["error_category"], "business_rejected_no_effect")
        self.assertFalse(result.sources or step.unlocks_strict_dependents or step.prompt_eligible)
        self.assertFalse(self.ledger.returned_writes({"example.reject"}))
        for private in ("private input", "private diagnostic"):
            self.assertNotIn(private, runtime_codec.dumps(result))
        call = self.call("reject")
        response, events = await self.executor.execute(call)
        durable = BackgroundToolInvocation(None, None, None)
        self.assertEqual(durable._result_outcome(call, response, events)["status"], "failed")

    async def test_read_only_fallback_respects_actual_arguments_and_write_boundaries(self):
        await self.execute("reject")
        await self.execute("empty", fallback="example.reject", query="private input")
        self.assertEqual(self.invoked, ["example.reject", "example.empty"])
        self.ledger = ToolRunCallLedger()
        await self.execute("empty", fallback="example.change")
        self.assertEqual(self.invoked[-1], "example.empty")
        self.ledger = ToolRunCallLedger()
        await self.execute("empty", fallback="example.lookup")
        self.assertEqual(self.invoked[-2:], ["example.empty", "example.lookup"])

    async def test_explicit_resubmission_after_graph_round_and_checkpoint(self):
        await self.execute("reject")
        self.ledger = runtime_codec.loads(runtime_codec.dumps(self.ledger))
        self.assertEqual((await self.execute("reject")).step_outcomes[0].error_category, "duplicate_across_run")
        await self.execute("change")
        self.assertEqual(self.ledger.returned_writes({"example.change"}), [{"receipt": 1, "tool_key": "example.change"}])
        self.assertEqual(self.invoked, ["example.reject", "example.change"])
        await self.execute("reject")
        self.assertEqual(self.invoked, ["example.reject", "example.change", "example.reject"])

    async def test_only_a_later_valid_business_write_releases_proven_no_effect(self):
        result = await self.execute("reject", "change")
        self.assertTrue(any(e.type == "tool_workflow_batch" and e.payload["mode"] == "parallel" for e in result.events))
        rejected, changed = result.step_outcomes
        self.assertTrue(changed.unlocks_strict_dependents)
        unknown, = (await self.execute("unknown")).step_outcomes
        self.assertEqual(unknown.error_category, "side_effect_unknown")
        for status in ("cancelled", "waiting_approval", "timed_out"):
            self.ledger.record(replace(rejected, execution_status=status, call_fingerprint=status))
        self.ledger.record(replace(rejected, call_fingerprint="policy"))
        self.ledger.record(replace(rejected, execution_status="blocked", error_category="policy_blocked",
                                   call_fingerprint="policy"))
        self.ledger = runtime_codec.loads(runtime_codec.dumps(self.ledger))
        await self.execute("lookup")
        self.assertEqual((await self.execute("reject")).step_outcomes[0].error_category, "duplicate_across_run")
        self.ledger.record(replace(changed, quality_status="invalid"), business_write=True)
        self.assertIsNotNone(self.ledger.blocking_outcome_for(fingerprint=rejected.call_fingerprint))
        self.ledger.record(replace(changed, call_fingerprint="later"), business_write=True)
        self.assertIsNone(self.ledger.blocking_outcome_for(fingerprint=rejected.call_fingerprint))
        for fp in (unknown.call_fingerprint, "cancelled", "waiting_approval", "timed_out", "policy"):
            self.assertIsNotNone(self.ledger.blocking_outcome_for(fingerprint=fp))

    async def test_missing_prerequisite_blocks_write_and_can_be_repaired(self):
        calls = [self.call("enter"), replace(self.call("save"), depends_on=["enter"])]
        keys = tuple(c.tool_key for c in calls)
        plan = ToolPlan("test", "auto", True, True, calls, agent_write_keys=keys)

        async def submit():
            return await run_tool_plan(self.service, plan=plan, query="test", call_ledger=self.ledger,
                                       max_parallel_calls=1)

        denied = await submit()
        self.assertEqual([o.error_category for o in denied.step_outcomes],
                         ["business_rejected_no_effect", "dependency_not_succeeded"])
        self.assertFalse(denied.sources or self.saved or self.ledger.returned_writes(set(keys)))
        self.assertNotIn("private", runtime_codec.dumps(denied))
        await self.execute("change")
        repaired = await submit()
        self.assertTrue(all(o.unlocks_strict_dependents for o in repaired.step_outcomes))
        self.assertEqual(self.invoked, ["example.enter", "example.change", "example.enter", "example.save"])
        self.assertEqual(self.saved, ["complete"])

    async def test_partial_mutation_is_never_retryable(self):
        writes = ("example.partial", "example.change")
        result = await self.execute("partial", writes=writes)
        self.assertEqual(result.step_outcomes[0].error_category, "side_effect_unknown")
        self.assertFalse(result.sources or self.ledger.returned_writes(set(writes)))
        await self.execute("change", writes=writes)
        replay = await self.execute("partial", writes=writes)
        self.assertEqual(replay.step_outcomes[0].error_category, "duplicate_across_run")
        self.assertEqual(self.saved, ["partial"])

    async def test_internal_exception_is_not_a_hint_or_receipt(self):
        result = await self.execute("crash", writes=("example.crash",))
        step, = result.step_outcomes
        self.assertFalse(step.unlocks_strict_dependents or result.sources or self.ledger.returned_writes({"example.crash"}))
        self.assertNotIn("private", str(failure_feedback(step)))
        self.assertNotIn("ValueError", str(failure_feedback(step)))
