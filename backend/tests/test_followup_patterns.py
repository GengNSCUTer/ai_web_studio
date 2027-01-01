"""用真实计划和反馈检查本地候选。任何变更仍走原有授权及版本校验。"""

from unittest.mock import patch

from sqlalchemy import select

from app.models.plugin import PluginPublication
from app.services.chat_provider_service import ChatProviderService
from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup_learning import MethodFixture

CONDITION = "只提醒已公开复现步骤的实验结果。"


class PatternTests(MethodFixture):
    database = schedules.ScheduleTests.database

    def test_exact_repetition_is_read_only_and_consumed_once(self):
        first = self.correct(CONDITION, "1.0")
        self.another()
        latest = self.correct(CONDITION, "1.1")
        with patch.object(ChatProviderService, "complete_chat") as provider:
            result = self.methods()
            self.assertEqual(result["recommendation"], dict(kind="repeat", sources=[latest, first]))
            draft = self.apply("preview", sources=[latest, first])
            self.assertNotIn("user_condition", draft["selection"])
            self.assertFalse(result["methods"] or result["method_release_id"])
            provider.assert_not_called()
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(PluginPublication)))
        selection = dict(draft["selection"], scope="custom", user_condition=CONDITION)
        saved = self.apply("save", sources=[latest, first], selection=selection)
        self.assertIsNone(saved["recommendation"])
        release = saved["methods"][0]["release_id"]
        self.another()
        self.assertIsNone(self.methods()["recommendation"])
        self.correct(CONDITION, "1.2")
        self.assertEqual(self.methods()["recommendation"], dict(kind="reuse", release_id=release))
        self.assertIsNone(self.methods()["method_release_id"])
        revoked = self.apply("revoke", release_id=release, affected_task_ids=[])
        self.assertIsNone(revoked["recommendation"])
        self.assertEqual(self.post("enable", release_id=release).status_code, 409)

    def test_related_is_not_a_conclusion_even_when_conditions_conflict(self):
        first = self.correct("仅本周替同事提醒已公开复现步骤的实验结果。", "1.0")
        second = self.correct("不要提醒已公开复现步骤的实验结果。", "1.1")
        self.assertEqual(self.methods()["recommendation"], dict(kind="related", sources=[second, first]))
        self.another()
        self.correct(CONDITION, "1.2")
        self.assertIsNone(self.methods()["recommendation"])

    def test_edited_or_restricted_sources_cannot_be_reused(self):
        first = self.correct(CONDITION, "1.0")
        original = self.endpoint
        self.another()
        second = self.correct(CONDITION, "1.1")
        current = self.endpoint
        suggestion = self.methods()["recommendation"]
        self.assertEqual(suggestion["sources"], [second, first])
        self.endpoint = original
        restricted = self.send(first["run_id"], "revise", first["version"], criteria=CONDITION, plan_only=True)
        self.assertEqual(restricted.status_code, 200)
        self.endpoint = current
        self.assertIsNone(self.methods()["recommendation"])
        self.assertEqual(self.post("preview", sources=suggestion["sources"]).status_code, 404)
        self.assertEqual(self.post("preview", project="q", expected_version=second["version"],
                                   sources=suggestion["sources"]).status_code, 404)
        self.uid = "other"
        self.assertEqual(self.client.get(self.endpoint + "/methods", params={"project_id": "p"}).status_code, 404)

    def test_link_is_not_recommended_even_when_repeated(self):
        text = "只看 https://example.invalid/report 的说明"
        self.correct(text, "1.0")
        self.another()
        self.correct(text, "1.1")
        self.assertIsNone(self.methods()["recommendation"])
