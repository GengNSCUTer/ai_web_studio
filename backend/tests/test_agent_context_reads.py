"""Auto 补查只接受当前选择、原文子问题和可复核的证据。"""

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.models.chat_run import ChatRun
from app.services.agent_graph.context_reads import ContextReader, available, request
from app.services.chat_context_readers import build_readers
from app.services.chat_tool_runtime import current_tool_persistence
from app.services.external_context_service import ExternalContextService
from app.services.knowledge_context_service import KnowledgeContextResult
from app.services.knowledge_read_runtime import KnowledgeScopeChanged
from app.services.research_scope import ResearchScope, current_scope
from app.services.tools.planner import PlannerRuntime
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.schemas import ExternalSource
from app.services.tools.validation import ToolSchemaValidationError
from backend.tests import test_chat_tool_recovery as recovery
from backend.tests.test_auto_agent import ScriptedModel


def source(key, body, log):
    return ExternalSource("knowledge", "knowledge_base", "私有文件名", body,
        citation_label="[KB1]", used_in_prompt=True, metadata={"knowledge_base_id": "private-base",
        "document_id": "d", "chunk_id": key, "retrieval_log_id": log})


def assembly(query):
    return SimpleNamespace(query=query, tool_run_mode="auto", history_mode="complete",
        knowledge_base_id="private-base", knowledge_base_ids=[], retrieval_log_ids=["a"],
        runtime=SimpleNamespace(budget=SimpleNamespace(max_total_chars=6000)),
        knowledge_context_result=KnowledgeContextResult(None, sources=[source("1", "Redis已有材料", "a")],
            retrieval_log_ids=["a"], bindings={"1": SimpleNamespace(parent_id=None, version=1)}))


