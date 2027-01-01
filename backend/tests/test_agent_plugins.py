"""隔离 SQLite、离线模型和临时安装包，覆盖 Worker、图重放与成员。"""

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.services import agent_plugins as hooks
from app.services.agent_graph.agent_graph import run_tool_plan
from app.services.chat_run_worker import ChatRunWorker
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.tools.workflow import ToolWorkflowService
from backend.tests import test_agent_team as team, test_auto_agent as auto
from backend.tests import test_chat_runs as chat, test_tool_workflow as workflow


@contextmanager
def installed(*plugins, names=None):
    hooks._factories.cache_clear()
    entries = []
    for plugin in plugins:
        entry = Mock()
        entry.name = plugin.name
        entry.load.return_value = lambda item=plugin: item
        entries.append(entry)
    if names is None:
        names = ",".join(item.name for item in plugins)
    try:
        with patch.object(hooks, "settings", replace(hooks.settings, trusted_agent_plugins=names)), \
                patch("importlib.metadata.entry_points", return_value=entries) as scan:
            yield scan
    finally:
        hooks._factories.cache_clear()


def sample_plugin():
    return hooks.AgentPlugin("sample", "1.2", restrict=lambda event, value: False if event.stage == "answer_retry" else value)


class Dispatch(unittest.TestCase):
    def test_discovery_and_default(self):
        with installed() as scan, hooks.run_scope(resumed=False):
            self.assertEqual(hooks.restrict("parallel", 3), 3)
            scan.assert_not_called()
        with tempfile.TemporaryDirectory() as directory, patch.object(sys, "path", [directory, *sys.path]), \
                patch.object(hooks, "settings", replace(hooks.settings, trusted_agent_plugins="sample,serial_tools")):
            dist = Path(directory, "sample-1.2.dist-info")
            dist.mkdir()
            (dist / "entry_points.txt").write_text(
                "[aiws.agent_plugins]\nsample = backend.tests.test_agent_plugins:sample_plugin\n"
                "unselected = nonexistent:factory\n[aiws.tools]\nsample = nonexistent:factory\n")
            self.addCleanup(hooks._factories.cache_clear)
            with hooks.run_scope(resumed=False):
                self.assertEqual(hooks.versions(), [["sample", "1.2"], ["serial_tools", "1"]])
                self.assertFalse(hooks.restrict("answer_retry", True))
                self.assertEqual(hooks.restrict("parallel", 3), 1)

    def test_waterfall_immutability_observer_isolation_and_reverse_cleanup(self):
        seen, closed = [], []

        def broken(event):
            event.status = "approved"

        first = hooks.AgentPlugin("first", "1", broken, lambda event, value: value - {"write"},
                                  lambda: closed.append("first"))
        second = hooks.AgentPlugin("second", "1", seen.append,
            lambda event, value: seen.append(value) or value, lambda: closed.append("second"))
        with installed(second, first, names="first,second") as scan, self.assertLogs(hooks.logger), \
                hooks.run_scope(resumed=True):
            self.assertEqual(hooks.restrict("candidates", frozenset({"write", "read"})), {"read"})
            scan.assert_called_once_with(group="aiws.agent_plugins")
        self.assertEqual(seen, [hooks.Event("resume", "parent"), frozenset({"read"}),
                                hooks.Event("finish", "parent", "completed")])
        self.assertEqual(closed, ["second", "first"])
        self.assertEqual(hooks.versions(), [])

    def test_invalid_policy_config_or_escalation_fails_closed(self):
        for name in ["bad.entry", "missing", "serial_tools,serial_tools"]:
            with installed(names=name), self.assertRaises(hooks.AgentPolicyError), hooks.run_scope(resumed=False):
                self.fail()
        for seed, proposed in [(False, True), (2, True), (10, 11), (3, 0), (True, {"model": "other"}),
                               (frozenset({"read"}), frozenset({"write"}))]:
            plugin = hooks.AgentPlugin("bad", "1", restrict=lambda event, value: proposed)
            with installed(plugin), hooks.run_scope(resumed=False), self.assertRaises(hooks.AgentPolicyError):
                hooks.restrict("test", seed)
        for invalid in [sample_plugin()._replace(version=""), sample_plugin()._replace(restrict=asyncio.sleep)]:
            with installed(invalid), self.assertRaises(hooks.AgentPolicyError), hooks.run_scope(resumed=False):
                self.fail()


