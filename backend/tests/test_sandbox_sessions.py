"""覆盖任务授权、工作副本版本、命令接管与 GitHub Skill 导入边界。"""

from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from hashlib import sha256
from pathlib import Path
import json
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from sqlalchemy import select

from app.models.agent_runtime import FileRevision
from app.models.plugin import SandboxJob, SandboxSession, SandboxWorkerState
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.schemas.plugins import SandboxCodePreviewCreate, SandboxExecutionRequest, SandboxSessionOperation
from app.services.agent_runtime_service import AgentRuntimeService
from app.services.plugin_service import PluginError
from app.services.runtime_lease import utcnow
from app.services.sandbox_policy import SandboxPolicyError, browser_url
from app.services.sandbox_service import SandboxService
from app.services.skill_bundle import SkillBundleError, load_skill_bundle
from app.services.skill_github import fetch_github_skill
from backend.tests import test_sandbox_python as fixtures


class SandboxSessionTest(unittest.TestCase):
    setUp = fixtures.SandboxWorkerTest.setUp
    tearDown = fixtures.SandboxWorkerTest.tearDown
    preview = fixtures.SandboxWorkerTest.preview
    worker = fixtures.SandboxWorkerTest.worker

    def start(self):
        service = SandboxService(self.db)
        file = self.db.get(ProjectFile, 'f')
        file.mime_type = 'text/markdown'
        self.db.commit()
        preview = self.preview(task_session=True)
        assert preview['session_id'] is None
        result = service.confirm('u', preview['id'])
        return service, result

    def test_session_commands_reuse_remote_and_revocation_blocks_finishing(self):
        service, first = self.start()
        session_id = first['session_id']
        second = service.submit_execution('u', SandboxCodePreviewCreate(project_id='p', code='print(2)', session_id=session_id).execution_request())
        self.assertEqual(second['status'], 'queued')
        worker = self.worker()
        claim = worker.claim()
        self.assertEqual(claim[0], first['id'])
        self.assertIsNone(worker.claim())
        worker.extend(claim[0], claim[1], ('remote', 'cmd'))
        worker.finish(claim[0], claim[1], {'stdout': '', 'artifacts': [], 'workspace': {'new.md': b'one'}})
        claim = worker.claim()
        self.assertEqual(claim[0], second['id'])
        self.assertEqual(claim[4], 'remote')
        self.assertEqual(claim[2]['session']['workspace'], {'new.md': sha256(b'one').hexdigest()})
        self.assertEqual(worker.load_workspace(claim[0], claim[1])['new.md'].read_bytes(), b'one')
        service.workspace.revoke(service.workspace.lock('u', session_id))
        with self.assertRaises(ValueError):
            worker.finish(claim[0], claim[1], {'stdout': '', 'artifacts': [], 'workspace': {}})
        self.assertTrue(worker.should_stop('remote', first['id'], session_id))

    def test_command_starts_task_session_and_reuses_approved_scope(self):
        self.worker().heartbeat("ready")
        service = SandboxService(self.db)
        request = SandboxExecutionRequest(project_id="p", task_session=True, execution={
            "kind": "command", "program": "python", "arguments": ["-V"]})
        first = service.submit_execution("u", request, task_id="task", for_tool=True)
        self.assertEqual(first["status"], "awaiting_approval")
        first = service.confirm("u", first["id"])
        second = service.submit_execution("u", request, task_id="task", for_tool=True)
        self.assertEqual((second["status"], second["session_id"]), ("queued", first["session_id"]))
        worker = self.worker()
        claim = worker.claim()
        self.assertEqual(claim[2]["invocation"], ["/usr/local/bin/python", "-V"])
        self.assertNotIn("code", claim[2])
        worker.finish(claim[0], claim[1], {"stdout": "Python", "artifacts": [], "workspace": {}})
        third = service.submit_execution("u", request, task_id="another", for_tool=True)
        self.assertEqual(third["status"], "awaiting_approval")

    def test_session_job_records_only_the_authorized_input_range(self):
        service, first = self.start()
        request = {"project_id": "p", "session_id": first["session_id"],
                   "execution": {"kind": "code", "code": "print(2)"}}
        for selected in ([], ["missing"], ["f", "missing"]):
            with self.assertRaisesRegex(PluginError, "file_ids"):
                service.submit_execution("u", SandboxExecutionRequest(file_ids=selected, **request))
            self.db.rollback()
        for selection in ({}, {"file_ids": ["f"]}):
            job = service.submit_execution("u", SandboxExecutionRequest(**request, **selection))
            row = service.get("u", job["id"])
            self.assertEqual([item["id"] for item in job["files"]], ["f"])
            self.assertEqual([name for name, _ in service.authorize_execution(row, copy_inputs=True)], ["01-note.md"])

    def test_submission_quotas_are_independent(self):
        with patch.dict("os.environ", {"AIWS_SANDBOX_SESSIONS_PER_HOUR": "1", "AIWS_SANDBOX_APPROVALS_PER_HOUR": "2",
                                      "AIWS_SANDBOX_COMMANDS_PER_HOUR": "30"}):
            service, first = self.start()
            preview = self.preview(task_session=True)
            with self.assertRaisesRegex(PluginError, "新建 1 个"):
                service.confirm("u", preview["id"])
            self.db.rollback()
            with self.assertRaisesRegex(PluginError, "2 个沙箱审批请求"):
                self.preview()
            self.db.rollback()
            request = SandboxExecutionRequest(project_id="p", session_id=first["session_id"],
                execution={"kind": "code", "code": "print(2)"})
            for _ in range(30):
                self.assertEqual(service.submit_execution("u", request)["status"], "queued")
            with self.assertRaisesRegex(PluginError, "30 个已授权会话命令"):
                service.submit_execution("u", request)

    def test_browser_requires_its_own_approval_and_uses_a_typed_plan(self):
        self.preview()
        worker = self.db.get(SandboxWorkerState, "test")
        policy = json.loads(worker.runtime_policy_json)
        policy.update(images={"office": policy["image"], "browser": "reviewed-browser"}, browser_hosts=["example.test"])
        worker.runtime_policy_json = json.dumps(policy)
        self.db.commit()
        service = SandboxService(self.db)
        request = SandboxExecutionRequest(project_id="p", task_session=True,
            execution={"kind": "browser", "plan": {"url": "https://example.test/"}})
        job = service.submit_execution("u", request, tool_key="sandbox.browser.run")
        self.assertIsNone(job["session_id"])
        self.assertEqual(job["status"], "awaiting_approval")
        first = service.confirm("u", job["id"])
        session_id = first["session_id"]
        request = SandboxExecutionRequest(project_id="p", session_id=session_id,
            execution={"kind": "browser", "plan": {"session_id": session_id, "url": "https://example.test/"}})
        job = service.submit_execution("u", request, tool_key="sandbox.browser.run")
        plan = json.loads(service.get("u", job["id"]).plan_json)
        self.assertEqual(job["status"], "awaiting_approval")
        self.assertEqual(plan["browser"]["hosts"], ["example.test"])
        self.assertNotIn("code", plan)

    def test_history_download_survives_input_changes_and_honors_session_revocation(self):
        service, first = self.start()
        worker = self.worker()
        claim = worker.claim()
        worker.finish(claim[0], claim[1], {
            "stdout": "已完成", "artifacts": [("result.txt", b"42")], "workspace": {}})
        row = service.get("u", first["id"])
        session = service.workspace.lock("u", first["session_id"])
        self.db.get(ProjectFile, "f").parsed_text = "更新了原件"
        self.db.commit()
        self.assertEqual(service.artifact(row, 0)[2].read_bytes(), b"42")
        service.workspace.revoke(session)
        self.assertIsNone(service.public(row)["result"])
        with self.assertRaisesRegex(PluginError, "撤销"):
            service.artifact(row, 0)

    def test_reaper_detaches_idle_container_and_keeps_snapshot(self):
        service, first = self.start()
        worker = self.worker()
        claim = worker.claim()
        worker.extend(claim[0], claim[1], ('gone', 'cmd'))
        worker.finish(claim[0], claim[1], {'stdout': '', 'artifacts': [], 'workspace': {'draft.md': b'one'}})
        row = self.db.get(SandboxSession, first['session_id'], populate_existing=True)
        row.last_used_at = utcnow() - timedelta(seconds=worker.capacity.idle_seconds + 1)
        self.db.commit()
        self.assertTrue(worker.should_stop('gone', first['id'], row.id))
        self.db.refresh(row)
        self.assertIsNone(row.remote_id)
        self.assertEqual(service.workspace.file_path(row, service.workspace.entries(row)['draft.md']).read_bytes(), b'one')

    def test_commit_uses_revision_compare_and_preserves_new_download_bytes(self):
        from app.core.config import settings

        service, first = self.start()
        service.cancel('u', first['id'])
        workspace = service.workspace
        row = workspace.lock('u', first['session_id'])
        item = SandboxSessionOperation(session_id=row.id, operation='patch', path='01-note.md', old_text='授权资料内容', content='更新文本')
        version = workspace.apply_operation(row, item)['version']
        self.db.commit()
        self.assertIn('更新文本', workspace.preview(row)['changes'][0]['diff'])
        with self.assertRaisesRegex(PluginError, 'Diff'):
            workspace.commit(row, version - 1)
        with patch('app.services.sandbox_workspace.settings', replace(settings, upload_dir=str(self.root))):
            self.assertEqual(workspace.commit(row, version)['status'], 'committed')
        file = self.db.get(ProjectFile, 'f')
        self.assertEqual(file.parsed_text, '更新文本')
        self.assertEqual((Path(self.root) / file.storage_key).read_text(), '更新文本')
        self.assertEqual(len(list(self.db.scalars(select(FileRevision).where(FileRevision.project_file_id == 'f')))), 2)
        self.assertEqual(workspace.commit(row, version)['status'], 'committed')
        self.assertIsNone(row.revoked_at)
        self.assertEqual(workspace.preview(row)['changes'], [])
        self.assertEqual(workspace.apply_operation(row, item.model_copy(update={'old_text': '更新文本', 'content': '继续修改'}))['version'], version + 1)

    def test_changed_input_disables_capability_and_cross_user_access(self):
        service, first = self.start()
        row = service.workspace.lock('u', first['session_id'])
        with self.assertRaises(PluginError):
            service.workspace.lock('other', row.id)
        with self.assertRaises(PluginError):
            service.workspace.lock('u', row.id, task_id='unrelated', for_tool=True)
        self.db.get(ProjectFile, 'f').parsed_text = '该文件已从其他入口修改'
        self.db.commit()
        with self.assertRaisesRegex(PluginError, '版本'):
            service.workspace.preview(row)

    def test_worker_checks_tool_disable_after_confirmation(self):
        _, first = self.start()
        self.db.add(WorkspaceToolSetting(project_id='p', tool_key='sandbox.execute', is_enabled=True, sandbox_code_enabled=False))
        self.db.commit()
        self.assertIsNone(self.worker().claim())
        job = self.db.get(SandboxJob, first['id'], populate_existing=True)
        self.assertEqual(job.status, 'failed')
        self.assertIn('禁用', job.error)

    def test_replacing_xlsx_updates_file_revision_and_parsed_text(self):
        from openpyxl import Workbook

        def workbook(value):
            content = BytesIO()
            book = Workbook()
            book.active.append([value])
            book.save(content)
            return content.getvalue()

        file = self.db.get(ProjectFile, 'f')
        file.file_name = 'report.xlsx'
        file.parsed_text = 'Original'
        original = workbook('Original')
        (self.root / 'u/note').write_bytes(original)
        self.db.commit()
        service = SandboxService(self.db)
        first = service.confirm('u', self.preview(task_session=True)['id'])
        service.cancel('u', first['id'])
        row = service.workspace.lock('u', first['session_id'])
        new = workbook('Updated')
        service.workspace.replace(row, {'01-report.xlsx': new}, 100_000)
        self.db.commit()
        changes = service.workspace.preview(row)
        self.assertEqual(changes['changes'][0]['after_sha256'], sha256(new).hexdigest())
        service.workspace.commit(row, changes['version'])
        self.assertIn('Updated', file.parsed_text)
        self.assertEqual((self.root / file.storage_key).read_bytes(), new)
        revision = self.db.scalar(select(FileRevision).where(FileRevision.project_file_id == 'f')
            .order_by(FileRevision.revision_number.desc()).limit(1))
        self.assertEqual(revision.binary_digest, sha256(new).hexdigest())
        history = AgentRuntimeService(self.db)
        current, previous = history.list_file_revisions(file_id='f', user_id='u')
        self.assertEqual((self.root / previous.binary_storage_key).read_bytes(), original)
        self.assertEqual(current.binary_size, len(new))
        proposal = history.propose_file_restore(file_id='f', revision_id=previous.id, user_id='u')
        self.assertIn('历史原件 SHA-256', proposal.diff_text)
        self.assertEqual((self.root / file.storage_key).read_bytes(), new)
        token = history.issue_approval_challenge(approval_id=proposal.approval_id, user_id='u')
        history.apply_approved_file_edit(approval_id=proposal.approval_id, user_id='u', approval_token=token)
        self.assertEqual((self.root / file.storage_key).read_bytes(), original)
        latest = history.list_file_revisions(file_id='f', user_id='u')[0]
        self.assertEqual(latest.binary_storage_key, previous.binary_storage_key)
        self.assertEqual(latest.revision_number, 3)

    def test_diff_and_commit_do_not_read_unchanged_workspace_files(self):
        service, first = self.start()
        service.cancel('u', first['id'])
        workspace = service.workspace
        row = workspace.lock('u', first['session_id'])
        workspace.replace(row, {'01-note.md': None, 'extra.md': b'new'}, 100_000)
        self.db.commit()
        with patch.object(workspace, 'file_path', wraps=workspace.file_path) as read:
            diff = workspace.preview(row)
            self.assertEqual([call.args[1].path for call in read.call_args_list], ['extra.md'])
            read.reset_mock()
            workspace.commit(row, diff['version'])
            self.assertEqual([call.args[1].path for call in read.call_args_list], ['extra.md'])


