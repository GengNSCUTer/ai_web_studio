"""TEST-006 日历、授权边界与 PostgreSQL 原子触发。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, select, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_db, get_current_user
from app.api.routes import conversations, messages, projects, shares
from app.api.routes.personal import router
from app.api.routes.workspace_schedules import router as schedules_router
from app.core.database import Base
from app.core.migrations import upgrade_database
from app.models.chat_run import ChatRun, ChatRunEvent, ChatRunMemoryTrigger
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.personal import PersonalTask, PersonalRun
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.models.user import User
from app.repositories.conversation_repo import ConversationRepository
from app.schemas.message import ChatStreamRequest
from app.services import schedule_service as plans
from app.services.chat_execution_models import ExistingTurnExecutionInput
from app.services.chat_execution_service import ChatExecutionService
from app.services.chat_run_service import ChatRunService
from app.services.chat_run_worker import ChatRunWorker
from app.services.chat_provider_service import ChatStreamEvent
from app.services.conversation_service import ConversationService
from app.services.personal_tasks import utc
from app.services.schedule_calendar import occurrence

BASE = '/workspace/schedules'
STAMP = datetime(2026, 12, 28, 2, 30, tzinfo=UTC)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.uid = 'owner'
        for ctx in [patch.dict(os.environ, AIWS_PERSONAL_USER_ID='owner'), patch.object(plans, 'now', return_value=STAMP)]:
            ctx.start()
            self.addCleanup(ctx.stop)
        engine = self.database()
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
        with self.sessions.begin() as db:
            db.add_all([User(id='owner'), User(id='other')])
            db.flush()
            db.add(Project(id='p', user_id='owner', name='测试'))
            db.flush()
            db.add(Conversation(id='source', user_id='owner', project_id='p', model_name='test'))
            for fid in ('selected', 'unselected'):
                db.add(ProjectFile(id=fid, user_id='owner', project_id='p', kind='text', storage_key='test',
                                   file_name=fid+'.txt', parsed_text='body-' + fid))

        def database():
            with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.include_router(schedules_router)
        for routes in (conversations, messages, projects, shares):
            app.include_router(routes.router)
        app.dependency_overrides[get_db] = database
        app.dependency_overrides[get_current_user] = lambda: User(id=self.uid)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def create(self, **options):
        data = dict(idempotency_key='test', title='报告', goal='完成说明', schedule='manual')
        response = self.client.post(BASE, json={**data, **options})
        self.assertEqual(response.status_code, 200, response.text)
        self.path = BASE + '/' + response.json()['id']
        return response.json()

    def confirm(self, **options):
        self.create(**options)
        response = self.client.post(self.path + '/confirm')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def manual(self, key='manual'):
        return self.client.post(self.path + '/run', json={'idempotency_key': key})

    def tick(self):
        with self.sessions() as db:
            return plans.schedule_due(db)


class ScheduleTests(Fixture):
    def database(self):
        # 心跳和结算使用独立事务。共享一条内存连接会让心跳回滚尚未提交的结算。
        folder = self.enterContext(TemporaryDirectory(prefix='schedule-'))
        engine = create_engine(f"sqlite:///{Path(folder) / 'runs.db'}")
        with engine.connect() as conn:
            conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        Base.metadata.create_all(engine)
        return engine

    def test_worker_commit_is_isolated_from_heartbeat_rollback(self):
        self.confirm()
        run_id = self.manual().json()['run_id']
        with self.sessions.begin() as writer:
            writer.get(ChatRun, run_id).status = 'running'
            writer.flush()
            with self.sessions() as heartbeat:
                observed = heartbeat.get(ChatRun, run_id).status
                heartbeat.rollback()
        with self.sessions() as db:
            self.assertEqual((observed, db.get(ChatRun, run_id).status), ('queued', 'running'))

    def test_weekdays_weekly_and_dst(self):
        task = SimpleNamespace(schedule='weekly', weekday=0, timezone='Asia/Shanghai', at='09:00')
        self.assertEqual(occurrence(task, STAMP, -1), STAMP.replace(hour=1, minute=0))
        task.schedule = 'weekdays'
        self.assertEqual(occurrence(task, STAMP - timedelta(days=1), -1),
                         STAMP.replace(hour=1, minute=0) - timedelta(days=3))
        task.schedule, task.timezone, task.at = 'daily', 'America/New_York', '02:30'
        self.assertEqual(occurrence(task, datetime(2026, 3, 8, tzinfo=UTC), 1), datetime(2026, 3, 9, 6, 30, tzinfo=UTC))
        task.at = '01:30'
        self.assertEqual(occurrence(task, datetime(2026, 11, 1, 7, tzinfo=UTC), -1), datetime(2026, 11, 1, 5, 30, tzinfo=UTC))

    def test_owner_preview_and_legacy_isolation(self):
        draft = self.create(schedule='weekly', weekday=0, at='09:00')
        self.assertEqual(draft['status'], 'draft')
        self.assertEqual(utc(datetime.fromisoformat(draft['next_run_at'])), STAMP.replace(hour=1, minute=0)+timedelta(days=7))
        self.assertEqual(self.manual().status_code, 409)
        self.assertEqual(self.client.get('/personal-tasks').json(), [])
        self.assertEqual(self.client.get('/personal-tasks/' + draft['id']).status_code, 404)
        self.assertEqual(self.client.get(BASE + '?project_id=p').json()['items'], [])
        self.assertEqual(len(self.client.get(BASE + '?project_id=none').json()['items']), 1)
        for uid, owner in [('other', 'owner'), ('owner', '')]:
            self.uid = uid
            with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=owner):
                self.assertEqual(self.client.get(BASE).status_code, 404)
                self.assertEqual(self.client.post(self.path + '/confirm').status_code, 404)

    def test_no_implicit_authority(self):
        payload = dict(title='t', goal='g', idempotency_key='key', schedule='manual')
        for extra in [dict(network=True), dict(delivery='write'), dict(report_file_id='selected'),
                      dict(urls=['https://invalid.test']), dict(schedule='weekly', weekday=7, at='10:00'),
                      dict(schedule='weekly', at='10:00'), dict(file_ids=['selected']), dict(timezone='Invalid')]:
            self.assertEqual(self.client.post(BASE, json={**payload, **extra}).status_code, 422)
        for extra in [dict(source_conversation_id='source'), dict(project_id='p', file_ids=['missing'])]:
            self.assertEqual(self.client.post(BASE, json={**payload, **extra}).status_code, 409)
        self.create(project_id='p', source_conversation_id='source')
        with self.sessions.begin() as db:
            db.get(Conversation, 'source').project_id = None
        self.assertEqual(self.client.post(self.path + '/confirm').status_code, 409)

    def test_dedicated_conversation_protection_and_scope(self):
        plan = self.confirm(project_id='p')
        base = '/conversations/' + plan['conversation_id']
        self.assertEqual(self.client.get(base).json()['schedule_id'], plan['id'])
        self.assertEqual(self.client.post(base + '/share', json={}).status_code, 409)
        self.assertEqual(self.client.post(base + '/messages', json={'content': 'new'}).status_code, 409)
        self.assertEqual(self.client.patch(base, json={'project_id': None}).status_code, 409)
        self.assertEqual(self.client.delete(base).status_code, 409)
        self.assertEqual(self.client.delete('/projects/p').status_code, 409)
        self.assertEqual(self.client.post(self.path + '/pause').status_code, 200)
        self.assertEqual(self.client.delete(base).status_code, 409)
        self.assertEqual(self.client.delete('/projects/p').status_code, 409)
        self.uid = 'other'
        with self.sessions() as db:
            with self.assertRaises(HTTPException) as error:
                ChatRunService(db).create(user=db.get(User, 'other'),
                    payload=ChatStreamRequest(conversation_id=plan['conversation_id'], content='不可见'))
            self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(self.client.get(base).status_code, 404)
        self.assertEqual(self.client.post(base + '/share', json={}).status_code, 404)

    def test_calendar_preview_retry_and_pagination(self):
        options = dict(schedule='weekly', weekday=0, at='09:00')
        first = self.create(**options)
        self.assertEqual(first, self.create(**options))
        self.assertEqual(self.client.post(BASE, json=dict(idempotency_key='test', goal='其他', title='t', **options)).status_code, 409)
        second = self.create(idempotency_key='another')
        page = self.client.get(BASE + '?limit=1').json()
        after = self.client.get(BASE, params={'cursor': page['next_cursor']}).json()
        self.assertEqual({i['id'] for i in page['items'] + after['items']}, {first['id'], second['id']})
        self.assertIsNone(after['next_cursor'])

    def test_manual_retry_and_private_conversation(self):
        plan = self.confirm(schedule='weekdays', at='09:00')
        self.assertEqual(self.client.post(self.path + '/confirm').status_code, 409)
        result = self.manual().json()
        self.assertEqual(result, self.manual().json())
        self.assertEqual(self.manual('another').status_code, 409)
        detail = self.client.get(self.path).json()
        self.assertEqual(detail['next_run_at'], plan['next_run_at'])
        self.assertEqual(detail['recent_runs'][0]['run_id'], result['run_id'])
        self.assertIsNone(detail['recent_runs'][0]['scheduled_at'])
        cid = plan['conversation_id']
        with self.sessions() as db:
            service = ConversationService(ConversationRepository(db))
            self.assertEqual(service.get_conversation(cid, 'owner').schedule_id, plan['id'])
            self.assertIn(plan['id'], [c.schedule_id for c in service.list_conversations('owner')])
            with self.assertRaises(HTTPException):
                ChatRunService(db).create(user=db.get(User, 'owner'), payload=ChatStreamRequest(conversation_id=cid, content='插入'))
            with self.assertRaises(HTTPException):
                ConversationService(ConversationRepository(db)).delete_conversation(cid, 'owner')
        self.assertEqual(self.client.post(self.path + '/cancel').status_code, 200)
        with self.sessions() as db:
            service = ConversationService(ConversationRepository(db))
            self.assertFalse(service.get_conversation(cid, 'owner').schedule_deletable)
            with self.assertRaises(HTTPException):
                plans.protect_schedule(db, conversation_id=cid)
            ChatRunService(db).cancel(result['run_id'], 'owner')
            self.assertTrue(service.get_conversation(cid, 'owner').schedule_deletable)
            self.assertTrue(service.delete_conversation(cid, 'owner'))

    def test_due_does_not_overlap_or_reopen_scope(self):
        plan = self.confirm(project_id='p', file_ids=['selected'], schedule='daily', at='09:00')
        manual = self.manual().json()
        with self.sessions.begin() as db:
            task = db.get(PersonalTask, plan['id'])
            task.next_run_at = STAMP - timedelta(days=1)
        self.assertEqual(self.tick(), 0)
        with self.sessions() as db:
            ChatRunService(db).cancel(manual['run_id'], 'owner')
        with self.sessions.begin() as db:
            db.get(ProjectFile, 'selected').user_id = 'other'
        self.assertEqual(self.tick(), 0)
        info = self.client.get(self.path).json()
        self.assertEqual(info['status'], 'paused')
        self.assertTrue(info['progress'])
        self.assertEqual(self.client.post(self.path + '/resume').status_code, 409)

    def test_workspace_never_claims_legacy(self):
        from backend.tests.test_workspace_handoff import legacy
        with self.sessions.begin() as db:
            legacy(db, schedule='once', once_at=STAMP, next_run_at=STAMP)
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.client.get(BASE + '/local').status_code, 404)
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(PersonalRun)))
            self.assertIsNone(db.scalar(select(ChatRun)))

    def test_once_pause_resume_and_closed_legacy(self):
        task = self.confirm(schedule='once', once_at=(STAMP - timedelta(days=3)).isoformat())
        self.assertEqual(self.client.post(self.path + '/pause').status_code, 200)
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.client.post(self.path + '/resume').status_code, 200)
        with self.sessions.begin() as db:
            self.assertIsNone(db.scalar(select(PersonalRun)))
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.tick(), 0)
        with self.sessions() as db:
            self.assertIsNone(db.get(PersonalTask, task['id']).next_run_at)
            run = db.scalars(select(ChatRun)).one()
            self.assertEqual(utc(run.scheduled_at), STAMP - timedelta(days=3))
            self.assertEqual((run.execution_mode, run.source), ('background', 'schedule'))
            self.assertEqual(db.scalars(select(Message.origin)).all(), ['schedule', 'schedule'])

    def test_current_selected_files_only_and_revocation(self):
        plan = self.confirm(project_id='p', source_conversation_id='source', file_ids=['selected'])
        self.assertNotEqual(plan['conversation_id'], 'source')
        result = self.manual().json()

        def prepare():
            with self.sessions() as db:
                service = ChatExecutionService(db=db, current_user=db.get(User, 'owner'), manage_prepare_failure=False)
                run = db.get(ChatRun, result['run_id'])
                self.assertNotIn('body-selected', run.request_json)
                turn = ExistingTurnExecutionInput(conversation=db.get(Conversation, run.conversation_id),
                    user_message=db.get(Message, run.user_message_id), assistant_message=db.get(Message, run.assistant_message_id),
                    schedule_id=run.schedule_id, model_name=None, history_rows=['hidden-history'], system_prompt='hidden-system',
                    thinking_enabled=False, thinking_budget=None, web_search_enabled=True)
                return asyncio.run(service.prepare_existing_turn_execution(turn))

        context = prepare()
        self.assertIn('body-selected', str(context.history_messages))
        for action in ('pause', 'cancel'):
            self.assertEqual(self.client.post(self.path + '/' + action).status_code, 200)
            self.assertEqual(self.manual('new').status_code, 409)
            self.assertIn('body-selected', str(prepare().history_messages))
        for value in ('body-unselected', 'hidden-history', 'hidden-system'):
            self.assertNotIn(value, str(context.history_messages))
        asyncio.run(context.verify_tool_evidence())
        with self.sessions.begin() as db:
            db.add(WorkspaceToolSetting(id='setting', project_id='p', tool_key='workspace.files.read', is_enabled=False))
        with self.assertRaises(HTTPException):
            asyncio.run(context.verify_tool_evidence())
        with self.assertRaises(HTTPException):
            prepare()
        with self.sessions.begin() as db:
            db.get(WorkspaceToolSetting, 'setting').is_enabled = True
            db.get(Conversation, 'source').project_id = None
        with self.assertRaises(HTTPException):
            prepare()


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), '需要隔离 PostgreSQL')
class PostgresScheduleTests(Fixture):
    def database(self):
        url = make_url(os.environ['TEST_POSTGRES_URL'])
        name = 'aiws_schedules_' + uuid4().hex[:12]
        admin = create_engine(url.set(database='postgres'), isolation_level='AUTOCOMMIT')
        self.addCleanup(admin.dispose)

        def ddl(query):
            with admin.connect() as conn:
                conn.execute(text(query))

        ddl(f'CREATE DATABASE "{name}"')
        self.addCleanup(ddl, f'DROP DATABASE "{name}" WITH (FORCE)')
        engine = create_engine(url.set(database=name))
        upgrade_database(engine)
        return engine

    def test_upgrade_preserves_old_tasks_and_downgrade_guard(self):
        from alembic import command
        from app.core.migrations import migration_config, require_current_schema
        engine = self.sessions.kw['bind']

        def downgrade():
            with engine.begin() as conn:
                cfg = migration_config()
                cfg.attributes['connection'] = conn
                command.downgrade(cfg, '20261224_02')

        from backend.tests.test_workspace_handoff import legacy
        with self.sessions.begin() as db:
            key = legacy(db).id
        downgrade()
        upgrade_database(engine)
        with self.sessions() as db:
            self.assertEqual(db.get(PersonalTask, key).scheduler, 'legacy')
        self.confirm()
        with self.assertRaisesRegex(RuntimeError, '禁止'):
            downgrade()
        require_current_schema(engine)

    def test_manual_concurrency_and_offline_generation(self):
        self.confirm(project_id='p', file_ids=['selected'])
        ready = Barrier(2)

        def send(_):
            ready.wait(timeout=10)
            return self.manual().json()

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(send, range(2))
        self.assertEqual(first, second)
        observed = []

        class OfflineProvider:
            async def stream_chat_events(self, **options):
                observed.append(options['messages'])
                yield ChatStreamEvent('answer_delta', '计划答复')
                yield ChatStreamEvent('provider_finish', data={'finish_reason': 'stop'})

        def run():
            worker = ChatRunWorker(session_factory=self.sessions, provider_factory=OfflineProvider)
            self.assertTrue(asyncio.run(worker.run_once('background')))

        with patch.dict(os.environ, AIWS_OPENCLAW_TOKEN='', AIWS_STUDIO_BRIDGE_TOKEN=''):
            run()
        with self.sessions.begin() as db:
            task = db.get(ChatRun, first['run_id'])
            self.assertEqual((task.status, task.content), ('succeeded', '计划答复'), task.error_code)
            self.assertIsNone(db.scalar(select(ChatRunMemoryTrigger)))
            self.assertIn('body-selected', str(observed))
            self.assertNotIn('body-unselected', str(observed))
        self.assertEqual(self.manual().json(), first)
        latest = self.manual('new').json()
        with self.sessions.begin() as db:
            db.delete(db.get(ProjectFile, 'selected'))
        run()
        with self.sessions() as db:
            task = db.get(ChatRun, latest['run_id'])
            self.assertEqual((task.status, task.error_code), ('failed', 'schedule_scope_changed'))
            self.assertEqual(len(observed), 1)

    @patch.dict(os.environ, AIWS_SCHEDULE_GRACE_MINUTES='15')
    def test_expired_once_requires_explicit_manual_run_even_after_restart(self):
        due = STAMP - timedelta(minutes=15, microseconds=1)
        task = self.confirm(schedule='once', once_at=due.isoformat())
        self.assertEqual(self.tick(), 0)
        info = self.client.get(self.path).json()
        self.assertEqual(info['status'], 'paused')
        self.assertIsNone(info['next_run_at'])
        self.assertIn('立即试跑', info['progress'])
        self.assertEqual(self.manual().status_code, 409)
        with patch.dict(os.environ, AIWS_SCHEDULE_GRACE_MINUTES=''):
            self.assertEqual(self.client.post(self.path + '/resume').status_code, 200)
            self.assertEqual(self.tick(), 0)
        first = self.manual().json()
        self.assertEqual(self.manual().json(), first)
        with self.sessions() as db:
            run = db.scalars(select(ChatRun)).one()
            self.assertEqual((run.schedule_id, run.scheduled_at), (task['id'], None))

    @patch.dict(os.environ, AIWS_SCHEDULE_GRACE_MINUTES='15')
    def test_skip_missed_but_keep_future_calendar_and_grace_boundary(self):
        plan = self.confirm(schedule='daily', at='09:00')
        later = STAMP + timedelta(days=6)
        with patch.object(plans, 'now', return_value=later):
            self.assertEqual(self.tick(), 0)
            info = self.client.get(self.path).json()
            self.assertEqual(info['status'], 'active')
            self.assertIn('跳过', info['progress'])
            upcoming = later.replace(hour=1, minute=0) + timedelta(days=1)
            self.assertEqual(datetime.fromisoformat(info['next_run_at']), upcoming)
            self.assertEqual(self.tick(), 0)
        with patch.object(plans, 'now', return_value=upcoming + timedelta(minutes=15)):
            self.assertEqual(self.tick(), 1)
            self.assertEqual(self.tick(), 0)
        with self.sessions() as db:
            run = db.scalars(select(ChatRun)).one()
            self.assertEqual(run.scheduled_at, upcoming)
            self.assertFalse(db.get(PersonalTask, plan['id']).progress)
            ChatRunService(db).cancel(run.id, 'owner')
        self.assertEqual(self.client.post(self.path + '/pause').status_code, 200)
        with patch.object(plans, 'now', return_value=upcoming + timedelta(days=2, minutes=1)):
            self.assertEqual(self.client.post(self.path + '/resume').status_code, 200)
            self.assertEqual(self.tick(), 0)
            with self.sessions() as db:
                self.assertEqual(db.get(PersonalTask, plan['id']).next_run_at, upcoming + timedelta(days=3))

    def test_double_claim_missed_and_rollback(self):
        plan = self.confirm(schedule='daily', at='09:00')
        old = STAMP - timedelta(days=5)
        with self.sessions.begin() as db:
            db.get(PersonalTask, plan['id']).next_run_at = old
        enqueue = plans._enqueue

        def crash(*args, **kwargs):
            enqueue(*args, **kwargs)
            raise RuntimeError('模拟保存运行后退出')

        with patch.object(plans, '_enqueue', crash), self.assertLogs(plans.logger, 'ERROR'), self.assertRaises(RuntimeError):
            self.tick()
        with self.sessions() as db:
            self.assertEqual(db.get(PersonalTask, plan['id']).next_run_at, old)
            for model in [Message, ChatRun, ChatRunEvent]:
                self.assertIsNone(db.scalar(select(model)))
        barrier = Barrier(2)

        def worker(_):
            barrier.wait(timeout=10)
            return self.tick()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(worker, range(2))), [0, 1])
        with self.sessions() as db:
            run = db.scalars(select(ChatRun)).one()
            self.assertEqual(run.scheduled_at, STAMP.replace(hour=1, minute=0))
            self.assertEqual(db.get(PersonalTask, plan['id']).next_run_at, run.scheduled_at + timedelta(days=1))
            self.assertEqual(len(db.scalars(select(Message)).all()), 2)