class WorkerAndGraph(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    create = auto.AutoAgentTest.create
    call = auto.AutoAgentTest.call
    fixture = auto.AutoAgentTest.fixture
    expire_and_claim = auto.AutoAgentTest.expire_and_claim
    run_agent = auto.AutoAgentTest.run_agent
    fake_prepare = chat.ChatRunTest.fake_prepare
    snapshot = chat.ChatRunTest.snapshot

    async def test_worker_listener_failure_or_veto_never_resends(self):
        for failure in [False, True]:
            seen = []
            rid = self.create(str(failure), tool_run_mode="auto")

            def restrict(event, value):
                if event.stage == "answer_retry":
                    if failure:
                        raise RuntimeError("private-error")
                    return False
                return value

            class Provider:
                async def stream_chat_events(self, **kwargs):
                    yield chat.STOP

            with installed(hooks.AgentPlugin("sample", "1", seen.append, restrict)), self.fake_prepare():
                await ChatRunWorker(session_factory=self.sessions, provider_factory=Provider).run_once()
            snapshot = self.snapshot(rid)
            self.assertEqual((snapshot["status"], snapshot["model_attempts"]), ("failed", 1))
            self.assertEqual([e.stage for e in seen], ["start", "assemble", "assemble_finish", "answer_request",
                "answer_request_finish", "commit", "commit_finish", "finish"])
            self.assertEqual((seen[4].status, seen[-1].status), ("empty", "failed"))
            self.assertNotIn("private-error", str(snapshot))

    async def test_review_cannot_be_approved_by_observer(self):
        seen = []
        rid = self.create(tool_run_mode="auto")

        class Provider:
            async def stream_chat_events(self, **kwargs):
                yield chat.ChatStreamEvent("answer_delta", "private-draft")
                yield chat.STOP

            async def complete_chat(self, **kwargs):
                return '{"supported":false}'

        def observe(event):
            seen.append(event)
            return {"supported": True}

        with installed(hooks.AgentPlugin("sample", "1", observe)), self.fake_prepare(review_required=True):
            await ChatRunWorker(session_factory=self.sessions, provider_factory=Provider).run_once()
        self.assertNotIn("private-draft", str((self.snapshot(rid), seen)))
        self.assertEqual([e.stage for e in seen if e.stage.startswith("review")],
                         ["review", "review_request", "review_request_finish", "review_finish"])
        self.assertNotEqual(seen[-2].status, "passed")
        self.assertEqual(seen[-1], hooks.Event("finish", "parent", "completed"))

    async def test_cancel_at_commit_takes_precedence_over_model_completion(self):
        await self.check_terminal_commit("cancelled")

    async def test_deadline_at_commit_reports_expired(self):
        await self.check_terminal_commit("expired")

    async def check_terminal_commit(self, expected):
        from datetime import timedelta
        from app.models.chat_run import ChatRun
        from app.services.runtime_lease import utcnow

        rid = self.create(tool_run_mode="auto")
        seen = []

        class Provider:
            async def stream_chat_events(self, **kwargs):
                yield chat.ChatStreamEvent("answer_delta", "draft")
                yield chat.STOP

        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
        original = worker._call

        def before_commit(method, *args, **kwargs):
            if method == "finish":
                if expected == "cancelled":
                    original("cancel", rid, "u")
                else:
                    with self.sessions.begin() as db:
                        db.get(ChatRun, rid).deadline_at = utcnow() - timedelta(seconds=1)
            return original(method, *args, **kwargs)

        with installed(hooks.AgentPlugin("sample", "1", seen.append)), self.fake_prepare(), \
                patch.object(worker, "_call", before_commit):
            await worker.run_once()
        self.assertEqual(self.snapshot(rid)["status"], expected)
        self.assertEqual(seen[-1], hooks.Event("finish", "parent", expected))

    async def test_cancel_wins_over_listener_retry(self):
        def cancel(event, value):
            asyncio.current_task().cancel()
            return True

        async def retry():
            with hooks.run_scope(resumed=False):
                hooks.restrict("answer_retry", True)
                self.fail("取消后不应进入补试")

        with installed(hooks.AgentPlugin("sample", "1", restrict=cancel)), self.assertRaises(asyncio.CancelledError):
            await asyncio.create_task(retry())

    async def test_worker_cancel_closes_request_and_plugin(self):
        started = asyncio.Event()
        seen, closed = [], []
        self.create(tool_run_mode="auto")

        class Provider:
            async def stream_chat_events(self, **kwargs):
                started.set()
                await asyncio.Event().wait()
                yield chat.STOP

        plugin = hooks.AgentPlugin("sample", "1", seen.append, close=lambda: closed.append(True))
        with installed(plugin), self.fake_prepare():
            worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
            task = asyncio.create_task(worker.run_once())
            await asyncio.wait_for(started.wait(), 5)
            worker.request_stop()
            await asyncio.wait_for(task, 5)
        self.assertEqual([(e.stage, e.status) for e in seen[-4:]],
                         [("answer_request_finish", "cancelled"), ("commit", ""),
                          ("commit_finish", "interrupted"), ("finish", "interrupted")])
        self.assertEqual(closed, [True])

    async def test_real_graph_filters_before_planning_and_executes_only_permitted_read(self):
        _, _, store = self.fixture()
        seen, decisions = [], []

        def restrict(event, value):
            decisions.append((event, value))
            if event.stage == "candidates":
                return value & {"workspace.files.read"}
            return value

        model = auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}), {"action": "finish"})
        with installed(hooks.AgentPlugin("sample", "1", seen.append, restrict)), hooks.run_scope(resumed=False):
            result = await self.run_agent(store, model, "请读取工作区文件 notes.txt。")
        self.assertIn("短事务", result.context_text)
        self.assertEqual([t["tool_key"] for t in model.requests[0]["tools"]], ["workspace.files.read"])
        self.assertEqual([v for e, v in decisions if e.stage == "tool"], [{"workspace.files.read"}])
        self.assertTrue({"pre_step", "context", "plan_request", "plan_request_finish", "tool_start",
                         "tool_finish", "observe"}.issubset({e.stage for e in seen}))
        for secret in ["notes.txt", "短事务", "file_id", "api.example.test", store.claim.run_id]:
            self.assertNotIn(secret, str((seen, decisions)))

    async def test_saved_wave_cannot_bypass_current_policy_or_changed_version(self):
        rid, _, store = self.fixture()
        query = "请读取工作区文件 notes.txt。"
        model = auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}))
        plugin = hooks.AgentPlugin("guard", "1", restrict=lambda e, v: frozenset() if e.stage == "tool" else v)
        with installed(plugin), hooks.run_scope(resumed=False), self.assertRaises(hooks.AgentPolicyError):
            await self.run_agent(store, model, query)
        resumed = self.expire_and_claim(rid)
        with installed(plugin), hooks.run_scope(resumed=True), self.assertRaises(hooks.AgentPolicyError):
            await self.run_agent(resumed, model, query)
        for changed in [(), (sample_plugin(),), (plugin._replace(version="2", restrict=lambda e, v: v),)]:
            with installed(*changed), hooks.run_scope(resumed=True), self.assertRaises(ChatToolStateUnavailable):
                await self.run_agent(resumed, model, query)
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(resumed.attempts_used(), 0)

    async def test_fallback_checks_its_own_tool_key(self):
        executor = workflow.FailingFirstExecutor()
        service = ToolWorkflowService(executor=executor, registry=workflow.ToolCatalog(), max_tool_calls=2)
        call = workflow.PlannedToolCall("first", "amap.maps.weather", "amap", "weather", "天气", 1,
                                        "primary", arguments={"city": "深圳"})
        plan = workflow.ToolPlan("plan", "test", True, True, [call], fallback_tool_key="web.tavily.search")
        plugin = hooks.AgentPlugin("guard", "1", restrict=lambda e, v: v - {"web.tavily.search"} if e.stage == "tool" else v)
        with installed(plugin), hooks.run_scope(resumed=False), self.assertRaises(hooks.AgentPolicyError):
            await run_tool_plan(service, plan=plan, query="深圳天气")
        self.assertEqual([item.tool_key for item in executor.calls], ["amap.maps.weather"])


