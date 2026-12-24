"""TEST-015 保留原始关系、历史读取和调度游标，交接与回退可重复。"""

from datetime import timedelta
import json
import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend.tests import test_workspace_schedules as unit
from app.models.conversation import Conversation
from app.models.personal import PersonalTask, PersonalRun, PersonalGrant, PersonalHandoff, PersonalInbox
from app.models.plugin import SandboxJob
from app.services.personal_tasks import utc
from app.services.skill_guides import approved_guides
from scripts.workspace_handoff import handoff


TICK = unit.STAMP.replace(hour=1, minute=0)


def legacy(db, key='local', **options):
    fields = dict(id=key, key='secret-key-'+key, title='secret-title', goal='根据所选文件生成报告，请勿联网',
                  project_id='p', file_ids=['selected'], schedule='manual', timezone='Asia/Shanghai', urls=[],
                  created_at=TICK, updated_at=TICK, user_id='owner', notify_feishu=False, progress='secret-progress')
    task = PersonalTask(**{**fields, **options})
    db.add(task)
    db.flush()
    return task


class HandoffTests(unit.Fixture):
    database = unit.ScheduleTests.database

    def setUp(self):
        super().setUp()
        self.enterContext(patch('scripts.workspace_handoff.now', return_value=unit.STAMP))

    def transfer(self, mode='preview', *keys):
        with self.sessions.begin() as db:
            return handoff(db, self.uid, mode=mode, task_ids=keys)

    def test_tick_pause_and_deleted_conversation(self):
        with self.sessions.begin() as db:
            legacy(db, schedule='daily', at='09:00', next_run_at=TICK)
            db.add(PersonalRun(task_id='local', user_id=self.uid, created_at=TICK, status='failed', scheduled_at=TICK))
        preview = self.transfer()
        self.assertNotIn('secret-', json.dumps(preview))
        self.assertEqual((preview['eligible'], preview['changed']), (1, 0))
        with self.sessions() as db:
            self.assertIsNone(db.get(PersonalHandoff, 'local'))
        self.assertEqual(self.transfer('apply')['changed'], 1)
        self.assertEqual(self.transfer('apply')['changed'], 0)
        self.assertEqual(self.tick(), 0)
        path = '/workspace/schedules/local'
        self.assertTrue(self.client.get(path).json()['handoff'])
        self.assertEqual(self.client.post(path+'/pause').status_code, 200)
        self.assertEqual(self.transfer('rollback')['changed'], 1)
        self.assertEqual(self.transfer('rollback')['changed'], 0)
        with self.sessions.begin() as db:
            task = db.get(PersonalTask, 'local')
            link = db.get(PersonalHandoff, 'local')
            self.assertEqual((task.scheduler, task.status, task.progress), ('legacy', 'paused', 'secret-progress'))
            self.assertEqual(utc(task.next_run_at), TICK+timedelta(days=1))
            self.assertEqual(utc(link.original_next_run_at), TICK)
            cid = link.conversation_id
            with self.assertRaises(HTTPException):
                unit.plans.require_interactive(db, cid)
        self.assertEqual(self.transfer('apply')['changed'], 1)
        with self.sessions() as db:
            self.assertEqual(db.get(PersonalTask, 'local').conversation_id, cid)
        self.transfer('rollback')
        with self.sessions.begin() as db:
            db.delete(db.get(Conversation, cid))
        self.assertIn('conversation_missing', self.transfer('apply')['items'][0]['reasons'])

    def test_scope_unresolved_and_bound_owner_only(self):
        with self.sessions.begin() as db:
            legacy(db, 'other-task', user_id='other', project_id=None, file_ids=[])
            legacy(db, 'urls', urls=['https://example.org/secret-url'])
            legacy(db, 'notify', notify_feishu=True)
            legacy(db, 'missing', file_ids=['missing'])
            legacy(db, 'zone', timezone='Invalid/City')
            legacy(db, 'active')
            db.add(PersonalRun(id='old-run', task_id='active', user_id=self.uid, created_at=TICK, status='running'))
            db.add(PersonalGrant(task_id='active', user_id=self.uid, created_at=TICK, action='write', resource_id='x',
                                 expires_at=TICK+timedelta(days=7), max_uses=2))
            db.flush()
            for status in ['pending', 'unknown']:
                db.add(PersonalInbox(run_id='old-run', task_id='active', user_id=self.uid, created_at=TICK,
                                     kind='result', title='secret-item', body='secret-body', status=status))
        with self.assertRaises(ValueError):
            self.transfer('apply', 'active', 'other-task')
        result = self.transfer('apply')
        self.assertEqual((result['before']['tasks'], result['changed']), (5, 0))
        self.assertNotIn('secret-', json.dumps(result))
        self.assertEqual(result['before']['grant_remaining'], 2)
        reasons = {r for item in result['items'] for r in item['reasons']}
        self.assertEqual(reasons, {'in_flight', 'pending', 'grant_remaining', 'unconfirmed_delivery', 'notification',
                                   'invalid_calendar_or_scope', 'resource_unavailable', 'external_sources'})
        self.uid = 'other'
        with self.assertRaises(ValueError):
            self.transfer()

    def test_damaged_receipt_collection_blocks_handoff(self):
        with self.sessions.begin() as db:
            legacy(db)
            db.add(PersonalRun(task_id='local', user_id=self.uid, created_at=TICK, status='succeeded',
                               calls=['secret-data']))
        result = self.transfer('apply')
        self.assertEqual(result['changed'], 0)
        self.assertEqual(result['items'][0]['reasons'], ['broken_reference'])
        self.assertNotIn('secret-data', json.dumps(result))

    def test_history_and_revoke_only(self):
        with self.sessions.begin() as db:
            legacy(db)
            refs = dict(task_id='local', user_id=self.uid, created_at=TICK)
            db.add(PersonalRun(id='old-run', status='succeeded', calls={'a': dict(group='studio_sandbox',
                action='run_code', result=dict(status='ok', data=dict(job_id='job')))}, **refs))
            db.add(SandboxJob(id='job', user_id=self.uid, project_id='p', plugin_key='test', release_id='r',
                script_key='test', status='succeeded', plan_json=json.dumps(dict(personal=dict(run_id='old-run'))),
                result_json=json.dumps(dict(artifacts=[dict(name='result.txt', content='secret-data')]))))
            db.flush()
            db.add(PersonalInbox(id='guide', run_id='old-run', kind='skill', title='guide', body='method',
                                 status='approved', **refs))
            for action in ('old', 'report.replace'):
                db.add(PersonalGrant(id=action, action=action, resource_id='x', expires_at=TICK, max_uses=1, **refs))
        self.assertEqual(self.transfer('apply')['after']['sandbox_artifacts'], 1)
        history = self.client.get('/personal-tasks/local').json()
        self.assertTrue(history['handoff'])
        self.assertEqual(history['progress'], 'secret-progress')
        self.assertEqual(self.client.post('/personal-tasks/local/run').status_code, 404)
        self.assertEqual(self.client.get('/personal-tasks').json(), [])
        with self.sessions() as db:
            self.assertEqual(len(approved_guides(db, self.uid, 'p')), 1)
        self.assertEqual(self.client.get('/inbox/guide').status_code, 200)
        self.assertEqual(self.client.post('/inbox/guide/revoke').status_code, 200)
        self.assertEqual([i['id'] for i in self.client.get('/permission-grants').json()], ['old'])
        self.assertEqual(self.client.post('/permission-grants/old/revoke').status_code, 200)
        self.assertEqual(self.client.post('/permission-grants/report.replace/revoke').status_code, 404)
        with self.sessions.begin() as db:
            self.assertEqual(approved_guides(db, self.uid, 'p'), [])
            db.delete(db.get(SandboxJob, 'job'))
        self.assertIn('broken_reference', self.transfer('rollback')['items'][0]['reasons'])


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), '需要隔离 PostgreSQL')
class ReportTests(unittest.TestCase):
    def test_pending_then_consumed_then_return_and_download(self):
        from backend.tests.test_schedule_research import WeeklyTests, FILE
        from app.api.routes import artifacts
        from app.services.agent_runtime_service import AgentRuntimeService
        from app.services.artifact_receipts import deliveries
        case = WeeklyTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.client.app.include_router(artifacts.router)
        with case.sessions.begin() as db:
            legacy(db, report_file_id='report')
            self.assertEqual(handoff(db, case.uid, mode='apply')['changed'], 1)
        case.path = '/workspace/schedules/local'
        row = case.execute([[FILE]], '本周进展 [T1]')
        path = f"/artifacts/{row['artifact_id']}/download"
        data = case.client.get(path).content
        with case.sessions() as db:
            result = handoff(db, case.uid, mode='rollback')
            self.assertEqual((result['changed'], result['before']['pending'], result['before']['chat_attachments']),
                             (0, 1, 1))
            db.rollback()
            service = AgentRuntimeService(db)
            params = dict(user_id=case.uid, approval_id=row['deliveries'][0]['approval_id'])
            token = service.issue_approval_challenge(**params)
            service.apply_approved_file_edit(**params, approval_token=token)
        with case.sessions.begin() as db:
            result = handoff(db, case.uid, mode='rollback')
            self.assertEqual(result['changed'], 1, result)
        with case.sessions() as db:
            current = deliveries(db, case.uid, run_id=row['run_id'])[-1]
            self.assertFalse(current['can_replace'])
            self.assertEqual(current['deliveries'][0]['status'], 'verified')
        response = case.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, data)
        case.uid = 'other'
        self.assertEqual(case.client.get(path).status_code, 404)
