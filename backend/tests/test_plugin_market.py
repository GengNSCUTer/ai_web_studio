"""验证公开审核、撤回后的执行权限和私有导入作用域。"""

from dataclasses import asdict
from io import BytesIO
import json
import os
from zipfile import ZipFile
import unittest
from unittest.mock import patch

from app.models.plugin import SandboxWorkerState
from app.models.tool_config import McpServer, McpTool
from app.schemas.plugins import PluginManifestCreate, PluginReviewUpdate, SandboxCodePreviewCreate
from app.services.plugin_market import PluginMarket, PluginMarketError
from app.services.runtime_lease import utcnow
from app.services.sandbox_policy import SandboxLimits
from app.services.sandbox_service import SandboxService
from app.services.skill_catalog import SkillCatalog, SkillCatalogError
from backend.tests import test_plugin_center as fixture


def manifest(**kwargs):
    return PluginManifestCreate(**{"slug": "report-skill", "version": "1.0.0", "name": "报告助手",
        "visibility": "public", "kind": "skill", "description": "整理工作区文章", "instructions": "先读取资料",
        "output_contract": "结果包含摘要和证据", "tool_keys": ["workspace.files.read"], **kwargs})


class PluginMarketTest(unittest.TestCase):
    setUp = fixture.PluginCenterTest.setUp
    tearDown = fixture.PluginCenterTest.tearDown

    def skill_context(self, key, user="u", project="p"):
        return SkillCatalog().resolve_for_execution(db=self.db, user_id=user, project_id=project, skill_key=key)

    def test_public_release_review_revocation_and_installation(self):
        market = PluginMarket(self.db)
        release = market.submit("u", manifest())
        key = release["plugin_key"]
        approve = PluginReviewUpdate(decision="approve", reason="已核对只读能力")
        self.assertNotIn(key, market.visible("other"))
        with patch.dict(os.environ, {"AIWS_PLUGIN_REVIEWERS": "u,other"}):
            with self.assertRaises(PluginMarketError):
                market.review("u", release["id"], approve)
            market.review("other", release["id"], approve)
            self.assertIn(key, market.visible("other"))
            expected = self.plugins.preflight("u", key)["catalog_revision"]
            self.plugins.install("u", key, expected)
            with self.assertRaises(SkillCatalogError):
                self.skill_context(key)
            self.plugins.enable("u", key, "p", True)
            self.assertEqual(self.skill_context(key).allowed_tool_keys, ("workspace.files.read",))
            with self.assertRaises(SkillCatalogError):
                self.skill_context(key, project="q")
            market.review("other", release["id"], PluginReviewUpdate(decision="revoke", reason="停止发行"))
        self.assertNotIn(key, market.visible("other"))
        with self.assertRaises(SkillCatalogError):
            self.skill_context(key)
        self.plugins.uninstall("u", key)

    def test_private_skill_has_no_tools_and_is_account_scoped(self):
        market = PluginMarket(self.db)
        entry = market.submit("u", manifest(visibility="private", tool_keys=[]))
        key = entry["plugin_key"]
        self.assertIsNone(self.plugins.available_manifest("other", key))
        self.plugins.install("u", key)
        self.plugins.enable("u", key, "p", True)
        self.assertEqual(self.skill_context(key).allowed_tool_keys, ())
        self.assertEqual(self.skill_context(key).source_kind, "market_private")
        with self.assertRaises(PluginMarketError):
            market.submit("u", manifest(visibility="private", slug="extra-skill"))

    def test_long_skill_instructions_are_reviewable_and_installed_as_a_resource(self):
        market = PluginMarket(self.db)
        instructions = ("长说明应保留在审核资源中。\n" * 2_000).strip()
        content = f"---\nname: long-skill\ndescription: 使用分页读取说明\n---\n{instructions}".encode()
        release = market.submit_bundle("u", "SKILL.md", content, version="1", visibility="private")
        self.assertEqual(market.review_resource("u", release["id"], "SKILL.md"), instructions)
        with patch.dict(os.environ, {"AIWS_PLUGIN_REVIEWERS": "other"}):
            market.review("other", release["id"], PluginReviewUpdate(decision="approve", reason="已核对"))
        key = release["plugin_key"]
        self.plugins.install("u", key)
        self.plugins.enable("u", key, "p", True)
        self.assertIn("skills.resources.read", self.skill_context(key).allowed_tool_keys)

    def test_mcp_import_is_private_and_fails_on_configuration_change(self):
        server = McpServer(id="m", user_id="u", project_id="p", name="MCP", server_key="lookup", url="https://example.test/mcp")
        tool = McpTool(id="t", server_id="m", raw_name="read", tool_key="lookup.read", display_name="Read",
            read_only=True, risk_reviewed=True, is_enabled=True, onboarding_config_digest="config-1",
            onboarding_contract_digest="rule-1")
        self.db.add_all([server, tool]); self.db.commit()
        market = PluginMarket(self.db)
        payload = manifest(kind="mcp", visibility="private", tool_keys=["lookup.read"])
        with self.assertRaises(PluginMarketError):
            market.submit("u", payload)
        # 已审核合同的验签与远程来源校验有现有专门回归；这里检验安装钉住其版本。
        with patch("app.services.tools.catalog.ToolCatalog._is_mcp_tool_onboarding_approved", return_value=True):
            entry = market.submit("u", payload)
            row = market.active("u", entry["plugin_key"])
            self.assertTrue(market.capabilities_current("u", row))
            self.assertFalse(market.capabilities_current("other", row))
            tool.onboarding_config_digest = "config-2"
            self.db.commit()
            self.assertFalse(market.capabilities_current("u", row))

    def test_bundle_requires_independent_review_then_binds_python_script(self):
        bundle = BytesIO()
        with ZipFile(bundle, "w") as archive:
            archive.writestr("audit-skill/SKILL.md", "---\nname: audit-skill\ndescription: 整理已授权的资料\n---\n按当前任务分析。")
            archive.writestr("audit-skill/references/read.md", "证据来源")
            archive.writestr("audit-skill/scripts/run.py", "print(123)")
        market = PluginMarket(self.db)
        entry = market.submit_bundle("u", "audit-skill.zip", bundle.getvalue(), version="1.0.0", visibility="private")
        key = entry["plugin_key"]
        self.assertEqual(entry["status"], "pending_review")
        self.assertIsNone(market.active("u", key))
        self.db.add(SandboxWorkerState(owner="worker", status="ready", detail="opensandbox",
            runtime_policy_json=json.dumps({"image": "image", "limits": asdict(SandboxLimits.configured())}), heartbeat_at=utcnow()))
        self.db.commit()
        with patch.dict(os.environ, {"AIWS_PLUGIN_REVIEWERS": "other"}):
            market.review("other", entry["id"], PluginReviewUpdate(decision="approve", reason="已核对脚本"))
            self.assertIsNone(market.active("other", key))
            self.plugins.install("u", key)
            self.plugins.enable("u", key, "p", True)
            self.assertIn("skills.resources.read", self.skill_context(key).allowed_tool_keys)
            service = SandboxService(self.db)
            job = service.submit_execution("u", SandboxCodePreviewCreate(project_id="p", skill_key=key, script_path="scripts/run.py").execution_request())
            self.assertEqual(job["code"], "print(123)")
            market.review("other", entry["id"], PluginReviewUpdate(decision="revoke", reason="撤回版本"))
            with self.assertRaisesRegex(ValueError, "撤回"):
                service.confirm("u", job["id"])

    def test_bundle_rejects_zip_traversal(self):
        bundle = BytesIO()
        with ZipFile(bundle, "w") as archive:
            archive.writestr("../SKILL.md", "---\nname: audit-skill\ndescription: Sample\n---\ntext")
        with self.assertRaisesRegex(ValueError, "非法路径"):
            PluginMarket(self.db).submit_bundle("u", "bad.zip", bundle.getvalue(), version="1", visibility="private")
