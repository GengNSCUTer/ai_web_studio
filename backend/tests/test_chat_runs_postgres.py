"""真实PostgreSQL验证任务创建/取消竞争、子进程退出和提交后重放。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, AsyncExitStack
from datetime import timedelta
import os
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from uuid import uuid4

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import State

from app.api.routes.chat_runs import subscribe_events
from app.core.migrations import upgrade_database
from app.models.chat_run import ChatRun
from app.models.message import Message
from app.models.user import User
from app.repositories.setting_repo import UserSettingRepository
from app.services.chat_event_listener import chat_event_listener_lifespan
from app.services.chat_run_service import ChatRunService
from app.services.runtime_lease import utcnow
from app.services.setting_service import SettingService
from backend.tests import test_chat_runs as unit


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要真实PG隔离数据库")
class ChatRunPostgresTest(unit.ChatRunTest):
    @classmethod
    def setUpClass(cls):
        source = make_url(os.environ["TEST_POSTGRES_URL"])
        cls.name = "aiws_chat_runs_" + uuid4().hex[:12]
        cls.admin = create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT")
        with cls.admin.connect() as db:
            db.execute(text(f'CREATE DATABASE "{cls.name}"'))
        cls.engine = create_engine(source.set(database=cls.name), pool_size=12, max_overflow=4)
        upgrade_database(cls.engine)
        cls.sessions = sessionmaker(cls.engine, expire_on_commit=False, autoflush=False)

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
            SettingService(UserSettingRepository(db)).get_or_create_user_settings("u")

    def tearDown(self):
        with self.engine.begin() as db:
            db.execute(text("TRUNCATE users CASCADE"))

    def test_deadline_sweep_racing_late_finish_records_one_expiry(self):
        rid = self.create()
        claim = self.call("claim_next", "worker")
        with self.sessions.begin() as db:
            db.get(ChatRun, rid).deadline_at = utcnow() - timedelta(seconds=1)
        with ThreadPoolExecutor(2) as pool:
            sweep = pool.submit(self.call, "reconcile")
            finish = pool.submit(self.call, "finish", claim, status="succeeded", content="迟到")
            self.assertEqual(sweep.result() + int(finish.result()), 1)
        snap = self.snapshot(rid)
        self.assertEqual((snap["status"], snap["error_code"], snap["content"]), ("expired", "run_total_timeout", ""))
        self.assertEqual(sum(event["type"] == "model_error" for event in self.events(rid)), 1)

    async def test_committed_events_wake_each_api_and_disconnect_falls_back_to_replay(self):
        run = self.create()
        claim = self.call("claim_next", "worker")
        after = self.snapshot(run)["last_event_id"]

        async def wait_for_state(listener, ready):
            async def check():
                while listener.ready != ready:
                    await asyncio.sleep(.01)
            await asyncio.wait_for(check(), 5)

        async with AsyncExitStack() as stack:
            listeners = []
            for _ in range(2):
                app = SimpleNamespace(state=State())
                await stack.enter_async_context(chat_event_listener_lifespan(app, self.engine.url, enabled=True))
                listener = app.state.chat_event_listener
                await wait_for_state(listener, True)
                listeners.append(listener)

            with listeners[0].subscribe(run) as wake:
                with self.sessions() as db:
                    row = db.get(ChatRun, run)
                    row.event_sequence += 1
                    db.flush()
                    db.rollback()
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(wake.wait(), .15)

            streams = [await stack.enter_async_context(aclosing(subscribe_events(
                run, "u", after=after, sessions=self.sessions, listener=listener))) for listener in listeners]
            reads = [asyncio.create_task(anext(stream)) for stream in streams]
            try:
                await asyncio.sleep(.15)
                self.call("append", claim, [{"type": "answer_delta", "text": "提交后唤醒"}])
                events = await asyncio.wait_for(asyncio.gather(*reads), 2)
                self.assertEqual(events[0], events[1])
                self.assertIn(f"id: {run}:{after + 1}", events[0])
                self.assertIn("提交后唤醒", events[0])
                reads = [asyncio.create_task(anext(streams[0]))]
                with self.engine.begin() as db:
                    killed = db.scalars(text("""
                        SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                        WHERE datname = current_database() AND application_name = 'aiws-api-chat-listener'
                    """)).all()
                self.assertEqual(killed, [True, True])
                await wait_for_state(listeners[0], False)
                self.call("append", claim, [{"type": "answer_delta", "text": "断线补读"}])
                event = await asyncio.wait_for(reads[0], .95)
                self.assertIn(f"id: {run}:{after + 2}", event)
                self.assertIn("断线补读", event)
                await wait_for_state(listeners[0], True)
            finally:
                for read in reads:
                    read.cancel()
                await asyncio.gather(*reads, return_exceptions=True)

    def test_concurrent_same_request_creates_exactly_one_turn(self):
        barrier = threading.Barrier(6)
        def submit(_):
            barrier.wait()
            return self.create("same")
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(submit, range(6)))
        self.assertEqual(len(set(results)), 1)
        with self.sessions() as db:
            self.assertEqual(len(list(db.scalars(select(Message)))), 2)

    def test_multiple_workers_cannot_claim_same_run(self):
        run = self.create()
        with ThreadPoolExecutor(max_workers=6) as pool:
            claims = list(pool.map(lambda i: self.call("claim_next", f"w{i}"), range(6)))
        self.assertEqual([claim.run_id for claim in claims if claim], [run])

    def test_only_one_empty_retry_can_reserve_the_remaining_generation(self):
        run_id = self.create()
        claim = self.call("claim_next", "worker")
        self.assertTrue(self.call("start_generation", claim))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.call("reserve_provider_retry", claim, "empty_response", 0), range(4)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(self.snapshot(run_id)["model_attempts"], 2)
        self.assertEqual(sum(e["type"] == "provider_retry" for e in self.events(run_id)), 1)

    def test_cancel_and_completion_concurrent_are_consistent(self):
        run = self.create()
        claim = self.call("claim_next", "worker")
        self.call("append", claim, [{"type": "answer_delta", "text": "部分"}])
        barrier = threading.Barrier(2)
        def finish():
            barrier.wait()
            return self.call("finish", claim, status="succeeded", content="完整")
        def cancel():
            barrier.wait()
            return self.call("cancel", run, "u")
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(finish), pool.submit(cancel)]
            for job in jobs:
                job.result(10)
        snap = self.snapshot(run)
        self.assertIn((snap["status"], snap["content"]), (("succeeded", "完整"), ("cancelled", "部分")))
        with self.sessions() as db:
            message = db.get(Message, snap["assistant_message_id"])
            self.assertEqual(message.content, snap["content"])
            self.assertEqual(message.status, "done" if snap["status"] == "succeeded" else "cancelled")

    async def test_background_stream_allows_independent_chat_to_finish_first(self):
        from app.models.user_setting import UserSetting
        from app.services.chat_provider_service import ChatStreamEvent
        from app.services.chat_run_worker import ChatRunWorker

        with self.sessions.begin() as db:
            config = db.scalar(select(UserSetting).where(UserSetting.user_id == "u"))
            config.provider_type, config.api_base_url = "openai-compatible", "http://127.0.0.1:1/v1"
            config.default_model, config.memory_enabled = "synthetic", False
        entered, resume = asyncio.Event(), asyncio.Event()
        calls = []

        class Provider:
            async def stream_chat_events(self, **kwargs):
                calls.append(kwargs["messages"])
                if len(calls) == 1:
                    entered.set()
                    await resume.wait()
                    yield ChatStreamEvent("answer_delta", "后台完成")
                else:
                    yield ChatStreamEvent("answer_delta", "交互先完成")
                yield unit.STOP

        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
        background = self.create("background", execution_mode="background", background_confirmed=True)
        slow = asyncio.create_task(worker.run_once("background"))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            interactive = self.create("interactive")
            self.assertTrue(await asyncio.wait_for(worker.run_once(), 10))
            self.assertEqual(self.snapshot(background)["status"], "running")
            self.assertEqual(self.snapshot(interactive)["content"], "交互先完成")
        finally:
            resume.set()
            await asyncio.wait_for(slow, 10)
        self.assertEqual(self.snapshot(background)["content"], "后台完成")
        self.assertEqual(len(calls), 2)

    def test_fixed_and_dynamic_workers_share_exactly_one_background_slot(self):
        from app.models.agent_runtime import AgentRun
        from app.services.durable_tool_runtime import DurableToolRunService

        dynamic = self.create(execution_mode="background", background_confirmed=True)
        with self.sessions() as db:
            db.add(AgentRun(id="fixed", user_id="u", runtime_kind="durable_tool_workflow",
                            status="queued", idempotency_key="fixed"))
            db.flush()
            db.add(DurableToolRunService._new_delivery("fixed", utcnow()))
            db.commit()
        barrier = threading.Barrier(2)

        def claim(fixed):
            with self.sessions() as db:
                barrier.wait()
                if fixed:
                    return DurableToolRunService(db).claim_next(owner="fixed")
                return ChatRunService(db).claim_next("dynamic", "background")
        with ThreadPoolExecutor(max_workers=2) as pool:
            [winner] = [row for row in pool.map(claim, (True, False)) if row]
        self.assertIn(winner.run_id, ("fixed", dynamic))
        interactive = self.create("interactive")
        self.assertEqual(self.call("claim_next", "c").run_id, interactive)

    def test_concurrent_turns_and_conversions_preserve_the_interactive_slot(self):
        from fastapi import HTTPException

        first, second = self.create("first"), self.create("second")
        barrier = threading.Barrier(2)

        def convert(run):
            barrier.wait()
            try:
                return self.call("to_background", run, "u", True)["id"]
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(convert, (first, second)))
        self.assertEqual(results.count(429), 1)
        self.call("cancel", first, "u")
        self.call("cancel", second, "u")
        cid = self.snapshot(first)["conversation_id"]

        def create(key):
            barrier.wait()
            try:
                return self.create(key, conversation_id=cid)
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, ("a", "b")))
        self.assertEqual(results.count(409), 1)

    def test_process_dies_after_partial_commit_requeues_before_restart_generation(self):
        self._kill_after_partial("interactive")

    def test_background_process_death_fences_late_writer_after_recovery(self):
        self._kill_after_partial("background")

    def _kill_after_partial(self, mode):
        from app.services.chat_run_service import ChatClaim
        run = self.create(execution_mode=mode, background_confirmed=mode == "background")
        env = {**os.environ, "TEST_CHAT_DATABASE": self.engine.url.render_as_string(hide_password=False),
               "TEST_CHAT_RUN": run, "TEST_CHAT_MODE": mode}
        code = '''
import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import State
from app.services.chat_run_service import ChatRunService
engine=create_engine(os.environ["TEST_CHAT_DATABASE"])
with sessionmaker(engine)() as db:
 service=ChatRunService(db)
 claim=service.claim_next("dead-worker", os.environ["TEST_CHAT_MODE"])
 service.start_generation(claim)
 service.append(claim,[{"type":"answer_delta","text":"崩溃前已保存"}])
os._exit(17)
'''
        result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 17, result.stderr.decode()[-500:])
        with self.sessions() as db:
            db.get(ChatRun, run).lease_expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
        self.assertEqual(self.call("reconcile"), 1)
        second = self.call("claim_next", "new-worker", mode)
        self.assertFalse(self.call("append", ChatClaim(run, "dead-worker", 1), [{"type": "answer_delta", "text": "迟到"}]))
        self.assertIsNotNone(second)
        snap = self.snapshot(run)
        self.assertEqual((snap["status"], snap["content"], snap["model_attempts"]),
                         ("running", "崩溃前已保存", 1))
        self.assertTrue(self.call("start_generation", second))
        self.assertEqual((self.snapshot(run)["content"], self.snapshot(run)["model_attempts"]), ("", 2))

    async def test_uncancellable_adapter_late_result_is_rejected_by_real_executor(self):
        from backend.tests import test_tool_executor as fixtures
        from app.services.chat_run_guard import current_chat_guard
        from app.services.chat_run_worker import ChatRunWorker
        from app.services.tools.catalog import ToolCatalog
        from app.services.tools.schemas import PlannedToolCall

        run = self.create()
        claim = self.call("claim_next", "A")
        worker = ChatRunWorker(session_factory=self.sessions, owner="A")
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        class SlowAdapter(fixtures.FakeAdapterRunner):
            async def run(adapter, **kwargs):
                calls.append(1)
                entered.set()
                # 模拟外部调用已经送达，无法撤回；取消只改变数据库任务执行权。
                await release.wait()
                return await super().run(**kwargs)

        executor = fixtures.ToolExecutor(catalog=ToolCatalog(), adapter_runner=SlowAdapter(),
                                        credential_resolver=fixtures.FakeCredentialResolver())
        call = PlannedToolCall(call_id="late", tool_key="web.tavily.search", provider="tavily",
            category="web_search", display_name="搜索", confidence=1, reason="受控迟到测试", arguments={"query": "public"})

        async def execute():
            token = current_chat_guard.set(lambda: worker._guard(claim))
            try:
                return await executor.execute(call)
            finally:
                current_chat_guard.reset(token)

        task = asyncio.create_task(execute())
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.to_thread(self.call, "cancel", run, "u")
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        self.call("finish", claim, status="cancelled")
        self.assertEqual(calls, [1])
        self.assertEqual(self.snapshot(run)["content"], "")
