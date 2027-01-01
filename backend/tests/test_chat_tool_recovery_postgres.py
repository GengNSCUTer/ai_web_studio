"""真实PG及os._exit验证Chat工具图接管；故障仅发生于隔离测试数据库。"""

from collections import Counter
from contextlib import ExitStack
import asyncio
from datetime import timedelta
import json
import multiprocessing
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, select, text, delete, func
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.migrations import upgrade_database
from app.models.agent_runtime import AgentRunAuditEvent, AgentRun
from app.services.agent_artifact_store import AgentArtifactStore
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.user import User
from app.services.chat_run_service import ChatClaim, ChatLeaseLost
from app.services.chat_tool_runtime import ChatToolPersistence
from app.services.chat_tool_checkpoint import ChatToolCheckpointIdentity, ChatToolPostgresSaver, CheckpointLeaseLost, chat_checkpointer
from app.services import agent_plugins
from app.services.agent_graph import agent_graph
from app.services.runtime_lease import utcnow
from app.services.tools.executor import ToolExecutor
from app.services.tools.schemas import ToolTraceEvent
from backend.tests import test_chat_tool_recovery as unit
from backend.tests.test_agent_plugins import installed


def crash_child(url, rid, claim, window):
    """运行正式图和真实文件适配器，仅在指定提交窗口终止进程。"""
    engine = create_engine(url)
    harness = unit.ChatToolRecoveryTest()
    harness.sessions = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    persistence = ChatToolPersistence(harness.sessions, claim)
    persistence.verify()
    original_execute = ToolExecutor._execute
    original_complete = persistence._complete_call
    original_writes = ChatToolPostgresSaver.aput_writes
    saved_read = asyncio.Event()

    async def execute(executor, call):
        with engine.begin() as db:
            db.execute(text("INSERT INTO chat_test_calls(call_id) VALUES (:call)"), {"call": call.call_id})
        if call.call_id == "B" and window in {"inflight_b", "parallel_pending_read"}:
            if window == "parallel_pending_read":
                await asyncio.wait_for(saved_read.wait(), timeout=10)
            os._exit(81)
        response, events = await original_execute(executor, call)
        if call.call_id == "A" and window in {"large_read", "large_store_only"}:
            response.sources[0].display_text += "\n" + "long-document-marker " * 8000
        if call.call_id == "A" and window == "large_no_sources":
            response.sources = []
            response.quality_metadata = {"structured": ["structured-only-marker " * 2800]}
            events.append(ToolTraceEvent("test_structured_tool_trace", {"data": "trace-only-marker " * 4400}))
        return response, events

    def complete_call(step_id, result):
        ref = original_complete(step_id, result)
        if window == "after_artifact":
            os._exit(81)
        return ref

    async def put_writes(saver, config, writes, task_id, task_path=""):
        tool_return = any(channel == "__return__" and "key" in value for channel, value in writes)
        if tool_return and window in {"large_store_only", "large_no_sources"}:
            os._exit(81)
        await original_writes(saver, config, writes, task_id, task_path)
        if tool_return:
            if window == "parallel_pending_read":
                saved_read.set()
            if window in {"after_artifact", "large_read"}:
                os._exit(81)
        if window in {"pending_plan", "protected_plan"} and any(
                channel == "__return__" and "plan" in value for channel, value in writes):
            os._exit(81)

    persistence._complete_call = complete_call
    calls = [harness.tool("A")]
    if window not in {"after_artifact", "protected_plan", "large_read", "large_store_only", "large_no_sources"}:
        calls.append(harness.tool("B", "workspace.files.list", depends=None if window == "parallel_pending_read" else ["A"]))
    if window == "protected_plan":
        calls[0] = harness.tool("A", "workspace.files.search")
        calls[0].arguments = {"query": "password=synthetic-private-marker"}
    planner = unit.FixedPlanner(calls)
    with ExitStack() as stack:
        stack.enter_context(patch.object(ToolExecutor, "_execute", execute))
        stack.enter_context(patch.object(ChatToolPostgresSaver, "aput_writes", put_writes))
        if window == "after_artifact":
            stack.enter_context(installed(agent_plugins.AgentPlugin("sample", "1", observe=lambda e: None)))
            stack.enter_context(agent_plugins.run_scope(resumed=False))
        asyncio.run(harness.context(persistence, planner))

