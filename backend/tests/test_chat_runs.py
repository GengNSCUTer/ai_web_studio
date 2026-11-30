"""Chat专用任务的状态裁决、重放和取消；测试不访问在线Provider。"""

import asyncio
from contextlib import aclosing
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import *  # noqa: F403 - 注册全部业务表
from app.models.chat_run import ChatRun, ChatRunEvent, ChatRunMemoryTrigger
from app.models.user_memory import MemoryExtractionJob
from app.models.user import User
from app.models.message import Message
from app.schemas.message import ChatStreamRequest, ChatRegenerateRequest
from app.services.chat_execution_models import ChatExecutionContext
from app.services.chat_provider_service import ChatStreamEvent
from app.services.chat_run_service import ChatRunService, ChatClaim, ChatRunOutputBudgetExceeded
from app.services.chat_run_worker import ChatRunWorker
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.runtime_lease import utcnow
from app.api.routes.chat_runs import subscribe_events


class ChatRunTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine(f"sqlite:///{Path(self.tmp.name) / 'test.db'}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        with self.sessions() as db:
            db.add_all([User(id="u", email="u@test.invalid"), User(id="v", email="v@test.invalid")])
            db.commit()

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    def create(self, key="r1", **values):
        with self.sessions() as db:
            row = ChatRunService(db).create(user=db.get(User, "u"), request_id=key,
                payload=ChatStreamRequest(content="介绍事务", **values))
            return row.id

    def call(self, method, *args, **kwargs):
        with self.sessions() as db:
            return getattr(ChatRunService(db), method)(*args, **kwargs)

    def snapshot(self, run_id):
        with self.sessions() as db:
            return ChatRunService.snapshot(db.get(ChatRun, run_id))

    def client(self, user="u"):
        from app.api.deps import get_db, get_current_user
        from app.api.routes.chat_runs import router
        from app.api.resource_limits import chat_subscription_capacity
        app = FastAPI()
        app.include_router(router, prefix="/api")
        def database():
            with self.sessions() as db:
                yield db
        app.dependency_overrides[get_db] = database
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=user)
        app.dependency_overrides[chat_subscription_capacity] = lambda: None
        return TestClient(app)

    def test_tool_invocation_details_use_chat_id_and_expose_no_parameters(self):
        run = self.create()
        self.call("claim_next", "A")
        with self.sessions() as db:
            row = db.get(ChatRun, run)
            row.tool_progress_json = json.dumps({"operations": {"tool-step": {"id": "tool-step", "sequence": 1,
                "call_id": "1:read", "tool_key": "workspace.files.read", "status": "succeeded", "attempts": 1,
                "arguments_json": '{"content":"只保留在服务端"}', "arguments_hash": "hash"}}})
            db.commit()
        path = f"/api/chat/runs/{run}/tool-invocations"
        with self.client() as client:
            self.assertEqual(client.get(path).json(), {"status": "running", "steps": [
                {"id": "tool-step", "tool_key": "workspace.files.read", "status": "succeeded", "attempts": 1}]})
        with self.client(user="v") as client:
            self.assertEqual(client.get(path).status_code, 404)

    def test_sse_is_only_format_and_all_legacy_stream_routes_are_removed(self):
        run = self.create()
        claim = self.call("claim_next", "A")
        self.call("append", claim, [{"type": "answer_delta", "text": "中文结果"}])
        self.call("finish", claim, status="succeeded")
        with self.client() as client:
            for old in ("text-stream", "events-stream", "regenerate-last-stream", "edit-last-user-stream"):
                self.assertEqual(client.post("/api/chat/" + old, json={}).status_code, 404)
            response = client.get(f"/api/chat/runs/{run}/events")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
            self.assertIn("event: chat\ndata: ", response.text)
            self.assertIn("中文结果", response.text)
            self.assertIn(f"id: {run}:", response.text)
            self.assertEqual(response.headers["x-chat-run-id"], run)
            self.assertEqual(client.get(f"/api/chat/runs/{run}/events?format=ndjson").status_code, 422)
            self.assertEqual(client.get(f"/api/chat/runs/{run}/events?format=text").status_code, 422)
        from app.main import app
        self.assertNotIn("/api/chat/events-stream", {getattr(route, "path", None) for route in app.routes})

    def test_summary_rebuilding_keeps_specific_sse_error_and_retry_hint(self):
        run=self.create()
        claim=self.call('claim_next','A')
        self.call('finish',claim,status='failed',error_code='context_summary_rebuilding')
        with self.client() as client:
            response=client.get(f'/api/chat/runs/{run}/events')
            self.assertEqual(response.status_code,200)
            self.assertIn('context_summary_rebuilding',response.text)
            self.assertIn('较早对话正在后台恢复摘要',response.text)
            self.assertIn('"retryable": true',response.text)
            self.assertLess(response.text.index('"type": "model_error"'),
                            response.text.rindex('"type": "run_status"'))
        self.assertEqual(self.snapshot(run)['model_attempts'],0)

    def test_sse_cursor_ownership_and_header_recovery(self):
        run = self.create()
        claim = self.call("claim_next", "A")
        self.call("append", claim, [{"type": "answer_delta", "text": "正文"}])
        self.call("finish", claim, status="succeeded")
        last = self.snapshot(run)["last_event_id"]
        with self.client() as client:
            response = client.get(f"/api/chat/runs/{run}/events", headers={"Last-Event-ID": f"{run}:{last}"})
            self.assertIn('"type": "run_snapshot"', response.text)
            for invalid in (f"wrong:{last}", f"{run}:-1", f"{run}:999", "broken"):
                self.assertEqual(client.get(f"/api/chat/runs/{run}/events", headers={"Last-Event-ID": invalid}).status_code, 400)
        with self.client("v") as client:
            self.assertEqual(client.get(f"/api/chat/runs/{run}/events").status_code, 404)

    def test_duplicate_create_reuses_messages_and_rejects_changed_input(self):
        run = self.create()
        self.assertEqual(self.create(), run)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Message)), 2)
            with self.assertRaises(HTTPException) as cm:
                ChatRunService(db).create(user=db.get(User, "u"), request_id="r1", payload=ChatStreamRequest(content="其他"))
            self.assertEqual(cm.exception.status_code, 409)

    def test_account_quota_counts_background_runs_not_subscribers(self):
        self.create("1")
        self.create("2")
        with self.assertRaises(HTTPException) as cm:
            self.create("3")
        self.assertEqual(cm.exception.status_code, 429)

    def test_create_failure_rolls_back_entire_turn(self):
        with patch.object(ChatRunService, "_event", side_effect=RuntimeError("controlled")):
            with self.assertRaises(RuntimeError):
                self.create()
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Message)), 0)
            self.assertEqual(db.scalar(select(func.count()).select_from(ChatRun)), 0)

    def test_cancel_queued_is_terminal_and_repeat_is_noop(self):
        run = self.create()
        self.call("cancel", run, "u")
        first = self.snapshot(run)
        self.call("cancel", run, "u")
        self.assertEqual(self.snapshot(run)["last_event_id"], first["last_event_id"])
        self.assertIsNone(self.call("claim_next", "worker"))
        self.assertEqual(first["status"], "cancelled")

    def test_cancel_wins_over_late_completion_and_completion_wins_over_late_cancel(self):
        first = self.create()
        claim = self.call("claim_next", "worker")
        self.call("append", claim, [{"type": "answer_delta", "text": "部分"}])
        self.call("cancel", first, "u")
        self.assertFalse(self.call("append", claim, [{"type": "answer_delta", "text": "迟到"}]))
        self.call("finish", claim, status="succeeded")
        self.assertEqual(self.snapshot(first)["status"], "cancelled")
        second = self.create("second")
        claim = self.call("claim_next", "worker")
        self.call("finish", claim, status="succeeded", content="完整")
        count = self.snapshot(second)["last_event_id"]
        self.call("cancel", second, "u")
        self.assertEqual(self.snapshot(second)["status"], "succeeded")
        self.assertEqual(self.snapshot(second)["last_event_id"], count)

    def test_lease_expiry_requeues_partial_without_accepting_old_writer(self):
        run = self.create()
        claim = self.call("claim_next", "A")
        self.call("start_generation", claim)
        self.call("append", claim, [{"type": "answer_delta", "text": "已落库"}])
        with self.sessions() as db:
            db.get(ChatRun, run).lease_expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
        self.assertEqual(self.call("reconcile"), 1)
        second = self.call("claim_next", "B")
        self.assertIsNotNone(second)
        self.assertFalse(self.call("finish", claim, status="succeeded", content="覆盖"))
        snap = self.snapshot(run)
        self.assertEqual((snap["status"], snap["content"], snap["model_attempts"]), ("running", "已落库", 1))
        self.assertGreater(second.version, claim.version)

    def test_cross_user_read_and_cancel_are_denied(self):
        run = self.create()
        for method in ("owned", "cancel"):
            with self.assertRaises(HTTPException) as cm:
                self.call(method, run, "v")
            self.assertEqual(cm.exception.status_code, 404)

    def test_generation_superseded_is_fenced(self):
        run = self.create()
        claim = self.call("claim_next", "A")
        with self.sessions() as db:
            db.get(Message, db.get(ChatRun, run).assistant_message_id).generation_id = "new"
            db.commit()
        self.assertFalse(self.call("append", claim, [{"type": "answer_delta", "text": "旧"}]))
        self.assertEqual(self.snapshot(run)["error_code"], "generation_superseded")

    def test_queue_expiry_and_old_owner_version_are_rejected(self):
        first = self.create()
        with self.sessions() as db:
            db.get(ChatRun, first).queued_expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
        self.assertIsNone(self.call("claim_next", "A"))
        self.assertEqual(self.snapshot(first)["status"], "queued")
        self.assertEqual(self.call("reconcile"), 1)
        self.assertEqual(self.snapshot(first)["status"], "expired")
        second = self.create("second")
        claim = self.call("claim_next", "B")
        self.assertFalse(self.call("heartbeat", ChatClaim(second, "B", claim.version - 1)))
        self.assertFalse(self.call("finish", ChatClaim(second, "A", claim.version), status="succeeded"))

    def test_global_limit_and_output_budget_preserve_atomicity(self):
        from dataclasses import replace
        from app.core.config import settings
        first, second = self.create("one"), self.create("two")
        with patch("app.services.chat_run_service.settings", replace(settings, chat_run_global_concurrency=1,
                                                                      chat_run_max_chars=8)):
            claim = self.call("claim_next", "A")
            remaining = second if claim.run_id == first else first
            self.assertIsNone(self.call("claim_next", "B"))
            before = self.snapshot(claim.run_id)["last_event_id"]
            with self.assertRaisesRegex(ValueError, "budget"):
                self.call("append", claim, [{"type": "answer_delta", "text": "x" * 9}])
            self.assertEqual(self.snapshot(claim.run_id)["last_event_id"], before)
            self.assertEqual(self.snapshot(claim.run_id)["content"], "")
            self.call("finish", claim, status="failed", error_code="output_budget_exhausted")
            self.assertEqual(self.call("claim_next", "B").run_id, remaining)

    def test_success_enqueues_memory_and_failed_scan_is_retried(self):
        from app.services.memory_candidate_runtime import MemoryCandidateWorker, MemoryExtractionJobService

        run_id = self.create()
        claim = self.call("claim_next", "A")
        with self.sessions() as db:
            run = db.get(ChatRun, run_id)
            db.get(Message, run.user_message_id).content = "请记住：项目数据库用 PostgreSQL"
            db.commit()
        self.assertTrue(self.call("finish", claim, status="succeeded", content="收到"))
        worker = MemoryCandidateWorker(session_factory=self.sessions)
        with patch.object(MemoryExtractionJobService, "enqueue_after_turn", side_effect=RuntimeError):
            self.assertTrue(worker._consume_turn_trigger())
        with self.sessions() as db:
            trigger = db.get(ChatRunMemoryTrigger, run_id)
            self.assertIsNotNone(trigger)
            self.assertIsNone(db.scalar(select(MemoryExtractionJob.id)))
            trigger.available_at = utcnow()
            db.commit()
        self.assertTrue(worker._consume_turn_trigger())
        self.assertFalse(worker._consume_turn_trigger())
        with self.sessions() as db:
            self.assertIsNone(db.get(ChatRunMemoryTrigger, run_id))
            self.assertEqual(db.scalar(select(func.count()).select_from(MemoryExtractionJob)), 1)

    def test_cancelled_finish_does_not_enqueue_memory(self):
        run_id = self.create()
        claim = self.call("claim_next", "A")
        self.call("cancel", run_id, "u")
        self.call("finish", claim, status="succeeded", content="迟到回答")
        with self.sessions() as db:
            self.assertIsNone(db.get(ChatRunMemoryTrigger, run_id))

    def test_partial_message_checkpoint_and_terminal_flush(self):
        run_id = self.create()
        message_id = self.snapshot(run_id)["assistant_message_id"]
        claim = self.call("claim_next", "A")
        with self.sessions() as db:
            db.get(Message, message_id).updated_at = utcnow() - timedelta(seconds=3)
            db.commit()
        self.call("append", claim, [{"type": "answer_delta", "text": "甲"}])
        self.call("append", claim, [{"type": "answer_delta", "text": "乙"}])
        self.assertEqual(self.snapshot(run_id)["content"], "甲乙")
        with self.sessions() as db:
            self.assertEqual(db.get(Message, message_id).content, "甲")
        self.call("finish", claim, status="failed")
        with self.sessions() as db:
            self.assertEqual(db.get(Message, message_id).content, "甲乙")

    def test_idle_sse_reads_one_lightweight_query(self):
        from app.api.routes.chat_runs import _page

        run_id = self.create()
        tail = self.snapshot(run_id)["last_event_id"]
        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            _, rows = _page(run_id, "u", tail, self.sessions)
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)
        self.assertEqual(rows, [])
        self.assertEqual(len(statements), 1)
        self.assertNotIn("chat_runs.content", statements[0])

    async def test_cursor_at_terminal_tail_returns_snapshot(self):
        run = self.create()
        claim = self.call("claim_next", "A")
        self.call("finish", claim, status="succeeded", content="完整")
        snap = self.snapshot(run)
        events = [e async for e in subscribe_events(run, "u", after=snap["last_event_id"], sessions=self.sessions)]
        self.assertIn('"type": "run_snapshot"', events[0])
        self.assertIn("完整", events[0])

    async def test_oversized_review_finishes_failed_without_publishing_a_different_body(self):
        from dataclasses import replace
        from app.core.config import settings

        run = self.create()
        claim = self.call("claim_next", "A")
        self.call("append", claim, [{"type": "run_phase", "phase": "review"}])
        with patch("app.services.chat_run_service.settings", replace(settings, chat_run_max_chars=5)):
            self.call("finish", claim, status="succeeded", content="不得公开的超限正文")
        snapshot = self.snapshot(run)
        self.assertEqual((snapshot["status"], snapshot["error_code"], snapshot["content"]),
                         ("failed", "output_budget_exhausted", ""))
        events = [e async for e in subscribe_events(run, "u", after=0, sessions=self.sessions)]
        self.assertNotIn("不得公开的超限正文", "".join(events))
        self.assertNotIn('"type": "done"', "".join(events))
        with self.sessions() as db:
            self.assertEqual(db.get(Message, snapshot["assistant_message_id"]).content, snapshot["content"])

    async def test_replay_cursor_and_pruned_snapshot_do_not_generate(self):
        run = self.create()
        claim = self.call("claim_next", "A")
        self.call("append", claim, [{"type": "answer_delta", "text": "完整"}])
        self.call("finish", claim, status="succeeded")
        events = [e async for e in subscribe_events(run, "u", after=2, sessions=self.sessions)]
        self.assertIn('"text": "完整"', "".join(events))
        self.assertIn("event: chat", events[0])
        with self.sessions() as db:
            db.get(ChatRun, run).finished_at = utcnow() - timedelta(days=8)
            db.commit()
        self.call("prune_events")
        events = [e async for e in subscribe_events(run, "u", sessions=self.sessions)]
        self.assertIn('"type": "run_snapshot"', events[0])
        self.assertEqual(self.snapshot(run)["model_attempts"], 0)

    def fake_prepare(self, *, review_required=False):
        async def prepare(service, data):
            return ChatExecutionContext(service.conversation_repo, service.message_service,
                data.conversation, data.user_message, data.assistant_message, [], "test", "openai-compatible",
                "http://not-used.invalid", None, .2, 1, 100, [], {}, {}, None, False, None, [], [],
                generation_id=data.assistant_message.generation_id, review_required=review_required)
        return patch("app.services.chat_execution_service.ChatExecutionService.prepare_existing_turn_execution", prepare)

    async def test_close_subscription_worker_continues_and_replay_calls_model_once(self):
        run = self.create()
        start, release = asyncio.Event(), asyncio.Event()
        calls = []
        class Provider:
            async def stream_chat_events(self, **kwargs):
                calls.append(kwargs)
                yield ChatStreamEvent("answer_delta", "前100个Token" * 30)
                start.set()
                await release.wait()
                yield ChatStreamEvent("answer_delta", "最终完整内容")
        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
        with self.fake_prepare():
            task = asyncio.create_task(worker.run_once())
            await asyncio.wait_for(start.wait(), 5)
            async with aclosing(subscribe_events(run, "u", sessions=self.sessions)) as sub:
                await sub.__anext__()
            release.set()
            await asyncio.wait_for(task, 5)
        events = [e async for e in subscribe_events(run, "u", sessions=self.sessions)]
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.snapshot(run)["status"], "succeeded")
        self.assertTrue(self.snapshot(run)["content"].endswith("最终完整内容"))
        self.assertIn("最终完整内容", "".join(events))

    async def test_answer_review_persists_only_final_text_after_review(self):
        run_id = self.create()
        reviewing, release = asyncio.Event(), asyncio.Event()

        class Provider:
            async def stream_chat_events(self, **kwargs):
                yield ChatStreamEvent("answer_delta", "未审核草稿")

            async def complete_chat(self, **kwargs):
                answer = json.loads(kwargs["messages"][-1]["content"])["answer"]
                if answer == "未审核草稿":
                    reviewing.set()
                    await release.wait()
                    return '{"supported":false,"revision":"审核后的正文"}'
                return '{"supported":true}'

        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
        with self.fake_prepare(review_required=True):
            task = asyncio.create_task(worker.run_once())
            await asyncio.wait_for(reviewing.wait(), 5)
            snapshot = self.snapshot(run_id)
            self.assertEqual(snapshot["phase"], "review")
            self.assertEqual(snapshot["content"], "")
            release.set()
            await asyncio.wait_for(task, 5)
        self.assertEqual(self.snapshot(run_id)["content"], "审核后的正文")
        with self.sessions() as db:
            events = [json.loads(event.event_json) for event in db.scalars(select(ChatRunEvent)
                .where(ChatRunEvent.run_id == run_id).order_by(ChatRunEvent.sequence))]
        self.assertEqual([event["text"] for event in events if event["type"] == "answer_delta"], ["审核后的正文"])

    async def test_stop_cancels_provider_saves_partial_and_allows_new_request(self):
        run = self.create()
        started, closed = asyncio.Event(), asyncio.Event()
        class Provider:
            async def stream_chat_events(self, **kwargs):
                try:
                    yield ChatStreamEvent("answer_delta", "部分内容")
                    started.set()
                    await asyncio.sleep(30)
                finally:
                    closed.set()
        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
        worker.HEARTBEAT_SECONDS = .02
        with self.fake_prepare():
            task = asyncio.create_task(worker.run_once())
            await asyncio.wait_for(started.wait(), 5)
            for _ in range(50):
                if (await asyncio.to_thread(self.snapshot, run))["content"]:
                    break
                await asyncio.sleep(.02)
            await asyncio.to_thread(self.call, "cancel", run, "u")
            await asyncio.wait_for(task, 5)
        self.assertTrue(closed.is_set())
        self.assertEqual(self.snapshot(run)["status"], "cancelled")
        self.assertEqual(self.snapshot(run)["content"], "部分内容")
        self.create("after-cancel", conversation_id=self.snapshot(run)["conversation_id"])

    async def test_provider_failure_preserves_partial_and_hides_exception_text(self):
        run = self.create()
        calls = []
        class Provider:
            async def stream_chat_events(self, **kwargs):
                calls.append(1)
                yield ChatStreamEvent("answer_delta", "保留内容")
                raise RuntimeError("secret-private-api-key")
        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
        with self.fake_prepare():
            await worker.run_once()
        self.assertEqual(len(calls), 1)
        snap = self.snapshot(run)
        self.assertEqual((snap["status"], snap["content"]), ("failed", "保留内容"))
        events = "".join([e async for e in subscribe_events(run, "u", sessions=self.sessions)])
        self.assertNotIn("secret-private-api-key", events)

    async def test_provider_token_limit_cannot_be_reported_as_complete(self):
        run = self.create()
        class Provider:
            async def stream_chat_events(self, **kwargs):
                yield ChatStreamEvent("answer_delta", "被截断的回答")
                yield ChatStreamEvent("provider_finish", data={"finish_reason": "length"})
        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
        with self.fake_prepare():
            await worker.run_once()
        snap = self.snapshot(run)
        self.assertEqual((snap["status"], snap["error_code"], snap["content"]),
                         ("failed", "output_token_limit", "被截断的回答"))

    async def test_worker_distinguishes_tool_state_from_output_limit_and_other_errors(self):
        for error_type, code in (
            (ChatToolStateUnavailable, "tool_state_unavailable"),
            (ChatRunOutputBudgetExceeded, "output_budget_exhausted"),
            (ValueError, "prepare_or_worker_error"),
        ):
            with self.subTest(code=code):
                run = self.create(code)
                worker = ChatRunWorker(session_factory=self.sessions)
                with patch.object(worker, "_execute", side_effect=error_type("内部异常详情")):
                    self.assertTrue(await worker.run_once())
                snapshot = self.snapshot(run)
                self.assertEqual((snapshot["status"], snapshot["error_code"]), ("failed", code))
                events = "".join([event async for event in subscribe_events(run, "u", sessions=self.sessions)])
                self.assertIn(f'"error_code": "{code}"', events)
                self.assertNotIn("内部异常详情", events)

    async def test_cancellation_before_preparation_finishes_never_calls_model(self):
        run = self.create()
        entered = asyncio.Event()
        async def prepare(*args):
            entered.set()
            await asyncio.sleep(30)
        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: self.fail("不应调用Provider"))
        worker.HEARTBEAT_SECONDS = .02
        with patch("app.services.chat_execution_service.ChatExecutionService.prepare_existing_turn_execution", prepare):
            task = asyncio.create_task(worker.run_once())
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.to_thread(self.call, "cancel", run, "u")
            await asyncio.wait_for(task, 5)
        self.assertEqual(self.snapshot(run)["status"], "cancelled")
        self.assertEqual(self.snapshot(run)["model_attempts"], 0)

    async def test_deadline_expiry_saves_partial_without_retry(self):
        run = self.create()
        class Provider:
            async def stream_chat_events(self, **kwargs):
                yield ChatStreamEvent("answer_delta", "超时前内容")
                await asyncio.sleep(30)
        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
        worker.HEARTBEAT_SECONDS = .02
        with self.fake_prepare():
            task = asyncio.create_task(worker.run_once())
            for _ in range(100):
                if (await asyncio.to_thread(self.snapshot, run))["content"]:
                    break
                await asyncio.sleep(.02)
            self.assertEqual(self.snapshot(run)["content"], "超时前内容")
            # 不依赖100ms墙钟抢跑；确认首片段后设置真实任务截止时间。
            with self.sessions() as db:
                db.get(ChatRun, run).deadline_at = utcnow() - timedelta(seconds=1)
                db.commit()
            await asyncio.wait_for(task, 5)
        self.assertEqual(self.snapshot(run)["status"], "expired")
        self.assertEqual(self.snapshot(run)["content"], "超时前内容")
