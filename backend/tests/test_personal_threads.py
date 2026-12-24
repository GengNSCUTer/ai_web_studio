import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.api.routes.personal import router
from app.core.database import Base
from app.core.migrations import upgrade_database
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.personal import PersonalTask, PersonalRun, PersonalThreadLink, PersonalInbox, PersonalGrant, ACTIVE
from app.models.project import Project
from app.models.user import User
from app.repositories.message_repo import MessageRepository
from app.services.message_service import MessageService
from app.services.memory_candidate_runtime import MemoryExtractionJobService, MemoryExtractionJob
from app.services.personal_tasks import now


class ThreadFixture(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, AIWS_PERSONAL_USER_ID='owner')
        env.start()
        self.addCleanup(env.stop)
        engine = self.database()
        self.addCleanup(engine.dispose)
        self.session = sessionmaker(engine, autoflush=False)
        self.uid = 'owner'
        self.stamp = now()
        with self.session.begin() as db:
            db.add_all([User(id='owner'), User(id='other')])
            db.flush()
            db.add(Project(id='project', user_id='owner', name='项目', default_model='local'))

        def database():
            with self.session() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = database
        app.dependency_overrides[get_current_user] = lambda: User(id=self.uid)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def seed(self, key, thread='old', project=None, status='succeeded', uid='owner', answer='成功'):
        with self.session.begin() as db:
            db.add(PersonalTask(user_id=uid, id=key, key=key, title='主题' + key, goal='问题' + key,
                thread_id=thread, project_id=project, created_at=self.stamp, updated_at=self.stamp,
                file_ids=['hidden-file'], urls=['hidden-url'], schedule='manual', timezone='UTC', notify_feishu=False))
            db.flush()
            if status:
                db.add(PersonalRun(id='run-' + key, user_id=uid, task_id=key, created_at=self.stamp, status=status,
                                   summary=answer, error='hidden-error' if status == 'failed' else '',
                                   calls={'hidden-tool': {'secret': 'hidden-key'}}))

    def resume(self, thread='old'):
        return self.client.post('/assistant/threads/' + thread + '/continue')

    def verify_deleted(self, cid):
        with self.session.begin() as db:
            db.delete(db.get(Conversation, cid))
        self.assertEqual(self.resume().status_code, 409)
        self.assertEqual(self.client.get('/assistant/threads/old/messages').status_code, 200)
        self.assertEqual(self.client.post('/assistant/messages', json=dict(
            thread_id='old', content='旧写入', idempotency_key='after')).status_code, 409)


