"""个人审批必须确认当时展示的沙箱作业。"""

import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import select

from app.models.personal import PersonalInbox, PersonalGrant
from app.models.plugin import SandboxJob, SandboxWorkerState
from app.schemas.personal import Task, ToolCall
from app.services.personal_bridge import PREFIX, decide, dispatch
from app.services.personal_tasks import change, create, enqueue, now
from app.services.personal_worker import claim
from app.services.plugin_service import PluginError
from app.services.sandbox_service import SandboxService
from backend.tests import test_plugin_center as fixtures


class PersonalSandboxTest(unittest.TestCase):
    tearDown = fixtures.PluginCenterTest.tearDown

    def setUp(self):
        self.enterContext(patch.dict("os.environ", AIWS_PERSONAL_USER_ID="u"))
        fixtures.PluginCenterTest.setUp(self)
        initial = fixtures.PluginCenterTest.preview(self)
        self.db.delete(self.db.get(SandboxJob, initial["id"]))
        self.task = create(self.db, "u", Task(title="测试", goal="验证审批", project_id="p",
                                            file_ids=["f"], idempotency_key="k"))
        self.run = enqueue(self.db, self.task)
        claim(self.db, "u")
        self.db.commit()

    def submit(self, cid="c", action="run_code", **args):
        call = ToolCall(session_key=PREFIX + self.run.id, action=action, call_id=cid,
                        arguments={"file_ids": ["f"], **(args or {"code": "print(1)"})})
        response = dispatch(self.db, "u", "studio_sandbox", call)
        self.db.commit()
        return response

    def pending(self):
        return self.db.scalars(select(PersonalInbox).filter_by(status="pending")).one()

    def test_preview_before_approval(self):
        self.assertEqual(self.submit()["status"], "waiting")
        self.assertEqual(len(self.db.scalars(select(SandboxJob)).all()), 1)
        preview = json.loads(self.pending().body)["preview"]
        self.assertEqual(preview["code"], "print(1)")
        self.assertEqual(preview["image"], "reviewed-image")
        self.assertTrue(preview["files"][0]["revision_id"])
        self.assertTrue(preview["limits"])
        job = self.db.get(SandboxJob, preview["job_id"])
        self.assertEqual(job.status, "awaiting_approval")
        with self.assertRaises(PluginError):
            SandboxService(self.db).confirm("u", job.id)

    def job(self):
        return self.db.get(SandboxJob, self.run.calls["c"]["preview"]["job_id"])

    def approve(self, item):
        result = decide(self.db, "u", item.id, "approve")
        self.db.commit()
        return result

    def assert_replaced(self):
        previous = self.job()
        item = self.pending()
        self.assertEqual(self.approve(item).status, "expired")
        self.assertEqual(previous.status, "cancelled")
        self.assertNotEqual(self.pending().id, item.id)
        self.assertNotEqual(self.job().id, previous.id)
        self.assertEqual(self.job().status, "awaiting_approval")
        self.assertEqual(self.run.status, "approval")
        self.assertIsNone(self.db.scalar(select(SandboxJob.id).filter_by(status="queued")))
        with self.assertRaises(HTTPException):
            self.approve(item)

    def test_expired_preview_needs_new_approval(self):
        self.submit()
        later = now() + timedelta(minutes=11)
        self.db.get(SandboxWorkerState, "test").heartbeat_at = later
        self.db.commit()
        with patch("app.services.sandbox_service.utcnow", return_value=later):
            self.assert_replaced()

    def test_same_text_new_revision_needs_new_approval(self):
        from app.models.agent_runtime import FileRevision
        self.submit()
        baseline = self.db.scalars(select(FileRevision)).one()
        self.db.add(FileRevision(project_file_id="f", revision_number=2, content_hash=baseline.content_hash,
                                 parsed_text=baseline.parsed_text, created_by="edit"))
        self.db.commit()
        self.assert_replaced()

    def test_changed_bytes_need_new_approval(self):
        self.submit()
        (self.root / "u/note").write_text("新的原件")
        self.assert_replaced()

    def test_image_and_limits_need_new_approval(self):
        self.submit()
        state = self.db.get(SandboxWorkerState, "test")
        policy = json.loads(state.runtime_policy_json)
        policy["image"] = "other-image"
        state.runtime_policy_json = json.dumps(policy)
        self.db.commit()
        self.assert_replaced()
        policy["limits"]["seconds"] += 1
        state.runtime_policy_json = json.dumps(policy)
        self.db.commit()
        self.assert_replaced()

    def test_closed_read_permission_does_not_queue(self):
        from app.models.tool_config import WorkspaceToolSetting
        self.submit()
        self.db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        self.db.commit()
        self.assertEqual(self.approve(self.pending()).status, "expired")
        self.assertEqual(self.job().status, "cancelled")
        self.assertEqual(self.run.calls["c"]["result"]["status"], "denied")

    def test_release_change_cannot_substitute_another_script(self):
        with patch.object(SandboxService, "_script", return_value=("v1", "print(1)", {}, "office")) as script:
            self.submit(action="run_script", skill_key="test", release="v1", script_path="scripts/example.py")
            job = self.job()
            script.return_value = ("v2", "print(2)", {}, "office")
            self.assertEqual(self.approve(self.pending()).status, "expired")
            self.assertEqual(job.status, "cancelled")
            self.assertIsNone(self.db.scalar(select(SandboxJob.id).filter_by(status="queued")))

    def test_preauthorized_script_uses_original_scope(self):
        grant = PersonalGrant(user_id="u", task_id=self.task.id, created_at=now(), action="sandbox.script",
            resource_id="test@v1:scripts/example.py", expires_at=now() + timedelta(hours=1), max_uses=1)
        self.db.add(grant)
        self.db.commit()
        with patch.object(SandboxService, "_script", return_value=("v1", "print(1)", {}, "office")):
            result = self.submit(action="run_script", skill_key="test", release="v1", script_path="scripts/example.py")
        self.assertEqual(grant.used, 1)
        self.assertEqual(self.db.get(SandboxJob, result["data"]["job_id"]).status, "queued")
        self.assertIsNone(self.db.scalar(select(PersonalInbox)))

    def test_rejection_blocks_duplicate_callback(self):
        self.submit()
        decide(self.db, "u", self.pending().id, "reject")
        self.db.commit()
        self.assertEqual(self.job().status, "cancelled")
        claim(self.db, "u")
        self.db.commit()
        self.assertEqual(self.submit("c2")["status"], "denied")
        self.assertEqual(len(self.db.scalars(select(SandboxJob)).all()), 1)

    def test_cancel_prevents_dispatch(self):
        self.submit()
        change(self.db, self.task, "cancel")
        self.db.commit()
        self.assertEqual(self.job().status, "cancelled")

    def test_double_click_and_recovery_do_not_submit_twice(self):
        self.submit()
        item = self.pending()
        self.approve(item)
        with self.assertRaises(HTTPException):
            self.approve(item)
        job = self.job()
        self.assertEqual(job.status, "queued")
        self.assertIsNone(claim(self.db, "u"))
        job.status = "succeeded"
        job.result_json = '{"stdout":"ok"}'
        self.run.lease_until = None
        self.db.commit()
        claim(self.db, "u")
        self.db.commit()
        for cid in ("c", "c2"):
            self.assertEqual(self.submit(cid)["data"]["stdout"], "ok")
        self.assertEqual(len(self.db.scalars(select(SandboxJob)).all()), 1)

    def test_input_moved_outside_project_does_not_create_revision(self):
        from app.models.agent_runtime import FileRevision
        from app.models.project_file import ProjectFile
        self.submit()
        file = self.db.get(ProjectFile, "f")
        file.project_id = "q"
        file.parsed_text = "变动内容"
        self.db.commit()
        self.assertEqual(self.approve(self.pending()).status, "expired")
        self.assertEqual(self.job().status, "cancelled")
        self.assertEqual(len(self.db.scalars(select(FileRevision)).all()), 1)

    def test_dispatch_rechecks_policy_and_read_permission(self):
        from app.models.tool_config import WorkspaceToolSetting
        self.submit()
        self.approve(self.pending())
        job = self.job()
        service = SandboxService(self.db)
        self.assertTrue(service.authorize_execution(job, copy_inputs=True))
        policy = json.loads(self.db.get(SandboxWorkerState, "test").runtime_policy_json)
        plan = json.loads(job.plan_json)
        self.assertTrue(service.matches_policy(plan, policy))
        self.assertFalse(service.matches_policy(plan, {**policy, "image": "other"}))
        policy["limits"]["seconds"] += 1
        self.assertFalse(service.matches_policy(plan, policy))
        self.db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        self.db.commit()
        with self.assertRaises(PluginError):
            service.authorize_execution(job, copy_inputs=True)

    def test_disabled_after_approval_cannot_start(self):
        self.submit()
        self.approve(self.pending())
        with patch.dict("os.environ", AIWS_LEGACY_EXECUTION="0"), self.assertRaisesRegex(PluginError, "停用"):
            SandboxService(self.db).authorize_execution(self.job(), copy_inputs=True)

    def test_paused_after_approval_cannot_start(self):
        self.submit()
        self.approve(self.pending())
        change(self.db, self.task, "pause")
        self.db.commit()
        with self.assertRaises(PluginError):
            SandboxService(self.db).authorize_execution(self.job(), copy_inputs=True)

    def test_legacy_approval_only_generates_a_new_preview(self):
        from app.services.personal_bridge import remember, reply
        from app.services.personal_tasks import inbox
        record = dict(group="studio_sandbox", action="run_code", arguments={"code": "print(1)"})
        remember(self.run, "c", record, reply("waiting"))
        old = inbox(self.db, self.run, "approval", "旧请求", "{}", call_id="c")
        self.db.commit()
        self.assertEqual(self.approve(old).status, "expired")
        self.assertEqual(self.job().status, "awaiting_approval")
        self.assertNotEqual(self.pending().id, old.id)

    def test_legacy_queued_request_cannot_execute_without_preview(self):
        from app.services.personal_bridge import remember, reply
        record = dict(group="studio_sandbox", action="run_code", arguments={"code": "print(1)"})
        remember(self.run, "c", record, reply("waiting"))
        self.run.status = "queued"
        self.db.commit()
        self.assertIsNone(claim(self.db, "u"))
        self.db.commit()
        self.assertEqual(self.run.status, "approval")
        self.assertEqual(self.job().status, "awaiting_approval")