class ContextReadTests(unittest.IsolatedAsyncioTestCase):
    setUp = recovery.ChatToolRecoveryTest.setUp
    tearDown = recovery.ChatToolRecoveryTest.tearDown
    create = recovery.ChatToolRecoveryTest.create
    call = recovery.ChatToolRecoveryTest.call
    fixture = recovery.ChatToolRecoveryTest.fixture
    expire_and_claim = recovery.ChatToolRecoveryTest.expire_and_claim

    async def run_context(self, task, persistence, model):
        token = current_tool_persistence.set(persistence)
        try:
            with self.sessions() as db:
                chat = db.get(ChatRun, persistence.claim.run_id)
                service = ExternalContextService(db=db, user_id="u", project_id="p", conversation_id="c",
                    assistant_message_id=chat.assistant_message_id, run_policy=resolve_tool_run_policy("auto"))
                service.context_readers = build_readers(task, db, "u")
                service.executor.research_scope = current_scope(db, "u", "p", chat.assistant_message_id)
                self.assertIsInstance(service.executor.research_scope, ResearchScope)
                service.planner.chat_provider = model
                service.planner.candidate_selector.semantic_retriever = None
                return await service.build_context(query=task.query, enabled=True, max_chars=6000, allow_external=False,
                    planner_runtime=PlannerRuntime("openai-compatible", "https://api.example.test/v1", None, "test"))
        finally:
            current_tool_persistence.reset(token)

    async def test_read_merge_and_recover(self):
        rid, _, persistence = self.fixture()
        task = assembly("仅用知识库对比Redis和Memcached")
        result = KnowledgeContextResult(None, sources=[source("1", "重复", "b"), source("2", "补充私有材料", "b")],
            retrieval_log_ids=["b"], bindings={"1": SimpleNamespace(parent_id=None, version=2), "2": SimpleNamespace(parent_id=None, version=3)})
        model = ScriptedModel({"action": "context", "resource": "knowledge", "focus": "Memcached"},
                              {"action": "finish"})
        with patch("app.services.chat_context_readers.KnowledgeContextService.build_context", return_value=result) as read, \
                patch("app.services.chat_context_readers.KnowledgeReview.verify", return_value=False):
            reply = await self.run_context(task, persistence, model)
            self.assertEqual(len(model.requests), 2, reply.diagnostics)
            self.assertEqual(reply.diagnostics["external_agent_terminal_reason"], "completed")
            self.assertEqual(model.requests[0]["tools"], [])
            self.assertIn("Redis已有材料", str(model.requests[0]))
            self.assertIn("补充私有材料", str(model.requests[1]))
            self.assertNotIn("private-base", str(model.requests))
            self.assertNotIn("私有文件名", str(model.requests))
            self.assertNotIn("补充私有材料", str(reply.details))
            read.assert_awaited_once_with(knowledge_base_id=None, knowledge_base_ids=["private-base"], query="Memcached")
            self.assertEqual(task.retrieval_log_ids, ["a", "b"])
            self.assertEqual(task.knowledge_context_result.bindings, {"1": SimpleNamespace(parent_id=None, version=1), "2": SimpleNamespace(parent_id=None, version=3)})
            self.assertIn("[KB2]", task.knowledge_context_result.context_text)
            self.assertEqual(reply.diagnostics["external_tool_run_budget"]["tool_calls_used"], 1)
            next_worker = self.expire_and_claim(rid)
            resumed = assembly(task.query)
            await self.run_context(resumed, next_worker, ScriptedModel())
            self.assertEqual(read.await_count, 2)
            self.assertEqual(next_worker.attempts_used(), 2)
            self.assertIn("补充私有材料", resumed.knowledge_context_result.context_text)
            withdrawn = assembly(task.query)
            with patch("app.services.chat_context_readers.KnowledgeReview.verify", side_effect=KnowledgeScopeChanged):
                final = await self.run_context(withdrawn, next_worker, ScriptedModel())
            self.assertEqual(final.diagnostics["external_agent_terminal_reason"], "context_read_empty")
            self.assertIsNone(withdrawn.knowledge_context_result.context_text)
            self.assertEqual(final.diagnostics["external_tool_run_budget"]["tool_calls_used"], 3)

    async def test_timeout_is_not_evidence(self):
        _, _, persistence = self.fixture()
        task = assembly("仅用知识库分别核验 Redis 和 Memcached")
        model = ScriptedModel({"action": "context", "resource": "knowledge", "focus": "Redis"},
                              {"action": "finish"})
        with patch("app.services.chat_context_readers.KnowledgeContextService.build_context",
                   side_effect=TimeoutError), patch("app.services.chat_context_readers.KnowledgeReview.verify",
                   return_value=False):
            reply = await self.run_context(task, persistence, model)
        self.assertEqual(reply.diagnostics["external_agent_terminal_reason"], "context_read_empty")
        self.assertEqual(model.requests[-1]["context_reads"][0]["added"], 0)
        self.assertNotEqual(model.requests[-1]["progress"]["progress_signal"], "new_evidence")

    async def test_mixed_task_can_finish_without_repeating_invisible_knowledge(self):
        _, _, persistence = self.fixture()
        task = assembly("读取工作区文件 notes.txt，按知识库中的单价核算金额。")
        model = ScriptedModel({"action": "finish"}, {"action": "clarify"})
        with patch("app.services.chat_context_readers.KnowledgeReview.verify", return_value=False):
            await self.run_context(task, persistence, model)
        self.assertIn("不向规划器展示知识正文", model.calls[0]["messages"][0]["content"])
        self.assertNotIn("已有材料", str(model.requests))

    async def test_empty_supplement_keeps_prior_candidates_and_corrects_duplicate(self):
        _, _, persistence = self.fixture()
        task = assembly("参考知识库中的 Redis，核对工作区文件。")
        check = {"action": "context", "resource": "knowledge", "focus": "Redis"}
        model = ScriptedModel(check, check, {"action": "finish"})
        with patch("app.services.chat_context_readers.KnowledgeReview.verify", return_value=False), patch(
                "app.services.chat_context_readers.KnowledgeContextService.build_context",
                return_value=KnowledgeContextResult(context_text=None)) as lookup:
            await self.run_context(task, persistence, model)
        self.assertEqual(lookup.await_count, 1)
        self.assertIn("新增 0 不等于总命中 0", model.requests[1]["context_hint"])
        self.assertIn("已有候选", model.requests[1]["context_hint"])
        self.assertIn("不同子问题", model.requests[2]["correction"])
        self.assertNotIn("已有材料", str(model.requests))

    async def test_mixed_rechecks_without_sending_text(self):
        _, _, persistence = self.fixture()
        task = assembly("对比Redis和Memcached，参考资料")
        model = ScriptedModel({"action": "finish"})
        with patch("app.services.chat_context_readers.KnowledgeReview.verify", return_value=False) as check:
            await self.run_context(task, persistence, model)
            check.assert_awaited()
        self.assertNotIn("已有材料", str(model.requests))
        self.assertIn("not_matched", str(model.requests))
        with self.sessions() as db, patch("app.services.chat_context_readers.KnowledgeReview.verify",
                side_effect=KnowledgeScopeChanged):
            self.assertEqual(await build_readers(task, db, "u")["knowledge"].preview(True), {"status": "unavailable"})

    async def test_scope_and_focus(self):
        query = "查知识库对比Redis和Memcached"
        reader = ContextReader("补查", AsyncMock())
        service = SimpleNamespace(context_readers={"knowledge": reader}, executor=SimpleNamespace())
        context = SimpleNamespace(query=query, service=service)
        row = request(context, {}, "knowledge", "Redis")
        for resource, text in (("unknown", "Redis"), ("knowledge", "其他资料"), ("knowledge", query),
                               ("knowledge", "Redis")):
            with self.assertRaises(ToolSchemaValidationError):
                request(context, {"context_reads": [row]}, resource, text)
        service.executor.research_scope = ResearchScope(team_mode=True)
        self.assertEqual(set(available(context, {})), {"knowledge"})
        context.team_member = object()
        self.assertFalse(available(context, {}))
        context.team_member = None
        for scope in (ResearchScope(task_id="task"), ResearchScope(handoff_id="id")):
            service.executor.research_scope = scope
            self.assertFalse(available(context, {}))
        with self.sessions() as db:
            for prefix in ("不要联网", "禁止工具", "不要再检索", "不要补查"):
                self.assertFalse(build_readers(assembly(prefix + query), db, "u"))
        reader.read.assert_not_called()

    async def test_memory_adds_only_current_local_facts_and_drops_revoked(self):
        from app.models.user_memory import UserMemory
        from app.models.user_setting import UserSetting
        from app.services.memory_retrieval_service import MemoryRetrievalResult

        self.fixture()
        task = assembly("请结合旅行计划和雪山度假给我建议")
        task.project_id = "p"
        task.memory_bundle = MemoryRetrievalResult(diagnostics={"read_decision": "relevant"})
        task.memory_read_settings = SimpleNamespace(memory_max_chars=800, memory_enabled=True)
        with self.sessions() as db:
            db.add(UserSetting(user_id="u", memory_enabled=True))
            for user, content in (("u", "我喜欢去雪山度假"), ("v", "跨账号雪山度假")):
                db.add(UserMemory(id="m" + user, user_id=user, memory_type="fact", title="旅行", content=content))
            db.commit()
            readers = build_readers(task, db, "u")
            with patch("app.services.knowledge_index_service.KnowledgeEmbeddingService.embed_texts") as embed:
                self.assertEqual(await readers["memory"].read("雪山度假"), 1)
                self.assertEqual(await readers["memory"].read("雪山度假"), 0)
                embed.assert_not_called()
            self.assertIn("雪山度假", task.memory_bundle.context_text)
            self.assertNotIn("跨账号", task.memory_bundle.context_text)
            self.assertNotIn("雪山度假", readers["memory"].description)
            db.get(UserMemory, "mu").is_enabled = False
            db.commit()
            task.memory_bundle.recheck_for_prompt(db, user_id="u", project_id="p")
            self.assertIsNone(task.memory_bundle.context_text)
            task.query = "这次不要使用之前的记忆，帮我分析一下"
            self.assertNotIn("memory", build_readers(task, db, "u"))
            task.query = "请结合旅行计划和雪山度假给我建议"
            for decision in ("disabled", "behavior_only", "skipped"):
                task.memory_bundle.diagnostics["read_decision"] = decision
                self.assertNotIn("memory", build_readers(task, db, "u"))

    async def test_methods_resolve_only_named_versions_and_never_grant_scope(self):
        from app.services.skill_catalog import SkillCatalog
        from app.services.chat_context_readers import method_guard
        from fastapi import HTTPException

        self.fixture()
        keys = ["workspace.document-review", "knowledge.technical-docs"]
        task = assembly("结合 " + " 和 ".join(keys) + " 的方法")
        task.reference_methods = []
        task.project_id = "p"
        task.skill_context = None
        with self.sessions() as db:
            catalog = SkillCatalog()
            for key in keys:
                catalog.install_or_update(db=db, user_id="u", skill_key=key, is_enabled=True)
            task.method_terms = {}
            self.assertIsNone(catalog.match_installed(db=db, user_id="u", project_id="p", query=task.query,
                                                      method_terms=task.method_terms))
            reader = build_readers(task, db, "u")["skill"]
            self.assertFalse(reader.accepts("unlisted"))
            self.assertEqual(await reader.read(keys[0]), 1)
            self.assertEqual(await reader.read(keys[0]), 0)
            self.assertIsNone(task.skill_context)
            method = task.reference_methods[0]
            self.assertNotIn(method.planner_instructions[0], reader.description)
            guard = method_guard(task, db, "u", None)
            await guard()
            catalog.install_or_update(db=db, user_id="u", skill_key=keys[0], is_enabled=False)
            with self.assertRaises(HTTPException):
                await guard()
            for deny in ("不用技能", "禁止参考任何说明", "no skills", "do not use skills"):
                task.query = deny + " " + keys[1]
                task.method_terms = {}
                catalog.match_installed(db=db, user_id="u", project_id="p", query=task.query, method_terms=task.method_terms)
                self.assertFalse(task.method_terms)
                self.assertNotIn("skill", build_readers(task, db, "u"))
