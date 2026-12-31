"""离线跑实际 API、计划调度和 Worker，仅用脚本输出替换模型。"""

from datetime import UTC, datetime, timedelta
import json
import os
from unittest.mock import patch
from uuid import uuid4

from app.models.chat_run import ChatRun
from app.models.personal import FollowupCheck, FollowupState, PersonalTask
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.services import followup_service
from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup import FOLLOWUP
from backend.tests import test_followup_postgres as workers


SPEC = dict(criteria="截止日前三天提醒", calendar_review=True)
PLAN = {**FOLLOWUP, "followup_spec": SPEC}
QUIET = dict(action="quiet", events=[], reason="尚未进入提醒日期")
TEXT = "报名截止日为 2027-01-10。"


class CalendarTests(schedules.Fixture):
    database = schedules.ScheduleTests.database
    worker = workers.FollowupWorkerTests.worker
    execute = workers.FollowupWorkerTests.execute

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP="1"))
        self.clock = self.enterContext(patch.object(followup_service, "now",
            return_value=datetime(2027, 1, 6, 15, 59, tzinfo=UTC)))
        self.prompts = []
        with self.sessions.begin() as db:
            db.get(ProjectFile, "selected").parsed_text = TEXT

    def check_once(self, answer=QUIET, **options):
        rid = self.manual(str(uuid4())).json()["run_id"]
        self.execute(answer=answer, **options)
        with self.sessions() as db:
            return db.get(FollowupCheck, rid).outcome

    def payload(self):
        return json.loads(self.prompts[-1][1]["content"])

    def test_actual_local_day_overrides_queue_date_and_keeps_deduplication(self):
        plan = self.confirm(**PLAN, schedule="daily", at="09:00")
        self.assertTrue(plan["followup_spec"]["calendar_review"])
        self.assertEqual(self.check_once(), "quiet")
        self.assertEqual(self.payload()["calendar"], dict(timezone="Asia/Shanghai", local_date="2027-01-06",
                                                         checked_at="2027-01-06T23:59:00+08:00"))
        self.assertEqual(self.check_once(), "quiet")
        self.assertEqual(len(self.prompts), 1)
        # 排队发生在当地 6 日，实际检查是 7 日。
        with patch.object(schedules.plans, "now", return_value=self.clock.return_value):
            self.assertEqual(self.tick(), 1)
        self.clock.return_value += timedelta(minutes=1)
        answer = workers.notify(TEXT)
        answer["events"][0].update(subject="报名", fact=TEXT, condition="截止前三天")
        self.execute(answer=answer)
        self.assertEqual(self.payload()["calendar"]["local_date"], "2027-01-07")
        with self.sessions() as db:
            state = db.get(FollowupState, plan["id"])
            self.assertEqual(db.get(FollowupCheck, state.last_success_run_id).outcome, "notify")
            self.assertEqual(db.get(ChatRun, state.last_success_run_id).scheduled_at.day, 6)
            self.assertEqual(db.get(PersonalTask, plan["id"]).next_run_at.day, 7)
        self.assertEqual(self.check_once(answer), "quiet")
        self.assertEqual(self.check_once(answer), "quiet")
        self.assertEqual(len(self.prompts), 2)
        self.clock.return_value += timedelta(days=1)
        self.assertEqual(self.check_once(answer), "quiet")
        self.assertEqual(len(self.prompts), 3)

    def test_dst_repeated_hour_and_utc_midnight_do_not_change_local_day(self):
        self.confirm(**PLAN, timezone="America/New_York")
        self.clock.return_value = datetime(2027, 11, 7, 5, 30, tzinfo=UTC)
        self.check_once()
        self.assertTrue(self.payload()["calendar"]["checked_at"].endswith("01:30:00-04:00"))
        self.clock.return_value += timedelta(hours=1)
        self.check_once()
        self.clock.return_value = datetime(2027, 11, 8, 4, 59, tzinfo=UTC)
        self.check_once()
        self.assertEqual(len(self.prompts), 1)
        self.clock.return_value += timedelta(minutes=1)
        self.check_once()
        self.assertEqual(self.payload()["calendar"]["checked_at"], "2027-11-08T00:00:00-05:00")

    def test_crossing_midnight_invalidates_result_and_failed_check_can_retry(self):
        plan = self.confirm(**PLAN)

        async def midnight():
            self.clock.return_value += timedelta(minutes=2)

        self.assertEqual(self.check_once(observe=midnight), "superseded")
        self.assertEqual(self.check_once(workers.notify("服务器时间不属于证据")), "incomplete")
        with self.sessions() as db:
            self.assertIsNone(db.get(FollowupState, plan["id"]).last_success_run_id)
        self.assertEqual(self.check_once(), "quiet")
        self.assertEqual(len(self.prompts), 4)
        with self.sessions.begin() as db:
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        self.assertEqual(self.manual("revoked").status_code, 409)
        self.assertEqual(len(self.prompts), 4)

    def test_legacy_replay_and_strict_opt_in(self):
        plan = self.confirm(**FOLLOWUP)
        self.assertNotIn("calendar_review", plan["followup_spec"])
        data = dict(idempotency_key="test", title="报告", goal="完成说明", schedule="manual", **FOLLOWUP)
        for flag, expected in [(False, 200), (True, 409), (1, 422), ("true", 422)]:
            data["followup_spec"] = dict(FOLLOWUP["followup_spec"], calendar_review=flag)
            self.assertEqual(self.client.post(schedules.BASE, json=data).status_code, expected)
        self.check_once()
        self.assertNotIn("calendar", self.payload())
        self.clock.return_value += timedelta(days=1)
        self.check_once()
        self.assertEqual(len(self.prompts), 1)
