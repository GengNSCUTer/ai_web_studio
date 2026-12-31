"""历史读取、撤回、失效入口和剩余共享校验。"""

from datetime import timedelta
import os
from unittest.mock import patch

from app.api.routes.personal import router
from app.models.personal import PersonalEvent, PersonalGrant, PersonalInbox, PersonalRun
from app.services.schedule_resources import validate_resources
from backend.tests import test_personal_threads as threads


class PersonalHistory(threads.ThreadFixture):
    database = threads.ThreadTest.database

    def setUp(self):
        super().setUp()
        self.seed('old', thread=None, project='project')
        refs = dict(user_id='owner', task_id='old', created_at=self.stamp)
        with self.session.begin() as db:
            db.add(PersonalGrant(id='notify', action='feishu.notify', resource_id='self', max_uses=1,
                expires_at=self.stamp + timedelta(hours=1), recipient='private-recipient', **refs))
            for kind, state in [('skill', 'approved'), ('approval', 'pending'), ('result', 'ready')]:
                db.add(PersonalInbox(id=kind, run_id='run-old', kind=kind, status=state,
                    title='历史', body='说明', call_id='private-call', **refs))
            db.add(PersonalEvent(user_id='other', created_at=self.stamp))
            fetch = dict(group='studio_web', action='fetch', arguments={'token': 'private-argument'},
                         result=dict(status='ok', data=dict(url='https://example.org/?private=query#anchor',
                                                           unchanged=True, content='private-text')))
            read = dict(group='studio_project', action='read_file', result=dict(status='ok', data=dict(
                revision_id='r', coverage='complete', truncated=False, unchanged=True)))
            db.get(PersonalRun, 'run-old').calls = dict(fetch=fetch, read=read)

    def test_only_continue_and_revoke_remain(self):
        self.assertEqual({r.path for r in router.routes if 'POST' in r.methods}, {
            '/assistant/thread-continue', '/assistant/threads/{thread_id}/continue',
            '/inbox/{key}/revoke', '/permission-grants/{key}/revoke'})
        for path in ('/assistant/messages', '/permission-grants', '/personal-tasks'):
            self.assertEqual(self.client.post(path, json={}).status_code, 405)
        for path in ('/internal/assistant/tools/studio_project', '/personal-tasks/old/confirm',
                     '/personal-tasks/old/run', '/inbox/approval/approve', '/inbox/approval/reject'):
            self.assertEqual(self.client.post(path, json={}).status_code, 404)
        for key in ('approval', 'result'):
            self.assertEqual(self.client.post('/inbox/' + key + '/revoke').status_code, 409)
        self.assertEqual(self.client.get('/inbox/approval').json()['status'], 'pending')

    def test_status_owner_events_and_revocation(self):
        with patch.dict(os.environ, AIWS_PARALLEL_ANALYSIS='1', AIWS_TEAM_MODE='0'):
            self.assertEqual(self.client.get('/assistant/status').json(), dict(
                enabled=True, legacy_execution=False, parallel_analysis=True, team_mode=False, last_event_id=0))
        self.uid = 'other'
        for path in ('/assistant/status', '/assistant/messages', '/assistant/events', '/inbox'):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post('/inbox/skill/revoke').status_code, 404)
        self.uid = 'owner'
        item = self.client.post('/inbox/skill/revoke').json()
        self.assertEqual(item['status'], 'revoked')
        self.assertNotIn('private-call', str(item))
        first = self.client.get('/assistant/status').json()['last_event_id']
        self.assertEqual(first, 2)
        grant = self.client.post('/permission-grants/notify/revoke').json()
        self.assertIsNotNone(grant['revoked_at'])
        self.assertNotIn('private-recipient', str(grant))
        self.assertEqual(self.client.get('/assistant/events?after=2').text, 'retry: 3000\n\nid: 3\ndata: {}\n\n')
        self.assertEqual(self.client.get('/assistant/events?before=3').text, 'retry: 3000\n\nid: 2\ndata: {}\n\n')
        with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=''):
            self.assertEqual(self.client.get('/assistant/status').status_code, 404)

    def test_history_receipt_visibility(self):
        response = self.client.get('/personal-tasks/old')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('private', response.text)
        fetch, read = response.json()['runs'][0]['receipts']
        self.assertEqual(fetch['data'], dict(url='https://example.org/', coverage='unknown', truncated=None))
        self.assertNotIn('unchanged', fetch)
        self.assertEqual(read['revision_id'], 'r')
        self.assertTrue(read['unchanged'])

    def test_damaged_receipts_do_not_hide_history_or_reveal_payloads(self):
        with self.session.begin() as db:
            db.get(PersonalRun, 'run-old').calls = dict(broken={'secret': 'private'}, empty=None,
                malformed=dict(group='studio_web', action='fetch', result=dict(status='ok', data=dict(
                    url='https://private@example.org/', download_url='https://private@example.org/',
                    file_id={'secret': 'private'}, unchanged='private'))))
        response = self.client.get('/personal-tasks/old')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('private', response.text)
        receipts = response.json()['runs'][0]['receipts']
        self.assertEqual([item['status'] for item in receipts], ['unavailable', 'unavailable', 'ok'])
        self.assertEqual(receipts[-1]['data']['coverage'], 'unknown')

    def test_resource_validation(self):
        from app.models.project_file import ProjectFile
        with self.session.begin() as db:
            for key, name, owner in [('ok', 'notes.md', 'owner'), ('text', 'notes.txt', 'owner'),
                                     ('private', '.env', 'owner'), ('foreign', 'other.md', 'other')]:
                db.add(ProjectFile(id=key, user_id=owner, project_id='project', file_name=name,
                                   storage_key=key, kind='text'))
            db.flush()
            args = dict(project_id='project', file_ids=['ok'], urls=[], report_file_id='ok')
            validate_resources(db, user_id='owner', **args)
            for bad in (dict(file_ids=['private']), dict(file_ids=['foreign']), dict(project_id=None),
                        dict(report_file_id='text'), dict(urls=['https://user:password@example.org/'])):
                with self.assertRaises(ValueError):
                    validate_resources(db, user_id='owner', **{**args, **bad})
