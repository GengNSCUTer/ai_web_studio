"""部署级只读插件的发现、授权和 Worker 接管。只使用临时安装目录和 SQLite。"""

from dataclasses import replace
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.core.config import Settings
from app.models.tool_config import WorkspaceToolSetting
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.tool_invocation_runtime import InvocationRuntimeError
from app.services.tools import runtime_codec
from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.catalog import ToolCatalog
from app.services.tools.executor import ToolExecutor
from app.services.tools.schemas import HostAccess, PlannedToolCall, tool_execution_snapshot
from app.services.tools.selector import ToolCandidateSelector
from app.services.tools.statistics_plugin import statistics_plugin
from app.services.tools.trusted_plugins import load_plugins
from backend.tests import test_chat_tool_recovery as recovery

KEY = "statistics.describe"
QUERY = "不要联网，计算这组数的平均数和中位数"


def configured(names="statistics"):
    with patch.dict(os.environ, AIWS_TRUSTED_TOOL_PLUGINS=names):
        return patch("app.services.tools.catalog.settings", Settings())


def sample_plugin():
    plugin = statistics_plugin()
    tool = replace(plugin.definitions[0], tool_key="sample.describe", adapter_type="sample")
    return replace(plugin, name="sample", definitions=(tool,))


def stats_call():
    return PlannedToolCall("call", KEY, "statistics", "calculation", "描述统计", 1, "计算", {"values": [1, 2, 6]})


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        load_plugins.cache_clear()
        self.addCleanup(load_plugins.cache_clear)

    def test_disabled_does_not_discover_and_preserves_existing_tools(self):
        with configured(""), patch("importlib.metadata.entry_points") as discover:
            catalog = ToolCatalog()
            self.assertIsNone(catalog.get_or_none(KEY))
            discover.assert_not_called()
        with configured():
            fresh = ToolCatalog()
            for tool in catalog.list_definitions():
                self.assertEqual(tool_execution_snapshot(tool), tool_execution_snapshot(fresh.get(tool.tool_key)))
            self.assertNotIn("plugin_identity", fresh.get(KEY).to_public_dict())

    async def test_installed_package_allowlist_and_isolation(self):
        with TemporaryDirectory() as directory, patch.object(sys, "path", [directory, *sys.path]), configured("sample"):
            dist = Path(directory, "example-1.0.dist-info")
            dist.mkdir()
            (dist / "METADATA").write_text("Name: example\nVersion: 1.0\n")
            (dist / "entry_points.txt").write_text(
                "[aiws.tools]\nsample = backend.tests.test_trusted_tool_plugins:sample_plugin\n"
                "unapproved = missing_module:factory\n[other.group]\nsample = missing_module:factory\n")
            catalog = ToolCatalog()
            self.assertIsNone(catalog.get_or_none(KEY))
            installed = catalog.get("sample.describe")
            self.assertIs(installed.host_access, HostAccess.LOCAL_READ)
            runner = ToolAdapterRunner()
            executor = ToolExecutor(catalog=catalog, adapter_runner=runner, original_task=QUERY)
            ToolExecutor(catalog=catalog, adapter_runner=runner)
            child = executor.for_task(None)
            installed.input_schema.clear()
            self.assertIn("required", child.catalog.get("sample.describe").input_schema)
            self.assertIn("required", ToolCatalog().get("sample.describe").input_schema)
            result, _ = await child.execute(replace(stats_call(), tool_key="sample.describe"))
            self.assertEqual(result.status, "success")
            self.assertEqual(result.sources[0].metadata["mean"], 3)

    def test_invalid_config_and_ambiguous_or_missing_package(self):
        with patch("importlib.metadata.entry_points", return_value=[]) as discover:
            for invalid in ["a.b:factory", "a/b", "a,a", "a,", "*"]:
                with configured(invalid), self.assertRaisesRegex(ValueError, "AIWS_TRUSTED_TOOL_PLUGINS"):
                    ToolCatalog()
            with configured("mcp_http"), self.assertRaisesRegex(ValueError, "保留适配器"):
                ToolCatalog()
            discover.assert_not_called()
            with configured("missing"), self.assertRaisesRegex(ValueError, "未安装"):
                ToolCatalog()
            entry = Mock()
            entry.name = "sample"
            discover.return_value = [entry, entry]
            with configured("sample"), self.assertRaisesRegex(ValueError, "重名"):
                ToolCatalog()
            entry.load.assert_not_called()

    def test_rejects_unsafe_or_malformed_plugins_and_conflicts(self):
        plugin = sample_plugin()
        tool = plugin.definitions[0]
        invalid = [None, replace(plugin, name="other"), replace(plugin, version=""), replace(plugin, handler=print),
                   replace(plugin, definitions=()), replace(plugin, timeout_s=0)]
        for change in (dict(read_only=False), dict(adapter_type="mcp_http"), dict(external_network_side_effect=True),
                       dict(requires_sandbox_worker=True), dict(risk_level="high"), dict(adapter={"auth_type": "bearer"}),
                       dict(source_type="mcp"), dict(tool_key="workspace.files.list"), dict(input_schema={}),
                       dict(tool_key="x" * 129), dict(enabled_by_default="false"), dict(when_to_use=[None]),
                       dict(input_schema={**tool.input_schema, "properties": {"values": True}}),
                       dict(input_schema={**tool.input_schema, "required": True})):
            invalid.append(replace(plugin, definitions=(replace(tool, **change),)))
        with configured("sample"), patch("importlib.metadata.entry_points") as discover:
            entry = Mock()
            entry.name = "sample"
            discover.return_value = [entry]
            for item in invalid:
                load_plugins.cache_clear()
                entry.load.return_value = lambda: item
                with self.subTest(item=item), self.assertRaisesRegex(ValueError, "sample"):
                    ToolCatalog()
            load_plugins.cache_clear()
            entry.load.return_value = sample_plugin
            with patch.object(ToolCatalog, "_load_db_mcp_definitions", return_value={tool.tool_key: tool}):
                with self.assertRaisesRegex(ValueError, "已存在"):
                    ToolCatalog(db=Mock(), user_id="u")

    async def test_local_provider_cannot_receive_existing_credential(self):
        plugin = sample_plugin()
        tool = replace(plugin.definitions[0], provider="amap")
        handler = AsyncMock(wraps=plugin.handler)
        entry = Mock()
        entry.name = plugin.name
        entry.load.return_value = lambda: replace(plugin, definitions=(tool,), handler=handler)
        with configured("sample"), patch("importlib.metadata.entry_points", return_value=[entry]):
            executor = ToolExecutor(original_task=QUERY)
            call = replace(stats_call(), tool_key=tool.tool_key, provider=tool.provider)
            with patch.object(executor.credential_resolver, "resolve", return_value=Mock(api_key="fake")) as resolve:
                self.assertEqual((await executor.execute(call))[0].status, "success")
                resolve.assert_not_called()
            self.assertIsNone(handler.await_args.kwargs["api_key"])
            await executor.adapter_runner.run(definition=executor.catalog.get(tool.tool_key), call=call, api_key="fake")
            self.assertIsNone(handler.await_args.kwargs["api_key"])

    async def test_auto_observes_only_statistics_and_call_identity(self):
        from app.services.external_context_service import ExternalContextService
        from app.services.tools.planner import PlannerRuntime
        from app.services.tools.run_policy import resolve_tool_run_policy
        from backend.tests.test_auto_agent import ScriptedModel, plan_call

        with configured():
            service = ExternalContextService(run_policy=resolve_tool_run_policy("auto"))
            model = ScriptedModel(plan_call(KEY, stats_call().arguments), {"action": "finish"})
            service.planner.chat_provider = model
            result = await service.build_context(
                query="只用 statistics.describe 计算数列 [1, 2, 6] 的平均数和中位数。",
                enabled=True, max_chars=4000,
                planner_runtime=PlannerRuntime("openai-compatible", "https://api.example.test/v1", None, "test"),
            )
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "completed", result.notices)
        observation, = model.requests[1]["execution"]["observations"]
        self.assertEqual(observation["source_type"], "calculation")
        self.assertIsNone(observation["excerpt"])
        facts = dict(observation["metadata"])
        self.assertTrue(facts.pop("call_id"))
        self.assertEqual(facts.pop("tool_key"), KEY)
        self.assertEqual(facts, {"count": "3", "min": "1", "max": "6", "mean": "3", "median": "2"})

    async def test_argument_and_authorization_boundaries(self):
        with configured():
            executor = ToolExecutor(original_task=QUERY)
            for args in [{"values": values} for values in ([], [False], ["3"], [1] * 1025, [10**12 + 1],
                                                          [float("inf")], [float("nan")])] + [
                    {"values": [1], "plugin": "other"}]:
                result, _ = await executor.execute(replace(stats_call(), arguments=args))
                self.assertIn(result.status, {"error", "skipped"})
                self.assertFalse(result.sources)
            for task in (None, "不要调用 statistics.describe"):
                result, _ = await ToolExecutor(original_task=task).execute(stats_call())
                self.assertEqual(result.status, "skipped")


