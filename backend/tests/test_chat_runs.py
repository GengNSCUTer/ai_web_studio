"""Chat专用任务的状态裁决、重放和取消；测试不访问在线Provider。"""

import asyncio
from contextlib import aclosing
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
from openai import APIStatusError
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import *  # noqa: F403 - 注册全部业务表
from app.models.chat_run import ChatRun, ChatRunEvent, ChatRunMemoryTrigger
from app.models.user_memory import MemoryExtractionJob
from app.models.user import User
from app.models.message import Message
from app.models.observability import ChatRuntimeMetric
from app.schemas.message import ChatStreamRequest, ChatRegenerateRequest
from app.services.chat_agent_wait import ChatAgentWait
from app.services.chat_execution_models import ChatExecutionContext
from app.services.chat_provider_service import ChatStreamEvent
from app.services.chat_run_service import ChatRunService, ChatClaim, ChatRunOutputBudgetExceeded
from app.services.chat_run_worker import ChatRunWorker
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.provider_stream import ProviderStreamError
from app.services.runtime_lease import utcnow
from app.api.routes.chat_runs import subscribe_events

STOP = ChatStreamEvent("provider_finish", data={"finish_reason": "stop"})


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
                payload=ChatStreamRequest(content=values.pop("content", "介绍事务"), **values))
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

    @staticmethod
    def offline_settings(db, window, output):
        from app.models.user_setting import UserSetting
        setting = db.scalar(select(UserSetting).where(UserSetting.user_id == "u")) or UserSetting(user_id="u")
        setting.memory_enabled = False
        setting.model_context_window, setting.max_tokens = window, output
        setting.default_model, setting.system_prompt = "offline", "仅使用内部材料"
        setting.ollama_base_url = "http://127.0.0.1:1"
        db.add(setting)

    async def test_bounded_window_preserves_constraints_turns_and_receipts(self):
        from app.models.conversation import Conversation
        from app.repositories.message_repo import MessageRepository
        from app.services.conversation_summary_service import ConversationSummaryService
        from app.services.external_context_service import ExternalContextService
        from app.services.summary_output import merge_summary_facts
        from app.services.tokenizer_service import TokenizerEstimator
        from app.services.tools.agent_planning import _messages
        from app.services.tools.planner import LLMToolPlanner
        from app.services.tools.schemas import ToolTraceEvent

        with self.sessions() as db:
            self.offline_settings(db, 8192, 768)
            conv = Conversation(user_id="u", title="合成历史", model_name="offline")
            db.add(conv)
            db.flush()
            repo = MessageRepository(db)
            rows = [repo.create(Message(conversation_id=conv.id, role="assistant" if i % 2 else "user",
                content="禁止修改样本A。" if i == 0 else f"材料 {i} " + "采样复核" * 20, status="done"))
                for i in range(224)]
            conv.context_summary = "历史讨论样本采集。"
            conv.context_summary_updated_at = utcnow()
            conv.context_summary_boundary_message_id = rows[199].id
            ConversationSummaryService(db).save_checkpoint(conv, facts=merge_summary_facts([], rows[:200]))
            db.commit()
        run = self.create(conversation_id=conv.id)
        captured = {}
        original = ExternalContextService.build_context
        tokenizer = TokenizerEstimator(model_name="offline")

        async def inspect_context(service, **kwargs):
            result = await original(service, **kwargs)
            runtime, recent = kwargs["planner_runtime"], kwargs["recent_messages"]
            receipts = [{"kind": "approval", "status": "rejected"}, {"kind": "sandbox", "status": "succeeded"}]
            result.tool_events.append(ToolTraceEvent("tool_agent_wait_resolved", {"results": receipts}))
            observation = [{"source_type": "agent_wait_result", "round": 4, "metadata": item} for item in receipts]
            observation.append({"source_type": "sample", "text": "材料。 " * 5000})
            captured["ordinary"] = LLMToolPlanner()._build_planner_messages(query=kwargs["query"],
                candidate_tools=[], recent_messages=recent, observations=observation, runtime=runtime)
            context = SimpleNamespace(query=kwargs["query"], recent_messages=recent, skill_context=None)
            captured["adaptive"], _, _ = _messages({"agent_state": {}}, context, [], {"observations": observation},
                tokenizer, 1300, "", runtime=runtime)
            return result

        class Provider:
            async def stream_chat_events(self, **kwargs):
                captured["answer"] = kwargs["messages"]
                yield ChatStreamEvent("answer_delta", "合成回答")
                yield STOP

        with patch.object(ExternalContextService, "build_context", inspect_context):
            await ChatRunWorker(session_factory=self.sessions, provider_factory=Provider).run_once()
        snap = self.snapshot(run)
        self.assertEqual(snap["status"], "succeeded", snap["error_code"])
        stats = snap["context_info"]["stats"]
        self.assertEqual(stats["history_gap"], "none")
        self.assertEqual(int(stats["summary_through_sequence"]), rows[199].sequence)
        self.assertEqual(int(stats["history_complete_turns"]), 12)
        self.assertEqual(int(stats["history_last_sequence"]), rows[-1].sequence + 1)
        dropped = int(stats["planner_history_dropped"])
        self.assertGreater(dropped, 0)
        self.assertEqual(dropped % 2, 0)
        self.assertEqual(int(stats["planner_dropped_from_sequence"]), rows[200].sequence)
        self.assertEqual(int(stats["planner_dropped_through_sequence"]), rows[199 + dropped].sequence)
        self.assertEqual(set(captured), {"ordinary", "adaptive", "answer"})
        for stage, messages in captured.items():
            body = json.dumps(messages, ensure_ascii=False)
            for requirement in ("禁止修改样本A", "仅使用内部材料", "介绍事务", "rejected", "succeeded"):
                self.assertIn(requirement, body, stage)
            self.assertLessEqual(tokenizer.estimate_messages_tokens(messages, image_equiv_tokens=0),
                                 1300 if stage == "adaptive" else 8192 - 768)
        self.assertEqual([m["role"] for m in captured["answer"] if m["role"] != "system"][-25:],
                         ["user", "assistant"] * 12 + ["user"])

    async def test_history_gap_prevents_provider_on_uncovered_long_conversation(self):
        from app.models.conversation import Conversation
        from app.repositories.message_repo import MessageRepository

        with self.sessions() as db:
            self.offline_settings(db, 4096, 512)
            conv = Conversation(user_id="u", title="摘要缺口", model_name="offline")
            db.add(conv)
            db.flush()
            repo = MessageRepository(db)
            for i in range(224):
                repo.create(Message(conversation_id=conv.id, role="assistant" if i % 2 else "user",
                    content=f"记录 {i} " + "应保留的对话材料。 " * 16, status="done"))
            db.commit()
        run = self.create(conversation_id=conv.id)
        with patch("app.services.chat_summary_coverage.ChatProviderService.complete_chat") as model:
            await ChatRunWorker(session_factory=self.sessions).run_once()
            model.assert_not_called()
        snap = self.snapshot(run)
        self.assertEqual((snap["error_code"], snap["model_attempts"]), ("context_summary_rebuilding", 0))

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
        self.assertEqual(second.deadline_at, claim.deadline_at)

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
        self.assertEqual(self.snapshot(first)["error_code"], "queue_timeout")
        second = self.create("second")
        claim = self.call("claim_next", "B")
        self.assertFalse(self.call("heartbeat", ChatClaim(second, "B", claim.version - 1)))
        self.assertFalse(self.call("finish", ChatClaim(second, "A", claim.version), status="succeeded"))

    def test_total_deadline_precedes_queue_and_lease_expiry_but_not_cancel(self):
        for state in ("queued", "queued_expired", "live", "lease_lost", "waiting", "cancel"):
            with self.subTest(state=state):
                rid = self.create(state)
                claim = self.call("claim_next", "worker")
                if state.startswith("queued"):
                    self.assertTrue(self.call("interrupt", claim))
                elif state == "waiting":
                    with patch("app.services.chat_run_service.wait_states", return_value=[]):
                        self.assertTrue(self.call("park_for_tools", claim, ChatAgentWait(1, [], [])))
                elif state == "cancel":
                    self.call("cancel", rid, "u")
                with self.sessions.begin() as db:
                    row = db.get(ChatRun, rid)
                    row.deadline_at = utcnow() - timedelta(seconds=1)
                    if state == "queued_expired":
                        row.queued_expires_at = row.deadline_at
                    if state == "lease_lost":
                        row.lease_expires_at = row.deadline_at
                self.assertIsNone(self.call("claim_next", "takeover"))
                self.assertEqual(self.call("reconcile"), 1)
                self.assertEqual(self.call("reconcile"), 0)
                self.assertFalse(self.call("finish", claim, status="succeeded", content="迟到"))
                snap = self.snapshot(rid)
                expected = ("cancelled", "user_cancelled") if state == "cancel" else ("expired", "run_total_timeout")
                self.assertEqual((snap["status"], snap["error_code"]), expected)
                self.assertEqual(snap["model_attempts"], 0)

    def test_expired_claim_preserves_checkpoint_and_usage_without_publishing(self):
        rid = self.create()
        claim = self.call("claim_next", "worker")
        self.assertTrue(self.call("start_generation", claim))
        self.assertTrue(self.call("append", claim, [{"type": "answer_delta", "text": "已提交"}]))
        with self.sessions.begin() as db:
            db.get(ChatRun, rid).deadline_at = utcnow() - timedelta(seconds=1)
        self.assertFalse(self.call("append", claim, [{"type": "answer_delta", "text": "迟到"}]))
        self.assertFalse(self.call("start_generation", claim))
        metric = {"provider_type": "test", "model_name": "offline", "stats": {"provider_output_tokens": 9}}
        self.assertTrue(self.call("finish", claim, status="succeeded", content="迟到", reasoning="迟到",
            sources=[{"title": "迟到"}], audit={"status": "passed"}, metric=metric))
        snap = self.snapshot(rid)
        self.assertEqual((snap["status"], snap["error_code"], snap["model_attempts"]), ("expired", "run_total_timeout", 1))
        self.assertEqual((snap["content"], snap["reasoning_content"]), ("已提交", ""))
        self.assertEqual((snap["external_sources"], snap["citation_audit"]), ([], None))
        self.assertEqual(snap["progress"]["usage"], {"output_tokens": 9, "estimated": False})
        self.assertFalse({"done", "citation_audit"} & {event["type"] for event in self.events(rid)})
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(ChatRuntimeMetric)).status, "failed")
            self.assertIsNone(db.get(ChatRunMemoryTrigger, rid))
            self.assertEqual(db.get(Message, snap["assistant_message_id"]).content, "已提交")

    async def test_resume_has_only_time_left_before_original_deadline(self):
        rid = self.create()
        claim = self.call("claim_next", "first")
        wait = ChatAgentWait(1, [{"kind": "approval", "id": "finished"}], [])
        self.assertTrue(self.call("park_for_tools", claim, wait))
        self.assertEqual(self.snapshot(rid)["status"], "queued")
        worker = ChatRunWorker(session_factory=self.sessions)
        worker.HEARTBEAT_SECONDS = 30

        async def blocked(resumed, partial):
            self.assertEqual(resumed.deadline_at, claim.deadline_at)
            await asyncio.Event().wait()

        # 模拟排队消耗了大部分总时长。即使心跳还未发生也要结束执行。
        clock = claim.deadline_at - timedelta(milliseconds=100)
        with patch("app.services.chat_run_worker.utcnow", return_value=clock), patch.object(
                worker, "_execute", side_effect=blocked) as execute:
            self.assertTrue(await asyncio.wait_for(worker.run_once(), 3))
            execute.assert_awaited_once()
        self.assertEqual(self.snapshot(rid)["error_code"], "run_total_timeout")

    async def test_deadline_passed_between_claim_and_dispatch_skips_execution(self):
        rid = self.create()
        worker = ChatRunWorker(session_factory=self.sessions)
        with patch("app.services.chat_run_worker.utcnow", return_value=utcnow()+timedelta(days=3)), patch.object(
                worker, "_execute") as execute:
            self.assertTrue(await worker.run_once())
            execute.assert_not_called()
        snap = self.snapshot(rid)
        self.assertEqual((snap["status"], snap["model_attempts"]), ("expired", 0))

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

    def fake_prepare(self, *, protect_answer=False, **guards):
        async def prepare(service, data):
            return ChatExecutionContext(service.conversation_repo, service.message_service,
                data.conversation, data.user_message, data.assistant_message, [], "test", "openai-compatible",
                "http://not-used.invalid", None, .2, 1, 100, [], {}, {}, None, False, None, [], [],
                generation_id=data.assistant_message.generation_id, protect_answer=protect_answer, **guards)
        return patch("app.services.chat_execution_service.ChatExecutionService.prepare_existing_turn_execution", prepare)

    def events(self, run_id):
        with self.sessions() as db:
            return [json.loads(item) for item in db.scalars(select(ChatRunEvent.event_json)
                    .where(ChatRunEvent.run_id == run_id).order_by(ChatRunEvent.sequence))]

    def stats(self, run_id):
        with self.sessions() as db:
            row = db.scalar(select(ChatRuntimeMetric).filter_by(assistant_message_id=db.get(ChatRun, run_id).assistant_message_id))
            return json.loads(row.stats_json)

    async def scripted(self, key, *attempts, **guards):
        run_id = self.create(key)
        calls = []

        async def stream(**kwargs):
            calls.append(kwargs)
            for event in attempts[len(calls) - 1]:
                if isinstance(event, BaseException):
                    raise event
                yield event

        provider = SimpleNamespace(stream_chat_events=stream, complete_chat=AsyncMock())
        with self.fake_prepare(**guards):
            await ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: provider).run_once()
        self.assertEqual(len(calls), len(attempts))
        self.assertTrue(all(call == calls[0] for call in calls))
        provider.complete_chat.assert_not_awaited()
        return self.snapshot(run_id), self.events(run_id)

    async def test_empty_stop_reuses_generation_and_only_combines_known_usage(self):
        memory, evidence = AsyncMock(), AsyncMock()
        usage = ChatStreamEvent("provider_usage", data=dict(input_tokens=8, output_tokens=0, cached_input_tokens=2))
        snap, events = await self.scripted("empty", [usage, usage, STOP], [
            ChatStreamEvent("answer_delta", "已核对"),
            ChatStreamEvent("provider_usage", data=dict(input_tokens=9, output_tokens=4)), STOP],
            verify_memory=memory, verify_tool_evidence=evidence)
        self.assertEqual((snap["status"], snap["model_attempts"], snap["content"]), ("succeeded", 2, "已核对"))
        self.assertEqual((memory.await_count, evidence.await_count), (3, 4))
        types = [e["type"] for e in events]
        for kind in ("context_info", "run_phase", "provider_retry", "provider_finish", "done", "answer_delta"):
            self.assertEqual(types.count(kind), 1, kind)
        self.assertEqual(types.count("provider_usage"), 2)
        self.assertNotIn("run_snapshot", types)
        self.assertEqual(next(e for e in events if e["type"] == "provider_retry")["reason"], "empty_response")
        stats = self.stats(snap["id"])
        self.assertEqual(stats["provider_empty_retries"], 1)
        self.assertEqual((stats["provider_input_tokens"], stats["provider_output_tokens"]), (17, 4))
        self.assertNotIn("provider_cached_input_tokens", stats)
        self.assertEqual(stats["provider_usage_by_attempt"][0]["cached_input_tokens"], 2)

    async def test_empty_or_hidden_answer_never_enters_review_or_done(self):
        for i, attempts in enumerate((([STOP], [STOP]),
                                      ([ChatStreamEvent("reasoning_delta", "隐藏过程"), STOP],),
                                      ([ChatStreamEvent("answer_delta", " \n"), STOP],))):
            snap, events = await self.scripted(f"missing-{i}", *attempts, protect_answer=True)
            self.assertEqual((snap["status"], snap["error_code"], snap["content"], snap["reasoning_content"]),
                             ("failed", "provider_empty_response", "", ""))
            self.assertNotIn("隐藏过程", str(events))
            self.assertNotIn("review", [e.get("phase") for e in events])
            self.assertNotIn("done", [e["type"] for e in events])
            with self.sessions() as db:
                self.assertEqual(db.get(Message, snap["assistant_message_id"]).status, "failed")
                self.assertIsNone(db.get(ChatRunMemoryTrigger, snap["id"]))

    async def test_missing_malformed_or_late_stream_data_never_retry(self):
        partial = ChatStreamEvent("answer_delta", "部分")
        invalid = "provider_stream_invalid"
        incomplete = "provider_stream_incomplete"
        for i, (attempt, code) in enumerate((
            ([], incomplete), ([partial], incomplete), ([partial, ProviderStreamError(incomplete)], incomplete),
            ([STOP, STOP], invalid), ([STOP, partial], invalid), ([STOP, ChatStreamEvent("provider_usage")], invalid),
            ([ChatStreamEvent("provider_finish", data={"finish_reason": "content_filter"})], "provider_refused"),
            ([ChatStreamEvent("tool_call"), STOP], invalid), ([ChatStreamEvent("provider_finish")], invalid),
            ([ChatStreamEvent("provider_finish", data={"finish_reason": "length"})], "output_token_limit"),
            ([ChatStreamEvent("answer_delta", "  "), STOP], "provider_empty_response"),
            ([ChatStreamEvent("reasoning_delta", "已有思考"), STOP], "provider_empty_response"),
        )):
            with self.subTest(i=i):
                snap, events = await self.scripted(f"invalid-{i}", attempt)
                self.assertEqual((snap["status"], snap["error_code"]), ("failed", code))
                expected = attempt[0].text if attempt and getattr(attempt[0], "type", None) == "answer_delta" else ""
                self.assertEqual(snap["content"], expected)
                self.assertNotIn("done", [e["type"] for e in events])
                self.assertEqual(next(e["error_code"] for e in events if e["type"] == "model_error"), code)

    @staticmethod
    def busy(delay="0"):
        request = httpx.Request("POST", "https://example.invalid")
        response = httpx.Response(503, request=request, headers={"retry-after": delay})
        return APIStatusError("private-response", response=response, body=None)

    async def test_status_error_and_empty_response_share_one_extra_attempt(self):
        for i, (attempts, code) in enumerate((
            (([self.busy()], [STOP]), "provider_empty_response"),
            (([STOP], [self.busy()]), "provider_busy"),
            (([self.busy()], [self.busy()]), "provider_busy"),
            (([ChatStreamEvent("provider_usage", data={"output_tokens": 0}), self.busy()],), "provider_busy"),
            (([ChatStreamEvent("answer_delta", "已收到"), self.busy()],), "provider_busy"),
            (([self.busy("120")],), "provider_busy"),
            (([ProviderStreamError("provider_refused")],), "provider_refused"),
            (([ConnectionError("断开")],), "provider_error"),
        )):
            snap, events = await self.scripted(f"busy-{i}", *attempts)
            self.assertEqual((snap["status"], snap["error_code"], snap["model_attempts"]), ("failed", code, len(attempts)))
            self.assertNotIn("private-response", str(events))

    async def test_503_through_sdk_does_not_multiply_attempts(self):
        run_id = self.create()
        calls = []

        async def respond(_, request):
            calls.append(request.content)
            if len(calls) == 1:
                return httpx.Response(503, headers={"retry-after": "0"}, json={"error": "private-response"})
            frame = {"choices": [{"index": 0, "delta": {"content": "已完成"}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode())

        with self.fake_prepare(), patch.object(httpx.AsyncHTTPTransport, "handle_async_request", respond):
            await ChatRunWorker(session_factory=self.sessions).run_once()
        snap = self.snapshot(run_id)
        self.assertEqual((snap["model_attempts"], snap["status"], snap["content"]), (2, "succeeded", "已完成"))
        self.assertEqual(calls, [calls[0], calls[0]])
        stats = self.stats(run_id)
        self.assertEqual(stats["provider_busy_retries"], 1)
        self.assertNotIn("provider_input_tokens", stats)
        self.assertEqual(stats["provider_usage_by_attempt"], [{}, {"input_tokens": 12, "output_tokens": 3}])
        self.assertEqual([e["reason"] for e in self.events(run_id) if e["type"] == "provider_retry"], ["provider_busy"])

    async def test_cancel_while_waiting_after_reservation_cannot_send_again(self):
        run_id = self.create()
        calls = []

        async def stream(**kwargs):
            calls.append(kwargs)
            raise self.busy("1")
            yield

        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: SimpleNamespace(stream_chat_events=stream))
        with self.fake_prepare():
            task = asyncio.create_task(worker.run_once())
            for _ in range(100):
                if (await asyncio.to_thread(self.snapshot, run_id))["model_attempts"] == 2:
                    break
                await asyncio.sleep(.01)
            self.assertEqual(self.snapshot(run_id)["model_attempts"], 2)
            await asyncio.to_thread(self.call, "cancel", run_id, "u")
            await asyncio.wait_for(task, 4)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.snapshot(run_id)["status"], "cancelled")

    async def test_revocation_blocks_retry_after_empty_stop(self):
        from app.services.knowledge_read_runtime import KnowledgeScopeChanged
        for key, guards, code in (
            ("memory", dict(verify_memory=AsyncMock(side_effect=[None, HTTPException(409, "长期记忆已变化")])),
             "memory_scope_changed"),
            ("tool", dict(verify_tool_evidence=AsyncMock(side_effect=[None, None, ChatToolStateUnavailable()])),
             "tool_state_unavailable"),
            ("knowledge", dict(protect_answer=True, knowledge_review=SimpleNamespace(
                verify=AsyncMock(side_effect=[True, KnowledgeScopeChanged()]))), "knowledge_scope_changed"),
        ):
            snap, _ = await self.scripted(key, [STOP], **guards)
            self.assertEqual((snap["model_attempts"], snap["status"], snap["error_code"]), (2, "failed", code))

    async def test_busy_wait_consumes_the_generation_deadline(self):
        with patch("app.services.chat_stream_service.settings", chat_first_token_timeout_seconds=3,
                   chat_stream_idle_timeout_seconds=3, chat_stream_total_timeout_seconds=.5):
            snap, _ = await self.scripted("shared-timeout", [self.busy("2")])
        self.assertEqual((snap["model_attempts"], snap["error_code"]), (2, "stream_total_timeout"))

    def test_retry_reservation_requires_live_first_interactive_generation(self):
        run_id = self.create()
        claim = self.call("claim_next", "worker")
        self.assertTrue(self.call("start_generation", claim))
        for field, value in (("execution_mode", "background"), ("branch_requests", 0),
                             ("deadline_at", utcnow() - timedelta(seconds=1)), ("lease_version", 2)):
            with self.subTest(field=field):
                with self.sessions.begin() as db:
                    row = db.get(ChatRun, run_id)
                    previous = getattr(row, field)
                    setattr(row, field, value)
                # 接管场景下使用新租约，避免仅被旧写入者校验挡下。
                owner = ChatClaim(run_id, claim.owner, 2) if field == "lease_version" else claim
                self.assertFalse(self.call("reserve_provider_retry", owner, "empty_response", 0))
                with self.sessions.begin() as db:
                    row = db.get(ChatRun, run_id)
                    self.assertEqual(row.model_attempts, 1)
                    setattr(row, field, previous)
        self.assertFalse(any(event["type"] == "provider_retry" for event in self.events(run_id)))
        with self.sessions.begin() as db:
            row = db.get(ChatRun, run_id)
            row.lease_version = 2
            row.agent_wait_json = json.dumps({"resumes": 1})
        self.assertTrue(self.call("reserve_provider_retry", ChatClaim(run_id, claim.owner, 2), "empty_response", 0))

    def test_lease_loss_after_retry_reservation_cannot_requeue(self):
        run_id = self.create()
        claim = self.call("claim_next", "worker")
        self.assertTrue(self.call("start_generation", claim))
        self.assertTrue(self.call("reserve_provider_retry", claim, "provider_busy", 0))
        self.assertFalse(self.call("reserve_provider_retry", claim, "empty_response", 0))
        with self.sessions.begin() as db:
            db.get(ChatRun, run_id).lease_expires_at = utcnow() - timedelta(seconds=1)
        self.call("reconcile")
        self.assertEqual(self.snapshot(run_id)["status"], "interrupted")
        self.assertIsNone(self.call("claim_next", "new-owner"))
    async def test_memory_guard_stops_assembled_prompt_before_provider(self):
        run = self.create()
        calls = []

        async def revoked():
            raise HTTPException(409, "长期记忆已变化")

        class Provider:
            async def stream_chat_events(self, **kwargs):
                calls.append(kwargs)
                yield ChatStreamEvent("answer_delta", "不应发送")

        with self.fake_prepare(verify_memory=revoked):
            await ChatRunWorker(session_factory=self.sessions, provider_factory=Provider).run_once()
        self.assertFalse(calls)
        snap = self.snapshot(run)
        self.assertEqual((snap["status"], snap["error_code"]), ("failed", "memory_scope_changed"))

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
                yield STOP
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

    async def knowledge_run(self, draft, *, strict=False, partial=False, legacy=False, during=None,
                            clipped=False, parent=False, auto=False, mixed=False):
        """只替换检索排名与模型响应，实际组装、预算裁剪、授权核验和终态提交。"""
        from app.models.knowledge import KnowledgeBase, KnowledgeDocument, KnowledgeChunk
        from app.services.knowledge_index_service import RetrievalResult
        from app.services.knowledge_retrieval_pipeline import KnowledgeRetrievalPipeline

        with self.sessions.begin() as db:
            self.offline_settings(db, 8192, 768)
            base = KnowledgeBase(user_id="u", name="测试资料", strict_knowledge_answer=strict)
            db.add(base)
            db.flush()
            if clipped:
                base.max_context_chars = 320
            doc = KnowledgeDocument(user_id="u", knowledge_base_id=base.id, file_name="测试.md",
                                    storage_key="test", index_status="indexed")
            db.add(doc)
            db.flush()
            chunk = KnowledgeChunk(user_id="u", knowledge_base_id=base.id, document_id=doc.id, chunk_index=0,
                                   vector_id=0, content="测试用私有片段", content_hash="test", char_count=7, token_estimate=7)
            meta = {} if legacy else {"document_version": 1, "evidence_pretruncated": partial}
            if clipped:
                chunk.content = "测试用私有片段。" * 90
            if parent:
                meta.update(chunk_mode="parent_child", parent_index=0, parent_chunk_index=0,
                            parent_content="父块上下文包含测试用私有片段。第二条子证据。")
                chunk.metadata_json = json.dumps(meta)
                child_meta = {key: value for key, value in meta.items() if key != "parent_content"}
                child = KnowledgeChunk(user_id="u", knowledge_base_id=base.id, document_id=doc.id, chunk_index=1,
                    vector_id=1, content="第二条子证据。", content_hash="test2", char_count=7, token_estimate=7,
                    metadata_json=json.dumps(child_meta))
                db.add(child)
            db.add(chunk)
        results = [RetrievalResult(chunk, 0.9, meta)]
        if parent:
            results.insert(0, RetrievalResult(child, 0.95, child_meta))
        rid = self.create(base.id, knowledge_base_id=base.id, tool_run_mode="auto" if auto else "quick_chat")
        calls = []

        class Provider:
            async def stream_chat_events(self, **kwargs):
                calls.append("draft")
                if strict:
                    assert "仅依据本轮知识库资料" in str(kwargs["messages"])
                yield ChatStreamEvent("reasoning_delta", "私密推理")
                yield ChatStreamEvent("answer_delta", draft[:-2])
                if during:
                    during(rid, chunk.id)
                yield ChatStreamEvent("answer_delta", draft[-2:])
                yield STOP

            async def complete_chat(self, **kwargs):
                calls.append("unexpected")
                raise AssertionError("生成后不应再请求模型")

        from contextlib import ExitStack
        with ExitStack() as stack:
            stack.enter_context(patch.object(KnowledgeRetrievalPipeline, "_retrieve_async", return_value=results))
            if mixed:
                from app.services.chat_context_assembly_service import ChatContextAssemblyService
                from app.services.evidence_context import build_evidence_section
                from app.services.tools.schemas import ExternalContextResult, ExternalSource
                tool = ExternalSource(source_type="web_search", provider="offline", title="补充资料",
                                      display_text="外部测试片段", citation_label="[T1]")
                section = build_evidence_section("external_context", [tool], intro="补充资料")
                stack.enter_context(patch.object(ChatContextAssemblyService, "_build_external_context",
                    return_value=ExternalContextResult(section.render(), [tool], [], {}, {}, evidence_section=section)))
            await ChatRunWorker(session_factory=self.sessions, provider_factory=Provider).run_once()
        snap = self.snapshot(rid)
        with self.sessions() as db:
            message = db.get(Message, snap["assistant_message_id"])
            self.assertEqual(message.content, snap["content"])
            self.assertFalse(message.reasoning_content)
            self.assertEqual(json.loads(message.external_sources or "[]"), snap["external_sources"])
            events = [json.loads(item) for item in db.scalars(select(ChatRunEvent.event_json)
                      .where(ChatRunEvent.run_id == rid).order_by(ChatRunEvent.sequence))]
            self.assertNotIn("私密推理", str(events))
            self.assertEqual([e["text"] for e in events if e["type"] == "answer_delta"],
                             [snap["content"]] if snap["status"] == "succeeded" else [])
        return snap, events, calls

    async def test_complete_knowledge_checks_labels_before_publication_without_second_model(self):
        snap, events, calls = await self.knowledge_run("回答[KB1]")
        self.assertEqual(calls, ["draft"])
        self.assertEqual(snap["content"], "回答[KB1]")
        audit = snap["citation_audit"]
        self.assertNotIn("answer_review_status", audit)
        self.assertEqual((audit["status"], audit["support_checked"]), ("passed", False))
        self.assertEqual(len([e for e in events if e["type"] == "tool_sources"]), 1)
        self.assertEqual([e["audit"] for e in events if e["type"] == "citation_audit"], [audit])

    async def test_wrong_and_missing_labels_are_audited_without_rewriting(self):
        for draft, reason in (("错误[KB99]", "unknown_labels"), ("无标签", "missing_citation")):
            snap, events, calls = await self.knowledge_run(draft)
            self.assertEqual(calls, ["draft"])
            self.assertEqual(snap["content"], draft)
            self.assertTrue(snap["citation_audit"][reason])
            self.assertFalse(snap["citation_audit"]["support_checked"])

    async def test_knowledge_article_changed_just_before_commit_rolls_back_every_event(self):
        from app.models.knowledge import KnowledgeDocument
        original = ChatRunService.finish

        def replace_article(service, claim, **options):
            if options.get("knowledge_review"):
                with self.sessions.begin() as db:
                    db.scalar(select(KnowledgeDocument)).document_version += 1
            return original(service, claim, **options)

        with patch.object(ChatRunService, "finish", replace_article):
            snap, events, calls = await self.knowledge_run("禁止发布的回答[KB1]")
        self.assertEqual(calls, ["draft"])
        self.assertEqual(snap["error_code"], "knowledge_scope_changed")
        self.assertFalse(snap["external_sources"] or snap["content"] or snap["citation_audit"])
        self.assertNotIn("测试用私有片段", str(events))

    async def test_legacy_mixed_knowledge_invalidated_before_generation_or_publication(self):
        from app.models.knowledge import KnowledgeDocument
        from app.services.knowledge_read_runtime import KnowledgeReview

        for stage in ("verify", "check_publication"):
            original = getattr(KnowledgeReview, stage)
            def invalidate(review, *args):
                with self.sessions.begin() as db:
                    doc_id = review.sources[0]["metadata"]["document_id"]
                    db.get(KnowledgeDocument, doc_id).document_version += 1
                return original(review, *args)

            with patch.object(KnowledgeReview, stage, invalidate):
                snap, events, calls = await self.knowledge_run("私有回答[KB1]", legacy=True, mixed=True)
            self.assertEqual(calls, [] if stage == "verify" else ["draft"])
            self.assertEqual(snap["error_code"], "knowledge_scope_changed")
            self.assertFalse(snap["external_sources"] or snap["content"] or snap["citation_audit"])
            for text in ("测试用私有片段", "私有回答", "外部测试片段"):
                self.assertNotIn(text, str([snap, events]))

    async def test_partial_and_strict_knowledge_use_one_answer_request(self):
        for options in ({"strict": True}, {"partial": True}, {"legacy": True}):
            snap, _, calls = await self.knowledge_run("回答[KB1]", **options)
            self.assertEqual(calls, ["draft"])
            self.assertFalse(snap["citation_audit"]["support_checked"])

    async def test_knowledge_scope_for_partial_legacy_parent_auto_and_revision(self):
        from app.models.knowledge import KnowledgeBase, KnowledgeDocument, KnowledgeChunk

        for options in ({"partial": True}, {"legacy": True}, {"parent": True}, {"clipped": True}, {"auto": True},
                        {"mixed": True}):
            with self.subTest(options=options):
                snap, _, calls = await self.knowledge_run("正常回答[KB1]", **options)
                self.assertEqual(calls, ["draft"])
                self.assertEqual(snap["status"], "succeeded")
                if options.get("mixed"):
                    self.assertEqual({s["citation_label"] for s in snap["external_sources"]}, {"[T1]", "[KB1]"})
                if options.get("parent"):
                    self.assertEqual(len(snap["external_sources"][0]["metadata"]["retained_child_ids"]), 2)
                if options.get("clipped"):
                    self.assertTrue(snap["external_sources"][0]["metadata"]["citation_body_truncated"])
                for action in ("version", "delete", "generation", "strict", "cancel"):
                    def invalidate(rid, chunk_id):
                        if action == "cancel":
                            self.call("cancel", rid, "u")
                            return
                        with self.sessions.begin() as db:
                            chunk = db.get(KnowledgeChunk, chunk_id)
                            if action == "version":
                                db.get(KnowledgeDocument, chunk.document_id).document_version += 1
                            elif action == "strict":
                                db.get(KnowledgeBase, chunk.knowledge_base_id).strict_knowledge_answer = True
                            elif action == "generation":
                                db.get(KnowledgeBase, chunk.knowledge_base_id).active_index_generation = "other"
                            else:
                                db.delete(chunk)

                    snap, events, calls = await self.knowledge_run("私有回答[KB1]", **options, during=invalidate)
                    self.assertEqual(calls, ["draft"])
                    self.assertEqual(snap["status"], "cancelled" if action == "cancel" else "failed")
                    if action != "cancel":
                        self.assertEqual(snap["error_code"], "knowledge_scope_changed")
                    self.assertFalse(snap["content"] or snap["external_sources"] or snap["citation_audit"])
                    for text in ("测试用私有片段", "私有回答", "父块上下文"):
                        self.assertNotIn(text, str([snap, events]))

        def change_parent(rid, chunk_id):
            with self.sessions.begin() as db:
                db.get(KnowledgeChunk, chunk_id).metadata_json = "{}"

        snap, events, calls = await self.knowledge_run("错误[KB99]", parent=True, during=change_parent)
        self.assertEqual(calls, ["draft"])
        self.assertEqual(snap["error_code"], "knowledge_scope_changed")
        self.assertNotIn("错误[KB99]", str([snap, events]))

    async def test_knowledge_revoked_changed_or_cancelled_cannot_publish_answer_or_sources(self):
        from app.models.knowledge import KnowledgeChunk
        for action in ("revoke", "edit", "delete", "cancel"):
            def interrupt(rid, chunk_id):
                if action == "cancel":
                    self.call("cancel", rid, "u")
                    return
                with self.sessions.begin() as db:
                    row = db.get(KnowledgeChunk, chunk_id)
                    if action == "revoke":
                        row.user_id = "v"
                    elif action == "delete":
                        db.delete(row)
                    else:
                        row.content = "更新后的片段"
            snap, events, calls = await self.knowledge_run("私有回答[KB1]", during=interrupt)
            self.assertEqual(calls, ["draft"])
            self.assertEqual(snap["status"], "cancelled" if action == "cancel" else "failed")
            if action != "cancel":
                self.assertEqual(snap["error_code"], "knowledge_scope_changed")
            self.assertFalse(snap["content"] or snap["external_sources"])
            for text in ("测试用私有片段", "私有回答"):
                self.assertNotIn(text, str([snap, events]))

    async def test_file_answer_only_published_once_without_review_or_rewrite(self):
        from app.services.chat_context_assembly_service import ChatContextAssemblyService
        from app.services.evidence_context import build_evidence_section
        from app.services.tools.schemas import ExternalContextResult, ExternalSource

        query = "帮我核算项目五月的毛利和收入环比增加的金额。请注明项目资料来源。"
        run_id = self.create(tool_run_mode="auto", content=query)
        ready, release = asyncio.Event(), asyncio.Event()
        sources = [ExternalSource(source_type="workspace_file_read", provider="workspace",
                                  title=title, display_text=body, citation_label=f"[T{i}]")
                   for i, (title, body) in enumerate((("月度收入表", "五月收入一万元，四月九千元"),
                                                     ("成本月报", "五月成本六千元")), 1)]
        section = build_evidence_section("external_context", sources, intro="本轮文件")
        result = ExternalContextResult(section.render(), sources, [], {}, {}, evidence_section=section)
        answer = "五月毛利 4,000 元[T1][T2]，收入环比增加 1,000 元[T1]。"
        requests = []

        class Provider:
            async def stream_chat_events(self, **kwargs):
                requests.append(kwargs["messages"])
                yield ChatStreamEvent("answer_delta", answer)
                ready.set()
                await release.wait()
                yield STOP

            async def complete_chat(self, **kwargs):
                requests.append("unexpected")
                raise AssertionError("禁止额外审核请求")

        with patch.object(ChatContextAssemblyService, "_build_external_context", return_value=result):
            worker = ChatRunWorker(session_factory=self.sessions, provider_factory=Provider)
            task = asyncio.create_task(worker.run_once())
            await asyncio.wait_for(ready.wait(), 5)
            try:
                self.assertFalse(self.snapshot(run_id)["content"])
                self.assertFalse(self.snapshot(run_id)["external_sources"])
                self.assertNotIn(answer, str(self.events(run_id)))
            finally:
                release.set()
                await asyncio.wait_for(task, 5)
        self.assertEqual(len(requests), 1)
        self.assertIn(query, str(requests))
        self.assertIn("五月收入一万元", str(requests))
        snap = self.snapshot(run_id)
        self.assertEqual(snap["content"], answer)
        self.assertFalse(snap["citation_audit"]["support_checked"])
        self.assertEqual([e["text"] for e in self.events(run_id) if e["type"] == "answer_delta"], [answer])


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
