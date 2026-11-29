"""验证公开审核、撤回后的执行权限和私有导入作用域。"""

import os
import unittest
from unittest.mock import patch

from app.models.plugin import SandboxWorkerState
from app.models.tool_config import McpServer, McpTool
from app.schemas.plugins import PluginManifestCreate, PluginReviewUpdate, SandboxCodePreviewCreate
from app.services.plugin_market import PluginMarket, PluginMarketError
from app.services.runtime_lease import utcnow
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

    def test_new_plan_prefers_ready_docker_and_keeps_original_backend(self):
        self.db.add(SandboxWorkerState(owner="bwrap", status="ready", detail="bubblewrap/seccomp; python-stdlib",
            heartbeat_at=utcnow()))
        self.db.commit()
        service = SandboxService(self.db)
        payload = SandboxCodePreviewCreate(project_id="p", code="print(2+3)")
        old = service.preview_code("u", payload)
        self.db.add(SandboxWorkerState(owner="docker", status="ready", detail="rootless/seccomp; python-stdlib",
            heartbeat_at=utcnow()))
        self.db.commit()
        new = service.preview_code("u", payload)
        self.assertEqual(old["runtime"]["backend"], "bubblewrap")
        self.assertEqual(new["runtime"]["backend"], "docker")
        self.assertEqual(service.confirm("u", old["id"])["runtime"]["backend"], "bubblewrap")
        self.assertEqual(service.confirm("u", new["id"])["status"], "queued")
