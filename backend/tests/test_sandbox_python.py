"""验证工具审批、容器回执恢复及二进制交付。"""
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from zipfile import ZipFile

from sqlalchemy.orm import sessionmaker

from app.models.plugin import SandboxJob
from app.schemas.plugins import SandboxCodePreviewCreate
from app.services.runtime_lease import utcnow
from app.services.sandbox_policy import SandboxPolicyError
from app.services.sandbox_service import SandboxService, artifact_type
from backend.tests import test_plugin_center as fixtures
from sandbox.opensandbox_runtime import OpenSandboxRuntime
from scripts.run_sandbox_worker import SandboxWorker


class SandboxWorkerTest(unittest.TestCase):
    setUp = fixtures.PluginCenterTest.setUp
    tearDown = fixtures.PluginCenterTest.tearDown
    preview = fixtures.PluginCenterTest.preview

    def queue(self):
        preview = self.preview()
        SandboxService(self.db).confirm("u", preview["id"])
        return preview["id"]

    def worker(self):
        from app.core.config import settings
        configuration = patch("scripts.run_sandbox_worker.settings", replace(settings, upload_dir=str(self.root)))
        configuration.start()
        self.addCleanup(configuration.stop)
        return SandboxWorker(MagicMock(image="reviewed-image"), sessions=sessionmaker(self.engine))

    def test_recovered_claim_reuses_remote_command_and_never_uploads_again(self):
        job_id = self.queue()
        a = self.worker()
        claim = a.claim()
        self.assertEqual(claim[0], job_id)
        self.assertEqual(claim[3][0][0], "01-note.md")
        a.extend(job_id, claim[1], ("sandbox-1", "command-1"))
        self.db.expire_all()
        self.db.get(SandboxJob, job_id).lease_expires_at = utcnow() - timedelta(seconds=1)
        self.db.commit()
        b = self.worker()
        recovered = b.claim()
        self.assertEqual(recovered[3:], ([], "sandbox-1", "command-1"))
        b.finish(job_id, recovered[1], {"stdout": "done", "artifacts": [("result.csv", b"n\n42\n")]})
        self.db.expire_all()
        row = self.db.get(SandboxJob, job_id)
        self.assertEqual(row.status, "succeeded")
        self.assertNotIn("n\n42", row.result_json)
        self.assertEqual(SandboxService(self.db).artifact(row, 0), ("result.csv", "text/csv", b"n\n42\n"))

    def test_unknown_dispatch_is_failed_after_lease_expiry(self):
        job_id = self.queue()
        self.worker().claim()
        self.db.expire_all()
        self.db.get(SandboxJob, job_id).lease_expires_at = utcnow() - timedelta(seconds=1)
        self.db.commit()
        self.assertIsNone(self.worker().claim())
        self.db.expire_all()
        self.assertEqual(self.db.get(SandboxJob, job_id).status, "failed")

    def test_artifact_format_and_approval_input(self):
        with self.assertRaises(SandboxPolicyError):
            artifact_type("a.xlsx", b"text")
        with self.assertRaises(SandboxPolicyError):
            artifact_type("../secret.txt", b"text")
        buffer = BytesIO()
        with ZipFile(buffer, "w") as file:
            file.writestr("[Content_Types].xml", "")
            file.writestr("xl/workbook.xml", "")
        self.assertIn("spreadsheetml", artifact_type("数据.xlsx", buffer.getvalue()))
        with self.assertRaises(ValueError):
            SandboxCodePreviewCreate(project_id="p", code="print(1)", skill_key="skill", script_path="scripts/run.py")


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_native_receipt_recovery_uses_connect_without_creating_or_executing(self):
        runtime = OpenSandboxRuntime.__new__(OpenSandboxRuntime)
        runtime.config = None
        runtime._collect = AsyncMock(return_value={"stdout": "done", "artifacts": []})
        sandbox = MagicMock()
        sandbox.close = AsyncMock()
        sandbox.commands.get_command_status = AsyncMock(return_value=MagicMock(running=False, exit_code=0, error=None))
        sandbox.commands.run = AsyncMock(return_value=MagicMock(exit_code=0, error=None))
        save_ref = AsyncMock()
        with patch("sandbox.opensandbox_runtime.Sandbox.connect", AsyncMock(return_value=sandbox)), \
             patch("sandbox.opensandbox_runtime.Sandbox.create", AsyncMock()) as create:
            result = await runtime.execute(job_id="job", plan={"limits": {"seconds": 3}}, files=[],
                remote_id="remote", command_id="cmd", save_ref=save_ref)
        self.assertEqual(result["stdout"], "done")
        create.assert_not_awaited()
        save_ref.assert_not_awaited()
        sandbox.commands.get_command_status.assert_awaited_once_with("cmd")
        self.assertEqual(sandbox.commands.run.await_args.args[0][-1], "collect")
