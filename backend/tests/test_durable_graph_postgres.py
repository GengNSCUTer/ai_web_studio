"""真实PG检查点与业务产物、租约写入、重试和版本兼容。"""

import asyncio
import json
import os
import time
import multiprocessing
import unittest
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.migrations import upgrade_database
from app.models.agent_runtime import AgentArtifact, AgentOutboxEvent, AgentRun, AgentStep
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.services.tools.executor import ToolExecutor
from app.models.user import User
from app.models.conversation import Conversation
from app.models.message import Message
from app.services.durable_checkpoint_service import (
    checkpoint_pool_lifespan,
)
from app.services.durable_tool_runtime import DurableToolRunService, BackgroundAgentWorker, BackgroundToolInvocation, utcnow
from backend.tests.test_durable_tool_runtime import SuccessfulExecutor, FailingExecutor


def crash_worker(url, window):
    """隔离子进程用真实退出模拟宕机；不把生产服务或其他账号放入故障范围。"""
    engine = create_engine(url)
    factory = sessionmaker(engine, expire_on_commit=False)

    class AuditExecutor(SuccessfulExecutor):
        async def execute(self, call):
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO graph_test_requests(call_id) VALUES (:call)"), {"call": call.call_id})
            return await super().execute(call)

    worker = BackgroundAgentWorker(session_factory=factory, owner="crash-worker", executor_factory=AuditExecutor)
    original_commit = BackgroundToolInvocation._commit
    original_read = BackgroundToolInvocation.read_checkpoint_reply

    class FaultExecutor(AuditExecutor):
        async def execute(self, call):
            if window == "before_execute":
                os._exit(81)
            return await super().execute(call)

    def commit(self, *args):
        result = original_commit(self, *args)
        if window == "after_commit":
            os._exit(81)
        return result

    def read(self, *args):
        if window == "after_native_reply":
            os._exit(81)
        return original_read(self, *args)

    worker.executor_factory = FaultExecutor
    BackgroundToolInvocation._commit = commit
    BackgroundToolInvocation.read_checkpoint_reply = read
    if window == "before_message":
        def stop_before_projection(db, run):
            os._exit(81)
        BackgroundAgentWorker._project_terminal_message = staticmethod(stop_before_projection)
    asyncio.run(worker.run_once())


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离PostgreSQL环境")
class DurableGraphPostgresTest(unittest.TestCase):
    def setUp(self):
        url = make_url(os.environ["TEST_POSTGRES_URL"])
        self.name = f"aiws_graph_test_{uuid4().hex[:12]}"
        self.admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
        with self.admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{self.name}"'))
        self.engine = create_engine(url.set(database=self.name))
        upgrade_database(self.engine)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        with self.factory() as db:
            user = User(email=f"{uuid4().hex}@graph.test", username="图测试")
            db.add(user)
            db.flush()
            project = Project(user_id=user.id, name="图工作区")
            db.add(project)
            db.flush()
            conversation = Conversation(user_id=user.id, project_id=project.id, title="图恢复原会话", model_name="test")
            db.add(conversation)
            db.commit()
            self.uid, self.pid, self.cid = user.id, project.id, conversation.id
        with self.engine.begin() as conn:
            conn.execute(text("CREATE TABLE graph_test_requests(id bigserial PRIMARY KEY, call_id text NOT NULL)"))

    def tearDown(self):
        self.engine.dispose()
        with self.admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{self.name}" WITH (FORCE)'))
        self.admin.dispose()

    def enqueue(self, calls=None):
        with self.factory() as db:
            run = DurableToolRunService(db).enqueue(user_id=self.uid, project_id=self.pid,
                conversation_id=self.cid, assistant_message_id=None, calls=calls or [
                    {"call_id": "list", "tool_key": "workspace.files.list", "arguments": {}}])
            return run.id

    def test_completed_job_keeps_business_artifact_and_removes_checkpoint(self):
        rid = self.enqueue()
        worker = BackgroundAgentWorker(session_factory=self.factory, owner="graph-a", executor_factory=SuccessfulExecutor)
        self.assertTrue(asyncio.run(worker.run_once()))
        with self.factory() as db:
            self.assertEqual(db.get(AgentRun, rid).status, "succeeded")
            self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), 1)
            self.assertEqual(db.scalar(text("SELECT count(*) FROM aiws_graph.runtime_threads")), 0)

    def test_retry_under_new_lease_reloads_business_state(self):
        rid = self.enqueue()
        worker = BackgroundAgentWorker(session_factory=self.factory, owner="graph-a", executor_factory=FailingExecutor)
        self.assertTrue(asyncio.run(worker.run_once()))
        with self.factory() as db:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
            self.assertEqual(step.status, "pending")
            event = db.scalar(select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == rid))
            self.assertEqual(event.status, "pending")
            self.assertEqual(db.scalar(text("SELECT count(*) FROM aiws_graph.runtime_threads WHERE runtime_key='background-run' AND step_id IS NULL")), 1)
        time.sleep(1.05)
        worker = BackgroundAgentWorker(session_factory=self.factory, owner="graph-b", executor_factory=SuccessfulExecutor)
        self.assertTrue(asyncio.run(worker.run_once()))
        with self.factory() as db:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
            self.assertEqual(step.status, "succeeded")
            self.assertEqual(step.attempts, 2)
            self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), 1)

    def test_unmarked_run_cannot_bypass_version_check(self):
        rid = self.enqueue()
        with self.factory() as db:
            run = db.get(AgentRun, rid)
            state = json.loads(run.planner_state_json)
            state.pop("runtime_engine")
            run.planner_state_json = json.dumps(state)
            db.commit()
        worker = BackgroundAgentWorker(session_factory=self.factory, owner="graph-old", executor_factory=SuccessfulExecutor)
        self.assertTrue(asyncio.run(worker.run_once()))
        with self.factory() as db:
            self.assertEqual(db.get(AgentRun, rid).status, "failed")
            self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), 0)
            self.assertEqual(db.execute(text("SELECT count(*) FROM aiws_graph.checkpoints")).scalar(), 0)

    def test_new_lease_uses_requeue_after_commit_and_worker_exit(self):
        """重排提交后执行者立即退出，新租约仍能按业务记录领取。"""
        from unittest.mock import patch
        rid = self.enqueue()
        first = BackgroundAgentWorker(session_factory=self.factory, owner="retry-old", executor_factory=FailingExecutor)
        original = first._release

        def stop(*args):
            original(*args)
            raise RuntimeError("模拟重排提交后退出")

        with patch.object(first, "_release", new=stop):
            self.assertTrue(asyncio.run(first.run_once()))
        with self.factory() as db:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
            event = db.scalar(select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == rid))
            self.assertEqual(step.status, "pending")
            self.assertEqual(event.status, "pending")
        time.sleep(1.05)
        second = BackgroundAgentWorker(session_factory=self.factory, owner="retry-new", executor_factory=SuccessfulExecutor)
        self.assertTrue(asyncio.run(second.run_once()))
        with self.factory() as db:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
            self.assertEqual(step.status, "succeeded")
            self.assertEqual(step.attempts, 2)
            self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), 1)

    def test_unknown_runtime_version_is_not_executed_as_legacy(self):
        from unittest.mock import Mock
        rid = self.enqueue()
        with self.factory() as db:
            run = db.get(AgentRun, rid)
            state = json.loads(run.planner_state_json)
            state["runtime_engine"] = "future-unsupported"
            run.planner_state_json = json.dumps(state)
            db.commit()
        factory = Mock()
        worker = BackgroundAgentWorker(session_factory=self.factory, executor_factory=factory)
        asyncio.run(worker.run_once())
        factory.assert_not_called()
        with self.factory() as db:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
            self.assertEqual(step.error_code, "unsupported_runtime_version")

    def test_managed_pool_is_closed_at_lifespan_exit(self):
        from app.services.durable_checkpoint_service import _pools, checkpoint_conninfo

        async def check():
            loop = asyncio.get_running_loop()
            key = checkpoint_conninfo(self.engine.url)
            async with checkpoint_pool_lifespan(self.engine.url):
                pool = _pools[loop][key]
                self.assertFalse(pool.closed)
                async with checkpoint_pool_lifespan(self.engine.url):
                    self.assertIs(_pools[loop][key], pool)
            self.assertTrue(pool.closed)
            self.assertNotIn(key, _pools[loop])

        asyncio.run(check())

    def crash_and_recover(self, window):
        calls = [{"call_id": "A", "tool_key": "workspace.files.list", "arguments": {}}]
        if window == "after_commit":
            calls.append({"call_id": "B", "tool_key": "workspace.files.list", "arguments": {}, "depends_on": ["A"]})
        rid = self.enqueue(calls)
        process = multiprocessing.get_context("spawn").Process(target=crash_worker,
            args=(self.engine.url.render_as_string(hide_password=False), window))
        process.start()
        process.join(25)
        try:
            self.assertFalse(process.is_alive(), "隔离故障进程未按预期退出")
            self.assertEqual(process.exitcode, 81)
        finally:
            if process.is_alive():
                process.kill()
                process.join(5)
        with self.factory() as db:
            if window in {"after_native_reply", "before_message"}:
                self.assertGreater(db.scalar(text("SELECT count(*) FROM aiws_graph.checkpoints")), 0)
            # 真正的独立进程已结束，测试加速租约到期，不等待生产90秒。
            for event in db.scalars(select(AgentOutboxEvent).where(
                AgentOutboxEvent.run_id == rid, AgentOutboxEvent.status == "running")):
                event.lease_expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
        engine = self.engine

        class AuditExecutor(SuccessfulExecutor):
            async def execute(self, call):
                with engine.begin() as conn:
                    conn.execute(text("INSERT INTO graph_test_requests(call_id) VALUES (:call)"), {"call": call.call_id})
                return await super().execute(call)

        worker = BackgroundAgentWorker(session_factory=self.factory, owner="recovery-worker", executor_factory=AuditExecutor)
        self.assertTrue(asyncio.run(worker.run_once()))
        with self.factory() as db:
            self.assertEqual(db.get(AgentRun, rid).status, "succeeded")
            self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), len(calls))
            self.assertEqual(db.query(Message).filter_by(conversation_id=self.cid, role="assistant").count(), 1)
            request_count = db.execute(text("SELECT count(*) FROM graph_test_requests WHERE call_id='A'")).scalar()
            self.assertEqual(request_count, 1)
            # 业务提交后只保存一份产物，图检查点被同事务清理。
            self.assertEqual(db.execute(text("SELECT count(*) FROM aiws_graph.runtime_threads")).scalar(), 0)

    def test_process_crash_before_external_execution_resumes(self):
        self.crash_and_recover("before_execute")

    def test_process_crash_after_native_reply_reuses_committed_artifact(self):
        self.crash_and_recover("after_native_reply")

    def test_process_crash_after_artifact_commit_does_not_repeat_completed_read(self):
        self.crash_and_recover("after_commit")

    def test_process_crash_before_result_message_rolls_back_and_projects_once(self):
        self.crash_and_recover("before_message")

    def test_deleting_run_cascades_native_checkpoint_data(self):
        rid = self.enqueue()
        worker = BackgroundAgentWorker(session_factory=self.factory, executor_factory=SuccessfulExecutor)
        asyncio.run(worker.run_once())
        with self.factory() as db:
            db.delete(db.get(AgentRun, rid))
            db.commit()
            for table in ("runtime_threads", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                self.assertEqual(db.execute(text(f"SELECT count(*) FROM aiws_graph.{table}")).scalar(), 0)

    def test_one_run_lease_executes_independent_steps_in_parallel(self):
        rid = self.enqueue([
            {"call_id": name, "tool_key": "workspace.files.list", "arguments": {}} for name in ("A", "B")
        ])

        async def execute():
            entered = asyncio.Queue()
            release = asyncio.Event()

            class BlockingExecutor(SuccessfulExecutor):
                async def execute(self, call):
                    await entered.put(call.call_id)
                    await release.wait()
                    return await super().execute(call)

            worker = BackgroundAgentWorker(session_factory=self.factory, owner="first", executor_factory=BlockingExecutor)
            other = BackgroundAgentWorker(session_factory=self.factory, owner="second", executor_factory=BlockingExecutor)
            running = asyncio.create_task(worker.run_once())
            try:
                calls = {await asyncio.wait_for(entered.get(), timeout=5) for _ in range(2)}
                self.assertEqual(calls, {"A", "B"})
                self.assertFalse(await other.run_once())
                with self.factory() as db:
                    events = db.scalars(select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == rid)).all()
                    self.assertEqual(len(events), 1)
                    self.assertEqual(events[0].lease_owner, "first")
            finally:
                release.set()
                await asyncio.wait_for(running, timeout=5)

        asyncio.run(execute())
        with self.factory() as db:
            self.assertEqual(db.get(AgentRun, rid).status, "succeeded")
            self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), 2)
            self.assertEqual(db.query(Message).filter_by(conversation_id=self.cid, role="assistant").count(), 1)

    def test_late_worker_cannot_save_artifact_after_real_takeover(self):
        rid = self.enqueue()

        async def execute():
            entered, release = asyncio.Event(), asyncio.Event()

            class HoldingExecutor(SuccessfulExecutor):
                async def execute(self, call):
                    entered.set()
                    await release.wait()
                    return await super().execute(call)

            first = BackgroundAgentWorker(session_factory=self.factory, owner="first", executor_factory=HoldingExecutor)
            running = asyncio.create_task(first.run_once())
            await entered.wait()
            with self.factory() as db:
                event = db.scalar(select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == rid))
                event.lease_expires_at = utcnow() - timedelta(seconds=1)
                db.commit()
                takeover = DurableToolRunService(db).claim_next(owner="second")
            release.set()
            await running
            with self.factory() as db:
                self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), 0)
                event = db.get(AgentOutboxEvent, takeover.outbox_id)
                self.assertEqual(event.lease_owner, "second")
                self.assertEqual(event.lease_version, takeover.version)
            second = BackgroundAgentWorker(session_factory=self.factory, owner="second", executor_factory=SuccessfulExecutor)
            await second.execute_run(takeover)

        asyncio.run(execute())
        with self.factory() as db:
            self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), 1)
            self.assertEqual(db.get(AgentRun, rid).status, "succeeded")

    def test_takeover_blocks_revoked_or_changed_source_from_binding_and_projection(self):
        from unittest.mock import patch

        for mode in ("permission", "version"):
            with self.subTest(mode=mode):
                private_body = f"验证专用旧正文 {mode}"
                with self.factory.begin() as db:
                    item = ProjectFile(project_id=self.pid, user_id=self.uid, kind="text", mime_type="text/plain",
                        file_name=f"{mode}.txt", storage_key=f"tests/{mode}", parsed_text=private_body)
                    db.add(item)
                    db.flush()
                    file_id = item.id
                rid = self.enqueue([
                    {"call_id": "A", "tool_key": "workspace.files.read", "arguments": {"file_id": file_id}},
                    {"call_id": "B", "tool_key": "workspace.files.read", "arguments": {}, "depends_on": ["A"],
                     "result_bindings": [{"source_call_id": "A", "source_path": "/sources/0/metadata/raw/file_id",
                                          "target_argument": "file_id", "required": True}]},
                ])
                worker = BackgroundAgentWorker(session_factory=self.factory, owner="before-revocation")
                claim = worker._claim()
                invocation = BackgroundToolInvocation(self.factory, claim, ToolExecutor)
                with self.factory() as db:
                    step_id = db.scalar(select(AgentStep.id).where(AgentStep.run_id == rid, AgentStep.call_id == "A"))
                receipt = asyncio.run(invocation.checkpoint_reply(step_id, 0))
                self.assertEqual(receipt["status"], "succeeded")
                self.assertEqual(set(receipt), {"step_id", "status", "attempt", "artifact_id"})
                with self.factory.begin() as db:
                    db.get(AgentOutboxEvent, claim.outbox_id).lease_expires_at = utcnow() - timedelta(seconds=1)
                    if mode == "permission":
                        db.add(WorkspaceToolSetting(project_id=self.pid, tool_key="workspace.files.read", is_enabled=False))
                    else:
                        db.get(ProjectFile, file_id).parsed_text = "用户已更新文件正文"
                with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("不得使用失效产物执行工具")):
                    self.assertTrue(asyncio.run(BackgroundAgentWorker(session_factory=self.factory, owner="takeover").run_once()))
                with self.factory.begin() as db:
                    self.assertEqual(db.get(AgentRun, rid).status, "failed")
                    step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid, AgentStep.call_id == "B"))
                    self.assertEqual((step.status, step.attempts), ("failed", 0))
                    self.assertEqual(step.error_code, "artifact_permission_changed" if mode == "permission" else "artifact_scope_changed")
                    messages = db.scalars(select(Message).where(Message.conversation_id == self.cid, Message.role == "assistant")).all()
                    self.assertTrue(all(private_body not in message.content for message in messages))
                    db.query(WorkspaceToolSetting).filter_by(project_id=self.pid).delete()

    def test_graph_handles_twelve_serial_steps_at_full_attempt_budget(self):
        from collections import Counter
        from unittest.mock import patch

        calls = [{"call_id": f"s{i}", "tool_key": "workspace.files.list", "arguments": {},
                  "depends_on": [f"s{i - 1}"] if i else []} for i in range(12)]
        rid = self.enqueue(calls)
        with self.factory.begin() as db:
            for step in db.scalars(select(AgentStep).where(AgentStep.run_id == rid)):
                step.max_attempts = 5
        counts = Counter()

        class FifthTryExecutor(SuccessfulExecutor):
            async def execute(self, call):
                counts[call.call_id] += 1
                executor = FailingExecutor() if counts[call.call_id] < 5 else SuccessfulExecutor()
                return await executor.execute(call)

        worker = BackgroundAgentWorker(session_factory=self.factory, executor_factory=FifthTryExecutor)
        with patch.object(BackgroundToolInvocation, "retry_delay", return_value=timedelta(0)):
            self.assertTrue(asyncio.run(worker.run_once()))
        with self.factory() as db:
            self.assertEqual(db.get(AgentRun, rid).status, "succeeded")
            self.assertEqual(counts, {f"s{i}": 5 for i in range(12)})
            self.assertEqual(db.query(AgentArtifact).filter_by(run_id=rid).count(), 12)

    def test_infrastructure_retry_limit_and_permanent_graph_failure_settle_run(self):
        from unittest.mock import patch
        from sqlalchemy.exc import TimeoutError as PoolTimeout

        worker = BackgroundAgentWorker(session_factory=self.factory, executor_factory=SuccessfulExecutor)
        rid = self.enqueue()
        with patch.object(worker, "execute_run", side_effect=PoolTimeout("test-only exception")):
            for attempt in range(1, 5):
                self.assertTrue(asyncio.run(worker.run_once()))
                with self.factory.begin() as db:
                    run = db.get(AgentRun, rid)
                    event = db.scalar(select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == rid))
                    self.assertEqual(json.loads(run.planner_state_json)["infrastructure_retries"], attempt)
                    self.assertEqual(run.status, "queued" if attempt < 4 else "failed")
                    self.assertEqual(event.error_code, "background_infrastructure_error")
                    step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
                    self.assertEqual(step.attempts, 0)
                    event.available_at = utcnow() - timedelta(seconds=1)
        rid = self.enqueue([{"call_id": "new", "tool_key": "workspace.files.list", "arguments": {}}])
        with patch.object(worker, "execute_run", side_effect=ValueError("故障细节不得入库")):
            self.assertTrue(asyncio.run(worker.run_once()))
        with self.factory() as db:
            run = db.get(AgentRun, rid)
            self.assertEqual(run.status, "failed")
            self.assertNotIn("infrastructure_retries", json.loads(run.planner_state_json))
            self.assertNotIn("故障细节", db.scalar(select(Message.content).where(Message.conversation_id == self.cid)
                .order_by(Message.created_at.desc()).limit(1)))

    def test_replay_same_event_advances_old_lease_version(self):
        rid = self.enqueue()
        with self.factory() as db:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
            step.max_attempts = 1
            db.commit()
        first = BackgroundAgentWorker(session_factory=self.factory, owner="old", executor_factory=FailingExecutor)
        asyncio.run(first.run_once())
        with self.factory() as db:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
            event = db.scalar(select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == rid))
            self.assertEqual(step.status, "dead_letter")
            old_version = event.lease_version
            DurableToolRunService(db).replay_dead_letter(run_id=rid, step_id=step.id, user_id=self.uid)
        second = BackgroundAgentWorker(session_factory=self.factory, owner="new", executor_factory=FailingExecutor)
        asyncio.run(second.run_once())
        with self.factory() as db:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == rid))
            self.assertEqual(step.status, "dead_letter")
            self.assertGreater(step.lease_version, old_version)
