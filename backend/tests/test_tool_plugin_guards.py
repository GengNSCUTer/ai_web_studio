"""受信本地工具的附加守卫与当前状态重验，使用合成商品和临时数据库。"""

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
import unittest
from unittest.mock import patch

from app.services.agent_graph.agent_graph import run_tool_plan
from app.services.tool_invocation_runtime import InvocationRuntimeError, ToolInvocationRuntime
from app.services.tools import runtime_codec
from app.services.tools.catalog import ToolCatalog
from app.services.tools.evidence_projection_profile import EVIDENCE_PROJECTION_PROFILE_VERSION
from app.services.tools.executor import ToolExecutor
from app.services.tools.preconditions import GuardResult, ToolGuard, guard_verifiers, planner_conditions
from app.services.tools.schemas import ExternalSource, HostAccess, PlannedToolCall, ToolDefinition, ToolPlan, tool_execution_snapshot
from app.services.tools.trusted_plugins import TrustedToolPlugin, load_plugins
from app.services.tools.workflow import ToolRunCallLedger, ToolWorkflowService
from backend.tests import test_chat_tool_recovery as recovery
from backend.tests.test_trusted_tool_plugins import configured


LOOKUP, QUOTE = "stock.lookup", "stock.quote"


class StockPlugin:
    def __init__(self):
        self.current = "B"
        self.checked = []
        self.invoked = []
        self.guard = ToolGuard(QUOTE, "current_batch", ("product", "batch"), self.check, verify_with=LOOKUP)
        self.plugin = TrustedToolPlugin("stock", "1.0.0", (self.tool(LOOKUP), self.tool(QUOTE)), self.handle,
                                        guards=(self.guard,))

    @staticmethod
    def tool(key):
        title = "查询商品当前在售批次" if key == LOOKUP else "获取指定商品批次的报价"
        fields = ["product"] if key == LOOKUP else ["product", "batch"]
        facts = ["product", "batch"] if key == LOOKUP else ["product", "batch", "price"]
        return ToolDefinition(key, "stock", "stock", title, title,
            when_to_use=["仅查询同一商品的当前批次报价。批次不明时先核实，不得擅自替换用户指定的批次。"]
                        if key == QUOTE else [],
            adapter_type="stock", adapter={"auth_type": "none"},
            evidence_projection=dict(version=EVIDENCE_PROJECTION_PROFILE_VERSION, mode="facts_only",
                allowed_source_types=["stock"], fact_paths={k: f"/metadata/{k}" for k in facts}),
            input_schema=dict(type="object", required=fields, additionalProperties=False,
                              properties={k: {"type": "string"} for k in fields}))

    def check(self, args):
        self.checked.append(dict(args))
        return GuardResult.SATISFIED if args["batch"] == self.current else GuardResult.UNMET

    async def handle(self, *, definition, call, api_key):
        self.invoked.append((call.tool_key, dict(call.arguments)))
        data = dict(product=call.arguments["product"], batch=self.current)
        if call.tool_key == QUOTE:
            data["price"] = 42
        return [ExternalSource("stock", "stock", definition.display_name, str(data), metadata={**data, "raw": data})], {}

    @contextmanager
    def installed(self):
        load_plugins.cache_clear()
        try:
            with configured("stock"), patch("app.services.tools.trusted_plugins.discover_plugins",
                                            return_value=[("stock", lambda: self.plugin)]):
                yield
        finally:
            load_plugins.cache_clear()


def quote(batch="B"):
    return PlannedToolCall("quote", QUOTE, "stock", "stock", "报价", 1, "", dict(product="pear", batch=batch))


class GuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stock = StockPlugin()

    def executor(self, **custom):
        self.stock.plugin = replace(self.stock.plugin, **custom)
        self.enterContext(self.stock.installed())
        return ToolExecutor(original_task="查询商品报价")

    async def run_calls(self, executor, *calls, ledger=None, fallback=None):
        workflow = ToolWorkflowService(executor=executor, registry=executor.catalog)
        plan = ToolPlan("test", "auto", True, True, list(calls), fallback_tool_key=fallback)
        return await run_tool_plan(workflow, plan=plan, query="报价", call_ledger=ledger, max_parallel_calls=1)

    def test_guard_must_belong_to_an_installed_plugin_and_reference_own_reader(self):
        stock = self.stock
        for changes in (dict(tool_key=LOOKUP), dict(tool_key="foreign.tool"), dict(name=""), dict(check=None),
                        dict(verify_with="workspace.files.read"), dict(verify_with=QUOTE),
                        dict(fields=("unknown",)), dict(fields=("product", "product"))):
            stock.plugin = replace(stock.plugin, guards=(replace(stock.guard, **changes),))
            with self.subTest(changes=changes), stock.installed(), self.assertRaises(ValueError):
                ToolCatalog()
        for invalid in (None, False, 0, float("inf")):
            stock.plugin = replace(stock.plugin, guards=(stock.guard,), timeout_s=invalid)
            with stock.installed(), self.assertRaises(ValueError):
                ToolCatalog()
        for name, kind in (("password", "string"), ("cookie", "string"), ("data", "object"), ("items", "array")):
            tool = stock.tool(QUOTE)
            tool.input_schema["properties"][name] = {"type": kind}
            stock.plugin = replace(stock.plugin, definitions=(stock.tool(LOOKUP), tool), timeout_s=1,
                                   guards=(replace(stock.guard, fields=(name,)),))
            with stock.installed(), self.assertRaises(ValueError):
                ToolCatalog()
        forged = replace(stock.tool(QUOTE), precondition=stock.guard.declaration(1))
        with self.assertRaises(ValueError):
            ToolCatalog._parse_record(vars(forged))
        with self.assertRaises(ValueError):
            ToolExecutor().adapter_runner.register(ToolCatalog(), forged, stock.handle, access=HostAccess.LOCAL_READ)

    def test_guard_lookup_only_links_visible_same_plugin_without_duplicates(self):
        catalog = self.executor().catalog
        target, reader = catalog.get(QUOTE), catalog.get(LOOKUP)
        visible = {QUOTE: target, LOOKUP: reader}
        self.assertEqual(guard_verifiers(visible, [target, target], []), [reader])
        self.assertEqual(guard_verifiers(visible, [], [QUOTE]), [reader])
        self.assertEqual(guard_verifiers(visible, [target, reader], []), [])
        self.assertEqual(guard_verifiers(visible, [target], [LOOKUP]), [])
        self.assertEqual(guard_verifiers({QUOTE: target}, [target], []), [])
        self.assertNotIn("verify_with", planner_conditions([dict(tool_key=QUOTE, precondition=target.precondition)])[QUOTE])
        for changes in (dict(plugin_identity=("other", "1.0.0")), dict(read_only=False),
                        dict(host_access=None), dict(enabled_by_default=False)):
            with self.subTest(changes=changes), patch.multiple(reader, **changes):
                self.assertFalse(guard_verifiers(visible, [target], []))

    def test_projection_and_snapshot(self):
        definition = self.executor().catalog.get(QUOTE)
        condition = definition.precondition
        item = dict(tool_key=QUOTE, precondition=condition)
        public = planner_conditions([item])[QUOTE]
        self.assertEqual(public, {"kind": "local_guard", "fields": ["product", "batch"]})
        self.assertEqual(definition.to_public_dict()["precondition"], public)
        self.assertEqual(planner_conditions([item, dict(tool_key=LOOKUP)])[QUOTE]["verify_with"], LOOKUP)
        snapshot = tool_execution_snapshot(definition)
        self.assertNotIn("current_batch", str(snapshot))
        for changes in (dict(name="different"), dict(fields=["batch"]), dict(timeout_s=3), dict(verify_with=None)):
            with patch.object(definition, "precondition", {**condition, **changes}):
                self.assertNotEqual(tool_execution_snapshot(definition), snapshot)

    async def test_missing_condition_is_repairable_without_receipt_retry_or_dependents(self):
        executor = self.executor()
        self.stock.current = "A"
        ledger = ToolRunCallLedger()
        dependent = replace(quote(), call_id="read", tool_key=LOOKUP, arguments={"product": "pear"}, depends_on=["quote"])
        result = await self.run_calls(executor, quote(), dependent, ledger=ledger)
        denied, blocked = result.step_outcomes
        self.assertEqual((denied.error_category, denied.next_action), ("precondition_unmet", "replan"))
        self.assertFalse(denied.retryable or denied.unlocks_strict_dependents or result.sources)
        self.assertEqual(blocked.execution_status, "blocked")
        self.assertFalse(self.stock.invoked or ledger.returned_writes({QUOTE}))
        self.assertFalse(any(e.type == "tool_call_start" for e in result.events))
        self.stock.current = "B"
        step, = (await self.run_calls(executor, quote(), ledger=ledger)).step_outcomes
        self.assertTrue(step.unlocks_strict_dependents)
        self.assertEqual(self.stock.invoked, [(QUOTE, quote().arguments)])

    async def test_guard_cannot_modify_input_or_see_other_fields_or_context(self):
        from contextvars import ContextVar
        marker = ContextVar("guard_test", default=None)
        captured = []

        def mutate(values):
            captured.append((dict(values), marker.get()))
            values["batch"] = "B"
            return GuardResult.SATISFIED

        marker.set("private")
        executor = self.executor(guards=(replace(self.stock.guard, fields=("batch",), check=mutate),))
        call = quote("A")
        result, events = await executor.execute(call)
        self.assertEqual(result.result_semantics, "precondition_unavailable")
        self.assertEqual(captured, [({"batch": "A"}, None)])
        self.assertEqual(call.arguments, quote("A").arguments)
        self.assertFalse(self.stock.invoked)
        self.assertNotIn("private", runtime_codec.dumps(events))

    async def test_unavailable_guard_and_existing_denial_block_fallback(self):
        def fail(values):
            raise RuntimeError("private failure")

        for check in (fail, lambda _: True, lambda _: None, lambda _: GuardResult.UNAVAILABLE):
            executor = self.executor(guards=(replace(self.stock.guard, check=check),))
            ledger = ToolRunCallLedger()
            result = await self.run_calls(executor, quote(), ledger=ledger, fallback=LOOKUP)
            step, = result.step_outcomes
            self.assertEqual((step.execution_status, step.next_action), ("blocked", "block"))
            self.assertFalse(step.unlocks_strict_dependents or step.retryable or self.stock.invoked)
            self.assertFalse(any(e.type == "tool_call_fallback" for e in result.events))
            self.assertTrue(any(e.type == "tool_result_quality_decision" for e in result.events))
            self.assertNotIn("private failure", runtime_codec.dumps(result))
            self.assertEqual((await self.run_calls(executor, quote(), ledger=ledger)).step_outcomes[0].error_category,
                             "duplicate_across_run")
        executor = self.executor(guards=(self.stock.guard,))
        executor.catalog.get(QUOTE).enabled_by_default = False
        result = await self.run_calls(executor, quote(), fallback=LOOKUP)
        self.assertFalse(self.stock.checked or self.stock.invoked)
        self.assertFalse(any(e.type == "tool_call_fallback" for e in result.events))

    async def test_timeout_and_cancel_ignore_late_satisfied(self):
        for cancel in (False, True):
            entered, finish, done = Event(), Event(), Event()

            def wait(_):
                entered.set()
                finish.wait(2)
                done.set()
                return GuardResult.SATISFIED

            executor = self.executor(guards=(replace(self.stock.guard, check=wait),), timeout_s=1 if cancel else .05)
            task = asyncio.create_task(executor.execute(quote()))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    self.assertEqual((await task)[0].result_semantics, "precondition_unavailable")
            finally:
                finish.set()
                self.assertTrue(await asyncio.to_thread(done.wait, 2))
            self.assertFalse(self.stock.invoked)


