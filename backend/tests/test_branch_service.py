"""TEST-017 分支不接管工具，父执行唯一，租约与预算跨进程共享。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from dataclasses import replace
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import select

from backend.tests import test_workspace_schedules as unit
from app.api.routes.chat_runs import router
from app.core.config import settings
from app.models.chat_run import ChatBranch, ChatRun
from app.models.plugin import SandboxJob
from app.models.user import User
from app.schemas.message import ChatStreamRequest
from app.services import branch_service as branch
from app.services.agent_worker import AgentWorker
from app.services.chat_run_service import ChatRunService
from app.services.chat_tool_operations import save_operation, WriteFence
from app.services.chat_tool_runtime import current_tool_persistence
from app.services.runtime_lease import utcnow


def inputs():
    return [dict(label=f'[T{i}]', kind='file', file_id=key, revision_id='revision-'+key)
            for i, key in enumerate(('selected', 'unselected', 'third', 'fourth'), 1)]


def answer(claim):
    return dict(label=claim.payload['label'], quote='公开依据', conclusion='公开依据', estimated_input_tokens=5,
                estimated_output_tokens=3, private_data='forbidden')


class BranchFixture(unit.Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PARALLEL_ANALYSIS='1'))
        self.client.app.include_router(router)
        self.context = SimpleNamespace(verified_file_edit_answer=None)

    def create_parallel(self):
        self.body = dict(conversation_id='source', content='请核对工作区资料', client_request_id='parallel',
                         tool_run_mode='auto', parallel_analysis=True)
        response = self.client.post('/chat/runs', json=self.body)
        self.assertEqual(response.status_code, 202, response.text)
        self.key = response.json()['id']
        self.path = '/chat/runs/' + self.key
        return self.call('claim_next', 'parent')

    def call(self, op, *args, **kwargs):
        with self.sessions() as db:
            return getattr(ChatRunService(db), op)(*args, **kwargs)

    def park(self, claim=None, n=3):
        claim = claim or self.create_parallel()
        with patch('app.services.branch_analysis.select_inputs', return_value=inputs()[:n]), self.sessions() as db:
            run = db.get(ChatRun, self.key)
            self.deadline = run.deadline_at
            return branch.prepare_branches(db, run, self.context, claim)

    def child(self, index=1):
        with self.sessions.begin() as db:
            return branch.claim_next(db, 'child-'+str(index))

    def finish(self, claim, **options):
        with self.sessions.begin() as db:
            return branch.finish(db, claim, **options)

    def age(self, *, lease=False):
        with self.sessions.begin() as db:
            run = db.get(ChatRun, self.key)
            run.queued_expires_at = utcnow()-timedelta(seconds=1)
            for row in db.scalars(select(ChatBranch)):
                if lease and row.status == 'running':
                    row.lease_expires_at = run.queued_expires_at
                elif not lease:
                    row.created_at = utcnow()-timedelta(seconds=61)
        self.call('reconcile')


class SharedSlotTests:
    def test_shared_slot_resumes_parent_even_with_interactive_work_on_every_poll(self):
        self.assertTrue(self.park(n=2))
        worker = AgentWorker(session_factory=self.sessions)
        selected = []

        async def chat():
            claim = self.call('claim_next', 'interactive')
            selected.append('chat')
            return self.call('finish', claim, status='succeeded', content='完成')

        async def analyze(sessions, rid, payload, provider):
            selected.append(payload['label'])
            return answer(SimpleNamespace(payload=payload))

        async def compete():
            worker.chat.run_once = chat
            for _ in range(4):
                with self.sessions() as db:
                    if not db.scalar(select(ChatRun).filter_by(user_id='other', status='queued')):
                        ChatRunService(db).create(user=db.get(User, 'other'), payload=ChatStreamRequest(content='交互'))
                self.assertTrue(await worker._interactive_or_branch())

        with patch('app.services.branch_analysis.analyze', side_effect=analyze), patch(
                'app.services.branch_analysis.visible', return_value=True):
            asyncio.run(compete())
        self.assertEqual(selected, ['chat', '[T1]', 'chat', '[T2]'])
        self.assertFalse(worker.chat.active)
        with self.sessions() as db:
            run = db.get(ChatRun, self.key)
            self.assertEqual((run.status, run.branch_requests, run.deadline_at), ('queued', 2, self.deadline))


class BranchTests(SharedSlotTests, BranchFixture):
    database = unit.ScheduleTests.database

    def test_gate_and_default_request_compatibility(self):
        payload = dict(conversation_id='source', content='并行分析', client_request_id='parallel', tool_run_mode='auto')
        with patch.dict(os.environ, AIWS_PARALLEL_ANALYSIS='0'):
            self.assertFalse(self.client.get('/assistant/status').json()['parallel_analysis'])
            self.assertEqual(self.client.post('/chat/runs', json=dict(payload, parallel_analysis=True)).status_code, 403)
            self.assertFalse(asyncio.run(branch.run_once(None, 'unused', None)))
        self.uid = 'other'
        self.assertEqual(self.client.post('/chat/runs', json=dict(payload, parallel_analysis=True)).status_code, 403)
        self.uid = 'owner'
        for values in (dict(tool_run_mode='quick_chat'), dict(conversation_id=None), dict(conversation_id='bad')):
            self.assertEqual(self.client.post('/chat/runs', json=dict(payload, parallel_analysis=True, **values)).status_code, 422)
        old = self.client.post('/chat/runs', json=payload).json()
        retry = self.client.post('/chat/runs', json=dict(payload, parallel_analysis=False)).json()
        self.assertEqual(old['id'], retry['id'])
        with self.sessions() as db:
            self.assertNotIn('parallel_analysis', db.get(ChatRun, old['id']).request_json)
        self.assertEqual(self.client.post('/chat/runs', json=dict(payload, parallel_analysis=True)).status_code, 409)

    def test_limited_capacity_and_budget_reserve_final_request(self):
        claim = self.create_parallel()
        with patch.object(branch, 'settings', replace(settings, chat_worker_concurrency=1)):
            self.assertFalse(self.park(claim))
            self.assertIsNone(self.child())
        self.assertFalse(self.park(claim, n=1))
        token = current_tool_persistence.set(SimpleNamespace(claim=claim))
        self.addCleanup(current_tool_persistence.reset, token)
        with self.sessions.begin() as db:
            branch.reserve(db, self.key, tools=12, requests=11)
        for over in (dict(requests=1), dict(tools=1)):
            with self.assertRaises(branch.BranchBudgetExceeded), self.sessions.begin() as db:
                branch.reserve(db, self.key, **over)
        self.assertFalse(self.park(claim))
        self.assertTrue(self.call('start_generation', claim))
        with self.assertRaises(branch.BranchBudgetExceeded), self.sessions.begin() as db:
            branch.reserve(db, self.key, requests=1)
        with self.assertRaises(branch.BranchBudgetExceeded):
            self.call('start_generation', claim)
        detail = self.client.get(self.path+'/branches').json()
        self.assertEqual(detail['budget']['requests_used'], 12)
        self.assertEqual(detail['items'], [])

    def test_cancel_in_flight_and_reconcile_submitted_jobs(self):
        self.assertTrue(self.park())
        child = self.child()
        with self.sessions.begin() as db:
            run = db.get(ChatRun, self.key)
            for i, status in enumerate(('queued', 'running', 'succeeded', 'cancelled')):
                db.add(SandboxJob(id=str(i), user_id=self.uid, project_id='p', plugin_key='demo', release_id='version',
                                  script_key='test', status=status, plan_json='{}', lease_version=1))
                save_operation(WriteFence(run, str(i), f'1:c{i}', 'sandbox.execute', 'x',
                               business_receipt=dict(kind='sandbox', id=str(i))))
        snapshot = self.call('cancel', self.key, self.uid)
        self.assertEqual([step['status'] for step in snapshot['progress']['waits']], ['cancelled']*3)
        self.assertFalse(self.finish(child, result=answer(child)))
        self.assertIsNone(self.child())
        with self.sessions() as db:
            self.assertEqual([j.status for j in db.scalars(select(SandboxJob).order_by(SandboxJob.id))],
                             ['cancelled', 'cancelled', 'succeeded', 'cancelled'])
            self.assertEqual([j.lease_version for j in db.scalars(select(SandboxJob).order_by(SandboxJob.id))], [2, 2, 1, 1])
            self.assertEqual([b.status for b in db.scalars(select(ChatBranch))], ['cancelled']*3)

    def test_disable_and_expiry_never_redispatch(self):
        self.assertTrue(self.park())
        claim = self.child()
        self.age(lease=True)
        self.assertFalse(self.finish(claim, result=answer(claim)))
        self.age()
        self.assertIsNone(self.child())
        with self.sessions() as db:
            run = db.get(ChatRun, self.key)
            self.assertEqual((run.status, run.deadline_at, run.branch_requests), ('queued', self.deadline, 1))
            self.assertEqual([b.status for b in db.scalars(select(ChatBranch))], ['expired']*3)
        self.assertFalse(self.park(self.call('claim_next', 'recovered')))

    def test_switch_off_releases_parent_even_if_running(self):
        self.park(n=2)
        first = self.child()
        with patch.dict(os.environ, AIWS_PARALLEL_ANALYSIS='0'):
            self.assertFalse(self.finish(first, result=answer(first)))
            self.assertIsNone(self.child())
            claim = self.call('claim_next', 'resume')
            self.assertFalse(self.park(claim))
            self.assertTrue(self.call('start_generation', claim))
        with self.sessions() as db:
            self.assertEqual([b.status for b in db.scalars(select(ChatBranch))], ['cancelled']*2)

    def test_revoked_source_and_malformed_result_hidden(self):
        self.assertTrue(self.park())
        bad, revoked = self.child(), self.child()
        self.assertTrue(self.finish(bad, result=None))
        self.assertTrue(self.finish(revoked, result=answer(revoked)))
        last = self.child()
        with patch('app.services.branch_analysis.visible', return_value=True):
            self.assertTrue(self.finish(last, result=answer(last)))
            detail = self.client.get(self.path+'/branches').json()
            self.assertEqual([item['status'] for item in detail['items']], ['failed', 'failed', 'succeeded'])
            self.assertNotIn('forbidden', json.dumps(detail))
        redacted = self.client.get(self.path+'/branches').json()
        self.assertTrue(all(item['kind'] == 'unavailable' for item in redacted['items']))
        self.assertNotIn('selected', json.dumps(redacted))
        self.uid = 'other'
        self.assertEqual(self.client.get(self.path+'/branches').status_code, 404)


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), '需要隔离 PostgreSQL')
class PostgresBranchTests(SharedSlotTests, BranchFixture):
    database = unit.PostgresScheduleTests.database

    def test_migrate_and_worker_slots(self):
        from alembic import command
        from app.core.migrations import migration_config, require_current_schema, upgrade_database
        engine = self.sessions.kw['bind']

        def downgrade():
            with engine.begin() as conn:
                cfg = migration_config()
                cfg.attributes['connection'] = conn
                command.downgrade(cfg, '20261224_05')

        downgrade()
        upgrade_database(engine)
        self.assertTrue(self.park(n=2))
        with self.assertRaisesRegex(RuntimeError, '禁止'):
            downgrade()
        require_current_schema(engine)
        worker = AgentWorker(session_factory=self.sessions)
        observed = []

        async def inspect(sessions, rid, payload, provider):
            observed.append(payload['label'])
            await asyncio.sleep(.05)
            return answer(SimpleNamespace(payload=payload))

        async def slots():
            self.assertTrue(await worker._interactive_or_branch())
            self.assertTrue(await worker._interactive_or_branch())
            self.assertFalse(worker.chat.active)

        with patch('app.services.branch_analysis.analyze', side_effect=inspect), patch(
                'app.services.branch_analysis.visible', return_value=True):
            asyncio.run(slots())
        self.assertEqual(observed, ['[T1]', '[T2]'])
        self.assertEqual(self.client.get(self.path).json()['status'], 'queued')
        self.assertEqual(self.client.get(self.path+'/branches').json()['budget']['requests_used'], 2)

    def test_child_cannot_retry_or_send_after_parent_cancellation(self):
        self.assertTrue(self.park(n=2))
        calls = []

        async def complete(**options):
            calls.append(options)
            return 'ok'

        async def attempt(sessions, rid, payload, provider):
            self.assertEqual(list(vars(provider)), ['complete_chat'])
            if payload['label'] == '[T1]':
                await provider.complete_chat(messages=[])
            else:
                self.call('cancel', self.key, self.uid)
            await provider.complete_chat(messages=[])
            return answer(SimpleNamespace(payload=payload))

        with patch('app.services.branch_analysis.analyze', side_effect=attempt):
            for i in range(2):
                self.assertTrue(asyncio.run(branch.run_once(self.sessions, str(i),
                    lambda: SimpleNamespace(complete_chat=complete))))
        self.assertEqual(len(calls), 1)
        with self.sessions() as db:
            rows = db.scalars(select(ChatBranch).order_by(ChatBranch.position)).all()
            self.assertEqual([row.status for row in rows], ['failed', 'cancelled'])
            self.assertEqual(rows[0].error_code, 'branch_request_denied')

    def test_global_cap_reserves_interactive_slot(self):
        self.assertTrue(self.park())
        with patch.object(branch, 'settings', replace(settings, chat_run_global_concurrency=2)):
            self.assertIsNotNone(self.child())
            self.assertIsNone(self.child())
        with self.sessions() as db:
            other = ChatRunService(db).create(user=db.get(User, 'other'), payload=ChatStreamRequest(content='交互'))
        with patch('app.services.chat_run_service.settings', replace(settings, chat_run_global_concurrency=2)):
            self.assertEqual(self.call('claim_next', 'reserved').run_id, other.id)

    def test_atomic_capacity_and_unique_return(self):
        self.assertTrue(self.park(n=4))
        with ThreadPoolExecutor(4) as pool:
            claims = list(filter(None, pool.map(self.child, range(4))))
            # 同一父行处于短事务时，另一进程 skip_locked，下一轮再领取。
            if len(claims) == 1:
                claims.append(self.child())
            self.assertEqual(len({c.branch_id for c in claims}), 2)
            self.assertIsNone(self.child())
            for uid in ('owner', 'other'):
                with self.sessions() as db:
                    ChatRunService(db).create(user=db.get(User, uid), payload=ChatStreamRequest(content='普通交互'))
            live = self.call('claim_next', 'reserved')
            with self.sessions() as db:
                self.assertEqual(db.get(ChatRun, live.run_id).user_id, 'other')
            self.call('finish', live, status='succeeded', content='ok')
            first, second = claims
            with patch('app.services.branch_analysis.visible', return_value=True):
                results = list(pool.map(lambda c: self.finish(c, result=answer(c)), (first, first)))
                self.assertEqual(sorted(results), [False, True])
                last = self.child()
                self.assertTrue(self.finish(second, error='branch_failed'))
                self.assertTrue(self.finish(last, result=answer(last)))
        with self.sessions() as db:
            run = db.get(ChatRun, self.key)
            self.assertEqual((run.branch_requests, run.status, run.deadline_at), (3, 'queued', self.deadline))
            self.assertEqual(len(list(db.scalars(select(ChatBranch)))), 3)
        claim = self.call('claim_next', 'parent-2')
        self.assertEqual(claim.run_id, self.key)
        with patch('app.services.branch_analysis.visible', return_value=True), patch('app.services.branch_analysis.merge') as merge:
            self.assertFalse(self.park(claim))
            self.assertEqual(len(merge.call_args.args[-1]), 2)
        self.assertTrue(self.call('start_generation', claim))
        self.assertTrue(self.call('finish', claim, status='succeeded', content='唯一正式结果'))
        self.assertFalse(self.finish(last, result=answer(last)))
