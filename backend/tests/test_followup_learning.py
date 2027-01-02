"""TEST-011 个人方法的显式授权、工作区隔离、失败回滚与运行时复核。"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import select

from app.models.chat_run import ChatRun
from app.models.personal import FollowupCheck, FollowupState
from app.models.plugin import PluginInstallation, PluginPublication, PluginRelease
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.services.plugin_market import PluginMarket, PluginMarketError
from app.services.plugin_service import PluginError, PluginService
from app.services.skill_catalog import SkillCatalog, SkillCatalogError
from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup import FOLLOWUP
from backend.tests.test_followup_feedback import FeedbackFixture
from backend.tests.test_plugin_market import manifest
from backend.tests.test_schedule_research import NETWORK, POLICY


class MethodFixture(FeedbackFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP_LEARNING="1"))

    def another(self, **overrides):
        self.key = self.confirm(**{**FOLLOWUP, "idempotency_key": str(uuid4()), **overrides})["id"]
        self.endpoint = self.path + "/followup"

    def methods(self, project="p"):
        response = self.client.get(self.endpoint + "/methods", params={"project_id": project})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def post(self, action, *, project="p", expected_version=None, **fields):
        if expected_version is None:
            expected_version = self.read(project_id=project).json()["version"]
        return self.client.post(self.endpoint + "/methods", params={"project_id": project},
                                json=dict(action=action, expected_version=expected_version, **fields))

    def apply(self, action, **fields):
        response = self.post(action, **fields)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def correct(self, criteria, version, *, run=None):
        run = run or self.issue(version)
        response = self.send(run, "revise", self.read().json()["version"], criteria=criteria)
        self.assertEqual(response.status_code, 200, response.text)
        return dict(run_id=run, version=response.json()["version"])

    def sources(self, second="只看正式版"):
        first = self.correct("只看稳定版", "1.0")
        self.another()
        return [first, self.correct(second, "1.1")]

    def save(self):
        sources = self.sources()
        preview = self.apply("preview", sources=sources)
        result = self.apply("save", sources=sources, selection=preview["selection"])
        return result["methods"][0]

    def enable(self):
        row = self.save()
        self.apply("enable", release_id=row["release_id"])
        return row

    def custom(self, condition="仅提醒已公开复现步骤的实验结果"):
        sources = self.sources("只看能复现的结果，内部编号 ZX983")
        preview = self.apply("preview", sources=sources)
        self.assertNotIn("ZX983", str(preview))
        self.assertNotIn("user_condition", preview["selection"])
        selection = dict(preview["selection"], scope="custom", user_condition=condition)
        return self.apply("save", sources=sources, selection=selection)["methods"][0]


class LearningTests(MethodFixture):
    database = schedules.ScheduleTests.database

    def test_private_condition_supports_natural_language_and_rejects_links_and_secrets(self):
        from app.schemas.schedule import MethodSelection
        fields = dict(scope="custom", steps="compare", exception="repeat")
        for condition in ("每百万 token 价格下降 30% 时提醒", "提醒 C/C++ 支持的变化", "R&D 支持 v1.2.3？",
                          "公開データだけを対象にする", "Διάρκεια ≥ 12 ώρες", "تراجع السعر 10%"):
            self.assertEqual(MethodSelection(**fields, user_condition=condition).user_condition, condition)
        for condition in ("", " ", "\n一行", "多\n行", "a\u200db", "a\u202eb", "x" * 161, "https://example.invalid",
                          "参考 docs.example.org", "www.example.invalid", "user@example.invalid", "密码=example-value",
                          "api_key: test-private-example", "authorization: example", "token: abcdef1234567890"):
            with self.assertRaises(ValueError):
                MethodSelection(**fields, user_condition=condition)
        with self.assertRaises(ValueError):
            MethodSelection(**fields)
        with self.assertRaises(ValueError):
            MethodSelection(**{**fields, "scope": "current"}, user_condition="残留的条件")

    def test_custom_is_user_data_only_and_update_requires_explicit_reselection(self):
        condition = "每百万 token 价格下降 30% 时提醒"
        method = self.custom(condition)
        rid = method["release_id"]
        self.assertFalse(method["in_use"])
        with self.sessions() as db:
            pub = db.scalar(select(PluginPublication))
            self.assertEqual(pub.followup_sources["selection"]["user_condition"], condition)
            self.assertNotIn(condition, pub.manifest_json)
            self.assertNotIn(condition, db.get(PluginRelease, rid).manifest_json)
        self.another()
        self.issue("2.0")
        self.assertNotIn(condition, str(self.prompts[-1]))
        self.assertNotIn("同时满足所有限制", self.prompts[-1][0]["content"])
        self.apply("enable", release_id=rid)
        self.issue("2.1")
        system, user = self.prompts[-1]
        payload = json.loads(user["content"])
        self.assertEqual(payload.pop("method")["user_condition"], condition)
        self.assertNotIn(condition, str((system, payload)))
        self.assertNotIn("ZX983", user["content"])
        selection = dict(method["selection"], scope="current")
        selection.pop("user_condition")
        newer = self.apply("update", release_id=rid, selection=selection, affected_task_ids=[self.key])
        self.assertIsNone(newer["method_release_id"])
        self.assertNotIn(condition, str(newer))
        new_id = newer["methods"][0]["release_id"]
        self.assertEqual(self.post("enable", release_id=rid).status_code, 409)
        self.apply("enable", release_id=new_id)
        self.issue("2.2")
        self.assertNotIn(condition, str(self.prompts[-1]))
        self.assertNotIn("method.user_condition", self.prompts[-1][0]["content"])
        self.assertNotIn("同时满足所有限制", self.prompts[-1][0]["content"])
        self.assertIn("共同条件也必须满足", self.prompts[-1][0]["content"])
        restored = self.apply("rollback", release_id=new_id, affected_task_ids=[self.key])
        self.assertIsNone(restored["method_release_id"])
        self.assertEqual(restored["methods"][0]["selection"]["user_condition"], condition)
        self.assertEqual(restored["methods"][0]["release_id"], rid)

    def test_method_and_latest_exception_remain_separate_from_old_decisions(self):
        condition = "只看已完成双人复核的记录，且必须带日期"
        method = self.custom(condition)
        old = "此前必须附纸质证明"
        self.another(goal="跟进纸质证明", followup_spec=dict(criteria="只看原件", prior_decision=old))
        self.apply("enable", release_id=method["release_id"])
        run = self.issue("2.0")
        latest = "这次也接受单人复核的电子记录，日期必须在本月。"
        changed = self.send(run, "revise", self.read().json()["version"], criteria=latest)
        self.assertEqual(changed.status_code, 200, changed.text)
        self.issue("2.1")
        system, user = self.prompts[-1]
        payload = json.loads(user["content"])
        self.assertEqual(payload["prior_decision"], old)
        self.assertEqual(payload["recent"], [])
        self.assertEqual(payload["method"]["user_condition"], condition)
        self.assertEqual(payload["criteria"], latest)
        self.assertNotIn("只看原件", user["content"])
        self.assertEqual(list(payload)[-3:], ["sources", "method", "criteria"])
        self.assertNotIn(condition, system["content"])
        self.assertNotIn(latest, system["content"])
        self.assertNotIn("共同条件也必须满足", system["content"])
        for rule in ("method.user_condition 是默认偏好", "原有和新增情形满足其一",
                     "不再用已替换的旧条件否决", "未改动的限制仍有效", "原文证明事实",
                     "同时满足所有限制", "端点包含", "缺少必要依据时不推断"):
            self.assertIn(rule, system["content"])

    def test_custom_release_rejects_changed_or_downgraded_selection(self):
        row = self.custom()
        rid = row["release_id"]
        self.apply("enable", release_id=rid)
        self.issue("2.1")
        for replacement in (dict(row["selection"], user_condition="改为所有结果"),
                            dict(scope="current", steps="compare", exception="repeat")):
            with self.sessions.begin() as db:
                pub = db.scalar(select(PluginPublication))
                pub.followup_sources = dict(pub.followup_sources, selection=replacement)
            self.assertFalse(self.methods()["methods"][0]["available"])
            self.assertFalse(self.read().json()["checks"][0]["events"])
            self.assertEqual(self.manual(str(uuid4())).status_code, 409)
        self.apply("disable", release_id=rid)
        self.assertEqual(self.post("enable", release_id=rid).status_code, 409)

    def test_custom_cannot_relax_network_or_source_authorization(self):
        rid = self.custom("禁止联网，只看所选文件")["release_id"]
        self.assertEqual(self.client.patch(POLICY, json=dict(public_research_enabled=True)).status_code, 200)
        self.another(**NETWORK, file_ids=[])
        self.assertEqual(self.post("enable", release_id=rid).status_code, 409)
        self.assertIsNone(self.methods()["method_release_id"])
        self.another(file_ids=["unselected"])
        self.apply("enable", release_id=rid)
        with self.sessions.begin() as db:
            db.delete(db.get(ProjectFile, "selected"))
        result = self.methods()
        self.assertFalse(result["methods"][0]["available"])
        self.assertNotIn("禁止联网", str(result))
        self.assertEqual(self.manual().status_code, 409)

    def test_selected_condition_does_not_enter_public_research(self):
        condition = "只提醒公开了复现步骤的实验"
        rid = self.custom(condition)["release_id"]
        self.assertEqual(self.client.patch(POLICY, json=dict(public_research_enabled=True)).status_code, 200)
        self.another(**NETWORK, file_ids=[])
        self.apply("enable", release_id=rid)
        run = self.manual().json()["run_id"]
        external = SimpleNamespace(diagnostics={}, verify_tool_evidence=None)
        with patch("app.services.followup_context.gather_research", return_value=(external, [])) as gather, \
                patch("app.services.followup_context.collect_evidence", return_value={"gaps": ["未取到原文"]}):
            self.execute()
        gather.assert_awaited_once()
        _, _, _, scope, query, _ = gather.await_args.args
        self.assertEqual(query, NETWORK["public_query"])
        self.assertNotIn(condition, scope.planner_hint)
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, run).outcome, "incomplete")

    def test_preview_can_be_discarded_and_save_is_not_consent_to_use(self):
        sources = self.sources()
        preview = self.apply("preview", sources=sources)
        self.assertIn("稳定版", str(preview))
        self.assertNotIn("新增中文表格", str(preview))
        self.assertNotIn(sources[0]["run_id"], str(preview))
        self.assertFalse(self.methods()["methods"])
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(PluginPublication)))
        selection = preview["selection"]
        for overrides in ({"tool_keys": ["workspace.files.read"]}, {"instructions": "任意命令"},
                          {"selection": {**selection, "scope": "https://example.invalid/"}}):
            response = self.post("save", sources=sources, **{"selection": selection, **overrides})
            self.assertEqual(response.status_code, 422, response.text)
        result = self.apply("save", sources=sources, selection=selection)
        method, = result["methods"]
        self.assertFalse(method["in_use"])
        self.assertIsNone(result["method_release_id"])
        self.assertCountEqual(method["sources"], sources)
        self.assertEqual(self.post("save", sources=sources[::-1], selection=selection).status_code, 409)
        self.issue("1.2")
        self.assertFalse(json.loads(self.prompts[-1][1]["content"]).get("method"))
        self.apply("enable", release_id=method["release_id"])
        self.assertFalse(any(c["pending"] for c in self.read().json()["checks"]))
        self.issue("1.3")
        payload = json.loads(self.prompts[-1][1]["content"])
        self.assertIn("稳定版", payload["method"])
        self.assertNotIn(sources[0]["run_id"], str(payload))
        self.assertFalse(payload["recent"])
        self.assertEqual([item["task_id"] for item in self.methods()["methods"][0]["in_use"]], [self.key])
        self.apply("disable", release_id=method["release_id"])
        self.issue("1.4")
        self.assertFalse(json.loads(self.prompts[-1][1]["content"]).get("method"))

    def test_removed_preference_does_not_return_in_the_method_basis(self):
        sources = self.sources()
        preview = self.apply("preview", sources=sources)
        self.assertEqual(preview["selection"]["scope"], "stable")
        selection = {**preview["selection"], "scope": "current"}
        saved = self.apply("save", sources=sources, selection=selection)
        self.another()
        self.apply("enable", release_id=saved["methods"][0]["release_id"])
        self.issue("2.0")
        payload = json.loads(self.prompts[-1][1]["content"])
        self.assertTrue(payload["method"])
        self.assertNotIn("稳定版", str(payload))
        self.assertNotIn("正式版", str(payload))

    def test_permission_is_checked_again_after_preview(self):
        sources = self.sources()
        self.another(file_ids=["unselected"])
        selection = self.apply("preview", sources=sources)["selection"]
        with self.sessions.begin() as db:
            db.delete(db.get(ProjectFile, "selected"))
        self.assertEqual(self.post("save", sources=sources, selection=selection).status_code, 404)
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(PluginPublication)))

    def test_real_different_checks_and_common_preference_required(self):
        first = self.correct("只看稳定版", "1.0")
        other = self.correct("只看正式版", "1.0", run=first["run_id"])
        for sources in ([first], [first, first], [first, other]):
            self.assertEqual(self.post("preview", sources=sources).status_code, 422)
        cases = ("并非只看稳定版", "只看稳定版以外的变化", "允许测试版", "关注新版，内部编号 ZX983")
        for index, criteria in enumerate(cases):
            second = self.correct(criteria, f"1.{index + 1}")
            self.assertEqual(self.post("preview", sources=[first, second]).status_code, 404)
            preview = self.apply("preview", sources=[other, second])
            self.assertNotIn("稳定版", str(preview))
            self.assertNotIn("ZX983", str(preview))
        useful = self.issue("2.0")
        result = self.send(useful, "useful", self.read().json()["version"]).json()
        for fake in (dict(run_id=useful, version=result["version"]), {**second, "version": 999}):
            self.assertEqual(self.post("preview", sources=[other, fake]).status_code, 404)

    def test_same_owner_other_project_and_other_user_cannot_reuse(self):
        row = self.save()
        rid = row["release_id"]
        self.assertEqual(self.client.get(self.endpoint + "/methods", params={"project_id": "q"}).status_code, 404)
        self.uid = "other"
        self.assertEqual(self.client.get(self.endpoint + "/methods", params={"project_id": "p"}).status_code, 404)
        self.assertEqual(self.post("enable", expected_version=2, release_id=rid).status_code, 404)
        self.uid = "owner"
        with self.sessions.begin() as db:
            db.add(Project(id="q", user_id="owner", name="另一个项目"))
            db.flush()
            db.add(ProjectFile(id="another", project_id="q", user_id="owner", file_name="new.txt", kind="text",
                               storage_key="test", parsed_text="其他资料"))
        self.another(project_id="q", file_ids=["another"])
        scope = self.methods("q")
        self.assertFalse(scope["corrections"] or scope["methods"])
        self.assertEqual(self.post("preview", project="q", sources=row["sources"]).status_code, 404)
        self.assertIn(self.post("enable", project="q", release_id=rid).status_code, (404, 409))

    def test_regular_plugins_cannot_expose_modify_or_activate_the_method(self):
        row = self.enable()
        with self.sessions() as db:
            pub = db.scalar(select(PluginPublication))
            self.assertEqual((pub.followup_project_id, pub.visibility), ("p", "private"))
            self.assertNotIn(row["sources"][0]["run_id"], pub.manifest_json)
            self.assertNotIn("新增中文表格", pub.manifest_json)
            spec = json.loads(pub.manifest_json)
            self.assertEqual(spec["tool_keys"], [])
            self.assertFalse(spec.get("bundle"))
            key = pub.plugin_key
            market, plugins = PluginMarket(db), PluginService(db)
            self.assertNotIn(key, market.visible("owner"))
            self.assertNotIn(key, str(market.submissions("owner")))
            self.assertNotIn(key, str(plugins.list("owner", "p")))
            with self.assertRaises(PluginMarketError):
                market.submit("owner", manifest(slug=spec["slug"], version="9.0.0", visibility="private", tool_keys=[]))
            with self.assertRaises(PluginError):
                plugins.enable("owner", key, "p", True)
            with self.assertRaises(PluginError):
                plugins.uninstall("owner", key)
            catalog = SkillCatalog()
            self.assertNotIn(key, str(catalog.list_for_user(db=db, user_id="owner", project_id="p")))
            with self.assertRaises(SkillCatalogError):
                catalog.resolve_for_execution(db=db, user_id="owner", project_id="p", skill_key=key)
            self.assertIsNone(catalog.match_installed(db=db, user_id="owner", project_id="p", query=row["title"]))

    def test_save_failure_rolls_back_publication_and_installation(self):
        sources = self.sources()
        preview = self.apply("preview", sources=sources)
        with patch.object(PluginService, "install", side_effect=PluginError("安装失败")):
            self.assertEqual(self.post("save", sources=sources, selection=preview["selection"]).status_code, 409)
        with self.sessions() as db:
            for table in (PluginPublication, PluginInstallation, PluginRelease):
                self.assertIsNone(db.scalar(select(table)))
        self.assertTrue(self.apply("save", sources=sources, selection=preview["selection"])["methods"])

    def test_update_rollback_and_revoke_require_current_affected_list(self):
        row = self.enable()
        first = row["release_id"]
        target = self.key
        self.another()
        self.apply("enable", release_id=first)
        selection = row["selection"]
        new_steps = next(item["key"] for item in row["options"]["steps"] if item["key"] != selection["steps"])
        change = dict(release_id=first, selection={**selection, "steps": new_steps})
        self.assertEqual(self.post("update", **change, affected_task_ids=[target]).status_code, 409)
        self.assertEqual(self.post("update", **change, affected_task_ids=[target, self.key],
                                   expected_version=1).status_code, 409)
        result = self.apply("update", **change, affected_task_ids=[target, self.key])
        self.assertIsNone(result["method_release_id"])
        updated, = result["methods"]
        self.assertEqual(updated["rollback_version"], row["version"])
        self.assertNotEqual(updated["release_id"], first)
        self.assertFalse(updated["in_use"])
        with self.sessions() as db:
            self.assertIsNone(db.get(FollowupState, target).method_release_id)
        self.assertEqual(self.post("enable", release_id=first).status_code, 409)
        self.apply("enable", release_id=updated["release_id"])
        result = self.apply("rollback", release_id=updated["release_id"], affected_task_ids=[self.key])
        self.assertIsNone(result["method_release_id"])
        restored, = result["methods"]
        self.assertEqual(restored["version"], row["version"])
        self.assertEqual(restored["selection"], row["selection"])
        self.apply("enable", release_id=restored["release_id"])
        result = self.apply("revoke", release_id=restored["release_id"], affected_task_ids=[self.key])
        self.assertIsNone(result["method_release_id"])
        with self.sessions() as db:
            self.assertEqual(set(db.scalars(select(PluginPublication.status))), {"revoked"})
        for rid in (first, restored["release_id"], updated["release_id"]):
            self.assertEqual(self.post("enable", release_id=rid).status_code, 409)

    def test_learning_off_allows_only_explicit_detach(self):
        row = self.enable()
        rid = row["release_id"]
        with patch.dict(os.environ):
            os.environ.pop("AIWS_PERSONAL_FOLLOWUP_LEARNING")
            detail = self.read().json()
            self.assertFalse(detail["learning_enabled"])
            self.assertEqual(detail["method_release_id"], rid)
            self.assertEqual(self.client.get(self.endpoint + "/methods", params={"project_id": "p"}).status_code, 404)
            self.assertEqual(self.post("preview", sources=row["sources"]).status_code, 404)
            self.assertEqual(self.manual().status_code, 409)
            result = self.apply("disable", release_id=rid)
            self.assertIsNone(result["method_release_id"])
            self.assertFalse(result["methods"] or result["corrections"])
            self.issue("3.0")
            self.assertFalse(json.loads(self.prompts[-1][1]["content"]).get("method"))

    def test_inactive_plans_allow_only_read_detach_and_revoke(self):
        row = self.enable()
        rid = row["release_id"]
        self.assertEqual(self.client.post(self.path + "/pause").status_code, 200)
        self.assertEqual(self.methods()["method_release_id"], rid)
        self.apply("disable", release_id=rid)
        self.assertEqual(self.post("enable", release_id=rid).status_code, 409)
        self.assertEqual(self.client.post(self.path + "/cancel").status_code, 200)
        self.assertEqual(self.post("preview", sources=row["sources"]).status_code, 409)
        self.apply("revoke", release_id=rid, affected_task_ids=[])

    def test_revoked_source_between_enqueue_and_provider_blocks_generation(self):
        row = self.save()
        self.another(file_ids=["unselected"])
        rid = row["release_id"]
        self.apply("enable", release_id=rid)
        run = self.manual().json()["run_id"]
        with self.sessions.begin() as db:
            db.delete(db.get(ProjectFile, "selected"))
        calls = len(self.prompts)
        self.execute()
        self.assertEqual(len(self.prompts), calls)
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, run).outcome, "superseded")
        self.assertFalse(self.methods()["corrections"])
        self.assertEqual(self.manual("stale").status_code, 409)
        self.apply("disable", release_id=rid)
        self.assertEqual(self.manual("after").status_code, 200)

    def test_method_source_revoked_hides_derived_card_with_otherwise_visible_file(self):
        row = self.save()
        self.another(file_ids=["unselected"])
        self.apply("enable", release_id=row["release_id"])
        with self.sessions.begin() as db:
            db.get(ProjectFile, "unselected").parsed_text = "解析器 3.0 新增中文表格。"
        run = self.issue("3.0")

        def pending():
            response = self.client.get("/workspace/followups", params={"project_id": "p"})
            self.assertEqual(response.status_code, 200, response.text)
            return [item["run_id"] for item in response.json()["items"]]

        self.assertIn(run, pending())
        with self.sessions.begin() as db:
            self.assertEqual(db.get(FollowupCheck, run).method_release_id, row["release_id"])
            db.delete(db.get(ProjectFile, "selected"))
        self.assertNotIn(run, pending())
        details = self.read().json()
        self.assertNotIn("内部候选", str(details))
        self.assertFalse(details["checks"][0]["events"])
        self.assertEqual(self.send(run, "revise", details["version"], criteria="不关注").status_code, 409)

    def test_disable_preserves_history_but_revoke_hides_it(self):
        rid = self.enable()["release_id"]
        self.issue("3.0")
        self.apply("disable", release_id=rid)
        self.assertIn("内部候选", str(self.read().json()["checks"][0]))
        self.apply("revoke", release_id=rid, affected_task_ids=[])
        self.assertNotIn("内部候选", str(self.read().json()["checks"][0]))

    def test_tampering_with_tools_during_generation_supersedes_answer(self):
        self.enable()

        async def change():
            with self.sessions.begin() as db:
                publication = db.scalar(select(PluginPublication))
                spec = json.loads(publication.manifest_json)
                publication.manifest_json = json.dumps({**spec, "tool_keys": ["workspace.files.read"]})

        run = self.issue("3.1", observe=change)
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, run).outcome, "superseded")
        self.assertFalse(any(row["pending"] for row in self.read().json()["checks"]))


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL")
class PostgresLearningTests(MethodFixture):
    database = schedules.PostgresScheduleTests.database

    def test_two_saves_of_same_sources_have_one_winner(self):
        sources = self.sources()
        selection = self.apply("preview", sources=sources)["selection"]
        version = self.methods()["version"]
        ready = Barrier(2)

        def save(_):
            ready.wait(timeout=10)
            return self.post("save", expected_version=version, selection=selection, sources=sources)

        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(save, range(2)))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        with self.sessions() as db:
            self.assertEqual(len(list(db.scalars(select(PluginPublication)))), 1)

    def test_revoke_during_generation_does_not_publish(self):
        row = self.enable()
        replies = []

        async def revoke():
            replies.append(self.post("revoke", release_id=row["release_id"], affected_task_ids=[self.key]))

        run = self.issue("3.2", observe=revoke)
        self.assertEqual(replies[0].status_code, 200, replies[0].text)
        with self.sessions() as db:
            self.assertEqual(db.get(ChatRun, run).status, "succeeded")
            self.assertEqual(db.get(FollowupCheck, run).outcome, "superseded")
            self.assertIsNone(db.get(FollowupState, self.key).method_release_id)


class PairedEvaluationTests(unittest.TestCase):
    def test_new_tasks_share_inputs_and_submit_only_real_corrections(self):
        from backend.tests.followup_learning_fixture import evaluate
        from scripts.followup_experiment import fixture_answer

        prompts = []

        def answer(messages):
            payload = json.loads(messages[1]["content"])
            if "松林" not in payload["goal"] and "南风" not in payload["goal"]:
                self.assertFalse(payload["recent"])
                self.assertFalse({"required", "expected", "corrected"} & payload.keys())
                prompts.append(payload)
            return fixture_answer(messages)

        with patch("scripts.followup_experiment.fixture_answer", side_effect=answer), \
                patch("scripts.followup_experiment.ChatProviderService.stream_chat_events") as live:
            result = evaluate()
        live.assert_not_called()
        self.assertEqual(len(prompts), 18)
        for a, b in zip(prompts[::2], prompts[1::2], strict=True):
            self.assertNotEqual(bool(a.pop("method", None)), bool(b.pop("method", None)))
            self.assertEqual(a, b)
        for totals in result["counts"].values():
            self.assertEqual((totals["total"], totals["corrected"], totals["required"]), (9, 3, 6))
            self.assertIsNone(totals["cost_usd"])
        for row in result["rows"]:
            self.assertEqual(row["method_present"], row["enabled"])
            self.assertEqual(row["corrected"], row["case"] == "candidate")