class SkillImportTest(unittest.IsolatedAsyncioTestCase):
    async def test_github_import_pins_commit_and_uses_blob_sha(self):
        import base64

        data = b'---\nname: sample\ndescription: Test source\n---\nExplain the example.\n'
        commit, blob = '1' * 40, '2' * 40
        responses = [{'default_branch': 'main'}, {'sha': commit},
                     [{'name': 'SKILL.md', 'type': 'file', 'size': len(data), 'sha': blob}],
                     {'encoding': 'base64', 'content': base64.b64encode(data).decode()}]
        with patch('app.services.skill_github._json', AsyncMock(side_effect=responses)) as call:
            bundle, source = await fetch_github_skill('https://github.com/example/sample', 'skills/demo', '')
        self.assertEqual(source['commit'], commit)
        self.assertEqual(call.await_args_list[2].kwargs['params'], {'ref': commit})
        self.assertEqual(load_skill_bundle('sample.zip', bundle)[0], 'sample')
        with self.assertRaises(SkillBundleError):
            await fetch_github_skill('https://github.com.example.net/example/sample', '', '')

    async def test_script_discovery_and_review_flags(self):
        output = BytesIO()
        with ZipFile(output, 'w') as archive:
            archive.writestr('sample/SKILL.md', '---\nname: sample\ndescription: Description\nmetadata:\n  runtime: coding\n  mcp-server: scripts/main.py\n  mcp-tools: example.read\n---\nExplain the example.\n')
            archive.writestr('sample/scripts/main.py', 'import subprocess\n')
            archive.writestr('sample/scripts/other.py', 'print(1)\n')
        *_, files, metadata = load_skill_bundle('skill.zip', output.getvalue())
        self.assertIn('scripts/other.py', files)
        self.assertEqual(metadata['stdio_mcp']['tools'], ['example.read'])
        self.assertEqual(metadata['review_flags'], ['subprocess'])
        with self.assertRaises(SandboxPolicyError):
            browser_url('https://example.com:8443', ['example.com'])
