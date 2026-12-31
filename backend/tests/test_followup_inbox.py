"""待看建议的可见范围、历史翻页与免模型检查。"""

from datetime import timedelta
import json
import os
import unittest
from unittest.mock import patch

from sqlalchemy import event

from app.models.agent_runtime import FileRevision
from app.models.chat_run import ChatRun
from app.models.personal import FollowupCheck, FollowupState
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.services.chat_run_service import ChatRunService
from app.services.context_governance_service import ContextBudgetExceeded, ContextGovernanceService
from app.services.followup_service import UNCHANGED_REASON
from app.services.personal_tasks import now
from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup import FOLLOWUP
from backend.tests.test_followup_feedback import FeedbackFixture


class InboxFixture(FeedbackFixture):
    def page(self, **params):
        return self.client.get("/workspace/followups", params={"project_id": "p", **params})

    def pending(self):
        response = self.page()
        self.assertEqual(response.status_code, 200, response.text)
        return {item["run_id"] for item in response.json()["items"]}


class InboxTests(InboxFixture):
    database = schedules.ScheduleTests.database

    def test_project_owner_disabled_and_source_permissions(self):
        rid = self.issue()
        self.assertEqual(self.pending(), {rid})
        self.assertEqual(self.page(project_id="not-my-project").json()["items"], [])
        self.assertEqual(self.client.get("/workspace/followups").status_code, 422)
        self.assertEqual(self.page(cursor="bad").status_code, 422)
        self.uid = "other"
        self.assertEqual(self.page().status_code, 404)
        self.uid = "owner"
        with patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP="0"):
            self.assertFalse(self.pending())
        with self.sessions.begin() as db:
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        self.assertFalse(self.pending())
        with self.sessions.begin() as db:
            db.get(ProjectFile, "selected").user_id = "other"
            for item in db.query(WorkspaceToolSetting).all():
                db.delete(item)
        self.assertFalse(self.pending())

    def test_sidebar_scans_hidden_and_snoozed_history_in_batches(self):
        first, second = self.issue(), self.issue("2.1")
        hidden = self.issue("2.2")
        with self.sessions.begin() as db:
            check = db.get(FollowupCheck, hidden)
            check.sources = [dict(check.sources[0], revision_id="missing")]
        until = now() + timedelta(days=1)
        for i in range(6):
            rid = self.issue(f"3.{i}")
            self.assertTrue(self.send(rid, "snooze", i + 1, until=until.isoformat()).is_success)
        engine = self.sessions.kw["bind"]
        scans = []

        def count(_conn, _cursor, sql, *_):
            if "JOIN followup_checks" in sql:
                scans.append(sql)

        event.listen(engine, "before_cursor_execute", count)
        try:
            page = self.page(limit=1).json()
        finally:
            event.remove(engine, "before_cursor_execute", count)
        self.assertEqual([row["run_id"] for row in page["items"]], [second])
        self.assertEqual(len(scans), 2)
        tail = self.page(limit=1, cursor=page["next_cursor"]).json()
        self.assertEqual([row["run_id"] for row in tail["items"]], [first])
        self.assertIsNone(tail["next_cursor"])

    def test_feedback_removes_only_outdated_cards(self):
        first, second = self.issue(), self.issue("2.1")
        self.assertEqual(self.pending(), {first, second})
        self.assertTrue(self.send(first, "useful").is_success)
        self.assertEqual(self.pending(), {first, second})
        self.assertTrue(self.send(first, "handled", 2).is_success)
        self.assertEqual(self.pending(), {second})
        self.assertTrue(self.send(second, "revise", 3, criteria="只看稳定版").is_success)
        self.assertFalse(self.pending())
        third = self.issue("2.2")
        until = now() + timedelta(hours=1)
        self.assertTrue(self.send(third, "snooze", 4, until=until.isoformat()).is_success)
        self.assertFalse(self.pending())
        with patch("app.services.followup_service.now", return_value=until + timedelta(days=1)):
            self.assertFalse(self.pending())
            refreshed = self.issue("2.2")
            self.assertEqual(self.pending(), {refreshed})
        for action in ("pause", "resume", "cancel"):
            self.assertEqual(self.client.post(self.path + "/" + action).status_code, 200)
            self.assertFalse(self.pending())

    def test_snooze_applies_to_one_card_and_each_deadline_needs_a_fresh_check(self):
        a, b = self.issue("2.0"), self.issue("2.1")
        early = now() + timedelta(hours=1)
        late = early + timedelta(hours=2)
        self.assertTrue(self.send(a, "snooze", until=late.isoformat()).is_success)
        self.assertEqual(self.pending(), {b})
        self.assertTrue(self.send(b, "useful", 2).is_success)
        c = self.issue("2.2")
        self.assertEqual(self.pending(), {b, c})
        self.assertTrue(self.send(b, "snooze", 3, until=early.isoformat()).is_success)
        self.assertEqual(self.pending(), {c})
        self.issue("2.1")
        with patch("app.services.followup_service.now", return_value=early):
            self.assertEqual(self.pending(), {c})
            fresh_b = self.issue("2.1")
            self.assertEqual(self.pending(), {fresh_b, c})
            self.issue("2.0")
            self.assertEqual(self.pending(), {fresh_b, c})
            self.assertTrue(self.read().json()["snooze_until"])
        with patch("app.services.followup_service.now", return_value=late):
            self.assertEqual(self.pending(), {fresh_b, c})
            fresh_a = self.issue("2.0")
            self.assertEqual(self.pending(), {fresh_a, fresh_b, c})
            self.assertIsNone(self.read().json()["snooze_until"])
            calls = len(self.prompts)
            self.issue("2.0")
            self.assertEqual(len(self.prompts), calls)

    def test_oldest_deadline_wins_and_only_delivered_cards_advance(self):
        early = now() + timedelta(days=1)
        late = early + timedelta(days=1)
        cards = [self.issue(f"2.{i}") for i in range(5)]
        for i, rid in enumerate(cards):
            until = early if i == 0 else late
            self.assertTrue(self.send(rid, "snooze", i + 1, until=until.isoformat()).is_success)

        def quiet(key):
            self.assertEqual(self.manual(key).status_code, 200)
            self.execute(answer=dict(action="quiet", events=[], reason="未发现仍适用的变化"))
            return json.loads(self.prompts[-1][1]["content"])["recent"]

        with patch("app.services.followup_service.now", return_value=early):
            history = quiet("first")
            self.assertIn("版本 2.0", history[-1])
            self.assertIn("暂缓已到期", history[-1])
            self.assertEqual(len(history), 3)
            self.assertEqual(self.read().json()["snooze_until"], late.isoformat())

        fit = ContextGovernanceService.require_fit

        def limited(service, messages):
            if len(json.loads(messages[-1]["content"])["recent"]) > 1:
                raise ContextBudgetExceeded()
            return fit(service, messages)

        with patch("app.services.followup_service.now", return_value=late):
            with patch.object(ContextGovernanceService, "require_fit", limited):
                first = quiet("limited")
            self.assertEqual(len(first), 1)
            self.assertIsNotNone(self.read().json()["snooze_until"])
            remaining = quiet("remaining")
            self.assertEqual(len(remaining), 3)
            self.assertNotIn(first[0], remaining)
            details = self.read().json()
            self.assertIsNone(details["snooze_until"])
            self.assertEqual(details["version"], 6)
            self.assertNotIn("reviewed_by", str(details))
            self.assertNotIn("reviewed_by", str(self.prompts))
            self.assertFalse(self.pending())
            calls = len(self.prompts)
            quiet("unchanged")
            self.assertEqual(len(self.prompts), calls)
            with self.sessions() as db:
                for rid in cards:
                    check = db.get(FollowupCheck, rid)
                    self.assertFalse(check.handled)
                    self.assertTrue(check.feedback[-1]["reviewed_by"])

    def test_revision_preserves_future_deadlines_without_injecting_old_decisions(self):
        first, second = self.issue("2.0"), self.issue("2.1")
        early = now() + timedelta(days=1)
        late = early + timedelta(days=1)
        self.assertTrue(self.send(first, "snooze", until=early.isoformat()).is_success)
        self.assertTrue(self.send(second, "snooze", 2, until=late.isoformat()).is_success)
        self.assertTrue(self.send(second, "revise", 3, criteria="有中文表格功能就提醒").is_success)
        with patch("app.services.followup_service.now", return_value=early):
            self.issue("2.1")
            self.assertFalse(self.pending())
            self.assertEqual(json.loads(self.prompts[-1][1]["content"])["recent"], [])
            self.assertEqual(self.read().json()["snooze_until"], late.isoformat())
        with patch("app.services.followup_service.now", return_value=late):
            fresh = self.issue("2.1")
            self.assertEqual(self.pending(), {fresh})
            self.assertIsNone(self.read().json()["snooze_until"])
        with self.sessions() as db:
            for rid in (first, second):
                self.assertNotIn("reviewed_by", db.get(FollowupCheck, rid).feedback[0])

    def test_inaccessible_snooze_is_never_disclosed_or_repeated(self):
        rid = self.issue("2.0")
        until = now() + timedelta(days=1)
        self.assertTrue(self.send(rid, "snooze", until=until.isoformat()).is_success)
        self.issue("2.1")
        with self.sessions.begin() as db:
            revision = db.get(FollowupCheck, rid).sources[0]["revision_id"]
            db.delete(db.get(FileRevision, revision))
        with patch("app.services.followup_service.now", return_value=until):
            self.issue("2.1")
            self.assertNotIn("版本 2.0", str(json.loads(self.prompts[-1][1]["content"])["recent"]))
            self.assertIsNone(self.read().json()["snooze_until"])
            with self.sessions() as db:
                self.assertNotIn("reviewed_by", db.get(FollowupCheck, rid).feedback[-1])
            calls = len(self.prompts)
            self.issue("2.1")
            self.assertEqual(len(self.prompts), calls)

    def test_incomplete_does_not_consume_due_snooze(self):
        rid = self.issue()
        until = now() + timedelta(days=1)
        self.assertTrue(self.send(rid, "snooze", until=until.isoformat()).is_success)
        with patch("app.services.followup_service.now", return_value=until):
            self.assertTrue(self.manual("invalid").is_success)
            self.execute(answer={"action": "unknown"})
            self.assertIsNotNone(self.read().json()["snooze_until"])
            with self.sessions() as db:
                self.assertNotIn("reviewed_by", db.get(FollowupCheck, rid).feedback[-1])
            fresh = self.issue()
            self.assertEqual(self.pending(), {fresh})
            self.assertIsNone(self.read().json()["snooze_until"])

    def test_snoozed_multi_fact_card_filters_only_matching_facts_from_mixed_result(self):
        from backend.tests.test_followup_postgres import notify

        def check(facts):
            text = "，".join(facts)
            with self.sessions.begin() as db:
                db.get(ProjectFile, "selected").parsed_text = text
            rid = self.manual(text).json()["run_id"]
            answer = notify(text)
            answer["events"] = [dict(answer["events"][0], fact=fact) for fact in facts]
            self.execute(answer=answer)
            return rid

        old = check(["新增中文表格", "可读取图片"])
        until = now() + timedelta(days=1)
        self.assertTrue(self.send(old, "snooze", until=until.isoformat()).is_success)
        new = check(["新增中文表格", "可读取图片", "支持离线运行"])
        self.assertEqual(self.pending(), {new})
        latest = self.read().json()["checks"][0]
        self.assertEqual([event["fact"] for event in latest["events"]], ["支持离线运行"])
        self.assertNotIn("内部候选", latest["reason"])
        self.assertTrue(self.send(new, "handled", 2).is_success)
        with patch("app.services.followup_service.now", return_value=until):
            check(["支持离线运行", "新增中文表格", "可读取图片"])
            latest = self.read().json()["checks"][0]
            self.assertEqual([event["fact"] for event in latest["events"]], ["新增中文表格", "可读取图片"])

    def test_prepared_and_invalid_results_are_never_pending(self):
        self.issue(action="prepare")
        self.assertFalse(self.pending())
        repeat = self.issue()
        self.assertEqual(len(self.prompts), 2)
        with self.sessions.begin() as db:
            db.get(ChatRun, repeat).status = "failed"
        self.assertFalse(self.pending())


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL")
class InboxPostgresTests(InboxFixture):
    database = schedules.PostgresScheduleTests.database

    def test_paging_skips_revoked_checks_even_when_first_batch_is_hidden(self):
        first, second = self.issue(), self.issue("2.1")
        self.confirm(**{**FOLLOWUP, "file_ids": ["unselected"]}, idempotency_key="other")
        for i in range(3):
            with self.sessions.begin() as db:
                db.get(ProjectFile, "unselected").parsed_text = f"解析器 3.{i} 新增中文表格。"
            self.issue(f"3.{i}")
        with self.sessions.begin() as db:
            db.get(ProjectFile, "unselected").user_id = "other"
        start = self.page(limit=1).json()
        self.assertEqual([r["run_id"] for r in start["items"]], [second])
        self.assertNotIn("events", start["items"][0])
        self.assertTrue(start["next_cursor"])
        tail = self.page(limit=1, cursor=start["next_cursor"]).json()
        self.assertEqual([r["run_id"] for r in tail["items"]], [first])
        self.assertIsNone(tail["next_cursor"])

    def test_missing_then_restored_or_failed_check_forces_fresh_lookup(self):
        first = self.issue()
        with self.sessions.begin() as db:
            db.get(ProjectFile, "selected").parsed_text = ""
        missing = self.manual("missing").json()["run_id"]
        self.execute()
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, missing).outcome, "incomplete")
            self.assertEqual(db.get(FollowupState, self.key).last_success_run_id, first)
        restored = self.issue()
        self.assertEqual(len(self.prompts), 2)
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, restored).sources, db.get(FollowupCheck, first).sources)
        cancelled = self.manual("cancelled").json()["run_id"]
        with self.sessions() as db:
            ChatRunService(db).cancel(cancelled, "owner")
        self.issue()
        self.assertEqual(len(self.prompts), 3)
        self.issue()
        self.assertEqual(len(self.prompts), 3)
        self.assertTrue(self.send(first, "revise", criteria="只看正式版").is_success)
        self.issue()
        self.assertEqual(len(self.prompts), 4)

    def test_body_changes_between_unchanged_check_and_settlement(self):
        first = self.issue()
        original = ChatRunService.start_generation

        def change_file(service, *args, **kwargs):
            started = original(service, *args, **kwargs)
            with self.sessions.begin() as db:
                db.get(ProjectFile, "selected").parsed_text += "内容已更新"
            return started

        with patch.object(ChatRunService, "start_generation", change_file):
            repeat = self.issue()
        with self.sessions() as db:
            check = db.get(FollowupCheck, repeat)
            self.assertEqual(check.outcome, "incomplete")
            self.assertNotEqual(check.reason, UNCHANGED_REASON)
            self.assertEqual(db.get(FollowupState, self.key).last_success_run_id, first)
            self.assertEqual(db.get(ChatRun, repeat).model_attempts, 0)
