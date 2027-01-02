"""受信业务拒绝、部分生效与后续重规划，全部使用本地模拟。"""

from dataclasses import replace
import json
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
from scripts.public_bfcl_multi import Turn, receipt
from scripts.public_bfcl_world import World, key


class RejectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        catalog = ToolCatalog()
        runner = ToolAdapterRunner()
        self.invoked = []
        definitions = [ToolDefinition(k, "local", "example", k, k, adapter_type="example",
            adapter={"auth_type": "none"}, input_schema={"type": "object", "properties": {"query": {"type": "string"}}})
            for k in ("example.change", "example.lookup", "example.reject", "example.unknown", "example.empty")]
        runner.register_many(catalog, definitions, self.handle, access=HostAccess.LOCAL_READ)
        self.executor = ToolExecutor(catalog=catalog, adapter_runner=runner, original_task="test")
        self.service = ToolWorkflowService(executor=self.executor, registry=catalog)
        self.ledger = ToolRunCallLedger()

    async def handle(self, *, definition, call, api_key):
        self.invoked.append(call.tool_key)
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


def simulated(domain, initial, tools):
    world = World(dict(involved_classes=[domain], initial_config={domain: initial}))
    docs = {name: dict(description=name, parameters=dict(type="dict", required=list(args),
            properties={k: {"type": v} for k, v in args.items()})) for name, args in tools.items()}
    return Turn("test", [], docs, world)


def command(*calls):
    return json.dumps(dict(action="call", preflight=dict(missing="none", ordered=True),
        calls=[dict(id=f"c{i}", tool_key=key(name), arguments=args) for i, (name, args) in enumerate(calls)]))


class SimulationTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_directory_blocks_write_and_can_be_repaired(self):
        turn = simulated("GorillaFileSystem", {"root": {"demo": {"contents": {}}}},
                         {"cd": {"folder": "string"}, "mkdir": {"dir_name": "string"}, "touch": {"file_name": "string"}})
        issues = set()
        turn.messages()
        cd = ("cd", {"folder": "private-folder"})
        touch = ("touch", {"file_name": "x"})
        await turn.step(command(cd, touch), issues)
        self.assertEqual(issues, {"business_rejected_no_effect", "dependency_not_succeeded"})
        self.assertEqual([e.name for e in turn.events], ["cd"])
        payload = json.loads(turn.messages()[1]["content"])["execution"]
        self.assertFalse(payload.get("returned_writes") or payload["observations"])
        hint, = [f for f in payload["recent_feedback"] if f["source_type"] == "tool_error_feedback"]
        self.assertTrue(hint["untrusted"])
        self.assertIn("No such", hint["display_text"])
        self.assertNotIn("private-folder", str(payload))
        self.assertEqual(json.loads(receipt(turn.events[0])), {"tool": "bfcl.cd", "status": "failed"})
        await turn.step(command(("mkdir", {"dir_name": "private-folder"})), issues)
        self.assertNotIn("No such", str(turn.messages()))
        await turn.step(command(cd, touch), issues)
        self.assertEqual([e.name for e in turn.events], ["cd", "mkdir", "cd", "touch"])
        self.assertIn("x", turn.world.snapshot()[0]["private-folder"])
        self.assertTrue(turn.events[0].failed)
        self.assertEqual(turn.markers, [
            dict(error=dict(succeeded=False, receipt=False, unlocks=False, dependents=1, executed=0, blocked=1)),
            {}, dict(repeat_of=1, changed=True), {}])

    async def test_partial_mutation_is_never_retryable(self):
        turn = simulated("VehicleControlAPI", {"engineState": "running"},
            {"setCruiseControl": {"speed": "float", "activate": "boolean", "distanceToNextVehicle": "float"},
             "set_navigation": {"destination": "string"}})
        issues = set()
        request = command(("setCruiseControl", dict(speed=121, activate=True, distanceToNextVehicle=999)))
        await turn.step(request, issues)
        self.assertEqual(issues, {"side_effect_unknown"})
        self.assertEqual(turn.world.sim.distanceToNextVehicle, 999)
        self.assertFalse(turn.state["sources"])
        await turn.step(command(("set_navigation", {"destination": "town"})), issues)
        self.assertFalse(turn.events[-1].failed)
        await turn.step(request, issues)
        self.assertEqual(len(turn.events), 2)

    async def test_internal_exception_and_sensitive_response_never_become_hints(self):
        def fail(folder):
            raise ValueError("private diagnostic")

        for handler in (fail, lambda folder: {"error": "private@invalid"}):
            turn = simulated("GorillaFileSystem", {"root": {"demo": {"contents": {}}}}, {"cd": {"folder": "string"}})
            turn.world.methods["cd"] = handler
            issues = set()
            await turn.step(command(("cd", {"folder": "private-folder"})), issues)
            if handler is fail:
                self.assertEqual(issues, {"side_effect_unknown"})
            payload = json.loads(turn.messages()[1]["content"])["execution"]
            self.assertNotIn("ValueError", str(payload))
            self.assertNotIn("private", str(payload))
            self.assertNotIn("tool_error_feedback", str(payload))