@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要真实PG隔离数据库")
class ChatToolRecoveryPostgresTest(unit.ChatToolRecoveryTest):
    @classmethod
    def setUpClass(cls):
        source = make_url(os.environ["TEST_POSTGRES_URL"])
        cls.name = "aiws_chat_tools_" + uuid4().hex[:12]
        cls.admin = create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT")
        with cls.admin.connect() as db:
            db.execute(text(f'CREATE DATABASE "{cls.name}"'))
        cls.engine = create_engine(source.set(database=cls.name), pool_size=12, max_overflow=4)
        upgrade_database(cls.engine)
        cls.sessions = sessionmaker(cls.engine, expire_on_commit=False, autoflush=False)
        with cls.engine.begin() as db:
            db.execute(text("CREATE TABLE chat_test_calls(call_id text NOT NULL)"))

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        with cls.admin.connect() as db:
            db.execute(text(f'DROP DATABASE "{cls.name}" WITH (FORCE)'))
        cls.admin.dispose()

    def setUp(self):
        with self.sessions() as db:
            db.add_all([User(id="u", email="u@test.invalid"), User(id="v", email="v@test.invalid")])
            db.commit()

    def tearDown(self):
        with self.engine.begin() as db:
            db.execute(text("TRUNCATE users CASCADE"))
            db.execute(text("TRUNCATE chat_test_calls"))
            db.execute(text("TRUNCATE aiws_graph.store"))
            # 此历史配置表没有用户/项目外键，不能假设TRUNCATE users会级联它。
            db.execute(text("TRUNCATE workspace_tool_settings"))
            db.execute(text("TRUNCATE workspace_agent_policies"))

    async def test_real_process_exit_reuses_saved_upstream_and_native_checkpoints(self):
        rid, claim, first = self.fixture()
        process = multiprocessing.get_context("spawn").Process(target=crash_child,
            args=(self.engine.url.render_as_string(hide_password=False), rid, claim, "inflight_b"))
        process.start()
        await asyncio.to_thread(process.join, 30)
        self.assertFalse(process.is_alive())
        self.assertEqual(process.exitcode, 81)
        second = self.expire_and_claim(rid)
        calls = []
        original = ToolExecutor._execute
        async def execute(executor, call):
            calls.append(call.call_id)
            return await original(executor, call)
        planner = unit.FixedPlanner([])
        with patch.object(ToolExecutor, "_execute", execute):
            result = await self.context(second, planner)
        self.assertEqual(calls, ["B"])
        self.assertEqual(planner.count, 0)
        self.assertIn("短事务", result.context_text)
        with self.sessions() as db:
            self.assertEqual(Counter(db.scalars(text("SELECT call_id FROM chat_test_calls"))), {"A": 1, "B": 1})
            native = db.scalar(text("SELECT count(*) FROM aiws_graph.checkpoints"))
            self.assertGreater(native, 0)
            self.assertIsNone(db.scalar(select(AgentRunAuditEvent.id)))
            for value in db.scalars(text("SELECT checkpoint FROM aiws_graph.checkpoints")):
                self.assertNotIn("sources", value["channel_values"])
                self.assertNotIn("arguments", value["channel_values"])
        identity = ChatToolCheckpointIdentity(rid, "u", "p", second.claim.owner, second.claim.version)
        async with chat_checkpointer(self.engine.url, identity) as saver:
            state = await agent_graph._build_agent_graph(saver).aget_state(identity.config)
        self.assertNotIn("workflow_result", state.values)
        self.assertTrue(all(item._checkpoint_access for item in state.values["sources"]))
        self.assertTrue(any(event.type == "tool_workflow_step_outcome" for event in state.values["events"]))


    async def test_parallel_pending_writes_preserve_finished_read_across_process_exit(self):
        rid, claim, _ = self.fixture()
        process = multiprocessing.get_context("spawn").Process(target=crash_child,
            args=(self.engine.url.render_as_string(hide_password=False), rid, claim, "parallel_pending_read"))
        process.start()
        try:
            await asyncio.to_thread(process.join, 30)
            self.assertEqual(process.exitcode, 81)
        finally:
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 5)
        with self.sessions() as db:
            channels = set(db.scalars(text("SELECT DISTINCT channel FROM aiws_graph.checkpoint_writes")))
            self.assertIn("__return__", channels)
            from app.services.chat_tool_runtime import invocation_snapshot

            step, = invocation_snapshot(db, db.get(ChatRun, rid))
            self.assertEqual((step["tool_key"], step["status"], step["attempts"]), ("workspace.files.read", "succeeded", 1))
        calls = []
        original = ToolExecutor._execute

        async def execute(executor, call):
            calls.append(call.call_id)
            return await original(executor, call)

        second = self.expire_and_claim(rid)
        identity = ChatToolCheckpointIdentity(rid, "u", "p", second.claim.owner, second.claim.version)
        async with chat_checkpointer(self.engine.url, identity) as saver:
            saved = await saver.aget_tuple(identity.config)
            returns = [value for _, channel, value in saved.pending_writes if channel == "__return__"]
        self.assertEqual([(item["key"][1], bool(item["response"].sources)) for item in returns], [("A", True)])
        with patch.object(ToolExecutor, "_execute", execute):
            updated = await self.context(second, unit.FixedPlanner([]))
        self.assertEqual(calls, ["B"])
        self.assertIn("短事务", updated.context_text)

    async def _crash_before_large_read_task_write(self, window):
        rid, claim, _ = self.fixture()
        process = multiprocessing.get_context("spawn").Process(target=crash_child,
            args=(self.engine.url.render_as_string(hide_password=False), rid, claim, window))
        process.start()
        try:
            await asyncio.to_thread(process.join, 30)
            self.assertEqual(process.exitcode, 81)
        finally:
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 5)
        with self.sessions() as db:
            artifact, = AgentArtifactStore(db).for_run(db.get(ChatRun, rid), kind="chat_large_read")
            self.assertEqual(db.scalar(text("SELECT count(*) FROM aiws_graph.checkpoint_writes WHERE channel='__return__'")), 1)
            self.assertEqual(db.scalars(text("SELECT call_id FROM chat_test_calls")).all(), ["A"])
        return rid, artifact.content_json

    async def test_large_read_store_commit_before_task_write_is_reused_without_new_request(self):
        rid, payload = await self._crash_before_large_read_task_write("large_store_only")
        self.assertIn("long-document-marker", payload)
        second = self.expire_and_claim(rid)
        with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("Store 已提交，接管不能请求工具")):
            result = await self.context(second, unit.FixedPlanner([]))
        self.assertIn("短事务", result.context_text)
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            self.assertEqual(list(json.loads(run.tool_progress_json)["read_attempts"].values()), [1])
            self.assertEqual(len(AgentArtifactStore(db).for_run(run, kind="chat_large_read")), 1)

    async def test_large_structured_result_and_trace_without_sources_use_same_recovery(self):
        rid, payload = await self._crash_before_large_read_task_write("large_no_sources")
        from app.services.tools import runtime_codec as codec

        stored = codec.loads(payload)
        self.assertEqual(stored["result"][0].sources, [])
        self.assertLess(len(stored["result"][0].quality_metadata["structured"][0].encode()), 128 * 1024)
        event, = [event for event in stored["result"][1] if event.type == "test_structured_tool_trace"]
        self.assertLess(len(event.payload["data"].encode()), 128 * 1024)
        self.assertGreater(len(payload.encode()), 128 * 1024)
        second = self.expire_and_claim(rid)
        with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("无来源结果同样可恢复")):
            result = await self.context(second, unit.FixedPlanner([]))
        event, = [event for event in result.tool_events if event.type == "test_structured_tool_trace"]
        self.assertIn("trace-only-marker", event.payload["data"])
        with self.sessions() as db:
            largest = db.scalar(text("SELECT max(length(blob)) FROM aiws_graph.checkpoint_writes WHERE channel='__return__'"))
            self.assertLess(largest, 8192)
            self.assertFalse(db.scalar(text("""SELECT EXISTS (SELECT 1 FROM aiws_graph.checkpoint_blobs
                WHERE position(convert_to('trace-only-marker','UTF8') in blob)>0)""")))

    async def test_large_read_store_commit_before_task_write_survives_expired_tool_budget(self):
        import time

        rid, _ = await self._crash_before_large_read_task_write("large_store_only")
        second = self.expire_and_claim(rid)
        with patch("app.services.tools.run_policy.time.time", return_value=time.time() + 120), patch.object(
                ToolExecutor, "_execute", side_effect=AssertionError("超时后不能发起新的请求")):
            result = await self.context(second, unit.FixedPlanner([]))
        self.assertIn("短事务", result.context_text)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "tool_wall_clock_budget_exhausted")

    async def test_large_read_persists_reference_and_recovers_without_write_fence(self):
        import hashlib

        from app.services.chat_tool_runtime import invocation_snapshot
        from app.services.langgraph_store import transaction_store
        from app.services.tools import runtime_codec as codec

        rid, claim, _ = self.fixture()
        process = multiprocessing.get_context("spawn").Process(target=crash_child,
            args=(self.engine.url.render_as_string(hide_password=False), rid, claim, "large_read"))
        process.start()
        try:
            await asyncio.to_thread(process.join, 30)
            self.assertEqual(process.exitcode, 81)
        finally:
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 5)
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            saved, = AgentArtifactStore(db).for_run(run, kind="chat_large_read")
            self.assertIn("long-document-marker", saved.content_json)
            self.assertNotIn("operations", json.loads(run.tool_progress_json))
            step, = invocation_snapshot(db, run)
            self.assertEqual((step["status"], step["attempts"]), ("succeeded", 1))
            length = db.scalar(text("SELECT max(length(blob)) FROM aiws_graph.checkpoint_writes WHERE channel='__return__'"))
            self.assertLess(length, 8192)
            # 现有 Store 项可能只有来源内的身份。按原格式回放同一个 Task 回执。
            original_format = codec.loads(saved.content_json)
            original_format.pop("access")
            payload = codec.dumps(original_format)
            with transaction_store(db) as store:
                store.put(saved.item.namespace, saved.id, {**saved.item.value, "payload": payload,
                    "digest": hashlib.sha256(payload.encode()).hexdigest()}, index=False)
            db.commit()
        second = self.expire_and_claim(rid)
        with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("不能重做已提交的大结果调用")):
            result = await self.context(second, unit.FixedPlanner([]))
        self.assertIn("短事务", result.context_text)
        with self.sessions() as db:
            self.assertEqual(len(AgentArtifactStore(db).for_run(db.get(ChatRun, rid), kind="chat_large_read")), 1)
            self.assertFalse(db.scalar(text("""SELECT EXISTS (SELECT 1 FROM aiws_graph.checkpoint_blobs
                WHERE position(convert_to('long-document-marker','UTF8') in blob)>0)""")))
        from app.models.tool_config import WorkspaceToolSetting

        with self.sessions.begin() as db:
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        with self.assertRaisesRegex(ValueError, "权限.*变化"):
            await self.context(second, unit.FixedPlanner([]))

    async def test_deadline_after_parallel_exit_keeps_native_pending_read(self):
        import time

        rid, claim, _ = self.fixture()
        process = multiprocessing.get_context("spawn").Process(target=crash_child,
            args=(self.engine.url.render_as_string(hide_password=False), rid, claim, "parallel_pending_read"))
        process.start()
        try:
            await asyncio.to_thread(process.join, 30)
            self.assertEqual(process.exitcode, 81)
        finally:
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 5)
        second = self.expire_and_claim(rid)
        expired = time.time() + 120
        with patch("app.services.tools.run_policy.time.time", return_value=expired), patch.object(
                ToolExecutor, "_execute", side_effect=AssertionError("超时后不能发起新的调用")):
            result = await self.context(second, unit.FixedPlanner([]))
        self.assertIn("短事务", result.context_text)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "tool_wall_clock_budget_exhausted")

    async def test_real_exit_after_native_task_result_does_not_reexecute(self):
        rid, claim, first = self.fixture()
        process = multiprocessing.get_context("spawn").Process(target=crash_child,
            args=(self.engine.url.render_as_string(hide_password=False), rid, claim, "after_artifact"))
        process.start()
        await asyncio.to_thread(process.join, 30)
        self.assertEqual(process.exitcode, 81)
        with self.sessions() as db:
            self.assertEqual(AgentArtifactStore(db).for_run(db.get(ChatRun, rid)), [])
            self.assertEqual(db.scalar(text("SELECT count(*) FROM aiws_graph.checkpoint_writes WHERE channel='__return__'")), 2)
        second = self.expire_and_claim(rid)
        events = []
        plugin = agent_plugins.AgentPlugin("sample", "1", events.append)
        veto = plugin._replace(restrict=lambda e, v: frozenset() if e.stage == "tool" else v)
        with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("不得重做已提交工具")):
            with installed(veto), agent_plugins.run_scope(resumed=True), self.assertRaises(agent_plugins.AgentPolicyError):
                await self.context(second, unit.FixedPlanner([]))
            with installed(plugin), agent_plugins.run_scope(resumed=True):
                result = await self.context(second, unit.FixedPlanner([]))
        self.assertIn("短事务", result.context_text)
        self.assertEqual([e.stage for e in events if e.stage.startswith("tool_")], ["tool_reused"])

    async def test_process_exit_after_native_pending_plan_reuses_plan(self):
        rid, claim, first = self.fixture()
        process = multiprocessing.get_context("spawn").Process(target=crash_child,
            args=(self.engine.url.render_as_string(hide_password=False), rid, claim, "pending_plan"))
        process.start()
        await asyncio.to_thread(process.join, 30)
        self.assertEqual(process.exitcode, 81)
        with self.sessions() as db:
            self.assertEqual(db.scalar(text("SELECT count(*) FROM chat_test_calls")), 0)
            channels = set(db.scalars(text("SELECT DISTINCT channel FROM aiws_graph.checkpoint_writes")))
            self.assertIn("__return__", channels)
            self.assertNotIn("branch:to:execute", channels)
            self.assertNotIn("tool_state", channels)
        planner = unit.FixedPlanner([])
        result = await self.context(self.expire_and_claim(rid), planner)
        self.assertEqual(planner.count, 0)
        self.assertIn("短事务", result.context_text)

    async def test_protected_planner_arguments_resume_after_process_exit(self):
        rid, claim, _ = self.fixture()
        process = multiprocessing.get_context("spawn").Process(target=crash_child,
            args=(self.engine.url.render_as_string(hide_password=False), rid, claim, "protected_plan"))
        process.start()
        await asyncio.to_thread(process.join, 30)
        self.assertEqual(process.exitcode, 81)
        with self.sessions() as db:
            progress = db.get(ChatRun, rid).tool_progress_json
            self.assertIn("enc::", progress)
            self.assertNotIn("synthetic-private-marker", progress)
            blobs = db.scalars(text("SELECT blob FROM aiws_graph.checkpoint_writes WHERE channel='__return__'")).all()
            self.assertTrue(blobs)
            self.assertTrue(all(b"synthetic-private-marker" not in blob for blob in blobs))
        observed = []

        class FollowupPlanner(unit.FixedPlanner):
            async def plan(self, **kwargs):
                if not observed:
                    raise AssertionError("已落盘的第一轮模型请求不能重发")
                return await super().plan(**kwargs)

        planner = FollowupPlanner([])
        original = ToolExecutor._execute

        async def execute(executor, call):
            observed.append(call.arguments["query"])
            return await original(executor, call)

        with patch.object(ToolExecutor, "_execute", execute):
            await self.context(self.expire_and_claim(rid), planner, query="只搜索工作区文件名称")
        self.assertEqual(observed, ["password=synthetic-private-marker"])
        self.assertLessEqual(planner.count, 1)
        with self.sessions() as db:
            self.assertNotIn("protected_arguments", db.get(ChatRun, rid).tool_progress_json)

    async def test_stale_owner_native_checkpoint_write_denied(self):
        rid, claim, first = self.fixture()
        await self.context(first, unit.FixedPlanner([self.tool("A")]))
        identity = ChatToolCheckpointIdentity(rid, "u", "p", claim.owner, claim.version)
        async with chat_checkpointer(self.engine.url, identity) as saver:
            self.expire_and_claim(rid)
            with self.assertRaises(CheckpointLeaseLost):
                await saver.aput_writes(identity.config, [("phase", "old")], "late")

    async def test_checkpoint_rejects_other_thread_expired_owner_and_cancel(self):
        rid, claim, _ = self.fixture()
        identity = ChatToolCheckpointIdentity(rid, "u", "p", claim.owner, claim.version)
        foreign = ChatToolCheckpointIdentity(rid, "v", "p", claim.owner, claim.version)
        with self.assertRaises(CheckpointLeaseLost):
            async with chat_checkpointer(self.engine.url, foreign):
                self.fail("错误用户不应获得 Saver")
        async with chat_checkpointer(self.engine.url, identity) as saver:
            with self.assertRaises(CheckpointLeaseLost):
                await saver.aget_tuple({"configurable": {"thread_id": "chat-run:other"}})
            with self.sessions() as db:
                chat = db.get(ChatRun, rid)
                chat.lease_expires_at = utcnow() - timedelta(seconds=1)
                db.commit()
            with self.assertRaises(CheckpointLeaseLost):
                await saver.aput_writes(identity.config, [("phase", "expired")], "expired")
        second = self.expire_and_claim(rid).claim
        identity = ChatToolCheckpointIdentity(rid, "u", "p", second.owner, second.version)
        async with chat_checkpointer(self.engine.url, identity) as saver:
            self.call("cancel", rid, "u")
            with self.assertRaises(CheckpointLeaseLost):
                await saver.aput_writes(identity.config, [("phase", "cancelled")], "cancelled")

    async def test_delete_conversation_cascades_agent_and_native_threads(self):
        rid, _, first = self.fixture()
        await self.context(first, unit.FixedPlanner([self.tool("A")]))
        self.call("finish", first.claim, status="succeeded")
        with self.sessions() as db:
            db.delete(db.get(Conversation, "c"))
            db.commit()
            self.assertEqual(db.scalar(select(func.count()).select_from(AgentRun)), 0)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM aiws_graph.store")), 0)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM aiws_graph.runtime_threads")), 0)