class GuardRecoveryTests(unittest.IsolatedAsyncioTestCase):
    setUp = recovery.ChatToolRecoveryTest.setUp
    tearDown = recovery.ChatToolRecoveryTest.tearDown
    fixture = recovery.ChatToolRecoveryTest.fixture
    create = recovery.ChatToolRecoveryTest.create
    call = recovery.ChatToolRecoveryTest.call
    expire_and_claim = recovery.ChatToolRecoveryTest.expire_and_claim

    async def test_checkpoint_rechecks_state_guard_contract_and_permission(self):
        from app.models.tool_config import WorkspaceToolSetting
        from app.services.chat_tool_runtime import ChatToolStateUnavailable

        stock = StockPlugin()
        with stock.installed():
            rid, _, first = self.fixture()
            with self.sessions() as db:
                executor = ToolExecutor(db=db, user_id="u", project_id="p", original_task="查询报价")
                reply = await first.checkpoint_reply(executor.execute, quote(), expected=executor, round_index=1)
                stored = runtime_codec.dumps(reply)
            resumed = self.expire_and_claim(rid)
            with self.sessions() as db:
                executor = executor.for_task(db)

                def read():
                    return resumed.read_checkpoint_reply(executor, quote(), runtime_codec.loads(stored), 1)[0]

                self.assertEqual(read().status, "success")
                stock.current = "C"
                with self.assertRaises(InvocationRuntimeError) as changed:
                    read()
                self.assertEqual(changed.exception.code, "artifact_scope_changed")
                for changes in (dict(version="2"), dict(guards=(replace(stock.guard, name="other"),))):
                    with patch.object(stock, "plugin", replace(stock.plugin, **changes)), stock.installed():
                        with self.assertRaises(InvocationRuntimeError) as mismatch:
                            read()
                        self.assertEqual(mismatch.exception.code, "tool_snapshot_mismatch")
                db.add(WorkspaceToolSetting(project_id="p", tool_key=QUOTE, is_enabled=False))
                db.commit()
                count = len(stock.checked)
                with self.assertRaises(ChatToolStateUnavailable):
                    read()
                self.assertEqual(len(stock.checked), count)
                self.assertEqual(len(stock.invoked), 1)


