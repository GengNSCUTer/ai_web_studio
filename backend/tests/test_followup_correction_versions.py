"""纠正版本与可复用范围，在实际反馈、私有方法和 Worker 边界验证。"""

import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import event

from app.models.personal import FollowupCheck
from app.services import followup_learning as learning
from app.services.chat_provider_service import ChatProviderService
from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup_learning import MethodFixture


class CorrectionVersionsTests(MethodFixture):
    database = schedules.ScheduleTests.database

    def assert_suggestion_rejected(self, sources):
        with patch.object(ChatProviderService, "complete_chat", new=AsyncMock()) as complete:
            response = self.client.post(self.endpoint + "/methods/suggest", params={"project_id": "p"},
                json=dict(expected_version=self.read().json()["version"], sources=sources))
        complete.assert_not_awaited()
        self.assertEqual(response.status_code, 404, response.text)

    def test_superseded_selection_is_not_rewritten_to_latest(self):
        sources = self.sources()
        preview = self.apply("preview", sources=sources)
        latest = self.correct("只看离线", None, run=sources[1]["run_id"])
        self.assertEqual(self.post("preview", sources=sources).status_code, 404)
        self.assertEqual(self.post("save", sources=sources, selection=preview["selection"]).status_code, 404)
        self.assert_suggestion_rejected(sources)
        self.assertEqual(self.post("preview", project="q", expected_version=latest["version"],
                                   sources=[sources[0], latest]).status_code, 404)
        rows = self.methods()["corrections"]
        self.assertCountEqual([(r["run_id"], r["version"]) for r in rows],
                              [(r["run_id"], r["version"]) for r in (sources[0], latest)])

    def test_bound_method_is_invalid_after_source_revision(self):
        release = self.enable()["release_id"]
        run = self.read().json()["checks"][0]["run_id"]
        self.correct("只看离线", None, run=run)
        self.assertEqual(self.manual("stale").status_code, 409)
        state = self.methods()
        self.assertEqual(state["method_release_id"], release)
        self.assertFalse(state["methods"][0]["available"])
        self.assertEqual(state["methods"][0]["sources"], [])
        self.apply("disable", release_id=release)
        self.assertEqual(self.post("enable", release_id=release).status_code, 409)
        self.apply("revoke", release_id=release, affected_task_ids=[])

    def test_scope_change_requires_a_matching_revision_and_strict_boolean(self):
        run = self.issue()
        criteria = self.read().json()["criteria"]
        for value in (1, 0, "false", None):
            self.assertEqual(self.send(run, "revise", criteria="新条件", plan_only=value).status_code, 422)
        for value in (True, False):
            self.assertEqual(self.send(run, "handled", plan_only=value).status_code, 422)
            self.assertEqual(self.send(run, "revise", criteria=criteria, plan_only=value).status_code, 409)
        self.assertEqual(self.read().json()["version"], 1)
        self.correct("只看正式版", None, run=run)
        other = self.issue("3.1")
        self.assertEqual(self.send(other, "revise", 2, criteria="只看正式版", plan_only=True).status_code, 409)

    def test_scope_only_change_preserves_history_and_cannot_restore_old_version(self):
        first, second = self.sources()
        rid = second["run_id"]
        original = self.read().json()["criteria"]
        private = self.send(rid, "revise", 2, criteria=original, plan_only=True)
        self.assertEqual(private.status_code, 200, private.text)
        self.assertEqual(private.json()["criteria"], original)
        self.assertEqual(private.json()["checks"][0]["actions"], ["revise"])
        for kwargs in ({}, {"plan_only": True}):
            self.assertEqual(self.send(rid, "revise", 3, criteria=original, **kwargs).status_code, 409)
        self.assertEqual(self.send(rid, "revise", 2, criteria=original, plan_only=False).status_code, 409)
        # 旧客户端继续修改文字时保留限制，不能让最新的私有条件或早期版本被复用。
        changed = self.correct("只看离线", None, run=rid)
        self.assertEqual(len(self.methods()["corrections"]), 1)
        for ref in (second, changed):
            self.assert_suggestion_rejected([first, ref])
            self.assertEqual(self.post("preview", sources=[first, ref]).status_code, 404)
        restored = self.send(rid, "revise", 4, criteria="只看离线", plan_only=False)
        self.assertEqual(restored.status_code, 200, restored.text)
        history = restored.json()["checks"][0]["feedback"]
        self.assertEqual([i["version"] for i in history], [2, 3, 4, 5])
        self.assertEqual([i.get("plan_only") for i in history], [None, True, True, None])
        self.assertNotIn("actor_id", str(history))
        self.assertEqual(self.post("preview", sources=[first, second]).status_code, 404)
        self.apply("preview", sources=[first, dict(run_id=rid, version=5)])

    def test_private_criteria_still_apply_to_own_plan(self):
        rid = self.issue()
        response = self.send(rid, "revise", criteria="仅看低温条件下的离线测试", plan_only=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(self.methods()["corrections"])
        self.issue("3.0")
        self.assertEqual(json.loads(self.prompts[-1][1]["content"])["criteria"], response.json()["criteria"])
        self.assertEqual(self.send(rid, "revise", 2, criteria=response.json()["criteria"],
                                   plan_only=False).status_code, 409)

    def test_withdraw_old_correction_does_not_replace_current_condition_or_reopen_method(self):
        method = self.save()
        rid = self.read().json()["checks"][0]["run_id"]
        self.correct("只看离线版", "3.1")
        pending = self.issue("3.2")
        state = self.read().json()
        version = state["version"]
        self.assertEqual(state["checks"][-1]["actions"], ["restrict"])
        self.assertEqual(self.send(rid, "restrict", version, criteria="旧卡改写").status_code, 422)
        self.assertEqual(self.send(rid, "restrict", version, plan_only=False).status_code, 422)
        self.assertEqual(self.send(rid, "revise", version, criteria="旧卡改写").status_code, 409)
        self.assertEqual(self.send(rid, "restrict", version - 1).status_code, 409)
        response = self.send(rid, "restrict", version)
        self.assertEqual(response.status_code, 200, response.text)
        current = response.json()
        self.assertEqual(current["criteria"], "只看离线版")
        self.assertEqual([row["run_id"] for row in current["checks"] if row["pending"]], [pending])
        old = current["checks"][-1]
        self.assertTrue(old["feedback"][-1]["plan_only"])
        self.assertEqual(old["feedback"][-1]["criteria"], "只看正式版")
        self.assertEqual(old["actions"], [])
        self.assertEqual(self.send(rid, "restrict", version + 1).status_code, 409)
        self.assertFalse(self.methods()["methods"][0]["available"])
        self.assertEqual(self.post("enable", release_id=method["release_id"]).status_code, 409)
        self.assert_suggestion_rejected(method["sources"])

    def test_restrict_after_later_check_blocks_enabled_method_until_explicit_disable(self):
        method = self.enable()
        source = self.read().json()["checks"][0]["run_id"]
        correction = next(row for row in self.methods()["corrections"] if row["run_id"] == source)
        self.assertEqual(correction["task_id"], self.key)
        affected = self.issue("3.1")
        state = self.read().json()
        response = self.send(source, "restrict", state["version"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["checks"][0]["run_id"], affected)
        self.assertFalse(response.json()["checks"][0]["events"])
        self.assertFalse(self.methods()["methods"][0]["available"])
        release = method["release_id"]
        self.assertEqual(self.methods()["method_release_id"], release)
        self.assertEqual(self.manual("unavailable").status_code, 409)
        self.assertIsNone(self.apply("disable", release_id=release)["method_release_id"])
        self.issue("3.2")
        self.assertNotIn("method", json.loads(self.prompts[-1][1]["content"]))

    def test_paused_plan_still_allows_withdrawing_correction(self):
        rid = self.correct("只看稳定版", "3.1")["run_id"]
        self.assertEqual(self.client.post(self.path + "/pause").status_code, 200)
        response = self.send(rid, "restrict", 3)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(self.methods()["corrections"])
        self.assertEqual(response.json()["plan_status"], "paused")

    def test_highest_revision_wins_before_owner_and_validity_checks(self):
        rid = self.correct("只看正式版", "2.0")["run_id"]
        with self.sessions() as db:
            old, = db.get(FollowupCheck, rid).feedback
        latest = dict(old, version=3, criteria="仅看离线")
        for override in ({}, {"actor_id": "other"}, {"criteria": " "}, {"criteria": None}, {"plan_only": True}):
            with self.sessions.begin() as db:
                db.get(FollowupCheck, rid).feedback = [
                    dict(latest, **override), old, dict(old, action="handled", version=4),
                    dict(old, action="snooze", version=5)]
            self.assertEqual([item["version"] for item in self.methods()["corrections"]], [] if override else [3])

    def test_rollback_is_unavailable_after_source_becomes_private(self):
        method = self.save()
        step = next(row["key"] for row in method["options"]["steps"] if row["key"] != method["selection"]["steps"])
        updated = self.apply("update", release_id=method["release_id"], affected_task_ids=[],
                             selection=dict(method["selection"], steps=step))["methods"][0]
        self.assertEqual(updated["rollback_version"], method["version"])
        state = self.read().json()
        response = self.send(state["checks"][0]["run_id"], "revise", state["version"],
                             criteria=state["criteria"], plan_only=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(self.methods()["methods"][0]["rollback_version"])
        attempt = self.post("rollback", release_id=updated["release_id"], affected_task_ids=[])
        self.assertIn(attempt.status_code, (404, 409))
        self.assertEqual(self.methods()["methods"][0]["release_id"], updated["release_id"])

    def test_reading_corrections_neither_fetches_nor_expires_check_bodies(self):
        rid = self.correct("只看正式版", "2.0")["run_id"]
        with self.sessions() as db:
            check = db.get(FollowupCheck, rid)
            statements = []
            event.listen(db.connection(), "before_cursor_execute", lambda _, __, sql, *args: statements.append(sql))
            valid, _ = learning._correction_rows(db, "owner", "p")
            self.assertIn((rid, 2), valid)
            self.assertIn("followup_checks.feedback", statements[0])
            self.assertNotIn("followup_checks.events", statements[0])
            self.assertNotIn("followup_checks.reason", statements[0])
            count = len(statements)
            self.assertTrue(check.events and check.reason)
            self.assertEqual(len(statements), count)


class MethodDependenciesTests(unittest.TestCase):
    def test_cycles_and_missing_dependencies_do_not_hide_independent_branches(self):
        graph = {"cycle": {"other"}, "other": {"cycle"}, "blocked": {"cycle", "ok"},
                 "dangling": {"missing"}, "later": {"dangling"}, "ok": set(), "child": {"ok"}}
        self.assertEqual(learning._visible_dependencies(graph), {"ok", "child"})


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL")
class RevisionPropagationTests(MethodFixture):
    database = schedules.PostgresScheduleTests.database

    def restrict_source(self):
        # 在另一个计划继续执行时，仅改原检查的复用范围，保持两个计划的条件文本不变。
        endpoint = self.endpoint
        source = self.read().json()

        def restrict():
            response = self.client.post(endpoint + "/feedback", params={"project_id": "p"}, json=dict(
                run_id=source["checks"][0]["run_id"], action="revise", expected_version=source["version"],
                criteria=source["criteria"], plan_only=True))
            self.assertEqual(response.status_code, 200, response.text)

        return restrict

    def test_in_flight_method_loses_permission_across_plans(self):
        release = self.save()["release_id"]
        restrict = self.restrict_source()
        self.another()
        self.apply("enable", release_id=release)

        async def during_generation():
            restrict()

        rid = self.issue("3.1", observe=during_generation)
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, rid).outcome, "superseded")
        self.assertNotIn("内部候选", str(self.read().json()))
        self.assertEqual(self.manual("inactive").status_code, 409)

    def test_loss_propagates_to_derived_history_inbox_and_duplicate_checks(self):
        parent = self.save()["release_id"]
        restrict = self.restrict_source()
        self.another()
        self.apply("enable", release_id=parent)
        derived = self.correct("只看正式版", "3.0")
        self.another()
        extra = self.correct("只看稳定版", "3.1")
        sources = [derived, extra]
        preview = self.apply("preview", sources=sources)
        result = self.apply("save", sources=sources, selection=preview["selection"])
        child, = [row["release_id"] for row in result["methods"] if row["release_id"] != parent]
        self.another()
        self.apply("enable", release_id=child)
        old = self.issue("4.0")

        def inbox():
            response = self.client.get("/workspace/followups", params={"project_id": "p"})
            self.assertEqual(response.status_code, 200, response.text)
            return [row["run_id"] for row in response.json()["items"]]

        self.assertIn(old, inbox())
        restrict()
        self.assertNotIn(old, inbox())
        methods = self.methods()
        self.assertEqual({m["release_id"]: m["available"] for m in methods["methods"]},
                         {parent: False, child: False})
        self.assertNotIn(derived["run_id"], str(methods))
        self.assertIn(extra["run_id"], str(methods))
        hidden = self.read().json()["checks"][0]
        self.assertFalse(hidden["events"] or hidden["actions"] or hidden["sources"])
        self.assertEqual(self.send(old, "revise", methods["version"], criteria="新条件").status_code, 409)
        self.apply("disable", release_id=child)
        self.assertIn(self.issue("4.0"), inbox())