class ThreadTest(ThreadFixture):
    def database(self):
        engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
        Base.metadata.create_all(engine)
        return engine

    @patch.dict(os.environ, AIWS_LEGACY_EXECUTION="0")
    def test_disabled_keeps_history_and_continuation(self):
        self.seed('a')
        self.assertEqual(self.client.get('/assistant/threads/old/messages').status_code, 200)
        self.assertEqual(self.resume().json()['imported_pairs'], 1)
        self.assertEqual(self.client.get('/assistant/messages').status_code, 200)
        self.uid = 'other'
        self.assertEqual(self.resume().status_code, 404)

    def test_owner_scope_pages_and_gaps(self):
        self.seed('a')
        self.seed('b', status='failed', answer='hidden-draft')
        self.seed('c', status=None)
        self.seed('d', thread='other', project='project')
        self.seed('e', thread='private', uid='other')
        self.seed('f', uid='other')
        base = '/assistant/threads'
        first = self.client.get(base, params={'limit': 1}).json()
        second = self.client.get(base, params={'cursor': first['next_cursor']}).json()
        self.assertEqual([t['thread_id'] for t in first['items'] + second['items']], ['other', 'old'])
        self.assertEqual(second, self.client.get(base, params={'project_id': 'none'}).json())
        self.assertEqual(second['items'][0]['gap_count'], 2)
        path = base + '/old/messages'
        newest = self.client.get(path, params={'limit': 2}).json()
        older = self.client.get(path, params={'cursor': newest['next_cursor']}).json()
        items = older['items'] + newest['items']
        self.assertEqual([item['id'] for item in items], ['a', 'run-a', 'b', 'run-b', 'c', 'missing-c'])
        self.assertEqual([item['gap'] for item in items], [False]*2 + [True]*4)
        self.assertNotIn('hidden', str(items))
        self.assertEqual(self.client.get(path, params={'cursor': 'bad'}).status_code, 422)
        self.assertEqual(self.resume('private').status_code, 404)
        for self.uid, binding in [('other', 'owner'), ('owner', '')]:
            with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=binding):
                for response in [self.client.get(base), self.client.get(path), self.resume()]:
                    self.assertEqual(response.status_code, 404)

    def test_busy_invalid_and_project_changes(self):
        self.seed('a', project='project')
        for status in ACTIVE:
            self.seed(status, project='project', status=status)
            self.assertEqual(self.resume().status_code, 409)
            with self.session.begin() as db:
                db.get(PersonalRun, 'run-' + status).status = 'failed'
        self.seed('missing', thread='missing', status=None)
        self.seed('blank', thread='blank', answer='\n \t')
        self.seed('mixed1', thread='mixed')
        self.seed('mixed2', thread='mixed', project='project')
        for thread in ['missing', 'blank']:
            self.assertEqual(self.resume(thread).status_code, 409)
        self.check_hidden('mixed')
        with self.session.begin() as db:
            db.get(Project, 'project').user_id = 'other'
        self.check_hidden('old')
        with self.session.begin() as db:
            db.delete(db.get(Project, 'project'))
        self.check_hidden('old')

    def check_hidden(self, thread):
        self.assertEqual(self.resume(thread).status_code, 404)
        self.assertEqual(self.client.get('/assistant/threads/' + thread + '/messages').status_code, 404)
        self.assertNotIn(thread, [row['thread_id'] for row in self.client.get('/assistant/threads').json()['items']])
        self.assertEqual(self.client.get('/assistant/messages', params={'thread_id': thread}).json(), [])

    def test_special_thread_and_inbox_scope(self):
        params = {'thread_id': '问号?%/旧'}
        self.seed('a', thread=params['thread_id'], project='project')
        self.seed('b')
        with self.session.begin() as db:
            db.add(PersonalInbox(id='item', user_id='owner', task_id='a', run_id='run-a', title='答复',
                                 body='正文', kind='result', status='ready', created_at=self.stamp))
            db.get(PersonalRun, 'run-b').user_id = 'other'
        self.assertEqual(self.client.get('/assistant/messages', params={'thread_id':'old'}).json(), [])
        self.assertEqual(self.client.get('/assistant/thread-messages', params=params).status_code, 200)
        self.assertEqual(self.client.post('/assistant/thread-continue', params=params).status_code, 200)
        self.assertEqual(self.client.get('/inbox?project_id=none').json(), [])
        item = self.client.get('/inbox/item').json()
        self.assertEqual(item['thread_id'], params['thread_id'])
        self.assertEqual(self.client.get('/inbox?project_id=project').json(), [item])
        self.assertEqual(self.client.get('/inbox/item?project_id=none').status_code, 404)
        with self.session.begin() as db:
            db.get(Project, 'project').user_id = 'other'
        self.assertEqual(self.client.get('/inbox').json(), [])
        self.assertEqual(self.client.get('/inbox/item').status_code, 404)
        self.assertEqual(self.client.post('/inbox/item/approve').status_code, 404)
        self.assertEqual(self.client.get('/personal-tasks/a').status_code, 404)

    def test_moved_task_and_grant_hidden(self):
        self.seed('a', thread=None, project='project')
        with self.session.begin() as db:
            db.add(PersonalGrant(id='g', user_id='owner', task_id='a', action='report.write', resource_id='file',
                                 expires_at=self.stamp, created_at=self.stamp, max_uses=1))
        for path in ['/personal-tasks', '/permission-grants']:
            self.assertEqual(len(self.client.get(path).json()), 1)
        with self.session.begin() as db:
            db.get(Project, 'project').user_id = 'other'
        for path in ['/personal-tasks', '/permission-grants']:
            self.assertEqual(self.client.get(path).json(), [])
        self.assertEqual(self.client.get('/personal-tasks/a').status_code, 404)
        self.assertEqual(self.client.post('/personal-tasks/a/run').status_code, 404)
        self.assertEqual(self.client.post('/permission-grants/g/revoke').status_code, 404)

    def test_next_chat_and_manual_rescan_skip_imports(self):
        self.seed('a')
        cid = self.resume().json()['conversation_id']
        with self.session.begin() as db:
            service = MessageService(MessageRepository(db))
            rows = service.list_messages(cid)
            self.assertEqual([m.personal_run_id for m in rows], ['run-a'] * 2)
            self.assertEqual([m.origin for m in rows], ['personal_history'] * 2)
            target = db.get(Conversation, cid)
            target.memory_scan_cursor = target.memory_extraction_cursor = 0
            new = MessageRepository(db).create(Message(conversation_id=cid, role='user', content='新问题'))
            assistant = MessageRepository(db).create(Message(conversation_id=cid, role='assistant', content='答复'))
            self.assertEqual((new.sequence, assistant.sequence), (3, 4))
            job = MemoryExtractionJobService(db).enqueue_after_turn(user_id='owner',
                conversation_id=cid, assistant_message_id=assistant.id, force=True, commit=False)
            self.assertEqual(job.source_message_ids, new.id)

    def test_import_and_forced_memory_scan(self):
        self.seed('a', project='project', answer='Bearer should-not-pass')
        self.seed('b', project='project', status='failed')
        self.seed('c', project='project', answer='{"api_key":"hidden-credential"}')
        with self.session.begin() as db:
            db.get(PersonalTask, 'a').goal = '请记住我的项目使用本地部署'
        result = self.resume().json()
        self.assertEqual(result, self.resume().json())
        self.assertEqual((result['imported_pairs'], result['gap_count']), (2, 1))
        cid = result['conversation_id']
        with self.session.begin() as db:
            target = db.get(Conversation, cid)
            self.assertEqual((target.project_id, target.model_name), ('project', 'local'))
            self.assertEqual((target.message_sequence_high_water, target.memory_scan_cursor,
                              target.memory_extraction_cursor), (4, 4, 4))
            rows = db.scalars(select(Message).order_by(Message.sequence)).all()
            self.assertEqual([m.role for m in rows], ['user', 'assistant']*2)
            self.assertEqual([m.personal_run_id for m in rows], ['run-a']*2 + ['run-c']*2)
            self.assertTrue(all(m.origin == 'personal_history' for m in rows))
            self.assertNotIn('should-not-pass', rows[1].content)
            self.assertFalse(any('hidden' in m.content for m in rows))
            self.assertIsNone(MemoryExtractionJobService(db).enqueue_after_turn(user_id='owner',
                conversation_id=cid, assistant_message_id=rows[-1].id, force=True, commit=False))
            self.assertIsNone(db.scalar(select(MemoryExtractionJob)))
            target.project_id = None
        self.assertEqual(self.resume().status_code, 409)
        self.verify_deleted(cid)


