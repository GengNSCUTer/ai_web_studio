"""模式、后台资源竞争和 SSE 的真实事务验证。"""

import asyncio
import json
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import func, select

from app.api.routes.chat_runs import subscribe_events
from app.models.agent_runtime import AgentRun
from app.models.chat_run import ChatRun
from app.models.message import Message
from app.repositories.message_repo import MessageRepository
from app.services.agent_worker import AgentWorker
from app.services.chat_agent_wait import ChatAgentWait
from app.services.durable_tool_runtime import DurableToolRunService
from app.services.runtime_lease import utcnow
from backend.tests import test_chat_runs as chat


class BackgroundChatTest(unittest.IsolatedAsyncioTestCase):
    setUp = chat.ChatRunTest.setUp
    tearDown = chat.ChatRunTest.tearDown
    create = chat.ChatRunTest.create
    call = chat.ChatRunTest.call
    client = chat.ChatRunTest.client
    snapshot = chat.ChatRunTest.snapshot

    def test_confirmations_retries_reserve_and_idempotent_background(self):
        with self.client() as client, self.client('v') as other:
            path = '/api/chat/runs'
            body = dict(content='准备报告', client_request_id='report', execution_mode='background')
            for value in (False, 'true', 1):
                self.assertEqual(client.post(path, json=dict(body, background_confirmed=value)).status_code, 422)
            for prefix in ('manual:', 'scheduled:'):
                self.assertEqual(client.post(path, json=dict(content='请求', client_request_id=prefix+'1')).status_code, 422)
            body['background_confirmed'] = True
            run = client.post(path, json=body).json()
            self.assertEqual(run['execution_mode'], 'background')
            self.assertEqual(client.post(path, json=body).json()['id'], run['id'])
            self.assertEqual(client.post(path, json=dict(body, client_request_id='another')).status_code, 429)
            second = client.post(path, json={'content': '交互'}).json()
            url = f"{path}/{second['id']}/background"
            self.assertEqual(client.post(url, json={'background_confirmed': False}).status_code, 422)
            self.assertEqual(other.post(url, json={'background_confirmed': True}).status_code, 404)
            self.assertEqual(client.post(url, json={'background_confirmed': True}).status_code, 429)
            self.assertEqual(self.call('claim_next', 'fast').run_id, second['id'])

    def test_conversion_preserves_active_generation_fences_and_legacy_request(self):
        rid = self.create()
        claim = self.call('claim_next', 'a')
        self.assertTrue(self.call('start_generation', claim))
        def identity():
            with self.sessions() as db:
                run = db.get(ChatRun, rid)
                self.assertNotIn('execution_mode', run.request_json)
                self.assertNotIn('background_confirmed', run.request_json)
                return (run.lease_owner, run.lease_version, run.lease_expires_at, run.lease_mode, run.deadline_at,
                        run.generation_id, run.request_json, run.assistant_message_id)
        before = identity()
        result = self.call('to_background', rid, 'u', True)
        self.assertEqual(self.call('to_background', rid, 'u', True), result)
        self.assertEqual(before, identity())
        self.assertEqual(self.create(), rid)
        with self.sessions() as db:
            db.get(ChatRun, rid).lease_expires_at = utcnow() - timedelta(seconds=5)
            db.commit()
        self.call('reconcile')
        self.assertIsNone(self.call('claim_next', 'b'))
        fresh = self.call('claim_next', 'b', 'background')
        self.assertEqual(identity()[3:5], ('background', before[4]))
        self.assertFalse(self.call('finish', claim, status='succeeded', content='迟到'))
        self.assertTrue(self.call('start_generation', fresh))
        self.call('finish', fresh, status='succeeded', content='生效')
        with self.assertRaises(HTTPException) as conflict:
            self.call('to_background', rid, 'u', True)
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertEqual(self.snapshot(rid)['content'], '生效')

    def test_queued_waiting_and_stale_streaming_block_same_conversation(self):
        rid = self.create(execution_mode='background', background_confirmed=True)
        snap = self.snapshot(rid)
        cid = snap['conversation_id']
        with self.assertRaises(HTTPException) as conflict:
            self.create('second', conversation_id=cid)
        self.assertEqual(conflict.exception.status_code, 409)
        claim = self.call('claim_next', 'a', 'background')
        state = {'kind': 'approval', 'id': 'approval', 'status': 'pending', 'ready': False, 'call_id': '私人参数'}
        with patch('app.services.chat_run_service.wait_states', return_value=[state]):
            self.assertTrue(self.call('park_for_tools', claim, ChatAgentWait(1, [state], [])))
        self.assertNotIn('私人参数', json.dumps(self.snapshot(rid)['progress'], ensure_ascii=False))
        with self.sessions() as db:
            message = db.get(Message, snap['assistant_message_id'])
            generation = message.generation_id
            message.updated_at = utcnow() - timedelta(hours=1)
            db.commit()
            self.assertEqual(MessageRepository(db).mark_stale_streaming_messages(cid), 0)
            self.assertEqual(message.generation_id, generation)
        with self.client() as client:
            for suffix, body in [('', {'content': '第二个请求'}), ('/regenerate', {}), ('/edit', {'content': '改写'})]:
                response = client.post('/api/chat/runs'+suffix, json=dict(body, conversation_id=cid,
                    user_message_id=snap['user_message_id'], assistant_message_id=snap['assistant_message_id']))
                self.assertEqual(response.status_code, 409)
        other = self.create('other')
        fast = self.call('claim_next', 'fast')
        self.assertEqual(fast.run_id, other)
        self.assertTrue(self.call('finish', fast, status='succeeded'))
        self.call('cancel', rid, 'u')
        self.assertNotEqual(self.create('second', conversation_id=cid), rid)

    def test_both_queues_obey_a_single_background_slot(self):
        rid = self.create(execution_mode='background', background_confirmed=True)
        with self.sessions() as db:
            db.add(AgentRun(id='legacy', user_id='u', runtime_kind='durable_tool_workflow',
                            status='queued', idempotency_key='legacy'))
            db.flush()
            db.add(DurableToolRunService._new_delivery('legacy', utcnow()))
            db.commit()
            claim = self.call('claim_next', 'dynamic', 'background')
            self.assertIsNone(DurableToolRunService(db).claim_next(owner='fixed'))
            self.call('finish', claim, status='succeeded')
            self.assertEqual(DurableToolRunService(db).claim_next(owner='fixed').run_id, 'legacy')
        self.assertNotEqual(self.create('again', execution_mode='background', background_confirmed=True), rid)
        self.assertIsNone(self.call('claim_next', 'dynamic', 'background'))
        fast = self.create('fast')
        self.assertEqual(self.call('claim_next', 'interactive').run_id, fast)

    async def test_priority_alternates_when_both_queues_remain_ready(self):
        worker = AgentWorker(session_factory=self.sessions)
        worker.chat.run_once, worker.background.run_once = AsyncMock(return_value=True), AsyncMock(return_value=True)
        for _ in range(6):
            self.assertTrue(await worker._background_once())
        self.assertEqual(worker.chat.run_once.await_count, worker.background.run_once.await_count)
        worker.chat.run_once.assert_called_with('background')

    async def test_concurrent_shared_slots_rotate_before_first_await(self):
        async def busy():
            await asyncio.sleep(0)
            return True

        worker = AgentWorker(session_factory=self.sessions)
        worker.chat.run_once = AsyncMock(side_effect=busy)
        worker._branch_once = AsyncMock(side_effect=busy)
        self.assertTrue(all(await asyncio.gather(*(worker._interactive_or_branch() for _ in range(6)))))
        self.assertEqual((worker.chat.run_once.await_count, worker._branch_once.await_count), (3, 3))
        worker._branch_once = AsyncMock(return_value=False)
        self.assertTrue(await worker._interactive_or_branch())
        self.assertTrue(await worker._interactive_or_branch())
        self.assertEqual(worker.chat.run_once.await_count, 5)

    async def test_resume_snapshot_sequence_progress_usage_and_terminal_status(self):
        rid = self.create()
        self.call('to_background', rid, 'u', True)
        claim = self.call('claim_next', 'a', 'background')
        self.call('start_generation', claim)
        self.call('interrupt', claim)
        claim = self.call('claim_next', 'b', 'background')
        self.call('start_generation', claim)
        self.call('finish', claim, status='expired', error_code='run_total_timeout', metric={
            'provider_type': 'test', 'model_name': 'isolated', 'stats': {'total_tokens_estimate': 42,
                'private': '秘密'}})
        async def read(after=0):
            return [json.loads(frame.split('data: ', 1)[1]) async for frame in
                    subscribe_events(rid, 'u', after=after, sessions=self.sessions)]
        events = await read()
        self.assertEqual([e['event_id'] for e in events], list(range(1, len(events)+1)))
        self.assertEqual(await read(3), events[3:])
        [reset] = [e for e in events if e['type'] == 'run_snapshot']
        self.assertEqual(reset['run']['last_event_id'], reset['event_id'])
        self.assertTrue(all(e['status'] == 'expired' for e in events[-2:]))
        self.assertNotIn('秘密', json.dumps(events, ensure_ascii=False))
        with self.sessions() as db:
            db.get(ChatRun, rid).finished_at = utcnow() - timedelta(days=8)
            db.commit()
        self.call('prune_events')
        [frame] = await read(1)
        self.assertEqual(frame['run']['progress']['usage'], {'estimated': True, 'input_tokens': 42})
        self.assertEqual(frame['run']['last_event_id'], events[-1]['event_id'])
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Message)), 2)
