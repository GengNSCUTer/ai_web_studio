"""在隔离项目里检查授权范围、文档版本与任务回执。"""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.core.config import settings
from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.models.plugin import SandboxJob
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceAgentPolicy, WorkspaceToolSetting
from app.models.user_memory import UserMemory
from app.services.document_delivery_service import DocumentDeliveryService
from app.services.personal_tools import execute_tool, validate_resources
from app.services.runtime_lease import utcnow
from app.services.tools.schemas import ExternalSource
from backend.tests import test_plugin_center as fixtures


class PersonalTools(unittest.TestCase):
    tearDown = fixtures.PluginCenterTest.tearDown

    def setUp(self):
        fixtures.PluginCenterTest.setUp(self)
        for module in ("personal_tools", "document_delivery_service"):
            config = patch(f"app.services.{module}.settings", replace(settings, upload_dir=str(self.root)))
            config.start()
            self.addCleanup(config.stop)
        self.task = SimpleNamespace(id="t", user_id="u", project_id="p", file_ids=["f"], urls=[],
                                    report_file_id="f", goal="整理资料")
        self.run = SimpleNamespace(id="r", task_id="t", user_id="u", calls={})

    def call(self, group, action, **args):
        return execute_tool(self.db, task=self.task, run=self.run, group="studio_" + group,
                            action=action, arguments=args, call_id="c")

    def test_scope_and_redaction(self):
        for project, files, urls in [("q", ["f"], []), ("x", [], []), ("p", [], ["http://127.0.0.1"])]:
            with self.assertRaises(ValueError):
                validate_resources(self.db, user_id="u", project_id=project, file_ids=files, urls=urls,
                                   report_file_id=None)
        self.task.report_file_id = None
        self.task.file_ids = []
        self.assertEqual(self.call("project", "list_files")["data"]["files"], [])
        self.assertEqual(self.call("project", "read_file", file_id="f")["status"], "denied")
        self.task.file_ids = ["f"]
        self.db.get(ProjectFile, "f").parsed_text = None
        self.db.flush()
        self.assertEqual(self.call("project", "read_file", file_id="f")["status"], "denied")
        self.db.get(ProjectFile, "f").parsed_text = "api_key=really-private-value"
        self.db.flush()
        self.assertNotIn("really-private-value", str(self.call("project", "read_file", file_id="f")))
        self.db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        self.db.flush()
        self.assertEqual(self.call("project", "read_file", file_id="f")["status"], "denied")

    def test_document_cas_and_download(self):
        read = self.call("project", "read_file", file_id="f")
        args = dict(content="## 新报告", expected_revision_id=read["data"]["revision_id"])
        self.assertEqual(self.call("document", "update_report", **args)["status"], "denied")
        self.run.calls["read"] = dict(group="studio_project", action="read_file", arguments={"file_id": "f"}, result=read)
        policy = WorkspaceAgentPolicy(project_id="p", permission_mode="read_only")
        self.db.add(policy)
        self.db.flush()
        self.assertEqual(self.call("document", "update_report", **args)["status"], "denied")
        policy.permission_mode = "ask"
        self.db.flush()
        same = self.call("document", "update_report", **{**args, "content": "授权资料内容"})
        self.assertEqual(same["data"]["revision_id"], args["expected_revision_id"])
        with patch("app.services.personal_tools.FileParserService.parse_file", return_value="回读不符"):
            with self.assertRaises(RuntimeError):
                self.call("document", "update_report", **args)
        self.assertEqual(self.db.get(ProjectFile, "f").storage_key, "u/note")
        written = self.call("document", "update_report", **args)
        self.assertEqual(written["status"], "ok", written)
        self.assertNotEqual(written["data"]["revision_id"], args["expected_revision_id"])
        self.assertEqual(self.call("document", "update_report", **args)["status"], "denied")
        row, path = DocumentDeliveryService(self.db).resolve_download_path(user_id="u", project_id="p", file_id="f")
        self.assertEqual((row.parsed_text, path.read_text()), ("## 新报告", "## 新报告"))
        self.db.rollback()
        self.assertEqual(self.db.get(ProjectFile, "f").storage_key, "u/note")

    def test_original_changed_redacted_or_truncated_is_never_overwritten(self):
        for original, parsed in [("原件", "仅预览"), ("a" * 65000, "a" * 65000),
                                 ("api_key=really-private-value", "api_key=really-private-value")]:
            (self.root / "u/note").write_text(original)
            self.db.get(ProjectFile, "f").parsed_text = parsed
            self.db.flush()
            read = self.call("project", "read_file", file_id="f")
            self.run.calls["read"] = dict(group="studio_project", action="read_file",
                                          arguments={"file_id": "f"}, result=read)
            write = self.call("document", "update_report", content="覆盖",
                              expected_revision_id=read["data"]["revision_id"])
            self.assertEqual(write["status"], "denied")
            self.assertEqual(self.db.get(ProjectFile, "f").storage_key, "u/note")

    @patch.dict("os.environ", AIWS_LEGACY_EXECUTION="0")
    def test_disabling_blocks_tool_dispatch(self):
        self.assertEqual(self.call("document", "update_report", file_id="f")["message"], "旧执行服务已停用")

    @patch.dict("os.environ", AIWS_PERSONAL_USER_ID="u")
    def test_sandbox_job_bound_to_run(self):
        fixtures.PluginCenterTest.preview(self)
        self.assertEqual(self.call("sandbox", "run_code", file_ids=["other"], code="print(1)")["status"], "denied")
        with patch.object(self.db, "commit", side_effect=AssertionError):
            queued = self.call("sandbox", "run_code", file_ids=["f"], code="print(1)")
        self.assertEqual(queued["status"], "waiting", queued)
        job = queued["data"]["job_id"]
        self.assertEqual(self.call("sandbox", "status", job_id=job)["status"], "denied")
        self.run.calls["c"] = dict(group="studio_sandbox", action="run_code", result=queued)
        self.assertEqual(self.call("sandbox", "status", job_id=job)["status"], "waiting")
        row = self.db.get(SandboxJob, job)
        row.status, row.result_json = "succeeded", '{"stdout":"1"}'
        self.db.flush()
        self.assertEqual(self.call("sandbox", "status", job_id=job)["data"]["stdout"], "1")

    def test_memory_expiry_and_project(self):
        for i, kw in enumerate([{}, {"project_id": "q"}, {"is_enabled": False},
                                {"status": "revoked"}, {"source":"auto_confirmed"}, {"expires_at": utcnow() - timedelta(hours=1)}]):
            self.db.add(UserMemory(user_id="u", title="资料", content=str(i), **kw))
        self.db.flush()
        self.assertEqual(self.call("memory", "search", query="资料")["data"]["matches"],
                         [{"title": "资料", "content": "0"}])

    @patch("app.services.personal_tools.FrozenReadSettings")
    def test_knowledge_only_active_generation(self, _settings):
        self.db.add(KnowledgeBase(id="b", user_id="u", project_id="p", name="库"))
        self.db.add(KnowledgeDocument(id="d", knowledge_base_id="b", user_id="u", project_id="p",
                                      file_name="资料", storage_key="u/note", index_status="indexed"))
        self.db.flush()
        for gen in ("legacy", "old"):
            self.db.add(KnowledgeChunk(id=gen, user_id="u", document_id="d", knowledge_base_id="b", chunk_index=1,
                                       index_generation=gen, vector_id=1, content="资料", content_hash="x",
                                       char_count=2, token_estimate=2))
        self.db.commit()
        self.assertEqual(self.call("knowledge","search",query="资料")["data"]["knowledge_bases"][0]["id"], "b")
        with patch("app.services.personal_tools.KnowledgeRetrievalPipeline.retrieve", side_effect=TimeoutError):
            result = self.call("knowledge", "search", query="资料", knowledge_base_id="b")
            self.assertEqual(result["data"]["mode"], "keyword_fallback")
            self.assertEqual(len(result["data"]["matches"]), 1)
        hits = [SimpleNamespace(chunk=SimpleNamespace(id=gen)) for gen in ("old", "legacy")]
        with patch("app.services.personal_tools.KnowledgeRetrievalPipeline.retrieve", return_value=hits):
            result = self.call("knowledge", "search", query="语义近似", knowledge_base_id="b")
            self.assertEqual(result["data"]["mode"], "index")
            self.assertEqual([m["chunk_id"] for m in result["data"]["matches"]], ["legacy"])
        self.db.get(KnowledgeBase, "b").project_id = "q"
        self.db.commit()
        self.assertEqual(self.call("knowledge", "search", query="资料", knowledge_base_id="b")["status"], "denied")

    def test_fetch_only_exact_url(self):
        url = "https://example.org/data"
        self.task.urls = [url]
        source = ExternalSource(source_type="web", provider="exa", title="资料", display_text="公开信息", url=url)
        with patch("app.services.tools.adapters.ToolAdapterRunner.run", new=AsyncMock(return_value=([source], {}))) as adapter:
            self.assertEqual(self.call("web", "fetch", url=url + "x")["status"], "denied")
            adapter.assert_not_called()
            response = self.call("web", "fetch", url=url)
            self.assertEqual(response["status"], "ok", response)
            self.assertEqual(adapter.await_args.kwargs["call"].arguments["urls"], [url])
            source.url = "https://example.org/other"
            self.assertEqual(self.call("web", "fetch", url=url)["status"], "error")
            source.url, source.display_text = url, " "
            self.assertEqual(self.call("web", "fetch", url=url)["status"], "error")
