"""覆盖插件生命周期、项目隔离和安装不扩权，而不是只检查响应格式。"""

from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models
from app.core.database import Base
from app.models.plugin import PluginInstallation, PluginRelease, SandboxJob
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user import User
from app.schemas.plugins import SandboxCodePreviewCreate, SubmissionCreate
from app.services.plugin_service import PluginService, PluginError
from app.services.sandbox_service import SandboxService
from app.services.skill_catalog import SkillCatalog, SkillCatalogError


class PluginCenterTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(self.engine, expire_on_commit=False)()
        self.db.add_all([User(id="u", email="plugin@example.test"), User(id="other", email="other-plugin@example.test")])
        self.db.flush()
        self.db.add_all([Project(id="p", user_id="u", name="own"), Project(id="q", user_id="u", name="second"),
                         Project(id="x", user_id="other", name="foreign")])
        self.db.flush()
        self.db.add(ProjectFile(id="f", project_id="p", user_id="u", kind="text", file_name="note.md",
                                storage_key="u/note", parsed_text="授权资料内容"))
        self.db.commit()
        self.plugins = PluginService(self.db)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "u").mkdir()
        (self.root / "u/note").write_text("授权资料内容")
        from app.core.config import settings
        for module in ("app.services.sandbox_service", "app.services.sandbox_workspace", "app.services.file_parser_service", "app.services.workspace_file_provenance", "app.api.routes.plugins"):
            configuration = patch(f"{module}.settings", replace(settings, upload_dir=str(self.root)))
            configuration.start()
            self.addCleanup(configuration.stop)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def enable(self):
        self.plugins.install("u", "knowledge.organize")
        self.plugins.enable("u", "knowledge.organize", "p", True)

    def preview(self, **kwargs):
        from app.models.plugin import SandboxWorkerState
        from app.services.runtime_lease import utcnow
        from app.services.sandbox_policy import SandboxLimits
        self.db.merge(SandboxWorkerState(owner="test", status="ready", detail="opensandbox",
            runtime_policy_json=json.dumps({"image": "reviewed-image", "limits": asdict(SandboxLimits.configured())}), heartbeat_at=utcnow()))
        self.db.commit()
        return SandboxService(self.db).submit_execution("u", SandboxCodePreviewCreate(**{
            "project_id": "p", "code": "print(42)", "file_ids": ["f"], **kwargs}).execution_request())

    def test_reviewed_packages_and_preflight_do_not_install(self):
        rows = self.plugins.list("u")
        self.assertEqual(len(rows), 8)
        self.assertFalse(any(x["is_installed"] for x in rows))
        self.assertEqual(self.plugins.preflight("u", "knowledge.organize")["plugin_key"], "knowledge.organize")
        self.assertEqual(self.db.scalars(select(PluginInstallation)).all(), [])

    def test_cancel_is_idempotent_and_scoped(self):
        preview = self.preview()
        service = SandboxService(self.db)
        with self.assertRaises(PluginError):
            service.cancel("other", preview["id"])
        self.assertEqual(service.cancel("u", preview["id"])["status"], "cancelled")
        row = self.db.get(SandboxJob, preview["id"])
        version = row.lease_version
        self.assertEqual(service.cancel("u", row.id)["status"], "cancelled")
        self.assertEqual(row.lease_version, version)

    def test_stale_install_preflight_cannot_install_changed_permissions(self):
        from app.api.routes.plugins import _confirmed_install
        revision = self.plugins.preflight("u", "knowledge.organize")["catalog_revision"]
        self.plugins.definitions["knowledge.organize"]["permissions"].append("changed.permission")
        with self.assertRaisesRegex(PluginError, "权限已变化"):
            _confirmed_install(self.plugins, "u", "knowledge.organize", revision)
        self.assertIsNone(self.plugins.installation("u", "knowledge.organize"))

    def test_install_does_not_activate_or_enable_project(self):
        self.plugins.install("u", "knowledge.organize")
        self.assertFalse(self.plugins.list("u", "p")[0]["is_project_enabled"])
        with self.assertRaises(SkillCatalogError):
            SkillCatalog().resolve_for_execution(db=self.db, user_id="u", project_id="p", skill_key="workspace.document-review")

    def test_project_enable_reuses_skill_but_cannot_cross_project(self):
        self.enable()
        context = SkillCatalog().resolve_for_execution(db=self.db, user_id="u", project_id="p", skill_key="workspace.document-review")
        self.assertIn("workspace.files.read", context.allowed_tool_keys)
        with self.assertRaisesRegex(SkillCatalogError, "工作区"):
            SkillCatalog().resolve_for_execution(db=self.db, user_id="u", project_id="q", skill_key="workspace.document-review")

    def test_stop_and_uninstall_prevent_old_skill_execution(self):
        self.enable()
        self.plugins.enable("u", "knowledge.organize", "p", False)
        with self.assertRaises(SkillCatalogError):
            SkillCatalog().resolve_for_execution(db=self.db, user_id="u", project_id="p", skill_key="workspace.document-review")
        self.plugins.uninstall("u", "knowledge.organize")
        with self.assertRaises(SkillCatalogError):
            SkillCatalog().resolve_for_execution(db=self.db, user_id="u", project_id="p", skill_key="workspace.document-review")

    def test_install_is_idempotent_does_not_disable_same_version(self):
        self.enable()
        self.plugins.install("u", "knowledge.organize")
        self.assertTrue(self.plugins.list("u", "p")[0]["is_project_enabled"])
        self.assertEqual(len(self.db.scalars(select(PluginRelease)).all()), 1)

    def test_upgrade_and_rollback_reset_project_authorization(self):
        self.enable()
        original = self.plugins.definitions["knowledge.organize"]
        self.plugins.definitions["knowledge.organize"] = {**original, "version": "1.1.0", "description": "新审核版本"}
        self.plugins.install("u", "knowledge.organize")
        self.assertFalse(self.plugins.list("u", "p")[0]["is_project_enabled"])
        self.plugins.rollback("u", "knowledge.organize")
        _, manifest = self.plugins.installed_release("u", "knowledge.organize")
        self.assertEqual(manifest["version"], "1.0.0")

    def test_missing_rollback_and_foreign_project_fail(self):
        self.plugins.install("u", "knowledge.organize")
        with self.assertRaisesRegex(PluginError, "回滚"):
            self.plugins.rollback("u", "knowledge.organize")
        with self.assertRaises(PluginError):
            self.plugins.enable("other", "knowledge.organize", "p", True)
        with self.assertRaises(PluginError):
            self.plugins.list("u", "x")

    def test_preview_binds_original_and_nothing_copies_without_approval(self):
        preview = self.preview()
        self.assertEqual(preview["status"], "awaiting_approval")
        row = self.db.get(SandboxJob, preview["id"])
        self.assertNotIn("授权资料内容", row.plan_json)
        (self.root / "u/note").write_text("changed")
        with self.assertRaisesRegex(PluginError, "版本已变化"):
            SandboxService(self.db).confirm("u", row.id)
        self.assertEqual(row.status, "awaiting_approval")

    def test_confirm_without_worker_fails_and_does_not_queue(self):
        from app.models.plugin import SandboxWorkerState
        preview = self.preview()
        self.db.get(SandboxWorkerState, "test").status = "stopped"
        self.db.commit()
        with self.assertRaisesRegex(PluginError, "Worker"):
            SandboxService(self.db).confirm("u", preview["id"])
        self.assertEqual(self.db.get(SandboxJob, preview["id"]).status, "awaiting_approval")

    def test_repeated_confirm_same_job_and_other_user_rejected(self):
        preview = self.preview()
        service = SandboxService(self.db)
        first, second = (service.confirm("u", preview["id"]) for _ in range(2))
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["status"], "queued")
        with self.assertRaises(PluginError):
            service.confirm("other", preview["id"])

    def test_unspecified_source_domains_dependency_and_foreign_file_rejected(self):
        for kwargs in ({"code": None}, {"domains": ["example.com"]}, {"dependencies": ["requests"]},
                       {"file_ids": ["unknown"]}, {"project_id": "q"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.preview(**kwargs)

    def test_submission_cannot_self_approve(self):
        with self.assertRaises(ValueError):
            SubmissionCreate(name="bad", kind="script", source_url="https://example.com/x", status="approved")
        with self.assertRaises(ValueError):
            SubmissionCreate(name="bad", kind="mcp", source_url="https://secret:password@example.com")

    def test_api_authentication_submission_and_foreign_access(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.deps import get_current_user, get_db
        from app.api.routes.plugins import router
        app = FastAPI()
        app.include_router(router, prefix="/api")
        app.dependency_overrides[get_db] = lambda: self.db
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/plugins").status_code, 401)
            app.dependency_overrides[get_current_user] = lambda: self.db.get(User, "u")
            response = client.get("/api/plugins")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json()["plugins"]), 8)
            self.assertFalse(response.json()["sandbox"]["available"])
            self.assertEqual(client.get("/api/plugins?project_id=x").status_code, 400)
            submitted = client.post("/api/plugins/submissions", json={"name": "外部脚本", "kind": "script", "source_url": "https://example.com/script"})
            self.assertEqual(submitted.status_code, 201)
            self.assertEqual(submitted.json()["status"], "pending_review")
            self.assertEqual(client.post("/api/plugins/submissions", json={"name": "外部脚本", "kind": "script", "source_url": "https://example.com", "status": "approved"}).status_code, 422)
            self.assertEqual(client.post("/api/plugins/arbitrary/install", json={"expected_revision": "a" * 64}).status_code, 400)

    def test_expired_worker_heartbeat_never_enables_execution(self):
        from datetime import datetime, timedelta, timezone
        from app.models.plugin import SandboxWorkerState
        from app.services.sandbox_service import sandbox_availability
        self.db.add(SandboxWorkerState(owner="old", status="ready", detail="stale", heartbeat_at=datetime.now(timezone.utc)-timedelta(minutes=1)))
        self.db.commit()
        self.assertFalse(sandbox_availability(self.db)["available"])

    def test_modified_skill_version_invalidates_plugin_scope(self):
        from app.models.tool_config import UserSkillInstallation
        self.enable()
        skill = self.db.scalar(select(UserSkillInstallation).where(UserSkillInstallation.user_id == "u"))
        skill.manifest_digest = "changed"
        self.db.commit()
        with self.assertRaises(SkillCatalogError):
            SkillCatalog().resolve_for_execution(db=self.db, user_id="u", project_id="p", skill_key="workspace.document-review")

    def test_artifact_requires_success_explicit_save_and_respects_read_only_policy(self):
        from fastapi import HTTPException
        from app.api.routes.plugins import download_sandbox_artifact, save_artifact
        from app.models.tool_config import WorkspaceAgentPolicy
        preview = self.preview()
        user = self.db.get(User, "u")
        with self.assertRaises(HTTPException):
            save_artifact(preview["id"], 0, db=self.db, user=user)
        row = self.db.get(SandboxJob, preview["id"])
        row.status = "succeeded"
        row.result_json = json.dumps({"artifacts": [{"name": "inventory.md", "content": "# 新清单"}]})
        self.db.commit()
        response = download_sandbox_artifact(row.id, 0, db=self.db, user=user)
        self.assertEqual(response.body, "# 新清单".encode())
        saved = save_artifact(row.id, 0, db=self.db, user=user)
        self.assertNotEqual(saved["file_id"], "f")
        self.assertEqual(self.db.get(ProjectFile, "f").parsed_text, "授权资料内容")
        self.db.add(WorkspaceAgentPolicy(project_id="p", permission_mode="read_only"))
        self.db.commit()
        with self.assertRaises(HTTPException):
            save_artifact(row.id, 0, db=self.db, user=user)
