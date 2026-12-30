"""按真实日历合并漏跑，在跟进停用或失去授权时保留原计划。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from threading import Barrier
import unittest
from unittest.mock import patch

from sqlalchemy import select

from app.models.chat_run import ChatRun
from app.models.personal import FollowupCheck, FollowupState, PersonalTask
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceAgentPolicy, WorkspaceToolSetting
from app.services import schedule_service as plans
from app.services.chat_run_service import ChatRunService
from app.services.personal_tasks import utc
from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup import FOLLOWUP

STAMP = schedules.STAMP
PUBLIC = dict(**FOLLOWUP, network=True, public_query='文档解析器版本公告')


class FollowupCalendar(schedules.Fixture):
    database = schedules.ScheduleTests.database

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='1'))

    def enable_public(self):
        with self.sessions.begin() as db:
            db.add(WorkspaceAgentPolicy(project_id='p', public_research_enabled=True))

    def draft(self, **overrides):
        base = dict(title='新跟进', goal='查看版本更新', schedule='manual', idempotency_key='draft')
        return self.client.post(schedules.BASE, json={**base, **PUBLIC, **overrides})

    def test_public_only_mixed_and_current_network_refusal(self):
        self.assertEqual(self.draft().status_code, 409)
        self.enable_public()
        for fields in [dict(goal='禁止联网'), dict(followup_spec={'criteria': '只用本地资料'}),
                       dict(network=False), dict(public_query=''), dict(public_query='密码')]:
            with self.subTest(fields=fields):
                self.assertEqual(self.draft(**fields).status_code, 422)
        plan = self.confirm(**PUBLIC)
        with self.sessions.begin() as db:
            db.get(FollowupState, plan['id']).criteria = '不要联网'
        self.assertEqual(self.manual().status_code, 409)
        self.assertEqual(self.client.post(self.path + '/pause').status_code, 200)
        self.assertEqual(self.client.post(self.path + '/resume').status_code, 409)
        self.confirm(**{**PUBLIC, 'file_ids': []}, idempotency_key='public')
        self.assertEqual(self.manual().status_code, 200)

    def test_each_calendar_and_explicit_resume_skip_paused_period(self):
        for key, fields, days in [('daily', {}, 1), ('weekdays', {}, 1), ('weekly', {'weekday': 0}, 7)]:
            plan = self.confirm(**FOLLOWUP, idempotency_key=key, schedule=key, at='09:00', **fields)
            self.assertEqual(self.client.post(self.path + '/pause').status_code, 200)
            future = STAMP + timedelta(days=14)
            with patch.object(plans, 'now', return_value=future):
                response = self.client.post(self.path + '/resume')
                self.assertEqual(response.status_code, 200, response.text)
            with self.sessions() as db:
                task = db.get(PersonalTask, plan['id'])
                self.assertEqual(utc(task.next_run_at), future.replace(hour=1, minute=0) + timedelta(days=days))
                self.assertEqual(db.get(FollowupState, task.id).version, 3)

    def test_switch_pauses_manual_and_future_without_blocking_old_schedule(self):
        manual = self.confirm(**FOLLOWUP)
        future = self.confirm(**FOLLOWUP, idempotency_key='future', schedule='weekly', weekday=0, at='09:00')
        regular = self.confirm(project_id='p', idempotency_key='ordinary', schedule='daily', at='09:00')
        with self.sessions.begin() as db:
            db.get(PersonalTask, regular['id']).next_run_at = STAMP - timedelta(days=1)
        with patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='0'):
            self.assertEqual(self.tick(), 1)
            self.assertEqual(self.tick(), 0)
        self.assertEqual(self.tick(), 0)
        with self.sessions() as db:
            for task in (manual, future):
                self.assertEqual(db.get(PersonalTask, task['id']).status, 'paused')
                state = db.get(FollowupState, task['id'])
                self.assertEqual((state.version, state.review_from_version), (2, 2))
            self.assertEqual(db.scalars(select(ChatRun.schedule_id)).all(), [regular['id']])
            self.assertIsNone(db.scalar(select(FollowupCheck.run_id)))
        self.path = schedules.BASE + '/' + future['id']
        self.assertEqual(self.manual().status_code, 409)
        self.assertEqual(self.client.post(self.path + '/resume').status_code, 200)

    def test_missing_state_is_quarantined_on_an_enabled_followup(self):
        self.check_quarantine('1')

    def test_missing_state_does_not_roll_back_peer_pauses(self):
        self.check_quarantine('0')

    def check_quarantine(self, enabled):
        broken = self.confirm(**FOLLOWUP, idempotency_key='broken-' + enabled)
        peer = self.confirm(**FOLLOWUP, idempotency_key='peer-' + enabled)
        ordinary = self.confirm(idempotency_key='daily-' + enabled, schedule='daily', at='09:00')
        with self.sessions.begin() as db:
            db.delete(db.get(FollowupState, broken['id']))
            db.get(PersonalTask, ordinary['id']).next_run_at = STAMP - timedelta(days=1)
        with patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP=enabled), self.assertLogs(plans.logger, 'WARNING') as log:
            self.assertEqual(self.tick(), 1)
        self.assertIn(broken['id'], str(log.output))
        self.assertEqual(self.tick(), 0)
        with self.sessions() as db:
            task = db.get(PersonalTask, broken['id'])
            self.assertEqual(task.status, 'paused')
            self.assertIn('缺失', task.progress)
            self.assertIsNone(task.next_run_at)
            self.assertEqual(db.get(PersonalTask, peer['id']).status, 'active' if enabled == '1' else 'paused')
        self.path = schedules.BASE + '/' + broken['id']
        self.assertEqual(self.client.post(self.path + '/resume').status_code, 409)
        self.assertEqual(self.client.post(self.path + '/cancel').status_code, 200)

    def test_disabled_followup_backlog_leaves_room_for_ordinary_plans(self):
        daily = dict(schedule='daily', at='09:00')
        backlog = [self.confirm(**FOLLOWUP, **daily, idempotency_key=f'older-{i}') for i in range(4)]
        ordinary = self.confirm(**daily, idempotency_key='ordinary')
        missing_delivery = self.confirm(**daily, idempotency_key='missing')
        with self.sessions.begin() as db:
            for task in backlog:
                db.get(PersonalTask, task['id']).next_run_at = STAMP - timedelta(days=3)
            db.get(PersonalTask, ordinary['id']).next_run_at = STAMP - timedelta(days=1)
            missing = db.get(PersonalTask, missing_delivery['id'])
            missing.next_run_at, missing.delivery = STAMP - timedelta(days=2), None
        with patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='0'), patch.object(plans, '_SCHEDULE_BATCH_SIZE', 2):
            self.assertEqual(self.tick(), 1)
        with self.sessions() as db:
            self.assertEqual(db.scalars(select(ChatRun.schedule_id)).all(), [ordinary['id']])
            self.assertEqual(sum(db.get(PersonalTask, t['id']).status == 'paused' for t in backlog), 2)
            # 缺少交付方式的旧记录仍须进入原有的范围校验，不能被 SQL 的空值比较遗漏。
            self.assertEqual(db.get(PersonalTask, missing_delivery['id']).status, 'paused')

    def test_public_revocation_and_local_tool_revocation_are_independent(self):
        self.enable_public()
        local = self.confirm(**FOLLOWUP)
        public = self.confirm(**{**PUBLIC, 'file_ids': []}, idempotency_key='public')
        both = self.confirm(**PUBLIC, idempotency_key='both')
        with self.sessions.begin() as db:
            db.add(WorkspaceToolSetting(project_id='p', tool_key='workspace.files.read', is_enabled=False))
        self.assertEqual(self.tick(), 0)
        with self.sessions.begin() as db:
            for item in (local, both):
                self.assertEqual(db.get(PersonalTask, item['id']).status, 'paused')
            self.assertEqual(db.get(PersonalTask, public['id']).status, 'active')
            db.get(WorkspaceAgentPolicy, 'p').public_research_enabled = False
        self.assertEqual(self.tick(), 0)
        with self.sessions() as db:
            self.assertEqual(db.get(PersonalTask, public['id']).status, 'paused')


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), '需要隔离 PostgreSQL')
class PostgresFollowupCalendar(schedules.Fixture):
    database = schedules.PostgresScheduleTests.database

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='1'))

    def test_concurrent_ticks_merge_missed_days_and_revoke_inflight(self):
        task = self.confirm(**FOLLOWUP, schedule='daily', at='09:00')
        with self.sessions.begin() as db:
            db.get(PersonalTask, task['id']).next_run_at = STAMP - timedelta(days=9)
        ready = Barrier(2)

        def tick(_):
            ready.wait(timeout=10)
            return self.tick()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(tick, range(2))), [0, 1])
        with self.sessions.begin() as db:
            run = db.scalars(select(ChatRun)).one()
            self.assertEqual(utc(run.scheduled_at), STAMP.replace(hour=1, minute=0))
            self.assertEqual(utc(db.get(PersonalTask, task['id']).next_run_at), run.scheduled_at + timedelta(days=1))
            self.assertEqual(db.get(FollowupCheck, run.id).version, 1)
            db.get(ProjectFile, 'selected').user_id = 'other'
        self.assertEqual(self.tick(), 0)
        with self.sessions() as db:
            self.assertEqual(db.get(PersonalTask, task['id']).status, 'paused')
            self.assertEqual(db.get(FollowupState, task['id']).version, 2)
            self.assertEqual(db.get(FollowupCheck, run.id).version, 1)
            ChatRunService(db).cancel(run.id, 'owner')
        self.assertEqual(self.client.post(self.path + '/resume').status_code, 409)
