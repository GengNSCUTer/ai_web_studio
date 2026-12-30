from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

from app.models.knowledge import KnowledgeBase
from app.repositories.knowledge_repo import KnowledgeChunkRepository
from app.services.knowledge_index_service import (
    KnowledgeEmbeddingService,
    LexicalSearchHit,
    LexicalChunkSnapshot,
    KnowledgeLexicalStore,
    KnowledgeRerankService,
    RetrievalResult,
)
from app.services.knowledge_error import (
    KnowledgeRetrievalUnavailableError,
    classify_knowledge_error,
)
from app.services.knowledge_vector_search import (
    KnowledgeVectorSearch,
    PgvectorKnowledgeVectorSearch,
)
from app.services.setting_service import SettingService
from app.services.knowledge_query_expansion import KnowledgeQueryExpansionService
from app.services.knowledge_search_text import retrieval_text
from app.core.config import settings
from app.services.knowledge_read_runtime import run_knowledge_db
from app.services.knowledge_relevance import SEMANTIC_PROFILES


@dataclass(frozen=True)
class KnowledgeRetrievalFilter:
    document_ids: list[str] = field(default_factory=list)
    file_types: list[str] = field(default_factory=list)
    page_start: int | None = None
    page_end: int | None = None
    section_query: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(
            self.document_ids
            or self.file_types
            or self.page_start is not None
            or self.page_end is not None
            or self.section_query
        )

    def to_public_dict(self) -> dict[str, object]:
        return {
            "document_ids": self.document_ids,
            "file_types": self.file_types,
            "page_start": self.page_start,
            "page_end": self.page_end,
            "section_query": self.section_query,
            "enabled": self.enabled,
        }