class BackgroundGuardTests(unittest.TestCase):
    def test_committed_result_is_not_reusable_when_condition_changes(self):
        from app.models.agent_runtime import AgentRun
        from app.services.durable_tool_runtime import BackgroundAgentWorker, BackgroundToolInvocation
        from backend.tests import agent_graph_fixtures, test_durable_tool_runtime
        fixture = test_durable_tool_runtime.DurableToolRuntimeTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        stock = StockPlugin()
        with stock.installed():
            rid = fixture._enqueue([dict(call_id="quote", tool_key=QUOTE, arguments=quote().arguments)])
            worker = BackgroundAgentWorker(session_factory=fixture.SessionLocal, owner="stock-test")
            self.assertTrue(asyncio.run(worker.run_once()))
            with fixture.SessionLocal() as db:
                run = db.get(AgentRun, rid)
                self.assertEqual(run.status, "succeeded")
                step = agent_graph_fixtures.call(db, rid)
                stock.current = "new"
                with self.assertRaises(InvocationRuntimeError) as denied:
                    BackgroundToolInvocation._verified_artifact(db, run, step, BackgroundToolInvocation._execution_scope(db, run))
                self.assertEqual(denied.exception.code, "artifact_scope_changed")
                self.assertEqual(len(stock.invoked), 1)