class MemberScope(unittest.TestCase):
    def test_real_members_receive_only_bound_plugins(self):
        graph = team.TeamGraph()
        self.addCleanup(graph.doCleanups)
        graph.setUp()
        seen, roles = [], []

        async def respond(name, turn, body):
            if name == "parent" and turn == 1:
                return team.team(team.delegate("a", file_ids=["selected"]),
                                 team.delegate("b", file_ids=["unselected"]))
            if name != "parent" and turn == 1:
                return auto.plan_call("workspace.files.list")
            return dict(action="finish")

        def restrict(event, value):
            if event.stage == "tool":
                roles.append(event.role)
            return value

        async def run():
            with hooks.run_scope(resumed=False):
                await graph.invoke()

        graph.respond = respond
        with installed(hooks.AgentPlugin("sample", "1", seen.append, restrict)) as scan:
            graph.loop.run(run())
            scan.assert_called_once_with(group="aiws.agent_plugins")
        events = [e.stage for e in seen if e.role == "member"]
        self.assertEqual(events.count("member_start"), 2)
        self.assertEqual(events.count("member_finish"), 2)
        self.assertEqual(events.count("tool_start"), 2)
        self.assertEqual(roles, ["member", "member"])


class QuickChatLifecycle(unittest.IsolatedAsyncioTestCase):
    setUp = chat.ChatRunTest.setUp
    tearDown = chat.ChatRunTest.tearDown
    create = chat.ChatRunTest.create
    snapshot = chat.ChatRunTest.snapshot
    knowledge_run = chat.ChatRunTest.knowledge_run
    offline_settings = staticmethod(chat.ChatRunTest.offline_settings)

    async def test_knowledge_review_policy_on_quick_chat(self):
        seen = []
        with installed(hooks.AgentPlugin("sample", "1", seen.append), names="sample,require_knowledge_review"):
            snap, _, calls = await self.knowledge_run("回答[KB1]")
        self.assertEqual(calls, ["draft", "review"])
        self.assertEqual(snap["citation_audit"]["answer_review_status"], "passed")
        stages = [e.stage for e in seen]
        for name in ("assemble", "memory", "knowledge", "execution", "answer_request", "review", "commit"):
            self.assertLess(stages.index(name), stages.index(name + "_finish"))
        self.assertLess(stages.index("review_finish"), stages.index("commit"))
        self.assertEqual(seen[-1].status, "completed")
        self.assertNotIn("测试用私有片段", str(seen))
        self.assertEqual(hooks.versions(), [])

    async def test_resume_without_original_plugin_fails_before_assembly(self):
        from app.services.chat_tool_runtime import ChatToolPersistence
        from app.services.chat_run_service import ChatRunService
        rid = self.create(tool_run_mode="quick_chat")
        with self.sessions() as db:
            claim = ChatRunService(db).claim_next("first")
        with installed(sample_plugin()), hooks.run_scope(resumed=False):
            ChatToolPersistence(self.sessions, claim).verify(bind_plugins=True)
        with self.sessions() as db:
            self.assertTrue(ChatRunService(db).interrupt(claim))
        seen = []
        with installed(hooks.AgentPlugin("sample", "2", seen.append)):
            await ChatRunWorker(session_factory=self.sessions).run_once()
        self.assertEqual(self.snapshot(rid)["error_code"], "agent_policy_denied")
        self.assertEqual([event.stage for event in seen], ["resume", "commit", "commit_finish", "finish"])


