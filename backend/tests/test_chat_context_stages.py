"""验证上下文阶段、取消和请求隔离。"""

import asyncio
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.services.chat_context_assembly_service import ChatContextAssemblyService, published_chat_sources
from app.services.chat_assembly_runtime import ChatAssemblyRuntime
from app.services.tools.schemas import ExternalContextResult, ExternalSource


class StageService(ChatContextAssemblyService):
    def __init__(self):
        self.thread = threading.get_ident()
        self.calls = []

    def mark(self, name):
        assert threading.get_ident() == self.thread, "共享Session步骤不能被送到线程池"
        self.calls.append(name)

    def snapshot(self, assembly):
        self.mark("snapshot")

    async def summary_preflight(self, assembly):
        self.mark("summary_preflight")

    async def retrieve_memory(self, assembly):
        self.mark("memory")
        assembly.memory_bundle = SimpleNamespace(count=0)

    async def execute_tools(self, assembly):
        self.mark("tools")
        assembly.external_context_result = SimpleNamespace(sources=[])

    async def retrieve_knowledge(self, assembly):
        self.mark("rag")
        assembly.knowledge_context_result = SimpleNamespace(sources=[])

    async def refresh_summary(self, assembly):
        self.mark("summary")

    async def govern_prompt(self, assembly):
        self.mark("govern")
        assembly.governed_context = SimpleNamespace(
            stats=SimpleNamespace(total_tokens_estimate=30), final_source_map={"[KB1]": {}}
        )

    def finalize_context(self, assembly):
        self.mark("ready")
        return SimpleNamespace(context_details={}, context_stats={})


def assembly():
    return ChatAssemblyRuntime(None, [], None, None, None, False, None, False)


class ChatContextStagesTest(unittest.IsolatedAsyncioTestCase):
    def test_download_remains_available_after_its_citation_is_trimmed(self):
        artifact = ExternalSource("agent_artifact_file", "agent_runtime", "结果.md", "已生成文件",
            citation_label="[T9]", metadata={"artifact_id": "file-1", "tool_key": "agent.artifacts.render"})
        citation = {"source_type": "knowledge", "citation_label": "[KB1]", "used_in_prompt": True}
        sources = published_chat_sources({"[KB1]": citation}, [artifact, artifact])
        self.assertEqual(len(sources), 2)
        self.assertEqual(sources[1]["metadata"]["artifact_id"], "file-1")
        self.assertIsNone(sources[1]["citation_label"])
        self.assertFalse(sources[1]["used_in_prompt"])
        self.assertEqual(published_chat_sources({"[T9]": artifact.to_public_dict()}, [artifact]),
                         [artifact.to_public_dict()])

    async def test_auto_reports_only_selected_knowledge_candidate_status_to_planner(self):
        service = ChatContextAssemblyService(db=None, user_id="u", conversation_repo=None, message_service=None,
                                             tool_trace_repo=Mock())
        hit = ExternalSource("knowledge", "knowledge_base", "私有文件名", "候选正文", metadata={"query": "内部检索词"})
        for mode, single, multiple, sources, expected in (
            ("auto", "private-base", [], [hit], "取得候选片段，尚未核验"),
            ("auto", None, ["private-base"], [], "未取得候选片段"),
            ("auto", None, [], [hit], None),
            ("auto", " ", [" "], [], None),
            ("quick_chat", "private-base", [], [hit], None),
        ):
            with self.subTest(mode=mode, single=single, multiple=multiple):
                runtime = SimpleNamespace(provider_type="test", base_url="", provider_api_key=None, resolved_model="test",
                    budget=SimpleNamespace(model_context_window=8192, max_total_tokens=7168, reserved_output_tokens=1024,
                                           max_total_chars=32000, model_output_token_limit=1024))
                state = ChatAssemblyRuntime(SimpleNamespace(id="c"), [], SimpleNamespace(id="u"),
                    SimpleNamespace(id="a"), runtime, False, None, False, knowledge_base_id=single,
                    knowledge_base_ids=multiple, tool_run_mode=mode, query="搜索工作区文件，结合知识库回答",
                    knowledge_context_result=SimpleNamespace(sources=sources, context_text="私有原文"),
                    system_prompt="不得外发")
                build = AsyncMock(return_value=ExternalContextResult(None, [], [], {}, {}))
                with patch("app.services.chat_context_assembly_service.ExternalContextService",
                           return_value=SimpleNamespace(build_context=build)):
                    await service.execute_tools(state)
                options = build.await_args.kwargs
                planner = options["planner_runtime"]
                protected = json.loads(planner.constraints)
                self.assertEqual(protected.pop("system_prompt"), "不得外发")
                if not expected:
                    self.assertEqual(protected, {})
                    continue
                self.assertFalse(options["allow_external"])
                self.assertEqual(set(protected), {"knowledge_retrieval"})
                self.assertIn(expected, protected["knowledge_retrieval"])
                self.assertIn("不能补查知识库", protected["knowledge_retrieval"])
                self.assertIn("最终保留", protected["knowledge_retrieval"])
                for private in ("私有文件名", "候选正文", "内部检索词", "private-base", "私有原文"):
                    self.assertNotIn(private, planner.constraints)

    async def test_actual_context_stages_run_once_on_same_thread(self):
        service = StageService()
        result = await service.assemble(assembly())
        self.assertEqual(service.calls, ["snapshot", "summary_preflight", "memory", "rag", "tools", "summary", "govern", "ready"])
        self.assertEqual(result.context_details["context_phases"],
                         ["snapshot", "summary_preflight", "memory", "rag", "tools", "summary", "govern", "context_ready"])

    async def test_context_error_does_not_replay_tools_or_enter_later_nodes(self):
        service = StageService()
        service.retrieve_knowledge = AsyncMock(side_effect=RuntimeError("controlled"))
        with self.assertRaisesRegex(RuntimeError, "controlled"):
            await service.assemble(assembly())
        self.assertEqual(service.calls, ["snapshot", "summary_preflight", "memory"])

    async def test_summary_preflight_block_prevents_retrieval_tools_and_prompt(self):
        from app.services.conversation_summary_service import SummaryRebuildRequired

        service = StageService()
        service.summary_preflight = AsyncMock(side_effect=SummaryRebuildRequired())
        with self.assertRaises(SummaryRebuildRequired):
            await service.assemble(assembly())
        self.assertEqual(service.calls, ["snapshot"])

    async def test_independent_retrievals_overlap_and_failure_cancels_sibling(self):
        service = StageService()
        memory_started, memory_closed = asyncio.Event(), asyncio.Event()

        async def memory(_):
            try:
                memory_started.set()
                await asyncio.Event().wait()
            finally:
                memory_closed.set()

        async def knowledge(_):
            await memory_started.wait()
            raise RuntimeError("controlled")

        service.retrieve_memory, service.retrieve_knowledge = memory, knowledge
        with self.assertRaisesRegex(RuntimeError, "controlled"):
            await asyncio.wait_for(service.assemble(assembly()), 2)
        self.assertTrue(memory_closed.is_set())
        self.assertEqual(service.calls, ["snapshot", "summary_preflight"])

    async def test_context_instances_never_share_phases(self):
        first, second = assembly(), assembly()
        await asyncio.gather(StageService().assemble(first), StageService().assemble(second))
        self.assertEqual(first.phases, second.phases)
        self.assertIsNot(first.phases, second.phases)
