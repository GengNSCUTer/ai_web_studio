"""持续跟进只在绑定本人的工作区显式启用。"""

import os
import unittest
from unittest.mock import patch

from sqlalchemy import func, select

from app.models.chat_run import ChatRun
from app.models.message import Message
from app.models.personal import FollowupCheck, FollowupState, PersonalTask
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user import User
from app.schemas.message import ChatStreamRequest
from app.services.chat_run_service import ChatRunService
from backend.tests import test_workspace_schedules as schedules


SPEC = dict(criteria='出现离线识别中文表格的证据', prior_decision='旧版本离线失败')
FOLLOWUP = dict(project_id='p', file_ids=['selected'], delivery='followup', followup_spec=SPEC)


class FollowupTests(schedules.Fixture):
    database = schedules.ScheduleTests.database

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='1'))

    def request_draft(self, **overrides):
        data = dict(idempotency_key='test', title='报告', goal='完成说明', schedule='manual', **FOLLOWUP)
        return self.client.post(schedules.BASE, json={**data, **overrides})

    def test_switch_blocks_creation_confirmation_resume_and_new_execution(self):
        with patch.dict(os.environ):
            os.environ.pop('AIWS_PERSONAL_FOLLOWUP')
            self.assertEqual(self.request_draft().status_code, 409)
        draft = self.create(**FOLLOWUP)
        with patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='0'):
            self.assertEqual(self.client.post(self.path + '/confirm').status_code, 409)
        self.assertEqual(self.client.post(self.path + '/confirm').status_code, 200)
        with patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='0'):
            self.assertEqual(self.manual().status_code, 409)
            self.assertEqual(self.client.post(self.path + '/pause').status_code, 200)
            self.assertEqual(self.client.post(self.path + '/resume').status_code, 409)
            self.assertEqual(self.client.post(self.path + '/cancel').status_code, 200)
            self.assertEqual(self.client.get(self.path).json()['id'], draft['id'])
        with self.sessions() as db:
            self.assertFalse(db.scalar(select(ChatRun.id)))
            self.assertFalse(db.scalar(select(FollowupCheck.run_id)))

    def test_only_explicit_local_workspace_conditions(self):
        for extra in [
            dict(project_id=None), dict(file_ids=[]), dict(followup_spec=None),
            dict(followup_spec={'criteria': '   '}), dict(followup_spec={'criteria': '条' * 1001}),
            dict(followup_spec={**SPEC, 'prior_decision': '旧' * 1001}),
            dict(followup_spec={**SPEC, 'tools': ['write']}), dict(delivery='conversation'),
            dict(schedule='once', once_at=schedules.STAMP.isoformat()), dict(network=True),
            dict(report_file_id='unselected'), dict(urls=['https://example.org/test']),
        ]:
            with self.subTest(extra=extra):
                self.assertEqual(self.request_draft(**extra).status_code, 422)
        row = self.request_draft(followup_spec={'criteria': '  新版  '}).json()
        self.assertEqual(row['followup_spec'], {'criteria': '新版', 'prior_decision': ''})

    def test_replay_uses_original_spec_after_rule_change(self):
        plan = self.confirm(**FOLLOWUP)
        with self.sessions.begin() as db:
            state = db.get(FollowupState, plan['id'])
            self.assertEqual((state.criteria, state.prior_decision, state.version),
                             (SPEC['criteria'], SPEC['prior_decision'], 1))
            state.criteria = '只看稳定版'
            state.version += 1
        self.assertEqual(self.request_draft().json(), plan)
        self.assertEqual(self.request_draft(followup_spec={'criteria': '只看稳定版'}).status_code, 409)
        self.assertEqual(self.request_draft(goal='另一个目标').status_code, 409)
        self.assertEqual(self.request_draft(file_ids=['unselected']).status_code, 409)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(PersonalTask)), 1)
            self.assertEqual(db.get(FollowupState, plan['id']).criteria, '只看稳定版')

    def test_manual_retries_pin_one_version_and_reject_parallel(self):
        plan = self.confirm(**FOLLOWUP)
        parallel = dict(idempotency_key='manual', parallel_analysis=True)
        with patch.dict(os.environ, AIWS_PARALLEL_ANALYSIS='1'):
            self.assertEqual(self.client.post(self.path + '/run', json=parallel).status_code, 422)
        first = self.manual()
        self.assertEqual(first.status_code, 200, first.text)
        run_id = first.json()['run_id']
        self.assertEqual(self.manual().json(), first.json())
        self.assertEqual(self.client.post(self.path + '/run', json=parallel).status_code, 409)
        self.assertEqual(self.manual('second').status_code, 409)
        for version, action in enumerate(('pause', 'resume', 'cancel'), 2):
            with self.sessions.begin() as db:
                db.get(FollowupState, plan['id']).pending_question = '要复查旧结论吗'
            self.assertEqual(self.client.post(self.path + '/' + action).status_code, 200)
            with self.sessions() as db:
                state = db.get(FollowupState, plan['id'])
                self.assertEqual((state.version, state.review_from_version, state.pending_question),
                                 (version, version, ''))
        self.assertEqual(self.client.post(self.path + '/resume').status_code, 409)
        self.assertEqual(self.manual().json(), first.json())
        details = self.client.get(self.path).json()
        self.assertEqual(details['followup_spec'], SPEC)
        self.assertEqual(len(details['recent_runs']), 1)
        self.assertEqual(details['recent_runs'][0]['version'], 1)
        with self.sessions() as db:
            check = db.get(FollowupCheck, run_id)
            self.assertEqual((check.task_id, check.version, check.outcome), (plan['id'], 1, None))
            self.assertEqual((check.events, check.feedback, check.sources, check.handled), ([], [], [], False))
            self.assertEqual(db.scalar(select(func.count()).select_from(Message)), 2)

    def test_no_cross_account_or_cross_project_access(self):
        with self.sessions.begin() as db:
            db.add_all([Project(id='second', user_id='owner', name='项目二'),
                        Project(id='foreign', user_id='other', name='他人项目')])
        for project in ('second', 'foreign'):
            self.assertEqual(self.request_draft(project_id=project).status_code, 409)
        self.confirm(**FOLLOWUP)
        self.assertFalse(self.client.get(schedules.BASE + '?project_id=second').json()['items'])
        self.uid = 'other'
        self.assertEqual(self.request_draft().status_code, 404)
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.assertEqual(self.manual().status_code, 404)
        self.uid = 'owner'
        with self.sessions.begin() as db:
            db.get(ProjectFile, 'selected').project_id = 'second'
        self.assertEqual(self.manual().status_code, 409)

    def test_missing_state_rolls_back_run_and_messages(self):
        plan = self.confirm(**FOLLOWUP)
        with self.sessions.begin() as db:
            db.delete(db.get(FollowupState, plan['id']))
        self.assertEqual(self.manual().status_code, 409)
        with self.sessions() as db:
            self.assertFalse(db.scalar(select(Message.id)))
            self.assertFalse(db.scalar(select(ChatRun.id)))

    def test_ordinary_schedule_and_chat_create_no_followup_rows(self):
        with patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='0'):
            plan = self.confirm(project_id='p')
            self.assertNotIn('followup_spec', plan)
            self.assertEqual(self.manual().status_code, 200)
            with self.sessions() as db:
                chat = ChatRunService(db).create(user=db.get(User, 'owner'), request_id='normal',
                    payload=ChatStreamRequest(conversation_id='source', content='普通对话'))
                self.assertEqual(chat.source, 'chat')
                self.assertIsNone(db.get(PersonalTask, plan['id']).followup_spec)
                self.assertFalse(db.scalar(select(FollowupState.task_id)))
                self.assertFalse(db.scalar(select(FollowupCheck.run_id)))


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), '需要隔离 PostgreSQL')
class FollowupForeignKeyTests(schedules.Fixture):
    database = schedules.PostgresScheduleTests.database

    def test_run_and_task_deletion_only_clear_dependent_records(self):
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='1'))
        plan = self.confirm(**FOLLOWUP)
        response = self.manual()
        self.assertEqual(response.status_code, 200, response.text)
        first = response.json()['run_id']
        with self.sessions.begin() as db:
            db.get(FollowupState, plan['id']).last_success_run_id = first
        with self.sessions.begin() as db:
            db.delete(db.get(ChatRun, first))
        with self.sessions() as db:
            self.assertIsNone(db.get(FollowupCheck, first))
            self.assertIsNone(db.get(FollowupState, plan['id']).last_success_run_id)
        # 独立的计划和会话，避免复用删除运行后仍保留占位消息的会话。
        other = self.confirm(**FOLLOWUP, idempotency_key='second')
        response = self.manual()
        self.assertEqual(response.status_code, 200, response.text)
        second = response.json()['run_id']
        with self.sessions.begin() as db:
            db.delete(db.get(PersonalTask, other['id']))
        with self.sessions() as db:
            self.assertIsNone(db.get(FollowupState, other['id']))
            self.assertIsNotNone(db.get(FollowupState, plan['id']))
            self.assertIsNone(db.get(FollowupCheck, second))
            self.assertIsNotNone(db.get(ChatRun, second))
