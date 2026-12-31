"""双语检索的缓存、并发、租约与真实父运行预算。仅使用模拟模型。"""

import asyncio
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from cachetools import TTLCache

from app.core.config import Settings
from app.models.chat_run import ChatRun
from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.models.user_setting import UserSetting
from app.repositories.knowledge_repo import KnowledgeBaseRepository, KnowledgeChunkRepository
from app.services.branch_service import BranchBudgetExceeded
from app.services.chat_provider_service import ChatProviderService
from app.services.chat_run_service import ChatClaim, ChatLeaseLost
from app.services.chat_tool_runtime import ChatToolPersistence, ChatToolStateUnavailable, current_tool_persistence
from app.services.knowledge_context_service import KnowledgeContextService
from app.services.knowledge_query_expansion import KnowledgeQueryExpansionService as Expansion
from app.services.knowledge_retrieval_pipeline import KnowledgeRetrievalPipeline
from backend.tests.test_branch_service import BranchFixture, unit


TRANSLATION = '{"english_query":"budget"}'
QUERY = "预算"
CHARGE = "app.services.chat_tool_runtime.charge_auxiliary_request"


class ExpansionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(provider_type="openai-compatible", api_base_url="https://mock.invalid/V1",
                                   ollama_base_url="", default_model="test")
        self.settings = SimpleNamespace(get_or_create_user_settings=lambda uid: self.cfg,
                                        resolve_provider_api_key=Mock(return_value="private-a"))
        self.model = self.enterContext(patch.object(ChatProviderService, "complete_chat", return_value=TRANSLATION))
        self.charge = self.enterContext(patch(CHARGE, new_callable=AsyncMock))
        self.enterContext(patch.object(Expansion, "cache", TTLCache(maxsize=Expansion.cache.maxsize,
            ttl=Expansion.cache.ttl, timer=lambda: self.clock)))
        self.clock = 0

    def tearDown(self):
        self.assertFalse(Expansion._pending)

    async def ask(self, user="owner"):
        return await Expansion(self.settings).expand(user_id=user, query=QUERY)

    async def test_expansion_default_and_explicit_pipeline_settings(self):
        for enabled, override, expected in ((None, None, "none"), ("true", None, "query"),
                                           ("true", "none", "none"), ("false", "both", "both")):
            with patch.dict(os.environ):
                if enabled is None:
                    os.environ.pop("KNOWLEDGE_QUERY_EXPANSION_ENABLED", None)
                else:
                    os.environ["KNOWLEDGE_QUERY_EXPANSION_ENABLED"] = enabled
                with patch("app.services.knowledge_retrieval_pipeline.settings", Settings()):
                    pipeline = KnowledgeRetrievalPipeline(chunk_repo=Mock(), setting_service=self.settings,
                                                          enhancement=override)
            self.assertEqual(pipeline.enhancement, expected)
            pipeline._retrieve_lexical_results = AsyncMock(return_value=[])
            base = SimpleNamespace(retrieval_mode="lexical", rerank_enabled=False, active_index_generation="one")
            await pipeline.retrieve_async(user_id="owner", knowledge_base=base, query=QUERY, top_k=2, skip_rerank=True)
            expanded = expected in ("query", "both")
            self.assertEqual(pipeline._retrieve_lexical_results.await_args.kwargs["query"],
                             "预算\nbudget" if expanded else QUERY)
            self.assertEqual(self.model.await_count, int(expanded))
            self.model.reset_mock()
            Expansion.cache.clear()

    async def test_eight_readers_share_one_request_until_expiry(self):
        answers = await asyncio.gather(*(self.ask() for _ in range(8)))
        self.assertEqual(set(answers), {("预算\nbudget", "translated")})
        self.assertEqual(Expansion.cache.maxsize, 256)
        self.clock = 1799
        self.assertEqual((await self.ask())[1], "cached")
        self.model.assert_awaited_once()
        self.charge.assert_awaited_once()
        self.clock = 1800
        self.assertEqual((await self.ask())[1], "translated")
        self.assertEqual(self.model.await_count, 2)

    async def test_configuration_user_and_key_rotation_never_share_translations(self):
        await self.ask()
        await self.ask("other")
        self.settings.resolve_provider_api_key.return_value = "private-b"
        await self.ask()
        self.cfg.default_model = "other"
        await self.ask()
        self.cfg.provider_type = "vllm"
        await self.ask()
        self.cfg.api_base_url = "https://mock.invalid/v1"
        await self.ask()
        self.cfg.api_base_url += "?secret=private-url"
        await self.ask()
        self.assertEqual(self.model.await_count, 7)
        self.assertNotIn("private-", repr(list(Expansion.cache)))
        self.assertTrue(all(isinstance(value, str) for value in Expansion.cache.values()))

    async def test_bad_endpoint_never_resolves_key_or_charges(self):
        for url in ("", "relative/path", "ftp://mock.invalid", "https://mock.invalid:bad"):
            self.cfg.api_base_url = url
            self.assertEqual(await self.ask(), (QUERY, "fallback"))
        self.settings.resolve_provider_api_key.assert_not_called()
        self.model.assert_not_awaited()
        self.charge.assert_not_awaited()

    async def test_failure_never_fills_the_cache(self):
        self.model.side_effect = [TimeoutError(), "invalid", TRANSLATION]
        for status in ("fallback", "invalid_output", "translated"):
            group = await asyncio.gather(self.ask(), self.ask())
            self.assertEqual([item[1] for item in group], [status, status])
        self.assertEqual(self.charge.await_count, 3)

    async def test_budget_authorization_and_lease_loss_stop_all_waiters(self):
        for failure in (BranchBudgetExceeded, ChatToolStateUnavailable, ChatLeaseLost):
            async def denied():
                await asyncio.sleep(0)
                raise failure()
            self.charge.side_effect = denied
            group = await asyncio.gather(self.ask(), self.ask(), return_exceptions=True)
            expected = asyncio.CancelledError if failure is ChatLeaseLost else failure
            self.assertTrue(all(isinstance(error, expected) for error in group), group)
        self.model.assert_not_awaited()
        self.assertFalse(Expansion.cache)

    async def test_aborted_parent_closes_other_library_before_returning(self):
        class Pipeline(KnowledgeRetrievalPipeline):
            async def retrieve_async(self, **kwargs):
                if kwargs["knowledge_base"].id == "first":
                    await started.wait()
                    return await super().retrieve_async(**kwargs)
                try:
                    started.set()
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    stopped.set()

        def base(key, uid):
            return SimpleNamespace(id=key, active_index_generation="one", retrieval_top_k=1,
                                   rerank_enabled=False, max_context_chunks=1)

        pipeline = Pipeline(chunk_repo=Mock(), setting_service=self.settings, enhancement="query")
        service = KnowledgeContextService(db=Mock(), user_id="owner", index_service=pipeline)
        with patch.object(KnowledgeBaseRepository, "get_by_user", side_effect=base), \
                patch.object(KnowledgeChunkRepository, "count_by_knowledge_base", return_value=1):
            for failure in (BranchBudgetExceeded, ChatToolStateUnavailable, ChatLeaseLost):
                started, stopped = asyncio.Event(), asyncio.Event()
                self.charge.side_effect = failure
                with self.assertRaises(failure):
                    await asyncio.wait_for(service.build_context(
                        knowledge_base_id=None, knowledge_base_ids=["first", "second"], query=QUERY), 2)
                self.assertTrue(stopped.is_set())
        self.model.assert_not_awaited()

    async def start(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return TRANSLATION

        self.model.side_effect = blocked
        leader = asyncio.create_task(self.ask())
        await asyncio.wait_for(entered.wait(), 2)
        return leader, release

    async def test_waiter_cancellation_does_not_stop_shared_work(self):
        leader, release = await self.start()
        follower = asyncio.create_task(self.ask())
        other = asyncio.create_task(self.ask())
        await asyncio.sleep(0)
        follower.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await follower
        release.set()
        self.assertEqual(await leader, await other)
        self.model.assert_awaited_once()

    async def test_leader_cancellation_releases_waiters_and_allows_retry(self):
        leader, _ = await self.start()
        other = asyncio.create_task(self.ask())
        await asyncio.sleep(0)
        leader.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await leader
        self.assertEqual(await asyncio.wait_for(other, 2), (QUERY, "fallback"))
        self.model.side_effect = None
        self.assertEqual((await self.ask())[1], "translated")

    async def test_other_loops_and_new_leases_do_not_await_old_requests(self):
        for mode in ("loop", "lease"):
            Expansion.cache.clear()
            token = current_tool_persistence.set(SimpleNamespace(claim=ChatClaim("run", "worker", 1)))
            try:
                leader, release = await self.start()
                self.model.side_effect = None
                if mode == "lease":
                    current_tool_persistence.set(SimpleNamespace(claim=ChatClaim("run", "worker", 2)))
                    other = self.ask()
                else:
                    other = asyncio.to_thread(lambda: asyncio.run(self.ask()))
                self.assertEqual((await asyncio.wait_for(other, 2))[1], "translated")
                release.set()
                await leader
            finally:
                current_tool_persistence.reset(token)


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL")
class MultiLibraryTests(BranchFixture):
    database = unit.PostgresScheduleTests.database

    def test_real_parallel_budget_and_frozen_settings_across_libraries(self):
        self.addCleanup(Expansion.cache.clear)
        Expansion.cache.clear()
        ids = ["k1", "k2"]
        with self.sessions.begin() as db:
            db.add(UserSetting(user_id=self.uid, provider_type="openai-compatible", default_model="test",
                               api_base_url="https://mock.invalid/v1"))
            for key in ids:
                base = KnowledgeBase(id=key, user_id=self.uid, name=key, retrieval_mode="lexical", rerank_enabled=False)
                doc = KnowledgeDocument(knowledge_base=base, user_id=self.uid, file_name=key, storage_key=key)
                db.add(KnowledgeChunk(document=doc, user_id=self.uid, knowledge_base_id=key, chunk_index=0, vector_id=1,
                                      content="预算", content_hash="test", char_count=2, token_estimate=2))
        runtime = ChatToolPersistence(self.sessions, self.create_parallel())
        runtime.parallel = True
        token = current_tool_persistence.set(runtime)
        self.addCleanup(current_tool_persistence.reset, token)
        with self.sessions() as db, patch.object(ChatProviderService, "complete_chat", return_value=TRANSLATION) as call, \
                patch.object(KnowledgeRetrievalPipeline, "_retrieve_lexical_results", return_value=[]) as search:
            for enabled, calls in (("false", 0), ("true", 1), ("true", 1), ("false", 1)):
                with patch.dict(os.environ, KNOWLEDGE_QUERY_EXPANSION_ENABLED=enabled), \
                        patch("app.services.knowledge_retrieval_pipeline.settings", Settings()):
                    result = asyncio.run(KnowledgeContextService(db=db, user_id=self.uid).build_context(
                        knowledge_base_id=None, knowledge_base_ids=ids, query=QUERY))
                    self.assertEqual(len(result.retrieval_log_ids), 2, result.notices)
                    self.assertEqual(call.await_count, calls)
            queries = [c.kwargs["query"] for c in search.await_args_list]
            self.assertEqual(queries, [QUERY] * 2 + ["预算\nbudget"] * 4 + [QUERY] * 2)
            self.assertEqual(db.get(ChatRun, self.key).branch_requests, 1)
        self.assertFalse(Expansion._pending)

    def test_vector_round_sharing_legacy_version_and_library_timeouts(self):
        """真实 pgvector 召回、日志及锁定复核，仅模拟向量模型。"""
        from app.services.knowledge_index_service import KnowledgeEmbeddingService
        from app.services.knowledge_read_runtime import FrozenReadSettings, KnowledgeReview, KnowledgeScopeChanged
        from app.services.knowledge_vector_search import CURRENT_EMBEDDING_VERSION

        ids = ["a", "b", "c"]
        with self.sessions.begin() as db:
            db.add(UserSetting(user_id=self.uid, knowledge_embedding_base_url="https://mock.invalid/v1"))
            db.add(KnowledgeBase(id="empty", user_id=self.uid, name="empty"))
            for key in ids:
                model = dict(embedding_provider="siliconflow", embedding_model="mock", embedding_dimensions=3)
                base = KnowledgeBase(id=key, user_id=self.uid, name=key, rerank_enabled=False, **model)
                doc = KnowledgeDocument(id=key, knowledge_base=base, user_id=self.uid, file_name=key,
                                        storage_key=key, index_status="indexed", document_version=4)
                db.add(KnowledgeChunk(id=key, document=doc, user_id=self.uid, knowledge_base_id=key,
                    chunk_index=0, vector_id=1, content="测试材料", content_hash="test", char_count=4,
                    token_estimate=4, embedding=[1., 0., 0.], embedding_version=CURRENT_EMBEDDING_VERSION, **model))

        def retrieve(keys):
            with self.sessions() as db:
                return asyncio.run(KnowledgeContextService(db=db, user_id=self.uid).build_context(
                    knowledge_base_id=None, knowledge_base_ids=keys, query="question"))

        with patch.object(KnowledgeEmbeddingService, "embed_texts", return_value=[[1., 0., 0.]]) as embed:
            for n in (1, 3, 3):
                with patch("app.services.knowledge_context_service.FrozenReadSettings", wraps=FrozenReadSettings) as load:
                    result = retrieve(ids[:n])
                    load.assert_called_once()
                    self.assertEqual(load.call_args.args[1], self.uid)
                self.assertEqual(len(result.sources), n, result.notices)
                embed.assert_awaited_once()
                embed.reset_mock()
                self.assertTrue(all(binding.version == 4 for binding in result.bindings.values()))
                self.assertTrue(all("document_version" not in source.metadata for source in result.sources))
            with patch("app.services.knowledge_context_service.FrozenReadSettings") as load:
                self.assertFalse(retrieve(["missing", "empty"]).sources)
                load.assert_not_called()

                def fail_once(service, user_id):
                    if load.call_count == 1:
                        raise TimeoutError()
                    return FrozenReadSettings(service, user_id)

                load.side_effect = fail_once
                partial = retrieve(ids)
                self.assertEqual(load.call_count, 2)
                self.assertEqual(len(partial.sources), 2, partial.notices)
                self.assertEqual(partial.diagnostics["knowledge_retrieval_error"], 1)
            with self.sessions.begin() as db:
                review = KnowledgeReview(db.get_bind(), self.uid, [s.to_public_dict() for s in result.sources],
                                         result.bindings, citation_only=False)
                self.assertFalse(review.check(db, lock=True))
                db.get(KnowledgeDocument, "c").document_version += 1
            with self.sessions() as db, self.assertRaises(KnowledgeScopeChanged):
                review.check(db, lock=True)

            for repo, method in ((KnowledgeBaseRepository, "get_by_user"),
                                 (KnowledgeChunkRepository, "count_by_knowledge_base")):
                original = getattr(repo, method)

                def slow(instance, base_id, *args, **kwargs):
                    if base_id == "b":
                        raise TimeoutError("private-timeout")
                    return original(instance, base_id, *args, **kwargs)

                with patch.object(repo, method, slow):
                    result = retrieve(ids)
                    self.assertEqual({s.metadata["knowledge_base_id"] for s in result.sources}, {"a", "c"})
                    self.assertEqual(result.diagnostics["knowledge_retrieval_error"], 1)
                    self.assertIn("超时", str(result.notices))
                    self.assertNotIn("private-timeout", str(result.notices))
                    self.assertFalse(retrieve(["b"]).sources)
                for failure in (BranchBudgetExceeded, ChatToolStateUnavailable, ChatLeaseLost):
                    with patch.object(repo, method, side_effect=failure), self.assertRaises(
                            asyncio.CancelledError if failure is ChatLeaseLost else failure):
                        retrieve(ids)


class QueryEmbeddingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.services.knowledge_retrieval_pipeline import QueryEmbeddings
        self.shared = QueryEmbeddings()
        self.addAsyncCleanup(self.shared.close)
        self.service = SimpleNamespace(embed_texts=AsyncMock(return_value=[[1.]]), setting_service=SimpleNamespace(
            knowledge_keys={"embedding": "secret-key"}, config=SimpleNamespace(
                knowledge_embedding_base_url="https://mock.invalid/v1")))
        self.base = SimpleNamespace(embedding_provider="siliconflow", embedding_dimensions=1, embedding_model="mock")

    async def ask(self, user="owner", query="question"):
        return await self.shared.get(self.service, user, self.base, query)

    async def test_sharing_dimensions_and_actual_expanded_text(self):
        values = await asyncio.gather(*(self.ask() for _ in range(3)))
        values[0].clear()
        self.assertEqual(values[1], [1.])
        self.service.embed_texts.assert_awaited_once()
        await self.ask(query="question\n扩展")
        await self.ask(user="other")
        self.base.embedding_model = "other"
        await self.ask()
        self.base.embedding_dimensions = 2
        await self.ask()
        self.base.embedding_provider = "openai-compatible"
        await self.ask()
        self.service.setting_service.knowledge_keys["embedding"] = "new-secret-key"
        await self.ask()
        self.service.setting_service.config.knowledge_embedding_base_url += "/new"
        await self.ask()
        self.assertEqual(self.service.embed_texts.await_count, 8)
        self.assertNotIn("secret-key", repr(list(self.shared.tasks)))

    async def test_waiter_cancellation_failure_and_round_cleanup(self):
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def slow(**kwargs):
            started.set()
            try:
                await release.wait()
                return [[1.]]
            finally:
                finished.set()

        self.service.embed_texts.side_effect = slow
        first = asyncio.create_task(self.ask())
        second = asyncio.create_task(self.ask())
        await started.wait()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        self.assertEqual(await second, [1.])
        self.service.embed_texts.assert_awaited_once()
        self.service.embed_texts.side_effect = TimeoutError()
        errors = await asyncio.gather(*(self.ask(query="failed") for _ in range(3)), return_exceptions=True)
        self.assertTrue(all(isinstance(err, TimeoutError) for err in errors))
        self.assertEqual(self.service.embed_texts.await_count, 2)
        self.service.embed_texts.side_effect = slow
        for event in (started, release, finished):
            event.clear()
        pending = asyncio.create_task(self.ask(query="pending"))
        await started.wait()
        await self.shared.close()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(finished.is_set())
        self.assertFalse(self.shared.tasks)