class BackgroundLifecycle(unittest.TestCase):
    from backend.tests.test_durable_tool_runtime import DurableToolRuntimeTest as _fixture
    setUp = _fixture.setUp
    tearDown = _fixture.tearDown
    _enqueue = _fixture._enqueue

    def test_fixed_steps_under_policy(self):
        from backend.tests import test_durable_tool_runtime as durable
        seen = []
        worker = durable.BackgroundAgentWorker(session_factory=self.SessionLocal,
                                                executor_factory=durable.SuccessfulExecutor)
        for deny in (False, True):
            seen.clear()
            rid = self._enqueue([dict(call_id="denied" if deny else "only", tool_key="workspace.files.list", arguments={})])
            def restrict(event, value):
                return frozenset() if deny and event.stage == "tool" else value
            with installed(hooks.AgentPlugin("sample", "1", seen.append, restrict)):
                self.assertTrue(asyncio.run(worker.run_once()))
            with self.SessionLocal() as db:
                self.assertEqual(db.get(durable.AgentRun, rid).status, "failed" if deny else "succeeded")
            self.assertTrue(all(event.role == "background" for event in seen))
            self.assertEqual(seen[-1].status, "failed" if deny else "completed")
            self.assertEqual([event.stage for event in seen if event.stage.startswith("tool_")],
                             [] if deny else ["tool_start", "tool_finish"])

        rid = self._enqueue([dict(call_id="resume", tool_key="workspace.files.list", arguments={})])
        claim = worker._claim()
        with installed(sample_plugin()), hooks.run_scope(resumed=False):
            durable.BackgroundToolInvocation(self.SessionLocal, claim, durable.SuccessfulExecutor).load()
        worker._release(claim, durable.utcnow())
        seen.clear()
        with installed(hooks.AgentPlugin("sample", "2", seen.append)):
            self.assertTrue(asyncio.run(worker.run_once()))
        self.assertFalse(any(event.stage == "tool_start" for event in seen))
        self.assertEqual(seen[-1].status, "failed")
        with self.SessionLocal() as db:
            self.assertEqual(db.get(durable.AgentRun, rid).status, "failed")


class CheckpointLayout(unittest.TestCase):
    def test_unknown_layout_refuses_recovery(self):
        from types import SimpleNamespace
        from app.services.agent_graph import checkpoint_layout as layout
        with self.assertRaises(ChatToolStateUnavailable):
            layout.channels(SimpleNamespace(checkpoint={"channels": {}}))
        for writes in (None, [(1, "partial")], [(1, "__return__", None)], [(1, "__return__", {"key": []})]):
            with self.assertRaises(ChatToolStateUnavailable):
                list(layout.task_returns(SimpleNamespace(pending_writes=writes), round_index=1))