class PluginRecoveryTests(unittest.IsolatedAsyncioTestCase):
    setUp = recovery.ChatToolRecoveryTest.setUp
    tearDown = recovery.ChatToolRecoveryTest.tearDown
    fixture = recovery.ChatToolRecoveryTest.fixture
    create = recovery.ChatToolRecoveryTest.create
    call = recovery.ChatToolRecoveryTest.call
    expire_and_claim = recovery.ChatToolRecoveryTest.expire_and_claim

    async def test_candidate_execution_and_worker_recovery(self):
        self.addCleanup(load_plugins.cache_clear)
        with configured():
            rid, _, first = self.fixture()
            call = stats_call()
            with self.sessions() as db:
                catalog = ToolCatalog(db=db, user_id="u", project_id="p")
                selected, _ = ToolCandidateSelector(catalog).select(query=QUERY, enabled=True)
                self.assertIn(KEY, [item.tool_key for item in selected])
                executor = ToolExecutor(db=db, user_id="u", project_id="p", catalog=catalog, original_task=QUERY)
                child = executor.for_task(db)
                reply = await first.checkpoint_reply(child.execute, call, expected=executor, round_index=1)
                stored = runtime_codec.dumps(reply)
            second = self.expire_and_claim(rid)
            load_plugins.cache_clear()
            with self.sessions() as db:
                scoped = executor.for_task(db)
                result, _ = second.read_checkpoint_reply(scoped, call, runtime_codec.loads(stored), 1)
                self.assertEqual(result.status, "success")
                source = result.sources[0]
                self.assertEqual(source.source_type, "calculation")
                self.assertEqual((source.metadata["mean"], source.metadata["median"]), (3, 2))
                with configured(""), self.assertRaises(InvocationRuntimeError):
                    second.read_checkpoint_reply(scoped, call, runtime_codec.loads(stored), 1)
                upgraded = replace(statistics_plugin(), version="2.0.0")
                with patch("app.services.tools.trusted_plugins.load_plugins", return_value=(upgraded,)):
                    with self.assertRaises(InvocationRuntimeError) as raised:
                        second.read_checkpoint_reply(scoped, call, runtime_codec.loads(stored), 1)
                    self.assertEqual(raised.exception.code, "tool_snapshot_mismatch")
                db.add(WorkspaceToolSetting(project_id="p", tool_key=KEY, is_enabled=False))
                db.commit()
                selected, _ = ToolCandidateSelector(scoped.for_task(db).catalog).select(query=QUERY, enabled=True)
                self.assertNotIn(KEY, [item.tool_key for item in selected])
                self.assertEqual((await scoped.execute(call))[0].status, "skipped")
                with self.assertRaises(ChatToolStateUnavailable):
                    second.read_checkpoint_reply(scoped, call, runtime_codec.loads(stored), 1)
