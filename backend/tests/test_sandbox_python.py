"""验证工具审批、容器回执恢复及二进制交付。"""
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from hashlib import sha256
from tempfile import TemporaryDirectory
from pathlib import Path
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
        name, mime, path = SandboxService(self.db).artifact(row, 0)
        self.assertEqual((name, mime, path.read_bytes()), ("result.csv", "text/csv", b"n\n42\n"))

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


class SandboxWorkerCredentialTest(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.PluginCenterTest.setUp
    tearDown = fixtures.PluginCenterTest.tearDown
    preview = fixtures.PluginCenterTest.preview
    worker = SandboxWorkerTest.worker
    queue = SandboxWorkerTest.queue

    async def test_invalid_browser_credential_closes_the_job_without_native_dispatch(self):
        service = SandboxService(self.db)
        job = service.confirm("u", self.preview(task_session=True)["id"])
        worker = self.worker()
        original = worker.claim()
        job_id, version, plan, files, remote, command = original
        plan["browser"] = {"hosts": ["example.test"]}
        plan["session"]["user_id"] = "u"
        worker.runtime.execute = AsyncMock()
        with patch.object(worker, "browser_credentials", side_effect=RuntimeError("敏感底层错误")):
            await worker.run_job((job_id, version, plan, files, remote, command))
        worker.runtime.execute.assert_not_called()
        row = self.db.get(SandboxJob, job["id"], populate_existing=True)
        self.assertEqual(row.status, "failed")
        self.assertIn("浏览器凭据无法读取", row.error)
        self.assertNotIn("敏感底层错误", row.error)

    async def test_legacy_worker_takeover_collects_file_logs_and_publishes_once(self):
        job_id = self.queue()
        old = self.worker()
        claim = old.claim()
        old.extend(job_id, claim[1], ("old-container", "old-command"))
        row = self.db.get(SandboxJob, job_id, populate_existing=True)
        plan = json.loads(row.plan_json)
        plan.pop("native_command_logs")
        row.plan_json = json.dumps(plan)
        row.lease_expires_at = utcnow() - timedelta(seconds=1)
        self.db.commit()

        runtime = OpenSandboxRuntime.__new__(OpenSandboxRuntime)
        runtime.config = None
        runtime.image = old.policy["image"]
        runtime._read = AsyncMock(return_value=b"legacy stdout")
        runtime._collect_session = AsyncMock(return_value={"artifacts": [("report.txt", b"42")]})
        container = MagicMock()
        container.commands.get_command_status = AsyncMock(return_value=MagicMock(running=False, exit_code=0, error=None))
        container.commands.run = AsyncMock(return_value=MagicMock(exit_code=0, error=None))
        container.commands.get_background_command_logs = AsyncMock()
        container.close = AsyncMock()
        replacement = SandboxWorker(runtime, sessions=old.sessions)
        with patch("sandbox.opensandbox_runtime.Sandbox.connect", AsyncMock(return_value=container)), \
             patch("sandbox.opensandbox_runtime.Sandbox.create", AsyncMock()) as create:
            await replacement.run_job(replacement.claim())
        create.assert_not_awaited()
        container.commands.get_command_status.assert_awaited_once_with("old-command")
        container.commands.get_background_command_logs.assert_not_awaited()
        runtime._read.assert_awaited_once_with(container.files, "stdout", plan["limits"]["output_bytes"], root="/work/.aiws-snapshot")
        self.assertEqual(container.commands.run.await_args.args[0][-1], "collect")
        self.assertIsNone(replacement.claim())
        row = self.db.get(SandboxJob, job_id, populate_existing=True)
        self.assertEqual((row.status, json.loads(row.result_json)["stdout"]), ("succeeded", "legacy stdout"))
        self.assertEqual(SandboxService(self.db).artifact(row, 0)[2].read_bytes(), b"42")

    async def test_missing_command_id_does_not_replay_and_reaps_container(self):
        service = SandboxService(self.db)
        job = service.confirm("u", self.preview(task_session=True)["id"])
        old = self.worker()
        claim = old.claim()
        old.extend(job["id"], claim[1], ("uncertain-container", None))
        row = self.db.get(SandboxJob, job["id"], populate_existing=True)
        row.lease_expires_at = utcnow() - timedelta(seconds=1)
        self.db.commit()
        replacement = self.worker()
        replacement.runtime.stop = AsyncMock()

        async def containers():
            yield [MagicMock(id="uncertain-container", metadata={"aiws.job": job["id"], "aiws.session": job["session_id"]})]

        replacement.runtime.list = containers
        self.assertIsNone(replacement.claim())
        self.assertIsNone(replacement.claim())
        await replacement.cleanup()
        replacement.runtime.stop.assert_awaited_once_with("uncertain-container")
        row = self.db.get(SandboxJob, job["id"], populate_existing=True)
        self.assertIn("派发状态未知", row.error)
        self.assertIsNone(row.result_json)


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_full_manifest_with_long_unicode_paths_can_reuse_unchanged_snapshots(self):
        runtime = OpenSandboxRuntime.__new__(OpenSandboxRuntime)
        directory = "/".join(["𠀀" * 58] * 4)
        baseline = {f"{directory}{index:03}": "a" * 64 for index in range(256)}
        data = json.dumps({"workspace": [{"name": name, "size": 1, "digest": digest}
            for name, digest in baseline.items()], "out": []}, ensure_ascii=False).encode()
        self.assertGreater(len(data), 256 * 1024)
        sandbox = MagicMock()
        sandbox.files.write_files = AsyncMock()

        async def stream(path):
            self.assertTrue(path.endswith("manifest.json"))
            yield data

        async def read(path):
            return stream(path)

        sandbox.files.read_bytes_stream = AsyncMock(side_effect=read)
        options = {"input_bytes": 256, "artifact_bytes": 256, "output_bytes": 256}
        receipt = await runtime._collect_session(sandbox, options, baseline, include_workspace=True, staging=None)
        self.assertEqual(receipt["workspace"], dict.fromkeys(baseline))
        sandbox.files.read_bytes_stream.assert_awaited_once()

    async def test_payload_streams_to_disk_and_rejects_overflow_or_digest_mismatch(self):
        files = MagicMock()
        chunks = [b"first", b"second"]

        async def stream():
            for chunk in chunks:
                yield chunk

        async def read(_):
            return stream()

        files.read_bytes_stream = AsyncMock(side_effect=read)
        with TemporaryDirectory() as root:
            path = Path(root) / "received"
            data = b"".join(chunks)
            await OpenSandboxRuntime._receive_file(files, "/remote", path, len(data), sha256(data).hexdigest())
            self.assertEqual(path.read_bytes(), data)
            with self.assertRaisesRegex(SandboxPolicyError, "超过"):
                await OpenSandboxRuntime._receive_file(files, "/remote", path.with_suffix(".long"), 4, "a" * 64)
            with self.assertRaisesRegex(SandboxPolicyError, "摘要"):
                await OpenSandboxRuntime._receive_file(files, "/remote", path.with_suffix(".digest"), len(data), "a" * 64)

    async def test_native_receipt_recovery_uses_connect_without_creating_or_executing(self):
        runtime = OpenSandboxRuntime.__new__(OpenSandboxRuntime)
        runtime.config = None
        runtime._collect_session = AsyncMock(return_value={"artifacts": []})
        sandbox = MagicMock()
        sandbox.close = AsyncMock()
        sandbox.commands.get_command_status = AsyncMock(return_value=MagicMock(running=False, exit_code=0, error=None))
        sandbox.commands.run = AsyncMock(return_value=MagicMock(exit_code=0, error=None))
        sandbox.commands.get_background_command_logs = AsyncMock(side_effect=[
            MagicMock(content="done", cursor=4), MagicMock(content="", cursor=4)])
        save_ref = AsyncMock()
        with patch("sandbox.opensandbox_runtime.Sandbox.connect", AsyncMock(return_value=sandbox)), \
             patch("sandbox.opensandbox_runtime.Sandbox.create", AsyncMock()) as create:
            result = await runtime.execute(job_id="job", plan={"limits": {"seconds": 3, "output_bytes": 32}, "native_command_logs": True}, files=[],
                remote_id="remote", command_id="cmd", save_ref=save_ref)
        self.assertEqual(result["stdout"], "done")
        create.assert_not_awaited()
        save_ref.assert_not_awaited()
        sandbox.commands.get_command_status.assert_awaited_once_with("cmd")
        self.assertEqual(sandbox.commands.run.await_args.args[0][-1], "collect")
        self.assertEqual(sandbox.commands.get_background_command_logs.await_count, 2)

    async def test_native_log_budget_checks_raw_cursor(self):
        sandbox = MagicMock()
        sandbox.commands.get_background_command_logs = AsyncMock(return_value=MagicMock(content="done", cursor=5))
        with self.assertRaisesRegex(SandboxPolicyError, "输出超出预算"):
            await OpenSandboxRuntime._command_output(sandbox, "cmd", 4)
