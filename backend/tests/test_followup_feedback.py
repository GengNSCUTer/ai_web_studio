"""通过实际计划、Worker、历史查询和反馈事务验证个人跟进闭环。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import event

from app.models.personal import FollowupCheck, FollowupState
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.services.personal_tasks import now
from backend.tests import test_followup_postgres as workers
from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup import FOLLOWUP


class FeedbackFixture(schedules.Fixture):
    worker = workers.FollowupWorkerTests.worker
    execute = workers.FollowupWorkerTests.execute

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP="1"))
        self.key = self.confirm(**FOLLOWUP)["id"]
        self.endpoint = self.path + "/followup"
        self.prompts = []

    def read(self, **params):
        return self.client.get(self.endpoint, params={"project_id": "p", **params})

    def send(self, rid, action, version=1, *, project_id="p", **fields):
        return self.client.post(self.endpoint + "/feedback", params={"project_id": project_id},
                                json=dict(run_id=rid, expected_version=version, action=action, **fields))

    def issue(self, version="2.0", *, observe=None, action="notify"):
        text = f"解析器 {version} 新增中文表格。"
        with self.sessions.begin() as db:
            db.get(ProjectFile, "selected").parsed_text = text
        result = self.manual(str(uuid4()))
        self.assertEqual(result.status_code, 200, result.text)
        candidate = workers.notify(text)
        candidate["action"] = action
        candidate["events"][0]["version"] = version
        self.execute(answer=candidate, observe=observe)
        return result.json()["run_id"]


class FeedbackTests(FeedbackFixture):
    database = schedules.ScheduleTests.database

    def test_useful_and_handled_are_distinct_and_scoped_to_one_card(self):
        first = self.issue()
        second = self.issue("2.1")
        response = self.send(first, "useful")
        self.assertEqual(response.status_code, 200, response.text)
        details = response.json()
        self.assertEqual(details["version"], 2)
        self.assertEqual(sum(row["pending"] for row in details["checks"]), 2)
        by_run = {row["run_id"]: row for row in details["checks"]}
        self.assertNotIn("useful", by_run[first]["actions"])
        self.assertNotIn("actor_id", by_run[first]["feedback"][0])
        self.assertNotEqual(by_run[first]["sources"][0]["revision_id"], by_run[second]["sources"][0]["revision_id"])
        self.assertNotIn("text", by_run[first]["sources"][0])
        self.assertEqual(self.send(first, "useful", 2).status_code, 409)
        self.assertEqual(self.send(first, "handled").status_code, 409)
        response = self.send(first, "handled", 2)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.read().json(), response.json())
        by_run = {row["run_id"]: row for row in response.json()["checks"]}
        self.assertTrue(by_run[second]["pending"])
        self.assertTrue(by_run[first]["handled"])
        self.assertFalse(by_run[first]["pending"])
        with self.sessions() as db:
            feedback = db.get(FollowupCheck, first).feedback
            self.assertEqual([(r["actor_id"], r["version"], r["action"]) for r in feedback],
                             [("owner", 2, "useful"), ("owner", 3, "handled")])
        repeat = self.issue()
        self.assertEqual(next(r for r in self.read().json()["checks"] if r["run_id"] == repeat)["outcome"], "quiet")

    def test_useful_and_handled_do_not_cancel_inflight_checks(self):
        previous = self.issue()
        for version, action in enumerate(("useful", "handled"), 1):
            async def update():
                reply = self.send(previous, action, version)
                self.assertEqual(reply.status_code, 200, reply.text)

            later = self.issue(f"2.{version}", observe=update)
            state = self.read().json()
            self.assertEqual(state["checks"][0]["run_id"], later)
            self.assertEqual(state["checks"][0]["outcome"], "notify")
            self.assertTrue(state["checks"][0]["pending"])
            self.assertEqual(self.send(later, "handled", version).status_code, 409)
        self.issue()
        self.assertEqual(self.read().json()["checks"][0]["outcome"], "quiet")

    def test_bad_payloads_and_inapplicable_actions(self):
        run = self.issue(action="prepare")
        for field in (dict(action="revise", criteria=" "), dict(action="revise", criteria="新" * 1001),
                      dict(action="snooze", until="2099-01-01T23:00:00"), dict(action="snooze", until=9999999999),
                      dict(action="handled", criteria="只看稳定版"),
                      dict(action="approve"), dict(action="useful", additional="外发"), dict(action="revise")):
            with self.subTest(field=field):
                self.assertEqual(self.send(run, **field).status_code, 422)
        self.assertEqual(self.send(run, "handled").status_code, 409)
        self.assertEqual(self.send(run, "useful").status_code, 409)
        self.assertEqual(self.send("unknown-run", "revise", criteria="新版").status_code, 404)
        self.assertEqual(self.read().json()["version"], 1)
        notice = self.issue("2.1")
        self.assertEqual(self.send(notice, "snooze", until="2000-01-01T00:00:00Z").status_code, 422)

    def test_revise_twice_and_next_prompt_uses_current_condition(self):
        run = self.issue()
        first = self.send(run, "revise", criteria="只看测试版")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["checks"][0]["actions"], ["revise"])
        second = self.send(run, "revise", 2, criteria="只看稳定版")
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["criteria"], "只看稳定版")
        self.assertEqual(self.read().json()["checks"][0]["pending"], False)
        self.assertEqual(self.client.get(self.path).json()["followup_spec"], FOLLOWUP["followup_spec"])
        self.issue("2.1")
        prompt = json.loads(self.prompts[-1][1]["content"])
        self.assertEqual(list(prompt)[-2:], ["sources", "criteria"])
        self.assertEqual(prompt["criteria"], "只看稳定版")
        self.assertFalse(prompt["recent"])
        self.assertNotIn("只看测试版", str(prompt))
        self.assertEqual(self.send(run, "revise", 3, criteria="再改").status_code, 409)

    def test_snooze_never_replays_old_card_without_rechecking(self):
        run = self.issue()
        until = now() + timedelta(days=1)
        reply = self.send(run, "snooze", until=until.isoformat())
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertFalse(reply.json()["checks"][0]["pending"])
        muted = self.issue()
        recent = json.loads(self.prompts[-1][1]["content"])["recent"]
        self.assertIn("仍在暂缓", recent[0])
        self.assertIn("解析器 版本 2.0 新增中文表格 适用：离线", recent[0])
        self.assertNotIn("actor_id", str(recent))
        self.assertEqual(next(r for r in self.read().json()["checks"] if r["run_id"] == muted)["outcome"], "quiet")
        with patch("app.services.followup_service.now", return_value=until + timedelta(seconds=1)):
            self.assertFalse(any(r["pending"] for r in self.read().json()["checks"]))
            refreshed = self.issue()
            details = self.read().json()
            self.assertIsNone(details["snooze_until"])
            self.assertEqual([r["run_id"] for r in details["checks"] if r["pending"]], [refreshed])
            self.assertEqual(len(self.prompts), 3)
            recent = json.loads(self.prompts[-1][1]["content"])["recent"]
            self.assertIn("暂缓已到期", recent[-1])
            self.assertIn("按本轮原文重新核验", recent[-1])

    def test_deadline_during_generation_does_not_count_as_a_fresh_check(self):
        rid = self.issue()
        start = now()
        until = start + timedelta(hours=1)
        self.assertTrue(self.send(rid, "snooze", until=until.isoformat()).is_success)
        with patch("app.services.followup_service.now", return_value=start) as clock:
            async def expire():
                clock.return_value = until

            self.issue(observe=expire)
            self.assertEqual(self.read().json()["checks"][0]["outcome"], "quiet")
            self.assertIsNotNone(self.read().json()["snooze_until"])
            self.issue()
            self.assertEqual(self.read().json()["checks"][0]["outcome"], "notify")

    def test_only_current_owner_project_plan_and_successful_run(self):
        run = self.issue()
        self.assertTrue(self.client.get(schedules.BASE).json()["followup_enabled"])
        self.assertTrue(self.client.get(self.path).json()["followup_enabled"])
        self.assertEqual(self.client.get(self.endpoint).status_code, 422)
        self.assertEqual(self.read(project_id="elsewhere").status_code, 404)
        self.assertEqual(self.send(run, "handled", project_id="elsewhere").status_code, 404)
        self.assertEqual(self.read(run_id="unknown-run").status_code, 404)
        self.uid = "other"
        self.assertEqual(self.read().status_code, 404)
        self.assertEqual(self.send(run, "handled").status_code, 404)
        self.uid = "owner"
        self.confirm(**FOLLOWUP, idempotency_key="another")
        self.endpoint = self.path + "/followup"
        self.assertEqual(self.send(run, "handled").status_code, 404)
        self.assertFalse(self.read().json()["checks"])
        self.confirm(project_id="p", idempotency_key="ordinary")
        self.endpoint = self.path + "/followup"
        self.assertEqual(self.read().status_code, 404)

    def test_stop_pause_disable_and_source_revocation(self):
        run = self.issue()
        with patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP="0"):
            result = self.read().json()
            self.assertFalse(result["enabled"])
            self.assertFalse(result["checks"][0]["actions"])
            self.assertTrue(result["checks"][0]["events"])
            self.assertEqual(self.send(run, "handled").status_code, 409)
        for action in ("pause", "resume"):
            self.assertEqual(self.client.post(self.path + "/" + action).status_code, 200)
            self.assertFalse(self.read().json()["checks"][0]["pending"])
        self.assertEqual(self.send(run, "handled", 3).status_code, 409)
        with self.sessions.begin() as db:
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        details = self.read().json()
        self.assertFalse(details["checks"][0]["events"])
        self.assertFalse(details["checks"][0]["sources"])
        self.assertNotIn("内部候选", str(details))
        self.assertEqual(self.send(run, "revise", 3, criteria="测试").status_code, 409)
        self.assertEqual(self.client.post(self.path + "/cancel").status_code, 200)
        self.assertFalse(self.read().json()["checks"][0]["actions"])

    def test_direct_lookup_and_feedback_reach_an_older_pending_card(self):
        first = self.issue("1.0")
        with self.sessions.begin() as db:
            db.get(FollowupCheck, first).created_at = now() - timedelta(days=30)
        for i in range(20):
            self.issue(f"2.{i}")
        recent = self.read().json()["checks"]
        self.assertEqual(len(recent), 20)
        self.assertNotIn(first, [row["run_id"] for row in recent])
        self.assertEqual(self.read(run_id=first).json()["checks"][-1]["run_id"], first)
        result = self.send(first, "handled").json()["checks"][-1]
        self.assertEqual(result["run_id"], first)
        self.assertTrue(result["handled"])
        self.assertFalse(result["pending"])

    def test_authorizes_history_in_a_single_query_without_body(self):
        run = self.issue()
        self.issue("2.1")
        engine = self.sessions.kw["bind"]
        revisions = []

        def inspect(_conn, _cursor, statement, *_args):
            if "file_revisions" in statement:
                revisions.append(statement)

        event.listen(engine, "before_cursor_execute", inspect)
        try:
            result = self.read(run_id=run)
        finally:
            event.remove(engine, "before_cursor_execute", inspect)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(revisions), 1)
        self.assertNotIn("parsed_text", revisions[0])


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL")
class PostgresFeedbackTests(FeedbackFixture):
    database = schedules.PostgresScheduleTests.database

    def test_concurrent_feedback_single_winner(self):
        run = self.issue()
        ready = Barrier(2)

        def update(condition):
            ready.wait(timeout=10)
            return self.send(run, "revise", criteria=condition)

        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(update, ["只看正式发布", "只看离线版本"]))
        self.assertEqual(sorted(response.status_code for response in replies), [200, 409])
        with self.sessions() as db:
            check = db.get(FollowupCheck, run)
            state = db.get(FollowupState, self.key)
            self.assertEqual(len(check.feedback), 1)
            self.assertEqual((state.version, state.review_from_version), (2, 2))
            self.assertEqual(check.feedback[0]["criteria"], state.criteria)

    def test_edit_during_model_call_invalidates_late_result(self):
        previous = self.issue()

        async def edit():
            reply = self.send(previous, "revise", criteria="只看稳定版")
            self.assertEqual(reply.status_code, 200, reply.text)

        late = self.issue("2.1", observe=edit)
        details = self.read().json()
        self.assertFalse(any(row["pending"] for row in details["checks"]))
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, late).outcome, "superseded")
            self.assertEqual(db.get(FollowupState, self.key).last_success_run_id, previous)