class QueryEmbeddings:
    """一个 build_context 独占。不同库共用同一请求，单库超时不取消其他等待者。"""

    def __init__(self):
        self.tasks = {}

    async def get(self, service, user_id, base, query):
        from app.services.provider_client_pool import provider_cache_key

        frozen = service.setting_service
        url = frozen.config.knowledge_embedding_base_url
        if base.embedding_provider == "ollama":
            url = (url or settings.ollama_base_url).rstrip("/")
        endpoint = provider_cache_key("embedding", base.embedding_provider, url, frozen.knowledge_keys["embedding"])
        key = (user_id, endpoint, base.embedding_model, base.embedding_dimensions, query)
        if key not in self.tasks:
            self.tasks[key] = asyncio.create_task(service.embed_texts(
                user_id=user_id, knowledge_base=base, texts=[query]))
        return list((await asyncio.shield(self.tasks[key]))[0])

    async def close(self):
        tasks = tuple(self.tasks.values())
        self.tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class KnowledgeRetrievalPipeline:
    """Owns query-time retrieval orchestration.

    Index construction stays in KnowledgeIndexService; RAG-6 retrieval quality
    features should depend on this pipeline instead of growing the index service.
    """

    RRF_K = 60
    # 扩大的是精排输入，不增加最终注入段落；限制两路并集，避免请求成本无界增长。
    MAX_RERANK_CANDIDATES = 100

    def __init__(
        self,
        *,
        chunk_repo: KnowledgeChunkRepository,
        setting_service: SettingService,
        embedding_service: KnowledgeEmbeddingService | None = None,
        rerank_service: KnowledgeRerankService | None = None,
        vector_search: KnowledgeVectorSearch | None = None,
        lexical_store: KnowledgeLexicalStore | None = None,
        enhancement: str | None = None,
        query_embeddings: QueryEmbeddings | None = None,
    ) -> None:
        self.query_embeddings = query_embeddings
        self.chunk_repo = chunk_repo
        self.setting_service = setting_service
        self.embedding_service = embedding_service or KnowledgeEmbeddingService(setting_service)
        self.rerank_service = rerank_service or KnowledgeRerankService(setting_service)
        self.vector_search = vector_search or PgvectorKnowledgeVectorSearch(chunk_repo)
        db = getattr(chunk_repo, "db", None)
        bind = db.get_bind() if db is not None else None
        self.pg_bind = bind if bind is not None and bind.dialect.name == "postgresql" else None
        self.diagnostics: dict[str, int | str] = {}
        if enhancement is None:
            enhancement = "query" if settings.knowledge_query_expansion_enabled else "none"
        self.enhancement = enhancement
        self.lexical_store = lexical_store or KnowledgeLexicalStore(contextual=self.enhancement in {"context", "both"})
        self.query_expansion = KnowledgeQueryExpansionService(setting_service)

    async def _read(self, operation):
        if self.pg_bind is None:
            return operation(self.chunk_repo)
        return await run_knowledge_db(self.pg_bind, lambda db: operation(KnowledgeChunkRepository(db)))

    def retrieve(
        self,
        *,
        user_id: str,
        knowledge_base: KnowledgeBase,
        query: str,
        top_k: int,
        filters: KnowledgeRetrievalFilter | None = None,
    ) -> list[RetrievalResult]:
        return asyncio.run(
            self.retrieve_async(
                user_id=user_id,
                knowledge_base=knowledge_base,
                query=query,
                top_k=top_k,
                filters=filters,
            )
        )

    async def retrieve_async(
        self, *, user_id: str, knowledge_base: KnowledgeBase, query: str, top_k: int,
        filters: KnowledgeRetrievalFilter | None = None,
        evidence_limit: int | None = None,
        skip_rerank: bool = False,
    ) -> list[RetrievalResult]:
        self.diagnostics = {}
        results = await self._retrieve_async(user_id=user_id, knowledge_base=knowledge_base,
            query=query, top_k=top_k, filters=filters, evidence_limit=evidence_limit, skip_rerank=skip_rerank)
        pending = {}
        for result in results:
            index = result.metadata.get("parent_chunk_index")
            if result.metadata.get("chunk_mode") == "parent_child" and isinstance(index, int) and not result.metadata.get("parent_content"):
                chunk = result.chunk
                pending[(chunk.knowledge_base_id, chunk.document_id, chunk.index_generation, index)] = True
        if not pending:
            return results
        anchors = await self._read(lambda repo: repo.parent_anchors(user_id=user_id, keys=list(pending)))
        parents = {(c.knowledge_base_id, c.document_id, c.index_generation, c.chunk_index): c for c in anchors}
        hydrated = []
        for result in results:
            c = result.chunk
            key = (c.knowledge_base_id, c.document_id, c.index_generation, result.metadata.get("parent_chunk_index"))
            anchor = parents.get(key) if not result.metadata.get("parent_content") else None
            content = json.loads(anchor.metadata_json or "{}").get("parent_content") if anchor else None
            hydrated.append(replace(result, parent_anchor=anchor, metadata={**result.metadata, "parent_content": content})
                            if isinstance(content, str) and content.strip() else result)
        return hydrated

    async def _retrieve_async(
        self,
        *,
        user_id: str,
        knowledge_base: KnowledgeBase,
        query: str,
        top_k: int,
        filters: KnowledgeRetrievalFilter | None = None,
        evidence_limit: int | None = None,
        skip_rerank: bool = False,
    ) -> list[RetrievalResult]:
        filters = filters or KnowledgeRetrievalFilter()
        if self.enhancement in {"query", "both"}:
            query, _ = await self.query_expansion.expand(user_id=user_id, query=query)
        retrieval_mode = (knowledge_base.retrieval_mode or "vector").strip().lower()
        rerank_active = not skip_rerank and bool(knowledge_base.rerank_enabled and knowledge_base.rerank_top_n > 0)
        channel_top_k = top_k
        if rerank_active or evidence_limit is not None:
            channel_top_k = min(2 * max(top_k, evidence_limit or 0), self.MAX_RERANK_CANDIDATES // 2)
        index_generation = self._active_generation(knowledge_base)
        if retrieval_mode == "lexical":
            results = await self._retrieve_lexical_results(
                user_id=user_id,
                knowledge_base=knowledge_base,
                query=query,
                top_k=channel_top_k,
                filters=filters,
                index_generation=index_generation,
            )
            if skip_rerank:
                return results[:top_k]
            return await self._rerank_if_needed(
                user_id=user_id,
                knowledge_base=knowledge_base,
                query=query,
                results=results,
                result_limit=top_k,
                evidence_limit=evidence_limit,
            )
        if retrieval_mode == "hybrid":
            from app.services.branch_service import BranchBudgetExceeded
            from app.services.chat_tool_runtime import ChatToolStateUnavailable

            async def channel(operation):
                try:
                    return await operation, None
                except (BranchBudgetExceeded, ChatToolStateUnavailable):
                    raise
                except Exception as exc:
                    # 两路独立降级；取消属于控制信号，不转换为“检索失败”。
                    return [], classify_knowledge_error(exc)

            tasks = [asyncio.create_task(channel(operation)) for operation in (
                self._retrieve_vector_results(user_id=user_id, knowledge_base=knowledge_base,
                    query=query, top_k=channel_top_k, filters=filters, index_generation=index_generation),
                self._retrieve_lexical_results(user_id=user_id, knowledge_base=knowledge_base,
                    query=query, top_k=channel_top_k, filters=filters, index_generation=index_generation),
            )]
            try:
                (vector_results, vector_error_code), (lexical_results, lexical_error_code) = await asyncio.gather(*tasks)
            finally:
                # 一路被取消或调用方退出时，回收另一路协程，避免继续查询或回填结果。
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            self.diagnostics.update(vector_error_code=vector_error_code or "", lexical_error_code=lexical_error_code or "")
            results = self._fuse_rrf(
                vector_results=vector_results,
                lexical_results=lexical_results,
                top_k=self.MAX_RERANK_CANDIDATES if rerank_active or evidence_limit is not None else top_k,
                vector_error_code=vector_error_code,
                lexical_error_code=lexical_error_code,
            )
            if vector_error_code and lexical_error_code and not results:
                # Do not turn a two-channel outage into a misleading "no
                # relevant document" result.  Context/evaluation callers can
                # classify this stable error and close the request safely.
                raise KnowledgeRetrievalUnavailableError()
            if skip_rerank:
                return results[:top_k]
            return await self._rerank_if_needed(
                user_id=user_id,
                knowledge_base=knowledge_base,
                query=query,
                results=results,
                result_limit=top_k,
                evidence_limit=evidence_limit,
            )
        results = await self._retrieve_vector_results(
            user_id=user_id,
            knowledge_base=knowledge_base,
            query=query,
            top_k=channel_top_k,
            filters=filters,
            index_generation=index_generation,
        )
        if skip_rerank:
            return results[:top_k]
        return await self._rerank_if_needed(
            user_id=user_id,
            knowledge_base=knowledge_base,
            query=query,
            results=results,
            result_limit=top_k,
            evidence_limit=evidence_limit,
        )

    async def _retrieve_vector_results(
        self,
        *,
        user_id: str,
        knowledge_base: KnowledgeBase,
        query: str,
        top_k: int,
        filters: KnowledgeRetrievalFilter,
        index_generation: str | None = None,
    ) -> list[RetrievalResult]:
        if self.query_embeddings is not None:
            query_vector = await self.query_embeddings.get(self.embedding_service, user_id, knowledge_base, query)
        else:
            query_vector = (await self.embedding_service.embed_texts(
                user_id=user_id, knowledge_base=knowledge_base, texts=[query]))[0]
        self._validate_vectors(vectors=[query_vector], expected_count=1, dimensions=knowledge_base.embedding_dimensions)
        index_generation = index_generation or self._active_generation(knowledge_base)
        arguments = dict(user_id=user_id, knowledge_base=knowledge_base, index_generation=index_generation,
                         query_vector=query_vector, top_k=top_k)
        if self.pg_bind is not None and isinstance(self.vector_search, PgvectorKnowledgeVectorSearch):
            arguments["knowledge_base"] = SimpleNamespace(id=knowledge_base.id,
                embedding_provider=knowledge_base.embedding_provider, embedding_model=knowledge_base.embedding_model,
                embedding_dimensions=knowledge_base.embedding_dimensions)
            hits = await self._read(lambda repo: PgvectorKnowledgeVectorSearch(repo).search(**arguments, filters=filters))
        else:
            if filters.enabled:
                arguments["top_k"] = self._candidate_top_k(top_k=top_k, filters=filters)
            hits = self.vector_search.search(**arguments)
        results = [RetrievalResult(chunk=hit.chunk, score=hit.score,
            metadata={**json.loads(hit.chunk.metadata_json or "{}"), "vector_score": hit.score}) for hit in hits]
        if filters.enabled and (self.pg_bind is None or not isinstance(self.vector_search, PgvectorKnowledgeVectorSearch)):
            results = self._apply_filters(results, filters)
        profile = SEMANTIC_PROFILES.get((knowledge_base.embedding_provider, knowledge_base.embedding_model,
                                         knowledge_base.embedding_dimensions))
        floor = max(knowledge_base.score_threshold or 0., profile or 0.)
        passed = [result for result in results if math.isfinite(result.score) and (floor <= 0 or result.score >= floor)]
        self.diagnostics.update(vector_candidates=len(results), vector_passed=len(passed),
                                semantic_profile="calibrated" if profile is not None else "user_threshold")
        return passed[:top_k]

    async def _rerank_if_needed(
        self,
        *,
        user_id: str,
        knowledge_base: KnowledgeBase,
        query: str,
        results: list[RetrievalResult],
        result_limit: int | None = None,
        evidence_limit: int | None = None,
    ) -> list[RetrievalResult]:
        if not results:
            return []
        # 精排不可用时只返回调用者原本申请的数量，不将扩大后的候选池泄漏到上下文。
        expanded_limit = min(evidence_limit * 2, self.MAX_RERANK_CANDIDATES) if evidence_limit else result_limit
        fallback_results = results if evidence_limit is not None else results[:expanded_limit]
        if not knowledge_base.rerank_enabled or len(results) <= 1:
            return fallback_results
        if knowledge_base.rerank_top_n <= 0:
            return fallback_results

        rerank_top_n = min(knowledge_base.rerank_top_n, len(results))
        if evidence_limit is not None:
            rerank_top_n = min(len(results), expanded_limit)
        elif result_limit is not None:
            rerank_top_n = min(rerank_top_n, result_limit)
        from app.services.branch_service import BranchBudgetExceeded
        from app.services.chat_tool_runtime import ChatToolStateUnavailable

        try:
            reranked = await self.rerank_service.rerank(
                user_id=user_id,
                knowledge_base=knowledge_base,
                query=query,
                documents=[retrieval_text(result.chunk, result.metadata)
                           if self.enhancement in {"context", "both"} else result.chunk.content
                           for result in results],
                top_n=rerank_top_n,
            )
        except (BranchBudgetExceeded, ChatToolStateUnavailable):
            raise
        except Exception as exc:
            return self._mark_rerank_fallback(fallback_results, classify_knowledge_error(exc))
        if not reranked:
            return self._mark_rerank_fallback(fallback_results, "empty_response")

        result_by_index = {index: result for index, result in enumerate(results)}
        reranked_results: list[RetrievalResult] = []
        seen = set()
        for index, rerank_score in reranked:
            result = result_by_index.get(index)
            if not result or index in seen or not math.isfinite(rerank_score):
                continue
            seen.add(index)
            metadata = {
                **result.metadata,
                "rerank_model": knowledge_base.rerank_model,
                "pre_rerank_score": result.score,
                "rerank_candidate_count": len(results),
                "rerank_output_limit": rerank_top_n,
                "rerank_score_policy": "rank_only",
                "retrieval_enhancement": self.enhancement,
            }
            if "vector_score" not in metadata and result.rank_source in {"vector", "vector_fallback"}:
                metadata["vector_score"] = result.score
            reranked_results.append(
                RetrievalResult(
                    chunk=result.chunk,
                    score=result.score,
                    rerank_score=rerank_score,
                    rank_source="rerank",
                    metadata=metadata,
                )
            )
        # 精排相关性分数不是向量余弦相似度，也不是 RRF 归一化分数。
        # 未经专门校准不能复用召回阈值；成功精排仅按模型排名和 top_n 收口。
        if not reranked_results:
            return self._mark_rerank_fallback(fallback_results, "invalid_response")
        if evidence_limit is not None:
            # 父块合并由消费端完成，保留经过门控的后续名次用于补齐。
            return [*reranked_results, *(result for index, result in enumerate(results) if index not in seen)]
        return reranked_results[:rerank_top_n]

    async def _retrieve_lexical_results(
        self,
        *,
        user_id: str,
        knowledge_base: KnowledgeBase,
        query: str,
        top_k: int,
        filters: KnowledgeRetrievalFilter,
        index_generation: str | None = None,
    ) -> list[RetrievalResult]:
        index_generation = index_generation or self._active_generation(knowledge_base)
        allowed = None
        if self.pg_bind is not None:
            # 已删除的记录可能还残留在词法文件，先限定活动版本中的真实行。
            allowed = await self._read(lambda repo: repo.allowed_vector_ids(knowledge_base.id, user_id, index_generation, filters))
        elif filters.enabled:
            all_chunks = self.chunk_repo.list_by_knowledge_base(knowledge_base.id, user_id, index_generation=index_generation)
            allowed = {chunk.vector_id for chunk in all_chunks if self._matches_filters(
                RetrievalResult(chunk, 0., json.loads(chunk.metadata_json or "{}")), filters)}
        if allowed == set():
            self.diagnostics.update(lexical_candidates=0, lexical_passed=0)
            return []
        statistics: dict[str, int] = {}
        hits = await self._search_lexical_index(knowledge_base=knowledge_base, user_id=user_id, query=query,
            top_k=top_k, index_generation=index_generation, allowed_vector_ids=allowed, diagnostics=statistics)
        self.diagnostics.update(statistics or {"lexical_candidates": len(hits), "lexical_passed": len(hits)})
        if not hits:
            return []
        hit_vector_ids = [hit.vector_id for hit in hits]
        chunks = await self._read(lambda repo: repo.list_by_vector_ids_and_knowledge_base(
            knowledge_base_id=knowledge_base.id, user_id=user_id, vector_ids=hit_vector_ids,
            index_generation=index_generation))
        chunk_by_vector_id = {chunk.vector_id: chunk for chunk in chunks}
        max_score = max((hit.score for hit in hits), default=1.0) or 1.0
        scored: list[RetrievalResult] = []
        index_source = "persistent"
        for hit in hits:
            chunk = chunk_by_vector_id.get(hit.vector_id)
            if not chunk:
                continue
            metadata = json.loads(chunk.metadata_json or "{}")
            result = RetrievalResult(
                chunk=chunk,
                score=hit.score / max_score,
                rank_source="lexical",
                metadata={
                    **metadata,
                    "lexical_score": hit.score,
                    "lexical_coverage": getattr(hit, "coverage", 0.),
                    "normalized_score": hit.score / max_score,
                    "retrieval_mode": "lexical",
                    "lexical_index": index_source,
                },
            )
            if filters.enabled and not self._matches_filters(result, filters):
                continue
            scored.append(result)
            if len(scored) >= top_k:
                break
        return scored

    async def _search_lexical_index(
        self,
        *,
        knowledge_base: KnowledgeBase,
        user_id: str,
        query: str,
        top_k: int,
        index_generation: str,
        allowed_vector_ids: set[int] | None = None,
        diagnostics: dict[str, int] | None = None,
    ) -> list[LexicalSearchHit]:
        # 在线程启动前冻结主键；线程闭包只读取普通索引对象与字符串，不访问ORM。
        knowledge_base_id = knowledge_base.id
        store = self.lexical_store
        def search():
            if store.contextual:
                primary = KnowledgeLexicalStore(index_root=str(store.index_root)).index_path(
                    knowledge_base_id, generation_id=index_generation)
                contextual = store.index_path(knowledge_base_id, generation_id=index_generation)
                if primary.exists() and contextual.exists() and primary.stat().st_mtime_ns > contextual.stat().st_mtime_ns:
                    raise RuntimeError("结构索引落后于当前发布索引，需重建")
            options = {"allowed_vector_ids": allowed_vector_ids} if allowed_vector_ids is not None else {}
            if isinstance(store, KnowledgeLexicalStore):
                options["diagnostics"] = diagnostics
            return store.search(knowledge_base_id=knowledge_base_id, query=query,
                top_k=top_k, generation_id=index_generation, **options)
        try:
            return await asyncio.to_thread(search)
        except RuntimeError:
            # 缺索引时仍在拥有Session的线程读DB，随后仅把标量快照交给重建线程。
            chunks = await self._read(lambda repo: repo.list_by_knowledge_base(
                knowledge_base_id, user_id, index_generation=index_generation))
            if not chunks:
                return []
            snapshots = [LexicalChunkSnapshot(id=chunk.id, document_id=chunk.document_id,
                chunk_index=chunk.chunk_index, vector_id=chunk.vector_id,
                content=chunk.content, metadata_json=chunk.metadata_json) for chunk in chunks]
            await asyncio.to_thread(store.rebuild, knowledge_base_id=knowledge_base_id,
                chunks=snapshots, generation_id=index_generation)
            return await asyncio.to_thread(search)

    @staticmethod
    def _active_generation(knowledge_base: KnowledgeBase) -> str:
        return knowledge_base.active_index_generation or "legacy"

    @staticmethod
    def _fuse_rrf(
        *,
        vector_results: list[RetrievalResult],
        lexical_results: list[RetrievalResult],
        top_k: int,
        vector_error_code: str | None = None,
        lexical_error_code: str | None = None,
    ) -> list[RetrievalResult]:
        fused: dict[str, dict[str, object]] = {}

        def add_results(results: list[RetrievalResult], source: str) -> None:
            for rank, result in enumerate(results, start=1):
                entry = fused.setdefault(
                    result.chunk.id,
                    {
                        "result": result,
                        "rrf_score": 0.0,
                        "vector_rank": None,
                        "lexical_rank": None,
                        "vector_score": None,
                        "lexical_score": None,
                        "lexical_index": None,
                    },
                )
                entry["rrf_score"] = float(entry["rrf_score"]) + 1 / (
                    KnowledgeRetrievalPipeline.RRF_K + rank
                )
                entry[f"{source}_rank"] = rank
                if source == "vector":
                    entry["vector_score"] = result.score
                else:
                    entry["lexical_score"] = result.metadata.get("lexical_score", result.score)
                    entry["lexical_index"] = result.metadata.get("lexical_index")

        add_results(vector_results, "vector")
        add_results(lexical_results, "lexical")
        ranked = sorted(fused.values(), key=lambda entry: float(entry["rrf_score"]), reverse=True)[:top_k]
        max_rrf = max((float(entry["rrf_score"]) for entry in ranked), default=1.0) or 1.0
        results: list[RetrievalResult] = []
        for entry in ranked:
            result = entry["result"]
            assert isinstance(result, RetrievalResult)
            rrf_score = float(entry["rrf_score"])
            score = rrf_score / max_rrf if max_rrf > 0 else 0.0
            metadata = {
                **result.metadata,
                "retrieval_mode": "hybrid",
                "rrf_score": rrf_score,
                "normalized_score": score,
                "vector_rank": entry["vector_rank"],
                "lexical_rank": entry["lexical_rank"],
                "vector_score": entry["vector_score"],
                "lexical_score": entry["lexical_score"],
                "lexical_index": entry["lexical_index"],
            }
            if vector_error_code or lexical_error_code:
                metadata["hybrid_fallback"] = True
                metadata["hybrid_fallback_reason"] = (
                    "both_channels_failed"
                    if vector_error_code and lexical_error_code
                    else "vector_unavailable"
                    if vector_error_code
                    else "lexical_unavailable"
                )
                metadata["both_channels_failed"] = bool(vector_error_code and lexical_error_code)
                metadata["vector_error_code"] = vector_error_code
                metadata["lexical_error_code"] = lexical_error_code
            results.append(
                RetrievalResult(
                    chunk=result.chunk,
                    score=score,
                    rank_source="hybrid_rrf",
                    metadata=metadata,
                )
            )
        return results

    @staticmethod
    def _candidate_top_k(*, top_k: int, filters: KnowledgeRetrievalFilter) -> int:
        if not filters.enabled:
            return top_k
        return min(max(top_k * 5, top_k + 20), 200)

    @staticmethod
    def _apply_filters(results: list[RetrievalResult], filters: KnowledgeRetrievalFilter) -> list[RetrievalResult]:
        return [result for result in results if KnowledgeRetrievalPipeline._matches_filters(result, filters)]

    @staticmethod
    def _matches_filters(result: RetrievalResult, filters: KnowledgeRetrievalFilter) -> bool:
        chunk = result.chunk
        metadata = result.metadata or {}
        if filters.document_ids and chunk.document_id not in filters.document_ids:
            return False
        if filters.file_types:
            file_type = KnowledgeRetrievalPipeline._normalize_file_type(
                str(metadata.get("file_type") or metadata.get("mime_type") or "")
            )
            if file_type not in filters.file_types:
                return False
        page_number = KnowledgeRetrievalPipeline._extract_page_number(metadata)
        if filters.page_start is not None and (page_number is None or page_number < filters.page_start):
            return False
        if filters.page_end is not None and (page_number is None or page_number > filters.page_end):
            return False
        if filters.section_query:
            section = " / ".join(str(metadata[key]) for key in ("section_path", "section_title", "heading")
                                 if metadata.get(key)).lower()
            if filters.section_query.lower() not in section:
                return False
        return True

    @staticmethod
    def _normalize_file_type(value: str) -> str:
        normalized = value.strip().lower()
        if normalized in {"application/pdf", "pdf"}:
            return "pdf"
        if normalized in {"text/markdown", "markdown", "md"}:
            return "markdown"
        if normalized in {"text/plain", "txt", "plain"}:
            return "text"
        if normalized in {"text/html", "html"}:
            return "html"
        return normalized

    @staticmethod
    def _extract_page_number(metadata: dict) -> int | None:
        for key in ("page_number", "page", "source_page"):
            value = metadata.get(key)
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.strip().isdigit():
                return int(value.strip())
        return None

    @staticmethod
    def _mark_rerank_fallback(results: list[RetrievalResult], reason: str) -> list[RetrievalResult]:
        marked: list[RetrievalResult] = []
        for result in results:
            metadata = {
                **result.metadata,
                "rerank_fallback": True,
                "rerank_fallback_reason": reason,
                "rerank_error_code": reason,
                # Kept as a compatibility alias for older consumers; the
                # value is a stable code, never the provider exception text.
                "rerank_error": reason,
            }
            if "vector_score" not in metadata and result.rank_source in {"vector", "vector_fallback"}:
                metadata["vector_score"] = result.score
            marked.append(
                RetrievalResult(
                    chunk=result.chunk,
                    score=result.score,
                    rerank_score=None,
                    rank_source="vector_fallback" if result.rank_source == "vector" else result.rank_source,
                    metadata=metadata,
                )
            )
        return marked

    @staticmethod
    def _validate_vectors(*, vectors: list[list[float]], expected_count: int, dimensions: int) -> None:
        if len(vectors) != expected_count:
            raise RuntimeError(f"Embedding 返回数量不一致：期望 {expected_count}，实际 {len(vectors)}。")
        for vector in vectors:
            if len(vector) != dimensions:
                raise RuntimeError(f"Embedding 维度不一致：知识库维度 {dimensions}，实际返回 {len(vector)}。")