@unittest.skipUnless(os.environ.get('TEST_POSTGRES_URL'), '需要独立测试数据库')
class ThreadPostgresTest(ThreadFixture):
    def database(self):
        url = make_url(os.environ['TEST_POSTGRES_URL'])
        name = 'aiws_threads_' + uuid4().hex[:12]
        admin = create_engine(url.set(database='postgres'), isolation_level='AUTOCOMMIT')
        self.addCleanup(admin.dispose)

        def ddl(sql):
            with admin.connect() as conn:
                conn.execute(text(sql))

        ddl(f'CREATE DATABASE "{name}"')
        self.addCleanup(ddl, f'DROP DATABASE "{name}" WITH (FORCE)')
        engine = create_engine(url.set(database=name))
        upgrade_database(engine)
        return engine

    def test_concurrent_import_and_tombstone(self):
        self.seed('a')
        self.seed('b')
        page = self.client.get('/assistant/threads/old/messages?limit=1').json()
        self.assertEqual(page['items'][0]['id'], 'b')
        earlier = self.client.get('/assistant/threads/old/messages', params={'cursor':page['next_cursor']}).json()
        self.assertEqual(earlier['items'][0]['id'], 'a')
        self.assertEqual(self.client.post('/personal-tasks/a/pause').status_code, 409)
        ready = Barrier(2)

        def request(_):
            ready.wait(timeout=5)
            return self.resume().json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(request, range(2))
        self.assertEqual(first, second)
        with self.session() as db:
            self.assertEqual(db.scalars(select(Conversation.id)).one(), first['conversation_id'])
            self.assertEqual(len(db.scalars(select(Message)).all()), 4)
        self.verify_deleted(first['conversation_id'])
        with self.session() as db:
            self.assertIsNone(db.get(PersonalThreadLink, ('owner', 'old')).conversation_id)
